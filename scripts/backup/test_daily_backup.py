"""Local-only fixtures: real remote protocol on a temporary HOME, no SSH/network."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import datetime as dt
import contextlib
import io
from unittest import mock
import unittest

SPEC = importlib.util.spec_from_file_location(
    "backup", Path(__file__).with_name("daily_backup.py")
)
b = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b)


class LocalTransport(b.Transport):
    def __init__(self, c, home):
        self.c, self.home = c, home
        self.log = open(os.devnull, "w")
        self.uploads = 0
        self.fail_at = None

    def shell(self, script):
        env = dict(os.environ, HOME=str(self.home))
        script = script.replace(
            "stat -c %s ",
            "python3 -c 'import os,sys;print(os.stat(sys.argv[1]).st_size)' ",
        )
        return b.run(
            ["sh", "-se"],
            log=self.log,
            input=script.encode(),
            stdout=subprocess.PIPE,
            env=env,
        ).stdout.decode()

    def upload(self, path, stamp):
        self.uploads += 1
        target = (
            self.home
            / self.c["remote_dir"]
            / ".incoming"
            / stamp
            / (path.name + ".part")
        )
        if self.uploads == self.fail_at:
            target.write_bytes(path.read_bytes()[:3])
            raise b.BackupError("fixture transfer failure")
        shutil.copyfile(path, target)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.old_umask = os.umask(0o077)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = dict(
            compose_dir=str(self.root),
            staging_dir=str(self.root / "stage"),
            recipient_cert=str(self.root / "recipient.pem"),
            ssh_identity=str(self.root / "key"),
            known_hosts=str(self.root / "known_hosts"),
            notification_env=str(self.root / "server.env"),
            remote_user="backup",
            remote_host="example.test",
            remote_dir="backups",
        )
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps(self.config))
        self.c = b.load_config(self.config_path)
        self.transport = LocalTransport(self.c, self.home)
        self.stamp = "fixture-unique"
        self.files = [self.root / "db.cms", self.root / "media.cms"]
        for path in self.files:
            path.write_bytes(b"ciphertext-fixture-" + path.name.encode())
        self.manifest = self.root / "pair.manifest.json"
        self.manifest.write_text(json.dumps({"files": [x.name for x in self.files]}))

    def tearDown(self):
        self.transport.log.close()
        self.tmp.cleanup()
        os.umask(self.old_umask)

    def stage(self):
        self.transport.prepare(self.stamp, 4096)
        for path in [*self.files, self.manifest]:
            self.transport.upload(path, self.stamp)

    def test_complete_publish_and_no_overwrite(self):
        self.stage()
        self.transport.publish(self.files, self.manifest, self.stamp)
        dest = self.home / "backups"
        self.assertEqual(
            (dest / self.manifest.name).read_bytes(), self.manifest.read_bytes()
        )
        self.assertFalse((dest / ".incoming" / self.stamp).exists())
        old = (dest / "db.cms").read_bytes()
        self.stamp = "second-attempt"
        self.stage()
        with self.assertRaises(b.BackupError):
            self.transport.publish(self.files, self.manifest, self.stamp)
        self.assertEqual((dest / "db.cms").read_bytes(), old)

    def test_failed_transfer_never_commits_manifest_or_harms_old_pair(self):
        dest = self.home / "backups"
        self.transport.prepare(self.stamp, 4096)
        (dest / "previous.manifest.json").write_text("previous pair")
        self.transport.fail_at = 2
        self.transport.upload(self.files[0], self.stamp)
        with self.assertRaises(b.BackupError):
            self.transport.upload(self.files[1], self.stamp)
        self.assertFalse((dest / self.manifest.name).exists())
        self.assertEqual((dest / "previous.manifest.json").read_text(), "previous pair")

    def test_corrupt_archive_and_partial_manifest_fail_closed(self):
        for corrupted in [self.files[1], self.manifest]:
            with self.subTest(corrupted=corrupted.name):
                self.stamp += "-next"
                self.stage()
                path = (
                    self.home
                    / "backups"
                    / ".incoming"
                    / self.stamp
                    / (corrupted.name + ".part")
                )
                path.write_bytes(b"partial")
                with self.assertRaises(b.BackupError):
                    self.transport.publish(self.files, self.manifest, self.stamp)
                self.assertFalse((self.home / "backups" / self.manifest.name).exists())
                self.assertFalse((self.home / "backups" / "db.cms").exists())

    def test_account_budget_stops_upload(self):
        self.c["remote_budget_bytes"] = 1
        with self.assertRaises(b.BackupError):
            self.transport.prepare(self.stamp, 4096)
        self.assertFalse((self.home / "backups" / ".incoming" / self.stamp).exists())

    def test_paths_and_targets_reject_shell_and_traversal(self):
        for key, value in [
            ("remote_dir", "../escape"),
            ("remote_dir", "/tmp/escape"),
            ("remote_dir", "backups;touch injected"),
            ("remote_host", "-oProxyCommand=x"),
            ("remote_user", "a@host"),
            ("staging_dir", "relative/path"),
            ("ssh_identity", "/tmp/../escape"),
            ("ssh_port", True),
        ]:
            with self.subTest(key=key, value=value):
                config = dict(self.config, **{key: value})
                self.config_path.write_text(json.dumps(config))
                with self.assertRaises(b.BackupError):
                    b.load_config(self.config_path)
        self.assertFalse((self.home / "injected").exists())

    def test_remote_symlink_cannot_escape_home(self):
        (self.home / "backups").symlink_to(self.root)
        with self.assertRaises(b.BackupError):
            self.transport.prepare(self.stamp, 4096)

    def test_crypto_stream_roundtrip_and_failed_producer(self):
        if not shutil.which("openssl"):
            self.skipTest("OpenSSL unavailable")
        key, cert = self.root / "fixture-key.pem", self.root / "recipient.pem"
        with open(os.devnull, "wb") as log:
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-subj",
                    "/CN=fixture",
                    "-days",
                    "1",
                ],
                check=True,
                stdout=log,
                stderr=log,
            )
            path = self.root / "roundtrip.cms"
            payload = b"public synthetic backup fixture\x00" * 4000
            # Public synthetic fixture, no real backup or private production key.
            producer = [
                "python3",
                "-c",
                "import sys;sys.stdout.buffer.write(" + repr(payload) + ")",
            ]
            b.encrypt_stream(producer, path, str(cert), 1_000_000, log, 30)
            recovered = subprocess.check_output(
                [
                    "openssl",
                    "cms",
                    "-decrypt",
                    "-binary",
                    "-inform",
                    "DER",
                    "-in",
                    str(path),
                    "-recip",
                    str(cert),
                    "-inkey",
                    str(key),
                ],
                stderr=log,
            )
            self.assertEqual(recovered, payload)
            with self.assertRaises(b.BackupError):
                b.encrypt_stream(
                    ["sh", "-c", "printf partial; exit 7"],
                    self.root / "failed.cms",
                    str(cert),
                    1_000_000,
                    log,
                    30,
                )

    def fresh_pair(self):
        work = b.private_dir(self.root / "stage")
        stamp = (
            dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + "a" * 32
        )
        bundle = b.private_dir(work / stamp)
        files = []
        records = []
        for suffix in [".db.dump.cms", ".media.tar.gz.cms"]:
            path = bundle / ("crimeatrip-" + stamp + suffix)
            path.write_bytes(b"cipher fixture")
            files.append(path)
            records.append(
                {
                    "name": path.name,
                    "bytes": path.stat().st_size,
                    "sha256": b.digest(path),
                }
            )
        manifest = bundle / ("crimeatrip-" + stamp + ".manifest.json")
        manifest.write_text(
            json.dumps({"version": 1, "bundle": stamp, "files": records})
        )
        self.transport.prepare(stamp, 4096)
        for path in [*files, manifest]:
            self.transport.upload(path, stamp)
        self.transport.publish(files, manifest, stamp)
        (work / "status.json").write_text(
            json.dumps(
                {
                    "bundle": stamp,
                    "last_success_at": b.utc(),
                    "manifest_sha256": b.digest(manifest),
                }
            )
        )
        return work, manifest, files

    def test_freshness_detects_remote_deletion_and_does_not_update_status(self):
        work, manifest, files = self.fresh_pair()
        status = work / "status.json"
        before = (status.read_bytes(), status.stat().st_mtime_ns)
        b.check_freshness(self.c, work, self.transport)
        self.assertEqual((status.read_bytes(), status.stat().st_mtime_ns), before)
        remote = self.home / "backups" / files[1].name
        remote.unlink()
        with self.assertRaises(b.BackupError):
            b.check_freshness(self.c, work, self.transport)
        self.assertEqual((status.read_bytes(), status.stat().st_mtime_ns), before)
        with (
            mock.patch.object(b, "Transport", return_value=self.transport),
            mock.patch.object(b, "notify") as alarm,
            mock.patch.object(
                b.sys, "argv", ["backup", str(self.config_path), "--check-freshness"]
            ),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(b.main(), 1)
            alarm.assert_called_once()
        self.assertEqual((status.read_bytes(), status.stat().st_mtime_ns), before)

    def test_freshness_rejects_remote_manifest_tamper_and_unreachable(self):
        work, manifest, _ = self.fresh_pair()
        (self.home / "backups" / manifest.name).write_text("tampered")
        with self.assertRaises(b.BackupError):
            b.check_freshness(self.c, work, self.transport)
        with mock.patch.object(
            self.transport, "check_bundle", side_effect=b.BackupError("unreachable")
        ):
            with self.assertRaises(b.BackupError):
                b.check_freshness(self.c, work, self.transport)

    def test_freshness_rejects_manifest_external_path_and_invalid_bundle(self):
        work, manifest, _ = self.fresh_pair()
        data = json.loads(manifest.read_text())
        data["files"][0]["name"] = "../../escape"
        manifest.write_text(json.dumps(data))
        status = work / "status.json"
        state = json.loads(status.read_text())
        state["manifest_sha256"] = b.digest(manifest)
        status.write_text(json.dumps(state))
        with self.assertRaises(b.BackupError):
            b.check_freshness(self.c, work, self.transport)
        state["bundle"] = "../../escape"
        status.write_text(json.dumps(state))
        with self.assertRaises(b.BackupError):
            b.check_freshness(self.c, work, self.transport)

    def test_notifier_accepts_json_and_comma_addresses_and_refuses_partial_smtp(self):
        env = self.root / "server.env"
        template = "SUPPORT_ALERT_BOT_TOKEN=synthetic-token\nSUPPORT_ALERT_CHAT_ID=fixture\nSUPPORT_ALERT_SMTP_HOST=fixture.invalid\nSUPPORT_ALERT_SMTP_USER=fixture\nSUPPORT_ALERT_SMTP_PASSWORD=synthetic-secret\nSUPPORT_ALERT_EMAIL_FROM=backup@example.test\nSUPPORT_ALERT_EMAIL_TO={}\n"
        for value in [
            "a@example.test,b@example.test",
            '["a@example.test", "b@example.test"]',
        ]:
            for refusals in [{}, {"b@example.test": (550, b"fixture refused")}]:
                with self.subTest(value=value, refusals=bool(refusals)):
                    env.write_text(template.format(value))
                    smtp = mock.MagicMock()
                    smtp.send_message.return_value = refusals
                    response = io.BytesIO(b'{"ok":true}')
                    with (
                        mock.patch.object(
                            b.urllib.request, "urlopen", return_value=response
                        ),
                        mock.patch.object(b.smtplib, "SMTP_SSL") as connect,
                    ):
                        connect.return_value.__enter__.return_value = smtp
                        if refusals:
                            with self.assertRaises(b.BackupError):
                                b.notify(self.c, "generic backup status")
                        else:
                            b.notify(self.c, "generic backup status")
                        mail = smtp.send_message.call_args.args[0]
                        self.assertEqual(
                            str(mail["To"]), "a@example.test, b@example.test"
                        )
                        self.assertEqual(
                            smtp.send_message.call_args.kwargs["to_addrs"],
                            ["a@example.test", "b@example.test"],
                        )

    def test_private_config_env_symlink_and_startup_failure_exit(self):
        link = self.root / "config-link"
        link.symlink_to(self.config_path)
        with self.assertRaises(b.BackupError):
            b.load_config(link)
        self.config_path.chmod(0o644)
        with self.assertRaises(b.BackupError):
            b.load_config(self.config_path)
        env = self.root / "server.env"
        env.symlink_to(self.config_path)
        with self.assertRaises(b.BackupError):
            b.notify(self.c, "generic")
        command = ["python3", str(Path(b.__file__)), str(self.config_path)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Verified", result.stdout)

    def test_lock_does_not_allow_overlap(self):
        import fcntl

        lockpath = self.root / "lock"
        with lockpath.open("a") as first, lockpath.open("a") as second:
            fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
