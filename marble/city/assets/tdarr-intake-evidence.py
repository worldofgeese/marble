#!/usr/bin/env python3
"""Schedule unsigned intake evidence preparation without authorizing media work."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ORDER_TIMEOUT = 1200

STATE = Path("/srv/marble/state/tdarr-intake-evidence.json")
ROOT = "$HOME/tdarr-p2-reconcile-wvng9zg7"
INTAKE = "/volume1/homes/taohansen/docker/tdarr/recovery-inventory-a7fce73"
STATUSES = {"stability-pending", "review-required", "duplicate-review", "awaiting-authorized-review"}


def run():
    command = (f'd=$(realpath "{ROOT}"); timeout --kill-after=5 1100 python3 -B '
               f'"$HOME/.local/share/tdarr-handoffs/20261221-auto-0aacdc4/tdarr/acquisition/intake_evidence.py" --intake-root {INTAKE} --state-root "$d/intake-evidence-463826d/state"')
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                            capture_output=True, text=True, timeout=1150)
    if result.returncode:
        raise ValueError("intake evidence unavailable")
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or set(data) != {"run", "coverage"}:
        raise ValueError("invalid evidence status")
    for field in ("run", "coverage"):
        counts = data[field]
        if not isinstance(counts, dict) or not set(counts) <= STATUSES or any(
                type(v) is not int or v < 0 for v in counts.values()):
            raise ValueError("invalid evidence counts")
    if sum(data["run"].values()) > 12:
        raise ValueError("invalid evidence batch")
    return data


def save(data):
    fd, tmp = tempfile.mkstemp(dir=STATE.parent, prefix=".tdarr-intake-evidence-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(dict(data, observed_at=int(time.time())), stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, STATE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


if __name__ == "__main__":
    from workflows import deadline
    deadline(ORDER_TIMEOUT)
    try:
        if sys.argv[1:] == ["--status"]:
            print(STATE.read_text(), end="")
        elif not sys.argv[1:]:
            data = run()
            save(data)
            print(json.dumps(data, sort_keys=True))
        else:
            raise ValueError("unexpected arguments")
    except (OSError, ValueError, subprocess.SubprocessError):
        print("tdarr intake evidence unavailable", file=sys.stderr)
        sys.exit(1)
