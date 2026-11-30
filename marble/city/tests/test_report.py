#!/usr/bin/env python3
"""Tests for report.py"""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

CITY = str(Path(__file__).resolve().parents[2])

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets" / "steps"))

# Import the functions we need to test
import importlib.util
spec = importlib.util.spec_from_file_location("report", Path(__file__).resolve().parents[1] / "assets" / "steps" / "report.py")
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

QUIET_FAILURES = {"model-temporary", "no-free-model"}


def run_bd_json(*args):
    out = subprocess.run(["bd", *args, "--json"], cwd=CITY, capture_output=True, text=True,
                         timeout=60, check=True).stdout.strip()
    data = json.loads(out) if out else []
    return data if isinstance(data, list) else [data]


class TestFailing(unittest.TestCase):
    """Test failing() logic."""

    def test_quiet_failure_excluded(self):
        """failing returns empty list for quiet failures."""
        root_meta = {"marble.failure": "model-temporary"}
        steps = []
        self.assertEqual(report.failing(root_meta, steps), [])

    def test_freshness_errors(self):
        """failing reports freshness lookup failures."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "freshness",
                "gc.outcome": "pass",
                "marble.freshness_errors": 3
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("freshness: 3 lookup failures", fails[0])

    def test_freshness_invalid_count(self):
        """failing handles invalid freshness error count."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "freshness",
                "gc.outcome": "pass",
                "marble.freshness_errors": "not-a-number"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("invalid lookup failure count", fails[0])

    def test_undone_deploy_current_pass(self):
        """failing counts undone deploy as failure even with gc.outcome=pass."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "deploy",
                "gc.outcome": "pass",
                "marble.result": "undone",
                "marble.change": "c1"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("deploy", fails[0])

    def test_undo_failed_deploy_current_pass(self):
        """failing counts undo-failed deploy as failure even with gc.outcome=pass."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "deploy",
                "gc.outcome": "pass",
                "marble.result": "undo-failed",
                "marble.change": "c1"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("deploy", fails[0])

    def test_applied_deploy_current_pass(self):
        """failing does not count applied deploy as failure."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "deploy",
                "gc.outcome": "pass",
                "marble.result": "applied",
                "marble.change": "c1"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 0)

    def test_factory_upgrade_undone(self):
        """failing counts factory-upgrade undone as failure."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "factory-upgrade",
                "gc.outcome": "pass",
                "marble.result": "undone"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("factory-upgrade", fails[0])

    def test_multiple_deploys_one_undone(self):
        """failing counts undone among multiple deploys."""
        root_meta = {}
        steps = [
            {"metadata": {"marble.step": "deploy", "gc.outcome": "pass", "marble.result": "applied"}},
            {"metadata": {"marble.step": "deploy", "gc.outcome": "pass", "marble.result": "undone"}},
        ]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("deploy", fails[0])

    def test_skipped_deploy_not_failure(self):
        """failing does not count skipped deploy as failure."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "deploy",
                "gc.outcome": "pass",
                "marble.result": "skipped",
                "marble.change": "c1"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 0)

    def test_failed_step_still_reported(self):
        """failing still reports normally failed steps."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "apply",
                "gc.outcome": "fail",
                "marble.failure": "some-error"
            }
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("apply", fails[0])

    def test_report_and_count_ignored(self):
        """failing ignores report and count steps even if failed."""
        root_meta = {}
        steps = [
            {"metadata": {"marble.step": "report", "gc.outcome": "fail"}},
            {"metadata": {"marble.step": "count", "gc.outcome": "fail"}},
        ]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 0)

    def test_undone_with_close_reason(self):
        """failing includes close_reason for undone deploy."""
        root_meta = {}
        steps = [{
            "metadata": {
                "marble.step": "deploy",
                "gc.outcome": "pass",
                "marble.result": "undone",
                "marble.change": "c1"
            },
            "close_reason": "health check failed after deploy"
        }]
        fails = report.failing(root_meta, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("health check failed after deploy", fails[0])


class TestPreviousFailed(unittest.TestCase):
    """Test previous_failed() logic - unchanged behavior."""

    @patch.object(report, "bd_json")
    def test_no_previous_passes(self, mock_bd_json):
        """previous_failed returns False when no previous passes exist."""
        mock_bd_json.return_value = []
        self.assertFalse(report.previous_failed())

    @patch.object(report, "bd_json")
    def test_previous_pass_failed_root(self, mock_bd_json):
        """previous_failed returns True when last pass root has gc.outcome=fail."""
        mock_bd_json.return_value = [{
            "id": "ma-old",
            "metadata": {
                "gc.outcome": "fail",
                "marble.model": "test-model",
                "marble.failure": "some-error"
            }
        }]
        self.assertTrue(report.previous_failed())

    @patch.object(report, "bd_json")
    def test_previous_pass_quiet_failure(self, mock_bd_json):
        """previous_failed returns False for quiet failures."""
        mock_bd_json.return_value = [{
            "id": "ma-old",
            "metadata": {
                "gc.outcome": "fail",
                "marble.model": "test-model",
                "marble.failure": "model-temporary"
            }
        }]
        self.assertFalse(report.previous_failed())

    @patch.object(report, "bd_json")
    def test_previous_pass_stalled(self, mock_bd_json):
        """previous_failed returns False for stalled passes."""
        mock_bd_json.return_value = [{
            "id": "ma-old",
            "metadata": {
                "gc.outcome": "fail",
                "marble.model": "test-model",
                "marble.stalled": "apply"
            }
        }]
        self.assertFalse(report.previous_failed())

    @patch.object(report, "bd_json")
    def test_previous_pass_marble_failing_yes(self, mock_bd_json):
        """previous_failed returns True when marble.failing=yes."""
        mock_bd_json.return_value = [{
            "id": "ma-old",
            "metadata": {
                "gc.outcome": "pass",
                "marble.model": "test-model",
                "marble.failing": "yes"
            }
        }]
        self.assertTrue(report.previous_failed())

    @patch.object(report, "bd_json")
    def test_previous_pass_marble_failing_no(self, mock_bd_json):
        """previous_failed returns False when marble.failing=no."""
        mock_bd_json.return_value = [{
            "id": "ma-old",
            "metadata": {
                "gc.outcome": "pass",
                "marble.model": "test-model",
                "marble.failing": "no"
            }
        }]
        self.assertFalse(report.previous_failed())


class TestRequestFailures(unittest.TestCase):
    """Test request_failures() logic."""

    def test_factory_upgrade_queued(self):
        """request_failures includes factory upgrade queued."""
        steps = [{
            "metadata": {
                "marble.step": "factory-upgrade",
                "marble.result": "queued"
            }
        }]
        fails = report.request_failures(steps, [])
        self.assertIn("factory upgrade: health and rollback outcome not yet confirmed", fails)

    def test_plan_step_not_pass(self):
        """request_failures includes plan step not passed."""
        steps = [{
            "metadata": {
                "marble.step": "plan",
                "gc.outcome": "fail"
            }
        }]
        fails = report.request_failures(steps, [])
        self.assertIn("plan: successful completion not confirmed", fails)

    def test_verify_step_not_pass(self):
        """request_failures includes verify step not passed."""
        steps = [{
            "metadata": {
                "marble.step": "verify",
                "gc.outcome": "skip"
            }
        }]
        fails = report.request_failures(steps, [])
        self.assertIn("verify: successful completion not confirmed", fails)


class TestMainIntegration(unittest.TestCase):
    """Integration tests calling report.main() with mocks."""

    @patch.object(report, "bd_json")
    @patch.object(report, "mail")
    @patch.object(report, "forgejo")
    @patch.object(report, "done")
    @patch.object(report, "previous_failed", return_value=True)
    @patch.object(report, "PASS", "ma-current")
    @patch.object(report, "PASS_DIR", Path("/tmp/test-pass"))
    @patch("pathlib.Path.read_text", return_value='{"answer": "test answer"}')
    @patch("json.loads", side_effect=[
        {"answer": "test answer"},
        {"claims": {"files": [], "units": []}},
        []
    ])
    def test_no_works_again_when_current_has_undone(self, mock_json_loads, mock_read_text, mock_prev_failed, mock_done, mock_forgejo, mock_mail, mock_bd_json):
        """When current pass has undone deploy and previous failed, no works-again notice is sent."""
        mock_bd_json.side_effect = [
            # bd_json("show", PASS) - root
            [{
                "id": "ma-current",
                "metadata": {
                    "marble.model": "test-model",
                    "gc.outcome": "pass",
                    "marble.failure": "none"
                }
            }],
            # bd_json("list", ..., gc.root_bead_id=PASS) - steps
            [
                {
                    "metadata": {
                        "marble.step": "deploy",
                        "gc.outcome": "pass",
                        "marble.result": "undone",
                        "marble.change": "c1",
                        "marble.title": "test change"
                    },
                    "close_reason": "health check failed",
                    "notes": ""
                }
            ]
        ]
        mock_forgejo.return_value = {"id": 123}
        
        report.main()
        
        # Check that no works-again notice was sent
        works_again_calls = [call for call in mock_mail.call_args_list 
                            if len(call[0]) >= 1 and "work again" in call[0][0].lower()]
        self.assertEqual(len(works_again_calls), 0, "No works-again notice should be sent when current has undone deploy")
        
        # Check root_metadata has marble.failing=yes
        done_call = mock_done.call_args
        # done(outcome, summary, metadata, root_metadata)
        root_metadata = done_call[0][3] if len(done_call[0]) >= 4 else done_call[1].get("root_metadata", {})
        self.assertEqual(root_metadata.get("marble.failing"), "yes")

    @patch.object(report, "bd_json")
    @patch.object(report, "mail")
    @patch.object(report, "forgejo")
    @patch.object(report, "done")
    @patch.object(report, "previous_failed", return_value=True)
    @patch.object(report, "PASS", "ma-current")
    @patch.object(report, "PASS_DIR", Path("/tmp/test-pass"))
    @patch("pathlib.Path.read_text", return_value='{"answer": "test answer"}')
    @patch("json.loads", side_effect=[
        {"answer": "test answer"},
        {"claims": {"files": [], "units": []}},
        []
    ])
    def test_works_again_when_current_has_applied(self, mock_json_loads, mock_read_text, mock_prev_failed, mock_done, mock_forgejo, mock_mail, mock_bd_json):
        """When current pass has applied deploy and previous failed, works-again is sent."""
        mock_bd_json.side_effect = [
            # bd_json("show", PASS) - root
            [{
                "id": "ma-current",
                "metadata": {
                    "marble.model": "test-model",
                    "gc.outcome": "pass",
                    "marble.failure": "none"
                }
            }],
            # bd_json("list", ..., gc.root_bead_id=PASS) - steps
            [
                {
                    "metadata": {
                        "marble.step": "deploy",
                        "gc.outcome": "pass",
                        "marble.result": "applied",
                        "marble.change": "c1",
                        "marble.title": "test change"
                    },
                    "close_reason": "deployed successfully",
                    "notes": "deployed successfully"
                }
            ]
        ]
        mock_forgejo.return_value = {"id": 123}
        
        report.main()
        
        # Check that works-again notice was sent (silent)
        works_again_calls = [call for call in mock_mail.call_args_list 
                            if len(call[0]) >= 1 and "work again" in call[0][0].lower()]
        self.assertEqual(len(works_again_calls), 1)
        
        # Check root_metadata has marble.failing=no
        done_call = mock_done.call_args
        # done(outcome, summary, metadata, root_metadata)
        root_metadata = done_call[0][3] if len(done_call[0]) >= 4 else done_call[1].get("root_metadata", {})
        self.assertEqual(root_metadata.get("marble.failing"), "no")


class TestSettleNote(unittest.TestCase):
    """The settle step's outcome is in the report's line for the change."""

    def test_no_settle_step_says_nothing(self):
        self.assertEqual(report.settle_note([]), "")

    def test_a_passed_settle_step_says_healthy(self):
        self.assertEqual(report.settle_note(["pass"]), " Settle: healthy.")

    def test_a_failed_settle_step_says_the_units_did_not_come_up(self):
        self.assertEqual(report.settle_note(["pass", "fail"]),
                         " Settle: the units did not come up.")

    def test_a_failed_settle_step_fails_the_pass(self):
        steps = [{"metadata": {"marble.step": "settle", "marble.change": "c1",
                              "gc.outcome": "fail"}}]
        fails = report.failing({}, steps)
        self.assertEqual(len(fails), 1)
        self.assertIn("settle", fails[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)