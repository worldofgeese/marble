#!/usr/bin/env python3
"""The backup gate at plan time (bead home-manager-832c.8.12).

A change that recreates a migrate-on-start unit while its backup is stale was
refused only by the deploy step, a hard failure of the change and the pass. The
classify check now asks the same gate, so the model reads the reason in
classify-feedback.md and drops the change; a gate that cannot answer refuses
nothing here, because the deploy's gate stays the authority.
"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
sys.dont_write_bytecode = True

import test_classify_check as tc  # noqa: E402

classify = tc.classify
UNITS = dict(tc.UNITS, **{"vaultwarden.service": {"image": "docker.io/vaultwarden/server:latest",
                                                   "files": []}})
CHANGE = dict(tc.GOOD, title="Quiet vaultwarden's websocket log", units=["vaultwarden.service"],
              check="podman healthcheck run vaultwarden")
STALE = ('the newest receipt for "Vaultwarden Data - Daily" (volume "Vaultwarden Data") is '
         "2026-12-01 03:12 UTC, before 2026-12-01 08:38 UTC")


def report(state, ok=True, problems=()):
    return {"state": state, "message": "m",
            "units": [{"unit": "vaultwarden.service", "ok": ok, "problems": list(problems)}]}


class PlanTimeGateTest(unittest.TestCase):
    def run_with(self, gate, change=CHANGE):
        with patch.object(classify, "GATE", gate):
            return tc.run_check({"changes": [change]}, units=UNITS)

    def test_a_refused_unit_refuses_the_change_with_the_gates_reason(self):
        asked = []
        code, verdict, feedback, _ = self.run_with(
            lambda units: asked.append(units) or report("refused", False, [STALE]))
        self.assertEqual(asked, [["vaultwarden.service"]])
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIs(verdict["ok"], False)
        self.assertIn("the backup gate refuses that now", feedback)
        self.assertIn(STALE, feedback)
        self.assertIn("Drop this change from this pass", feedback)

    def test_a_fresh_backup_passes(self):
        code, verdict, _, _ = self.run_with(lambda units: report("allowed"))
        self.assertEqual(code, classify.EX_OK)
        self.assertIs(verdict["ok"], True)

    def test_an_unavailable_gate_refuses_nothing_here(self):
        code, verdict, _, _ = self.run_with(lambda units: report("unavailable", False, ["no key"]))
        self.assertEqual(code, classify.EX_OK)
        self.assertIs(verdict["ok"], True)

    def test_no_migrating_unit_asks_no_gate(self):
        def never(units):
            raise AssertionError("the gate was asked about a plan with no migrating unit")
        code, _, _, _ = self.run_with(never, change=tc.GOOD)
        self.assertEqual(code, classify.EX_OK)

    def test_a_change_that_recreates_nothing_asks_no_gate(self):
        def never(units):
            raise AssertionError("a docs change does not recreate vaultwarden")
        code, _, _, _ = self.run_with(never, change=dict(CHANGE, files=["AGENTS.md"], **{"class": "docs"}))
        self.assertEqual(code, classify.EX_OK)

    def test_a_systemd_unit_file_is_a_recreation(self):
        self.assertEqual(classify.recreated_units({"files": ["systemd/user/joshu.service.d/x.conf"],
                                                   "units": []}), {"joshu.service"})


class LiveGateTest(unittest.TestCase):
    def test_a_gate_that_times_out_gives_no_verdict(self):
        with patch.object(classify.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("backup_gate.py", 35)), \
                patch("sys.stderr"):
            self.assertIsNone(classify.live_gate(["vaultwarden.service"]))

    def test_only_the_asked_units_are_kept(self):
        out = ('{"state": "refused", "units": [{"unit": "vaultwarden.service", "ok": false},'
               ' {"unit": "joshu.service", "ok": false}]}')
        with patch.object(classify.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 1, out, "")):
            got = classify.live_gate(["vaultwarden.service"])
        self.assertEqual([u["unit"] for u in got["units"]], ["vaultwarden.service"])

    def test_the_gate_runs_inside_the_checks_timeout(self):
        self.assertLess(classify.GATE_TIMEOUT, 60)


if __name__ == "__main__":
    unittest.main()
