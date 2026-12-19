#!/usr/bin/env python3
"""Start Marble's hourly shepherd round (ticket #1108, spec #1104 §4).

The shepherd-round order runs this every 5 minutes. A round is due once an
hour, and early when loving-kypris has rebooted after its nightly update or
new topgrade results came in. It never starts a round while one is open. The
round bead's description is the sensor digest (assets/shepherd.py)."""
import fcntl
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True  # no __pycache__ in the city
import shepherd  # noqa: E402
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 240  # orders/shepherd-round.toml timeout
LOCK = shepherd.STATE_DIR / "shepherd-round.lock"  # a hand-run and the order never both start one


def main():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("shepherd-round: another run holds the lock")
            return 0
        try:
            print(f"shepherd-round: {shepherd.start_round(shepherd.now_utc())}")
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            print(f"shepherd-round: {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
