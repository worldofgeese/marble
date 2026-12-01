#!/usr/bin/env python3
"""The push step of marble-change (bead home-manager-832c.5.8.1): guard the
change and push it to main, in its own step budget. The guards, the backup
gate and the push live in deploy.py (push_main), beside the deploy step that
installs what this step pushed, so both read one restart map and one record.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deploy  # noqa: E402

if __name__ == "__main__":
    deploy.push_main()
