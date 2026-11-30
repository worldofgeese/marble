#!/usr/bin/env python3
"""A unit image version bump is no change class: the plan step refuses it by name.

GLOSSARY.md, "Change class": an exact image tag is not a change class; an image
either floats or the unit carries a hold. The classify prompt stopped offering
the class (home-manager-832c.6.1), so plan.py retired it rather than keeping it
alive in the validator.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS / "steps"))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("plan_classes", ASSETS / "steps" / "plan.py")
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


def run_plan(proposed, verdict=None):
    """Run plan.main() over these changes; return (kept, dropped, outputs)."""
    with tempfile.TemporaryDirectory() as directory:
        pass_dir = Path(directory)
        context = {"claims": {"files": [], "units": []}}
        (pass_dir / "context.json").write_text(json.dumps(context))
        (pass_dir / "classify.json").write_text(json.dumps({"changes": proposed}))
        if verdict is not None:
            (pass_dir / "classify-check.json").write_text(json.dumps(verdict))
        outputs = []

        def capture(outcome, summary, metadata=None, root_metadata=None):
            outputs.append((outcome, summary, metadata))
            raise SystemExit(0)  # the real done() exits, so one call ends the step

        with patch.object(plan, "PASS_DIR", pass_dir), \
                patch.object(plan, "verify_after_fanout"), \
                patch.object(plan, "write_source"), \
                patch.object(plan, "done", side_effect=capture):
            try:
                plan.main()
            except SystemExit:
                pass
        result = json.loads((pass_dir / "plan.json").read_text())
        return result["changes"], result["dropped"], outputs


class VersionBumpRetiredTest(unittest.TestCase):
    def test_version_bump_is_not_a_class(self):
        self.assertNotIn("version-bump", plan.CLASSES)
        self.assertIn("version-bump", plan.RETIRED)

    def test_unit_version_bump_is_refused_by_name(self):
        kept, dropped, outputs = run_plan([
            {"class": "version-bump", "title": "Bump the gateway image to 3.9.2",
             "plan": "set Image=localhost/openclaw-docker-openclaw-gateway:3.9.2",
             "files": ["openclaw.quadlets"], "units": ["openclaw-gateway.service"],
             "check": "true"},
        ])
        self.assertEqual(kept, [])
        self.assertEqual(len(dropped), 1)
        self.assertIn("retired class 'version-bump'", dropped[0])
        self.assertIn("floats, or the unit carries a hold", dropped[0])
        self.assertEqual(outputs[0][0], "pass")  # the pass reports the drop

    def test_floating_tag_and_hold_are_still_accepted(self):
        kept, dropped, _ = run_plan([
            {"class": "config", "title": "Float the gateway image",
             "plan": "replace the exact tag with latest and add AutoUpdate=registry",
             "files": ["openclaw.quadlets"], "units": ["openclaw-gateway.service"],
             "check": "true"},
            {"class": "hold", "title": "Hold the gateway image below 4",
             "plan": "add an # marble-hold: line with the reason, the lift condition and the issue",
             "files": ["openclaw.quadlets"], "units": ["openclaw-gateway.service"],
             "check": "true"},
        ])
        self.assertEqual(dropped, [])
        self.assertEqual([c["class"] for c in kept], ["config", "hold"])


class ClassifyCheckVerdictTest(unittest.TestCase):
    """The classify check's refusal stops the pass before it spends a change."""

    def test_a_refused_plan_plans_nothing_and_reports_why(self):
        problems = ["item 1: `calendar-sync.service` is not in units.json"]
        kept, dropped, outputs = run_plan(
            [{"class": "config", "title": "Restart the sync", "plan": "restart it",
              "files": ["openclaw.quadlets"], "units": ["calendar-sync.service"],
              "check": "podman logs calendar | grep -c sync"}],
            verdict={"ok": False, "pass": "p1", "checked": "2026-11-30T00:00:00Z",
                     "problems": problems})
        self.assertEqual(kept, [])
        self.assertEqual(dropped, problems)
        outcome, summary, metadata = outputs[0]
        self.assertEqual(outcome, "pass")
        self.assertIn("the classify check refused the plan", summary)
        self.assertIn(problems[0], summary)
        self.assertEqual(metadata["marble.changes"], 0)

    def test_a_passing_verdict_plans_the_changes(self):
        kept, dropped, _ = run_plan(
            [{"class": "config", "title": "Float the image", "plan": "float it",
              "files": ["openclaw.quadlets"], "units": ["calendar.service"],
              "check": "podman logs calendar | grep -c up"}],
            verdict={"ok": True, "pass": "p1", "problems": []})
        self.assertEqual(dropped, [])
        self.assertEqual(len(kept), 1)


if __name__ == "__main__":
    unittest.main()
