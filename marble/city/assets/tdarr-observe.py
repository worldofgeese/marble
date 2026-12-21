#!/usr/bin/env python3
"""Short read-only checks share the inventory reader, with a shorter deadline."""
import runpy
import subprocess
import sys
from pathlib import Path

ORDER_TIMEOUT = 180

if __name__ == "__main__":
    from workflows import deadline
    deadline(ORDER_TIMEOUT)
    if sys.argv[1:] not in (["--intake"], ["--probe"]):
        sys.exit("expected --intake or --probe")
    inventory = runpy.run_path(str(Path(__file__).with_name("tdarr-recovery-inventory.py")))
    try:
        inventory["main"]()
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("tdarr observation unavailable, previous counts retained")
