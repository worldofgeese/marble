#!/usr/bin/env python3
"""verify.py against the recorded ma-e5fhd pass (home-manager-832c.11.32).

ma-e5fhd's verify (ma-5ml3m) failed the pass on mother-recovery-checkpoint.service,
which had been failed since 00:30 UTC: context.json read it at 05:21, before the
pass changed anything, and the pass's one change touched blot.service only.
The script runs as the runner runs it, with ssh and bd stubbed on PATH.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ma-e5fhd"


class TestVerify(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.pass_dir = self.tmp / "pass"
        self.pass_dir.mkdir()
        for name in ("context.json", "plan.json"):
            shutil.copy(FIXTURES / name, self.pass_dir / name)
        self.steps = json.loads((FIXTURES / "steps.json").read_text())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()

    def run_verify(self, failed=("mother-recovery-checkpoint.service",), unhealthy=(), bd_fails=False,
                   failure=None):
        health = "== failed\n" + "".join(f"{u}\n" for u in failed) \
            + "== unhealthy\n" + "".join(f"{c}\n" for c in unhealthy) + "== end\n"
        (self.tmp / "health.txt").write_text(health)
        (self.tmp / "steps.json").write_text(json.dumps(self.steps))
        stubs = {"ssh": f"cat {self.tmp / 'health.txt'}",
                 "gc": "exit 3" if bd_fails else f"cat {self.tmp / 'steps.json'}"}
        for name, body in stubs.items():
            path = self.bin / name
            path.write_text(f"#!/bin/sh\n{body}\n")
            path.chmod(0o755)
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "MARBLE_PASS": "ma-e5fhd",
               "MARBLE_PASS_DIR": str(self.pass_dir), "GC_CITY": str(self.tmp)}
        env.pop("MARBLE_STEP_DEADLINE", None)
        env.pop("MARBLE_PASS_FAILURE", None)
        if failure:
            env["MARBLE_PASS_FAILURE"] = failure
        proc = subprocess.run([sys.executable, str(STEPS / "verify.py")], env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_ma_e5fhd_preexisting_failure_does_not_fail_the_pass(self):
        out = self.run_verify()
        self.assertEqual(out["outcome"], "pass", out["summary"])
        self.assertEqual(out["metadata"]["marble.preexisting"], "mother-recovery-checkpoint.service")
        self.assertEqual(out["metadata"]["marble.broke"], "")
        self.assertIn("Already failed before the pass and not touched by it: "
                      "mother-recovery-checkpoint.service (not caused by this pass).", out["summary"])

    def test_a_pass_without_a_model_still_reads_health(self):
        # home-manager-832c.11.38 M4: a failed model pick ran no context step,
        # and verify now runs anyway: it reads the health and lists what is broken.
        (self.pass_dir / "context.json").unlink()
        (self.pass_dir / "plan.json").unlink()
        out = self.run_verify(unhealthy=("blot",), failure="model-temporary")
        self.assertEqual(out["outcome"], "pass", out["summary"])
        self.assertIn("No model (model-temporary): the pass changed nothing.", out["summary"])
        self.assertEqual(out["metadata"]["marble.preexisting"],
                         "mother-recovery-checkpoint.service, blot")

    def test_no_context_without_a_model_failure_still_fails(self):
        (self.pass_dir / "context.json").unlink()
        out = self.run_verify()
        self.assertEqual(out["outcome"], "fail")
        self.assertIn("No context to compare with", out["summary"])

    def test_new_failure_still_fails(self):
        out = self.run_verify(failed=("mother-recovery-checkpoint.service", "blot.service"))
        self.assertEqual(out["outcome"], "fail")
        self.assertEqual(out["metadata"]["marble.broke"], "blot.service")
        self.assertEqual(out["metadata"]["marble.preexisting"], "mother-recovery-checkpoint.service")
        self.assertIn("New during this pass: blot.service.", out["summary"])

    def test_new_unhealthy_container_fails(self):
        out = self.run_verify(unhealthy=("blot",))
        self.assertEqual(out["outcome"], "fail")
        self.assertEqual(out["metadata"]["marble.broke"], "blot")

    def test_preexisting_failure_on_a_planned_unit_fails(self):
        plan = json.loads((self.pass_dir / "plan.json").read_text())
        plan["changes"][0]["units"] = "blot.service, mother-recovery-checkpoint.service"
        (self.pass_dir / "plan.json").write_text(json.dumps(plan))
        out = self.run_verify()
        self.assertEqual(out["outcome"], "fail")
        self.assertEqual(out["metadata"]["marble.broke"], "mother-recovery-checkpoint.service")
        self.assertIn("a change touched them: mother-recovery-checkpoint.service.", out["summary"])

    def test_preexisting_failure_on_a_deployed_unit_fails(self):
        self.steps[0]["metadata"]["marble.units"] = "mother-recovery-checkpoint.service"
        out = self.run_verify()
        self.assertEqual(out["outcome"], "fail")
        self.assertEqual(out["metadata"]["marble.preexisting"], "")

    def test_preexisting_unhealthy_container_of_a_touched_unit_fails(self):
        ctx = json.loads((self.pass_dir / "context.json").read_text())
        ctx["unhealthy_containers"] = ["blot"]
        (self.pass_dir / "context.json").write_text(json.dumps(ctx))
        out = self.run_verify(failed=(), unhealthy=("blot",))
        self.assertEqual(out["outcome"], "fail")
        self.assertEqual(out["metadata"]["marble.broke"], "blot")

    def test_unknown_touched_units_fail_closed(self):
        out = self.run_verify(bd_fails=True)
        self.assertEqual(out["outcome"], "fail")
        self.assertIn("the pass's touched units are unknown", out["summary"])
        self.assertIn("Touched units unknown: gc ready could not list", out["summary"])

    def test_recovered_unit_passes(self):
        out = self.run_verify(failed=())
        self.assertEqual(out["outcome"], "pass")
        self.assertEqual(out["metadata"]["marble.preexisting"], "")


if __name__ == "__main__":
    unittest.main()
