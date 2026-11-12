#!/usr/bin/env python3
"""Close every pass and request that a restart left open (spec: Forgejo issue
#27, "Maintenance orders and pass formulas"; built in issue #30).

The close-interrupted order runs this at every factory start
(controller.started). Gas City skips an order while an earlier run of it
still has open work, so a pass or request that a reboot or a restart cut
off would hold its order back for good. Each open workflow of a city
formula (formulas/*.toml: the maintenance passes and the requests) gets
marble.outcome=interrupted and is closed with all its beads by
`gc convoy delete --force`, which records gc.outcome=skipped. The next pass
checks whatever the interrupted one changed.
"""
import subprocess
import sys
from datetime import datetime, timezone

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import run, workflows  # noqa: E402

def main():
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    closed, failed = [], []
    for bead, name in workflows():
        root = bead["id"]
        try:
            run("bd", "update", root, "--set-metadata", "marble.outcome=interrupted",
                "--append-notes", f"Closed as interrupted when the factory started at {now}.")
            run("gc", "convoy", "delete", root, "--force")
            closed.append(f"{name} {root}")
        except subprocess.CalledProcessError as e:
            failed.append(f"{name} {root}: {(e.stderr or '').strip()[-200:]}")
    print(f"close-interrupted: closed {len(closed)}" + (": " + ", ".join(closed) if closed else ""))
    for line in failed:
        print(f"close-interrupted: could not close {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
