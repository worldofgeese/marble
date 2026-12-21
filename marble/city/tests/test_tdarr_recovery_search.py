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
            self.assertIn("search-64ab785", call.call_args.args[0][-1])
            self.assertTrue(call.call_args.args[0][-1].endswith("--execute --discover"))
            call.return_value = subprocess.CompletedProcess([], 0, "backup-required", "")
            self.assertEqual(run(), "backup-required")
            call.return_value = subprocess.CompletedProcess([], 0, "interactive-ready", "")
            with self.assertRaises(ValueError):
                run()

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

    def test_accounting_rejects_bad_counts_and_preserves_outcome(self):
        data = {"observed_at": 100, "searches_today": 6, "daily_limit": None, "searches_total": 7,
                "distinct_operations": 6, "active_operations": 0, "latest_outcomes": {"blocked": 6},
                "allowance_available_at": 200, "next_cooldown_end": None}
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with patch.dict(MODULE["accounting"].__globals__, {"STATE": state}), \
                    patch.object(subprocess, "run") as call:
                call.return_value = subprocess.CompletedProcess([], 0, json.dumps(data), "")
                self.assertEqual(MODULE["accounting"](), data)
                self.assertEqual(json.loads(state.with_suffix(".accounting.json").read_text()), data)
                call.return_value = subprocess.CompletedProcess([], 0, json.dumps(dict(data, searches_today=8)), "")
                with self.assertRaises(ValueError):
                    MODULE["accounting"]()
                self.assertEqual(json.loads(state.with_suffix(".accounting.json").read_text()), data)



class WaitState(unittest.TestCase):
    def test_waiting_counts_as_success_only_with_clean_exit(self):
        for inspect in (True,False):
            with patch.object(subprocess,'run',return_value=subprocess.CompletedProcess([],0,'waiting-for-idle','')) as call:
                self.assertEqual(MODULE['run'](inspect),'waiting-for-idle')
                call.return_value = subprocess.CompletedProcess([],1,'waiting-for-idle','')
                with self.assertRaises(ValueError):
                    MODULE['run'](inspect)


if __name__ == "__main__":
    unittest.main()
