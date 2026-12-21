#!/usr/bin/env python3
"""Print the path of a clone, as the one locator names it (ADR-0015 step 5).

    python3 /srv/marble/city/assets/clone-path.py marble   # Marble's own clone
    python3 /srv/marble/city/assets/clone-path.py state    # the state repo's clone

Prompts and formulas name a clone through this script, never by a written-out
path: until step 6 of ADR-0015 both are one directory, after it they are two.
A path under `marble/` is in Marble's clone; every other path is in the state
clone.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from marble_core.adapters.state_repo import LOCATION, MARBLE_SRC  # noqa: E402

CLONES = {"marble": MARBLE_SRC, "state": LOCATION.clone}


def main(argv):
    if len(argv) != 1 or argv[0] not in CLONES:
        print(f"usage: clone-path.py {'|'.join(sorted(CLONES))}", file=sys.stderr)
        return 2
    print(CLONES[argv[0]])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
