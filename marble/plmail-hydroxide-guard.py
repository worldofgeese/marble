#!/usr/bin/env python3
"""Fail closed on unsafe plMail Hydroxide artifacts or state without logging it."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


SHA256 = "5fca3a2e36d8385de71f15a5ac9996e45a8ea34433615a571261f8b6588df3f0"
AUTHORIZED = frozenset({"taosabella@protonmail.com", "worldofgeese@proton.me"})


class Unsafe(ValueError):
    pass


def require_path(path, kind, label, mode=None):
    info = path.lstat()
    perms = stat.S_IMODE(info.st_mode)
    if (stat.S_IFMT(info.st_mode) != kind
            or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
            or (perms & 0o022 if mode is None else perms != mode)):
        raise Unsafe(f"unsafe {label} type, owner, group or mode")
    return info


def require_absent(path):
    try:
        path.lstat()  # A dangling symlink is also a collision.
    except FileNotFoundError:
        return
    raise Unsafe("destination already exists")


def authorized(output):
    """Accept only the exact status shape naming authorized accounts."""
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        return False
    lines = text.splitlines()
    header = re.fullmatch(r"(\d+) logged in user\(s\):", lines[0]) if lines else None
    if header is None:
        return False
    accounts = []
    for line in lines[1:]:
        if not line.startswith("- "):
            return False
        accounts.append(line[2:])
    return (bool(accounts) and int(header.group(1)) == len(accounts)
            and set(accounts) <= AUTHORIZED and len(set(accounts)) == len(accounts))


def check(home, action):
    for directory in (home, home / ".local", home / ".local/libexec",
                      home / ".local/share"):
        require_path(directory, stat.S_IFDIR, "artifact/state parent")
    bin_dir = home / ".local/libexec/hydroxide-v0.2.33"
    require_path(bin_dir, stat.S_IFDIR, "artifact directory", 0o700)
    binary = bin_dir / "hydroxide"
    require_path(binary, stat.S_IFREG, "binary", 0o700)
    if not os.access(binary, os.X_OK):
        raise Unsafe("binary is not executable")
    with binary.open("rb") as artifact:
        if hashlib.file_digest(artifact, "sha256").hexdigest() != SHA256:
            raise Unsafe("binary checksum mismatch")

    bridge = home / ".local/share/plmail-hydroxide"
    legacy = home / ".config"
    require_path(bridge, stat.S_IFDIR, "dedicated XDG root", 0o700)
    source = bridge
    if action != "start":
        require_path(legacy, stat.S_IFDIR, "legacy XDG root")
        if action == "to-bridge":
            source, target = legacy, bridge
        else:
            target = legacy
        require_absent(target / "hydroxide")
        if action == "to-bridge" and any(target.iterdir()):
            raise Unsafe("dedicated XDG root must be empty")

    state = source / "hydroxide"
    directory = require_path(state, stat.S_IFDIR, "Hydroxide state directory", 0o700)
    auth = require_path(state / "auth.json", stat.S_IFREG, "auth file", 0o600)
    if not auth.st_size:
        raise Unsafe("empty or unexpected Hydroxide state")
    # Hydroxide keeps one message cache per account beside auth.json.
    for entry in state.iterdir():
        if entry.name == "auth.json":
            continue
        if not entry.name.endswith(".db"):
            raise Unsafe("empty or unexpected Hydroxide state")
        info = require_path(entry, stat.S_IFREG, "message cache")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise Unsafe("unsafe message cache type, owner, group or mode")

    if action != "start":
        if directory.st_dev != target.stat().st_dev:
            raise Unsafe("migration must stay on the same filesystem")
        status = subprocess.run(
            [str(binary), "status"], env={"XDG_CONFIG_HOME": str(source)},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
        if status.returncode or status.stderr or not authorized(status.stdout):
            raise Unsafe("local status did not confirm only authorized accounts")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "to-bridge", "to-legacy"))
    args = parser.parse_args()
    try:
        check(Path.home(), args.action)
    except Unsafe as exc:
        print(f"Hydroxide preflight refused: {exc}.", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, subprocess.SubprocessError):
        print("Hydroxide preflight refused: unable to verify artifact or private state.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
