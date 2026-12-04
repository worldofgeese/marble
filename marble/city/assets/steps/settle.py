#!/usr/bin/env python3
"""Hand the deploy's restarted units to the settle check (ticket
home-manager-832c.5.4).

The settle step is a `[steps.check]` step: Gas City runs this iteration, closes
it, and then runs `assets/checks/health.py`, a separate process with no
arguments and no step identity in its environment. So this iteration writes
what the check needs to `state/settle-request.json`:

- the change and its pass, for the feedback file;
- the units the deploy restarted, from the deploy step's `marble.units`
  metadata (the derived restart map, which deploy wrote), and how each may be
  acted on, from its `marble.kinds`;
- the change's own check command, from plan.json.

A change whose deploy applied nothing (skipped, failed, undone) has nothing to
settle: the request says so, and the check passes without checking anything.
The Report already names that outcome.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, PASS_DIR, clip, done  # noqa: E402

CITY = Path(os.environ.get("GC_CITY") or "/srv/marble/city")
REQUEST = CITY.parent / "state" / "settle-request.json"


def deploy_record(cid, run=subprocess.run):
    """(deploy result, metadata) of this change's deploy step, from its bead.

    Deploy is the only writer of marble.units, so the check never re-derives the
    restart map from paths it does not have.
    """
    beads_by_id = {}
    for st in ("open", "in_progress", "blocked", "closed"):
        try:
            proc = run(["gc", "ready", "--status", st, "--metadata-field", "marble.step=deploy",
                        "--json", "--limit", "0"], cwd=str(CITY), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            return "unreadable", {}, f"gc ready could not list the deploy beads: {clip(e, 200)}"
        if proc.returncode != 0:
            return "unreadable", {}, f"gc ready could not list the deploy beads: {clip(proc.stderr, 200)}"
        try:
            for b in json.loads(proc.stdout or "[]"):
                beads_by_id[b["id"]] = b
        except ValueError as e:
            return "unreadable", {}, f"gc ready output was not JSON: {clip(e, 200)}"
    try:
        beads = list(beads_by_id.values())
    except ValueError as e:
        return "unreadable", {}, f"bd's deploy list is not JSON: {clip(e, 200)}"
    rows = [
        b for b in beads
        if (b.get("metadata") or {}).get("marble.change") == cid
        and (not PASS or not (b.get("metadata") or {}).get("gc.root_bead_id")
             or (b.get("metadata") or {}).get("gc.root_bead_id") == PASS)
    ]
    rows.sort(key=lambda b: b.get("updated_at") or "")
    applied = [b for b in rows if (b.get("metadata") or {}).get("marble.result") == "applied"]
    if applied:
        return "applied", applied[-1].get("metadata") or {}, None
    return (rows[-1].get("metadata") or {}).get("marble.result") if rows else "missing", {}, None


def write_request(request):
    """Write the request where the check reads it, atomically."""
    REQUEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = REQUEST.with_name(REQUEST.name + ".tmp")
    tmp.write_text(json.dumps(request, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, REQUEST)


def main():
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")
    if not cid:
        return done("fail", "The settle step has no marble.change metadata.")
    try:
        change = next(c for c in json.loads((PASS_DIR / "plan.json").read_text())["changes"]
                      if c["change_id"] == cid)
    except (OSError, ValueError, StopIteration, KeyError) as e:
        return done("fail", f"Change {cid!r} is not in plan.json: {e}")

    result, meta, error = deploy_record(cid)
    if error:
        return done("fail", f"{change['title']}: {error}")
    units = meta.get("marble.units", "").split()
    try:
        kinds = json.loads(meta.get("marble.kinds") or "{}")
    except ValueError:
        kinds = {}
    request = {"change": cid, "pass": PASS, "pass_dir": str(PASS_DIR), "deploy": result,
               "units": units, "kinds": kinds, "check": change.get("check", ""),
               "written": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        write_request(request)
    except OSError as e:
        return done("fail", f"{change['title']}: could not write {REQUEST}: {clip(e, 200)}")

    if result != "applied":
        done("pass", f"{change['title']}: nothing to settle, the deploy is {result}.",
             {"marble.settle": "skipped", "marble.units": ""})
    done("pass", f"{change['title']}: the settle check reads {len(units)} restarted units"
                 f" from {REQUEST}.",
         {"marble.settle": "requested", "marble.units": " ".join(units)})


if __name__ == "__main__":
    main()
