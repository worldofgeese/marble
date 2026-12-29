#!/usr/bin/env python3
"""The push and the install are two marble-change steps (bead
home-manager-832c.5.8.1).

One deploy step used to push and install inside one 270 s run-step budget, so a
slow push left the install only the remainder. The push step (push.py,
deploy.push_main) now guards and pushes; the deploy step (deploy.main) installs
what the push step recorded in <pass>/push-<change>.json and never pushes.
Nothing touches a host or Forgejo: git, the host and the worktree checks are
replaced.
"""
import importlib.util
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

# A unique module name: other tests load deploy.py into the same interpreter.
spec = importlib.util.spec_from_file_location("deploy_split", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

FORMULA = tomllib.loads((CITY / "formulas" / "marble-change.toml").read_text())
CHANGE = {"change_id": "c1", "class": "app", "title": "Quiet radicale", "issue": "",
          "files": "AGENTS.md", "units": "radicale.service", "plan": "p", "check": "true"}


class Done(Exception):
    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome, self.summary, self.metadata = outcome, summary, metadata or {}


def fake_done(outcome, summary, metadata=None, root_metadata=None, transient=None, reason=None):
    raise Done(outcome, summary, metadata)


class SplitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pass_dir = Path(tmp.name)
        (self.pass_dir / "plan.json").write_text(json.dumps({"commission": {"origin": "forgejo"}, "changes": [CHANGE]}))
        self.runs, self.installs, self.cleanups = [], [], []
        self.ancestor = 0
        patches = [
            mock.patch.object(deploy, "PASS", "p1"),
            mock.patch.object(deploy, "PASS_DIR", self.pass_dir),
            mock.patch.dict("os.environ", {"GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1",
                                           "MARBLE_PASS_DIR": str(self.pass_dir)}),
            mock.patch.object(deploy, "RECEIPT", ("p1/m1.apply", {"attempt_id": "a1", "branch": "b"})),
            mock.patch.object(deploy.wt, "read_receipt",
                              return_value={"attempt_id": "a1", "cleanup": "pending"}),
            mock.patch.object(deploy.wt, "cleanup", side_effect=self.cleanup),
            mock.patch.object(deploy, "verify_worktree"),
            mock.patch.object(deploy, "done", side_effect=fake_done),
            mock.patch.object(deploy, "git", side_effect=self.git),
            mock.patch.object(deploy, "live_claims", return_value=(set(), set())),
            mock.patch.object(deploy, "gate_backups", return_value=None),
            mock.patch.object(deploy.unit_claims, "held_by_others", side_effect=self.held_by_others),
            mock.patch.object(deploy, "restart_units", return_value=["radicale.service"]),
            mock.patch.object(deploy, "unit_kinds", return_value={"radicale.service": "service"}),
            mock.patch.object(deploy, "deploy", side_effect=self.install),
            mock.patch.object(deploy, "host", side_effect=AssertionError("the host was called")),
            mock.patch.object(deploy.subprocess, "run", side_effect=self.fake_run),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    held = ()
    claims_down = False

    def held_by_others(self, units, holder=""):
        self.claim_ask = (sorted(units), holder)
        if self.claims_down:
            raise deploy.unit_claims.ClaimError("dolt is down")
        return list(self.held)

    def test_a_unit_another_agent_claimed_drops_the_change_before_the_push(self):
        self.held = ["loving-kypris/radicale (held by fault-agent for ma-f1)"]
        with self.assertRaises(Done) as caught:
            deploy.push_main()
        self.assertEqual(caught.exception.outcome, "skipped")
        self.assertIn("another agent's claim on loving-kypris/radicale", caught.exception.summary)
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.claim_ask, (["radicale.service"], "p1"))

    def test_unreadable_claim_beads_fail_the_push(self):
        self.claims_down = True
        with self.assertRaises(Done) as caught:
            deploy.push_main()
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertIn("cannot read the claim beads", caught.exception.summary)
        self.assertEqual(self.pushes(), [])

    def cleanup(self, bead):
        self.cleanups.append(bead)
        return {"cleanup": "done"}

    def install(self, paths, units, sha=None):
        self.installs.append((paths, units, sha))
        return None

    def fake_run(self, args, **kwargs):
        self.runs.append(list(args))
        if "merge-base" in args:
            return SimpleNamespace(returncode=self.ancestor, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def git(self, *args, check=True):
        answers = {("rev-list",): "c0ffee1", ("diff", "--name-only"): "AGENTS.md",
                   ("diff", "--name-status"): "M\tAGENTS.md", ("log", "-1", "--format=%an"): "Marble",
                   ("log", "-1", "--format=%B"): "docs: x\n\nMarble-Change: p1/c1",
                   ("rev-parse", "origin/main"): "base000", ("rev-parse", "HEAD"): "head111"}
        for key, value in answers.items():
            if args[:len(key)] == key:
                return value
        return ""

    def record(self):
        return json.loads((self.pass_dir / "push-c1.json").read_text())

    def write_record(self, **fields):
        body = {"pass": "p1", "change": "c1", "result": "pushed", "base": "base000", "head": "head111",
                "paths": ["AGENTS.md"], "units": ["radicale.service"],
                "restart": ["radicale.service"], "gate": ""}
        body.update(fields)
        (self.pass_dir / "push-c1.json").write_text(json.dumps(body))

    def pushes(self):
        return [r for r in self.runs if "push" in r]

    # -- the formula -------------------------------------------------------

    def test_the_formula_runs_push_then_deploy_as_two_steps(self):
        steps = {t["id"]: t for t in FORMULA["template"]}
        push, dep = steps["{target}.push"], steps["{target}.deploy"]
        self.assertEqual(push["needs"], ["{target}.apply"])
        self.assertEqual(dep["needs"], ["{target}.push"])
        self.assertEqual(push["metadata"]["marble.step"], "push")
        self.assertEqual(dep["metadata"]["marble.step"], "deploy")
        self.assertEqual(push["metadata"]["marble.worktree_bead"], dep["metadata"]["marble.worktree_bead"])
        self.assertTrue((STEPS / "push.py").is_file(), "run-step runs assets/steps/<marble.step>.py")

    # -- the push step -----------------------------------------------------

    def test_the_push_step_pushes_records_and_installs_nothing(self):
        with self.assertRaises(Done) as caught:
            deploy.push_main()
        self.assertEqual(caught.exception.outcome, "pass")
        meta = caught.exception.metadata
        self.assertEqual(meta["marble.result"], "pushed")
        self.assertEqual(meta["marble.commit"], "head111")
        self.assertEqual(meta["marble.worktree_cleanup"], "kept")
        self.assertEqual(self.cleanups, [], "the deploy step installs from the worktree")
        self.assertEqual(self.installs, [])
        self.assertEqual(len(self.pushes()), 1)
        self.assertIn("HEAD:main", self.pushes()[0])
        record = self.record()
        self.assertEqual((record["result"], record["base"], record["head"]), ("pushed", "base000", "head111"))
        self.assertEqual(record["paths"], ["AGENTS.md"])
        self.assertEqual(record["restart"], ["radicale.service"])

    def test_a_failed_push_is_recorded_and_cleans_the_worktree(self):
        deploy.subprocess.run.side_effect = lambda args, **k: (
            self.runs.append(list(args)) or SimpleNamespace(returncode=1, stdout="", stderr="rejected"))
        with self.assertRaises(Done) as caught:
            deploy.push_main()
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertEqual(self.record()["result"], "failed")
        self.assertEqual(self.cleanups, ["p1/m1.apply"])

    def test_a_guarded_change_is_recorded_as_skipped(self):
        with mock.patch.object(deploy, "guard_violations", return_value=["deletes the test t"]), \
             self.assertRaises(Done) as caught:
            deploy.push_main()
        self.assertEqual(caught.exception.outcome, "skipped")
        self.assertEqual(self.record()["result"], "skipped")
        self.assertEqual(self.pushes(), [])

    def test_before_push_runs_after_the_gates_and_its_refusal_stops_the_push(self):
        seen = []
        def hook(paths, units, restart):
            seen.append((paths, units, restart, len(self.pushes())))
            return "the copy failed"
        with self.assertRaises(Done) as caught:
            deploy.push_main(before_push=hook)
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertIn("not deployed: the copy failed", caught.exception.summary)
        self.assertEqual(seen, [(["AGENTS.md"], ["radicale.service"], ["radicale.service"], 0)])
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.record()["result"], "failed")

    def test_a_guarded_change_never_reaches_before_push(self):
        with mock.patch.object(deploy, "guard_violations", return_value=["deletes the test t"]), \
             self.assertRaises(Done) as caught:
            deploy.push_main(before_push=lambda *a: self.fail("the hook ran"))
        self.assertEqual(caught.exception.outcome, "skipped")

    def test_a_before_push_that_passes_lets_the_push_go(self):
        with self.assertRaises(Done) as caught:
            deploy.push_main(before_push=lambda *a: "")
        self.assertEqual(caught.exception.outcome, "pass")
        self.assertEqual(len(self.pushes()), 1)

    # -- the deploy step ---------------------------------------------------

    def test_the_deploy_step_installs_the_recorded_push_and_never_pushes(self):
        self.write_record()
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.outcome, "pass")
        meta = caught.exception.metadata
        self.assertEqual(meta["marble.result"], "applied")
        self.assertEqual(meta["marble.units"], "radicale.service")
        self.assertEqual(json.loads(meta["marble.kinds"]), {"radicale.service": "service"})
        self.assertEqual(self.installs, [(["AGENTS.md"], ["radicale.service"], "head111")])
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.cleanups, ["p1/m1.apply"])

    def test_a_skipped_push_skips_the_deploy_with_its_reason(self):
        self.write_record(result="skipped", summary="Quiet radicale: not deployed: a claim.")
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.outcome, "skipped")
        self.assertEqual(caught.exception.metadata["marble.result"], "skipped")
        self.assertEqual(caught.exception.summary, "Quiet radicale: not deployed: a claim.")
        self.assertEqual(self.installs, [])

    def test_a_failed_push_fails_the_change_without_a_second_failed_step(self):
        self.write_record(result="failed", summary="the push failed: rejected")
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.outcome, "skipped")
        self.assertEqual(caught.exception.metadata["marble.result"], "failed")
        self.assertEqual(self.installs, [])

    def test_no_record_installs_nothing(self):
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.metadata["marble.result"], "failed")
        self.assertEqual(self.installs, [])

    def test_a_record_of_another_pass_is_not_this_push(self):
        self.write_record(**{"pass": "p0"})
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.metadata["marble.result"], "failed")
        self.assertEqual(self.installs, [])

    def test_a_push_step_killed_mid_push_installs_only_a_commit_main_holds(self):
        self.write_record(result="pushing")
        self.ancestor = 1
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.metadata["marble.result"], "failed")
        self.assertEqual(self.installs, [])
        self.ancestor = 0
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.metadata["marble.result"], "applied")
        self.assertEqual(len(self.installs), 1)

    def test_a_worktree_moved_off_the_pushed_commit_installs_nothing(self):
        self.write_record(head="other99")
        with self.assertRaises(Done) as caught:
            deploy.main()
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertEqual(self.installs, [])


if __name__ == "__main__":
    unittest.main()
