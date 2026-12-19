#!/usr/bin/env python3
"""Make the migrations step wait for this pass's changes (#1114).

Marble runs a migration alone (ADR-0014): no change deploys while a database
moves. plan.py's marble-change fan-out exists once plan has closed, so this
step, which needs plan, makes the migrations step wait for it, the way
plan.verify_after_fanout() makes verify wait. It waits for the marble-change
fan-out only (gc.bond), never the migrations step's own, which would be a
cycle. A pass with no migration waits for nothing. It writes WAITED when the
wait is in place: the migrations step runs once this step closes, pass or fail,
and hands on no migration without it."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, done  # noqa: E402

WAITED = "migrations-wait.json"


def _plan():
    spec = importlib.util.spec_from_file_location("marble_plan_step", Path(__file__).with_name("plan.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    plan = _plan()
    try:
        migrations = json.loads((PASS_DIR / plan.MIGRATIONS).read_text()).get("migrations") or []
    except FileNotFoundError:
        migrations = []
    except (OSError, ValueError, AttributeError) as e:
        done("fail", f"{plan.MIGRATIONS} is not readable: {e}")
    if not migrations:
        done("pass", "No migrations; nothing waits.")
    try:
        waits = plan.wait_for_fanout("migrations", need_fanout=False, bond="marble-change")
    except (RuntimeError, subprocess.SubprocessError, ValueError) as e:
        done("fail", f"Cannot make the migrations wait for this pass's changes: {e}")
    (PASS_DIR / WAITED).write_text(json.dumps({"ok": True, "fanouts": waits}))
    done("pass", f"{len(migrations)} migrations wait for {waits} change fan-outs.",
         {"marble.migrations": len(migrations)})


if __name__ == "__main__":
    main()
