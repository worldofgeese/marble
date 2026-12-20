#!/usr/bin/env python3
"""run-step.py's own step failures carry gc.failure_class (home-manager-kiqk).

Gas City 1.5.1 retries a failed attempt under [steps.retry] only when
gc.failure_class=transient; a fail with no class is hard. So every fail result
run-step makes itself must say which it is, following assets/exitcodes.py.
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("run_step_failure_class", ASSETS / "run-step.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
from exitcodes import EX_TEMPFAIL  # noqa: E402


class RunStepFailureClass(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.steps = self.tmp / "steps"
        self.steps.mkdir()
        old = (runner.STEPS, runner.START)
        self.addCleanup(lambda: (setattr(runner, "STEPS", old[0]), setattr(runner, "START", old[1])))
        runner.STEPS = self.steps
        runner.START = time.time()

    def run_step(self, body, seconds_left=None):
        (self.steps / "probe.py").write_text(body)
        if seconds_left is not None:
            runner.START = time.time() - runner.STEP_TIMEOUT + seconds_left
        return runner.run("probe", dict(os.environ), self.tmp)

    def assert_class(self, result, failure_class, reason):
        self.assertEqual(result["outcome"], "fail")
        meta = result.get("metadata") or {}
        self.assertEqual(meta.get("gc.failure_class"), failure_class, result)
        self.assertEqual(meta.get("gc.failure_reason"), reason, result)

    def test_a_timeout_is_transient(self):
        result = self.run_step("import time\ntime.sleep(60)\n", seconds_left=1.5)
        self.assertIn("timed out", result["summary"])
        self.assert_class(result, "transient", "step_timeout")

    def test_a_crash_without_a_result_is_hard(self):
        result = self.run_step("raise SystemExit('boom')\n")
        self.assertIn("without a result", result["summary"])
        self.assert_class(result, "hard", "no_result_exit_1")

    def test_unreadable_output_is_hard(self):
        result = self.run_step("print('not json')\n")
        self.assert_class(result, "hard", "no_result_exit_0")

    def test_a_75_without_a_result_is_transient(self):
        result = self.run_step(f"import sys\nsys.exit({EX_TEMPFAIL})\n")
        self.assert_class(result, "transient", f"no_result_exit_{EX_TEMPFAIL}")

    def test_an_unknown_script_is_hard(self):
        result = runner.run("no-such-step", dict(os.environ), self.tmp)
        self.assertIn("Unknown step script", result["summary"])
        self.assert_class(result, "hard", "unknown_step")

    def test_a_nonzero_exit_after_a_pass_result_is_hard(self):
        result = self.run_step("import json, sys\n"
                               "print(json.dumps({'outcome': 'pass', 'summary': 'ok'}))\n"
                               "sys.exit(1)\n")
        self.assert_class(result, "hard", "exit_1")

    def test_the_steps_own_class_wins(self):
        result = self.run_step(
            "import json, sys\n"
            "print(json.dumps({'outcome': 'fail', 'summary': 'x', 'metadata': "
            "{'gc.failure_class': 'transient', 'gc.failure_reason': 'gateway_no_answer'}}))\n"
            "sys.exit(1)\n")
        self.assert_class(result, "transient", "gateway_no_answer")

    def test_a_clean_result_is_untouched(self):
        result = self.run_step("import json\n"
                               "print(json.dumps({'outcome': 'pass', 'summary': 'ok'}))\n")
        self.assertEqual(result, {"outcome": "pass", "summary": "ok"})


    def test_a_note_before_the_result_does_not_hide_it(self):
        # undo.py printed "undo: another agent claimed ..." to stdout before
        # done(); the runner read the whole stdout as JSON and failed a
        # finished undo as "exited 0 without a result: no output" (gcg-432129).
        result = self.run_step("import json\n"
                               "print('undo: another agent claimed x; reverting this change first')\n"
                               "print(json.dumps({'outcome': 'pass', 'summary': 'ok'}))\n")
        self.assertEqual(result, {"outcome": "pass", "summary": "ok"})

    def test_only_the_last_line_is_the_result(self):
        result = self.run_step("import json\n"
                               "print(json.dumps({'outcome': 'pass', 'summary': 'ok'}))\n"
                               "print('then it went on')\n")
        self.assert_class(result, "hard", "no_result_exit_0")
        self.assertIn("then it went on", result["summary"])


if __name__ == "__main__":
    unittest.main()
