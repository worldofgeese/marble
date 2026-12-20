#!/usr/bin/env python3
"""Tests for the settle check (ticket home-manager-832c.5.4).

`assets/checks/health.py` is a separate process Gas City runs after each
iteration of a change's settle step: no arguments, no step identity. It reaches
systemd and podman through `ssh host`, like the step scripts. These tests give it
a stub ssh, and check its verdicts, its exit codes and the feedback file it
leaves for the next attempt.
"""
import contextlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CHECKS = Path(__file__).resolve().parents[1] / "assets" / "checks"
spec = importlib.util.spec_from_file_location("health_check", CHECKS / "health.py")
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)

SHOW = "ssh host systemctl --user show"
EXISTS = "ssh host podman container exists"
INSPECT = "ssh host podman inspect --format"
HEALTHCHECK = "ssh host podman healthcheck run"
COMMAND = "ssh host timeout 45 bash -c"
PROBE = "ssh host for t in systemctl podman"
HEALTHY_PROBE = (0, "/usr/bin/systemctl\n/usr/bin/podman\n", "")


def remote(script):
    """The script the host runs, without health.host()'s timeout(1) bound."""
    words = shlex.split(script)
    if words[:2] == ["timeout", "--kill-after=5"] and words[3:5] == ["bash", "-c"]:
        return words[5]
    return script


def props(load="loaded", active="active", sub="running", result="success",
          type_="simple", ran="1234"):
    """A `systemctl --user show` answer."""
    return (f"LoadState={load}\nActiveState={active}\nSubState={sub}\nResult={result}\n"
            f"Type={type_}\nExecMainExitTimestampMonotonic={ran}\n")


def stub(answers):
    """A runner that answers by command prefix, and records every command."""
    calls = []

    def run(cmd, timeout=None):
        calls.append([*cmd[:2], remote(cmd[2])])
        key = " ".join(calls[-1])
        for prefix, answer in answers.items():
            if key.startswith(prefix):
                rc, out, err = answer if isinstance(answer, tuple) else (answer, "", "")
                return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
        raise AssertionError(f"unexpected command: {key}")

    return run, calls


class HostTest(unittest.TestCase):
    """Every command goes to the host, and a host that is away spends no attempt."""

    def test_the_command_runs_on_the_host_over_ssh(self):
        run, calls = stub({"ssh host true": 0})
        health.host("true", runner=run)
        self.assertEqual(calls, [["ssh", "host", "true"]])

    def test_the_host_runs_the_command_under_timeout(self):
        """A killed ssh leaves nothing running on the host: the command runs
        under timeout(1) with the ssh call's budget (home-manager-832c.5.8.2.1)."""
        calls = []

        def run(cmd, timeout=None):
            calls.append((list(cmd), timeout))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        health.host("podman container exists x", runner=run)
        (cmd, timeout), = calls
        self.assertEqual(cmd[:2], ["ssh", "host"])
        self.assertEqual(shlex.split(cmd[2]), ["timeout", "--kill-after=5", str(timeout),
                                               "bash", "-c", "podman container exists x"])

    def test_a_hostile_script_reaches_the_host_shell_literally(self):
        """Run by a real bash in place of ssh: quotes and $(...) in the script
        survive the timeout(1) wrapper as written."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pwned"
            hostile = f"it's \"$(touch {marker})\" `touch {marker}` ; touch {marker}"

            def local_ssh(cmd, timeout=None):
                return subprocess.run(["bash", "-c", cmd[2]], capture_output=True, text=True,
                                      timeout=timeout)
            proc = health.host(f"printf %s {shlex.quote(hostile)}", runner=local_ssh)
            self.assertEqual(proc.stdout, hostile)
            self.assertFalse(marker.exists())

    def test_the_host_side_bound_is_no_verdict(self):
        """124 from the host's timeout(1) is a host that did not answer in time,
        not a failed health check."""
        run, _ = stub({EXISTS: 0, INSPECT: (0, "{[CMD] 30s}", ""), HEALTHCHECK: 124})
        with self.assertRaises(health.Unreachable):
            health.container_verdict("systemd-radicale", runner=run)

    def test_ssh_255_is_unreachable(self):
        run, _ = stub({"ssh host": (255, "", "ssh: connect to host port 22: No route to host")})
        with self.assertRaises(health.Unreachable):
            health.host("true", runner=run)

    def test_ssh_127_is_a_missing_tool(self):
        run, _ = stub({"ssh host": (127, "", "sh: podman: not found")})
        with self.assertRaises(health.Missing):
            health.host("podman ps", runner=run)

    def test_a_host_that_never_answers_is_unreachable(self):
        def run(cmd, timeout=None):
            raise subprocess.TimeoutExpired(cmd, timeout)
        with self.assertRaises(health.Unreachable):
            health.host("true", runner=run)


class UnitVerdictTest(unittest.TestCase):
    """A restarted unit is up when systemd says so, per its kind."""

    def verdict(self, kind="service", **answer):
        run, calls = stub({SHOW: (0, props(**answer), "")})
        return health.unit_verdict("radicale.service", kind, runner=run), calls

    def test_an_active_service_is_up(self):
        (ok, detail), _ = self.verdict()
        self.assertTrue(ok)
        self.assertIn("active", detail)

    def test_an_inactive_service_is_not_up(self):
        (ok, detail), _ = self.verdict(active="inactive", sub="dead", result="exit-code")
        self.assertFalse(ok)
        self.assertIn("inactive", detail)

    def test_a_oneshot_that_succeeded_is_up_even_though_it_is_inactive(self):
        (ok, detail), _ = self.verdict(kind="oneshot", type_="oneshot", active="inactive",
                                       sub="dead")
        self.assertTrue(ok)
        self.assertIn("last run succeeded", detail)

    def test_a_oneshot_that_failed_its_last_run_is_not_up(self):
        (ok, detail), _ = self.verdict(kind="oneshot", type_="oneshot", active="failed",
                                       sub="failed", result="exit-code")
        self.assertFalse(ok)
        self.assertIn("last run failed", detail)

    def test_a_oneshot_that_never_ran_is_not_up(self):
        (ok, detail), _ = self.verdict(kind="oneshot", type_="oneshot", active="inactive",
                                       sub="dead", ran="0")
        self.assertFalse(ok)
        self.assertIn("has not run", detail)

    def test_a_timer_must_be_active_on_its_schedule(self):
        (ok, detail), _ = self.verdict(kind="timer", active="inactive", sub="dead")
        self.assertFalse(ok)
        self.assertIn("timer is inactive", detail)

    def timer_service(self, **answer):
        """unit_verdict for a timer's .service, with radicale.timer active."""
        names = "LoadState,ActiveState,SubState,Result,Type,ExecMainExitTimestampMonotonic"
        run, calls = stub({f"{SHOW} --property={names} -- radicale.timer":
                           (0, props(active="active", sub="waiting"), ""),
                           SHOW: (0, props(type_="oneshot", **answer), "")})
        return health.unit_verdict("radicale.service", "timer", runner=run), calls

    def test_a_timers_service_running_is_up(self):
        # mother-recovery-checkpoint.service runs 75 minutes; settle saw
        # "activating" and failed a good change, then its undo (gcg-438803).
        (ok, detail), calls = self.timer_service(active="activating", sub="start")
        self.assertTrue(ok, detail)
        self.assertIn("in progress", detail)
        self.assertTrue(any("radicale.timer" in c[2] for c in calls), calls)

    def test_a_timers_service_that_succeeded_is_up(self):
        (ok, detail), _ = self.timer_service(active="inactive", sub="dead")
        self.assertTrue(ok, detail)
        self.assertIn("last run succeeded", detail)

    def test_a_timers_service_that_failed_is_not_up(self):
        (ok, detail), _ = self.timer_service(active="failed", sub="failed", result="exit-code")
        self.assertFalse(ok)
        self.assertIn("last run failed", detail)

    def test_a_missing_unit_is_not_up(self):
        (ok, detail), _ = self.verdict(load="not-found")
        self.assertFalse(ok)
        self.assertIn("not found", detail)

    def test_systemd_that_does_not_answer_raises_unreachable(self):
        run, _ = stub({SHOW: (1, "", "Failed to connect to user scope bus")})
        with self.assertRaises(health.Unreachable):
            health.unit_verdict("radicale.service", "service", runner=run)

    def test_the_unit_name_is_quoted_into_the_script(self):
        run, calls = stub({SHOW: (0, props(), "")})
        health.unit_verdict("weird;unit.service", "service", runner=run)
        self.assertIn("'weird;unit.service'", calls[0][2])


class ContainerVerdictTest(unittest.TestCase):
    """A unit's container is checked only when it defines a HealthCmd."""

    def test_a_container_without_a_healthcheck_is_not_checked(self):
        run, calls = stub({INSPECT: (0, "<nil>", "")})
        self.assertIsNone(health.container_verdict("radicale", runner=run))
        self.assertEqual(len(calls), 1)

    def test_a_healthy_container_passes(self):
        run, _ = stub({INSPECT: (0, "{[CMD wget -qO- localhost] 5s 0s 10m0s 3s 3}", ""),
                       HEALTHCHECK: 0})
        ok, detail = health.container_verdict("radicale", runner=run)
        self.assertTrue(ok)
        self.assertIn("health check passed", detail)

    def test_an_unhealthy_container_does_not_pass(self):
        run, _ = stub({INSPECT: (0, "{[CMD wget -qO- localhost] 5s 0s 10m0s 3s 3}", ""),
                       HEALTHCHECK: (1, "unhealthy\n", "")})
        ok, detail = health.container_verdict("radicale", runner=run)
        self.assertFalse(ok)
        self.assertIn("unhealthy", detail)

    def test_podman_that_does_not_answer_raises_unreachable(self):
        run, _ = stub({INSPECT: (125, "", "cannot connect to Podman")})
        with self.assertRaises(health.Unreachable):
            health.container_verdict("radicale", runner=run)

    def test_the_container_of_a_quadlet_unit_is_its_systemd_prefixed_name(self):
        run, calls = stub({f"{EXISTS} systemd-radicale": 0})
        self.assertEqual(health.container_of("radicale.service", runner=run), "systemd-radicale")
        self.assertEqual(len(calls), 1)

    def test_the_container_of_a_unit_that_names_it_plainly(self):
        run, _ = stub({f"{EXISTS} systemd-radicale": 1, f"{EXISTS} radicale": 0})
        self.assertEqual(health.container_of("radicale.service", runner=run), "radicale")

    def test_a_unit_without_a_container_has_none(self):
        run, _ = stub({EXISTS: 1})
        self.assertIsNone(health.container_of("radicale.service", runner=run))

    def test_a_non_service_unit_runs_no_container(self):
        run, calls = stub({})
        self.assertIsNone(health.container_of("radicale.timer", runner=run))
        self.assertEqual(calls, [])


class CommandVerdictTest(unittest.TestCase):
    """The change's own check command, when the plan gave one."""

    def test_no_command_is_no_verdict(self):
        self.assertIsNone(health.command_verdict(""))

    def test_a_passing_command_passes(self):
        run, calls = stub({COMMAND: 0})
        ok, _ = health.command_verdict("test -f /tmp/x", runner=run)
        self.assertTrue(ok)
        self.assertEqual(calls[0], ["ssh", "host", "timeout 45 bash -c 'test -f /tmp/x' </dev/null"])

    def test_a_failing_command_keeps_its_output(self):
        run, _ = stub({COMMAND: (2, "", "no such file")})
        ok, detail = health.command_verdict("test -f /tmp/x", runner=run)
        self.assertFalse(ok)
        self.assertIn("exited 2", detail)
        self.assertIn("no such file", detail)

    def test_a_command_that_runs_too_long_is_not_yet(self):
        run, _ = stub({COMMAND: 124})
        ok, detail = health.command_verdict("sleep 300", runner=run)
        self.assertFalse(ok)
        self.assertIn("did not finish in 45s", detail)


class MainTest(unittest.TestCase):
    """Exit codes, the feedback file, and what the check is told."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.request = self.dir / "settle-request.json"

    def run_main(self, request, answers, tools=None):
        self.request.write_text(json.dumps(request))
        run, calls = stub(answers)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(health, "REQUEST", self.request))
            stack.enter_context(mock.patch.object(health, "run", run))
            if tools is not None:
                stack.enter_context(mock.patch.object(health, "TOOLS", tools))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            code = health.main()
        return code, out.getvalue(), err.getvalue(), calls

    def applied(self, **request):
        body = {"change": "c1", "pass": "p1", "pass_dir": str(self.dir), "deploy": "applied",
                "units": ["radicale.service"], "kinds": {"radicale.service": "service"},
                "check": ""}
        body.update(request)
        return body

    def test_healthy_units_pass(self):
        code, out, _, _ = self.run_main(self.applied(),
                                        {PROBE: HEALTHY_PROBE, SHOW: (0, props(), ""),
                                         EXISTS: 1})
        self.assertEqual(code, health.EX_OK)
        self.assertIn("is healthy", out)
        self.assertFalse((self.dir / "c1-check-feedback.md").exists())

    def test_a_unit_that_is_not_up_yet_writes_feedback_and_asks_for_another_attempt(self):
        code, out, _, _ = self.run_main(self.applied(),
                                        {PROBE: HEALTHY_PROBE,
                                         SHOW: (0, props(active="activating", sub="start"), "")})
        self.assertEqual(code, health.EX_NOT_YET)
        self.assertIn("not healthy yet", out)
        text = (self.dir / "c1-check-feedback.md").read_text()
        self.assertIn("# Settle check for c1: not healthy yet", text)
        self.assertIn("| radicale.service | activating", text)
        self.assertIn("Pass p1, change c1", text)

    def test_a_failing_check_command_is_not_yet(self):
        code, out, _, _ = self.run_main(
            self.applied(units=[], kinds={}, check="curl -f localhost"),
            {PROBE: HEALTHY_PROBE, COMMAND: (7, "", "connection refused")})
        self.assertEqual(code, health.EX_NOT_YET)
        self.assertIn("connection refused", out)
        self.assertIn("curl -f localhost", (self.dir / "c1-check-feedback.md").read_text())

    def test_systemd_that_does_not_answer_is_75_and_spends_no_attempt(self):
        code, _, err, _ = self.run_main(self.applied(),
                                        {PROBE: HEALTHY_PROBE,
                                         SHOW: (1, "", "Failed to connect to user scope bus")})
        self.assertEqual(code, health.EX_TEMPFAIL)
        self.assertIn("could not reach", err)
        self.assertFalse((self.dir / "c1-check-feedback.md").exists())

    def test_a_host_that_is_away_is_75(self):
        code, _, err, _ = self.run_main(self.applied(),
                                        {PROBE: (255, "", "ssh: connect: No route to host")})
        self.assertEqual(code, health.EX_TEMPFAIL)
        self.assertIn("could not reach the host", err)

    def test_a_tool_missing_on_the_host_is_78(self):
        code, _, err, _ = self.run_main(self.applied(),
                                        {PROBE: (0, "/usr/bin/systemctl\nmissing podman\n", "")})
        self.assertEqual(code, health.EX_CONFIG)
        self.assertIn("no podman", err)

    def test_a_missing_request_is_78(self):
        self.request.unlink(missing_ok=True)
        run, _ = stub({PROBE: HEALTHY_PROBE})
        err = io.StringIO()
        with mock.patch.object(health, "REQUEST", self.dir / "nope.json"), \
             mock.patch.object(health, "run", run), \
             redirect_stderr(err):
            self.assertEqual(health.main(), health.EX_CONFIG)
        self.assertIn("settle request", err.getvalue())

    def test_a_change_whose_deploy_applied_nothing_passes_without_checking(self):
        code, out, _, calls = self.run_main(self.applied(deploy="skipped"), {PROBE: HEALTHY_PROBE})
        self.assertEqual(code, health.EX_OK)
        self.assertIn("nothing to settle", out)
        self.assertEqual(len(calls), 1)

    def test_an_undo_check_writes_its_own_feedback_file(self):
        code, out, _, _ = self.run_main(
            self.applied(kind="undo", feedback="c1-undo-check-feedback.md"),
            {PROBE: HEALTHY_PROBE, SHOW: (0, props(active="failed", sub="failed"), "")})
        self.assertEqual(code, health.EX_NOT_YET)
        self.assertIn("not healthy yet", out)
        text = (self.dir / "c1-undo-check-feedback.md").read_text()
        self.assertIn("# Undo check for c1: not healthy yet", text)
        self.assertIn("The undo step runs this check again", text)

    def test_an_undo_with_nothing_to_undo_says_so(self):
        code, out, _, _ = self.run_main(
            self.applied(kind="undo", feedback="c1-undo-check-feedback.md", deploy="skipped"),
            {PROBE: HEALTHY_PROBE})
        self.assertEqual(code, health.EX_OK)
        self.assertIn("nothing to undo", out)

    def test_an_undo_check_skips_the_changes_forward_command(self):
        code, out, _, calls = self.run_main(
            self.applied(kind="undo", feedback="c1-undo-check-feedback.md",
                         check="grep -q new-feature /tmp/file"),
            {PROBE: HEALTHY_PROBE,
             SHOW: (0, props(active="active", sub="running"), ""),
             EXISTS: (1, "", "")})
        self.assertEqual(code, health.EX_OK)
        self.assertFalse(any("grep -q new-feature" in str(c) for c in calls))

    def test_a_request_without_a_kind_reads_as_a_settle_request(self):
        code, out, _, _ = self.run_main(self.applied(deploy="skipped"), {PROBE: HEALTHY_PROBE})
        self.assertEqual(code, health.EX_OK)
        self.assertIn("nothing to settle", out)

    def test_a_hanging_check_spends_an_attempt(self):
        """A real `timeout` on a command that hangs, run by bash in place of ssh:
        the remote timeout fires first, so the result is a verdict (exit 1) and
        not an ssh that did not answer (75) (home-manager-832c.5.9)."""
        def local_ssh(cmd, timeout=None):
            if remote(cmd[2]).startswith("for t in"):
                return SimpleNamespace(returncode=0, stdout="/usr/bin/systemctl\n/usr/bin/podman\n",
                                       stderr="")
            return subprocess.run(["bash", "-c", cmd[2]], capture_output=True, text=True,
                                  timeout=timeout)

        self.request.write_text(json.dumps(self.applied(units=[], kinds={}, check="sleep 30")))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(health, "REQUEST", self.request), \
             mock.patch.object(health, "run", local_ssh), \
             mock.patch.object(health, "CHECK_TIMEOUT", 1), \
             redirect_stdout(out), redirect_stderr(err):
            code = health.main()
        self.assertEqual(code, health.EX_NOT_YET, err.getvalue())
        self.assertIn("`sleep 30` did not finish in 1s", out.getvalue())

    def test_ssh_waits_longer_than_the_remote_timeout(self):
        seen = []

        def run(cmd, timeout=None):
            seen.append(timeout)
            return SimpleNamespace(returncode=124, stdout="", stderr="")

        _, detail = health.command_verdict("sleep 300", runner=run)
        self.assertIn(f"did not finish in {health.CHECK_TIMEOUT}s", detail)
        self.assertGreaterEqual(seen[0], health.CHECK_TIMEOUT + health.SSH_MARGIN)

    def test_worst_case_fits_the_formula_check_timeout(self):
        """Every host call takes its whole timeout and still answers: the script
        ends inside SCRIPT_BUDGET, under the 60 s check timeout."""
        now = [1000.0]

        def slow(cmd, timeout=None):
            now[0] += timeout - 0.01
            key = remote(cmd[2])
            if key.startswith("for t in"):
                return SimpleNamespace(returncode=0, stdout="/usr/bin/systemctl\n/usr/bin/podman\n",
                                       stderr="")
            if key.startswith("systemctl --user show"):
                return SimpleNamespace(returncode=0, stdout=props(), stderr="")
            if key.startswith("podman inspect"):
                return SimpleNamespace(returncode=0, stdout="{[CMD] 30s}", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        units = ["a.service", "b.service", "c.service"]
        self.request.write_text(json.dumps(self.applied(
            units=units, kinds={u: "service" for u in units}, check="true")))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(health, "REQUEST", self.request), \
             mock.patch.object(health, "run", slow), \
             mock.patch.object(health, "clock", lambda: now[0]), \
             redirect_stdout(out), redirect_stderr(err):
            code = health.main()
        self.assertLessEqual(now[0] - 1000.0, health.SCRIPT_BUDGET)
        self.assertLess(health.SCRIPT_BUDGET, 60)  # formulas/marble-change.toml timeout = "60s"
        self.assertEqual(code, health.EX_TEMPFAIL, out.getvalue())
        self.assertIn(f"used its {health.SCRIPT_BUDGET}s", err.getvalue())

    def test_the_script_is_executable(self):
        self.assertTrue(os.access(CHECKS / "health.py", os.X_OK))


if __name__ == "__main__":
    unittest.main()
