#!/usr/bin/env python3
"""Hand the pass's migration-class changes to marble-migration (#1109).

plan.py sets each migration aside in migrations.json and fans out the rest to
marble-change; this step's gc.output_json feeds formulas/marble-migration.toml
for each migration, one at a time. Like plan.py it makes verify wait for its
fan-out before it closes. It hands on nothing unless migrations-wait.py made it
wait for the pass's changes (migrations-wait.json): Gas City runs this step
once migrations-wait closes, whether it passed or failed. It holds no policy: the classify check passed every
migration it hands on."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, done  # noqa: E402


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
        migrations = []  # the check refused the plan, so plan.py planned nothing
    except (OSError, ValueError, AttributeError) as e:
        done("fail", f"{plan.MIGRATIONS} is not readable: {e}")
    if migrations:
        try:
            waited = json.loads((PASS_DIR / "migrations-wait.json").read_text()).get("ok") is True
        except (OSError, ValueError, AttributeError):
            waited = False
        if not waited:
            done("fail", f"{len(migrations)} migrations wait: migrations-wait did not make them wait for "
                 "this pass's changes, so none runs.",
                 {"marble.migrations": 0, "gc.output_json": json.dumps({"migrations": []})})
        try:
            plan.verify_after_fanout()
        except (RuntimeError, subprocess.SubprocessError, ValueError) as e:
            done("fail", f"Cannot make verify wait for the migrations: {e}")
    names = "; ".join(f"{m['change_id']} {m['database']}: {m['title']}" for m in migrations)
    done("pass", f"{len(migrations)} migrations go ahead" + (f": {names}" if names else "."),
         {"marble.migrations": len(migrations), "gc.output_json": json.dumps({"migrations": migrations})})


if __name__ == "__main__":
    main()
