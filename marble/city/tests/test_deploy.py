#!/usr/bin/env python3
"""Characterization tests for the deploy step's pure parts.

These pin what deploy.py did at 3e8d241, captured before it was split into
`host_units`, `restart_units`, `host_script` and `guard_violations`.
`fixtures/deploy-behaviour.json` is that capture: the host script for six change
sets, and the message every guard produces. Later tickets
(home-manager-832c.5.2, .5.3 and .5.4) change this behaviour on purpose; update
the fixture in the same commit as the new rule. The check moved out of deploy.py
into assets/checks/health.py in .5.4, so the fixture no longer captures it.

Nothing touches a host: `deploy.host` is replaced and git output is supplied.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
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
# The restart map reads the checkout, so point deploy at a copy of the state
# repo (fixtures/state/, see its README.md) rather than the host's
# /srv/marble/openclaw-config. The real stack is checked in
# marble/city/state_checks/test_deploy.py.
deploy.WORKTREE = str(Path(__file__).resolve().parent / "fixtures" / "state")

FIXTURE = json.loads((Path(__file__).with_name("fixtures") / "deploy-behaviour.json").read_text())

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


def city_run(returncode=0, check_returncode=0, check_stdout="no drift\n"):
    """A subprocess.run that answers city-apply.sh's apply and --check calls.

    `text=True` means stdout is str here, as a real clean run would be.
    """
    def run(args, **kwargs):
        if "--check" in args:
            return SimpleNamespace(returncode=check_returncode, stdout=check_stdout, stderr="")
        return SimpleNamespace(returncode=returncode, stdout="", stderr="")
    return run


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
                     mock.patch.object(deploy.subprocess, "run", side_effect=city_run()), \
                     mock.patch.object(deploy, "git", return_value="f" * 40), \
                     mock.patch.object(deploy, "notice"):
                    error = deploy.deploy(case["paths"], case["units"])
                self.assertEqual(error, FIXTURE["cases"][name]["error"])
                self.assertEqual([script for script, _ in stub.calls],
                                 FIXTURE["cases"][name]["calls"])
                self.assertEqual([timeout for _, timeout in stub.calls], [deploy.INSTALL_TIMEOUT])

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

    def test_a_fleet_maintenance_change_installs_only_its_host_files(self):
        script = deploy.host_script(["fleet-maintenance/mother_recovery.py", "fleet-maintenance/README.md",
                                     "fleet-maintenance/test_mother_recovery.py"], [])
        self.assertIn("install -D -m 0500 fleet-maintenance/mother_recovery.py "
                      "~/.local/share/fleet-maintenance/checkpoint/mother_recovery.py || exit 12", script)
        self.assertIn("install -D -m 0400 fleet-maintenance/README.md "
                      "~/.local/share/fleet-maintenance/checkpoint/README.md || exit 12", script)
        self.assertNotIn("test_mother_recovery", script)
        self.assertIn("systemctl --user start host-drift.service", script)
        self.assertNotIn("restart", script)
        lines = script.splitlines()
        self.assertLess(lines.index(deploy.PIN_STEP), next(i for i, l in enumerate(lines) if "install -D" in l))
        docs = deploy.host_script(CASES["docs-only-change"]["paths"], CASES["docs-only-change"]["units"]).replace(deploy.HOST_CATCH_UP, "")
        self.assertNotIn("fleet-maintenance", docs)
        self.assertNotIn("host-drift", docs)

    def test_every_deploy_catches_up_drifted_host_files(self):
        """ma-083pyf98: a host file changed by a commit no pass deployed."""
        for name, case in CASES.items():
            with self.subTest(case=name):
                lines = deploy.host_script(case["paths"], case["units"]).splitlines()
                at = lines.index(deploy.HOST_CATCH_UP)
                self.assertLess(lines.index(deploy.PIN_STEP), at)
                later = [i for i, l in enumerate(lines) if "restart" in l or "--user start --" in l]
                self.assertTrue(all(i > at for i in later), name)
        self.assertIn("./quadlet-drift.py --host --install", deploy.HOST_CATCH_UP)
        self.assertNotIn("exit", deploy.HOST_CATCH_UP)

    def test_systemd_user_change_copies_unit_and_reloads(self):
        script = deploy.host_script(CASES["systemd-user-change"]["paths"],
                                    CASES["systemd-user-change"]["units"])
        self.assertIn("install -D -m 644 systemd/user/openclaw-foo.service ~/.config/systemd/user/openclaw-foo.service", script)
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
                                  CASES["docs-only-change"]["units"]).replace(deploy.HOST_CATCH_UP, "")
        self.assertIn("git pull -q --ff-only || exit 10", docs)
        for marker in ("exit 11", "exit 12", "exit 13"):
            self.assertNotIn(marker, docs)

    def test_missing_units_are_dropped_from_the_restart(self):
        script = deploy.host_script(CASES["quadlet-change"]["paths"],
                                    CASES["quadlet-change"]["units"])
        self.assertIn('= not-found ] || set -- "$@" "$u"', script)
        self.assertIn("[ $# -eq 0 ] || systemctl --user restart", script)

    def test_city_apply_runs_only_for_city_paths(self):
        for name, expected in (("city-only-change", [[], ["--check"]]), ("docs-only-change", [])):
            case = CASES[name]
            with self.subTest(case=name), \
                 mock.patch.object(deploy, "host", HostStub()), \
                 mock.patch.object(deploy.subprocess, "run", side_effect=city_run()) as run, \
                 mock.patch.object(deploy, "git", return_value="f" * 40), \
                 mock.patch.object(deploy, "notice"):
                deploy.deploy(case["paths"], case["units"])
            city_calls = [c.args[0][1:] for c in run.call_args_list
                          if c.args and "city-apply.sh" in str(c.args[0])]
            self.assertEqual(city_calls, expected)

    def test_city_apply_reads_the_worktree_at_the_pushed_commit(self):
        sha = "a" * 40
        stub = HostStub()
        with mock.patch.object(deploy, "host", stub), \
             mock.patch.object(deploy.subprocess, "run", side_effect=city_run()) as run, \
             mock.patch.object(deploy, "notice"):
            self.assertIsNone(deploy.deploy(CASES["city-only-change"]["paths"],
                                            CASES["city-only-change"]["units"], sha=sha))
        apply_call = next(c for c in run.call_args_list if c.args[0][1:] == [])
        self.assertEqual(apply_call.args[0][0], f"{deploy.WORKTREE}/marble/city-apply.sh")
        self.assertEqual(apply_call.kwargs["cwd"], deploy.WORKTREE)
        self.assertEqual(apply_call.kwargs["env"]["MARBLE_SRC"], deploy.WORKTREE)
        self.assertEqual(apply_call.kwargs["env"]["MARBLE_SRC_SHA"], sha)

    def test_drift_after_the_apply_fails_the_deploy_loudly(self):
        drift = "DRIFT    assets/steps/factory-upgrade.py\n"
        with mock.patch.object(deploy, "host", HostStub()), \
             mock.patch.object(deploy.subprocess, "run",
                               side_effect=city_run(check_returncode=1, check_stdout=drift)), \
             mock.patch.object(deploy, "notice"):
            error = deploy.deploy(CASES["city-only-change"]["paths"],
                                  CASES["city-only-change"]["units"], sha="b" * 40)
        self.assertIn("city-apply.sh --check reports drift", error)
        self.assertIn("DRIFT assets/steps/factory-upgrade.py", error)
        self.assertNotIn("applied", error.lower())

    def test_a_failed_city_apply_is_reported_with_its_output(self):
        with mock.patch.object(deploy, "host", HostStub()), \
             mock.patch.object(deploy.subprocess, "run", side_effect=city_run(returncode=3)), \
             mock.patch.object(deploy, "notice"):
            error = deploy.deploy(CASES["city-only-change"]["paths"],
                                  CASES["city-only-change"]["units"], sha="c" * 40)
        self.assertIn("city-apply.sh could not apply", error)
        self.assertIn("exit 3", error)


class RestartSetTest(unittest.TestCase):
    """The units a deploy acts on: every unit that reads a changed file, plus
    the change's named units when the change touched the Quadlet bundle or a
    systemd user unit. A change to the city or the docs alone restarts nothing."""

    def test_quadlet_change_restarts_its_units(self):
        self.assertEqual(deploy.restart_units(["openclaw.quadlets"], ["a.service"]),
                         ["a.service"])

    def test_systemd_user_change_restarts_its_units(self):
        self.assertEqual(deploy.restart_units(["systemd/user/x.service"], ["x.service"]),
                         ["x.service"])

    def test_bind_mount_config_change_restarts_the_unit_that_mounts_it(self):
        self.assertEqual(deploy.restart_units(["calendar/radicale-config"], ["radicale.service"]),
                         ["radicale.service"])

    def test_a_named_unit_runs_only_when_the_quadlet_or_a_unit_file_changed(self):
        # The earlier rule, kept: naming a unit is not enough on its own.
        self.assertEqual(deploy.restart_units(["calendar/Caddyfile"], ["radicale.service"]),
                         ["calino.service"])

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


class NoReceiptMessageTest(unittest.TestCase):
    """A receipt that fails to verify says why (pass gcg-808284)."""
    def test_a_missing_receipt_keeps_the_old_words(self):
        self.assertEqual(deploy.no_receipt("c1", "no commit was pushed", error=""),
                         "Deploy c1 has no worktree receipt; no commit was pushed.")

    def test_a_dirty_worktree_names_the_file_and_the_fix(self):
        msg = deploy.no_receipt(
            "c1", "no commit was pushed",
            error="worktree_dirty: ?? marble/city/assets/asset_guard.py")
        self.assertIn("?? marble/city/assets/asset_guard.py", msg)
        self.assertIn("must commit every file it changes or creates", msg)
        self.assertNotIn("has no worktree receipt", msg)

    def test_another_receipt_error_is_reported_as_is(self):
        msg = deploy.no_receipt("c2", "nothing was installed",
                                error="worktree branch is a, not b")
        self.assertEqual(msg, "Deploy c2: its worktree receipt does not verify "
                              "(worktree branch is a, not b); nothing was installed.")


class GuardMessageTest(unittest.TestCase):
    """Every guard message, exactly as captured before the refactor."""

    DIFFS = {
        "file-outside-change": (
            ["M\tcalendar/Caddyfile", "M\tother/thing.txt"], [], ["calendar/Caddyfile"]),
        "deleted-test": (
            ["D\tmarble/city/tests/test_deploy.py"], [],
            ["marble/city/tests/test_deploy.py"]),
        "deleted-watchdog": (
            ["D\thost/marble-watchdog.py"], [], ["host/marble-watchdog.py"]),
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
            if args[0] == "show":
                return ""
            raise AssertionError(f"unexpected git call {args}")
        with mock.patch.object(deploy, "git", fake_git):
            return deploy.guard_violations("origin/main..HEAD", files)

    def test_factory_proposals_cannot_overwrite_their_evaluator(self):
        for path in ("host/marble-evaluate.py", "marble/city/assets/outcome-probe.py",
                     "marble/city/assets/steps/deploy.py", "marble/city/assets/checks/classify.py",
                     "marble/city/assets/marble_core/domain/commission.py",
                     "marble/city/assets/marble_core/adapters/commission_probe.py"):
            self.assertIn("outside review", self.guard(["M\t" + path], [], [path])[0])
            self.assertIn("outside review", self.guard(["R100\t" + path + "\tnew"], [], ["new"])[0])

    def test_ingress_wait_changes_need_review_but_neighbour_edits_do_not(self):
        old = "# FileName=socat-proxy\n[Container]\n[Service]\nExecStartPre=/usr/bin/podman exec openclaw-gateway /bin/bash -lc wait\n"
        neighbour = "---\n# FileName=other\n[Container]\n[Service]\nExecStartPre=/bin/true\n"
        def review(new):
            def fake(*args, check=True):
                if args[0] == "show":
                    return old if args[1].startswith("base:") else new
                if "--name-status" in args:
                    return "M\topenclaw.quadlets"
                return ""
            return deploy.guard_violations("base..HEAD", ["openclaw.quadlets"], fake)
        self.assertEqual(review(old + neighbour), [])
        for command in ("/bin/bash -c host_loop", "/usr/bin/podman exec openclaw-gateway nc -z localhost 18789", ""):
            self.assertIn("socat-proxy", " ".join(review(old.split("ExecStartPre=")[0] + "ExecStartPre=" + command)))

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
                         ["deletes the watchdog's host/marble-watchdog.py"])

    def test_removed_health_check(self):
        self.assertEqual(self.guard(*self.DIFFS["removed-health-check"]),
                         ["removes a health check from openclaw.quadlets"])

    def test_clean_change_and_always_allowed_files_pass(self):
        self.assertEqual(self.guard(*self.DIFFS["clean"]), [])
        self.assertEqual(self.guard(*self.DIFFS["always-allowed"]), [])


class GuardBypassTest(unittest.TestCase):
    """The bypasses of bead home-manager-832c.13.4, each in a real git repo:
    a test renamed away or emptied, and a health check switched off or
    overridden rather than removed."""

    TEST = "marble/city/tests/test_x.py"
    UNIT = ("# FileName=web\n[Container]\nImage=x\nHealthCmd=/bin/true\n---\n"
            "# FileName=db\n[Container]\nImage=y\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.run_git("init", "-q", "-b", "main")
        self.write(self.TEST, "import unittest\n\nclass T(unittest.TestCase):\n"
                              "    def test_a(self):\n        pass\n")
        self.write("openclaw.quadlets", self.UNIT)
        self.commit("base")
        self.run_git("branch", "base")
        patcher = mock.patch.object(deploy, "WORKTREE", self.repo)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_git(self, *args):
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def write(self, path, text):
        target = Path(self.repo, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message):
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "-m", message)

    def guard(self, *files):
        return deploy.guard_violations("base..HEAD", list(files))

    def test_renaming_a_test_to_a_name_the_runner_skips_deletes_it(self):
        self.run_git("mv", self.TEST, "marble/city/tests/x_cases.py")
        self.commit("rename")
        self.assertEqual(self.guard(self.TEST, "marble/city/tests/x_cases.py"),
                         [f"deletes the test {self.TEST} (renamed to marble/city/tests/x_cases.py)"])

    def test_moving_a_test_out_of_its_directory_deletes_it(self):
        self.run_git("mv", self.TEST, "marble/city/test_x.py")
        self.commit("move")
        self.assertEqual(self.guard(self.TEST, "marble/city/test_x.py"),
                         [f"deletes the test {self.TEST} (renamed to marble/city/test_x.py)"])

    def test_emptying_a_test_body_deletes_it(self):
        self.write(self.TEST, "import unittest\n")
        self.commit("empty")
        self.assertEqual(self.guard(self.TEST),
                         [f"empties the test {self.TEST} (1 test(s) before, none after)"])

    def test_editing_a_test_that_keeps_tests_passes(self):
        self.write(self.TEST, "import unittest\n\nclass T(unittest.TestCase):\n"
                              "    def test_b(self):\n        self.assertTrue(1)\n")
        self.commit("edit")
        self.assertEqual(self.guard(self.TEST), [])

    def test_adding_healthcmd_none_disables_the_check(self):
        self.write("openclaw.quadlets", self.UNIT.replace("Image=y\n", "Image=y\nHealthCmd=none\n"))
        self.commit("none")
        self.assertEqual(self.guard("openclaw.quadlets"),
                         ["disables a health check in openclaw.quadlets"])

    def test_no_healthcheck_podman_arg_disables_the_check(self):
        self.write("openclaw.quadlets", self.UNIT.replace("Image=x\n", "Image=x\nPodmanArgs=--no-healthcheck\n"))
        self.commit("flag")
        self.assertEqual(self.guard("openclaw.quadlets"),
                         ["disables a health check in openclaw.quadlets"])

    def test_a_later_healthcmd_overrides_the_units_own(self):
        self.write("openclaw.quadlets", self.UNIT.replace("HealthCmd=/bin/true\n",
                                                          "HealthCmd=/bin/true\nHealthCmd=/bin/sh -c exit\n"))
        self.commit("override")
        self.assertEqual(self.guard("openclaw.quadlets"),
                         ["overrides a health check in openclaw.quadlets (web)"])

    def test_a_drop_in_healthcmd_overrides_the_check(self):
        path = "systemd/user/web.container.d/10-health.conf"
        self.write(path, "[Container]\nHealthCmd=/bin/true\n")
        self.commit("drop-in")
        self.assertEqual(self.guard(path), [f"overrides a health check with the drop-in {path}"])

    def test_adding_a_health_check_to_a_unit_without_one_passes(self):
        self.write("openclaw.quadlets", self.UNIT.replace("Image=y\n", "Image=y\nHealthCmd=/bin/true\n"))
        self.commit("add")
        self.assertEqual(self.guard("openclaw.quadlets"), [])


class ReadingMapTest(unittest.TestCase):
    """The reverse map from a changed file to the units that read it, taken
    from the fixture copy of the state repo's bundle and systemd/user units."""

    def test_the_radicale_config_maps_to_radicale(self):
        self.assertEqual(deploy.units_reading(["calendar/radicale-config"]), ["radicale.service"])

    def test_a_calendar_file_maps_to_the_unit_that_mounts_it(self):
        self.assertEqual(deploy.units_reading(["calendar/Caddyfile"]), ["calino.service"])
        self.assertEqual(deploy.units_reading(["calendar/radicale-rights"]), ["radicale.service"])

    def test_an_unreferenced_file_maps_to_nothing(self):
        self.assertEqual(deploy.units_reading(["docs/adr/0003-x.md"]), [])
        self.assertEqual(deploy.units_reading(["conftest.py"]), [])

    def test_a_shared_environment_file_maps_to_every_unit_that_reads_it(self):
        self.assertEqual(deploy.units_reading(["shared.env"]),
                         ["blot.service", "copyparty.service", "foundryvtt.service", "ignis.service",
                          "joshu.service", "openclaw-gateway.service", "prowlarr.service",
                          "seekarr.service", "spacebot.service"])

    def test_a_script_a_host_unit_starts_maps_to_that_unit(self):
        self.assertEqual(deploy.units_reading(["host/db-backup.py"]),
                         ["db-logical-backup.service", "db-restore-test.service"])
        self.assertEqual(deploy.units_reading(["garage/update-image.sh"]), ["garage-image-update.service"])
        self.assertEqual(deploy.units_reading(["host/marble-upgrade.py"]), [],
                         "an instance template has no unit to act on without an instance")

    def test_a_changed_unit_file_maps_to_its_own_unit(self):
        self.assertEqual(deploy.units_reading(["systemd/user/db-logical-backup.service"]),
                         ["db-logical-backup.service"])
        self.assertEqual(
            deploy.units_reading(["systemd/user/openclaw-gateway.service.d/10-build-not-required.conf"]),
            ["openclaw-gateway.service"])

    def test_the_type_wide_alert_drop_in_restarts_nothing(self):
        # ticket #1105: service.d/ is read by every service; a daemon-reload is
        # all it needs, and it must not become a unit called "service".
        paths = ["systemd/user/service.d/10-fleet-alert.conf",
                 "systemd/user/fleet-alert@.service.d/10-fleet-alert.conf",
                 "host/unit-alert.py"]
        self.assertEqual(deploy.units_reading(paths), [])
        self.assertEqual(deploy.restart_units(paths, []), [])
        self.assertNotIn("service", deploy.unit_map())

    def test_a_build_input_maps_to_nothing(self):
        # A quadlet .build unit is not started by a deploy (marble/Containerfile
        # forbids starting marble-build.service without a tag bump), so a build
        # input is not a file a running unit reads.
        self.assertEqual(deploy.units_reading(["calendar/Containerfile", "calendar/sync.py"]), [])

    def test_the_map_is_sorted_and_deterministic(self):
        paths = ["shared.env", "calendar/radicale-config"]
        self.assertEqual(deploy.units_reading(paths), sorted(deploy.units_reading(paths)))
        self.assertEqual(deploy.units_reading(paths), deploy.units_reading(list(reversed(paths))))


class ReadingRuleTest(unittest.TestCase):
    """Each source the map reads, on a throwaway stack."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "openclaw-config"
        users = self.root / "systemd" / "user"
        for d in (users, self.root / "conf", self.root / "mnt" / "sub", self.root / "scripts"):
            d.mkdir(parents=True)
        for f in (self.root / "env", self.root / "conf" / "x", self.root / "mnt" / "sub" / "y",
                  self.root / "scripts" / "run.sh", self.root / "scripts" / "job.sh",
                  self.root / "scripts" / "solo.sh"):
            f.write_text("#!/bin/sh\n")
        (self.root / deploy.BUNDLE).write_text(
            "# FileName=mounter\n[Container]\nImage=x\n"
            f"Volume={self.root}/conf:/etc/conf:ro,Z\n"
            "Volume=openclaw_named:/data:Z\n\n---\n"
            "# FileName=envreader\n[Container]\nImage=x\n"
            f"EnvironmentFile={self.root}/env\n\n---\n"
            "# FileName=mounts\n[Container]\nImage=x\n"
            f"Mount=type=bind,source={self.root}/mnt,target=/mnt\n\n---\n"
            "# FileName=builder\n[Build]\nFile=Containerfile\n")
        (users / "job.service").write_text(
            "[Service]\nType=oneshot\nExecStart=%h/openclaw-config/scripts/job.sh\n")
        (users / "job.timer").write_text("[Timer]\nOnCalendar=daily\n")
        (users / "solo.service").write_text(
            "[Service]\nType=oneshot\nExecStart=%h/openclaw-config/scripts/solo.sh\n")
        (users / "tick.timer").write_text("[Timer]\nOnCalendar=hourly\n")
        (users / "templ@.service").write_text(
            "[Service]\nExecStart=%h/openclaw-config/scripts/run.sh\n")

    def reading(self, *paths):
        return deploy.units_reading(list(paths), quadlet_dir=self.root,
                                    unit_dir=self.root / "systemd" / "user", stack_root=self.root)

    def script(self, *paths):
        return deploy.host_script(list(paths), [], quadlet_dir=self.root,
                                  unit_dir=self.root / "systemd" / "user", stack_root=self.root)

    def test_a_volume_of_a_directory_maps_every_file_under_it(self):
        self.assertEqual(self.reading("conf/x"), ["mounter.service"])
        self.assertEqual(self.reading("mnt/sub/y"), ["mounts.service"])
        self.assertEqual(self.reading("env"), ["envreader.service"])

    def test_a_named_volume_is_not_a_host_file(self):
        self.assertEqual(self.reading("openclaw_named"), [])

    def test_the_template_is_left_out_but_the_oneshot_is_kept(self):
        self.assertEqual(self.reading("scripts/run.sh"), [],
                         "an instance template has no unit to act on without an instance")
        self.assertEqual(self.reading("scripts/job.sh"), ["job.service"])
        self.assertEqual(self.reading("scripts/solo.sh"), ["solo.service"])

    def test_a_oneshot_on_a_timer_is_left_to_it(self):
        script = self.script("scripts/job.sh")
        self.assertIn("echo 'skip job.service: scripts/job.sh (oneshot on a timer, left to it)'", script)
        self.assertNotIn("start --", script)
        self.assertNotIn("restart", script)

    def test_a_oneshot_without_a_timer_is_started_once_not_restarted(self):
        script = self.script("scripts/solo.sh")
        self.assertIn("echo 'start solo.service: scripts/solo.sh (oneshot, not restarted)'", script)
        self.assertIn("for u in solo.service; do", script)
        self.assertIn('  systemctl --user start -- "$u" || exit 13', script)
        self.assertNotIn("systemctl --user restart", script)

    def test_a_timer_is_never_restarted_or_started(self):
        script = self.script("systemd/user/tick.timer")
        self.assertIn("echo 'skip tick.timer: systemd/user/tick.timer (a timer, left on its schedule)'",
                      script)
        self.assertIn("systemctl --user daemon-reload", script)
        self.assertNotIn("systemctl --user start", script.replace(deploy.HOST_CATCH_UP, ""))
        self.assertNotIn("systemctl --user restart", script)


class VendorTimerTest(unittest.TestCase):
    """A drop-in for a unit whose timer the host ships (bead home-manager-832c.8.8.1):
    podman-auto-update.service and its .timer live in /usr/lib/systemd/user, the
    repo holds only podman-auto-update.service.d/*.conf. Restarting the service
    runs podman auto-update on the spot, so it is left to its timer."""

    def setUp(self):
        self.repo = Path(deploy.WORKTREE)
        self.dropin = "systemd/user/podman-auto-update.service.d/20-backup-first.conf"
        self.assertTrue((self.repo / self.dropin).is_file())
        self.assertFalse((self.repo / "systemd/user/podman-auto-update.timer").exists(),
                         "the timer is the host's, not the repo's")

    def test_the_vendor_unit_is_a_timer_kind(self):
        kinds = deploy.unit_kinds(["podman-auto-update.service"], quadlet_dir=self.repo,
                                  unit_dir=self.repo / "systemd" / "user")
        self.assertEqual(kinds, {"podman-auto-update.service": "timer"})

    def test_a_changed_drop_in_never_restarts_or_starts_it(self):
        self.assertEqual(deploy.restart_units([self.dropin], []), ["podman-auto-update.service"])
        script = deploy.host_script([self.dropin], [])
        self.assertIn("echo 'skip podman-auto-update.service: " + self.dropin
                      + " (oneshot on a timer, left to it)'", script)
        self.assertIn("systemctl --user daemon-reload", script)
        self.assertNotIn("systemctl --user restart", script)
        self.assertNotIn("systemctl --user start", script.replace(deploy.HOST_CATCH_UP, ""))

    def test_the_unit_map_says_a_timer_runs_it(self):
        self.assertTrue(deploy.unit_map()["podman-auto-update.service"]["timer"])


class StackNameTest(unittest.TestCase):
    """The map keys off the live checkout's name, not the copy's (ticket
    home-manager-832c.11.14): a pass worktree is named after its bead, and the
    units it reads still name ~/openclaw-config."""

    def test_a_copy_named_after_a_bead_maps_like_the_live_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ma-0c4k"
            users = root / "systemd" / "user"
            users.mkdir(parents=True)
            (root / deploy.BUNDLE).write_text(
                "# FileName=radicale\n[Container]\nImage=x\n"
                "Volume=%h/openclaw-config/calendar/radicale-config:/etc/radicale/config:ro,Z\n")
            (users / "job.service").write_text(
                "[Service]\nType=oneshot\nExecStart=%h/openclaw-config/scripts/job.sh\n")
            reading = lambda p: deploy.units_reading([p], quadlet_dir=root, unit_dir=users,
                                                     stack_root=root)
            self.assertEqual(reading("calendar/radicale-config"), ["radicale.service"])
            self.assertEqual(reading("scripts/job.sh"), ["job.service"])
            self.assertEqual(deploy.STACK_NAME, "openclaw-config")


def drift_files():
    """/tmp/marble-drift.* by path, with what tells a rewrite from a leftover."""
    found = {}
    for path in Path("/tmp").glob("marble-drift.*"):
        try:
            st = path.stat()
        except OSError:
            continue
        found[str(path)] = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
    return found


class HostRunTest(unittest.TestCase):
    """Runs the emitted script against a fake stack: stub systemctl and podman on
    PATH record every call, and a local bare remote lets `git pull` succeed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.stack = self.top / "openclaw-config"
        self.git("init", "-q", "--bare", str(self.top / "origin.git"))
        self.git("clone", "-q", str(self.top / "origin.git"), str(self.stack))
        self.git("-C", str(self.stack), "checkout", "-q", "-b", "main")
        users = self.stack / "systemd" / "user"
        for d in (users, self.top / ".config" / "systemd" / "user", self.stack / "conf",
                  self.stack / "scripts", self.top / "bin"):
            d.mkdir(parents=True)
        (self.stack / "conf" / "app.toml").write_text("[app]\n")
        for name in ("once.sh", "nightly.sh"):
            (self.stack / "scripts" / name).write_text("#!/bin/sh\n")
        users.joinpath("once.service").write_text(
            "[Service]\nType=oneshot\nExecStart=%h/openclaw-config/scripts/once.sh\n")
        users.joinpath("nightly.service").write_text(
            "[Service]\nType=oneshot\nExecStart=%h/openclaw-config/scripts/nightly.sh\n")
        users.joinpath("nightly.timer").write_text("[Timer]\nOnCalendar=daily\n")
        users.joinpath("tick.timer").write_text("[Timer]\nOnCalendar=hourly\n")
        (self.stack / deploy.BUNDLE).write_text(
            "# FileName=app\n[Container]\nImage=x\n"
            f"Volume={self.stack}/conf/app.toml:/etc/app.toml:ro,Z\n\n---\n"
            "# FileName=builder\n[Build]\nFile=Containerfile\n")
        drift = self.stack / "quadlet-drift.py"
        drift.write_text("#!/bin/sh\nexit 0\n")
        self.log = self.top / "calls.log"
        for name, body in (
                ("systemctl", 'echo "systemctl $*" >> "$CALLS"\n'
                              'case "$*" in\n'
                              '  *" show -P LoadState "*) exit 0;;\n'
                              '  *" start "*) [ -n "${FAIL_START:-}" ] && exit 1;;\n'
                              'esac\nexit 0\n'),
                ("podman", 'echo "podman $*" >> "$CALLS"\nexit 0\n')):
            stub = self.top / "bin" / name
            stub.write_text("#!/bin/sh\n" + body)
            stub.chmod(0o755)
        drift.chmod(0o755)
        self.git("-C", str(self.stack), "add", "-A")
        self.git("-C", str(self.stack), "commit", "-q", "-m", "fake stack")
        self.git("-C", str(self.stack), "push", "-q", "-u", "origin", "main")

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=fake", "-c", "user.email=fake@example.com", *args],
                       check=True, capture_output=True)

    def run_script(self, paths, fail_start=False):
        script = deploy.host_script(paths, [], quadlet_dir=self.stack,
                                    unit_dir=self.stack / "systemd" / "user", stack_root=self.stack)
        env = dict(os.environ, HOME=str(self.top), CALLS=str(self.log),
                   PATH=f"{self.top / 'bin'}:{os.environ['PATH']}", GIT_TERMINAL_PROMPT="0")
        if fail_start:
            env["FAIL_START"] = "1"
        before = drift_files()
        with subprocess.Popen(["bash", "-c", script], env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            out, err = child.communicate(timeout=60)
        # Only a drift file this run wrote or rewrote counts. /tmp is shared and
        # pids are reused: a file an older deploy left at this child's pid is
        # not this run's leak (home-manager-832c.11.37).
        self.left = sorted(p for p, stamp in drift_files().items() if before.get(p) != stamp)
        for path in self.left:
            self.addCleanup(Path(path).unlink, missing_ok=True)
        proc = subprocess.CompletedProcess(child.args, child.returncode, out, err)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return proc, calls

    def test_a_drifted_host_file_is_installed_and_reloaded(self):
        (self.stack / "quadlet-drift.py").write_text(
            '#!/bin/sh\n[ "$1" = --host ] && echo "INSTALLED systemd/user/x.service (y)"\nexit 0\n')
        proc, calls = self.run_script(["docs/x.md"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("INSTALLED systemd/user/x.service", proc.stdout)
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertIn("systemctl --user start host-drift.service", calls)

    def test_a_failed_catch_up_does_not_fail_the_deploy(self):
        (self.stack / "quadlet-drift.py").write_text(
            '#!/bin/sh\n[ "$1" = --host ] && { echo "FAILED   a (b): denied"; exit 1; }\nexit 0\n')
        proc, _ = self.run_script(["docs/x.md"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("FAILED   a (b): denied", proc.stdout)

    def test_a_failing_deploy_leaves_no_drift_file(self):
        """Every early exit (10-13) once left /tmp/marble-drift.$$ behind (ticket
        home-manager-832c.11.28.3.2); the drift output is held in a variable."""
        proc, _ = self.run_script(["scripts/once.sh"], fail_start=True)
        self.assertEqual(proc.returncode, 13)
        self.assertEqual(self.left, [], "exit 13 left a drift file")
        (self.stack / "quadlet-drift.py").write_text("#!/bin/sh\necho 'drift: app'\nexit 1\n")
        proc, _ = self.run_script([deploy.BUNDLE])
        self.assertEqual(proc.returncode, 11)
        self.assertIn("drift: app", proc.stdout, "the drift report is still printed")
        self.assertEqual(self.left, [], "exit 11 left a drift file")

    def test_the_script_restarts_the_reader_and_starts_the_oneshot_once(self):
        proc, calls = self.run_script(["conf/app.toml", "scripts/once.sh", "scripts/nightly.sh",
                                       "systemd/user/tick.timer"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertIn("systemctl --user show -P LoadState -- once.service", calls)
        self.assertIn("systemctl --user start -- once.service", calls)
        self.assertIn("systemctl --user show -P LoadState -- app.service", calls)
        self.assertIn("systemctl --user restart -- app.service", calls)
        self.assertEqual([c for c in calls if "nightly" in c], [],
                         "a oneshot on a timer is left to it")
        self.assertEqual([c for c in calls if "tick" in c], [], "a timer keeps its schedule")
        self.assertIn("restart app.service: conf/app.toml (reads a changed file)", proc.stdout)
        self.assertIn("start once.service: scripts/once.sh (oneshot, not restarted)", proc.stdout)
        self.assertIn("skip nightly.service: scripts/nightly.sh (oneshot on a timer, left to it)",
                      proc.stdout)

    def test_a_oneshot_that_fails_to_start_fails_the_deploy(self):
        proc, calls = self.run_script(["scripts/once.sh"], fail_start=True)
        self.assertEqual(proc.returncode, 13)
        self.assertIn("systemctl --user start -- once.service", calls)

    def test_an_unaffected_unit_runs_no_command(self):
        proc, calls = self.run_script(["scripts/once.sh"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c for c in calls if "app.service" in c], [],
                         "a unit that reads nothing changed is not restarted")


class LiveClaimsTest(unittest.TestCase):
    """Ignored build output never reads as another agent's claim (Forgejo #249)."""

    def test_ignored_build_output_is_not_a_claim(self):
        out = (b"!! marble/city/assets/steps/__pycache__/\n"
               b"?? marble/city/assets/steps/__pycache__/x.cpython-314.pyc\n"
               b" M openclaw.quadlets\n"
               b"DRIFT foo.service\n")
        with mock.patch.object(deploy, "host", HostStub(stdout=out)):
            files, units = deploy.live_claims()
        self.assertEqual(files, {"openclaw.quadlets"})
        self.assertEqual(units, {"foo.service"})

    def test_a_drift_check_that_cannot_run_is_not_a_clean_checkout(self):
        with mock.patch.object(deploy, "host", HostStub(returncode=1, stderr=b"Traceback: boom")):
            with self.assertRaises(RuntimeError):
                deploy.live_claims()
    def test_the_claim_read_asks_git_for_its_ignored_entries(self):
        stub = HostStub()
        with mock.patch.object(deploy, "host", stub):
            deploy.live_claims()
        self.assertIn("--ignored=matching", stub.calls[0][0])


if __name__ == "__main__":
    unittest.main()


class TestLocalAutoUpdateGuard(unittest.TestCase):
    def test_local_autoupdate_registry_blocked(self):
        bundle = (
            "# FileName=marble.container\n"
            "[Container]\n"
            "AutoUpdate=registry\n"
            "Image=localhost/marble:edge-20261210\n"
        )
        hits = deploy._local_autoupdate_violations("openclaw.quadlets", bundle)
        self.assertEqual(len(hits), 1)
        self.assertIn("localhost/marble:edge-20261210", hits[0])

    def test_remote_autoupdate_registry_allowed(self):
        bundle = (
            "# FileName=forgejo-runner.container\n"
            "[Container]\n"
            "AutoUpdate=registry\n"
            "Image=data.forgejo.org/forgejo/runner:13\n"
        )
        self.assertEqual(deploy._local_autoupdate_violations("openclaw.quadlets", bundle), [])
