import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import urllib.error

CITY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True
from marble_core.domain import tdarr_read_retry as retry
from marble_core.domain import tdarr_backlog as rules

spec = importlib.util.spec_from_file_location("controller", CITY / "assets/tdarr-backlog.py")
controller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controller)


class RetryTests(unittest.TestCase):
    def test_persistent_delays_and_jitter(self):
        state = None
        now = 10000
        for delay in (120, 600, 1800, 1800):
            state = retry.failed(state, now, "read")
            self.assertTrue(.9 * delay <= state["eligible_at"] - now <= 1.1 * delay)
            self.assertFalse(retry.due(state, state["eligible_at"] - 1))
            self.assertTrue(retry.due(state, state["eligible_at"]))
            now = state["eligible_at"]
        self.assertTrue(retry.exhausted(state))
        self.assertEqual(state["first_at"], 10000)

    def test_observation_never_retries_early_and_clears_after_success(self):
        state = rules.fresh_state()
        now = datetime.now(timezone.utc)
        with patch.object(controller, "fetch_tdarr", side_effect=controller.TransientRead("offline")):
            with self.assertRaises(controller.TransientRead):
                controller.fetch_observed(state, [], now)
        with patch.object(controller, "fetch_tdarr") as fetch:
            with self.assertRaises(controller.Unreachable):
                controller.fetch_observed(state, [], now + timedelta(seconds=1))
            fetch.assert_not_called()
        with patch.object(controller, "fetch_tdarr", return_value={"rows": {}}):
            self.assertEqual(controller.fetch_observed(state, [], now + timedelta(minutes=3)), {"rows": {}})
        self.assertNotIn("tdarr_read_retry", state)
        self.assertIsNone(state["paused"])

    def test_sustained_failure_pauses_and_recovery_does_not_resume(self):
        state = rules.fresh_state()
        now = datetime.now(timezone.utc)
        with patch.object(controller, "fetch_tdarr", side_effect=controller.TransientRead("offline")):
            for _ in range(4):
                with self.assertRaises(controller.TransientRead):
                    controller.fetch_observed(state, [], now)
                now = datetime.fromtimestamp(state["tdarr_read_retry"]["eligible_at"], timezone.utc)
        self.assertIsNotNone(state["paused"])
        with patch.object(controller, "fetch_tdarr", return_value={}):
            controller.fetch_observed(state, [], now)
        self.assertIsNotNone(state["paused"])
        self.assertEqual(len(state["outbox"]), 2)

    def test_http_retries_only_read_endpoints(self):
        err = urllib.error.HTTPError("http://local", 503, "unavailable", {}, None)
        with patch.object(controller.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(controller.TransientRead):
                controller.http("/api/v2/get-nodes")
            with self.assertRaises(controller.Unreachable) as caught:
                controller.http("/api/v2/bulk-update-files", {"data": {}})
            self.assertNotIsInstance(caught.exception, controller.TransientRead)

    def test_permanent_error_is_contained(self):
        state = rules.fresh_state()
        with patch.object(controller, "fetch_tdarr", side_effect=controller.Unreachable("invalid")):
            with self.assertRaises(controller.Unreachable):
                controller.fetch_observed(state, [], datetime.now(timezone.utc))
        self.assertIsNotNone(state["paused"])


if __name__ == "__main__":
    unittest.main()
