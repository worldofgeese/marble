import runpy
import json
import fcntl
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock
from pathlib import Path

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "assets" / "tdarr-import-commission.py"))


class ImportCommissionTests(unittest.TestCase):
    def test_route_alert_survives_restarts_until_qualified_work_resumes(self):
        save = MODULE["save"]
        self.assertIn("route-verification-held", MODULE["STATUSES"])
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with patch.dict(save.__globals__, {"STATE": state}):
                save({"status": "completed", "outcome": "route-verification-held"})
                save({"status": "starting"})
                save({"status": "completed", "outcome": "renewed-one"})
                save({"status": "failed"})
                self.assertTrue(json.loads(state.read_text())["route_held"])
                save({"status": "completed", "outcome": "queued-one"})
                self.assertFalse(json.loads(state.read_text()).get("route_held"))

    def test_only_known_status_is_published(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "awaiting-qualified-playback\n", "")) as call:
            self.assertEqual(MODULE["run"](), "awaiting-qualified-playback")
            self.assertIn("--cycle", call.call_args.args[0][-1])
            self.assertIn("20261221-auto-0aacdc4", call.call_args.args[0][-1])
            self.assertGreater(call.call_args.kwargs["timeout"], 1200)

    def test_scanner_holds_are_reported_as_completed_work(self):
        for status in ("held-unowned-queue", "renewed-unowned-queue"):
            with self.subTest(status=status), patch.object(subprocess, "run",
                    return_value=subprocess.CompletedProcess([], 0, status + "\n", "")):
                self.assertEqual(MODULE["run"](), status)

    def test_errors_and_private_output_are_rejected(self):
        for code, output in ((1, "awaiting-qualified-playback"), (0, "/private/source")):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, output, "private")):
                with self.assertRaises(ValueError):
                    MODULE["run"]()

    def test_dispatch_inherits_exclusive_lock(self):
        globals_ = MODULE["dispatch"].__globals__
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with patch.dict(globals_, {"STATE": state}), patch.object(subprocess, "Popen", return_value=Mock()) as spawn:
                self.assertEqual(MODULE["dispatch"](), "import-cycle-started")
                self.assertTrue(spawn.call_args.kwargs["start_new_session"])
                self.assertEqual(len(spawn.call_args.kwargs["pass_fds"]), 1)
                self.assertTrue(state.exists())

    def test_worker_rejects_unrelated_descriptor(self):
        globals_ = MODULE["worker"].__globals__
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.with_suffix(".lock").touch()
            with state.open("w") as other, patch.dict(globals_, {"STATE": state}):
                with self.assertRaises(ValueError):
                    MODULE["worker"](other.fileno())

    def test_active_worker_prevents_concurrent_dispatch_or_verification(self):
        globals_ = MODULE["worker"].__globals__
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            lock = state.with_suffix(".lock")
            with lock.open("a") as owner, lock.open("a") as other, patch.dict(globals_, {"STATE": state}), \
                    patch.object(subprocess, "Popen") as start, patch.object(subprocess, "run") as verify:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(MODULE["dispatch"](), "import-cycle-active")
                with self.assertRaises(BlockingIOError):
                    MODULE["worker"](other.fileno())
                start.assert_not_called()
                verify.assert_not_called()
