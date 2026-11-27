#!/usr/bin/env python3
"""Tests for run-step.py: the settled teardown check and the skip rules in main().

Every bd and service call is mocked. The tests make no real writes.
"""
import importlib.util
import os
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


def bead(status="open", metadata=None):
    return {"id": "x", "status": status, "metadata": metadata or {}}


def teardown_step(status="open"):
    return bead(status, {"gc.kind": "cleanup", "gc.scope_role": "teardown"})


def workflow_root(status="closed", outcome="pass", marble_outcome=None):
    meta = {"gc.kind": "workflow", "gc.outcome": outcome}
    if marble_outcome is not None:
        meta["marble.outcome"] = marble_outcome
    return bead(status, meta)


class SettledTeardownTest(unittest.TestCase):
    """settled_teardown returns True only for a settled cleanup teardown."""

    def test_allowed_settled_teardown(self):
        self.assertTrue(runner.settled_teardown(teardown_step(), workflow_root()))

    def test_fail_outcome_allowed(self):
        self.assertTrue(runner.settled_teardown(
            teardown_step(), workflow_root(outcome="fail")))

    def test_ordinary_step(self):
        step = bead("open", {"gc.kind": "task"})
        self.assertFalse(runner.settled_teardown(step, workflow_root()))

    def test_missing_cleanup_metadata(self):
        step = bead("open", {})
        self.assertFalse(runner.settled_teardown(step, workflow_root()))

    def test_invalid_cleanup_metadata(self):
        step = bead("open", {"gc.kind": "cleanup", "gc.scope_role": "work"})
        self.assertFalse(runner.settled_teardown(step, workflow_root()))

    def test_closed_step(self):
        self.assertFalse(runner.settled_teardown(
            teardown_step("closed"), workflow_root()))

    def test_open_root(self):
        self.assertFalse(runner.settled_teardown(
            teardown_step(), workflow_root(status="open")))

    def test_interrupted_root(self):
        self.assertFalse(runner.settled_teardown(
            teardown_step(), workflow_root(marble_outcome="interrupted")))

    def test_skipped_root_outcome(self):
        self.assertFalse(runner.settled_teardown(
            teardown_step(), workflow_root(outcome="skipped")))

    def test_root_not_workflow(self):
        root = bead("closed", {"gc.kind": "task", "gc.outcome": "pass"})
        self.assertFalse(runner.settled_teardown(teardown_step(), root))


class MainTest(unittest.TestCase):
    """main() runs a settled teardown and skips everything else after a close."""

    def run_main(self, step_bead, root_bead, step="cleanup"):
        calls = {"set_metadata": [], "bd": [], "run": [], "skip_model_steps": []}

        def fake_show(bead_id):
            return step_bead if bead_id == STEP else root_bead

        def fake_status(bead_id):
            return step_bead.get("status")

        def fake_set_metadata(bead_id, metadata, notes=None):
            calls["set_metadata"].append((bead_id, metadata, notes))

        def fake_bd(*args):
            calls["bd"].append(args)
            return ""

        def fake_run(step_name, env, pass_dir):
            calls["run"].append(step_name)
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
                patch.object(runner, "run", fake_run), \
                patch.object(runner, "skip_model_steps", fake_skip_model_steps), \
                patch.object(runner, "PASSES", Path(tmp)):
            rc = runner.main()
        return rc, calls

    def assert_skipped(self, calls):
        self.assertEqual(calls["run"], [])
        self.assertEqual(len(calls["bd"]), 1)
        self.assertEqual(calls["bd"][0][0], "close")
        self.assertEqual(calls["set_metadata"][0][1], {"gc.outcome": "skipped"})

    def test_allowed_settled_teardown_runs(self):
        rc, calls = self.run_main(teardown_step(), workflow_root())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["cleanup"])
        self.assertEqual(calls["bd"], [("close", STEP, "--reason", "ok")])
        self.assertEqual(calls["set_metadata"][-1][1], {"gc.outcome": "pass"})

    def test_ordinary_step_after_close_skips(self):
        step = bead("open", {"gc.kind": "task"})
        rc, calls = self.run_main(step, workflow_root())
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)

    def test_interrupted_root_skips(self):
        rc, calls = self.run_main(
            teardown_step(), workflow_root(marble_outcome="interrupted"))
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)

    def test_skipped_root_outcome_skips(self):
        rc, calls = self.run_main(teardown_step(), workflow_root(outcome="skipped"))
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)

    def test_missing_cleanup_metadata_skips(self):
        rc, calls = self.run_main(bead("open", {}), workflow_root())
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)

    def test_closed_step_is_not_reopened(self):
        rc, calls = self.run_main(teardown_step("closed"), workflow_root())
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])
        self.assertEqual(calls["bd"], [])
        self.assertEqual(calls["set_metadata"], [])

    def test_closed_step_under_open_root_is_not_run(self):
        rc, calls = self.run_main(teardown_step("closed"), workflow_root(status="open"))
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], [])
        self.assertEqual(calls["bd"], [])
        self.assertEqual(calls["set_metadata"], [])

    def test_open_root_keeps_running(self):
        rc, calls = self.run_main(teardown_step(), workflow_root(status="open"))
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["cleanup"])

    def test_marble_failure_skips_and_closes_model_steps(self):
        root = bead("open", {"gc.kind": "workflow", "marble.failure": "model-temporary"})
        rc, calls = self.run_main(teardown_step(), root, step="verify")
        self.assertEqual(rc, 0)
        self.assert_skipped(calls)
        self.assertEqual(len(calls["skip_model_steps"]), 1)

    def test_marble_failure_count_step_still_runs(self):
        root = bead("open", {"gc.kind": "workflow", "marble.failure": "model-temporary"})
        rc, calls = self.run_main(teardown_step(), root, step="count")
        self.assertEqual(rc, 0)
        self.assertEqual(calls["run"], ["count"])


if __name__ == "__main__":
    unittest.main()
