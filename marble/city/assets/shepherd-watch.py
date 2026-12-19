#!/usr/bin/env python3
"""Watch Marble's shepherd round (ticket #1108, spec #1104 §4 and §8).

Every 2 minutes: a round on Go that hit Go's limit moves to the free
DeepSeek V4.1 Flash on Zen for 5 hours, and a round open longer than its time
limit is ended (assets/shepherd.py watch)."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True  # no __pycache__ in the city
import shepherd  # noqa: E402
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 120  # orders/shepherd-watch.toml timeout


def main():
    try:
        for line in shepherd.watch(shepherd.now_utc()):
            print(f"shepherd-watch: {line}")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f"shepherd-watch: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
