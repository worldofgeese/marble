#!/usr/bin/env python3
"""Tests for report.py"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

CITY = str(Path(__file__).resolve().parents[2])

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets" / "steps"))

# Import the functions we need to test
import importlib.util
spec = importlib.util.spec_from_file_location("report", Path(__file__).resolve().parents[1] / "assets" / "steps" / "report.py")
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)
import limits  # noqa: E402
# No test reads the host's shared clone: the Report's guard line comes from a
# repository a test builds, or none.
report.CLONE = "/nonexistent/openclaw-config"
# No test reaches the host: the restore-test receipt is read from a fixture.
RESTORE_FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures" / "restore-proof.json").read_text())
report.read_restore = lambda: report.backup_gate.summarize(RESTORE_FIXTURE, now=1796115964 + 7200)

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

    def test_freshness_warnings_alone_do_not_fail_the_pass(self):
        """A freshness step with warnings and 0 errors is not a failure."""
        steps = [{"metadata": {"marble.step": "freshness", "gc.outcome": "pass",
                               "marble.freshness_errors": 0, "marble.freshness_warnings": 1}}]
        self.assertEqual(report.failing({}, steps), [])

    def test_freshness_warnings_are_shown_in_the_report(self):
        """The Report lists freshness warnings from freshness.json."""
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as d:
            (Path(d) / "freshness").mkdir()
            (Path(d) / "freshness" / "freshness.json").write_text(json.dumps(
                {"warnings": ["openclaw-gateway.service: its local image is not known"]}))
            self.assertEqual(report.freshness_warning_lines(d), [
                "Freshness warnings: openclaw-gateway.service: its local image is not known."])
            (Path(d) / "freshness" / "freshness.json").write_text(json.dumps({"warnings": []}))
            self.assertEqual(report.freshness_warning_lines(d), [])

    def test_the_report_mail_carries_the_freshness_warnings(self):
        """main() puts the warnings of freshness.json in the Report body."""
        with tempfile.TemporaryDirectory() as tmp:
            pass_dir = Path(tmp)
            (pass_dir / "freshness").mkdir()
            (pass_dir / "freshness" / "freshness.json").write_text(json.dumps(
                {"warnings": ["openclaw-gateway.service: its local image is not known"]}))
            root = {"id": "ma-warn", "metadata": {"marble.model": "m", "gc.outcome": "pass"}}
            steps = [{"metadata": {"marble.step": "deploy", "marble.result": "applied",
                                   "marble.change": "c1", "marble.title": "Quiet the timer"},
                      "notes": "log-noise: Quiet the timer.", "close_reason": ""}]
            with patch.object(report, "bd_json", side_effect=[[root], steps, []]), \
                 patch.object(report, "mail") as mail, \
                 patch.object(report, "done"), \
                 patch.object(report, "previous_verdict", return_value=(False, None)), \
                 patch.object(report, "ranking_line", lambda *a, **k: None), \
                 patch.object(report, "PASS", "ma-warn"), \
                 patch.object(report, "PASS_DIR", pass_dir):
                report.main()
        body = mail.call_args_list[0][0][1]
        self.assertIn("Freshness warnings: openclaw-gateway.service: its local image is not known.",
                      body.splitlines())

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


class TestPassInputs(unittest.TestCase):
    def claims(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "context.json").write_text(text)
            with mock.patch.object(report, "PASS_DIR", Path(tmp)):
                return report.pass_inputs()[0]

    def test_claims_with_only_one_kind_read_the_other_as_empty(self):
        self.assertEqual(self.claims(json.dumps({"claims": {"units": ["a.service"]}})),
                         {"files": [], "units": ["a.service"]})
        self.assertEqual(self.claims(json.dumps({"claims": {"files": ["x"], "units": None}})),
                         {"files": ["x"], "units": []})

    def test_claims_that_are_not_an_object_read_as_none(self):
        self.assertEqual(self.claims(json.dumps({"claims": []})), {"files": [], "units": []})


class TestClassifyNotes(unittest.TestCase):
    def test_the_verdict_notes_are_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(report.classify_note_lines(Path(tmp)), [])
            Path(tmp, "classify-check.json").write_text(json.dumps(
                {"ok": True, "notes": ["The classify check had no freshness data.", 3]}))
            self.assertEqual(report.classify_note_lines(Path(tmp)),
                             ["The classify check had no freshness data."])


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


class TestUndo(unittest.TestCase):
    """The Report says plainly whether a change was undone, and healthy again."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        holder = patch.object(report, "PASS_DIR", self.dir)
        holder.start()
        self.addCleanup(holder.stop)

    def evidence(self, **record):
        (self.dir / "c1-undo.json").write_text(json.dumps(record))

    def plan(self):
        (self.dir / "plan.json").write_text(
            json.dumps({"dropped": [], "changes": [{"change_id": "c1", "title": "a fix"}]}))

    def test_the_evidence_the_undo_step_wrote_is_read(self):
        self.evidence(status="undone", revert="abc1234567")
        self.assertEqual(report.undo_evidence("c1")["revert"], "abc1234567")

    def test_a_change_the_undo_did_not_touch_has_no_record(self):
        self.assertEqual(report.undo_evidence("c1"), {})

    def test_an_undone_change_with_healthy_units_says_so(self):
        note, broken = report.undo_note(
            [{"metadata": {"marble.undo": "undone", "gc.outcome": "pass"}}],
            {"status": "undone", "revert": "abc1234567890"})
        self.assertEqual(note, " Undone in abc123456, and the old version is healthy.")
        self.assertFalse(broken)

    def test_an_undone_change_whose_check_failed_says_it_is_broken(self):
        note, broken = report.undo_note(
            [{"metadata": {"marble.undo": "undone", "gc.outcome": "pass"}},
             {"metadata": {"gc.outcome": "fail"},
              "close_reason": "the check ran out of attempts"}],
            {"status": "undone", "revert": "abc1234567890"})
        self.assertIn("still broken: the check ran out of attempts", note)
        self.assertTrue(broken)

    def test_an_undo_that_could_not_put_the_old_version_back_says_why(self):
        note, broken = report.undo_note([{"metadata": {"marble.undo": "undo-failed"}}],
                                        {"status": "undo-failed", "reason": "git push failed"})
        self.assertEqual(note, " Undone, but putting the old version back failed: git push failed.")
        self.assertTrue(broken)

    def test_a_change_with_no_undo_bead_adds_nothing(self):
        self.assertEqual(report.undo_note([], {}), ("", False))

    def test_a_broken_undo_sends_a_loud_notice_with_its_own_window(self):
        with patch.object(report, "mail") as mail:
            report.undo_notice("c1", "a fix",
                               " Undone in abc, but the old version is still broken.")
        args, kwargs = mail.call_args
        self.assertEqual(args[0], "a change was undone and is still broken")
        self.assertIn("Pass", args[1])
        self.assertIn("a fix.", args[1])
        self.assertIn("still broken", args[1])
        self.assertTrue(kwargs["loud"])
        self.assertEqual(kwargs["key"], f"marble-undo-broken-{report.PASS}-c1")

    def test_an_undone_change_is_not_a_confirmed_deployment(self):
        self.plan()
        steps = [{"metadata": {"marble.step": "deploy", "marble.change": "c1",
                               "marble.result": "applied"}},
                 {"metadata": {"marble.step": "undo", "marble.change": "c1",
                               "marble.undo": "undone"}}]
        self.assertIn("a fix: deployment not confirmed (undone)",
                      report.request_failures(steps, []))

    def test_a_deploy_that_ended_undone_is_not_confirmed(self):
        self.plan()
        steps = [{"metadata": {"marble.step": "deploy", "marble.change": "c1",
                               "marble.result": "undone"}}]
        self.assertIn("a fix: deployment not confirmed (undone)",
                      report.request_failures(steps, []))


class TestLimitsWidened(unittest.TestCase):
    """The Report's "Limits widened" line is derived, not a constant (ADR-0006)."""

    def lines(self, values):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "limits.json").write_text(json.dumps(values))
            return report.limits_lines(Path(tmp))

    def test_a_widened_knob_is_listed(self):
        lines = self.lines({"orders.max_dispatches_per_tick": 8,
                            "events.rotation.max_size_bytes": 67108864})
        self.assertEqual(lines[0], "Limits widened:")
        self.assertIn("- orders.max_dispatches_per_tick: 4 → 8", lines)
        # A log that rotates earlier is narrower, not a widening.
        self.assertNotIn("events.rotation.max_size_bytes", "\n".join(lines))

    def test_nothing_widened_says_none(self):
        lines = self.lines({"orders.max_dispatches_per_tick": 4,
                            "events.rotation.max_size_bytes": 268435456,
                            "beads.policies.order_tracking.delete_after_close": "168h"})
        self.assertEqual(lines, ["Limits widened: none."])

    def test_a_knob_without_a_declared_default_is_not_guessed(self):
        lines = self.lines({"orders.max_dispatches_per_tick": 4,
                            "orders.stall-watch.interval": "2m"})
        self.assertIn("Limits widened: none.", lines)
        self.assertIn("Not compared (no declared default): order intervals and timeouts.", lines)

    def test_a_missing_snapshot_reads_the_live_city(self):
        with tempfile.TemporaryDirectory() as tmp:
            city = Path(tmp) / "city"
            (city / "orders").mkdir(parents=True)
            (city / "formulas").mkdir()
            (city / "city.toml").write_text("[orders]\nmax_dispatches_per_tick = 8\n")
            with patch.object(report, "CITY", str(city)):
                lines = report.limits_lines(Path(tmp) / "pass")
        self.assertIn("- orders.max_dispatches_per_tick: 4 → 8", lines)

    def test_an_unreadable_city_says_it_cannot_derive(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(report, "CITY", str(Path(tmp) / "missing")):
                lines = report.limits_lines(Path(tmp) / "pass")
        self.assertTrue(lines[0].startswith("Limits widened: cannot derive"), lines)

    def test_the_snapshot_reads_order_and_formula_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            city = Path(tmp) / "city"
            (city / "orders").mkdir(parents=True)
            (city / "formulas").mkdir()
            (city / "city.toml").write_text("[orders]\n")
            (city / "orders" / "stall-watch.toml").write_text(
                '[order]\ntrigger = "cooldown"\ninterval = "2m"\ntimeout = "120s"\n')
            (city / "formulas" / "marble-change.toml").write_text(
                '[[template]]\n[template.check]\nmax_attempts = 10\n'
                '[template.check.check]\nmode = "exec"\ntimeout = "60s"\n')
            values = limits.snapshot(city)
        self.assertEqual(values["orders.stall-watch.interval"], "2m")
        self.assertEqual(values["formulas.marble-change.template[0].check.max_attempts"], 10)
        self.assertEqual(values["formulas.marble-change.template[0].check.timeout"], "60s")


class TestMainIntegration(unittest.TestCase):
    """Integration tests calling report.main() with mocks."""
    def test_a_request_given_up_sends_nothing_more(self):
        """The request step already closed it and sent "request ... stopped"; the
        pass that gave up used to add a Report and "passes are failing"."""
        root = {"id": "ma-current", "metadata": {"marble.request": "ma-gikj4",
                                                 "marble.failure": "request-gave-up"}}
        steps = [{"id": "ma-r", "metadata": {"marble.step": "request", "gc.outcome": "skipped"},
                  "close_reason": "Marble stopped request ma-gikj4 after 3 runs: a, b, c."}]
        with patch.object(report, "bd_json", side_effect=[[root], steps, []]), \
                patch.object(report, "mail") as mail, \
                patch.object(report, "answer_request", side_effect=AssertionError("answered")), \
                patch.object(report, "done"), \
                patch.object(report, "previous_verdict", return_value=(True, ["x"])), \
                patch.object(report, "pass_inputs", return_value=({"files": [], "units": []}, [])), \
                patch.object(report, "self_filed_line", return_value=None), \
                patch.object(report, "PASS", "ma-current"):
            report.main()
        self.assertEqual(mail.call_args_list, [])

    @patch.object(report, "limits_lines", return_value=["Limits widened: none."])
    @patch.object(report, "bd_json")
    @patch.object(report, "mail")
    @patch.object(report, "forgejo")
    @patch.object(report, "done")
    @patch.object(report, "previous_verdict", return_value=(True, None))
    @patch.object(report, "ranking_line", lambda *a, **k: None)
    @patch.object(report, "PASS", "ma-current")
    @patch.object(report, "PASS_DIR", Path("/tmp/test-pass"))
    @patch("pathlib.Path.read_text", return_value='{"answer": "test answer"}')
    @patch("json.loads", side_effect=[
        {"answer": "test answer"},
        {"claims": {"files": [], "units": []}},
        []
    ])
    @patch.object(report, "host_lines", new=lambda d: ["loving-kypris: not surveyed this pass."])
    @patch.object(report, "paphos_lines", new=lambda d: ["paphos: not surveyed this pass."])
    # json.loads answers in turn above; the classify verdict is not one of them.
    @patch.object(report, "classify_note_lines", new=lambda d: [])
    @patch.object(report, "mother_lines", return_value=["mother: not surveyed this pass."])
    @patch.object(report, "holds_lines", return_value=[])
    @patch.object(report, "served_line", return_value=None)
    def test_no_works_again_when_current_has_undone(self, mock_holds, mock_served, mock_mother, mock_json_loads, mock_read_text, mock_prev_failed, mock_done, mock_forgejo, mock_mail, mock_bd_json, mock_limits):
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
            ],
            # bd_json("list", ..., --label marble-self) - self-filed requests
            []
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

    @patch.object(report, "limits_lines", return_value=["Limits widened: none."])
    @patch.object(report, "bd_json")
    @patch.object(report, "mail")
    @patch.object(report, "forgejo")
    @patch.object(report, "done")
    @patch.object(report, "previous_verdict", return_value=(True, None))
    @patch.object(report, "ranking_line", lambda *a, **k: None)
    @patch.object(report, "PASS", "ma-current")
    @patch.object(report, "PASS_DIR", Path("/tmp/test-pass"))
    @patch("pathlib.Path.read_text", return_value='{"answer": "test answer"}')
    @patch("json.loads", side_effect=[
        {"answer": "test answer"},
        {"claims": {"files": [], "units": []}},
        []
    ])
    @patch.object(report, "host_lines", new=lambda d: ["loving-kypris: not surveyed this pass."])
    @patch.object(report, "paphos_lines", new=lambda d: ["paphos: not surveyed this pass."])
    # json.loads answers in turn above; the classify verdict is not one of them.
    @patch.object(report, "classify_note_lines", new=lambda d: [])
    @patch.object(report, "mother_lines", return_value=["mother: not surveyed this pass."])
    @patch.object(report, "holds_lines", return_value=[])
    @patch.object(report, "served_line", return_value=None)
    def test_works_again_when_current_has_applied(self, mock_holds, mock_served, mock_mother, mock_json_loads, mock_read_text, mock_prev_failed, mock_done, mock_forgejo, mock_mail, mock_bd_json, mock_limits):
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
            ],
            # bd_json("list", ..., --label marble-self) - self-filed requests
            []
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


class TestServedLine(unittest.TestCase):
    """The Report names the upstream the gateway said served the pass (832c.10.5)."""

    def test_no_proof_says_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(report.served_line(Path(tmp)))

    def test_a_proof_names_the_upstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model-proof.json").write_text(json.dumps(
                {"requested": "omniroute/marble-free",
                 "served": "nvidia/nemotron-3-ultra-550b-a55b"}))
            self.assertEqual(
                report.served_line(Path(tmp)),
                "Served by nvidia/nemotron-3-ultra-550b-a55b "
                "(the gateway was asked for omniroute/marble-free).")

    def test_a_corrupt_proof_says_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model-proof.json").write_text(json.dumps(["not", "a", "dict"]))
            self.assertIsNone(report.served_line(Path(tmp)))


class TestPlansInReport(unittest.TestCase):
    """The Report prints each change's plan, and the commit keeps it (Forgejo #249)."""

    def render(self, plan, result="applied",
               notes="log-noise: Quiet the timer. Commit https://x/commit/abc. Check passed."):
        """main() with one applied change, and the Report body it mailed."""
        with tempfile.TemporaryDirectory() as tmp:
            pass_dir = Path(tmp)
            plan_json = {"changes": [{"change_id": "c1", "class": "log-noise",
                                       "title": "Quiet the timer", "plan": plan}],
                         "dropped": []}
            (pass_dir / "plan.json").write_text(json.dumps(plan_json))
            (pass_dir / "context.json").write_text(json.dumps({"claims": {"files": [], "units": []}}))
            root = {"id": "ma-plans", "metadata": {"marble.model": "m", "gc.outcome": "pass"}}
            steps = [{"metadata": {"marble.step": "deploy", "marble.result": result,
                                   "marble.change": "c1", "marble.title": "Quiet the timer"},
                      "notes": notes, "close_reason": notes}]
            with patch.object(report, "bd_json", side_effect=[[root], steps, []]), \
                 patch.object(report, "mail") as mail, \
                 patch.object(report, "done"), \
                 patch.object(report, "previous_verdict", return_value=(False, None)), \
                 patch.object(report, "ranking_line", lambda *a, **k: None), \
                 patch.object(report, "PASS", "ma-plans"), \
                 patch.object(report, "PASS_DIR", pass_dir):
                report.main()
            return mail.call_args[0][1] if mail.call_args else ""

    def test_multi_line_plan_prints_under_its_change(self):
        body = self.render("The timer logs a line every minute.\n"
                           "Stop the timer from logging.\n"
                           "The unit keeps its schedule.")
        lines = body.splitlines()
        change_at = next(i for i, l in enumerate(lines) if l.startswith("- log-noise:"))
        self.assertTrue(lines[change_at + 1].startswith("  Plan: "), lines[change_at + 1])
        self.assertIn("Stop the timer from logging.", body)
        self.assertIn("The unit keeps its schedule.", body)

    def test_a_long_plan_is_capped(self):
        body = self.render("word " * 600)
        rows = [l for l in body.splitlines() if l.startswith("  ")]
        self.assertEqual(len(rows), report.PLAN_LINES)
        self.assertTrue(rows[-1].endswith("…"))
        self.assertLess(len(body), 2000)

    def test_a_change_without_a_plan_adds_no_line(self):
        self.assertEqual(report.plan_lines(""), [])
        body = self.render("", result="applied")
        self.assertNotIn("Plan:", body)

    def test_commit_prompt_keeps_the_plan_and_the_trailer(self):
        prompt = (Path(__file__).resolve().parents[1] / "formulas" / "marble-change.toml").read_text()
        self.assertIn("-m '<the plan>'", prompt)
        self.assertIn("-m 'Marble-Change: {pass}/{change_id}'", prompt)

    def test_classify_prompt_names_where_the_plans_appear(self):
        prompt = (Path(__file__).resolve().parents[1] / "formulas" / "maintenance-pass.toml").read_text()
        self.assertIn("each `plan` in the Report", prompt)
        self.assertIn("under its change", prompt)
        self.assertIn("keeps the whole plan in its body", prompt)




class TestQuotaRecoveryLine(unittest.TestCase):
    """A pass that moved off a quota-blocked model says so, in one line."""

    def test_a_moved_pass_names_the_blocked_model_and_the_replacement(self):
        line = report.quota_recovery_line({"marble.model_recovery": json.dumps(
            {"model": "opencode/deepseek-v4.1-flash-free", "until": "2026-11-29T02:45:00Z",
             "replacement": "omniroute/marble-free"})})
        self.assertEqual(line, "Moved off a quota-blocked model: opencode/deepseek-v4.1-flash-free "
                               "was blocked until 2026-11-29T02:45:00Z, so the pass restarted on "
                               "omniroute/marble-free and the stuck session was closed.")

    def test_a_pass_with_no_free_model_left_says_so(self):
        line = report.quota_recovery_line({"marble.model_recovery": json.dumps(
            {"model": "opencode/deepseek-v4.1-flash-free", "until": "2026-11-29T02:45:00Z",
             "replacement": None})})
        self.assertIn("no free model was left", line)
        self.assertNotIn("restarted on", line)

    def test_a_pass_with_no_recovery_prints_nothing(self):
        self.assertIsNone(report.quota_recovery_line({}))
        self.assertIsNone(report.quota_recovery_line({"marble.model_recovery": "not json"}))


class TestSelfFiled(unittest.TestCase):
    """ADR-0006: the label is pinned and the Report names what the pass filed."""

    def test_the_label_is_pinned(self):
        self.assertEqual(report.SELF_LABEL, "marble-self")

    def test_the_line_names_the_count_and_the_ids(self):
        beads = [
            {"id": "home-manager-a1",
             "description": "Pass ma-1: the deploy guard did not refuse. Evidence: `gc order show`. "
                            "Change: make the guard read the removed check."},
            {"id": "home-manager-b2",
             "description": "Filed in pass ma-1 from the settle step. Evidence: the log tail."},
            {"id": "home-manager-c3",
             "description": "Filed in pass ma-9, a different pass: not this pass's line."},
        ]
        line = report.self_filed_line("ma-1", lister=lambda *args: beads)
        self.assertEqual(line, "Self-filed requests: 2 (home-manager-a1, home-manager-b2).")

    def test_a_pass_that_filed_nothing_prints_nothing(self):
        self.assertIsNone(report.self_filed_line("ma-1", lister=lambda *args: []))

    def test_a_filing_without_the_pass_id_is_not_counted(self):
        beads = [{"id": "home-manager-a1", "description": "no pass id in this body"}]
        self.assertIsNone(report.self_filed_line("ma-1", lister=lambda *args: beads))

    def test_a_longer_pass_id_is_not_a_match(self):
        beads = [{"id": "home-manager-a1", "description": "Filed in pass ma-12."}]
        self.assertIsNone(report.self_filed_line("ma-1", lister=lambda *args: beads))

    def test_a_bead_store_failure_prints_nothing(self):
        def boom(*args):
            raise subprocess.CalledProcessError(1, "bd")

        self.assertIsNone(report.self_filed_line("ma-1", lister=boom))

    def test_the_maintainer_prompt_names_the_label_and_the_record(self):
        prompt = (Path(__file__).resolve().parents[1] / "agents" / "maintainer"
                  / "prompt.template.md").read_text()
        self.assertIn(report.SELF_LABEL, prompt)
        self.assertIn("gc.root_bead_id", prompt)

class TestGuardFilesTouched(unittest.TestCase):
    """ADR-0006 invariant 2, derived (bead home-manager-832c.13.4): the Report
    names the guard files the pass's commits on main changed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin, self.clone = root / "origin.git", root / "clone"
        self.git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(root, "clone", "-q", str(self.origin), str(self.clone))
        self.commit("README.md", "base", "base")

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", str(cwd), "-c", "user.name=Marble", "-c", "user.email=m@m", *args],
                       check=True, capture_output=True, timeout=30)

    def commit(self, path, text, message):
        target = self.clone / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.git(self.clone, "add", "-A")
        self.git(self.clone, "commit", "-q", "-m", message)
        self.git(self.clone, "push", "-q", "origin", "HEAD:main")

    def test_guard_paths(self):
        for path in ("marble/city/assets/steps/deploy.py", "marble/city/assets/steps/undo.py",
                     "marble/city/tests/test_x.py", "marble/city/tests/fixtures/a.json",
                     "marble/city/formulas/marble-change.toml", "docs/adr/0006-self-improvement.md",
                     "marble/docs/adr/0015-marble-repo-governed-by-decapod.md", "tests/test_x.py",
                     "host/tests/test_host_pin.py", "marble/city/state_checks/test_x.py"):
            with self.subTest(path=path):
                self.assertTrue(report.is_guard_file(path))
        for path in ("marble/city/assets/steps/report.py", "marble/city/formulas/x.md",
                     "marble/city/formulas/sub/x.toml", "docs/adr-notes.md", "calendar/Caddyfile",
                     "marble/docs/adr/sub/x.md", "marble/tests/test_x.py", "marble/docs/x.md"):
            with self.subTest(path=path):
                self.assertFalse(report.is_guard_file(path))

    def test_only_this_passs_commits_count(self):
        self.commit("marble/city/assets/steps/deploy.py", "x", "c1\n\nMarble-Change: ma-1/c1")
        self.commit("marble/city/assets/steps/plan.py", "y", "other\n\nMarble-Change: ma-12/c1")
        self.commit("calendar/Caddyfile", "z", "c2\n\nMarble-Change: ma-1/c2")
        with patch.object(report, "CLONE", str(self.clone)):
            self.assertEqual(report.guard_files_line("ma-1"),
                             "Guard files touched: marble/city/assets/steps/deploy.py.")
            self.assertEqual(report.guard_files_line("ma-9"), "Guard files touched: none.")

    def test_marbles_own_repository_is_read_too(self):
        """ADR-0015 step 5: once Marble's clone is its own repository, the
        pass's commits there count as well."""
        root = Path(self.tmp.name)
        state_origin, state = root / "state.git", root / "state"
        self.git(root, "init", "-q", "--bare", "-b", "main", str(state_origin))
        self.git(root, "clone", "-q", str(state_origin), str(state))
        (state / "AGENTS.md").write_text("a")
        self.git(state, "add", "-A")
        self.git(state, "commit", "-q", "-m", "docs\n\nMarble-Change: ma-1/c2")
        self.git(state, "push", "-q", "origin", "HEAD:main")
        self.commit("marble/city/assets/steps/deploy.py", "x", "c1\n\nMarble-Change: ma-1/c1")
        with patch.object(report, "CLONE", str(state)), patch.object(report, "MARBLE_CLONE", str(self.clone)):
            self.assertEqual(report.pass_paths("ma-1"), {"AGENTS.md", "marble/city/assets/steps/deploy.py"})
        with patch.object(report, "CLONE", str(self.clone)), patch.object(report, "MARBLE_CLONE", None):
            self.assertEqual(report.pass_paths("ma-1"), {"marble/city/assets/steps/deploy.py"})

    def test_an_unreadable_clone_says_so(self):
        line = report.guard_files_line("ma-1")
        self.assertTrue(line.startswith("Guard files touched: cannot derive ("), line)

    @patch.object(report, "limits_lines", return_value=["Limits widened: none."])
    @patch.object(report, "bd_json")
    @patch.object(report, "mail")
    @patch.object(report, "forgejo")
    @patch.object(report, "done")
    @patch.object(report, "previous_verdict", return_value=(False, None))
    @patch.object(report, "ranking_line", lambda *a, **k: None)
    @patch.object(report, "PASS", "ma-fixture")
    @patch.object(report, "PASS_DIR", Path("/tmp/test-pass"))
    @patch("pathlib.Path.read_text", return_value='{"answer": "test answer"}')
    @patch("json.loads", side_effect=[{"answer": "test answer"}, {"claims": {"files": [], "units": []}}, []])
    @patch.object(report, "host_lines", new=lambda d: ["loving-kypris: not surveyed this pass."])
    @patch.object(report, "paphos_lines", new=lambda d: ["paphos: not surveyed this pass."])
    # json.loads answers in turn above; the classify verdict is not one of them.
    @patch.object(report, "classify_note_lines", new=lambda d: [])
    @patch.object(report, "mother_lines", return_value=["mother: not surveyed this pass."])
    @patch.object(report, "holds_lines", return_value=[])
    @patch.object(report, "served_line", return_value=None)
    def test_a_pass_that_edits_deploy_names_it_in_its_report(self, *mocks):
        mock_bd_json, mock_mail = mocks[-2], mocks[-3]
        self.commit("marble/city/assets/steps/deploy.py", "weaker guard",
                    "deploy: loosen\n\nMarble-Change: ma-fixture/c1")
        mock_bd_json.side_effect = [
            [{"id": "ma-fixture", "metadata": {"marble.model": "m", "gc.outcome": "pass"}}],
            [{"metadata": {"marble.step": "deploy", "gc.outcome": "pass", "marble.result": "applied",
                           "marble.change": "c1", "marble.title": "loosen"},
              "close_reason": "deployed", "notes": "deployed"}],
            [],
        ]
        with patch.object(report, "CLONE", str(self.clone)):
            report.main()
        bodies = [c[0][1] for c in mock_mail.call_args_list if c[0][0].startswith("Report")]
        self.assertEqual(len(bodies), 1)
        self.assertIn("Guard files touched: marble/city/assets/steps/deploy.py.", bodies[0].splitlines())


class TestPreexisting(unittest.TestCase):
    """The Report names failures that verify found from before the pass
    (home-manager-832c.11.32, pass ma-e5fhd)."""

    def test_line_from_verify_metadata(self):
        steps = [{"metadata": {"marble.step": "verify", "gc.outcome": "pass",
                               "marble.preexisting": "mother-recovery-checkpoint.service"}},
                 {"metadata": {"marble.step": "deploy", "marble.preexisting": "ignored.service"}}]
        self.assertEqual(report.preexisting_line(steps),
                         "Already failed before the pass began, not caused by it and not failing it: "
                         "mother-recovery-checkpoint.service.")

    def test_no_line_without_preexisting(self):
        self.assertIsNone(report.preexisting_line([{"metadata": {"marble.step": "verify", "marble.preexisting": ""}}]))
        self.assertIsNone(report.preexisting_line([]))


    @patch.object(report, "limits_lines", return_value=["Limits widened: none."])
    @patch.object(report, "bd_json")
    @patch.object(report, "mail")
    @patch.object(report, "forgejo")
    @patch.object(report, "done")
    @patch.object(report, "previous_verdict", return_value=(False, None))
    @patch.object(report, "ranking_line", lambda *a, **k: None)
    @patch.object(report, "PASS", "ma-current")
    @patch.object(report, "PASS_DIR", Path("/tmp/test-pass"))
    @patch("pathlib.Path.read_text", return_value='{"answer": "test answer"}')
    @patch("json.loads", side_effect=[
        {"answer": "test answer"},
        {"claims": {"files": [], "units": []}},
        []
    ])
    @patch.object(report, "host_lines", new=lambda d: ["loving-kypris: not surveyed this pass."])
    @patch.object(report, "paphos_lines", new=lambda d: ["paphos: not surveyed this pass."])
    # json.loads answers in turn above; the classify verdict is not one of them.
    @patch.object(report, "classify_note_lines", new=lambda d: [])
    @patch.object(report, "mother_lines", return_value=["mother: not surveyed this pass."])
    @patch.object(report, "holds_lines", return_value=[])
    @patch.object(report, "served_line", return_value=None)
    def test_report_lists_preexisting_failures(self, mock_holds, mock_served, mock_mother, mock_json_loads, mock_read_text, mock_prev_failed, mock_done, mock_forgejo, mock_mail, mock_bd_json, mock_limits):
        """The Report names verify's pre-existing failures (home-manager-832c.11.32)."""
        mock_bd_json.side_effect = [
            [{"id": "ma-current", "metadata": {"marble.model": "test-model"}}],
            [{"metadata": {"marble.step": "deploy", "gc.outcome": "pass", "marble.result": "applied",
                           "marble.change": "c1", "marble.title": "test change"},
              "close_reason": "deployed", "notes": "deployed"},
             {"metadata": {"marble.step": "verify", "gc.outcome": "pass",
                           "marble.preexisting": "mother-recovery-checkpoint.service"}}],
            [],
        ]
        report.main()
        bodies = [c[0][1] for c in mock_mail.call_args_list if c[0][0].startswith("Report for pass")]
        self.assertEqual(len(bodies), 1)
        self.assertIn("Already failed before the pass began, not caused by it and not failing it: "
                      "mother-recovery-checkpoint.service.", bodies[0])
        self.assertIn("mother-recovery-checkpoint.service", mock_done.call_args[0][1])


class TestFailingNoticeOnNewCauses(unittest.TestCase):
    """A failing pass is loud when its failure causes differ from the previous
    pass's, and every failed pass mails its Report (home-manager-832c.11.35:
    ma-e5fhd failed for new reasons after ma-c3510 and said 'Nothing to send')."""

    def run_pass(self, pass_id, steps, previous_roots, root_meta=None, extra=()):
        """main() for one pass whose steps are `steps`, after `previous_roots`;
        extra answers any later bead store reads. Returns (mail calls, the root
        metadata the pass recorded)."""
        with tempfile.TemporaryDirectory() as tmp:
            pass_dir = Path(tmp)
            (pass_dir / "context.json").write_text(json.dumps({"claims": {"files": [], "units": []}}))
            root = {"id": pass_id, "metadata": root_meta or {"marble.model": "m"}}
            with patch.object(report, "bd_json", side_effect=[[root], steps, [], previous_roots, *extra]) as bd, \
                 patch.object(report, "mail") as mail, \
                 patch.object(report, "done") as done, \
                 patch.object(report, "ranking_line", lambda *a, **k: None), \
                 patch.object(report, "limits_lines", return_value=["Limits widened: none."]), \
                 patch.object(report, "PASS", pass_id), \
                 patch.object(report, "PASS_DIR", pass_dir):
                report.main()
        self.bead_reads = [c.args for c in bd.call_args_list]
        return mail.call_args_list, done.call_args[0][3]

    @staticmethod
    def failed_step(step, reason):
        return {"metadata": {"marble.step": step, "gc.outcome": "fail"}, "close_reason": reason}

    def passes(self, first_steps, second_steps):
        """Two consecutive passes; the loud failing Notices each one sent."""
        first_mail, first_meta = self.run_pass("ma-first1", first_steps, [])
        previous = [{"id": "ma-first1", "created_at": "2026-12-01T05:15:00Z",
                     "metadata": dict(first_meta, **{"gc.outcome": "pass", "marble.model": "m"})}]
        second_mail, _ = self.run_pass("ma-second", second_steps, previous)
        loud = lambda calls: [c for c in calls if c[1].get("loud")]  # noqa: E731
        return loud(first_mail), loud(second_mail), first_mail, second_mail

    def test_one_rollback_page_not_three_for_gcg_967469(self):
        def row(**values):
            return {"metadata": {"gc.outcome": "fail", **values}}
        steps = [row(**{"gc.kind": "fanout", "gc.step_id": "marble-request.plan-fanout"}),
                 row(**{"marble.step": "settle", "marble.change": "c1"}),
                 row(**{"marble.step": "undo", "marble.change": "c1", "marble.undo": "undo-failed",
                        "marble.undo_notice": "sent"})]
        with patch.object(report, "deploy_lines", return_value=([], True, [("c1", "gateway", "failed")])):
            def pages():
                calls, _ = self.run_pass("gcg-967469", steps, [])
                return [c for c in calls if c.kwargs.get("kind", "exception") == "exception"]
            self.assertEqual(pages(), [])  # undo already delivered
            steps[-1]["metadata"].pop("marble.undo_notice")
            fallback = pages()
            self.assertEqual(len(fallback), 1)
            self.assertEqual(fallback[0].kwargs["key"], "marble-undo-broken-gcg-967469-c1")
            steps.append(row(**{"marble.step": "verify", "marble.broke": "other.service"}))
            self.assertEqual(len(pages()), 2)  # unrelated problem still visible

    def test_different_causes_send_two_notices(self):
        first, second, _, _ = self.passes(
            [self.failed_step("verify", "unit mother-recovery-checkpoint.service failed")],
            [self.failed_step("prepare", "worktree ma-second-c1 already exists")])
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertIn("new reason", second[0][0][0])
        self.assertIn("worktree", second[0][0][1])

    def test_same_cause_sends_one_notice(self):
        # Only the pass id and a count differ: the cause is the same.
        first, second, _, _ = self.passes(
            [self.failed_step("verify", "2 units failed in pass ma-first1")],
            [self.failed_step("verify", "3 units failed in pass ma-second")])
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_a_failed_pass_with_no_change_mails_its_report(self):
        _, _, first_mail, second_mail = self.passes(
            [self.failed_step("verify", "unit a.service failed")],
            [self.failed_step("verify", "unit a.service failed")])
        for calls in (first_mail, second_mail):
            reports = [c for c in calls if c[0][0].startswith("Report for pass")]
            self.assertEqual(len(reports), 1)
            self.assertIn("Failed: verify: unit a.service failed.", reports[0][0][1])

    def test_a_clean_pass_without_changes_sends_nothing(self):
        calls, meta = self.run_pass("ma-clean", [], [])
        self.assertEqual(calls, [])
        self.assertEqual(meta["marble.failing_causes"], "[]")

    def test_a_pass_without_a_free_model_mails_a_plain_report(self):
        # home-manager-832c.11.38 M4: a failed model pick sent nothing at all.
        for failure in ("model-temporary", "no-free-model"):
            with self.subTest(failure=failure):
                steps = [{"metadata": {"marble.step": "pick-model", "gc.outcome": "fail"},
                          "close_reason": "Every candidate failed. The pass ends."},
                         {"metadata": {"marble.step": "verify", "gc.outcome": "pass",
                                       "marble.preexisting": "a.service"}}]
                calls, meta = self.run_pass("ma-nomodel", steps, [],
                                            {"marble.model": "none", "marble.failure": failure})
                reports = [c for c in calls if c[0][0].startswith("Report for pass")]
                self.assertEqual(len(reports), 1)
                body = reports[0][0][1]
                self.assertIn(f"No free model was available ({failure}), so the pass ran no "
                              "model step and changed nothing.", body)
                self.assertIn("Every candidate failed.", body)
                self.assertIn("a.service", body)
                self.assertFalse(reports[0][1].get("loud"))
                # it still counts as neither failing nor working again
                self.assertEqual([c for c in calls if c[1].get("loud")], [])
                self.assertEqual(meta["marble.failing"], "no")

    POST = {"marble.model": "m", "gc.var.kind": "post-update"}

    @staticmethod
    def rehearsal_timeout(failure_class="transient"):
        """factory-upgrade as pass gcg-202033 ended: three attempts that timed
        out, then the retry's control bead."""
        attempt = {"metadata": {"marble.step": "factory-upgrade", "gc.outcome": "fail",
                                "marble.result": "failed", "gc.failure_class": failure_class,
                                "gc.failure_reason": "rehearsal_timeout"},
                   "close_reason": "Factory image localhost/marble:edge-1-2 (tools): not shipped: "
                                   "the rehearsal took over 230 s."}
        control = {"metadata": {"marble.step": "factory-upgrade", "gc.outcome": "fail", "gc.kind": "retry",
                                "gc.failure_class": failure_class, "gc.failure_reason": "rehearsal_timeout"}}
        return [attempt, attempt, attempt, control]

    def root(self, pass_id, meta, created):
        return {"id": pass_id, "created_at": created,
                "metadata": dict(meta, **{"gc.outcome": "pass", "marble.model": "m", "gc.var.kind": "post-update"})}

    def test_a_first_transient_failure_sends_only_the_silent_report(self):
        calls, meta = self.run_pass("gcg-first", self.rehearsal_timeout(), [], self.POST)
        self.assertEqual([c for c in calls if c[1].get("loud")], [])
        reports = [c for c in calls if c[0][0].startswith("Report for pass")]
        self.assertEqual(len(reports), 1)
        self.assertIn("Failed: factory-upgrade: Factory image", reports[0][0][1])
        self.assertEqual(meta["marble.failing"], "yes")
        self.assertEqual(meta["marble.failing_causes"], "[]")

    def test_the_same_transient_failure_in_two_passes_in_a_row_is_loud(self):
        steps = self.rehearsal_timeout()
        _, first = self.run_pass("gcg-first", steps, [], self.POST)
        previous = [self.root("gcg-first", first, "2026-12-11T05:15:00Z")]
        calls, second = self.run_pass("gcg-second", steps, previous, self.POST, extra=[steps])
        loud = [c for c in calls if c[1].get("loud")]
        self.assertEqual(len(loud), 1, calls)
        self.assertIn("passes are failing", loud[0][0][0])
        self.assertIn("the rehearsal took over 230 s", loud[0][0][1])
        # A third such pass in a row stays quiet: its causes are the same again.
        previous = [self.root("gcg-second", second, "2026-12-12T05:15:00Z")]
        calls, _ = self.run_pass("gcg-third", steps, previous, self.POST, extra=[steps])
        self.assertEqual([c for c in calls if c[1].get("loud")], [])

    def test_a_pass_of_another_kind_in_between_does_not_hide_the_repeat(self):
        steps = self.rehearsal_timeout()
        _, first = self.run_pass("gcg-first", steps, [], self.POST)
        pre = {"id": "gcg-pre", "created_at": "2026-12-11T22:00:00Z",
               "metadata": {"gc.outcome": "pass", "marble.model": "m", "gc.var.kind": "pre-update",
                            "marble.failing": "no", "marble.failing_causes": "[]"}}
        roots = [self.root("gcg-first", first, "2026-12-11T05:15:00Z"), pre]
        calls, _ = self.run_pass("gcg-second", steps, roots, self.POST, extra=[steps])
        self.assertEqual(len([c for c in calls if c[1].get("loud")]), 1, calls)
        self.assertIn("gc.root_bead_id=gcg-first", self.bead_reads[-1])

    def test_a_hard_failure_is_still_loud(self):
        calls, meta = self.run_pass("gcg-first", self.rehearsal_timeout("hard"), [], self.POST)
        loud = [c for c in calls if c[1].get("loud")]
        self.assertEqual(len(loud), 1, calls)
        self.assertIn("passes are failing", loud[0][0][0])
        self.assertNotEqual(meta["marble.failing_causes"], "[]")

    @staticmethod
    def upgrade_failure(reason, failure_class="transient", **meta):
        return {"metadata": {"marble.step": "factory-upgrade", "gc.outcome": "fail", "marble.result": "failed",
                              "gc.failure_class": failure_class, "gc.failure_reason": reason, **meta},
                "close_reason": f"Factory image localhost/marble:edge-1-2 (tools): not shipped: {reason}."}

    def loud(self, calls):
        return [c for c in calls if c[1].get("loud")]

    def second_pass(self, first_steps, second_steps):
        """Two post-update passes in a row: (the second's mail calls, its metadata)."""
        _, first = self.run_pass("gcg-first", first_steps, [], self.POST)
        previous = [self.root("gcg-first", first, "2026-12-11T05:15:00Z")]
        return self.run_pass("gcg-second", second_steps, previous, self.POST, extra=[first_steps])

    def test_alternating_transient_reasons_are_loud_the_second_time(self):
        # H3: a slow disk times out one day and makes the store write the next.
        calls, _ = self.second_pass([self.upgrade_failure("rehearsal_timeout")],
                                    [self.upgrade_failure("volume_copy_store_write")])
        self.assertEqual(len(self.loud(calls)), 1, calls)
        self.assertIn("passes are failing", self.loud(calls)[0][0][0])

    def test_a_transient_failure_of_another_step_is_loud_at_once(self):
        # M1: only factory-upgrade waits a pass.
        step = {"metadata": {"marble.step": "factory-build", "gc.outcome": "fail",
                             "gc.failure_class": "transient", "gc.failure_reason": "build_timeout"},
                "close_reason": "the build took too long"}
        calls, meta = self.run_pass("gcg-first", [step], [], self.POST)
        self.assertEqual(len(self.loud(calls)), 1, calls)
        self.assertNotEqual(meta["marble.failing_causes"], "[]")

    def passes_then(self, earlier, steps, reads=None):
        """A post-update pass with `steps` after the counted passes `earlier`
        (each a list of steps, oldest first). Returns its mail calls. reads:
        the store's answers to its reads of earlier passes, newest first."""
        _, failed = self.run_pass("gcg-e", self.rehearsal_timeout(), [], self.POST)
        clean = {"marble.failing": "no", "marble.failing_causes": "[]"}
        roots = [self.root(f"gcg-e{i}", failed if report.failed_steps(e) else clean,
                           f"2026-12-0{i + 1}T05:15:00Z") for i, e in enumerate(earlier)]
        calls, _ = self.run_pass("gcg-now", steps, roots, self.POST,
                                 extra=reads if reads is not None else list(reversed(earlier)))
        return calls
    SKIPPED = [{"metadata": {"marble.step": "factory-upgrade", "gc.outcome": "pass", "marble.result": "skipped"},
                "close_reason": "nothing to upgrade"}]
    def test_a_transient_failure_two_passes_after_another_is_loud(self):
        # F4: fail, pass, fail. The pass in between shipped the image.
        shipped = [{"metadata": {"marble.step": "factory-upgrade", "gc.outcome": "pass"},
                    "close_reason": "shipped"}]
        calls = self.passes_then([self.rehearsal_timeout(), shipped], self.rehearsal_timeout())
        self.assertEqual(len(self.loud(calls)), 1, calls)
    def test_a_transient_failure_after_a_skip_after_a_failure_is_loud(self):
        # F4: fail, skip, fail: factory-build built nothing on the skip day.
        calls = self.passes_then([self.rehearsal_timeout(), self.SKIPPED], self.rehearsal_timeout())
        self.assertEqual(len(self.loud(calls)), 1, calls)
    def test_a_transient_failure_after_three_clean_passes_is_quiet(self):
        # Only the last QUIET_WINDOW passes count: a failure four passes back is forgotten.
        calls = self.passes_then([self.rehearsal_timeout(), self.SKIPPED, self.SKIPPED, self.SKIPPED],
                                 self.rehearsal_timeout())
        self.assertEqual(self.loud(calls), [], calls)
        self.assertEqual(len([r for r in self.bead_reads if any("gc.root_bead_id=gcg-e" in a for a in r)]),
                         report.QUIET_WINDOW, self.bead_reads)
    def test_a_failed_read_of_an_older_pass_in_the_window_makes_the_failure_loud(self):
        err = subprocess.CalledProcessError(1, ["gc", "ready"])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            calls = self.passes_then([self.SKIPPED, self.SKIPPED], self.rehearsal_timeout(),
                                     reads=[self.SKIPPED, err])
        self.assertEqual(len(self.loud(calls)), 1, calls)
        self.assertIn("cannot read the previous pass", stderr.getvalue())
    def test_a_hard_failure_in_the_previous_pass_makes_a_transient_one_loud(self):
        calls, _ = self.second_pass([self.upgrade_failure("rollback_failed", "hard")],
                                    [self.upgrade_failure("rehearsal_timeout")])
        self.assertEqual(len(self.loud(calls)), 1, calls)

    def test_a_hard_attempt_with_a_transient_control_bead_is_loud(self):
        control = {"metadata": {"marble.step": "factory-upgrade", "gc.outcome": "fail", "gc.kind": "retry",
                                "gc.failure_class": "transient", "gc.failure_reason": "rehearsal_timeout"}}
        steps = [self.upgrade_failure("rehearsal_timeout"), self.upgrade_failure("doctor_regression", "hard"),
                 control]
        calls, meta = self.run_pass("gcg-first", steps, [], self.POST)
        self.assertEqual(len(self.loud(calls)), 1, calls)
        self.assertNotEqual(meta["marble.failing_causes"], "[]")

    def test_a_pass_that_applied_a_change_is_loud(self):
        # M2: a pass that changed something, whole or in part, never waits.
        for change in ({"metadata": {"marble.step": "deploy", "gc.outcome": "pass", "marble.result": "applied"},
                        "close_reason": "deployed"},
                       {"metadata": {"marble.step": "factory-packs", "gc.outcome": "fail",
                                     "marble.pushed": "yes", "marble.commit": "abc"},
                        "close_reason": "pushed, then failed"},
                       {"metadata": {"marble.step": "undo", "gc.outcome": "pass", "marble.undo": "undone"},
                        "close_reason": "undone"}):
            with self.subTest(change=change["metadata"]):
                calls, _ = self.run_pass("gcg-first", [self.upgrade_failure("rehearsal_timeout"), change], [],
                                         self.POST)
                self.assertTrue(self.loud(calls), calls)

    def test_a_hard_failure_beside_a_quiet_one_repeats_with_its_own_wording(self):
        # L2: pass 1 is loud for H only; pass 2 has H and T again.
        hard = self.failed_step("verify", "unit a.service failed")
        steps = [hard, self.upgrade_failure("rehearsal_timeout")]
        first_calls, first = self.run_pass("gcg-first", steps, [], self.POST)
        self.assertEqual(len(self.loud(first_calls)), 1)
        self.assertNotIn("factory-upgrade", first["marble.failing_causes"])  # L3: loud causes only
        previous = [self.root("gcg-first", first, "2026-12-11T05:15:00Z")]
        calls, _ = self.run_pass("gcg-second", steps, previous, self.POST, extra=[steps])
        loud = self.loud(calls)
        self.assertEqual(len(loud), 1, calls)
        self.assertIn("a retried failure repeated", loud[0][0][0])

    def test_a_failed_read_of_the_previous_pass_makes_the_failure_loud(self):
        # L1: a bd read that fails on a slow disk must not hide the failure.
        previous = [self.root("gcg-first", {"marble.failing": "no", "marble.failing_causes": "[]"},
                              "2026-12-11T05:15:00Z")]
        err = subprocess.CalledProcessError(1, ["gc", "ready"])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            calls, meta = self.run_pass("gcg-second", self.rehearsal_timeout(), previous, self.POST, extra=[err])
        self.assertEqual(len(self.loud(calls)), 1, calls)
        self.assertIn("cannot read the previous pass", stderr.getvalue())
        self.assertEqual(meta["marble.failing"], "yes")

    def test_a_quiet_failure_then_a_clean_pass_says_works_again(self):
        _, first = self.run_pass("gcg-first", self.rehearsal_timeout(), [], self.POST)
        previous = [self.root("gcg-first", first, "2026-12-11T05:15:00Z")]
        applied = {"metadata": {"marble.step": "deploy", "gc.outcome": "pass", "marble.result": "applied"},
                   "close_reason": "deployed"}
        calls, meta = self.run_pass("gcg-second", [applied], previous, self.POST)
        self.assertTrue(any(c[0][0] == "passes work again" for c in calls), calls)
        self.assertEqual(meta["marble.failing"], "no")

    def test_previous_causes_not_recorded_make_a_transient_failure_loud_after_one(self):
        # The previous pass predates marble.failing_causes and failed factory-upgrade.
        previous = [{"id": "gcg-old", "created_at": "2026-12-11T05:15:00Z",
                     "metadata": {"gc.outcome": "pass", "marble.model": "m", "gc.var.kind": "post-update",
                                  "marble.failing": "yes"}}]
        calls, _ = self.run_pass("gcg-second", self.rehearsal_timeout(), previous, self.POST,
                                 extra=[self.rehearsal_timeout()])
        self.assertEqual(len(self.loud(calls)), 1, calls)

    def test_unrecorded_previous_causes_count_as_different(self):
        self.assertTrue(report.failing_notice_due(["verify: x"], True, None))
        self.assertFalse(report.failing_notice_due(["verify: x"], True, ["verify: x"]))
        self.assertFalse(report.failing_notice_due([], True, ["verify: x"]))


class TestRankingInReport(unittest.TestCase):
    """The maintenance Report names the city's latest ranking: only model-rank
    passes write models/ranking.json (home-manager-832c.11.34)."""

    def state(self, tmp, head="nvidia/nem-a", prev_head="gemini/gem-a"):
        state = Path(tmp) / "state"
        state.mkdir()
        doc = {"ranked_at": "2026-12-01", "head": head, "order": [head, prev_head],
               "counts": {"ranked": 18, "unranked": 2}, "models": [{"ref": head}, {"ref": prev_head}]}
        prev = dict(doc, head=prev_head, order=[prev_head, head],
                    models=[{"ref": prev_head}, {"ref": head}])
        (state / "model-ranking.json").write_text(json.dumps(doc))
        (state / "ranking.prev.json").write_text(json.dumps(prev))
        return state

    def test_report_uses_latest_ranking_from_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            line = report.ranking_line(Path(tmp), latest=True, state=self.state(tmp))
        self.assertEqual(line, "Latest model ranking (2026-12-01): Ranked 18 free model(s) and put "
                               "nvidia/nem-a first (was gemini/gem-a), 2 re-ranked; "
                               "2 unranked model(s) placed last in catalog order.")

    def test_report_names_ranked_models_the_table_does_not_admit(self):
        # Bead home-manager-832c.10.18: the live ranking put four Gemini models
        # first that providers.json does not admit; the Report must say so.
        with tempfile.TemporaryDirectory() as tmp:
            state = self.state(tmp)
            doc = json.loads((state / "model-ranking.json").read_text())
            doc["not_admitted"] = [
                {"ref": "gemini/gemini-3.8-flash", "status": "ranked",
                 "reason": "providers.json admits its provider but not this model"},
                {"ref": "gemini/gemini-3.7-flash", "status": "ranked", "reason": "x"},
                {"ref": "groq/never-vouched", "status": "unranked", "reason": "x"}]
            (state / "model-ranking.json").write_text(json.dumps(doc))
            line = report.ranking_line(Path(tmp), latest=True, state=state)
        self.assertTrue(line.endswith(
            "; 2 ranked model(s) not admitted by providers.json, so never in the combo: "
            "gemini/gemini-3.8-flash, gemini/gemini-3.7-flash."), line)

    def test_rank_report_keeps_reading_only_the_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(report.ranking_line(Path(tmp), state=self.state(tmp)))

    def test_no_state_no_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(report.ranking_line(Path(tmp), latest=True, state=Path(tmp) / "none"))

    def test_main_mails_the_ranking_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            pass_dir = Path(tmp) / "pass"
            pass_dir.mkdir()
            (pass_dir / "context.json").write_text(json.dumps({"claims": {"files": [], "units": []}}))
            steps = [{"metadata": {"marble.step": "deploy", "marble.result": "applied",
                                   "marble.change": "c1"}, "notes": "log-noise: x", "close_reason": "x"}]
            with patch.object(report.model_rank, "STATE", self.state(tmp)), \
                 patch.object(report, "bd_json", side_effect=[[{"id": "ma-r", "metadata": {}}], steps, [], []]), \
                 patch.object(report, "mail") as mail, patch.object(report, "done"), \
                 patch.object(report, "limits_lines", return_value=["Limits widened: none."]), \
                 patch.object(report, "PASS", "ma-r"), patch.object(report, "PASS_DIR", pass_dir):
                report.main()
        body = next(c[0][1] for c in mail.call_args_list if c[0][0].startswith("Report for pass"))
        self.assertIn("Latest model ranking (2026-12-01): Ranked 18", body)


FAILED_PASSES = Path(__file__).resolve().parent / "fixtures" / "failed-passes"


class TestRecordedPasses(unittest.TestCase):
    """Recorded passes from loving-kypris (bead store dumps of the root and its
    steps, beside plan/context/classify/request from the pass dir), run through
    main() as the report step found them."""

    def run_recorded(self, pass_id):
        """(the mailed Report body or "", the root metadata the step recorded)."""
        src = FAILED_PASSES / pass_id
        root = json.loads((src / "root.json").read_text())
        steps = json.loads((src / "steps.json").read_text())
        # [] answers counted_roots() for a retried factory-upgrade failure.
        with patch.object(report, "bd_json", side_effect=[[root], steps, []]), \
             patch.object(report, "self_filed_line", return_value=None), \
             patch.object(report, "previous_verdict", return_value=(False, None)), \
             patch.object(report, "answer_request", return_value=None), \
             patch.object(report, "mail") as mail, \
             patch.object(report, "done") as done, \
             patch.object(report, "ranking_line", lambda *a, **k: None), \
             patch.object(report, "limits_lines", return_value=["Limits widened: none."]), \
             patch.object(report, "PASS", pass_id), \
             patch.object(report, "PASS_DIR", src):
            report.main()
        bodies = [c[0][1] for c in mail.call_args_list if c[0][0].startswith("Report for")]
        return (bodies[0] if bodies else ""), done.call_args[0][3]

    def test_every_failed_root_carries_a_failure_reason(self):
        # home-manager-832c.11.20: these roots carried only marble.failing=yes.
        for pass_id in ("ma-e5fhd", "ma-6d7bn", "ma-c3510", "ma-kgrh"):
            with self.subTest(pass_id=pass_id):
                _, meta = self.run_recorded(pass_id)
                self.assertEqual(meta["marble.failing"], "yes")
                self.assertTrue(meta.get("marble.failure_reason"), meta)

    def test_the_reason_is_the_first_failed_step(self):
        # ma-e5fhd: prepare failed at 06:13; deploy, settle, undo and the
        # factory upgrade failed after it.
        _, meta = self.run_recorded("ma-e5fhd")
        self.assertTrue(meta["marble.failure_reason"].startswith(
            "prepare (ma-z776w): Cannot prepare an isolated worktree"), meta["marble.failure_reason"])
        _, meta = self.run_recorded("ma-c3510")
        self.assertEqual(meta["marble.failure_reason"], "survey (ma-pdpni): Step survey timed out after 270s.")

    def test_a_clean_pass_records_no_reason(self):
        _, meta = self.run_recorded("ma-73d6k")
        self.assertEqual(meta["marble.failing"], "no")
        self.assertNotIn("marble.failure_reason", meta)

    def test_a_skipped_step_never_prints_none(self):
        # home-manager-832c.12.19: ma-73d6k's Report said '- Not deployed: None'
        # for the factory-upgrade retry control bead beside its attempt.
        body, _ = self.run_recorded("ma-73d6k")
        self.assertNotIn("None", body)
        skipped = [l for l in body.splitlines() if l.startswith("- Not deployed:")]
        self.assertEqual(skipped, ["- Not deployed: No new factory image to rehearse (factory-build built none)."])


class TestFailureReason(unittest.TestCase):
    """failure_reason() for passes the recorded ones do not cover."""

    def test_a_quiet_model_failure_names_itself_and_the_pick(self):
        steps = [{"id": "ma-p", "metadata": {"marble.step": "pick-model", "gc.outcome": "fail"},
                  "close_reason": "Every candidate failed."}]
        self.assertEqual(report.failure_reason({"marble.failure": "model-temporary"}, steps, []),
                         "model-temporary: Every candidate failed.")

    def test_no_request_is_not_a_failure(self):
        steps = [{"id": "ma-r", "metadata": {"marble.step": "request", "gc.outcome": "skipped"}}]
        self.assertIsNone(report.failure_reason({"marble.failure": "no-request"}, steps, []))

    def test_an_unanswered_request_is_the_reason(self):
        self.assertEqual(report.failure_reason({}, [], [], "cannot answer request: the model wrote no answer"),
                         "report: cannot answer request: the model wrote no answer")
        self.assertIsNone(report.failure_reason({}, [], [], "the model stopped", stalled="plan"))

    def test_a_failure_without_a_failed_step_uses_the_failing_line(self):
        self.assertEqual(report.failure_reason({}, [], ["freshness: 2 lookup failures; results are incomplete"]),
                         "freshness: 2 lookup failures; results are incomplete")

    def test_a_step_with_only_gc_failure_reason(self):
        steps = [{"id": "ma-u", "closed_at": "2026-12-01T06:00:00Z",
                  "metadata": {"marble.step": "factory-upgrade", "gc.outcome": "fail",
                               "gc.failure_reason": "volume_copy_failed"}}]
        self.assertEqual(report.failure_reason({}, steps, ["factory-upgrade"]),
                         "factory-upgrade (ma-u): volume_copy_failed")


class TestRestoreLine(unittest.TestCase):
    """Bead home-manager-832c.8.8.2.1: the Report names the nightly restore-test
    receipt's age and verdict, read from the real first receipt."""

    def test_the_real_receipt_reads_as_ok_with_its_age(self):
        self.assertEqual(report.restore_line(),
                         "Restore test: ok, 7 dumps restored on 2026-12-01 09:06 UTC "
                         "(2 h old; the limit is 7 d).")

    def test_a_stale_receipt_says_so(self):
        line = report.restore_line(lambda: report.backup_gate.summarize(
            RESTORE_FIXTURE, now=1796115964 + 9 * 86400))
        self.assertIn("9 d old, older than the 7 d limit", line)

    def test_a_failed_receipt_says_so(self):
        line = report.restore_line(lambda: report.backup_gate.summarize(
            dict(RESTORE_FIXTURE, ok=False, error="restore of joshu failed"), now=1796115964))
        self.assertIn("failed (restore of joshu failed)", line)

    def test_a_host_that_cannot_answer_still_gives_a_line(self):
        def broken():
            raise report.backup_gate.Unavailable("the host did not answer")
        self.assertEqual(report.restore_line(broken),
                         "Restore test: the receipt openclaw_db_logical_backups/restore-proof.json "
                         "could not be read (the host did not answer).")

    def test_the_default_read_goes_through_the_step_host(self):
        proc = subprocess.CompletedProcess(["ssh"], 0, json.dumps(RESTORE_FIXTURE).encode(), b"")
        with patch.object(report, "host", return_value=proc) as host:
            entry = report.backup_gate.restore_receipt(
                lambda script, timeout: report.host(script, timeout=timeout), now=1796115964)
            self.assertIsNone(entry["problem"])
        self.assertEqual(host.call_args.args[0], report.backup_gate.RESTORE_SCRIPT)

    def test_the_mailed_report_carries_the_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            pass_dir = Path(tmp)
            (pass_dir / "context.json").write_text(json.dumps({"claims": {"files": [], "units": []}}))
            root = {"id": "ma-restore", "metadata": {"marble.model": "m"}}
            failed = {"metadata": {"marble.step": "verify", "gc.outcome": "fail"}, "close_reason": "x"}
            with patch.object(report, "bd_json", side_effect=[[root], [failed], [], []]), \
                 patch.object(report, "mail") as mail, patch.object(report, "done"), \
                 patch.object(report, "ranking_line", lambda *a, **k: None), \
                 patch.object(report, "limits_lines", return_value=["Limits widened: none."]), \
                 patch.object(report, "PASS", "ma-restore"), patch.object(report, "PASS_DIR", pass_dir):
                report.main()
        body = next(c[0][1] for c in mail.call_args_list if c[0][0].startswith("Report for"))
        self.assertIn("Restore test: ok, 7 dumps restored on 2026-12-01 09:06 UTC", body)


class FailingNoticeTest(unittest.TestCase):
    """failing_notice is pure: the verdict alone picks the Notice."""
    def call(self, **kw):
        args = dict(fails=[], loud=[], loud_before=False, previous_causes=None, again=False,
                    was_failing=False, stalled=None, unanswered=None)
        args.update(kw)
        return report.failing_notice(**args)
    def test_a_clean_pass_after_clean_passes_says_nothing(self):
        self.assertIsNone(self.call())
    def test_a_clean_pass_after_failures_says_they_work_again(self):
        subject, _, loud, what = self.call(was_failing=True)
        self.assertEqual((subject, loud, what), ("passes work again", False, "works-again Notice"))
    def test_a_stalled_clean_pass_is_not_working_again(self):
        self.assertIsNone(self.call(was_failing=True, stalled="plan"))
    def test_a_first_loud_failure_says_passes_are_failing(self):
        with mock.patch.object(report, "failing_notice_due", return_value=True):
            subject, _, loud, _ = self.call(fails=["x failed"], loud=["x failed"])
        self.assertEqual((subject, loud), ("passes are failing", True))
    def test_a_new_reason_and_a_repeat_are_told_apart(self):
        with mock.patch.object(report, "failing_notice_due", return_value=True):
            self.assertEqual(self.call(fails=["x"], loud=["x"], loud_before=True)[0],
                             "passes fail for a new reason")
            self.assertEqual(self.call(fails=["x"], loud=["x"], loud_before=True, again=True)[0],
                             "a retried failure repeated")
class DeployLinesTest(unittest.TestCase):
    def test_a_skip_is_listed_and_changes_nothing(self):
        steps = [{"id": "s1", "notes": "another agent claimed x.service",
                  "metadata": {"marble.step": "deploy", "marble.result": "skipped", "marble.change": "c1"}}]
        with mock.patch.object(report, "change_plans", return_value={}):
            lines, changed, broken = report.deploy_lines(steps)
        self.assertEqual((lines, changed, broken), (["- Not deployed: another agent claimed x.service"], False, []))

if __name__ == "__main__":
    unittest.main(verbosity=2)
