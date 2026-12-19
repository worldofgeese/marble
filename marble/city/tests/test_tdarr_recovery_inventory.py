import runpy
from pathlib import Path
import unittest

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" /
                            "tdarr-recovery-inventory.py"))


class RecoveryInventoryTests(unittest.TestCase):
    def test_exact_cohort_required(self):
        self.assertEqual(MODULE["validate"]({"probe-required": 2692}), {"probe-required": 2692})
        for value in ({"probe-required": 2691}, {"unknown": 2692},
                      {"probe-required": True}, {"probe-required": -1}):
            with self.assertRaises(ValueError):
                MODULE["validate"](value)
