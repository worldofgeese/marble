#!/usr/bin/env python3
"""Migration/deletion changes stay blocked without a real restore proof."""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS / "steps"))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("plan_backup_guard", ASSETS / "steps" / "plan.py")
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


class BackupGuardTest(unittest.TestCase):
    def test_offline_receipt_is_not_proof(self):
        context = {"backup_guard": True,
                   "backup_receipt": {"taskId": "task-1", "status": "succeeded"},
                   "claims": {"files": [], "units": []}}
        self.assertIsNone(plan.backup_proof(context))
        self.assertEqual(plan.NEEDS_BACKUP, {"migration", "deletion"})

    def test_plan_drops_migration_and_deletion_with_fake_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            pass_dir = Path(directory)
            context = {"backup_guard": True,
                       "backup_receipt": {"taskId": "task-1", "status": "succeeded"},
                       "claims": {"files": [], "units": []}}
            (pass_dir / "context.json").write_text(json.dumps(context))
            proposed = {"changes": [
                {"class": "migration", "title": "Migrate a table", "plan": "run SQL",
                 "files": ["docs/a.md"], "check": "true"},
                {"class": "deletion", "title": "Delete a volume", "plan": "remove it",
                 "files": ["docs/b.md"], "check": "true"},
            ]}
            (pass_dir / "classify.json").write_text(json.dumps(proposed))
            outputs = []

            def capture(outcome, summary, metadata=None, root_metadata=None):
                outputs.append((outcome, summary, metadata))

            with patch.object(plan, "PASS_DIR", pass_dir), \
                    patch.object(plan, "verify_after_fanout"), \
                    patch.object(plan, "write_source"), \
                    patch.object(plan, "done", side_effect=capture):
                plan.main()
            result = json.loads((pass_dir / "plan.json").read_text())
            self.assertEqual(result["changes"], [])
            self.assertEqual(len(result["dropped"]), 2)
            self.assertTrue(all("verified backup" in line for line in result["dropped"]))
            self.assertEqual(outputs[0][0], "pass")  # pass reports the drops


if __name__ == "__main__":
    unittest.main()
