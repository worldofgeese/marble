#!/usr/bin/env python3
"""Remove the unconfirmed-nudge markers that dead sessions leave behind (bead
home-manager-k79c).

Gas City 1.5.1's tmux transport writes .gc/sessions/<session>/
nudge-unconfirmed.log (and startup-nudge-unconfirmed.log) whenever it cannot
confirm a nudge was delivered. The opencode provider family has no busy-state
indicator, so that is nearly every nudge. Nothing removes the file when the
session closes, and `gc session prune` never touches these directories, so
`gc doctor`'s nudge-unconfirmed advisory (internal/doctor/
checks_nudge_unconfirmed.go: a warning while any session directory holds one
of the two files) grows by one wisp session at a time, forever: 214 on
2026-11-30, 236 on 2026-12-01, every one a session long gone. Upstream fixed
only the doctor's path (76a06b2327), not the leak.

The nudge-marker-sweep order runs this every 30 minutes, with no model. It
removes a marker only when the session is not in `gc session list --state all
--json`, the store's own record of every session it knows, and the marker is
older than MIN_AGE, so a session that is starting as the list is read keeps
its marker. Then it removes the session's directory if, and only if, that left
it empty (os.rmdir), so a start-stderr.log or anything else is kept. A live
session's marker is the doctor's to report: it is never touched. If the list
cannot be read, nothing is removed.
"""
import json
import os
import sys
import time

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import CITY, deadline, run  # noqa: E402
from exitcodes import EX_OK, EX_REFUSED  # noqa: E402

# The two files checks_nudge_unconfirmed.go reads.
MARKERS = ("nudge-unconfirmed.log", "startup-nudge-unconfirmed.log")
SESSIONS = CITY / ".gc" / "sessions"  # citylayout.SessionDiagnosticsDir
MIN_AGE = 10 * 60  # seconds
ORDER_TIMEOUT = 120  # orders/nudge-marker-sweep.toml timeout
LIST_TIMEOUT = 30


def known_sessions():
    """Every name the store knows a session by, of any state.

    Raises ValueError when the listing has no sessions array, so a changed or
    broken output removes nothing instead of everything."""
    listing = json.loads(run("gc", "session", "list", "--state", "all", "--json",
                             timeout=LIST_TIMEOUT) or "null")
    rows = listing.get("sessions") if isinstance(listing, dict) else None
    if not isinstance(rows, list):
        raise ValueError("gc session list --json has no sessions array")
    names = set()
    for row in rows:
        for key in ("session_name", "name", "alias", "id"):
            value = row.get(key) if isinstance(row, dict) else None
            if isinstance(value, str) and value:
                names.add(value)
    return names


def sweep(sessions_dir, live, now):
    """Remove dead sessions' markers; return (removed files, removed dirs)."""
    files = dirs = 0
    try:
        entries = sorted(os.scandir(sessions_dir), key=lambda e: e.name)
    except FileNotFoundError:
        return files, dirs
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False) or entry.name in live:
            continue
        for marker in MARKERS:
            path = os.path.join(entry.path, marker)
            try:
                if now - os.lstat(path).st_mtime < MIN_AGE:
                    continue
                os.unlink(path)
                files += 1
            except FileNotFoundError:
                continue
        try:
            os.rmdir(entry.path)
            dirs += 1
        except OSError:
            pass  # not empty: something else lives there, keep it
    return files, dirs


def main():
    try:
        live = known_sessions()
    except Exception as exc:  # noqa: BLE001 — any failure means remove nothing
        print(f"nudge-marker-sweep: session list unreadable, nothing removed: {exc}",
              file=sys.stderr)
        return EX_REFUSED
    files, dirs = sweep(SESSIONS, live, time.time())
    print(f"nudge-marker-sweep: removed {files} marker(s) and {dirs} empty session "
          f"dir(s); {len(live)} known session(s) kept")
    return EX_OK


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    sys.exit(main())
