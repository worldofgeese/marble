#!/usr/bin/env python3
"""List releases for at most one item on Mother. No downloads."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ORDER_TIMEOUT = 3700

STATE = Path("/srv/marble/state/tdarr-recovery-search.json")
RUNNER = ("$HOME/tdarr-p2-reconcile-wvng9zg7/search-64ab785/"
          "tdarr/acquisition/recovery_runner.py")
INVENTORY = "/volume1/homes/taohansen/docker/tdarr/recovery-inventory-a7fce73"
ACCOUNTING = ("$HOME/tdarr-p2-reconcile-wvng9zg7/search-64ab785/"
              "tdarr/acquisition/recovery_search_status.py")
OUTCOMES = {"waiting-for-storage", "waiting-for-idle", "active-operation", "allowance-or-active-operation", "preflight-budget-exhausted", "no-eligible-item",
            "unknown", "blocked", "no-acceptable-release", "backup-required"}


def run(inspect=False):
    mode = "--inspect" if inspect else "--execute --discover"
    command = f'timeout --kill-after=5 3500 python3 -B "{RUNNER}" --inventory-root {INVENTORY} {mode}'
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                            capture_output=True, text=True, timeout=3550)
    allowed = {"waiting-for-idle", "inspection-ready", "allowance-or-cooldown", "no-eligible-item", "preflight-budget-exhausted"} \
        if inspect else OUTCOMES
    outcome = result.stdout.strip()
    if result.returncode or outcome not in allowed:
        raise ValueError("search service requires reconciliation")
    return outcome


def write_state(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tdarr-search-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save(outcome):
    data = {"observed_at": int(time.time()), "outcome": outcome}
    write_state(STATE, data)
    return data


def accounting():
    command = f'timeout --kill-after=5 60 python3 -B "{ACCOUNTING}"'
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                            capture_output=True, text=True, timeout=80)
    if result.returncode:
        raise ValueError("search accounting unavailable")
    data = json.loads(result.stdout)
    counts = ("observed_at", "searches_today", "searches_total",
              "distinct_operations", "active_operations")
    if set(data) != set(counts) | {"daily_limit", "latest_outcomes", "allowance_available_at", "next_cooldown_end"} \
            or any(type(data[k]) is not int or data[k] < 0 for k in counts) \
            or data["daily_limit"] is not None or data["searches_today"] > data["searches_total"] \
            or not isinstance(data["latest_outcomes"], dict) \
            or any(k not in {"pending", "search-refresh-pending", "interactive-ready", "unknown", "backup-required",
                             "blocked", "no-acceptable-release", "grab-pending", "grab-submitted",
                             "grab-unknown", "verified-restoration", "rejected-release", "resolved"}
                   or type(v) is not int or v < 0 for k, v in data["latest_outcomes"].items()) \
            or any(data[k] is not None and (type(data[k]) is not int or data[k] <= 0)
                   for k in ("allowance_available_at", "next_cooldown_end")):
        raise ValueError("invalid search accounting")
    write_state(STATE.with_suffix(".accounting.json"), data)
    return data


def main(args):
    if args == ["--status"]:
        print(STATE.read_text(), end="")
    elif args == ["--inspect"]:
        print(run(inspect=True))
    elif not args:
        outcome = save(run())
        try:
            accounting()
        except (OSError, ValueError, subprocess.SubprocessError):
            print("tdarr search accounting unavailable; previous observation retained", file=sys.stderr)
        print(json.dumps(outcome, sort_keys=True))
    else:
        raise ValueError("unexpected arguments")


if __name__ == "__main__":
    from workflows import deadline
    deadline(ORDER_TIMEOUT)
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        print("tdarr recovery search unavailable; reconcile before retrying", file=sys.stderr)
        sys.exit(1)
