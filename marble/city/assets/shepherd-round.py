#!/usr/bin/env python3
"""Start Marble's hourly shepherd round (ticket #1108, spec #1104 §4).

The shepherd-round order runs this every 5 minutes. A round is due once an
hour, and early when loving-kypris has rebooted after its nightly update or
new topgrade results came in. It never starts a round while one is open. The
round bead's description is the sensor digest (assets/shepherd.py)."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True  # no __pycache__ in the city
import shepherd  # noqa: E402
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 240  # orders/shepherd-round.toml timeout


def main():
    try:
        print(f"shepherd-round: {shepherd.start_round(shepherd.now_utc())}")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f"shepherd-round: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
