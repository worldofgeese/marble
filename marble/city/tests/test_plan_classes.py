#!/usr/bin/env python3
"""A unit image version bump is no change class: the classify check refuses it by name.

GLOSSARY.md, "Change class": an exact image tag is not a change class; an image
either floats or the unit carries a hold. The classify prompt stopped offering
the class (home-manager-832c.6.1), so it is retired. Since bead
home-manager-832c.6.7 the class set lives only in the classify check
(assets/checks/classify.py), and plan.py fans out what the check passed.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
ASSETS = TESTS.parent / "assets"
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(ASSETS / "steps"))
sys.dont_write_bytecode = True

import test_classify_check as tc  # noqa: E402

classify = tc.classify
spec = importlib.util.spec_from_file_location("plan_classes", ASSETS / "steps" / "plan.py")
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


def check_then_plan(proposed):
    """Run the check, then plan.main() on its pass directory; return
    (check exit code, feedback, kept, dropped, outputs)."""
    with tempfile.TemporaryDirectory() as directory:
        code, _, feedback, _ = tc.run_check({"changes": proposed}, keep=directory)
        outputs = []

        def capture(outcome, summary, metadata=None, root_metadata=None, **_):
            outputs.append((outcome, summary, metadata))
            raise SystemExit(0)  # the real done() exits, so one call ends the step

        with patch.object(plan, "PASS_DIR", Path(directory)), \
                patch.object(plan, "verify_after_fanout"), \
                patch.object(plan, "write_source"), \
                patch.object(plan, "done", side_effect=capture):
            try:
                plan.main()
            except SystemExit:
                pass
        result = json.loads((Path(directory) / "plan.json").read_text())
        return code, feedback, result["changes"], result["dropped"], outputs


class VersionBumpRetiredTest(unittest.TestCase):
    def test_version_bump_is_not_a_class(self):
        self.assertNotIn("version-bump", classify.CLASSES)
        self.assertIn("version-bump", classify.RETIRED)

    def test_unit_version_bump_is_refused_by_name(self):
        code, feedback, kept, dropped, outputs = check_then_plan([
            {"class": "version-bump", "title": "Bump the calendar image to 3.9.2",
             "plan": "set Image=localhost/calendar:3.9.2",
             "files": ["openclaw.quadlets"], "units": ["calendar.service"],
             "check": "podman healthcheck run calendar"},
        ])
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("retired class", feedback)
        self.assertEqual(kept, [])
        self.assertEqual(len(dropped), 1)
        self.assertIn("`version-bump` is a retired class", dropped[0])
        self.assertIn("floats, or the unit carries a hold", dropped[0])
        self.assertEqual(outputs[0][0], "pass")  # the pass reports the refusal

    def test_floating_tag_and_hold_are_still_accepted(self):
        code, _, kept, dropped, _ = check_then_plan([
            tc.GOOD,
            {"class": "hold", "title": "Hold the calendar image below 4",
             "plan": "add `# marble-hold: calendar.service <4 https://forgejo.example/issues/31 "
                        "reason=\"4.0 drops the CalDAV sync\" lift=issue created=2026-12-11 "
                        "bead=home-manager-832c.27` above the "
                     "Image= line. reason: the 4.0 release notes drop CalDAV. lift: when "
                     "upstream 4.1 restores it. issue: https://forgejo.example/issues/31",
             "files": ["openclaw.quadlets"], "units": ["calendar.service"],
             "check": "podman logs --since 10m calendar | grep -c 'caldav'"},
        ])
        self.assertEqual(code, classify.EX_OK)
        self.assertEqual(dropped, [])
        self.assertEqual([c["class"] for c in kept], ["config", "hold"])


class ClassifyCheckVerdictTest(unittest.TestCase):
    """The classify check's refusal stops the pass before it spends a change."""

    def test_a_refused_plan_plans_nothing_and_reports_why(self):
        code, _, kept, dropped, outputs = check_then_plan(
            [{"class": "config", "title": "Restart the sync", "plan": "restart it",
              "files": ["openclaw.quadlets"], "units": ["calendar-sync.service"],
              "check": "podman logs calendar | grep -c sync"}])
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertEqual(kept, [])
        self.assertTrue(any("`calendar-sync.service` is not in units.json" in d for d in dropped))
        outcome, summary, metadata = outputs[0]
        self.assertEqual(outcome, "pass")
        self.assertIn("the classify check refused the plan", summary)
        self.assertIn(dropped[0], summary)
        self.assertEqual(metadata["marble.changes"], 0)

    def test_a_passing_verdict_plans_the_changes(self):
        code, _, kept, dropped, _ = check_then_plan([tc.GOOD])
        self.assertEqual(code, classify.EX_OK)
        self.assertEqual(dropped, [])
        self.assertEqual(len(kept), 1)


if __name__ == "__main__":
    unittest.main()
