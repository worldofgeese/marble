#!/usr/bin/env python3
"""Scheduled entry point for due read-only retries."""
import runpy
from pathlib import Path
import sys

ORDER_TIMEOUT = 120

if __name__ == "__main__":
    from workflows import deadline
    deadline(ORDER_TIMEOUT)
    backlog = runpy.run_path(str(Path(__file__).with_name("tdarr-backlog.py")))
    sys.exit(backlog["main"](["--retry-reads"]))
