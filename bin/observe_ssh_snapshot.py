"""Project installed SSH key dates on the monitored host without exporting key material."""

from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import subprocess


KEY_TYPES = {
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
    "ssh-ed25519-cert-v01@openssh.com", "ssh-rsa-cert-v01@openssh.com",
    "ecdsa-sha2-nistp256-cert-v01@openssh.com", "ecdsa-sha2-nistp384-cert-v01@openssh.com",
    "ecdsa-sha2-nistp521-cert-v01@openssh.com", "sk-ssh-ed25519-cert-v01@openssh.com",
    "sk-ecdsa-sha2-nistp256-cert-v01@openssh.com",
}
FINGERPRINT = r"SHA256:[A-Za-z0-9+/]{43}"
ACCEPTED_KEY = re.compile(r"Accepted publickey for (\S+) from \S+ port \d+ ssh2: \S+ (" + FINGERPRINT + r")(?:\s|$)")


def utc_date(value):
    """Accept only a valid calendar date in YYYY-MM-DD form."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return ""


def creation_dates(filename, owner):
    """Read optional generation records from a private file owned by the SSH account."""
    try:
        with os.fdopen(os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as records:
            info = os.fstat(records.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077:
                return {}
            contents = records.read(65_537)
        value = json.loads(contents) if len(contents) <= 65_536 else None
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def recent_usage(journal, username):
    """Keep the latest date of a successful public-key authentication for this account."""
    latest = {}
    for line in journal.splitlines():
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("MESSAGE"), str):
                continue
            accepted = ACCEPTED_KEY.match(event["MESSAGE"])
            if not accepted or accepted[1] != username:
                continue
            when = datetime.fromtimestamp(int(event["__REALTIME_TIMESTAMP"]) // 1_000_000, timezone.utc)
        except (ValueError, KeyError, TypeError, OSError, OverflowError):
            continue
        key = accepted[2]
        day = when.date().isoformat()
        latest[key] = max(day, latest.get(key, ""))
    return latest


def read_usage(username):
    """Read a bounded slice of the authentication journal through existing host permissions."""
    try:
        scan = subprocess.run(
            ["journalctl", "--no-pager", "--since", "30 days ago", "--lines=2500",
             "--output=json", "--output-fields=MESSAGE", "_COMM=sshd", "+", "_COMM=sshd-session"],
            capture_output=True, text=True, errors="replace", timeout=5,
        )
        return recent_usage(scan.stdout, username) if scan.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError):
        return {}


def key_fields(line):
    """Select just the algorithm and public blob after any authorized_keys options."""
    try:
        tokens = shlex.shlex(line, posix=True)
        tokens.whitespace_split = True
        algorithm = next(tokens, "")
        if algorithm not in KEY_TYPES:
            algorithm = next(tokens, "")
        encoded = next(tokens, "") if algorithm in KEY_TYPES else ""
    except ValueError:
        return "", ""
    return algorithm, encoded


def key_fingerprint(algorithm, encoded):
    """Use the host OpenSSH implementation to identify a key or certificate."""
    identification = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", "-"],
                                    input=f"{algorithm} {encoded}\n", text=True,
                                    capture_output=True, timeout=1)
    fields = identification.stdout.split()
    if identification.returncode == 0 and len(fields) >= 2 and re.fullmatch(FINGERPRINT, fields[1]):
        return fields[1]
    return ""


def snapshot(lines, created, used):
    """Return key algorithms and dates for up to 60 distinct installed keys."""
    rows = []
    seen = set()
    candidates = 0
    for line in lines.splitlines():
        algorithm, encoded = key_fields(line)
        if not re.fullmatch(r"[A-Za-z0-9+/]{16,16384}={0,2}", encoded):
            continue
        candidates += 1
        fingerprint = key_fingerprint(algorithm, encoded)
        identity = (algorithm, fingerprint)
        if fingerprint and identity not in seen:
            seen.add(identity)
            rows.append({"key_type": algorithm, "created_on": utc_date(created.get(fingerprint)),
                         "last_used_on": used.get(fingerprint, "")})
        if len(rows) == 60:
            break
        if candidates == 120:
            raise SystemExit("SSH key inventory exceeds the validation limit")
    return rows


def main():
    """Read the current SSH account inventory and write its bounded projection."""
    account = pwd.getpwuid(os.getuid())
    directory = Path(account.pw_dir) / ".ssh"
    try:
        with (directory / "authorized_keys").open(encoding="utf-8", errors="replace") as keys:
            authorized = keys.read(1_048_577)
    except FileNotFoundError:
        authorized = ""
    if len(authorized) > 1_048_576:
        raise SystemExit("SSH key inventory exceeds the read limit")
    created = creation_dates(directory / "observe_key_creation_dates.json", account.pw_uid)
    used = read_usage(account.pw_name) if authorized else {}
    print(json.dumps(snapshot(authorized, created, used), separators=(",", ":")))


if __name__ == "__main__":
    main()
