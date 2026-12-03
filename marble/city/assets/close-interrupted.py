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

The whole run fits the order's timeout (bead home-manager-832c.11.13): each
call is bounded to CALL_TIMEOUT and all of them to ORDER_TIMEOUT through
workflows.deadline(). A call that times out or fails costs only its own
workflow: the loop goes on to the next, and a workflow the deadline left no
time for is named on stderr, so one hung `gc convoy delete` cannot leave the
later passes open, which is the situation this order exists to fix.
"""
import subprocess
import sys
from datetime import datetime, timezone

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import deadline, run, time_left, workflows  # noqa: E402

ORDER_TIMEOUT = 120  # orders/close-interrupted.toml timeout
CALL_TIMEOUT = 30  # one bd update or convoy delete; a healthy one takes seconds
# Below this, a workflow is not started: its two calls could not both finish.
MIN_LEFT = 2


def why(e):
    if isinstance(e, subprocess.TimeoutExpired):
        return f"no answer within {e.timeout:.0f} s"
    if isinstance(e, subprocess.CalledProcessError):
        return (e.stderr or "").strip()[-200:] or f"exit {e.returncode}"
    return f"{type(e).__name__}: {e}"[:200]


def main():
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    closed, failed = [], []
    for bead, name in workflows():
        root = bead["id"]
        left = time_left()
        if left is not None and left < MIN_LEFT:
            failed.append(f"{name} {root}: not tried, the order's {ORDER_TIMEOUT} s ran out")
            continue
        try:
            run("gc", "bd", "update", root, "--set-metadata", "marble.outcome=interrupted",
                "--set-metadata", f"marble.notes=Closed as interrupted when the factory started at {now}.",
                timeout=CALL_TIMEOUT)
            run("gc", "convoy", "delete", root, "--force", timeout=CALL_TIMEOUT)
            closed.append(f"{name} {root}")
        except (subprocess.SubprocessError, OSError) as e:
            failed.append(f"{name} {root}: {why(e)}")
    print(f"close-interrupted: closed {len(closed)}" + (": " + ", ".join(closed) if closed else ""))
    for line in failed:
        print(f"close-interrupted: cannot close {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
