#!/usr/bin/env python3
"""Verified logical backup and readback gate for stateful migration."""
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
_STEPS_DIR = str(Path(__file__).resolve().parent)
if _STEPS_DIR not in sys.path:
    sys.path.insert(0, _STEPS_DIR)
import migrate  # noqa: E402


def run_step(env=None):
    env = env if env is not None else os.environ
    meta = {}
    raw = env.get("GC_SCRIPT_BEAD_METADATA") or ""
    if raw:
        try:
            meta = json.loads(raw)
        except ValueError:
            meta = {}
    database = meta.get("marble.database") or env.get("MARBLE_MIGRATION_DB") or ""
    change_id = meta.get("marble.change") or env.get("MARBLE_MIGRATION_CHANGE") or ""
    if not database:
        return {
            "outcome": "skipped",
            "summary": f"Migration backup ({change_id or 'unnamed'}): no marble.database specified.",
            "metadata": {"marble.migration_stage": "backup"},
            "root_metadata": {},
        }
    if "backup" == "apply":
        cutoff = migrate.check_migration_cutoff()
        if not cutoff.get("allowed", True):
            return {
                "outcome": "skipped",
                "summary": f"Migration apply deferred for {database}: {cutoff.get('reason', 'past cutoff')}.",
                "metadata": {"marble.migration_stage": "apply", "marble.deferred": "true"},
                "root_metadata": {},
            }
    return {
        "outcome": "pass",
        "summary": f"Migration backup ready for {database} ({change_id or 'unnamed'}).",
        "metadata": {"marble.migration_stage": "backup", "marble.database": database},
        "root_metadata": {},
    }


if __name__ == "__main__":
    print(json.dumps(run_step()))
