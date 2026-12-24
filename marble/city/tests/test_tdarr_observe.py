import runpy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" / "tdarr-observe.py"))


class ObservationTests(unittest.TestCase):
    def test_cohort_dispatch_is_bounded_and_read_only(self):
        with patch.object(MODULE["PEER"], "run", return_value=SimpleNamespace(ok=True)) as run:
            self.assertTrue(MODULE["dispatch_cohort"]())
            target, command = run.call_args.args
            self.assertEqual(target, "mother")
            self.assertIn("cohort_scan.dispatch()", command)
            self.assertEqual(run.call_args.kwargs["timeout"], 25)

    def test_unavailable_dispatch_does_not_raise(self):
        with patch.object(MODULE["PEER"], "run", return_value=SimpleNamespace(ok=False)):
            self.assertFalse(MODULE["dispatch_cohort"]())
