#!/usr/bin/env python3
"""Plan-time policy lives in one place: the classify step's native check
(bead home-manager-832c.6.7).

plan.py used to keep its own class set, retired classes, claims, factory-image
and backup rules and drop a change silently after the check had passed it, so
the model never learned why (only the check writes classify-feedback.md). Now
every rule plan.py enforced is a refusal of assets/checks/classify.py, with
feedback, and plan.py only fans out a plan the check passed:

- every case plan.py used to drop is refused by the check and named in
  classify-feedback.md;
- plan.py drops nothing the check accepted;
- plan.py plans nothing, and fails loudly, when there is no verdict or the
  verdict is for another classify.json;
- plan.py holds none of the rule tables.
"""
import importlib.util
import json
import os
import re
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
spec = importlib.util.spec_from_file_location("plan_policy_single", ASSETS / "steps" / "plan.py")
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)

GOOD = tc.GOOD
CLAIMS = {"files": ["calendar.env", "AGENTS.md"], "units": ["radicale.container"]}

# Every change plan.py dropped before this bead, with a word the refusal must name.
REFUSED = {
    "unknown class": (dict(GOOD, **{"class": "tweak"}), "is not a class"),
    "retired class": (dict(GOOD, **{"class": "version-bump"}), "retired class"),
    "path outside the repository": (dict(GOOD, files=["../etc/passwd"]),
                                    "not a path inside the repository"),
    "absolute path": (dict(GOOD, files=["/etc/passwd"]), "not a path inside the repository"),
    "unit that is not a unit name": (dict(GOOD, units=["calendar"]), "calendar"),
    "claimed file": (dict(GOOD, files=["calendar.env"]), "another agent's claim"),
    "claimed unit": (dict(GOOD, units=["radicale.service"]), "another agent's claim"),
    "no check": (dict(GOOD, check=""), "no check"),
    "no title": (dict(GOOD, title=""), "no title"),
    "factory image, class config": (dict(GOOD, files=["marble/Containerfile"]),
                                    "marble/Containerfile"),
    "factory image, class factory": (dict(GOOD, **{"class": "factory",
                                                   "files": ["marble/Containerfile"]}),
                                     "marble/Containerfile"),
    "factory image, class hold": (dict(GOOD, **{"class": "hold", "files": ["marble/Containerfile"],
                                                "plan": "add # marble-hold: reason lift "
                                                        "https://forgejo.example/issues/1"}),
                                  "marble/Containerfile"),
    "migration": (dict(GOOD, **{"class": "migration"}), "migration"),
    "deletion": (dict(GOOD, **{"class": "deletion"}), "deletion"),
}

ACCEPTED = {
    "one good change": [GOOD],
    "nothing to change": [],
    "a claimed AGENTS.md is still allowed": [dict(GOOD, files=["AGENTS.md"])],
    "three changes": [GOOD, dict(GOOD, title="Second"), dict(GOOD, title="Third")],
    "a hold": [{"class": "hold", "title": "Hold the calendar image below 4",
                "plan": "add `# marble-hold: calendar.service <4 https://forgejo.example/issues/31 "
                        "reason=\"4.0 drops the CalDAV sync\" lift=issue created=2026-12-11 "
                        "bead=home-manager-832c.27` above the "
                        "Image= line. reason: the 4.0 release notes drop CalDAV. lift: when "
                        "upstream 4.1 restores it. issue: https://forgejo.example/issues/31",
                "files": ["openclaw.quadlets"], "units": ["calendar.service"],
                "check": "podman logs --since 10m calendar | grep -c 'caldav'"}],
}


def run_plan(pass_dir):
    """Run plan.main() in this pass directory; return (plan.json or None, outputs)."""
    outputs = []

    def capture(outcome, summary, metadata=None, root_metadata=None, **_):
        outputs.append((outcome, summary, metadata))
        raise SystemExit(0)

    with patch.object(plan, "PASS_DIR", Path(pass_dir)), \
            patch.object(plan, "verify_after_fanout"), \
            patch.object(plan, "write_source"), \
            patch.object(plan, "done", side_effect=capture):
        try:
            plan.main()
        except SystemExit:
            pass
    path = Path(pass_dir) / "plan.json"
    return (json.loads(path.read_text()) if path.exists() else None), outputs


class EveryPlanRuleIsACheckRefusal(unittest.TestCase):
    def test_every_case_plan_py_dropped_is_refused_with_feedback(self):
        for name, (change, word) in REFUSED.items():
            with self.subTest(name):
                code, verdict, feedback, _ = tc.run_check({"changes": [change]}, claims=CLAIMS)
                self.assertEqual(code, classify.EX_REFUSED, name)
                self.assertIs(verdict["ok"], False)
                self.assertIsNotNone(feedback, "a refusal must leave classify-feedback.md")
                self.assertIn(word, feedback)

    def test_over_the_limit_is_refused_with_feedback(self):
        changes = [dict(GOOD, title=f"Change {n}") for n in range(classify.MAX_CHANGES + 1)]
        code, _, feedback, _ = tc.run_check({"changes": changes}, claims=CLAIMS)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("at most", feedback)

    def test_a_missing_context_cannot_run(self):
        with patch.object(classify, "read_claims", side_effect=classify.Missing("no context")):
            code, verdict, _, _ = tc.run_check({"changes": [GOOD]})
        self.assertEqual(code, classify.EX_CONFIG)
        self.assertEqual((verdict["ok"], verdict["kind"]), (False, "config"))


class PlanIsFanOut(unittest.TestCase):
    def test_plan_drops_nothing_the_check_accepted(self):
        for name, changes in ACCEPTED.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as keep:
                code, verdict, _, _ = tc.run_check({"changes": changes}, claims=CLAIMS, keep=keep)
                self.assertEqual(code, classify.EX_OK, verdict)
                result, outputs = run_plan(keep)
                self.assertEqual(outputs[0][0], "pass")
                self.assertEqual(result["dropped"], [])
                self.assertEqual([c["title"] for c in result["changes"]],
                                 [c["title"] for c in changes])

    def test_a_refused_verdict_plans_nothing_and_names_every_problem(self):
        with tempfile.TemporaryDirectory() as keep:
            tc.run_check({"changes": [REFUSED["claimed file"][0]]}, claims=CLAIMS, keep=keep)
            result, outputs = run_plan(keep)
        self.assertEqual(result["changes"], [])
        self.assertTrue(any("another agent's claim" in d for d in result["dropped"]))
        self.assertEqual(outputs[0][2]["marble.changes"], 0)

    def test_no_verdict_plans_nothing_and_fails_loudly(self):
        with tempfile.TemporaryDirectory() as keep:
            tc.run_check({"changes": [GOOD]}, claims=CLAIMS, keep=keep)
            (Path(keep) / "classify-check.json").unlink()
            result, outputs = run_plan(keep)
        self.assertIsNone(result)
        self.assertEqual(outputs[0][0], "fail")
        self.assertIn("bug", outputs[0][1].lower())

    def test_a_verdict_for_another_plan_plans_nothing_and_fails_loudly(self):
        with tempfile.TemporaryDirectory() as keep:
            tc.run_check({"changes": [GOOD]}, claims=CLAIMS, keep=keep)
            (Path(keep) / "classify.json").write_text(json.dumps(
                {"changes": [REFUSED["claimed file"][0]]}))
            result, outputs = run_plan(keep)
        self.assertIsNone(result)
        self.assertEqual(outputs[0][0], "fail")
        self.assertIn("bug", outputs[0][1].lower())

    def test_a_refused_verdict_on_invalid_json_gives_a_0_change_plan(self):
        # Pass gcg-195194: classify.json lost its closing brace, the check refused
        # it, and plan.py failed the pass before it read the verdict.
        with tempfile.TemporaryDirectory() as keep:
            code, _, _, _ = tc.run_check('{"changes": [', claims=CLAIMS, keep=keep)
            self.assertEqual(code, classify.EX_REFUSED)
            result, outputs = run_plan(keep)
        self.assertEqual(outputs[0][0], "pass")
        self.assertEqual(result["changes"], [])
        self.assertTrue(any("not JSON" in d for d in result["dropped"]))
        self.assertEqual(outputs[0][2]["marble.changes"], 0)

    def test_an_ok_verdict_on_invalid_json_still_fails(self):
        with tempfile.TemporaryDirectory() as keep:
            tc.run_check({"changes": [GOOD]}, claims=CLAIMS, keep=keep)
            (Path(keep) / "classify.json").write_text('{"changes": [')
            result, outputs = run_plan(keep)
        self.assertIsNone(result)
        self.assertEqual(outputs[0][0], "fail")
        self.assertIn("classify.json is missing or not JSON", outputs[0][1])

    def test_a_check_that_could_not_run_fails_the_step_with_its_reason(self):
        # A broken environment is a fault: it must not pass as a 0-change plan.
        for name, kwargs in (("no units.json", {"units": None}), ("no clone", {"repo": False})):
            with self.subTest(name), tempfile.TemporaryDirectory() as keep:
                code, _, _, _ = tc.run_check({"changes": [GOOD]}, claims=CLAIMS, keep=keep, **kwargs)
                self.assertEqual(code, classify.EX_CONFIG)
                result, outputs = run_plan(keep)
                self.assertIsNone(result)
                self.assertEqual(outputs[0][0], "fail")
                self.assertIn("could not run", outputs[0][1])
                self.assertIn("not a refused plan", outputs[0][1])
                self.assertEqual(outputs[0][2]["marble.classify_blocked"], 1)

    def test_a_refused_model_plan_still_gives_a_0_change_plan(self):
        with tempfile.TemporaryDirectory() as keep:
            tc.run_check({"changes": [dict(GOOD, units=["nope.service"])]}, claims=CLAIMS,
                         keep=keep)
            result, outputs = run_plan(keep)
        self.assertEqual(outputs[0][0], "pass")
        self.assertEqual(result["changes"], [])

    def test_a_stale_ok_verdict_and_a_native_exit_78_make_plan_py_fail(self):
        # The model's self-check, or an earlier attempt, left an ok verdict for
        # these bytes; the native run then cannot run. plan.py must not fan out.
        with tempfile.TemporaryDirectory() as keep:
            plan_text = json.dumps({"changes": [GOOD]})
            stale = json.dumps({"ok": True, "pass": "p1", "problems": [],
                                "plan_sha256": classify.plan_digest(plan_text.encode())})
            code, _, _, _ = tc.run_check(plan_text, claims=CLAIMS, keep=keep, units=None,
                                         seed={"classify-check.json": stale})
            self.assertEqual(code, classify.EX_CONFIG)
            result, outputs = run_plan(keep)
        self.assertIsNone(result)
        self.assertEqual(outputs[0][0], "fail")

    def test_a_stale_ok_verdict_is_gone_before_the_native_check_can_crash(self):
        # A traceback exits 1 with no verdict written. The old ok verdict must
        # already be gone, or plan.py would fan out a plan nobody checked.
        plan_text = json.dumps({"changes": [GOOD]})
        stale = json.dumps({"ok": True, "pass": "p1", "problems": [],
                            "plan_sha256": classify.plan_digest(plan_text.encode())})
        seen = []

        def crash(*args, **kwargs):
            seen.append((Path(os.environ["MARBLE_PASS_DIR"]) / classify.VERDICT).exists())
            raise RuntimeError("the check crashed")

        with patch.object(classify, "plan_problems", crash), \
                self.assertRaises(RuntimeError):
            tc.run_check(plan_text, claims=CLAIMS, seed={"classify-check.json": stale})
        self.assertEqual(seen, [False])

    def test_a_self_check_never_writes_the_verdict(self):
        for changes in ([GOOD], [dict(GOOD, units=["nope.service"])]):
            with self.subTest(len(changes)), tempfile.TemporaryDirectory() as keep:
                code, verdict, feedback, out = tc.run_check(
                    {"changes": changes}, claims=CLAIMS, keep=keep, argv=["--self-check"])
                self.assertIsNone(verdict)
                self.assertFalse((Path(keep) / "classify-check.json").exists())
                if changes[0] is GOOD:
                    self.assertEqual(code, classify.EX_OK)
                    self.assertIn("self-check only", out)
                else:
                    self.assertEqual(code, classify.EX_REFUSED)
                    self.assertIn("nope.service", feedback)
                    self.assertIn("nope.service", out)

    def test_marble_self_check_1_is_the_same_as_the_flag(self):
        code, verdict, _, _ = tc.run_check({"changes": [GOOD]}, claims=CLAIMS,
                                           extra_env={"MARBLE_SELF_CHECK": "1"})
        self.assertEqual(code, classify.EX_OK)
        self.assertIsNone(verdict)

    def test_a_self_check_leaves_an_earlier_native_verdict_alone(self):
        with tempfile.TemporaryDirectory() as keep:
            old = json.dumps({"ok": False, "pass": "p1", "problems": ["earlier"]})
            tc.run_check({"changes": [GOOD]}, claims=CLAIMS, keep=keep, argv=["--self-check"],
                         seed={"classify-check.json": old})
            self.assertEqual(json.loads((Path(keep) / "classify-check.json").read_text())
                             ["problems"], ["earlier"])

    def test_a_self_check_that_cannot_run_writes_nothing(self):
        code, verdict, feedback, _ = tc.run_check({"changes": [GOOD]}, claims=CLAIMS,
                                                  units=None, argv=["--self-check"])
        self.assertEqual(code, classify.EX_CONFIG)
        self.assertIsNone(verdict)
        self.assertIsNone(feedback)

    def test_plan_py_holds_no_rule_table(self):
        source = (ASSETS / "steps" / "plan.py").read_text()
        for name in ("CLASSES", "RETIRED", "NEEDS_BACKUP", "FACTORY_IMAGE", "ALWAYS_ALLOWED",
                     "backup_proof"):
            self.assertIsNone(re.search(rf"^{name}\b|def {name}\b", source, re.M), name)


if __name__ == "__main__":
    unittest.main()
