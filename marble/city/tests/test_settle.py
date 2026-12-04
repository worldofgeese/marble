#!/usr/bin/env python3
"""Tests for the settle step (ticket home-manager-832c.5.4).

The settle step is the only check of a change: deploy records the units it
restarted, this step's iteration hands them to `assets/checks/health.py`, and Gas
City runs that script after each iteration until it passes or its attempts run
out. These tests pin the request the iteration writes, the formula shape, and
that deploy.py no longer checks anything itself.
"""
import importlib.util
import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
FORMULA = (CITY / "formulas" / "marble-change.toml").read_text()

sys.path.insert(0, str(STEPS))
try:
    spec = importlib.util.spec_from_file_location("settle_step", STEPS / "settle.py")
    settle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(settle)
finally:
    sys.path.remove(str(STEPS))


class Done(Exception):
    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome, self.summary, self.metadata = outcome, summary, metadata


class FormulaTest(unittest.TestCase):
    """The formula declares the settle step, and nothing sleeps."""

    def template(self, step):
        return next(t for t in tomllib.loads(FORMULA)["template"]
                    if t["id"] == "{target}." + step)

    def test_the_settle_step_runs_after_the_deploy_step(self):
        settle_step = self.template("settle")
        self.assertEqual(settle_step["needs"], ["{target}.deploy"])
        self.assertEqual(settle_step["metadata"]["marble.step"], "settle")
        self.assertEqual(settle_step["metadata"]["marble.change"], "{change_id}")

    def test_the_settle_step_checks_with_attempts_and_one_shared_script(self):
        check = self.template("settle")["check"]
        self.assertEqual(check["max_attempts"], 10)
        self.assertEqual(check["check"], {"mode": "exec", "path": "assets/checks/health.py",
                                          "timeout": "60s"})

    def test_the_check_script_is_there_and_executable(self):
        script = CITY / self.template("settle")["check"]["check"]["path"]
        self.assertTrue(script.is_file(), script)
        self.assertTrue(os.access(script, os.X_OK), f"{script} is not executable")

    def test_no_step_waits_or_checks_inline(self):
        self.assertNotIn("sleep", FORMULA)
        self.assertNotIn("timeout 120", FORMULA)
        for step in ("prepare", "apply", "deploy"):
            self.assertNotIn("check", self.template(step), f"{step} still checks")

    def test_the_deploy_step_records_units_instead_of_checking_them(self):
        deploy = (STEPS / "deploy.py").read_text()
        self.assertNotIn("UNITS_UP", deploy)
        self.assertNotIn("timeout 120", deploy)
        self.assertNotIn("def check(", deploy)
        self.assertIn('units=" ".join(restart)', deploy)
        self.assertIn('kinds=json.dumps(kinds, sort_keys=True)', deploy)


class DeployRecordTest(unittest.TestCase):
    """The iteration reads the deploy's restarted units, never re-deriving them."""

    BEADS = [
        {"id": "b1", "updated_at": "2026-01-01T00:00:00Z",
         "metadata": {"marble.step": "deploy", "marble.change": "c1", "marble.result": "applied",
                      "marble.units": "a.service"}},
        {"id": "b2", "updated_at": "2026-01-02T00:00:00Z",
         "metadata": {"marble.step": "deploy", "marble.change": "c1", "marble.result": "applied",
                      "marble.units": "a.service b.timer"}},
        {"id": "b3", "updated_at": "2026-01-03T00:00:00Z",
         "metadata": {"marble.step": "deploy", "marble.change": "c1", "marble.result": "failed"}},
        {"id": "b4", "updated_at": "2026-01-04T00:00:00Z",
         "metadata": {"marble.step": "deploy", "marble.change": "c2", "marble.result": "applied",
                      "marble.units": "other.service"}},
    ]

    def record(self, cid="c1", stdout=None, returncode=0, stderr=""):
        def run(cmd, **kwargs):
            self.assertEqual(cmd[:2], ["gc", "ready"])
            self.assertIn("--status", cmd)
            return SimpleNamespace(returncode=returncode,
                                   stdout=stdout if stdout is not None else json.dumps(self.BEADS),
                                   stderr=stderr)
        return settle.deploy_record(cid, run=run)

    def test_the_last_applied_deploy_of_this_change_is_the_one(self):
        result, meta, error = self.record()
        self.assertIsNone(error)
        self.assertEqual(result, "applied")
        self.assertEqual(meta["marble.units"], "a.service b.timer")

    def test_another_change_deploys_do_not_leak_in(self):
        _, meta, _ = self.record("c2")
        self.assertEqual(meta["marble.units"], "other.service")

    def test_a_change_without_a_deploy_is_missing(self):
        result, meta, error = self.record("c9")
        self.assertEqual((result, meta, error), ("missing", {}, None))

    def test_a_deploy_that_never_applied_reports_its_result(self):
        result, _, error = self.record("c1", stdout=json.dumps(self.BEADS[:1]))
        self.assertEqual((result, error), ("applied", None))
        result, _, _ = self.record("c1", stdout=json.dumps(self.BEADS[2:3]))
        self.assertEqual(result, "failed")

    def test_bd_failing_is_an_error_not_a_verdict(self):
        result, _, error = self.record(returncode=1, stderr="no such database")
        self.assertEqual(result, "unreadable")
        self.assertIn("no such database", error)

    def test_bd_that_is_not_json_is_an_error(self):
        result, _, error = self.record(stdout="not json")
        self.assertEqual(result, "unreadable")
        self.assertIn("not JSON", error)



    def test_ignores_applied_deploy_beads_from_earlier_passes(self):
        old_and_new = [
            {"id": "b-old", "updated_at": "2026-12-03T22:00:00Z",
             "metadata": {"gc.root_bead_id": "gcg-old", "marble.step": "deploy",
                          "marble.change": "c1", "marble.result": "applied", "marble.units": ""}},
            {"id": "b-new", "updated_at": "2026-12-04T05:00:00Z",
             "metadata": {"gc.root_bead_id": "gcg-new", "marble.step": "deploy",
                          "marble.change": "c1", "marble.result": "skipped"}},
        ]
        with mock.patch.object(settle, "PASS", "gcg-new"):
            res, meta, err = self.record(cid="c1", stdout=json.dumps(old_and_new))
        self.assertIsNone(err)
        self.assertEqual(res, "skipped")
        self.assertEqual(meta, {})

class SettleRequestTest(unittest.TestCase):
    """The iteration writes what the check reads."""

    PLAN = {"changes": [
        {"change_id": "c1", "class": "fix", "title": "a fix", "check": "curl -f localhost"},
        {"change_id": "c2", "class": "fix", "title": "another fix", "check": ""},
    ]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pass_dir = Path(temp.name) / "passes" / "p1"
        self.pass_dir.mkdir(parents=True)
        (self.pass_dir / "plan.json").write_text(json.dumps(self.PLAN))
        self.request = Path(temp.name) / "state" / "settle-request.json"

    def run_main(self, deploy=("applied", {"marble.units": "a.service b.timer",
                                           "marble.kinds": '{"b.timer": "timer"}'}, None),
                 cid="c1"):
        captured = []

        def done(outcome, summary, metadata=None, root_metadata=None):
            captured.append((outcome, summary, metadata or {}))
            return Done(outcome, summary, metadata or {})

        with mock.patch.object(settle, "PASS_DIR", self.pass_dir), \
             mock.patch.object(settle, "REQUEST", self.request), \
             mock.patch.object(settle, "deploy_record", return_value=deploy), \
             mock.patch.object(settle, "done", done), \
             mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": cid}):
            settle.main()
        return captured

    def test_the_request_names_the_change_its_units_and_its_check(self):
        captured = self.run_main()
        self.assertEqual(captured[0][0], "pass")
        self.assertEqual(captured[0][2]["marble.settle"], "requested")
        request = json.loads(self.request.read_text())
        self.assertEqual(request["change"], "c1")
        self.assertEqual(request["pass_dir"], str(self.pass_dir))
        self.assertEqual(request["units"], ["a.service", "b.timer"])
        self.assertEqual(request["kinds"], {"b.timer": "timer"})
        self.assertEqual(request["check"], "curl -f localhost")
        self.assertEqual(request["deploy"], "applied")

    def test_a_deploy_that_applied_nothing_asks_for_no_check(self):
        captured = self.run_main(deploy=("skipped", {}, None))
        self.assertEqual(captured[0][2]["marble.settle"], "skipped")
        self.assertEqual(json.loads(self.request.read_text())["deploy"], "skipped")

    def test_an_unreadable_deploy_fails_the_step(self):
        captured = self.run_main(deploy=("unreadable", {}, "bd could not list the deploy beads"))
        self.assertEqual(captured[0][0], "fail")
        self.assertIn("bd could not list", captured[0][1])

    def test_a_change_that_is_not_in_the_plan_fails_the_step(self):
        captured = self.run_main(cid="c9")
        self.assertEqual(captured[0][0], "fail")
        self.assertIn("not in plan.json", captured[0][1])

    def test_no_change_metadata_fails_the_step(self):
        captured = self.run_main(cid="")
        self.assertEqual(captured[0][0], "fail")

    def test_the_step_is_executable(self):
        self.assertTrue(os.access(STEPS / "settle.py", os.X_OK))


if __name__ == "__main__":
    unittest.main()
