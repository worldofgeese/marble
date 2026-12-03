"""assets/close-interrupted.py beyond the timeout cases in
tests/test_order_timeouts.py (bead home-manager-832c.11.15): what each closed
workflow gets, and a deadline that leaves no time skips the rest by name.
"""
import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("close_interrupted_more_test",
                                              ASSETS / "close-interrupted.py")
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class CloseInterrupted(unittest.TestCase):
    def run_main(self, listed, left=lambda: None):
        calls = []

        def run(*args, timeout=None):
            calls.append(args)
            return ""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ci, "workflows", lambda: iter(listed)), \
                mock.patch.object(ci, "run", run), mock.patch.object(ci, "time_left", left), \
                redirect_stdout(out), redirect_stderr(err):
            code = ci.main()
        return code, calls, out.getvalue(), err.getvalue()

    def test_each_workflow_is_marked_interrupted_then_deleted(self):
        code, calls, out, _ = self.run_main([({"id": "ma-1"}, "pre-update-pass")])
        self.assertEqual(code, 0)
        update, delete = calls
        self.assertEqual(update[:4], ("gc", "bd", "update", "ma-1"))
        self.assertIn("marble.outcome=interrupted", update)
        self.assertEqual(delete, ("gc", "convoy", "delete", "ma-1", "--force"))
        self.assertIn("closed 1: pre-update-pass ma-1", out)

    def test_nothing_open_is_a_quiet_success(self):
        code, calls, out, err = self.run_main([])
        self.assertEqual((code, calls, err), (0, [], ""))
        self.assertIn("closed 0", out)

    def test_a_spent_deadline_names_the_workflows_it_did_not_try(self):
        lefts = iter([60, 1])
        listed = [({"id": "ma-1"}, "pre-update-pass"), ({"id": "ma-2"}, "marble-request")]
        code, calls, _, err = self.run_main(listed, left=lambda: next(lefts))
        self.assertEqual(code, 1)
        self.assertEqual([c[3] if c[0] == "gc" else c[2] for c in calls], ["ma-1", "ma-1"])
        self.assertIn("marble-request ma-2: not tried", err)

    def test_why_names_a_failure_briefly(self):
        import subprocess
        self.assertEqual(ci.why(subprocess.CalledProcessError(2, "bd", stderr="")), "exit 2")
        self.assertEqual(ci.why(subprocess.CalledProcessError(2, "bd", stderr=" locked \n")),
                         "locked")


if __name__ == "__main__":
    unittest.main()
