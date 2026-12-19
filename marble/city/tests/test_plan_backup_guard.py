#!/usr/bin/env python3
"""Migration/deletion changes stay blocked without a real restore proof.

The refusal is the classify check's (assets/checks/classify.py, bead
home-manager-832c.6.7): an offline Zerobyte receipt in context.json is no proof,
so the check refuses both classes, writes classify-feedback.md, and plan.py
plans nothing.
"""
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
sys.dont_write_bytecode = True

import test_classify_check as tc  # noqa: E402
from test_plan_classes import check_then_plan  # noqa: E402

FAKE_RECEIPT = {"backup_guard": True,
                "backup_receipt": {"taskId": "task-1", "status": "succeeded"}}


class BackupGuardTest(unittest.TestCase):
    def test_migration_and_deletion_are_refused_with_a_fake_receipt(self):
        plan = {"changes": [dict(tc.GOOD, **{"class": "migration", "title": "Migrate a table"}),
                            dict(tc.GOOD, **{"class": "deletion", "title": "Delete a volume"})]}
        code, verdict, feedback, _ = tc.run_check(plan, context=FAKE_RECEIPT)
        self.assertEqual(code, tc.classify.EX_REFUSED)
        self.assertIs(verdict["ok"], False)
        self.assertIn("do not back up, rehearse or apply yet", feedback)
        self.assertIn("a deletion is Tao's decision", feedback)

    def test_plan_plans_neither(self):
        _, _, kept, dropped, outputs = check_then_plan(
            [dict(tc.GOOD, **{"class": "migration", "title": "Migrate a table"}),
             dict(tc.GOOD, **{"class": "deletion", "title": "Delete a volume"})])
        self.assertEqual(kept, [])
        self.assertTrue(any("do not back up, rehearse or apply yet" in d for d in dropped))
        self.assertTrue(any("a deletion is Tao's decision" in d for d in dropped))
        self.assertEqual(outputs[0][0], "pass")  # the pass reports the refusals


if __name__ == "__main__":
    unittest.main()
