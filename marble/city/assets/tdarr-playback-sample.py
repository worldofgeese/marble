#!/usr/bin/env python3
"""Sample two pre-bound Android TV fixtures without starting playback."""
import subprocess
import sys

ORDER_TIMEOUT = 90
COMMAND = ('d=$(realpath "$HOME/tdarr-p2-reconcile-wvng9zg7") && '
           'timeout --kill-after=5 50 python3 -B '
           '"$d/playback-a263297/tdarr/acquisition/playback_sample.py" "$d/playback21"')


if __name__ == "__main__":
    from workflows import deadline
    deadline(ORDER_TIMEOUT)
    if sys.argv[1:]:
        sys.exit("no arguments expected")
    try:
        subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother", COMMAND],
                       check=True, timeout=70, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        sys.exit("Android TV sampling unavailable")
