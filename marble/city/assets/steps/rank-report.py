#!/usr/bin/env python3
"""Put the pass's one ranking sentence on the pass's root bead
(bead home-manager-832c.10.11).

The sentence itself lives in assets/steps/report.py, next to the maintenance
report that prints it, so the city says the same thing about a ranking wherever
it mentions one.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import PASS, PASS_DIR, done  # noqa: E402

import report  # noqa: E402
import workflows  # noqa: E402


def main():
    line = report.ranking_line(PASS_DIR)
    if not line:
        done("skipped", "This pass produced no ranking, so there is nothing to report.")
    workflows.run("gc", "bd", "update", PASS, "--set-metadata", f"marble.notes={line}")
    done("pass", line)


if __name__ == "__main__":
    main()
