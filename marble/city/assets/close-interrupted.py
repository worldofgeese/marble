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
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

CITY = Path(__file__).resolve().parent.parent


def run(*args):
    return subprocess.run(args, cwd=CITY, check=True, capture_output=True, text=True,
                          timeout=90).stdout


def open_workflows(formulas):
    out = run("bd", "list", "--json", "--status", "open,in_progress,blocked",
              "--metadata-field", "gc.kind=workflow", "--limit", "0").strip()
    for bead in json.loads(out) if out else []:
        meta = bead.get("metadata") or {}
        name = meta.get("gc.formula_name") or meta.get("gc.formula")
        if meta.get("gc.kind") == "workflow" and name in formulas:
            yield bead["id"], name


def main():
    formulas = {p.stem for p in (CITY / "formulas").glob("*.toml")}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    closed, failed = [], []
    for root, name in open_workflows(formulas):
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
