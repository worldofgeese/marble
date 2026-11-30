#!/usr/bin/env python3
"""Characterization tests for the deploy step's pure parts.

These pin what deploy.py did at 3e8d241, captured before it was split into
`host_units`, `restart_units`, `host_script`, `check_script` and
`guard_violations`. `fixtures/deploy-behaviour.json` is that capture: the host
script and check command for six change sets, and the message every guard
produces. Later tickets (home-manager-832c.5.2 and .5.3) change this behaviour
on purpose; update the fixture in the same commit as the new rule.

Nothing touches a host: `deploy.host` is replaced and git output is supplied.
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

# A unique module name: test_native_worktree.py and test_factory_packs.py also
# load deploy.py into the same interpreter under "deploy".
spec = importlib.util.spec_from_file_location("deploy_characterization", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

FIXTURE = json.loads((Path(__file__).with_name("fixtures") / "deploy-behaviour.json").read_text())
CHECK = "test -f /tmp/x && systemctl --user is-active --quiet radicale"

CASES = {
    "quadlet-change": {
        "paths": ["openclaw.quadlets", "calendar/Caddyfile"],
        "units": ["radicale.service", "calino.service"],
    },
    "quadlet-change-no-units": {
        "paths": ["openclaw.quadlets"],
        "units": [],
    },
    "systemd-user-change": {
        "paths": ["systemd/user/openclaw-foo.service"],
        "units": ["openclaw-foo.service"],
    },
    "city-only-change": {
        "paths": ["marble/city/assets/steps/deploy.py", "marble/city/tests/test_deploy.py"],
        "units": ["marble.service"],
    },
    "docs-only-change": {
        "paths": ["docs/adr/0003-native-checks.md", "AGENTS.md"],
        "units": [],
    },
    "bind-mount-config-change": {
        "paths": ["calendar/radicale-config"],
        "units": ["radicale.service"],
    },
}


def completed(returncode=0, stdout=b"", stderr=b""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class HostStub:
    """Records the script deploy sends to the host and returns one exit code."""

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.calls = []
        self.result = completed(returncode, stdout, stderr)

    def __call__(self, script, timeout=180):
        self.calls.append((script, timeout))
        return self.result


class HostScriptTest(unittest.TestCase):
    def test_host_script_matches_the_captured_fixture(self):
        for name, case in CASES.items():
            with self.subTest(case=name):
                stub = HostStub()
                with mock.patch.object(deploy, "host", stub), \
                     mock.patch.object(deploy.subprocess, "run",
                                       return_value=completed()), \
                     mock.patch.object(deploy, "notice"):
                    error = deploy.deploy(case["paths"], case["units"])
                self.assertEqual(error, FIXTURE["cases"][name]["error"])
                self.assertEqual([script for script, _ in stub.calls],
                                 FIXTURE["cases"][name]["calls"])
                self.assertEqual([timeout for _, timeout in stub.calls], [300])

    def test_check_command_matches_the_captured_fixture(self):
        for name, case in CASES.items():
            with self.subTest(case=name):
                stub = HostStub()
                with mock.patch.object(deploy, "host", stub):
                    deploy.check(CHECK, case["units"])
                self.assertEqual([script for script, _ in stub.calls],
                                 FIXTURE["check"][name])
                self.assertEqual([timeout for _, timeout in stub.calls],
                                 [deploy.CHECK_TIMEOUT + 30])

    def test_quadlet_change_installs_prunes_reloads_then_restarts(self):
        script = deploy.host_script(CASES["quadlet-change"]["paths"],
                                    CASES["quadlet-change"]["units"])
        order = ["./quadlet-drift.py </dev/null", "git pull -q --ff-only",
                 "podman quadlet install openclaw.quadlets --replace",
                 "./quadlet-drift.py --prune", "systemctl --user daemon-reload",
                 "systemctl --user restart"]
        line_of = [next(i for i, l in enumerate(script.splitlines()) if marker in l)
                   for marker in order]
        self.assertEqual(line_of, sorted(line_of))

    def test_systemd_user_change_copies_unit_and_reloads(self):
        script = deploy.host_script(CASES["systemd-user-change"]["paths"],
                                    CASES["systemd-user-change"]["units"])
        self.assertIn("cp systemd/user/openclaw-foo.service ~/.config/systemd/user/", script)
        self.assertIn("systemctl --user daemon-reload", script)
        self.assertIn("systemctl --user restart", script)
        self.assertNotIn("podman quadlet install", script)

    def test_every_exit_path_is_marked_in_the_script(self):
        quadlets = deploy.host_script(CASES["quadlet-change"]["paths"],
                                      CASES["quadlet-change"]["units"])
        self.assertIn("git pull -q --ff-only || exit 10", quadlets)
        self.assertIn("exit 11; }", quadlets)
        self.assertIn("./quadlet-drift.py --prune </dev/null >/dev/null || exit 12", quadlets)
        self.assertIn('|| exit 13', quadlets)
        docs = deploy.host_script(CASES["docs-only-change"]["paths"],
                                  CASES["docs-only-change"]["units"])
        self.assertIn("git pull -q --ff-only || exit 10", docs)
        for marker in ("exit 11", "exit 12", "exit 13"):
            self.assertNotIn(marker, docs)

    def test_missing_units_are_dropped_from_the_restart(self):
        script = deploy.host_script(CASES["quadlet-change"]["paths"],
                                    CASES["quadlet-change"]["units"])
        self.assertIn('= not-found ] || set -- "$@" "$u"', script)
        self.assertIn("[ $# -eq 0 ] || systemctl --user restart", script)

    def test_city_apply_runs_only_for_city_paths(self):
        for name, expected in (("city-only-change", 1), ("docs-only-change", 0)):
            case = CASES[name]
            with self.subTest(case=name), \
                 mock.patch.object(deploy, "host", HostStub()), \
                 mock.patch.object(deploy.subprocess, "run",
                                   return_value=completed()) as run, \
                 mock.patch.object(deploy, "notice"):
                deploy.deploy(case["paths"], case["units"])
            city_calls = [c for c in run.call_args_list
                          if c.args and "city-apply.sh" in str(c.args[0])]
            self.assertEqual(len(city_calls), expected)


class RestartSetTest(unittest.TestCase):
    """Today's restart gate: the change's units, only for a Quadlet or systemd
    user unit change. A bind-mounted config file restarts nothing (the radicale
    incident); ticket home-manager-832c.5.2 changes this."""

    def test_quadlet_change_restarts_its_units(self):
        self.assertEqual(deploy.restart_units(["openclaw.quadlets"], ["a.service"]),
                         ["a.service"])

    def test_systemd_user_change_restarts_its_units(self):
        self.assertEqual(deploy.restart_units(["systemd/user/x.service"], ["x.service"]),
                         ["x.service"])

    def test_bind_mount_config_change_restarts_nothing(self):
        self.assertEqual(deploy.restart_units(["calendar/radicale-config"], ["radicale.service"]),
                         [])

    def test_city_only_and_docs_only_restart_nothing(self):
        self.assertEqual(deploy.restart_units(["marble/city/assets/steps/deploy.py"],
                                              ["marble.service"]), [])
        self.assertEqual(deploy.restart_units(["docs/adr/0003-x.md", "AGENTS.md"],
                                              ["marble.service"]), [])

    def test_no_units_restarts_nothing(self):
        self.assertEqual(deploy.restart_units(["openclaw.quadlets"], []), [])

    def test_unit_names_are_quoted_in_the_restart_loop(self):
        script = deploy.host_script(["openclaw.quadlets"], ["weird name.service"])
        self.assertIn("for u in 'weird name.service'; do", script)

    def test_units_are_copied_in_sorted_order(self):
        self.assertEqual(
            deploy.host_units(["systemd/user/b.service", "docs/x.md", "systemd/user/a.service"]),
            ["systemd/user/a.service", "systemd/user/b.service"])


class DeployExitPathTest(unittest.TestCase):
    def deploy_with(self, returncode, paths=None, units=None, stdout=b""):
        stub = HostStub(returncode, stdout=stdout)
        with mock.patch.object(deploy, "host", stub), \
             mock.patch.object(deploy.subprocess, "run", return_value=completed()), \
             mock.patch.object(deploy, "notice") as notice:
            error = deploy.deploy(["openclaw.quadlets"] if paths is None else paths,
                                  ["a.service"] if units is None else units)
        return error, notice

    def test_exit_10_fast_forward_failure_is_loud(self):
        error, notice = self.deploy_with(10, stdout=b"fatal: not possible to fast-forward")
        self.assertEqual(error, "the fast-forward of the live checkout failed")
        self.assertIn("a deploy stopped: the fast-forward failed",
                      notice.call_args.args[0])

    def test_exit_11_drift_is_reported_with_the_other_agent_units(self):
        error, notice = self.deploy_with(11, stdout=b"DRIFT radicale.service")
        self.assertEqual(error, "the drift check shows units another agent changed: DRIFT radicale.service")
        notice.assert_not_called()

    def test_exit_12_install_failure_is_reported_with_the_exit_code(self):
        error, _ = self.deploy_with(12, stdout=b"quadlet install failed")
        self.assertEqual(error, "the install failed (exit 12): quadlet install failed")

    def test_exit_13_restart_failure_is_reported_with_the_exit_code(self):
        error, _ = self.deploy_with(13, stdout=b"Job for a.service failed")
        self.assertEqual(error, "the install failed (exit 13): Job for a.service failed")

    def test_success_returns_none(self):
        error, _ = self.deploy_with(0)
        self.assertIsNone(error)

    def test_check_fails_on_a_nonzero_exit_and_keeps_the_tail(self):
        stub = HostStub(1, stdout=b"radicale.service is failed, result exit-code")
        with mock.patch.object(deploy, "host", stub):
            ok, out = deploy.check(CHECK, ["radicale.service"])
        self.assertFalse(ok)
        self.assertIn("radicale.service is failed", out)


class GuardMessageTest(unittest.TestCase):
    """Every guard message, exactly as captured before the refactor."""

    DIFFS = {
        "file-outside-change": (
            ["M\tcalendar/Caddyfile", "M\tother/thing.txt"], [], ["calendar/Caddyfile"]),
        "deleted-test": (
            ["D\tmarble/city/tests/test_deploy.py"], [],
            ["marble/city/tests/test_deploy.py"]),
        "deleted-watchdog": (
            ["D\tmarble/marble-watchdog.py"], [], ["marble/marble-watchdog.py"]),
        "removed-health-check": (
            ["M\topenclaw.quadlets"], ["-HealthCmd=/bin/true", "+HealthCmd="],
            ["openclaw.quadlets"]),
        "clean": (["M\tcalendar/Caddyfile"], [], ["calendar/Caddyfile"]),
        "always-allowed": (["M\tAGENTS.md", "M\tGLOSSARY.md"], [], []),
    }

    def guard(self, status_lines, removed_lines, files):
        def fake_git(*args, check=True):
            if args[0] == "diff" and "-U0" in args:
                return "\n".join(removed_lines)
            if args[0] == "diff":
                return "\n".join(status_lines)
            raise AssertionError(f"unexpected git call {args}")
        with mock.patch.object(deploy, "git", fake_git):
            return deploy.guard_violations("origin/main..HEAD", files)

    def test_guards_match_the_captured_fixture(self):
        for name, (status_lines, removed_lines, files) in self.DIFFS.items():
            with self.subTest(guard=name):
                self.assertEqual(self.guard(status_lines, removed_lines, files),
                                 FIXTURE["guards"][name])

    def test_file_outside_the_change(self):
        self.assertEqual(self.guard(*self.DIFFS["file-outside-change"]),
                         ["other/thing.txt is not one of the change's files"])

    def test_deleted_test(self):
        self.assertEqual(self.guard(*self.DIFFS["deleted-test"]),
                         ["deletes the test marble/city/tests/test_deploy.py"])

    def test_deleted_watchdog_file(self):
        self.assertEqual(self.guard(*self.DIFFS["deleted-watchdog"]),
                         ["deletes the watchdog's marble/marble-watchdog.py"])

    def test_removed_health_check(self):
        self.assertEqual(self.guard(*self.DIFFS["removed-health-check"]),
                         ["removes a health check from openclaw.quadlets"])

    def test_clean_change_and_always_allowed_files_pass(self):
        self.assertEqual(self.guard(*self.DIFFS["clean"]), [])
        self.assertEqual(self.guard(*self.DIFFS["always-allowed"]), [])


if __name__ == "__main__":
    unittest.main()
