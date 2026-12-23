#!/usr/bin/env python3
"""Tests for run-step.py: the settled teardown proof and the skip rules in main().

Every bd and service call is mocked. The tests make no real writes.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("run_step", ASSETS / "run-step.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

STEP = "ma-step1"
ROOT = "ma-root1"
CONTROL = "ma-control1"
STEP_ID = "cleanup-worktree"


def bead(bead_id="x", status="open", metadata=None):
    return {"id": bead_id, "status": status, "metadata": metadata or {}}


def attempt_metadata(root=ROOT, control=CONTROL, step_id=STEP_ID, with_control=True):
    meta = {
        "gc.kind": "cleanup",
        "gc.original_kind": "cleanup",
        "gc.scope_role": "teardown",
        "gc.step_id": step_id,
        "gc.root_bead_id": root,
    }
    if with_control:
        meta["gc.control_for"] = control
    return meta


def attempt(status="open", root=ROOT, control=CONTROL, step_id=STEP_ID,
            with_control=True):
    return bead(STEP, status, attempt_metadata(root, control, step_id, with_control))


def cleanup_control(status="open", kind="retry", original_kind="cleanup",
                    scope_role="teardown", step_id=STEP_ID, root=ROOT,
                    bead_id=CONTROL):
    return bead(bead_id, status, {
        "gc.kind": kind,
        "gc.original_kind": original_kind,
        "gc.scope_role": scope_role,
        "gc.step_id": step_id,
        "gc.root_bead_id": root,
    })


def workflow_root(status="closed", outcome="pass", marble_outcome=None,
                  root_id=ROOT):
    meta = {"gc.kind": "workflow", "gc.outcome": outcome}
    if marble_outcome is not None:
        meta["marble.outcome"] = marble_outcome
    return bead(root_id, status, meta)


def blocks(*control_ids):
    return [{"id": bead_id, "dependency_type": "blocks"} for bead_id in control_ids]


def list_lookup(*beads):
    return lambda root_id: list(beads)


class SettledTeardownTest(unittest.TestCase):
    """settled_teardown proves the exact attempt of a settled cleanup retry."""

    def proof(self, step=None, root=None, control=None, deps=None,
              lookup=None, blocker_lookup=None, root_id=ROOT):
        step = attempt() if step is None else step
        root = workflow_root() if root is None else root
        control = cleanup_control() if control is None else control
        deps = blocks(control["id"]) if deps is None else deps
        lookup = list_lookup(control) if lookup is None else lookup
        if blocker_lookup is None:
            blocker_lookup = lambda bead_id: deps
        return runner.settled_teardown(
            step, root, STEP, root_id, lookup=lookup,
            blocker_lookup=blocker_lookup)

    def refuse_lookup(self, root_id):
        raise AssertionError(f"ordinary step queried {root_id}")

    def test_allowed_settled_teardown(self):
        self.assertTrue(self.proof())

    def test_step_name_control(self):
        step = attempt(control="factory-upgrade",
                       step_id="post-update-pass.factory-upgrade.attempt.1")
        control = cleanup_control(
            step_id="post-update-pass.factory-upgrade")
        self.assertTrue(self.proof(
            step=step, control=control,
            deps=blocks(control["id"]),
            lookup=list_lookup(bead(STEP, "closed", {}), control),
        ))
        self.assertTrue(self.proof(
            step=attempt(control="plan", step_id="post-update-pass.plan.attempt.1"),
            control=cleanup_control(step_id="post-update-pass.plan"),
        ))

    def test_ordinary_retry_control_is_not_a_teardown(self):
        step = attempt(control="factory-upgrade", step_id="factory-upgrade")
        retry = bead("ma-96z14", "closed", {
            "gc.kind": "retry",
            "gc.step_id": "factory-upgrade",
            "gc.root_bead_id": "ma-jrivj",
        })
        step["metadata"]["gc.root_bead_id"] = "ma-jrivj"
        root = workflow_root(root_id="ma-jrivj")
        self.assertIs(self.proof(
            step=step, root=root, control=retry,
            lookup=list_lookup(retry),
            blocker_lookup=lambda bead_id: [], root_id="ma-jrivj",
        ), False)

    def test_check_step_ralph_control_is_not_a_teardown(self):
        """A [steps.check] attempt points at a ralph control: an ordinary step.

        ma-e5fhd (home-manager-832c.11.29): attempt 1 names the step, later
        attempts name the ralph bead id; a retry control of another step sits
        beside it. Neither may fail the proof.
        """
        root_id = "ma-e5fhd"
        settle = "post-update-pass.plan.item.1.settle"
        ralph = bead("ma-ivssk", "open", {
            "gc.kind": "ralph", "gc.step_id": settle, "gc.root_bead_id": root_id})
        retry = bead("ma-ba717", "closed", {
            "gc.kind": "retry", "gc.step_id": "factory-upgrade",
            "gc.root_bead_id": root_id})
        for hint in (settle, "ma-ivssk"):
            step = bead(STEP, "in_progress", {
                "gc.control_for": hint, "gc.step_id": settle,
                "gc.root_bead_id": root_id, "gc.kind": "task"})
            for root in (bead(root_id, "open", {"gc.kind": "workflow"}),
                         workflow_root(root_id=root_id)):
                self.assertIs(self.proof(
                    step=step, root=root, lookup=list_lookup(retry, ralph),
                    blocker_lookup=lambda bead_id: blocks("ma-ivssk"),
                    root_id=root_id), False, hint)

    def test_ralph_cleanup_teardown(self):
        self.assertTrue(self.proof(control=cleanup_control(kind="ralph")))

    def test_wrong_control_kind(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(control=cleanup_control(kind="task"))
        self.assertIn("wrong gc.kind", str(caught.exception))

    def test_step_name_control_exact_component_boundary(self):
        step = attempt(control="factory-upgrade",
                       step_id="post-update-pass.factory-upgrade.attempt.1")
        near = cleanup_control(step_id="post-update-pass.pre-factory-upgrade")
        with self.assertRaises(runner.TeardownProofError):
            self.proof(step=step, control=near)

    def test_ambiguous_controls_by_list_lookup(self):
        first = cleanup_control(bead_id="ma-control1")
        second = cleanup_control(bead_id="ma-control2")
        step = attempt(control="cleanup-worktree")
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(step=step, lookup=list_lookup(first, second))
        self.assertIn("ambiguous controls", str(caught.exception))

    def test_missing_control_bead(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(lookup=list_lookup())
        self.assertIn("was not returned", str(caught.exception))

    def test_fail_outcome_allowed(self):
        self.assertTrue(self.proof(root=workflow_root(outcome="fail")))

    def test_matching_control_and_dependency(self):
        step = attempt()
        control = cleanup_control()
        self.assertTrue(self.proof(step=step, control=control, deps=blocks(CONTROL)))
        with self.assertRaises(runner.TeardownProofError):
            self.proof(step=step, control=cleanup_control(step_id="other-step"))
        with self.assertRaises(runner.TeardownProofError):
            self.proof(step=step, control=control, deps=blocks("ma-other1"))

    def test_ordinary_step(self):
        step = bead(STEP, "open", {"gc.kind": "task"})
        self.assertFalse(self.proof(step=step, lookup=self.refuse_lookup,
                                     blocker_lookup=self.refuse_lookup))

    def test_missing_cleanup_metadata(self):
        self.assertFalse(self.proof(step=bead(STEP, "open", {}),
                                    lookup=self.refuse_lookup,
                                    blocker_lookup=self.refuse_lookup))

    def test_wrong_root(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(step=attempt(root="ma-other1"))
        self.assertIn("another root", str(caught.exception))

    def test_wrong_role(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(control=cleanup_control(scope_role="work"))
        self.assertIn("wrong gc.scope_role", str(caught.exception))

    def test_missing_control_for(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(step=attempt(with_control=False))
        self.assertIn("gc.control_for", str(caught.exception))

    def test_mismatched_control_step_id(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(control=cleanup_control(step_id="other-step"))
        self.assertIn("wrong gc.step_id", str(caught.exception))

    def test_mismatched_control_root(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(control=cleanup_control(root="ma-other1"))
        self.assertIn("wrong gc.root_bead_id", str(caught.exception))

    def test_ambiguous_controls(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(deps=blocks(CONTROL, "ma-other1"))
        self.assertIn("not blocked by exactly", str(caught.exception))

    def test_missing_dep(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(deps=[])
        self.assertIn("not blocked by exactly", str(caught.exception))

    def test_wrong_dependency_type(self):
        deps = [{"id": CONTROL, "dependency_type": "relates-to"}]
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(deps=deps)
        self.assertIn("not blocked by exactly", str(caught.exception))

    def test_control_lookup_error(self):
        def fail(root_id):
            raise subprocess.CalledProcessError(1, "bd list")

        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(lookup=fail)
        self.assertIn("cannot read control", str(caught.exception))

    def test_control_lookup_returns_wrong_bead(self):
        wrong = cleanup_control(bead_id="ma-other1", step_id="other-step")
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(lookup=list_lookup(wrong))
        self.assertIn("was not returned", str(caught.exception))

    def test_dependency_lookup_error(self):
        def fail(bead_id):
            raise OSError("bd dep list failed")

        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(blocker_lookup=fail)
        self.assertIn("cannot read blocks edges", str(caught.exception))

    def test_wrong_bead_id(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(step=bead("ma-other1", "open", attempt_metadata()))
        self.assertIn("step bead is not", str(caught.exception))

    def test_wrong_root_bead_id(self):
        with self.assertRaises(runner.TeardownProofError) as caught:
            self.proof(root=workflow_root(root_id="ma-other1"))
        self.assertIn("root bead is not", str(caught.exception))

    def test_closed_step(self):
        self.assertFalse(self.proof(step=attempt("closed"),
                                    lookup=self.refuse_lookup,
                                    blocker_lookup=self.refuse_lookup))

    def test_open_root(self):
        self.assertFalse(self.proof(root=workflow_root(status="open")))

    def test_interrupted_root(self):
        self.assertFalse(self.proof(root=workflow_root(marble_outcome="interrupted")))

    def test_skipped_root_outcome(self):
        self.assertFalse(self.proof(root=workflow_root(outcome="skipped")))

    def test_root_not_workflow(self):
        root = bead(ROOT, "closed", {"gc.kind": "task", "gc.outcome": "pass"})
        self.assertFalse(self.proof(root=root))


class MainTest(unittest.TestCase):
    """main() runs an approved teardown and skips or fails everything else."""

    def run_main(self, step_bead, root_bead, step="cleanup", control=None,
                 deps=None, control_error=None, deps_error=None, run_error=None):
        calls = {"set_metadata": [], "bd": [], "run": [], "skip_model_steps": [], "env": []}

        def fake_show(bead_id):
            if bead_id == STEP:
                return step_bead
            if bead_id == ROOT:
                return root_bead
            raise ValueError(f"unexpected bead {bead_id}")

        def fake_list(*args):
            if control_error is not None:
                raise control_error
            kind = args[-1].removeprefix("gc.kind=")
            found = [control] if control is not None else []
            return json.dumps([c for c in found if c["metadata"].get("gc.kind") == kind])

        def fake_status(bead_id):
            return step_bead.get("status")

        def fake_set_metadata(bead_id, metadata, notes=None):
            calls["set_metadata"].append((bead_id, metadata, notes))

        def fake_bd(*args):
            calls["bd"].append(args)
            if args[:3] == ("list", "--all", "--json"):
                return fake_list(*args)
            return ""

        def fake_blockers(bead_id):
            if deps_error is not None:
                raise deps_error
            self.assertEqual(bead_id, STEP)
            return blocks(control["id"] if control is not None else CONTROL) \
                if deps is None else deps

        def fake_run(step_name, env, pass_dir):
            calls["run"].append(step_name)
            calls["env"].append(env)
            if run_error is not None:
                raise run_error
            return {"outcome": "pass", "summary": "ok"}

        def fake_skip_model_steps(root, why):
            calls["skip_model_steps"].append((root, why))

        env = {
            "GC_SCRIPT_BEAD_ID": STEP,
            "GC_SCRIPT_BEAD_METADATA_MARBLE_STEP": step,
            "GC_SCRIPT_BEAD_METADATA_GC_ROOT_BEAD_ID": ROOT,
        }
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, env, clear=False), \
                patch.object(runner, "show", fake_show), \
                patch.object(runner, "status", fake_status), \
                patch.object(runner, "set_metadata", fake_set_metadata), \
                patch.object(runner, "bd", fake_bd), \
                patch.object(runner, "blockers", fake_blockers), \
                patch.object(runner, "run", fake_run), \
                patch.object(runner, "skip_model_steps", fake_skip_model_steps), \
                patch.object(runner, "PASSES", Path(tmp)):
            rc = runner.main()
        return rc, calls

    def assert_skipped(self, calls):
        self.assertEqual(calls["run"], [])
        self.assertEqual([call[0] for call in calls["bd"]][-1], "close")
        self.assertEqual(calls["set_metadata"][0][1], {"gc.outcome": "skipped"})

    def assert_failed_proof(self, calls, fragment):
        self.assertEqual(calls["run"], [])
        self.assertEqual([call[0] for call in calls["bd"]][-1], "close")
        # A failed proof is hard: retrying it cannot make the proof whole.
        self.assertEqual(calls["set_metadata"][0][1], {
            "gc.outcome": "fail", "gc.failure_class": "hard",
            "gc.failure_reason": "teardown_proof"})
        self.assertIn(fragment, calls["set_metadata"][0][2])

    def test_a_crash_in_run_step_is_a_hard_failure(self):
        """home-manager-kiqk: run-step's own crash says it is not retryable."""
        rc, calls = self.run_main(bead(STEP), bead(ROOT), step="verify",
                                  run_error=RuntimeError("boom"))
        self.assertEqual(rc, 0)
        step_writes = [c for c in calls["set_metadata"] if c[0] == STEP]
        self.assertEqual(step_writes[-1][1], {
            "gc.outcome": "fail", "gc.failure_class": "hard",
            "gc.failure_reason": "run_step_error"})
        self.assertIn("did not run: boom", step_writes[-1][2])

    def test_allowed_settled_teardown_runs(self):
        rc, calls = self.run_main(attempt(), workflow_root(), control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["cleanup"])
        self.assertEqual(calls["bd"], [
            ("list", "--all", "--json", "--limit", "0",
             "--metadata-field", f"gc.root_bead_id={ROOT}",
             "--metadata-field", "gc.kind=retry"),
            ("list", "--all", "--json", "--limit", "0",
             "--metadata-field", f"gc.root_bead_id={ROOT}",
             "--metadata-field", "gc.kind=ralph"),
            ("close", STEP, "--reason", "ok"),
        ])
        self.assertEqual(calls["set_metadata"][-1][1], {"gc.outcome": "pass"})

    def test_step_name_control_runs(self):
        control = cleanup_control(step_id="post-update-pass.factory-upgrade")
        step = attempt(control="factory-upgrade",
                       step_id="post-update-pass.factory-upgrade.attempt.1")
        rc, calls = self.run_main(step, workflow_root(), control=control)
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["cleanup"])
        self.assertEqual(calls["bd"][-1], ("close", STEP, "--reason", "ok"))
        self.assertEqual(calls["set_metadata"][-1][1], {"gc.outcome": "pass"})

    def test_ordinary_step_after_close_skips(self):
        step = bead(STEP, "open", {"gc.kind": "task"})
        rc, calls = self.run_main(step, workflow_root())
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)

    def test_interrupted_root_skips(self):
        rc, calls = self.run_main(
            attempt(), workflow_root(marble_outcome="interrupted"),
            control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])
        self.assertEqual(calls["bd"][0][0], "list")
        self.assertEqual(calls["bd"][-1][0], "close")
        self.assertEqual(calls["set_metadata"][0][1], {"gc.outcome": "skipped"})

    def test_skipped_root_outcome_skips(self):
        rc, calls = self.run_main(
            attempt(), workflow_root(outcome="skipped"), control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])
        self.assertEqual(calls["bd"][0][0], "list")
        self.assertEqual(calls["bd"][-1][0], "close")
        self.assertEqual(calls["set_metadata"][0][1], {"gc.outcome": "skipped"})

    def test_missing_cleanup_metadata_skips(self):
        rc, calls = self.run_main(bead(STEP, "open", {}), workflow_root())
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)

    def test_closed_step_is_not_reopened(self):
        rc, calls = self.run_main(attempt("closed"), workflow_root(),
                                  control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])
        self.assertEqual(calls["bd"], [])
        self.assertEqual(calls["set_metadata"], [])

    def test_closed_step_under_open_root_is_not_run(self):
        rc, calls = self.run_main(attempt("closed"), workflow_root(status="open"),
                                  control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])
        self.assertEqual(calls["bd"], [])
        self.assertEqual(calls["set_metadata"], [])

    def test_open_root_keeps_running(self):
        rc, calls = self.run_main(attempt(), workflow_root(status="open"),
                                  control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["cleanup"])

    def test_marble_failure_skips_and_closes_model_steps(self):
        root = bead(ROOT, "open", {"gc.kind": "workflow", "marble.failure": "model-temporary"})
        rc, calls = self.run_main(attempt(), root, step="migrations-wait",
                                  control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)
        self.assertEqual(len(calls["skip_model_steps"]), 1)

    def test_a_skipped_fanout_source_hands_on_an_empty_list(self):
        # Pass gcg-602113: a skipped plan gave its fanout no output, and the
        # fanout failed as malformed_control_graph.
        for status, step, key in (("open", "plan", "changes"), ("open", "migrations", "migrations"),
                                  ("closed", "plan", "changes")):
            with self.subTest(status=status, step=step):
                root = bead(ROOT, status, {"gc.kind": "workflow", "marble.failure": "model-temporary"})
                rc, calls = self.run_main(attempt(), root, step=step, control=cleanup_control())
                self.assertEqual(rc, 0)
                self.assertEqual(calls["run"], [])
                self.assertEqual(calls["set_metadata"][0][1],
                                 {"gc.outcome": "skipped", "gc.output_json": json.dumps({key: []})})
    def test_marble_failure_verify_and_report_still_run(self):
        # home-manager-832c.11.38 M4: a failed model pick ran no verify and
        # no Report; neither needs a model.
        for step in ("survey", "context", "verify", "report"):
            with self.subTest(step=step):
                root = bead(ROOT, "open", {"gc.kind": "workflow",
                                           "marble.failure": "model-temporary"})
                rc, calls = self.run_main(attempt(), root, step=step,
                                          control=cleanup_control())
                self.assertEqual(rc, 0)
                self.assertEqual(calls["run"], [step])
                self.assertEqual(calls["env"][0].get("MARBLE_PASS_FAILURE"), "model-temporary")

    def test_marble_failure_verify_on_a_closed_pass_is_skipped(self):
        root = bead(ROOT, "closed", {"gc.kind": "workflow", "marble.failure": "model-temporary"})
        rc, calls = self.run_main(attempt(), root, step="verify", control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])

    def test_marble_failure_count_step_still_runs(self):
        root = bead(ROOT, "open", {"gc.kind": "workflow", "marble.failure": "model-temporary"})
        rc, calls = self.run_main(attempt(), root, step="count",
                                  control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["count"])

    def test_settled_teardown_bypasses_marble_failure(self):
        root = workflow_root()
        root["metadata"]["marble.failure"] = "model-temporary"
        rc, calls = self.run_main(attempt(), root, control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["cleanup"])

    def test_wrong_root_fails_closed(self):
        rc, calls = self.run_main(attempt(root="ma-other1"), workflow_root(),
                                  control=cleanup_control(root="ma-other1"))
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "another root")

    def test_wrong_role_fails_closed(self):
        rc, calls = self.run_main(attempt(), workflow_root(),
                                  control=cleanup_control(scope_role="work"))
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "wrong gc.scope_role")

    def test_missing_control_for_fails_closed(self):
        rc, calls = self.run_main(attempt(with_control=False), workflow_root(),
                                  control=cleanup_control())
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "gc.control_for")

    def test_ambiguous_controls_fail_closed(self):
        rc, calls = self.run_main(attempt(), workflow_root(),
                                  control=cleanup_control(),
                                  deps=blocks(CONTROL, "ma-other1"))
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "not blocked by exactly")

    def test_missing_dep_fails_closed(self):
        rc, calls = self.run_main(attempt(), workflow_root(),
                                  control=cleanup_control(), deps=[])
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "not blocked by exactly")

    def test_control_lookup_error_fails_closed(self):
        rc, calls = self.run_main(
            attempt(), workflow_root(),
            control_error=subprocess.CalledProcessError(1, "bd show"))
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "cannot read control")

    def test_dependency_lookup_error_fails_closed(self):
        rc, calls = self.run_main(
            attempt(), workflow_root(), control=cleanup_control(),
            deps_error=OSError("bd dep list failed"))
        self.assertEqual(rc, 0)
        self.assert_failed_proof(calls, "cannot read blocks edges")


class FlakyBd:
    """An in-memory bd whose show, update or close calls fail on demand.

    fail[verb] (or fail["verb:bead"]) is how many calls of that verb fail before it works again
    (-1: every call). A failure is what bd's subprocess.run raises: a
    CalledProcessError, or TimeoutExpired with timeout=True."""

    def __init__(self, beads, fail=None, timeout=False):
        self.beads = {b["id"]: json.loads(json.dumps(b)) for b in beads}
        self.fail = dict(fail or {})
        self.timeout = timeout
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        verb = args[0]
        key = next((k for k in (f"{verb}:{args[1]}", verb) if self.fail.get(k)), None)
        if key:
            self.fail[key] -= 1
            if self.timeout:
                raise subprocess.TimeoutExpired(["bd", *args], 60)
            raise subprocess.CalledProcessError(
                1, ["bd", *args], stderr="Error: dolt sql-server: connection refused\n")
        bead_ = self.beads[args[1]]
        if verb == "show":
            return json.dumps([bead_])
        if verb == "update":
            rest = list(args[2:])
            while rest:
                flag, value = rest.pop(0), rest.pop(0)
                if flag == "--notes":
                    bead_["notes"] = value
                elif flag == "--set-metadata":
                    key, _, val = value.partition("=")
                    bead_["metadata"][key] = val
            return ""
        if verb == "close":
            if bead_["status"] != "closed":
                bead_["status"] = "closed"
                bead_["close_reason"] = args[3]
            return ""
        raise AssertionError(f"unexpected bd {args}")


class BdFailureTest(unittest.TestCase):
    """A step is never left open when bd fails before or after the work, and a
    step whose result was saved is never run twice (home-manager-832c.5.11)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runs = []

    def main(self, fake, outcome="pass", result=None):
        def fake_run(step_name, env, pass_dir):
            self.runs.append(step_name)
            return result or {"outcome": outcome, "summary": "deployed",
                              "metadata": {"marble.deployed": "abc"}}

        env = {
            "GC_SCRIPT_BEAD_ID": STEP,
            "GC_SCRIPT_BEAD_METADATA_MARBLE_STEP": "deploy",
            "GC_SCRIPT_BEAD_METADATA_GC_ROOT_BEAD_ID": ROOT,
        }
        with patch.dict(os.environ, env, clear=False), \
                patch.object(runner, "bd", fake), \
                patch.object(runner, "run", fake_run), \
                patch.object(runner, "PASSES", Path(self.tmp.name)):
            return runner.main()

    def beads(self):
        return [bead(STEP), bead(ROOT, metadata={"gc.kind": "workflow"})]

    def assert_failed_close(self, fake):
        step = fake.beads[STEP]
        self.assertEqual(step["status"], "closed")
        self.assertEqual(step["metadata"]["gc.outcome"], "fail")
        self.assertTrue(step["close_reason"].startswith("run-step could not record: "),
                        step["close_reason"])
        self.assertIn("connection refused", step["close_reason"])

    def test_a_blank_summary_and_bad_metadata_still_close_the_step(self):
        fake = FlakyBd(self.beads())
        self.assertEqual(self.main(fake, result={"outcome": "pass", "summary": "  \n ",
                                                 "metadata": ["not", "a", "dict"],
                                                 "root_metadata": "nor this"}), 0)
        step = fake.beads[STEP]
        self.assertEqual(step["status"], "closed")
        self.assertEqual(step["metadata"]["gc.outcome"], "pass")
        self.assertEqual(step["close_reason"], "pass")
    def test_show_fails_once_is_retried(self):
        fake = FlakyBd(self.beads(), fail={"show": 1})
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, ["deploy"])
        self.assertEqual(fake.beads[STEP]["metadata"]["gc.outcome"], "pass")
        self.assertEqual(fake.beads[STEP]["close_reason"], "deployed")

    def test_step_show_fails_closes_failed_without_running(self):
        fake = FlakyBd(self.beads(), fail={"show": -1})
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, [])
        self.assert_failed_close(fake)
        self.assertIn(f"cannot read step {STEP}", fake.beads[STEP]["close_reason"])

    def test_root_show_fails_closes_failed_without_running(self):
        fake = FlakyBd(self.beads(), fail={f"show:{ROOT}": 2})
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, [])
        self.assert_failed_close(fake)
        self.assertIn(f"cannot read pass {ROOT}", fake.beads[STEP]["close_reason"])

    def test_show_timeout_closes_failed(self):
        fake = FlakyBd(self.beads(), fail={"show": -1}, timeout=True)
        self.assertEqual(self.main(fake), 0)
        step = fake.beads[STEP]
        self.assertEqual((step["status"], step["metadata"]["gc.outcome"]), ("closed", "fail"))
        self.assertIn("timed out", step["close_reason"])

    def test_close_fails_after_work_closes_failed_once_run(self):
        # The step's close fails and its retry too; the fail close goes through.
        fake = FlakyBd(self.beads(), fail={"close": 2})
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, ["deploy"])
        self.assert_failed_close(fake)

    def test_update_fails_after_work_closes_failed(self):
        # The step's metadata write fails, and its retry too.
        fake = FlakyBd(self.beads(), fail={f"update:{STEP}": 2})
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, ["deploy"])
        self.assert_failed_close(fake)

    def test_bd_down_after_work_never_reruns_the_step(self):
        fake = FlakyBd(self.beads(), fail={"close": -1})
        self.assertEqual(self.main(fake), 1)  # nothing could close the step
        self.assertEqual(self.runs, ["deploy"])
        self.assertEqual(fake.beads[STEP]["status"], "open")
        # The step is claimed again once bd is back: its saved result is
        # recorded, the deploy is not run a second time.
        fake.fail = {}
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, ["deploy"])
        step = fake.beads[STEP]
        self.assertEqual((step["status"], step["close_reason"]), ("closed", "deployed"))
        self.assertEqual(step["metadata"]["gc.outcome"], "pass")
        self.assertEqual(step["metadata"]["marble.deployed"], "abc")

    def test_skip_close_fails_closes_failed(self):
        beads = [bead(STEP), bead(ROOT, status="closed", metadata={"gc.kind": "workflow"})]
        fake = FlakyBd(beads, fail={"close": 2})
        self.assertEqual(self.main(fake), 0)
        self.assertEqual(self.runs, [])
        self.assert_failed_close(fake)


class ControlsTest(unittest.TestCase):
    """controls() lists the root's retry and ralph controls, once each."""

    def test_lists_retry_and_ralph(self):
        by_kind = {"retry": [bead("ma-r1"), bead("ma-both")],
                   "ralph": [bead("ma-both"), bead("ma-k1")]}
        calls = []

        def fake_bd(*args):
            calls.append(args)
            return json.dumps(by_kind[args[-1].removeprefix("gc.kind=")])

        with patch.object(runner, "bd", fake_bd):
            found = runner.controls(ROOT)
        self.assertEqual([b["id"] for b in found], ["ma-r1", "ma-both", "ma-k1"])
        self.assertEqual([c[-1] for c in calls], ["gc.kind=retry", "gc.kind=ralph"])
        for call in calls:
            self.assertIn(f"gc.root_bead_id={ROOT}", call)

    def test_not_an_array(self):
        with patch.object(runner, "bd", lambda *a: "{}"):
            with self.assertRaises(ValueError):
                runner.controls(ROOT)


class RecordedPassReplayTest(unittest.TestCase):
    """Replay the settle attempts of live pass ma-e5fhd through main().

    Before home-manager-832c.11.29 both were closed without running:
    attempt 1 'control ma-ba717 has wrong gc.step_id', attempt 2 'control
    ma-ivssk was not returned'. The real controls() reads the recorded bd list
    output, so the bd filter by gc.kind is replayed too.
    """

    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ma-e5fhd-check-attempts.json"

    def replay(self, attempt_id):
        rec = json.loads(self.FIXTURE.read_text())
        root = rec["root"]
        beads = {root["id"]: root, **rec["attempts"]}
        calls = {"run": [], "set_metadata": [], "close": []}

        def fake_bd(*args):
            if args[:3] == ("list", "--all", "--json"):
                self.assertIn(f"gc.root_bead_id={root['id']}", args)
                return json.dumps(rec["list"].get(args[-1].removeprefix("gc.kind="), []))
            if args[0] == "close":
                calls["close"].append(args)
                return ""
            raise AssertionError(f"unexpected bd {args}")

        def fake_run(step_name, env, pass_dir):
            calls["run"].append(step_name)
            return {"outcome": "pass", "summary": "settled"}

        env = {
            "GC_SCRIPT_BEAD_ID": attempt_id,
            "GC_SCRIPT_BEAD_METADATA_MARBLE_STEP": "settle",
            "GC_SCRIPT_BEAD_METADATA_GC_ROOT_BEAD_ID": root["id"],
        }
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, env, clear=False), \
                patch.object(runner, "show", lambda b: beads[b]), \
                patch.object(runner, "status", lambda b: beads[b]["status"]), \
                patch.object(runner, "set_metadata",
                             lambda b, m, notes=None: calls["set_metadata"].append((b, m, notes))), \
                patch.object(runner, "bd", fake_bd), \
                patch.object(runner, "blockers", lambda b: rec["blocks"][b]), \
                patch.object(runner, "run", fake_run), \
                patch.object(runner, "PASSES", Path(tmp)):
            self.assertEqual(runner.main(), 0)
        return calls

    def test_settle_attempts_run_their_step(self):
        for attempt_id in ("ma-uxl99", "ma-ah364"):
            calls = self.replay(attempt_id)
            self.assertEqual(calls["run"], ["settle"], attempt_id)
            self.assertEqual(calls["set_metadata"][-1][:2],
                             (attempt_id, {"gc.outcome": "pass"}), attempt_id)
            for _, _, notes in calls["set_metadata"]:
                self.assertNotIn("teardown proof failed", notes or "")


if __name__ == "__main__":
    unittest.main()
