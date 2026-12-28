import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" / "tdarr-recovery-search.py"))


class SearchServiceTests(unittest.TestCase):
    def test_listings_do_not_launch_a_second_replacement_planner(self):
        import fcntl
        worker = MODULE["worker_window"]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            discover = unittest.mock.Mock(return_value={"outcome": "waiting-for-idle"})
            with state.with_suffix(".lock").open("a") as lock, \
                    patch.dict(worker.__globals__, {"STATE": state, "discover_window": discover}), \
                    patch.object(subprocess, "run") as remote:
                fcntl.flock(lock, fcntl.LOCK_EX)
                worker(lock.fileno())
                discover.assert_called_once_with(lock.fileno())
                remote.assert_not_called()

    def test_dispatch_inherits_lock_and_does_not_duplicate(self):
        dispatch = MODULE["dispatch_window"]
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with patch.dict(dispatch.__globals__, {"STATE": state}), \
                    patch.object(subprocess, "Popen") as launch:
                self.assertEqual(dispatch()["outcome"], "search-window-started")
                args = launch.call_args
                self.assertTrue(args.kwargs["start_new_session"])
                self.assertEqual(args.args[0][-2], "--worker")
                self.assertEqual(args.kwargs["pass_fds"], (int(args.args[0][-1]),))
                with state.with_suffix(".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assertEqual(dispatch()["outcome"], "search-cycle-active")
                self.assertEqual(launch.call_count, 1)

    def test_worker_checks_lock_and_records_failure(self):
        import fcntl
        worker = MODULE["worker_window"]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with state.with_suffix(".lock").open("a") as lock, \
                    patch.dict(worker.__globals__, {"STATE": state, "discover_window":
                               unittest.mock.Mock(side_effect=ValueError("private"))}):
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaises(ValueError):
                    worker(lock.fileno())
                failure = json.loads(state.with_suffix(".worker-failure.json").read_text())
                self.assertEqual(failure["error_type"], "ValueError")
                self.assertNotIn("private", str(failure))

    def test_window_continues_after_empty_and_unmatched_results(self):
        window = MODULE["discover_window"]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with patch.dict(window.__globals__, {"STATE": state}), \
                    patch.dict(window.__globals__, {"run": unittest.mock.Mock(side_effect=[
                        "preflight-budget-exhausted", "no-acceptable-release", "blocked", "waiting-for-idle"]),
                        "accounting": unittest.mock.Mock()}) as globals_:
                self.assertEqual(window()["outcome"], "waiting-for-idle")
                self.assertEqual(globals_["run"].call_count, 4)
                self.assertEqual(globals_["accounting"].call_count, 4)

    def test_window_does_not_run_when_another_is_active(self):
        import fcntl
        window = MODULE["discover_window"]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with state.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with patch.dict(window.__globals__, {"STATE": state, "run": unittest.mock.Mock()}) as globals_:
                    self.assertEqual(window()["outcome"], "search-cycle-active")
                    globals_["run"].assert_not_called()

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
            self.assertIn("20261221-auto-0aacdc4/tdarr/acquisition/recovery_runner.py", call.call_args.args[0][-1])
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
