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


def run_plan(proposed):
    """Run plan.main() over these changes; return (kept, dropped, outputs)."""
    with tempfile.TemporaryDirectory() as directory:
        pass_dir = Path(directory)
        context = {"claims": {"files": [], "units": []}}
        (pass_dir / "context.json").write_text(json.dumps(context))
        (pass_dir / "classify.json").write_text(json.dumps({"changes": proposed}))
        outputs = []

        def capture(outcome, summary, metadata=None, root_metadata=None):
            outputs.append((outcome, summary, metadata))

        with patch.object(plan, "PASS_DIR", pass_dir), \
                patch.object(plan, "verify_after_fanout"), \
                patch.object(plan, "write_source"), \
                patch.object(plan, "done", side_effect=capture):
            plan.main()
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


if __name__ == "__main__":
    unittest.main()
