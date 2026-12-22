import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" / "tdarr-intake-evidence.py"))


class IntakeServiceTests(unittest.TestCase):
    def test_only_aggregate_status_is_published(self):
        data = {"run": {"stability-pending": 1}, "coverage": {"stability-pending": 1}}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(data), "")) as call:
            self.assertEqual(MODULE["run"](), data)
            self.assertNotIn("--execute", call.call_args.args[0][-1])

    def test_burst_keeps_existing_private_journal(self):
        data = {"run": {"stability-pending": 9, "review-required": 3}, "coverage": {"review-required": 3}}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(data), "")) as call:
            self.assertEqual(MODULE["run"](), data)
            self.assertIn("intake-evidence-463826d/state", call.call_args.args[0][-1])
            self.assertIn("20261221-auto-0aacdc4/tdarr/acquisition/intake_evidence.py", call.call_args.args[0][-1])

    def test_bad_or_private_output_is_rejected(self):
        for data in ({"run": {"unknown": 1}, "coverage": {}},
                     {"run": {"review-required": 13}, "coverage": {}},
                     {"run": {}, "coverage": {}, "source": "private"}):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(data), "")):
                with self.assertRaises(ValueError):
                    MODULE["run"]()

    def test_status_is_atomic_and_aggregate(self):
        save = MODULE["save"]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            save.__globals__["STATE"] = state
            save({"run": {}, "coverage": {}})
            self.assertEqual(set(json.loads(state.read_text())), {"run", "coverage", "observed_at"})


if __name__ == "__main__":
    unittest.main()
