#!/usr/bin/env python3
"""Short read-only checks share the inventory reader, with a shorter deadline."""
import runpy
import subprocess
import sys
from pathlib import Path

ASSETS = Path(__file__).resolve().parent
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))
from marble_core.adapters.ssh_peer import SshPeerAdapter

ORDER_TIMEOUT = 180
PEER = SshPeerAdapter(connect_timeout=10)


def dispatch_cohort():
    """Wake the existing read-only scanner independently of long imports."""
    command = ('cd "$HOME/.local/share/tdarr-handoffs/20261221-auto-0aacdc4/tdarr/acquisition" '
               '&& timeout --kill-after=5 20 python3 -B -c "import cohort_scan; cohort_scan.dispatch()"')
    return PEER.run("mother", command, timeout=25, slack=2).ok


if __name__ == "__main__":
    from workflows import deadline
    deadline(ORDER_TIMEOUT)
    if sys.argv[1:] not in (["--intake"], ["--probe"]):
        sys.exit("expected --intake or --probe")
    if sys.argv[1:] == ["--probe"] and not dispatch_cohort():
        print("historical scan dispatch unavailable", file=sys.stderr)
    inventory = runpy.run_path(str(Path(__file__).with_name("tdarr-recovery-inventory.py")))
    try:
        inventory["main"]()
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("tdarr observation unavailable, previous counts retained")
