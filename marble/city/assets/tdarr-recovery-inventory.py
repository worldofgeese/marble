#!/usr/bin/env python3
"""Refresh the read-only NAS recovery census and retain its public counts."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

REMOTE = 'timeout --kill-after=5 200 python3 -B "$HOME/docker/tdarr/recovery-inventory-9d7d9e2/run_recovery_inventory.py"'
STATE = Path(os.environ.get("MARBLE_TDARR_INVENTORY_STATE") or
             "/srv/marble/state/tdarr-recovery-inventory.json")
STATUSES = {"identity-review", "prior-review", "probe-required", "unmonitored",
            "duplicate-review", "observation-required", "missing-review", "blocked",
            "operation-review", "cooldown", "no-release", "downloaded",
            "awaiting-verification", "restored", "proven", "outside-screen-review",
            "preflight-required"}


def validate(value):
    if not isinstance(value, dict) or not set(value) <= STATUSES or any(
            type(n) is not int or n < 0 for n in value.values()) or sum(value.values()) != 2692:
        raise ValueError("invalid historical counts")
    return value


def main():
    if sys.argv[1:] == ["--status"]:
        print(STATE.read_text(), end="")
        return
    if sys.argv[1:]:
        raise ValueError("unexpected arguments")
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                             "mother", REMOTE], capture_output=True, text=True, timeout=215)
    if result.returncode:
        raise ValueError("NAS census failed")
    counts = validate(json.loads(result.stdout))
    import time
    data = {"observed_at": int(time.time()), "summary": counts}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE.parent, prefix=".tdarr-inventory-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, STATE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print(json.dumps(data, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError):
        print("tdarr recovery inventory unavailable; previous observation retained", file=sys.stderr)
        sys.exit(1)
