#!/usr/bin/env python3
"""Forced-command IP boundary for a non-interactive SSH backup key."""

import sys

# Check before other imports. The authorized_keys command MUST also specify -I:
# a check inside a script cannot undo interpreter startup without isolation.
if __name__ == "__main__" and not sys.flags.isolated:
    sys.stderr.write("backup-ip-guard: denied: isolated Python (-I) required\n")
    raise SystemExit(126)

import ipaddress
import json
import os
import pwd
import stat
from pathlib import Path

MAX_CONFIG_BYTES = 16_384
SAFE_PATH = "/usr/bin:/bin"


class Denied(Exception):
    """Invalid connection, configuration, or command. Fail closed."""


def address(raw: str):
    # No CIDR, DNS, scope identifiers, or implicit whitespace normalization.
    if not isinstance(raw, str) or raw != raw.strip() or "%" in raw:
        raise Denied("invalid IP address")
    try:
        parsed = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise Denied("invalid IP address") from exc
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def connection_source(connection: str):
    if not isinstance(connection, str) or len(connection) > 512:
        raise Denied("invalid SSH_CONNECTION")
    fields = connection.split()
    if len(fields) != 4:
        raise Denied("invalid SSH_CONNECTION")
    client_ip, client_port, server_ip, server_port = fields
    source = address(client_ip)
    address(server_ip)
    for port in (client_port, server_port):
        if (
            not port
            or any(char not in "0123456789" for char in port)
            or not 1 <= int(port) <= 65535
        ):
            raise Denied("invalid SSH_CONNECTION port")
    return source


def load_allowed_ips(path: Path):
    # O_NONBLOCK avoids hanging on a FIFO before we can reject non-regular files.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > MAX_CONFIG_BYTES
        ):
            raise Denied(
                "config must be owned by this user, regular, mode 0600, and bounded"
            )
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise Denied("config too large")
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"allowed_ips"}:
        raise Denied("config requires only allowed_ips")
    values = data["allowed_ips"]
    if not isinstance(values, list) or not values:
        raise Denied("allowed_ips must be a non-empty list of exact IP addresses")
    return {address(value) for value in values}


def main() -> int:
    try:
        if not sys.flags.isolated:
            raise Denied("isolated Python (-I) required")
        connection = os.environ.get("SSH_CONNECTION", "")
        source = connection_source(connection)
        allowed = load_allowed_ips(Path(__file__).with_suffix(".json"))
        if source not in allowed:
            raise Denied("source IP is not allowed")
        command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        if not command.strip() or "\0" in command:
            raise Denied("non-interactive original command required")
        account = pwd.getpwuid(os.getuid())
        environment = {
            "PATH": SAFE_PATH,
            "HOME": account.pw_dir,
            "USER": account.pw_name,
            "LOGNAME": account.pw_name,
            "SSH_CONNECTION": connection,
        }
        # Preserve the command verbatim, but never inherit client environment.
        # A shell command is the intended key capability after the IP check.
        os.execve("/bin/sh", ["/bin/sh", "-c", command], environment)
        raise Denied("exec unexpectedly returned")
    except (Denied, OSError, ValueError, TypeError, RecursionError) as exc:
        # Avoid echoing raw config, commands, environment, or private addresses.
        reason = (
            str(exc)
            if isinstance(exc, Denied)
            else "invalid config or execution failure"
        )
        sys.stderr.write(f"backup-ip-guard: denied: {reason}\n")
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
