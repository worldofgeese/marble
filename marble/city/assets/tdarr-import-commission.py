#!/usr/bin/env python3
"""Dispatch one guarded Tdarr import cycle on Mother."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ORDER_TIMEOUT = 1200
STATE = Path("/srv/marble/state/tdarr-import-commission.json")
STATUSES = {
    "route-verification-held",
    "awaiting-qualified-playback", "awaiting-qualified-dispatch", "waiting-for-safe-window",
    "prepared-one", "imports-held", "no-eligible-import", "queued-one", "postcheck-complete",
    "waiting-for-stage", "stage-requires-reconciliation", "waiting-for-verification-retry",
    "native-submitted", "technical-check-complete",
    "discovery-submitted", "waiting-for-discovery",
    "renewed-one", "waiting-for-idle", "quarantine-requires-review",
    "held-unowned-queue", "renewed-unowned-queue",
}


def run():
    # Only the detached worker calls this, after inheriting the exclusive lock.
    # Keep the six-hour verification budget separate from the dispatch deadline.
    worker_seconds = 6 * 3600
    command = ('d=$(realpath "$HOME/.local/share/tdarr-handoffs/20261221-auto-0aacdc4/tdarr") || exit 1; '
               f'timeout --kill-after=5 {worker_seconds} python3 -B "$d/acquisition/commission_safe.py" --cycle')
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", command],
                            capture_output=True, text=True, timeout=worker_seconds + 30)
    status = result.stdout.strip()
    if result.returncode or status not in STATUSES:
        raise ValueError("import cycle unavailable")
    return status


def save(data):
    # A worker restart or a maintenance-only pass cannot clear a safety alert.
    outcome = data.get("outcome")
    if outcome == "route-verification-held":
        data = dict(data, route_held=True)
    elif outcome not in {"queued-one", "postcheck-complete", "prepared-one", "no-eligible-import"}:
        if STATE.is_file() and json.loads(STATE.read_text()).get("route_held") is True:
            data = dict(data, route_held=True)
    fd, tmp = tempfile.mkstemp(dir=STATE.parent, prefix=".tdarr-import-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(dict(data, at=int(time.time())), stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, STATE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def dispatch():
    with STATE.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "import-cycle-active"
        save({"status": "starting"})
        try:
            subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()),
                              "--worker", str(lock.fileno())],
                             pass_fds=(lock.fileno(),), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            save({"status": "failed"})
            raise
        return "import-cycle-started"


def worker(fd):
    if not os.path.samestat(os.fstat(fd), STATE.with_suffix(".lock").stat()):
        raise ValueError("invalid worker lock")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    save({"status": "running"})
    try:
        outcome = run()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        save({"status": "failed", "error_type": type(error).__name__})
        raise
    save({"status": "completed", "outcome": outcome})


if __name__ == "__main__":
    from workflows import deadline
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--worker":
            worker(int(sys.argv[2]))
        elif len(sys.argv) == 1:
            deadline(ORDER_TIMEOUT)
            print(dispatch())
        elif sys.argv[1:] == ["--status"]:
            print(STATE.read_text(), end="")
        else:
            raise ValueError("unexpected arguments")
    except (OSError, ValueError, subprocess.SubprocessError):
        print("tdarr import cycle unavailable", file=sys.stderr)
        sys.exit(1)
