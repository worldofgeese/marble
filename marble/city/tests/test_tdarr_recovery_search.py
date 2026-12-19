import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" / "tdarr-recovery-search.py"))


class SearchServiceTests(unittest.TestCase):
    def test_inspection_is_explicit_and_never_submits(self):
        run = MODULE["run"]
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "inspection-ready\n", "")) as call:
            self.assertEqual(run(True), "inspection-ready")
            command = call.call_args.args[0][-1]
            self.assertIn("--inspect", command)
            self.assertNotIn("--execute", command)

    def test_runner_accepts_no_eligible_item_from_either_manager(self):
        run = MODULE["run"]
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "no-eligible-item\n", "")) as call:
            self.assertEqual(run(), "no-eligible-item")
            self.assertIn("fresh-probe-search-0b9abf0", call.call_args.args[0][-1])

    def test_unrecognized_or_failed_result_is_held(self):
        run = MODULE["run"]
        for result in (subprocess.CompletedProcess([], 1, "", "private"),
                       subprocess.CompletedProcess([], 0, "unexpected", "")):
            with patch.object(subprocess, "run", return_value=result):
                with self.assertRaises(ValueError):
                    run()

    def test_public_status_contains_only_outcome_and_time(self):
        save = MODULE["save"]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            save.__globals__["STATE"] = state
            data = save("no-acceptable-release")
            self.assertEqual(set(data), {"observed_at", "outcome"})
            self.assertEqual(json.loads(state.read_text()), data)


if __name__ == "__main__":
    unittest.main()
