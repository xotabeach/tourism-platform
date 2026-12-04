#!/usr/bin/env python3
"""Encrypted daily DB/media pair; manifests commit verified pairs, never retention."""

import argparse
import datetime as dt
import email.message
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import signal
import shlex
import shutil
import smtplib
import ssl
import stat
import subprocess
import sys
import urllib.parse
import urllib.request
import uuid


class BackupError(Exception):
    pass


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def private_dir(path):
    path = Path(path)
    if path.is_symlink():
        raise BackupError("symlink directory refused")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise BackupError("directory must be owned by operator and mode 0700")
    return path


def private_file(path):
    path = Path(path)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
    ):
        raise BackupError("file must be regular, operator-owned and mode 0400/0600")
    return path


def load_config(path):
    c = json.loads(private_file(path).read_text())
    required = {
        "compose_dir",
        "staging_dir",
        "recipient_cert",
        "ssh_identity",
        "known_hosts",
        "remote_user",
        "remote_host",
        "remote_dir",
        "notification_env",
    }
    if required - c.keys():
        raise BackupError("missing config fields")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", c["remote_user"]):
        raise BackupError("invalid SSH user")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", c["remote_host"]):
        raise BackupError("invalid SSH host (use a hostname for IPv6)")
    # Remote paths are deliberately relative to HOME, with no shell metacharacters.
    if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", c["remote_dir"]):
        raise BackupError("invalid remote directory")
    for key in required - {"remote_user", "remote_host", "remote_dir"}:
        p = Path(c[key])
        if not p.is_absolute() or ".." in p.parts or "\n" in str(p):
            raise BackupError("config paths must be absolute")
    defaults = {
        "ssh_port": 22,
        "remote_budget_bytes": 13_000_000_000,
        "local_budget_bytes": 4_000_000_000,
        "db_max_bytes": 256_000_000,
        "media_max_bytes": 2_000_000_000,
        "reserve_bytes": 256_000_000,
        "freshness_hours": 30,
        "timeout_seconds": 7200,
    }
    for key, default in defaults.items():
        c.setdefault(key, default)
        if type(c[key]) is not int or c[key] <= 0:
            raise BackupError("invalid numeric config")
    if c["ssh_port"] > 65535 or c["remote_budget_bytes"] > 13_000_000_000:
        raise BackupError("port/budget exceeds allowed limit")
    return c


def run(args, *, log, **kwargs):
    try:
        return subprocess.run(args, check=True, stderr=log, **kwargs)
    except (subprocess.SubprocessError, OSError) as exc:
        raise BackupError("command failed; inspect private log") from exc


class Transport:
    def __init__(self, c, log):
        self.c, self.log = c, log
        for key in ["ssh_identity", "known_hosts"]:
            p = Path(c[key])
            if not p.is_file():
                raise BackupError("SSH credential/known-hosts file missing")
        p = Path(c["ssh_identity"])
        if p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o077:
            raise BackupError("SSH identity must be private and operator-owned")
        self.options = [
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UserKnownHostsFile=" + c["known_hosts"],
            "-o",
            "ConnectTimeout=30",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-i",
            c["ssh_identity"],
        ]
        self.target = c["remote_user"] + "@" + c["remote_host"]

    def shell(self, script):
        return (
            run(
                [
                    "ssh",
                    "-T",
                    *self.options,
                    "-p",
                    str(self.c["ssh_port"]),
                    self.target,
                    "sh -se",
                ],
                log=self.log,
                input=script.encode(),
                stdout=subprocess.PIPE,
                timeout=self.c["timeout_seconds"],
            )
            .stdout.decode()
            .strip()
        )

    def prepare(self, stamp, required_bytes):
        c = self.c
        # Whole HOME accounting also includes this account's website files.
        script = f"""set -eu
umask 077
cd "$HOME"
mkdir -p '{c["remote_dir"]}'
test ! -L '{c["remote_dir"]}'
home=$(pwd -P)
target=$(cd '{c["remote_dir"]}' && pwd -P)
case "$target" in "$home"/*) ;; *) exit 1 ;; esac
chmod 700 '{c["remote_dir"]}'
test ! -L '{c["remote_dir"]}/.incoming'
usage=$(du -sk .)
used=$(printf '%s\n' "$usage" | awk '{{print $1}}')
disk=$(df -Pk '{c["remote_dir"]}')
free=$(printf '%s\n' "$disk" | awk 'END {{print $4}}')
case "$used:$free" in *[!0-9:]*|:*|*:) exit 1 ;; esac
test "$((used * 1024 + {required_bytes} + {c["reserve_bytes"]}))" -le {c["remote_budget_bytes"]} || {{ echo 'Remote account budget exhausted; owner review required' >&2; exit 1; }}
test "$((free * 1024))" -ge {required_bytes + c["reserve_bytes"]} || {{ echo 'Remote free disk insufficient' >&2; exit 1; }}
mkdir -p '{c["remote_dir"]}/.incoming'
chmod 700 '{c["remote_dir"]}/.incoming'
mkdir '{c["remote_dir"]}/.incoming/{stamp}'
"""
        self.shell(script)

    def check_bundle(self, manifest, records, manifest_sha256):
        root = self.c["remote_dir"]
        script = f"set -eu\ncd \"$HOME\"\ntest ! -L '{root}'\n"
        script += f'home=$(pwd -P)\ntarget=$(cd \'{root}\' && pwd -P)\ncase "$target" in "$home"/*) ;; *) exit 1 ;; esac\n'
        script += (
            f"test -f '{root}/{manifest.name}'\ntest ! -L '{root}/{manifest.name}'\n"
        )
        script += f"test \"$(stat -c %s '{root}/{manifest.name}')\" = '{manifest.stat().st_size}'\n"
        script += f"test \"$(sha256sum < '{root}/{manifest.name}' | cut -d ' ' -f 1)\" = '{manifest_sha256}'\n"
        for record in records:
            path = root + "/" + record["name"]
            script += f"test -f '{path}'\ntest ! -L '{path}'\n"
            script += f"test \"$(stat -c %s '{path}')\" = '{record['bytes']}'\n"
        self.shell(script)

    def upload(self, path, stamp):
        remote = (
            self.c["remote_dir"] + "/.incoming/" + stamp + "/" + path.name + ".part"
        )
        run(
            [
                "scp",
                "-q",
                "-l",
                "16384",
                *self.options,
                "-P",
                str(self.c["ssh_port"]),
                str(path),
                self.target + ":" + remote,
            ],
            log=self.log,
            stdout=self.log,
            timeout=self.c["timeout_seconds"],
        )

    def publish(self, files, manifest, stamp):
        root = self.c["remote_dir"]
        stage = root + "/.incoming/" + stamp
        script = 'set -eu\numask 077\ncd "$HOME"\n'
        # Verify every input before publishing even the first archive.
        for path in [*files, manifest]:
            source = stage + "/" + path.name + ".part"
            script += f"test \"$(wc -c < '{source}' | tr -d ' ')\" = '{path.stat().st_size}'\n"
            script += f"test \"$(sha256sum < '{source}' | cut -d ' ' -f 1)\" = '{digest(path)}'\n"
            script += f"test ! -e '{root}/{path.name}'\n"
        # ln is atomic and refuses overwrite. Manifest is the commit marker, LAST.
        for path in [*files, manifest]:
            script += f"ln '{stage}/{path.name}.part' '{root}/{path.name}'\n"
        for path in [*files, manifest]:
            script += f"rm '{stage}/{path.name}.part'\n"
        script += f"rmdir '{stage}'\n"
        self.shell(script)


def encrypt_stream(command, destination, cert, max_bytes, log, timeout):
    def limit_file():
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_bytes, max_bytes))

    producer = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log)
    encryptor = None
    try:
        with destination.open("xb") as cipher:
            encryptor = subprocess.Popen(
                [
                    "openssl",
                    "cms",
                    "-encrypt",
                    "-binary",
                    "-stream",
                    "-aes-256-gcm",
                    "-outform",
                    "DER",
                    cert,
                ],
                stdin=producer.stdout,
                stdout=cipher,
                stderr=log,
                preexec_fn=limit_file,
            )
        producer.stdout.close()
        if encryptor.wait(timeout=timeout) != 0 or producer.wait(timeout=timeout) != 0:
            raise BackupError("source/encryption failed")
        if not destination.stat().st_size:
            raise BackupError("empty encrypted archive")
    finally:
        for child in [encryptor, producer]:
            if child is not None and child.poll() is None:
                child.kill()
                child.wait()


def backup(c, work, transport, log):
    stamp = (
        dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex
    )
    budget = c["db_max_bytes"] + c["media_max_bytes"] + 65536
    used = sum(p.stat().st_size for p in work.rglob("*") if p.is_file())
    if used + budget + c["reserve_bytes"] > c["local_budget_bytes"]:
        raise BackupError(
            "local staging budget exhausted; owner must review retained copies"
        )
    if shutil.disk_usage(work).free < budget + c["reserve_bytes"]:
        raise BackupError("local free disk insufficient")
    run(
        ["openssl", "x509", "-in", c["recipient_cert"], "-noout", "-checkend", "86400"],
        log=log,
        stdout=log,
    )
    bundle = private_dir(work / stamp)
    records, paths = [], []
    commands = {
        "db.dump.cms": [
            "docker",
            "compose",
            "exec",
            "-T",
            "postgres",
            "sh",
            "-ec",
            'exec nice -n 10 pg_dump --no-password --format=custom --username="$POSTGRES_USER" --dbname="${POSTGRES_DB:-$POSTGRES_USER}"',
        ],
        "media.tar.gz.cms": [
            "docker",
            "compose",
            "exec",
            "-T",
            "backend",
            "nice",
            "-n",
            "10",
            "tar",
            "-czf",
            "-",
            "-C",
            "/app/data/media",
            ".",
        ],
    }
    for suffix, command in commands.items():
        path = bundle / ("crimeatrip-" + stamp + "." + suffix)
        started = utc()
        # Only ciphertext reaches a host file. Docker stdout pipes directly into CMS.
        encrypt_stream(
            command,
            path,
            c["recipient_cert"],
            c["db_max_bytes"] if suffix.startswith("db") else c["media_max_bytes"],
            log,
            c["timeout_seconds"],
        )
        records.append(
            {
                "name": path.name,
                "bytes": path.stat().st_size,
                "sha256": digest(path),
                "started_at": started,
                "finished_at": utc(),
            }
        )
        paths.append(path)
    manifest = bundle / ("crimeatrip-" + stamp + ".manifest.json")
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "bundle": stamp,
                "created_at": utc(),
                "encryption": "CMS AES-256-GCM DER streaming",
                "consistency": "separate DB and media capture times; not an atomic filesystem snapshot",
                "files": records,
            },
            indent=2,
        )
        + "\n"
    )
    transport.prepare(stamp, sum(p.stat().st_size for p in [*paths, manifest]))
    for path in [*paths, manifest]:
        transport.upload(path, stamp)
    transport.publish(paths, manifest, stamp)
    status = {
        "last_success_at": utc(),
        "bundle": stamp,
        "manifest_sha256": digest(manifest),
    }
    temp = work / ".status.tmp"
    with temp.open("w") as stream:
        json.dump(status, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, work / "status.json")
    # No automatic deletion, including local ciphertext. Capacity alerts require owner review.
    return status


def check_freshness(c, work, transport):
    status_path = private_file(work / "status.json")
    if status_path.stat().st_size > 65536:
        raise BackupError("status too large")
    state = json.loads(status_path.read_text())
    stamp = state["bundle"]
    if not isinstance(stamp, str) or not re.fullmatch(
        r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}", stamp
    ):
        raise BackupError("invalid status bundle")
    expected_hash = state["manifest_sha256"]
    if not isinstance(expected_hash, str) or not re.fullmatch(
        r"[0-9a-f]{64}", expected_hash
    ):
        raise BackupError("invalid status manifest digest")
    age = (
        dt.datetime.now(dt.timezone.utc)
        - dt.datetime.fromisoformat(state["last_success_at"])
    ).total_seconds()
    if age < -300 or age > c["freshness_hours"] * 3600:
        raise BackupError("backup freshness exceeded or timestamp in future")
    bundle = work / stamp
    if bundle.is_symlink() or not bundle.is_dir():
        raise BackupError("local bundle directory missing/unsafe")
    manifest = private_file(bundle / ("crimeatrip-" + stamp + ".manifest.json"))
    if manifest.stat().st_size > 65536 or digest(manifest) != expected_hash:
        raise BackupError("local manifest does not match verified status")
    data = json.loads(manifest.read_text())
    records = data["files"]
    expected_names = {
        "crimeatrip-" + stamp + suffix
        for suffix in (".db.dump.cms", ".media.tar.gz.cms")
    }
    if (
        data.get("version") != 1
        or data.get("bundle") != stamp
        or not isinstance(records, list)
        or len(records) != 2
    ):
        raise BackupError("invalid local manifest schema")
    for record in records:
        if (
            not isinstance(record, dict)
            or record.get("name") not in expected_names
            or type(record.get("bytes")) is not int
            or record["bytes"] <= 0
            or not isinstance(record.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
        ):
            raise BackupError("invalid local manifest file record")
    if {r["name"] for r in records} != expected_names:
        raise BackupError("manifest must identify exactly the DB/media pair")
    transport.check_bundle(manifest, records, expected_hash)


def email_recipients(raw):
    if raw.lstrip().startswith("["):
        values = json.loads(raw)
        if not isinstance(values, list) or any(not isinstance(x, str) for x in values):
            raise BackupError("invalid JSON email recipients")
    else:
        values = raw.split(",")
    recipients = [value.strip() for value in values if value.strip()]
    if not recipients or any(
        not re.fullmatch(r"[^\s@,;<>\[\]\"]+@[^\s@,;<>\[\]\"]+", x) for x in recipients
    ):
        raise BackupError("invalid email recipient address")
    return list(dict.fromkeys(recipients))


def notify(c, message):
    # Read a dotenv file as data, never source/execute it; never echo delivery exceptions.
    allowed = {
        "SUPPORT_ALERT_BOT_TOKEN",
        "SUPPORT_ALERT_CHAT_ID",
        "SUPPORT_ALERT_SMTP_HOST",
        "SUPPORT_ALERT_SMTP_PORT",
        "SUPPORT_ALERT_SMTP_USER",
        "SUPPORT_ALERT_SMTP_PASSWORD",
        "SUPPORT_ALERT_EMAIL_FROM",
        "SUPPORT_ALERT_EMAIL_TO",
    }
    env = {}
    path = private_file(c["notification_env"])
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in allowed:
            value = value.strip()
            if value.startswith(('"', "'")):
                values = shlex.split(value, comments=True)
                if len(values) != 1:
                    raise BackupError("unsupported notification env value")
                value = values[0]
            env[key.strip()] = value
    failures = 0
    try:
        token, chat = env["SUPPORT_ALERT_BOT_TOKEN"], env["SUPPORT_ALERT_CHAT_ID"]
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            data=urllib.parse.urlencode({"chat_id": chat, "text": message}).encode(),
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            if not json.load(response).get("ok"):
                raise BackupError("telegram rejected notification")
    except Exception:
        failures += 1
    try:
        mail = email.message.EmailMessage()
        mail["From"] = env["SUPPORT_ALERT_EMAIL_FROM"]
        recipients = email_recipients(env["SUPPORT_ALERT_EMAIL_TO"])
        mail["To"] = ", ".join(recipients)
        mail["Subject"] = "CrimeaTrip backup status"
        mail.set_content(message)
        with smtplib.SMTP_SSL(
            env["SUPPORT_ALERT_SMTP_HOST"],
            int(env.get("SUPPORT_ALERT_SMTP_PORT", "465")),
            context=ssl.create_default_context(),
            timeout=30,
        ) as smtp:
            smtp.login(
                env["SUPPORT_ALERT_SMTP_USER"], env["SUPPORT_ALERT_SMTP_PASSWORD"]
            )
            if smtp.send_message(mail, to_addrs=recipients):
                raise BackupError("SMTP recipient refused")
    except Exception:
        failures += 1
    if failures:
        raise BackupError(
            "notification delivery failed; check both configured channels"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-freshness", action="store_true")
    mode.add_argument("--test-notifications", action="store_true")
    args = parser.parse_args()

    def interrupted(signum, frame):
        raise BackupError("backup interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    os.umask(0o077)
    try:
        c = load_config(args.config)
        work = private_dir(c["staging_dir"])
    except Exception:
        print(
            "Backup configuration/staging initialization failed; inspect private config and permissions",
            file=sys.stderr,
        )
        return 1
    with (work / "backup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.check_freshness:
                # Freshness watchdog must still run during a stuck backup.
                pass
            else:
                print("Backup already running; skipped", file=sys.stderr)
                return 0
        log_path = work / "backup.log"
        with log_path.open("a") as log:
            try:
                if args.test_notifications:
                    notify(
                        c,
                        f"CrimeaTrip backup notifier test at {utc()}; no backup data included.",
                    )
                    print("Both backup notification channels accepted test")
                    return 0
                if args.check_freshness:
                    check_freshness(c, work, Transport(c, log))
                    return 0
                os.chdir(c["compose_dir"])
                backup(c, work, Transport(c, log), log)
                print("Verified encrypted backup pair published")
                return 0
            except Exception as exc:
                detail = (
                    str(exc) if isinstance(exc, BackupError) else type(exc).__name__
                )
                log.write(f"{utc()} failure: {detail}\n")
                log.flush()
                message = f"CrimeaTrip backup failed/stale at {utc()}; inspect {log_path}; capacity cleanup requires owner review."
                print(message, file=sys.stderr)
                try:
                    notify(c, message)
                except Exception:
                    print(
                        "Backup notification delivery failed; inspect notifier configuration",
                        file=sys.stderr,
                    )
                return 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception:
        print(
            "Backup startup/runtime failed; inspect private staging permissions and cron log",
            file=sys.stderr,
        )
        exit_code = 1
    sys.exit(exit_code)
