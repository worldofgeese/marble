"""The pass's fan-out wiring, shared by plan.py, migrations.py and
migrations-wait.py.

A formula can't name the fan-out step the compiler adds (plan-fanout), so a
step makes the pass's later step depend on it at run time (`bd dep add`)
before it closes. migrations.py and migrations-wait.py used to load all of
plan.py, and with it the 1,600 lines of checks/classify.py, for these few
lines (architecture review candidate 12).
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS  # noqa: E402

CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])
MIGRATIONS = "migrations.json"  # plan.py writes it; migrations.py reads it


def verify_after_fanout():
    wait_for_fanout("verify")


def wait_for_fanout(step, need_fanout=True, bond=None):
    """Make the pass's `step` bead wait for every fan-out bead there is now, or,
    given a bond, for those that expand that formula (gc.bond) only: the
    migrations step has a fan-out of its own, and waiting on it would be a cycle.
    Returns how many it waits for."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import workflows
    beads = workflows.list_beads(f"gc.root_bead_id={PASS}", statuses=workflows.ALL_STATUSES, timeout=60)
    meta = lambda b: b.get("metadata") or {}  # noqa: E731
    verify_beads = [b for b in beads if meta(b).get("marble.step") == step]
    fanout = [b["id"] for b in beads if meta(b).get("gc.kind") == "fanout"
              and (bond is None or meta(b).get("gc.bond") == bond)]
    if not verify_beads or (need_fanout and not fanout):
        raise RuntimeError(f"{step} {[b['id'] for b in verify_beads]} or the fan-out {fanout} is missing")
    for vb in verify_beads:
        existing = {d.get("depends_on_id") for d in (vb.get("dependencies") or [])
                    if isinstance(d, dict) and d.get("type") == "blocks"}
        for f in fanout:
            if f in existing:
                continue
            subprocess.run(["gc", "bd", "dep", "add", vb["id"], f], cwd=CITY, capture_output=True, text=True,
                           timeout=60, check=True)
    return len(fanout)
