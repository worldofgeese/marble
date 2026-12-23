#!/usr/bin/env python3
"""List releases for at most one item on Mother. No downloads."""
import json
import fcntl
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

ORDER_TIMEOUT = 3700

STATE = Path("/srv/marble/state/tdarr-recovery-search.json")
RUNNER = ("$HOME/.local/share/tdarr-handoffs/20261221-auto-0aacdc4/"
          "tdarr/acquisition/recovery_runner.py")
INVENTORY = "/volume1/homes/taohansen/docker/tdarr/recovery-inventory-a7fce73"
ACCOUNTING = ("$HOME/tdarr-p2-reconcile-wvng9zg7/search-64ab785/"
              "tdarr/acquisition/recovery_search_status.py")
OUTCOMES = {"waiting-for-storage", "waiting-for-idle", "active-operation", "allowance-or-active-operation", "preflight-budget-exhausted", "no-eligible-item",
            "unknown", "blocked", "no-acceptable-release", "backup-required", "fingerprint-pending"}


def run(inspect=False, seconds=3500):
    mode = "--inspect" if inspect else "--execute --discover"
    command = f'timeout --kill-after=5 {seconds} python3 -B "{RUNNER}" --inventory-root {INVENTORY} {mode}'
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                            capture_output=True, text=True, timeout=seconds + 25)
    allowed = {"waiting-for-idle", "inspection-ready", "allowance-or-cooldown", "no-eligible-item", "preflight-budget-exhausted"} \
        if inspect else OUTCOMES
    outcome = result.stdout.strip()
    if result.returncode or outcome not in allowed:
        raise ValueError("search service requires reconciliation")
    return outcome


def write_state(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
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


def discover_window(lock_fd=None):
    """Run read-only listings while there is time; never start a download."""
    deadline = time.monotonic() + 1200
    context = nullcontext(lock_fd) if lock_fd is not None else STATE.with_suffix(".lock").open("a")
    with context as lock:
        try:
            fcntl.flock(lock if isinstance(lock, int) else lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"outcome": "search-cycle-active"}
        outcome = None
        while deadline - time.monotonic() >= 1125:
            outcome = run(seconds=1100)
            saved = save(outcome)
            try:
                accounting()
            except (OSError, ValueError, subprocess.SubprocessError):
                print("tdarr search accounting unavailable; previous observation retained", file=sys.stderr)
            if outcome == "fingerprint-pending":
                time.sleep(15)
                continue
            if outcome not in ("no-acceptable-release", "backup-required", "blocked", "preflight-budget-exhausted"):
                break
        if outcome is None:
            raise ValueError("search window unavailable")
        return saved


def dispatch_window():
    """Keep long work out of the scheduler's short order-tracking lifetime."""
    with STATE.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"outcome": "search-cycle-active"}
        worker = STATE.with_suffix(".worker.json")
        write_state(worker, {"status": "starting", "at": int(time.time())})
        try:
            subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--worker",
                              str(lock.fileno())], pass_fds=(lock.fileno(),), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            write_state(worker, {"status": "failed", "at": int(time.time())})
            raise
        # Closing this copy leaves the inherited lock held by the worker.
        return {"outcome": "search-window-started"}


def prepare_second():
    command = ('d=$(realpath "$HOME/.local/share/tdarr-handoffs/20261221-auto-0aacdc4/tdarr"); '
               'timeout --kill-after=5 200 python3 -B "$d/acquisition/prepare_replacement.py" --prepare-second')
    try:
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                                capture_output=True, text=True, timeout=220)
        status = result.stdout.strip()
        if result.returncode or status not in {"replacement-proposal-ready", "replacement-grant-invalid",
                                               "replacement-authorized-awaiting-route", "no-new-qualified-release",
                                               "second-replacement-needs-reconciliation", "waiting-for-idle"}:
            status = "proposal-unavailable"
    except (OSError, subprocess.SubprocessError):
        status = "proposal-unavailable"
    write_state(STATE.with_suffix(".proposal.json"), {"status": status, "at": int(time.time())})


def worker_window(fd):
    lock = STATE.with_suffix(".lock")
    if not os.path.samestat(os.fstat(fd), lock.stat()):
        raise ValueError("invalid worker lock")
    worker = STATE.with_suffix(".worker.json")
    write_state(worker, {"status": "running", "at": int(time.time())})
    try:
        proposal = threading.Thread(target=prepare_second, daemon=True)
        proposal.start()
        try:
            result = discover_window(fd)
        finally:
            proposal.join(timeout=225)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        failure = {"status": "failed", "at": int(time.time()), "error_type": type(error).__name__}
        write_state(worker, failure)
        write_state(STATE.with_suffix(".worker-failure.json"), failure)
        raise
    write_state(worker, {"status": "completed", "at": int(time.time()), "outcome": result["outcome"]})


def main(args):
    if args == ["--status"]:
        print(STATE.read_text(), end="")
    elif args == ["--inspect"]:
        print(run(inspect=True))
    elif args == ["--worker-status"]:
        print(STATE.with_suffix(".worker.json").read_text(), end="")
    elif len(args) == 2 and args[0] == "--worker":
        worker_window(int(args[1]))
    elif not args:
        print(json.dumps(dispatch_window(), sort_keys=True))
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
