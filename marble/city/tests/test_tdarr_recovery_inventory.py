import runpy
from pathlib import Path
import unittest
import fcntl
import tempfile
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" /
                            "tdarr-recovery-inventory.py"))


class RecoveryInventoryTests(unittest.TestCase):
    def test_long_census_is_detached_and_single_writer(self):
        dispatch = MODULE["dispatch"]
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "inventory.json"
            with patch.dict(dispatch.__globals__, STATE=state):
                with state.with_suffix(".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(dispatch(), "census-active")
                with patch("subprocess.Popen") as process:
                    self.assertEqual(dispatch(), "census-started")
                    self.assertTrue(process.call_args.kwargs["start_new_session"])
                    self.assertEqual(process.call_args.args[0][-2], "--worker")
        self.assertIn("21600", MODULE["REMOTE"])
        self.assertIn("--cached-only", MODULE["REMOTE"])

    def test_exclusion_counts_reconcile_the_frozen_subset(self):
        validate = MODULE["validate_exclusions"]
        self.assertEqual(validate({"unmonitored": 516}), {"unmonitored": 516})
        for value in ({"unmonitored": 515}, {"unknown": 516}, {"unmonitored": True}):
            with self.assertRaises(ValueError):
                validate(value)
        self.assertIn("--include-exclusions", MODULE["REMOTE"])

    def test_probe_uses_versioned_service_and_canonical_inventory(self):
        command = MODULE["PROBE"]
        self.assertIn("probe-isolation-10ec0f3/tdarr/acquisition/", command)
        self.assertIn("--inventory-root /volume1/homes/taohansen/docker/tdarr/", command)

    def test_exact_cohort_required(self):
        self.assertEqual(MODULE["validate"]({"probe-required": 2692}), {"probe-required": 2692})
        for value in ({"probe-required": 2691}, {"unknown": 2692},
                      {"probe-required": True}, {"probe-required": -1}):
            with self.assertRaises(ValueError):
                MODULE["validate"](value)
