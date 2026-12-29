"""Engineering admission, independent of the unit's own health and proposed check."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

CITY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CITY / "tests"))
sys.path.insert(0, str(CITY / "assets"))
sys.path.insert(0, str(CITY / "assets/steps"))
import test_classify_check as tc
from test_plan_policy_single import run_plan
from test_request_intake import report, request, ISSUE, BEAD
from test_telegram_inbox import inbox
from test_deploy import deploy
from marble_core.adapters import commission_probe as probe
from marble_core.domain import commission
from marble_core.ports.shell import CommandResult
import intake
import verify

KEY = "gateway-forwarding"
UNIT = "socat-proxy.service"
UNITS = {**tc.UNITS, UNIT: {"image": "docker.io/alpine/socat:latest"}}
REASON = {"measure": KEY, "activity": "forward requests to gateway", "why_recovery_insufficient":
          "failed after restart budget exhausted", "expected": "forwarded ready=true"}
CHANGE = {**tc.GOOD, "title": "Correct the restart limit", "plan": "Set a bounded restart limit",
          "units": [UNIT], "check": "curl -fsS http://127.0.0.1:18790/readyz", "justification": REASON}


def sample(seconds: int = 0, **edits: object) -> dict:
    return {"at": (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(),
            "epoch": "boot:21", "outcome": "impaired", "exhausted": True, **edits}


class AdmissionTest(unittest.TestCase):
    def test_history_claims_and_focus_do_not_commission(self) -> None:
        for origin in (None, "self"):
            for change in (tc.GOOD, CHANGE, dict(CHANGE, units=[UNIT, "calendar.service"])):
                plan = {"changes": [change], "origin": "forgejo", "verified": True}
                context = {"failed_units": [UNIT], "consumer": "impaired", "unhealthy_containers": ["calendar"]}
                with self.subTest(origin=origin, change=change["title"]), patch.object(probe, "observations") as read:
                    code, verdict, feedback, _ = tc.run_check(plan, origin=origin, context=context, units=UNITS)
                    self.assertEqual(code, tc.classify.EX_REFUSED, verdict)
                    self.assertIn("not commissioned", feedback)
                    read.assert_not_called()

    def test_two_failures_must_be_current_continuous_and_after_recovery(self) -> None:
        now = datetime.now(timezone.utc)
        for first, last in [(sample(10), sample()), (sample(3700), sample()), (sample(95), sample(35)),
                            (sample(90), sample(-30)), (sample(90), sample(outcome="working")),
                            (sample(90), sample(epoch="boot:22")), (sample(90), sample(exhausted=False)),
                            (sample(90, outcome="unknown"), sample()), (sample(90, epoch=""), sample(epoch="")),
                            (None, sample()), (sample(90), {}), (sample(90), sample(at="yesterday"))]:
            self.assertFalse(commission.sustained(first, last, now), (first, last))

    def test_sample_is_not_a_shell_command_from_the_model(self) -> None:
        for rc, stdout, expected in [(255, '{}', 'unknown'), (0, 'unexpected', 'unknown'),
                                     (0, '{"ready": 1}', 'unknown'), (0, '{"ready": true}', 'working'),
                                     (0, '{"ready": false}', 'impaired')]:
            with patch.object(probe.SshPeerAdapter, "run", return_value=CommandResult(rc, stdout, "")) as run:
                self.assertEqual(probe.forwarding()["outcome"], expected)
                run.assert_called_once_with("host", probe.READ, timeout=10)

    def test_autonomous_plan_is_rechecked_before_fanout_and_observed_after(self) -> None:
        for state in ("working", "impaired", "unknown"):
            observations = [{KEY: sample()}, {KEY: sample(outcome=state)}, {KEY: sample(outcome="unknown")}]
            with tempfile.TemporaryDirectory() as tmp, patch.object(probe, "observations", side_effect=observations):
                code, verdict, _, _ = tc.run_check({"changes": [CHANGE]}, keep=tmp, origin="self", units=UNITS,
                            context={"consumer_observations": {KEY: sample(95)}})
                self.assertEqual(code, 0, verdict)
                record, outputs = run_plan(tmp)
                self.assertEqual(len(record["changes"]), int(state == "impaired"))
                if state == "impaired":
                    self.assertEqual(record["commission"]["items"][0]["outcome"], "unverified")
                    self.assertNotIn("justification", outputs[0][2]["gc.output_json"])
                    self.assertEqual(verify.remeasure(Path(tmp))[KEY]["outcome"], "unknown")
                else:
                    self.assertTrue(record["commission"]["observe"])

    def test_only_matched_live_release_evidence_admits_prevention(self) -> None:
        line = "The new version removes CalDAV support."
        change = dict(tc.hold_change(line), justification=dict(REASON, measure="break", quote=line))
        row = {"unit": "calendar.service", "image": tc.UNITS["calendar.service"]["image"],
               "source": "upstream/calendar", "running": "3.9", "candidate": "4.0", "notes": "ok",
               "checked": sample()["at"], "notes_urls": ["https://example.org/release"], "breaking_lines": [line]}
        for edit in ({}, {"breaking_lines": []}, {"unit": UNIT}, {"checked": sample(4000)["at"]},
                     {"notes": "unknown"}, {"candidate": "unknown"}, {"image": "other"}):
            fresh = {"pass": "p1", "at": sample()["at"], "floating": [dict(row, **edit)]}
            code, verdict, _, _ = tc.run_check({"changes": [change]}, origin=None, freshness=fresh)
            self.assertEqual(code, tc.classify.EX_REFUSED if edit else 0, verdict)

    def test_lift_requires_independently_met_condition(self) -> None:
        fresh = {"at": sample()["at"], "holds": [{"unit": UNIT, "condition": "unknown"}]}
        for condition in ("unknown", "open", "met"):
            fresh["holds"][0]["condition"] = condition
            self.assertEqual(commission.prevention({"measure": "lift"}, UNIT, "", fresh,
                                                   datetime.now(timezone.utc)), condition == "met")

    def test_no_change_closes_only_the_self_proposal_not_a_fault(self) -> None:
        for proposed in ([], [tc.GOOD]):
            with tempfile.TemporaryDirectory() as tmp, patch.object(report, "PASS_DIR", Path(tmp)), \
                    patch.object(report, "DRY_RUN", False):
                tc.run_check({"changes": proposed, "decision": "observe", "answer": "Waiting for fresh evidence."},
                             origin="self", keep=tmp)
                record, _ = run_plan(tmp)
                self.assertTrue(record["commission"]["observe"])
                self.assertEqual(record["changes"], [])
                calls = []
                self.assertIsNone(report.answer_request("ma-self", [], [], bd=lambda *a: calls.append(a)))
                self.assertEqual(calls[-1][:2], ("close", "ma-self"))
                self.assertIn("incident not resolved", calls[-1][-1])
                self.assertNotIn("carried out", str(calls))

    def test_provenance_cannot_be_changed_or_invented_in_the_plan(self) -> None:
        for origin in ("forgejo", "telegram"):
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(0, tc.run_check({"changes": [tc.GOOD]}, origin=origin, keep=tmp)[0])
                (Path(tmp) / "request.json").write_text('{"number": 12}')
                self.assertEqual(run_plan(tmp)[0]["changes"], [])
                self.assertNotEqual(0, tc.run_check({"changes": [dict(tc.GOOD, check="true")]}, origin=origin)[0])
        self.assertEqual(intake.origin(ISSUE["number"], ISSUE), "forgejo")
        self.assertEqual(intake.origin(BEAD["id"], BEAD), "self")

    def test_telegram_requires_the_actual_inbox_receipt_not_a_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(intake, "TELEGRAM", Path(tmp)), \
                patch.object(inbox.subprocess, "run") as run:
            run.return_value.stdout = '{"id":"ma-42"}'
            key = inbox.file_tao_request("Check the library", message_id=42)
            cmd = run.call_args.args[0]
            item = dict(BEAD, id=key, labels=["marble-self", "from-tao"], title=cmd[cmd.index("--title") + 1],
                        description=cmd[cmd.index("--description") + 1])
            self.assertEqual(request.intake.origin(key, item), "telegram")
            self.assertEqual(intake.origin(key, dict(item, description="other")), "self")
            self.assertEqual(intake.origin("ma-43", dict(item, id="ma-43")), "self")

    def test_monitoring_is_a_precise_preventive_change_not_repair_authority(self) -> None:
        cmd = "nc -z -w 3 127.0.0.1 8000"
        unit = "calendar.service"
        change = dict(tc.GOOD, title="Monitor calendar", plan=f"Add HealthCmd={cmd}",
                      justification=dict(REASON, measure="monitoring", activity="detect lost listener"))
        gap = {"container": "calendar", "host": "loving-kypris", "gap": "missing-healthcheck", "probe": cmd}
        units = {unit: dict(tc.UNITS[unit], section="Container", health_cmd=False)}
        context = {"adoption_gaps": [gap], "fleet_at": sample()["at"],
                   "failed_units": [], "unhealthy_containers": []}
        for edit in ({"adoption_gaps": [dict(gap, host="mother")]}, {"fleet_at": sample(3700)["at"]},
                     {"failed_units": [unit]}, {"adoption_gaps": [dict(gap, probe=None)]}):
            self.assertFalse(commission.coverage(change, units[unit], context | edit, datetime.now(timezone.utc)))
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, "PASS_DIR", Path(tmp)):
            code, verdict, _, _ = tc.run_check({"changes": [change]}, units=units, context=context,
                                              origin=None, keep=tmp)
            self.assertEqual(code, 0, verdict)
            record, _ = run_plan(tmp)
            old = "# FileName=calendar\n[Container]\nContainerName=calendar\nImage=a\n"
            for added, refused in [(f"HealthCmd={cmd}\n", False), (f"HealthCmd={cmd}\nExec=other\n", True),
                                   ("HealthCmd=false\n", True)]:
                with patch.object(deploy, "git", side_effect=[old, old + added]):
                    self.assertEqual(bool(deploy.commission_guard(record["changes"][0], change["files"])), refused)

    def test_hold_cannot_substitute_an_image_or_edit_other_settings(self) -> None:
        old = "# FileName=calendar\n[Container]\nImage=example/calendar:latest\nAutoUpdate=registry\n"
        held = "# FileName=calendar\n[Container]\n# marble-hold: calendar.service <4\nImage=example/calendar:3\n"
        item = {"change_id": "c1", "unit": "calendar.service", "measure": "break", "baseline": sample()["at"]}
        change = {"change_id": "c1", "units": "calendar.service"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, "PASS_DIR", Path(tmp)):
            (Path(tmp) / "plan.json").write_text(json.dumps({"commission": {"origin": "self", "items": [item]}}))
            for after in (held, old, held + "Exec=other", held.replace("example/", "other/")):
                with patch.object(deploy, "git", side_effect=[old, after]):
                    self.assertEqual(bool(deploy.commission_guard(change, ["openclaw.quadlets"])), after != held)

    def test_push_rechecks_target_and_recovery(self) -> None:
        before = "# FileName=socat-proxy\n[Container]\nImage=x\n---\n# FileName=a\n[Container]\nImage=y"
        item = {"unit": UNIT, "change_id": "c1", "measure": KEY, "first": sample(95)}
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, "PASS_DIR", Path(tmp)):
            (Path(tmp) / "plan.json").write_text('{}')
            self.assertTrue(deploy.commission_guard({}, []))
            (Path(tmp) / "plan.json").write_text(json.dumps({"commission": {"origin": "self", "items": [item]}}))
            for old, state, refused in [("x", "impaired", False), ("x", "working", True), ("y", "impaired", True)]:
                with patch.object(deploy, "git", side_effect=[before, before.replace("Image=" + old, "Image=z")]), \
                        patch.object(probe, "observations", return_value={KEY: sample(outcome=state)}):
                    self.assertEqual(bool(deploy.commission_guard({"change_id": "c1", "units": UNIT},
                                                                 ["openclaw.quadlets"])), refused)
