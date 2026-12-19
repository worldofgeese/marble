#!/usr/bin/env python3
"""Run at most one protected, budgeted Tdarr recovery search on Mother."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

STATE = Path("/srv/marble/state/tdarr-recovery-search.json")
RUNNER = ("$HOME/tdarr-p2-reconcile-wvng9zg7/bounded-search-c15853a/"
          "tdarr/acquisition/recovery_runner.py")
INVENTORY = "/volume1/homes/taohansen/docker/tdarr/recovery-inventory-a7fce73"
OUTCOMES = {"allowance-or-active-operation", "preflight-budget-exhausted", "no-eligible-episode",
            "unknown", "blocked", "no-acceptable-release", "interactive-ready"}


def run(inspect=False):
    mode = "--inspect" if inspect else "--execute"
    command = f'timeout --kill-after=5 3500 python3 -B "{RUNNER}" --inventory-root {INVENTORY} {mode}'
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                            capture_output=True, text=True, timeout=3550)
    allowed = {"inspection-ready", "allowance-or-cooldown", "no-eligible-episode", "preflight-budget-exhausted"} \
        if inspect else OUTCOMES
    outcome = result.stdout.strip()
    if result.returncode or outcome not in allowed:
        raise ValueError("search service requires reconciliation")
    return outcome


def save(outcome):
    data = {"observed_at": int(time.time()), "outcome": outcome}
    fd, tmp = tempfile.mkstemp(dir=STATE.parent, prefix=".tdarr-search-")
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
    return data


def main(args):
    if args == ["--status"]:
        print(STATE.read_text(), end="")
    elif args == ["--inspect"]:
        print(run(inspect=True))
    elif not args:
        print(json.dumps(save(run()), sort_keys=True))
    else:
        raise ValueError("unexpected arguments")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        print("tdarr recovery search unavailable; reconcile before retrying", file=sys.stderr)
        sys.exit(1)
