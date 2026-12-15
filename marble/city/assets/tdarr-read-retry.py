#!/usr/bin/env python3
"""Scheduled entry point for due read-only retries."""
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    os.execv(sys.executable, [sys.executable, "-B",
                             str(Path(__file__).with_name("tdarr-backlog.py")), "--retry-reads"])
