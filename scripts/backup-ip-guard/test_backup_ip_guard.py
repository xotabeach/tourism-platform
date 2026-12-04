"""Local subprocess tests; no SSH server, network, keys, or real exec needed."""

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("backup-ip-guard.py")
SOURCE = "192.0.2.10"
CONNECTION = f"{SOURCE} 54321 198.51.100.20 22"

# Run real isolated Python, import a fixture copy, and intercept execve only
# after imports. A denied request can never produce the JSON exec record.
RUNNER = r"""
import json, os, runpy, sys
module = runpy.run_path(sys.argv[1], run_name="guard_under_test")
def fake_exec(path, args, env):
    print(json.dumps({"path":path,"args":args,"env":env}))
    raise SystemExit(0)
module["os"].execve = fake_exec
raise SystemExit(module["main"]())
"""


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.script = self.root / "backup-ip-guard.py"
        shutil.copyfile(SCRIPT, self.script)
        self.config = self.script.with_suffix(".json")
        self.write_config({"allowed_ips": [SOURCE]})

    def write_config(self, value):
        self.config.write_text(json.dumps(value))
        self.config.chmod(0o600)

    def run_guard(
        self, connection=CONNECTION, command="scp -t /backup", extra_env=None
    ):
        env = {
            "PATH": "/bad-client-path",
            "SSH_CONNECTION": connection,
            "SSH_ORIGINAL_COMMAND": command,
        }
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, "-I", "-c", RUNNER, str(self.script)],
            env=env,
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )

    def assert_denied(self, result):
        self.assertEqual(result.returncode, 126, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("backup-ip-guard: denied:", result.stderr)

    def test_forwards_sftp_and_scp_verbatim_with_only_fixed_environment(self):
        for command in [
            "/usr/lib/openssh/sftp-server",
            "scp -t '/backup/file name'",
            "scp -f /backup/archive",
            "printf '%s' safe",
        ]:
            with self.subTest(command=command):
                result = self.run_guard(
                    command=command,
                    extra_env={
                        "HOME": "/attacker",
                        "USER": "attacker",
                        "LOGNAME": "attacker",
                        "PYTHONPATH": "/attacker",
                        "PYTHONSTARTUP": "/attacker/startup",
                        "BASH_ENV": "/attacker/bash",
                        "ENV": "/attacker/sh",
                        "LD_PRELOAD": "/bad",
                        "SSH_AUTH_SOCK": "/attacker/agent",
                        "SECRET": "must-not-pass",
                    },
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                record = json.loads(result.stdout)
                self.assertEqual(record["path"], "/bin/sh")
                self.assertEqual(record["args"], ["/bin/sh", "-c", command])
                account = pwd.getpwuid(os.getuid())
                self.assertEqual(
                    record["env"],
                    dict(
                        PATH="/usr/bin:/bin",
                        HOME=account.pw_dir,
                        USER=account.pw_name,
                        LOGNAME=account.pw_name,
                        SSH_CONNECTION=CONNECTION,
                    ),
                )

    def test_denies_wrong_source_before_exec(self):
        self.assert_denied(
            self.run_guard(connection="192.0.2.11 40000 198.51.100.20 22")
        )

    def test_ipv4_mapped_ipv6_matches_exact_ipv4(self):
        result = self.run_guard(connection="::ffff:192.0.2.10 40000 198.51.100.20 22")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.write_config({"allowed_ips": ["::ffff:192.0.2.10"]})
        self.assertEqual(self.run_guard().returncode, 0)

    def test_native_ipv6_and_canonical_equivalence(self):
        self.write_config({"allowed_ips": ["2001:db8::a"]})
        result = self.run_guard(connection="2001:0db8:0:0:0:0:0:a 40000 2001:db8::b 22")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_denied(
            self.run_guard(connection="2001:db8::c 40000 2001:db8::b 22")
        )

    def test_missing_and_malformed_connection(self):
        for connection in [
            "",
            SOURCE,
            f"{SOURCE} 44 198.51.100.20",
            f"{SOURCE} 0 198.51.100.20 22",
            f"{SOURCE} 65536 198.51.100.20 22",
            f"{SOURCE} x 198.51.100.20 22",
            f"{SOURCE} 44 bad-server 22",
            f"{SOURCE} 44 198.51.100.20 22 extra",
            "fe80::1%lo0 44 198.51.100.20 22",
            "x" * 513,
        ]:
            with self.subTest(connection=connection):
                self.assert_denied(self.run_guard(connection=connection))

    def test_rejects_empty_or_interactive_command(self):
        for command in ["", " ", "\n\t"]:
            with self.subTest(command=command):
                self.assert_denied(self.run_guard(command=command))

    def test_config_modes(self):
        for mode in [0o644, 0o660, 0o400, 0o700]:
            with self.subTest(mode=mode):
                self.config.chmod(mode)
                self.assert_denied(self.run_guard())

    def test_config_symlink_and_fifo(self):
        target = self.root / "actual.json"
        self.config.rename(target)
        self.config.symlink_to(target)
        self.assert_denied(self.run_guard())
        self.config.unlink()
        os.mkfifo(self.config, 0o600)
        self.assert_denied(self.run_guard())

    def test_config_missing_malformed_oversized_and_bad_allowlist(self):
        for value in [
            {},
            {"allowed_ips": []},
            {"allowed_ips": SOURCE},
            {"allowed_ips": ["192.0.2.0/24"]},
            {"allowed_ips": ["example.test"]},
            {"allowed_ips": [True]},
            {"allowed_ips": [" 192.0.2.10"]},
            {"allowed_ips": [SOURCE], "extra": True},
        ]:
            with self.subTest(value=value):
                self.write_config(value)
                self.assert_denied(self.run_guard())
        for raw in ["{bad json", " " * 16385]:
            self.config.write_text(raw)
            self.assert_denied(self.run_guard())
        self.config.unlink()
        self.assert_denied(self.run_guard())

    def test_config_wrong_owner_is_denied_before_exec(self):
        runner = RUNNER.replace(
            'module["os"].execve = fake_exec',
            "\n".join(
                [
                    'real_fstat = module["os"].fstat',
                    "def wrong_owner(fd):",
                    "    import types",
                    "    info = real_fstat(fd)",
                    "    return types.SimpleNamespace(st_mode=info.st_mode,",
                    "        st_uid=os.getuid()+1, st_size=info.st_size)",
                    'module["os"].fstat = wrong_owner',
                    'module["os"].execve = fake_exec',
                ]
            ),
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", runner, str(self.script)],
            env={
                "SSH_CONNECTION": CONNECTION,
                "SSH_ORIGINAL_COMMAND": "scp -t /backup",
            },
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        self.assert_denied(result)

    def test_pythonpath_poison_is_not_imported_under_isolation(self):
        marker = self.root / "poisoned"
        # sitecustomize executes automatically without -I; json shadows the stdlib.
        for name in ["sitecustomize.py", "json.py"]:
            (self.root / name).write_text(
                f'open({str(marker)!r}, "w").write("poison")\nraise SystemExit(91)\n'
            )
        result = self.run_guard(extra_env={"PYTHONPATH": str(self.root)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())

    def test_runtime_requires_isolated_python(self):
        result = subprocess.run(
            [sys.executable, str(self.script)],
            env={},
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        self.assert_denied(result)
        self.assertIn("isolated Python", result.stderr)


if __name__ == "__main__":
    unittest.main()
