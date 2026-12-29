#!/usr/bin/env python3
"""The classify check: refuse a plan that breaks policy, and say why.

The classify step is the only step a model writes, so the only place a bad plan can
be stopped before the pass spends it. assets/checks/classify.py runs as the step's
native `[steps.check]` (gascity formula spec v2, section 3.1): exit 1 is a "not
yet" verdict that runs the step again, and the reasons go into
`classify-feedback.md`, because a check's output does not reach the next iteration.

Each test here is one refuse-rule from ticket home-manager-832c.6.2, the message
the model reads, and the good plan that must still pass.
"""
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

CITY = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("classify_check", CITY / "assets" / "checks" / "classify.py")
classify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(classify)

UNITS = {
    "calendar.service": {"image": "docker.io/example/calendar:latest", "files": ["calendar.env"]},
    "radicale.service": {"image": "docker.io/tomsquest/radicale:latest", "files": []},
    "db.service": {"image": "docker.io/library/postgres:16", "files": []},
}
FILES = ("AGENTS.md", "openclaw.quadlets", "calendar.env", "marble/Containerfile")
ABSENT = object()

GOOD = {
    "class": "config", "title": "Float the calendar image",
    "plan": "replace the exact tag in the Image= line with latest and add AutoUpdate=registry",
    "files": ["openclaw.quadlets"], "units": ["calendar.service"],
    "check": "podman healthcheck run calendar",
}


GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}


def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True,
                   env=dict(os.environ, **GIT_ENV))


def commit_files(tree, names, message, contents=None):
    for name in names:
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text((contents or {}).get(name, ""))
    git("-C", str(tree), "add", "-A")
    git("-C", str(tree), "commit", "-q", "--allow-empty", "-m", message)


def make_clone(root, files, ahead=(), stale=(), origin_main=True, contents=None):
    """A shared clone like /srv/marble/openclaw-config: `files` are on main when
    it was cloned, `ahead` land on origin's main afterwards (the clone has not
    pulled them), `stale` exist only in the clone's working tree."""
    upstream, working = root / "upstream", root / "openclaw-config"
    upstream.mkdir()
    git("init", "-q", "-b", "main", str(upstream))
    commit_files(upstream, files, "files", contents)
    git("clone", "-q", str(upstream), str(working))
    (working / "marble").mkdir(exist_ok=True)
    if ahead:
        commit_files(upstream, ahead, "ahead")
    for name in stale:
        (working / name).parent.mkdir(parents=True, exist_ok=True)
        (working / name).write_text("")
    if not origin_main:
        git("-C", str(working), "remote", "remove", "origin")
    return working


def run_check(plan=ABSENT, *, units=UNITS, files=FILES, repo=True, extra_env=None,
              claims=None, keep=None, context=None, ahead=(), stale=(), origin_main=True,
              freshness=None, contents=None, seed=None, argv=(), marble_files=None, origin="forgejo"):
    """Run the check over this plan; return (exit code, verdict, feedback, stdout).

    claims is context.json's claims ({"files": [...], "units": [...]}); keep, a
    directory, receives the pass directory's files so a test can run plan.py on
    them afterwards. freshness is the freshness step's freshness.json. contents
    gives a file of the clone its text (a hold line in openclaw.quadlets); seed
    writes files into the pass directory first (a stale verdict); argv is the
    check's command line (`--self-check`). marble_files, when given, makes a
    second clone, Marble's own (ADR-0015 step 6), holding them."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        pass_dir = root / "passes" / (Path(keep).name if keep else "p1")
        pass_dir.mkdir(parents=True)
        working = make_clone(root, files, ahead, stale, origin_main, contents)
        marble = None
        if marble_files is not None:
            (root / "marble-src").mkdir()
            marble = make_clone(root / "marble-src", marble_files)
        # Existing policy cases test a directed request. Uncommissioned plans
        # are exercised explicitly, including the case without any receipt.
        if origin:
            request = b'{"number":42}' if origin == "forgejo" else b'{"bead":"ma-self"}'
            (pass_dir / "request.json").write_bytes(request)
            (pass_dir / "request-origin.json").write_text(json.dumps({
                "origin": origin, "pass": pass_dir.name, "digest": hashlib.sha256(request).hexdigest()}))
        for name, text in (seed or {}).items():
            (pass_dir / name).write_text(text)
        if units is not None:
            (pass_dir / "units.json").write_text(json.dumps(units))
        (pass_dir / "context.json").write_text(json.dumps(
            dict(context or {}, claims=claims or {"files": [], "units": []})))
        if freshness is not None:
            (pass_dir / "freshness").mkdir()
            (pass_dir / "freshness" / "freshness.json").write_text(json.dumps(freshness))
        if plan is not ABSENT:
            (pass_dir / "classify.json").write_text(
                plan if isinstance(plan, str) else json.dumps(plan))
        # No live tombstone ledger leaks in: a test that needs one names it.
        env = {"MARBLE_PASS_DIR": str(pass_dir), "MARBLE_TOMBSTONES": str(root / "tombstones.json")}
        env.update(extra_env or {})
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), \
                patch.object(classify, "REPO", working if repo else root / "missing"), \
                patch.object(classify, "MARBLE_CLONE", marble), \
                patch.object(classify, "CITY", root / "city"), \
                redirect_stdout(out), redirect_stderr(err):
            code = classify.main(argv)
        verdict = None
        if (pass_dir / "classify-check.json").exists():
            verdict = json.loads((pass_dir / "classify-check.json").read_text())
        feedback = None
        if (pass_dir / "classify-feedback.md").exists():
            feedback = (pass_dir / "classify-feedback.md").read_text()
        if keep is not None:
            for path in pass_dir.iterdir():
                if path.is_file():
                    (Path(keep) / path.name).write_bytes(path.read_bytes())
        return code, verdict, feedback, out.getvalue()


def refused(problem):
    """A plan with one bad change: the check must exit 1 and name this problem."""
    code, verdict, feedback, _ = run_check({"changes": [problem]})
    assert code == classify.EX_REFUSED, f"expected a refusal, got {code}"
    assert verdict["ok"] is False
    assert feedback is not None, "a refusal must leave the model a feedback file"
    return verdict, feedback


class GoodPlanTest(unittest.TestCase):
    def test_a_good_plan_passes_and_leaves_no_feedback(self):
        code, verdict, feedback, out = run_check({"changes": [GOOD]})
        self.assertEqual(code, classify.EX_OK)
        self.assertTrue(verdict["ok"])
        self.assertEqual(verdict["problems"], [])
        self.assertIsNone(feedback)
        self.assertIn("the plan passes", out)

    def test_nothing_to_change_passes(self):
        code, verdict, _, _ = run_check({"changes": []})
        self.assertEqual(code, classify.EX_OK)
        self.assertTrue(verdict["ok"])

    def test_a_move_to_a_float_passes(self):
        plan = dict(GOOD, plan="replace radicale:3.1.8 with radicale:latest in the Image= line",
                    units=["radicale.service"])
        code, verdict, _, _ = run_check({"changes": [plan]})
        self.assertEqual((code, verdict["ok"]), (classify.EX_OK, True))

    def test_a_hold_with_its_comment_reason_lift_and_issue_passes(self):
        hold = {"class": "hold", "title": "Hold the calendar image below 4",
                "plan": "add `# marble-hold: calendar.service <4 https://forgejo.example/issues/31 "
                        "reason=\"4.0 drops the CalDAV sync\" lift=issue created=2026-12-11 "
                        "bead=home-manager-832c.27` above the "
                        "Image= line. reason: the 4.0 release notes drop CalDAV. lift: when "
                        "upstream 4.1 restores it. issue: https://forgejo.example/issues/31",
                "files": ["openclaw.quadlets"], "units": ["calendar.service"],
                "check": "podman logs --since 10m calendar | grep -c 'caldav'"}
        code, verdict, _, _ = run_check({"changes": [hold]})
        self.assertEqual(code, classify.EX_OK)
        self.assertTrue(verdict["ok"])

    def test_no_plan_changes_the_factory_image_not_even_class_factory(self):
        # plan.py dropped this after the check passed it; the check now refuses it
        # itself, with feedback (bead home-manager-832c.6.7).
        factory = dict(GOOD, **{"class": "factory", "title": "Pin the factory's base image",
                                "files": ["marble/Containerfile"]})
        code, verdict, feedback, _ = run_check({"changes": [factory]})
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("whatever its class", feedback)


class NamesAndClassesTest(unittest.TestCase):
    def test_an_unknown_unit_is_named_with_the_real_ones(self):
        verdict, feedback = refused(dict(GOOD, units=["calender.service"]))
        self.assertIn("`calender.service` is not in units.json", feedback)
        self.assertIn("`calendar.service`", feedback)
        self.assertIn("item 1", feedback)

    def test_a_retired_class_is_refused_by_name(self):
        _, feedback = refused(dict(GOOD, **{"class": "version-bump", "title": "Bump the image"}))
        self.assertIn("`version-bump` is a retired class", feedback)
        self.assertIn("floats, or the unit carries a hold", feedback)

    def test_an_unknown_class_lists_the_enum(self):
        _, feedback = refused(dict(GOOD, **{"class": "refactor"}))
        self.assertIn("`refactor` is not a class", feedback)
        for name in ("log-noise", "hold", "factory"):
            self.assertIn(name, feedback)

    def test_a_missing_file_is_refused_by_path(self):
        _, feedback = refused(dict(GOOD, files=["systemd/user/calender.service"]))
        self.assertIn("`systemd/user/calender.service` is not a file in openclaw-config", feedback)

    def test_a_file_added_on_main_after_the_clone_passes(self):
        # home-manager-832c.11.38 M3: the shared clone's working tree is behind
        # main; a file main gained since then is real and must not be refused.
        new = "systemd/user/new-thing.service"
        code, verdict, feedback, _ = run_check(
            {"changes": [dict(GOOD, files=[new], check=f"grep -q X ~/openclaw-config/{new}"
                              .replace("~", "/home/worldofgeese"))]}, ahead=[new])
        self.assertEqual(code, classify.EX_OK, verdict["problems"])
        self.assertIsNone(feedback)

    def test_a_file_only_in_the_stale_working_tree_is_refused(self):
        old = "systemd/user/gone.service"
        code, _, feedback, _ = run_check({"changes": [dict(GOOD, files=[old])]}, stale=[old])
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn(f"`{old}` is not a file in openclaw-config's origin/main", feedback)

    def test_a_marble_path_is_checked_against_marbles_own_repository(self):
        """ma-0yxc860c: after the split the state repo has no marble/ tree."""
        state = ("AGENTS.md", "openclaw.quadlets", "calendar.env")
        mine = "marble/city/assets/checks/classify.py"
        change = dict(GOOD, title="Fix the classify check", files=[mine],
                      plan="resolve marble/ plan paths against Marble's repository")
        code, verdict, feedback, _ = run_check({"changes": [change]}, files=state,
                                               marble_files=("marble/Containerfile", mine))
        self.assertEqual(code, classify.EX_OK, (verdict or {}).get("problems"))
        code, _, feedback, _ = run_check({"changes": [dict(change, files=["marble/city/nope.py"])]},
                                         files=state, marble_files=("marble/Containerfile", mine))
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("`marble/city/nope.py` is not a file in Marble's repository's origin/main", feedback)
        code, _, feedback, _ = run_check({"changes": [dict(GOOD, files=["marble/Containerfile"])]},
                                         files=FILES, marble_files=("AGENTS.md",))
        self.assertEqual(code, classify.EX_REFUSED, "a marble/ path only the state repo has is refused")

    def test_more_than_three_changes_are_refused(self):
        code, _, feedback, _ = run_check({"changes": [GOOD, GOOD, GOOD, GOOD]})
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("at most", feedback)

    def test_an_item_without_a_plan_is_refused(self):
        _, feedback = refused({"class": "config", "title": "Something", "files": [],
                               "units": [], "check": "true"})
        self.assertIn("item 1 has no plan", feedback)


class ImageRulesTest(unittest.TestCase):
    def test_an_exact_tag_is_refused_with_the_two_ways_out(self):
        _, feedback = refused(dict(GOOD, plan="set Image=radicale:3.1.8 for the sync",
                                   units=["radicale.service"]))
        self.assertIn("`radicale:3.1.8` sets an exact tag on `radicale.service`", feedback)
        self.assertIn("float", feedback.lower())
        self.assertIn("`# marble-hold:`", feedback)

    def test_a_database_image_change_needs_the_migration_workflow(self):
        _, feedback = refused(dict(GOOD, plan="move the database to postgres:17",
                                   units=["db.service"]))
        self.assertIn("`db.service` is a database", feedback)
        self.assertIn("postgres:17", feedback)

    def test_a_restart_that_removes_autoupdate_is_refused_outside_a_hold(self):
        _, feedback = refused(dict(GOOD, **{"class": "restart"},
                                   plan="remove AutoUpdate= from the calendar unit"))
        self.assertIn("removes `AutoUpdate=` outside a hold", feedback)

    def test_a_migration_is_refused_while_the_lane_is_switched_off(self):
        with patch.object(classify, "MIGRATION_STAGES_BUILT", False):
            _, feedback = refused(dict(GOOD, **{"class": "migration"}, database="db.service"))
        self.assertIn("the marble-migration lane is switched off", feedback)

    def test_the_lane_is_on(self):
        self.assertIs(classify.MIGRATION_STAGES_BUILT, True)

    def test_a_migration_moves_postgresql_only(self):
        units = dict(UNITS, **{"cache.service": {"image": "docker.io/library/redis:7", "files": []}})
        move = dict(GOOD, **{"class": "migration"}, plan="move the cache to redis:8",
                    units=["cache.service"], database="cache.service")
        code, verdict, feedback, _ = run_check({"changes": [move]}, units=units)
        self.assertEqual(code, classify.EX_REFUSED, verdict)
        self.assertIn("is not a PostgreSQL database", feedback)

    def test_a_built_migration_lane_takes_a_database_migration(self):
        move = dict(GOOD, **{"class": "migration"}, plan="move the database to postgres:17",
                    units=["db.service"], database="db.service")
        with patch.object(classify, "MIGRATION_STAGES_BUILT", True):
            code, verdict, _, _ = run_check({"changes": [move]})
            self.assertEqual(code, 0, verdict)
            _, feedback = refused(dict(move, database=""))
            self.assertIn("a migration names its `database`", feedback)
            _, feedback = refused(dict(move, database="calendar.service"))
            self.assertIn("is not a database unit", feedback)

    def test_a_deletion_is_taos_decision(self):
        _, feedback = refused(dict(GOOD, **{"class": "deletion"}))
        self.assertIn("a deletion is Tao's decision", feedback)

    def test_the_factory_image_is_refused_in_any_class(self):
        _, feedback = refused(dict(GOOD, files=["marble/Containerfile"]))
        self.assertIn("no plan changes it, whatever its class", feedback)


class CheckRuleTest(unittest.TestCase):
    def test_inline_python_reading_a_container_path_is_refused(self):
        check = ("python3 -c \"import sys; sys.path.insert(0, '/srv/marble/marble/marble/city/assets'); "
                 "import shepherd\"")
        self.assertIn("/srv/marble/marble/marble/city/assets", classify.host_paths(check))

    def test_inline_shell_paths_are_read_as_a_script(self):
        self.assertEqual(classify.host_paths("sh -c 'cat /srv/x/y'"), ["/srv/x/y"])

    def test_a_check_naming_a_test_directory_of_the_change_is_refused(self):
        problems = classify.relative_path_problems(
            "c1", "python3 -m unittest discover -s marble/city/tests -p test_shepherd.py",
            ["marble/city/assets/shepherd.py"])
        self.assertEqual(len(problems), 1)
        self.assertIn("`marble/city/tests`", problems[0])

    def test_an_absolute_or_home_path_is_not_refused(self):
        for check in ("test -f ~/openclaw-config/marble/city/x.py",
                      "test -f /srv/marble/marble/marble/city/x.py",
                      "curl -s http://host:8372/marble/city/x"):
            self.assertEqual(classify.relative_path_problems(
                "c1", check, ["marble/city/x.py"]), [], check)

    def test_a_check_that_only_tests_is_active_is_refused(self):
        _, feedback = refused(dict(GOOD, check="systemctl --user is-active calendar.service"))
        self.assertIn("tests only whether a unit is running", feedback)
        self.assertIn("podman healthcheck run", feedback)


    def test_a_check_naming_a_changed_file_by_its_repository_path_is_refused(self):
        files = GOOD["files"]
        rel = files[0]
        _, feedback = refused(dict(GOOD, check=f"test -f {rel}"))
        self.assertIn(f"the check names `{rel}` as a path", feedback)
        self.assertIn(f"~/openclaw-config/{rel}", feedback.replace(
            classify.STATE_REPO.host_checkout, "~/openclaw-config"))

    def test_a_check_naming_the_file_under_the_checkout_passes(self):
        rel = GOOD["files"][0]
        code, verdict, _, _ = run_check({"changes": [dict(
            GOOD, check=f"grep -q x {classify.STATE_REPO.host_checkout}/{rel}")]})
        self.assertNotIn("as a path", json.dumps(verdict))


class ImageInspectTemplateTest(unittest.TestCase):
    """A `podman image inspect --format` template field podman cannot evaluate
    makes the check fail whatever the change did (pass gcg-612353, change c2).
    The plain form is refused since commit 4021eb8; the pipe, nested Config,
    and short-flag forms were probed against podman on loving-kypris."""

    def inspect_check(self, template, flag="--format"):
        return (f"test \"$(podman image inspect localhost/calendar:latest "
                f"{flag} '{template}')\" = \"latest\"")

    def test_the_recorded_gcg_612353_check_is_refused(self):
        verdict, feedback = refused(dict(GOOD, check=self.inspect_check("{{.Tag}}")))
        self.assertIn("`.Tag`", " ".join(verdict["problems"]) + feedback)

    def test_pipe_form_tag_is_refused(self):
        verdict, _ = refused(dict(GOOD, check=self.inspect_check('{{.Tag | printf "%s"}}')))
        self.assertIn("`.Tag`", " ".join(verdict["problems"]))

    def test_with_form_tag_is_refused(self):
        verdict, _ = refused(dict(GOOD, check=self.inspect_check("{{with .Tag}}{{.}}{{end}}")))
        self.assertIn("`.Tag`", " ".join(verdict["problems"]))

    def test_short_flag_tag_is_refused(self):
        verdict, _ = refused(dict(GOOD, check=self.inspect_check("{{.Tag}}", flag="-f")))
        self.assertIn("`.Tag`", " ".join(verdict["problems"]))

    def test_format_equals_tag_is_refused(self):
        check = ("test \"$(podman image inspect localhost/calendar:latest "
                 "--format='{{.Tag}}')\" = \"latest\"")
        verdict, _ = refused(dict(GOOD, check=check))
        self.assertIn("`.Tag`", " ".join(verdict["problems"]))

    def test_nested_config_image_is_refused(self):
        verdict, _ = refused(dict(GOOD, check=self.inspect_check("{{.Config.Image}}")))
        self.assertIn("`.Config.Image`", " ".join(verdict["problems"]))

    def test_valid_templates_pass(self):
        for template in ("{{.RepoTags}}", "{{index .RepoTags 0}}", "{{.ID}}",
                         "{{.Config.WorkingDir}}", "{{.Config.Cmd}}"):
            code, verdict, _, _ = run_check({"changes": [dict(GOOD, check=self.inspect_check(template))]})
            self.assertEqual(code, classify.EX_OK, (template, verdict))
            self.assertEqual(verdict["problems"], [], template)


class CommentOnlyConfigTest(unittest.TestCase):
    """A config plan whose only effect is a comment plus a restart is refused
    (`comment_only_config`): pass gcg-612353 changes c1 and c2 only noted a
    1-commit gap in words, the apply step turned each note into one comment
    line in openclaw.quadlets, and deploy restarted the named unit for a
    change with no functional effect."""

    UNITS = dict(UNITS, **{
        "joshu-tincan-mcp.service": {"image": "localhost/joshu-tincan-mcp:latest", "files": []},
        "tincan-relay.service": {"image": "localhost/tincan-relay:latest", "files": []},
    })
    # The recorded gcg-612353 classify.json wording for c1 and c2, word for
    # word (the pass file /srv/marble/passes/gcg-612353/classify.json). The
    # check here is a healthcheck, not the recorded `{{.Tag}}` inspect check:
    # that check is already refused by ImageInspectTemplateTest, and a valid
    # check isolates the comment-only rule.
    RECORDED = (
        ("Note joshu-tincan-mcp 1-commit gap",
         "joshu-tincan-mcp is 1 commit behind source in openclaw-config/tincan/mcp-http; "
         "no auto_update change pending; rebuild when source is updated",
         "joshu-tincan-mcp.service", "podman healthcheck run joshu-tincan-mcp"),
        ("Note tincan-relay 1-commit gap",
         "tincan-relay is 1 commit behind source in openclaw-config/tincan; "
         "no auto_update change pending; rebuild when source is updated",
         "tincan-relay.service", "podman healthcheck run tincan-relay"),
    )

    def test_the_recorded_gcg_612353_plans_are_refused(self):
        for title, plan, unit, check in self.RECORDED:
            with self.subTest(title):
                change = {"class": "config", "title": title, "plan": plan,
                          "files": ["openclaw.quadlets"], "units": [unit], "check": check}
                code, verdict, feedback, _ = run_check({"changes": [change]}, units=self.UNITS)
                self.assertEqual(code, classify.EX_REFUSED, verdict)
                self.assertIn("comment_only_config", " ".join(verdict["problems"]))
                self.assertIn("only effect is a comment plus a restart", feedback)

    def test_a_comment_only_edit_with_a_restart_is_refused(self):
        change = dict(GOOD, title="Note calendar 1-commit gap",
                      plan="add one comment line in openclaw.quadlets "
                           "(`# 1 commit behind source; rebuild when source updated`) "
                           "and restart calendar.service")
        _, feedback = refused(change)
        self.assertIn("comment_only_config", feedback)
        self.assertIn("changes no behaviour", feedback)
        self.assertIn("note the gap in the answer instead", feedback)

    def test_a_noted_gap_with_a_later_rebuild_is_refused_without_the_word_comment(self):
        change = dict(GOOD, title="Note calendar commit gap",
                      plan="calendar is 2 commits behind source in openclaw-config/calendar; "
                           "rebuild when source is updated")
        _, feedback = refused(change)
        self.assertIn("comment_only_config", feedback)

    def test_a_normal_functional_config_plan_still_passes(self):
        code, verdict, feedback, _ = run_check({"changes": [GOOD]})
        self.assertEqual(code, classify.EX_OK, verdict)
        self.assertIsNone(feedback)

    def test_a_setting_counts_as_a_functional_edit(self):
        change = dict(GOOD, plan="add a comment line above the Image= line and set "
                                 "AutoUpdate=registry in openclaw.quadlets, then restart "
                                 "calendar.service")
        code, verdict, _, _ = run_check({"changes": [change]})
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_a_probe_counts_as_a_functional_edit(self):
        change = dict(GOOD, plan="add a comment line in openclaw.quadlets and add a "
                                 "HealthCmd probe for calendar")
        code, verdict, _, _ = run_check({"changes": [change]})
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_a_threshold_counts_as_a_functional_edit(self):
        change = dict(GOOD, plan="add a comment line noting the gap in openclaw.quadlets "
                                 "and raise the threshold to 10")
        code, verdict, _, _ = run_check({"changes": [change]})
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_the_prompt_mirrors_the_rule(self):
        with (CITY / "formulas" / "maintenance-pass.toml").open("rb") as handle:
            steps = {step["id"]: step for step in tomllib.load(handle)["steps"]}
        prompt = " ".join(steps["classify"]["description"].split())
        self.assertIn("comment_only_config", prompt)
        self.assertIn("only effect is a comment plus a restart", prompt)
        self.assertIn("a setting, a probe, or a threshold counts as a functional edit", prompt)


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class VacuousCheckTest(unittest.TestCase):
    """A check that cannot fail proves nothing (bead home-manager-832c.11.33)."""

    def test_the_recorded_ma_e5fhd_plan_is_refused(self):
        # Live pass ma-e5fhd: classify-check.json said ok with no problems, and
        # settle would have called the change healthy without testing anything.
        plan = (FIXTURES / "ma-e5fhd" / "classify.json").read_text()
        units = json.loads((FIXTURES / "ma-e5fhd" / "units.json").read_text())
        code, verdict, feedback, _ = run_check(plan, units=units,
                                               files=("AGENTS.md", "blot/supervisor.sh"))
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertFalse(verdict["ok"])
        self.assertIn("cannot fail", feedback)
        self.assertIn("`|| exit 0`", feedback)
        self.assertIn("`/var/log/blot.log`", feedback)
        self.assertIn("podman logs", feedback)

    def test_checks_that_always_exit_0_are_refused(self):
        for check in ("grep -q ENOENT x || exit 0",
                      "podman healthcheck run calendar || true",
                      "podman healthcheck run calendar || :",
                      "podman healthcheck run calendar; exit 0",
                      "podman healthcheck run calendar ; true",
                      "podman healthcheck run calendar || echo not healthy",
                      "podman logs calendar | grep -c caldav | true",
                      "(podman healthcheck run calendar || true)",
                      "podman healthcheck run calendar && echo ok || exit 0",
                      "exit 0", "true", ":", "echo healthy",
                      "exit 0; podman healthcheck run calendar",
                      "set -e; podman healthcheck run calendar || true; exit 0"):
            with self.subTest(check=check):
                _, feedback = refused(dict(GOOD, check=check))
                self.assertIn("cannot fail", feedback)

    def test_compound_checks_that_always_exit_0_are_refused(self):
        """An if whose every branch exits 0, or a { } group whose last command
        does, cannot fail either (home-manager-832c.11.33.1)."""
        for check, reason in (
                ("if podman healthcheck run calendar; then echo ok; else echo bad; fi",
                 "`if ... fi` whose every branch exits 0"),
                ("if podman healthcheck run calendar; then echo ok; fi",
                 "`if ... fi` whose every branch exits 0"),
                ("if podman healthcheck run calendar; then true; elif podman ps; then :; "
                 "else echo down; fi", "`if ... fi` whose every branch exits 0"),
                ("if podman healthcheck run calendar; then if podman ps; then true; else "
                 "echo no; fi; fi", "`if ... fi` whose every branch exits 0"),
                ("(if podman healthcheck run calendar; then echo a; else echo b; fi)",
                 "`if ... fi` whose every branch exits 0"),
                ("{ podman healthcheck run calendar || true; }",
                 "`{ ...; }` group whose last command exits 0"),
                ("{ podman healthcheck run calendar; echo done; }",
                 "`{ ...; }` group whose last command exits 0"),
                ("{ podman healthcheck run calendar || true; } && echo ok",
                 "`&& echo` after a compound command that exits 0"),
                ("if podman healthcheck run calendar; then exit 0; else echo bad; fi",
                 "`if ... fi` whose every branch exits 0")):
            with self.subTest(check=check):
                _, feedback = refused(dict(GOOD, check=check))
                self.assertIn("cannot fail", feedback)
                self.assertIn(reason, feedback)

    def test_compound_checks_that_can_fail_pass(self):
        for check in ("if podman healthcheck run calendar; then echo ok; else exit 1; fi",
                      "if ! podman healthcheck run calendar; then exit 1; fi",
                      "{ podman healthcheck run calendar; }",
                      "{ podman logs calendar | grep -q caldav; } || exit 1",
                      "if podman healthcheck run calendar; then exit 0; fi; exit 1",
                      "if podman healthcheck run calendar; then echo ok; fi | grep -q ok",
                      "if podman ps; then podman healthcheck run calendar; else echo no; fi",
                      "if podman ps; then exit 1; echo; fi",
                      "{ exit 3; echo; }",
                      "! { podman healthcheck run calendar; }",
                      "while podman healthcheck run calendar; do sleep 1; done"):
            with self.subTest(check=check):
                code, verdict, feedback, _ = run_check({"changes": [dict(GOOD, check=check)]})
                self.assertEqual(code, classify.EX_OK, verdict["problems"])
                self.assertIsNone(feedback)

    def test_checks_that_can_fail_pass(self):
        for check in ("podman healthcheck run calendar",
                      "podman healthcheck run calendar && true",
                      'test "$(podman logs --since 10m calendar 2>&1 | grep -c caldav || true)" -eq 0',
                      "for i in $(seq 30); do podman healthcheck run calendar && exit 0; sleep 2; "
                      "done; exit 1",
                      "set -e; podman healthcheck run calendar; exit 0",
                      "set -euo pipefail; podman logs calendar | grep -q caldav; echo ok",
                      "podman logs calendar | grep -q caldav || exit 1",
                      "curl -fsS http://127.0.0.1:5232/.web/ >/dev/null 2>&1",
                      "podman exec calendar cat /var/log/radicale.log | grep -q started",
                      "podman logs calendar | grep -c '/api/health'",
                      "grep -q CALDAV /home/worldofgeese/openclaw-config/calendar.env",
                      "journalctl --user -u calendar.service --since -10m | grep -q Started"):
            with self.subTest(check=check):
                code, verdict, feedback, _ = run_check({"changes": [dict(GOOD, check=check)]})
                self.assertEqual(code, classify.EX_OK, verdict["problems"])
                self.assertIsNone(feedback)

    def test_or_true_in_words_is_refused_as_arguments_not_as_a_check_that_cannot_fail(self):
        # Pass gcg-195194 wrote `or true` for `|| true`. The words are arguments:
        # grep reads files `or` and `true` and exits 2, so the check fails a
        # working change; it does not hide a failure.
        for check, command, words in (
                ("podman images | grep -q openclaw-docker-openclaw-gateway or true", "grep",
                 "or true"),
                ("podman healthcheck run calendar or true", "podman", "or true"),
                ("podman healthcheck run calendar or :", "podman", "or :"),
                ("podman healthcheck run calendar or echo not healthy", "podman", "or echo"),
                ("podman healthcheck run calendar or exit 0", "podman", "or exit"),
                ("podman healthcheck run calendar OR TRUE", "podman", "OR TRUE"),
                ("podman healthcheck run calendar or sleep 0", "podman", "or sleep")):
            with self.subTest(check=check):
                _, feedback = refused(dict(GOOD, check=check))
                self.assertIn(f"writes `{words}`", feedback)
                self.assertIn(f"`or` is not shell syntax: `{words}` becomes arguments to "
                              f"`{command}`", feedback)
                self.assertIn("fails a working change", feedback)
                self.assertIn("use `||` only to fail (`|| exit 1`)", feedback)
                self.assertNotIn("cannot fail", feedback)

    def test_success_spelled_by_path_or_through_a_wrapper_is_refused(self):
        for check in ("podman healthcheck run calendar || /bin/true",
                      "podman healthcheck run calendar || /usr/bin/env true",
                      "podman healthcheck run calendar || env -i FOO=1 true",
                      "podman healthcheck run calendar || command true",
                      "podman healthcheck run calendar || builtin true",
                      "podman healthcheck run calendar || exit 00",
                      "podman healthcheck run calendar || sleep 0",
                      "podman healthcheck run calendar || TRUE",
                      "podman healthcheck run calendar || /usr/bin/true",
                      "podman healthcheck run calendar || :",
                      "podman healthcheck run calendar || echo down",
                      "podman healthcheck run calendar || exit 0",
                      "podman healthcheck run calendar; true"):
            with self.subTest(check=check):
                _, feedback = refused(dict(GOOD, check=check))
                self.assertIn("cannot fail", feedback)

    def test_a_check_that_only_mentions_or_still_passes(self):
        for check in ("podman logs calendar 2>&1 | grep -q 'up or true'",
                      "podman logs calendar 2>&1 | grep -c or",
                      "podman healthcheck run calendar or exit 1",
                      'grep -q "error or warning" /home/worldofgeese/openclaw-config/AGENTS.md',
                      "test -f /etc/hostname -o -f /etc/os-release",
                      "[ x = y ] || exit 1",
                      "podman exec calendar sh -c 'echo up or true'",
                      "jq -e .a or true /home/worldofgeese/openclaw-config/AGENTS.md",
                      "podman healthcheck run calendar || exit 01"):
            with self.subTest(check=check):
                code, verdict, feedback, _ = run_check({"changes": [dict(GOOD, check=check)]})
                self.assertEqual(code, classify.EX_OK, verdict["problems"])
                self.assertIsNone(feedback)

    def test_a_host_path_nothing_maps_is_refused(self):
        for check, path in (
                ("grep -c ENOENT /var/log/calendar.log", "/var/log/calendar.log"),
                ("test -s /srv/marble/state/calendar.ok", "/srv/marble/state/calendar.ok"),
                ('test "$(grep -c x /var/log/cal.log)" -eq 0', "/var/log/cal.log"),
                ("grep -q X /home/worldofgeese/openclaw-config/nope.env",
                 "/home/worldofgeese/openclaw-config/nope.env"),
                ("tail -n 50 /opt/calendar/out.log | grep -q ok", "/opt/calendar/out.log")):
            with self.subTest(check=check):
                _, feedback = refused(dict(GOOD, check=check))
                self.assertIn(f"`{path}`", feedback)
                self.assertIn("podman exec", feedback)


HOLD_LINE = ('# marble-hold: calendar.service <4 https://forgejo.example/issues/31 '
             'reason="{reason}" lift=issue created=2026-12-11 bead=home-manager-832c.27')
PENDING = {"pending_digests": [{"Unit": "calendar.service", "Policy": "registry",
                                "Image": "docker.io/example/calendar:latest",
                                "Updated": "pending"}],
           "floating": [{"unit": "calendar.service",
                         "image": "docker.io/example/calendar:latest"}]}


def hold_change(reason, title="Hold the calendar image below 4", units=("calendar.service",)):
    """A hold with every `# marble-hold:` field; only its reason varies."""
    return {"class": "hold", "title": title,
            "plan": f"add `{HOLD_LINE.format(reason=reason)}` above the Image= line. "
                    f"reason: {reason}. lift: when upstream fixes it. "
                    "issue: https://forgejo.example/issues/31",
            "files": ["openclaw.quadlets"], "units": list(units),
            "check": "podman logs --since 10m calendar | grep -c 'caldav'"}


class HoldEvidenceTest(unittest.TestCase):
    """A hold is for a break the release notes show (pass gcg-195194, bead
    home-manager-832c.27): not for a pending digest, not for a local image."""

    def test_a_hold_with_its_fields_and_no_pending_update_passes(self):
        code, verdict, _, _ = run_check({"changes": [hold_change("4.0 removes CalDAV")]})
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_a_hold_on_a_pending_digest_with_no_stated_break_is_refused(self):
        code, verdict, feedback, _ = run_check(
            {"changes": [hold_change("a new digest is pending", title="Hold pending digests")]},
            freshness=PENDING)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("pending registry digest or floating update", feedback)
        self.assertIn("`calendar.service`", feedback)

    def test_a_hold_with_a_stated_break_passes_with_a_pending_digest(self):
        code, verdict, feedback, _ = run_check(
            {"changes": [hold_change("the 4.0 release notes say it breaks CalDAV sync")]},
            freshness=PENDING)
        self.assertEqual(code, classify.EX_OK, verdict["problems"])
        self.assertIsNone(feedback)

    def test_a_hold_on_a_locally_built_image_is_refused(self):
        units = dict(UNITS, **{"gateway.service": {
            "image": "localhost/gateway:latest", "auto_update": "local", "files": []}})
        change = hold_change("the 4.0 release notes say it breaks the gateway",
                             units=("gateway.service",))
        change["plan"] = change["plan"].replace("calendar.service", "gateway.service")
        code, verdict, feedback, _ = run_check({"changes": [change]}, units=units)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("`gateway.service` runs a locally built image", feedback)

    def test_a_hold_on_an_image_freshness_marks_local_is_refused(self):
        fresh = {"failed_checks": [{"Unit": "calendar.service", "Policy": "local",
                                    "Updated": "failed"}]}
        code, _, feedback, _ = run_check(
            {"changes": [hold_change("it breaks CalDAV")]}, freshness=fresh)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("locally built image", feedback)


CHECKOUT_HOLD = ('# marble-hold: calendar.service <4 https://forgejo.example/issues/31 '
                 'reason="waiting on upstream" lift=issue created=2026-12-01 '
                 'bead=home-manager-832c.27')
HELD_CHECKOUT = {"openclaw.quadlets": CHECKOUT_HOLD + "\nImage=docker.io/example/calendar:3\n"}


def hold_on(unit, reason, prose="lift: when upstream fixes it. "
            "issue: https://forgejo.example/issues/31"):
    """A hold line for one unit, with only its reason and the plan prose chosen."""
    return (f'# marble-hold: {unit} <4 https://forgejo.example/issues/31 reason="{reason}" '
            f'lift=issue created=2026-12-11 bead=home-manager-832c.27'), prose


class HoldLiftTest(unittest.TestCase):
    """Lifting a hold is always easy: a change to a unit the checkout already
    holds is never refused by the evidence rules (review H1, L4)."""

    def lift(self, plan, units=("calendar.service",), unit_map=UNITS, freshness=PENDING):
        change = {"class": "hold", "title": "Lift the calendar hold", "plan": plan,
                  "files": ["openclaw.quadlets"], "units": list(units),
                  "check": "podman logs --since 10m calendar | grep -c 'caldav'"}
        return run_check({"changes": [change]}, units=unit_map, freshness=freshness,
                         contents=HELD_CHECKOUT)

    def test_lifting_a_hold_quoted_inline_passes_with_a_pending_digest(self):
        code, verdict, feedback, _ = self.lift(
            f"take `{CHECKOUT_HOLD}` out of openclaw.quadlets, because issue 31 is closed.")
        self.assertEqual(code, classify.EX_OK, verdict["problems"])
        self.assertIsNone(feedback)

    def test_lifting_a_hold_on_its_own_line_passes_with_a_pending_digest(self):
        code, verdict, _, _ = self.lift(
            f"take this line out of openclaw.quadlets:\n{CHECKOUT_HOLD}\nbecause issue 31 is closed.")
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_lifting_a_hold_that_names_no_line_passes(self):
        code, verdict, _, _ = self.lift("take the calendar hold line out of openclaw.quadlets.")
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_relaxing_a_hold_passes_without_a_stated_break(self):
        relaxed = CHECKOUT_HOLD.replace("<4", "<5").replace("created=2026-12-01", "created=2026-12-11")
        code, verdict, _, _ = self.lift(f"replace the hold line with `{relaxed}`.")
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_lifting_a_hold_on_a_locally_built_image_passes(self):
        units = dict(UNITS, **{"calendar.service": dict(UNITS["calendar.service"],
                                                        auto_update="local")})
        code, verdict, _, _ = self.lift(f"take `{CHECKOUT_HOLD}` out.", unit_map=units)
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_a_new_hold_beside_an_existing_one_is_still_checked(self):
        line, prose = hold_on("radicale.service", "a digest is pending")
        fresh = {"pending_digests": [{"Unit": "radicale.service", "Updated": "pending"}]}
        code, _, feedback, _ = self.lift(f"add `{line}`. {prose}", units=("radicale.service",),
                                         freshness=fresh)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("`radicale.service` has a pending registry digest", feedback)

    def test_without_a_checkout_every_held_unit_is_new(self):
        line, prose = hold_on("calendar.service", "a digest is pending")
        change = {"class": "hold", "title": "Hold", "plan": f"add `{line}`. {prose}",
                  "units": ["calendar.service"]}
        self.assertEqual(classify.new_held(change, UNITS, None), {"calendar.service"})
        problems = classify.hold_evidence_problems(1, change, UNITS, None, PENDING)
        self.assertTrue(any("pending registry digest" in p for p in problems), problems)


class HoldBreakWordsTest(unittest.TestCase):
    """A stated break is read from the hold's `reason=` first, then the plan;
    URLs and negations do not count (review M1, M2)."""

    def test_a_negated_break_or_a_break_in_a_url_is_not_a_break(self):
        for reason in ("4.0 has no breaking changes", "4.0 does not break CalDAV",
                       "the update doesn't break anything", "4.0 is not broken",
                       "notes at https://example.org/releases#breaking-changes",
                       "nothing is removed in 4.0", "4.0 never crashes"):
            with self.subTest(reason=reason):
                code, _, feedback, _ = run_check({"changes": [hold_change(reason)]},
                                                 freshness=PENDING)
                self.assertEqual(code, classify.EX_REFUSED)
                self.assertIn("states no break", feedback)

    def test_each_break_word_counts_as_a_break(self):
        for reason in ("4.0 removes CalDAV", "4.0 no longer reads the old config",
                       "CalDAV is deprecated in 4.0", "4.0 requires a migration of the store",
                       "4.0 fails to start with our config", "4.0 causes data loss on sync",
                       "4.0 corrupts the calendar store", "4.0 ships CVE-2026-12345",
                       "4.0 breaks CalDAV", "a regression in 4.0 drops events"):
            with self.subTest(reason=reason):
                code, verdict, _, _ = run_check({"changes": [hold_change(reason)]},
                                                freshness=PENDING)
                self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_a_break_in_the_reason_field_counts_without_one_in_the_prose(self):
        line, prose = hold_on("calendar.service", "4.0 removes CalDAV")
        change = dict(hold_change("x"), plan=f"add `{line}` above the Image= line. {prose}")
        code, verdict, _, _ = run_check({"changes": [change]}, freshness=PENDING)
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_one_units_break_does_not_count_for_another(self):
        cal, _ = hold_on("calendar.service", "4.0 removes CalDAV")
        rad, prose = hold_on("radicale.service", "a digest is pending")
        fresh = {"pending_digests": [{"Unit": "calendar.service"}, {"Unit": "radicale.service"}]}
        change = dict(hold_change("x", units=("calendar.service", "radicale.service")),
                      plan=f"add `{cal}` and `{rad}` above their Image= lines. {prose}")
        code, _, feedback, _ = run_check({"changes": [change]}, freshness=fresh)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("`radicale.service` has a pending", feedback)
        self.assertNotIn("`calendar.service` has a pending", feedback)


class HoldFreshnessShapesTest(unittest.TestCase):
    """Each freshness.json shape the pending rule reads (review M5)."""

    def refuses(self, fresh):
        return run_check({"changes": [hold_change("a new digest is pending")]}, freshness=fresh)

    def test_a_floating_entry_alone_with_a_lowercase_unit_is_pending(self):
        code, _, feedback, _ = self.refuses({"floating": [{"unit": "calendar.service"}]})
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("`calendar.service` has a pending", feedback)

    def test_a_pending_digest_alone_is_pending(self):
        code, _, _, _ = self.refuses({"pending_digests": [{"Unit": "calendar.service"}]})
        self.assertEqual(code, classify.EX_REFUSED)

    def test_a_hold_on_a_unit_freshness_does_not_list_passes(self):
        code, verdict, _, _ = self.refuses({"pending_digests": [{"Unit": "radicale.service"}],
                                            "floating": []})
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_a_change_that_is_not_a_hold_is_not_checked_for_pending_updates(self):
        code, verdict, _, _ = run_check({"changes": [GOOD]}, freshness=PENDING)
        self.assertEqual(code, classify.EX_OK, verdict["problems"])

    def test_an_unreadable_freshness_file_is_named_on_stderr(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "freshness").mkdir()
            (Path(d) / "freshness" / "freshness.json").write_text("{not json")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(classify.read_freshness(Path(d)), {})
            self.assertIn("no freshness data", err.getvalue())
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(classify.read_freshness(Path(d) / "absent"), {})
            self.assertIn("freshness.json", err.getvalue())

    def test_a_hold_checked_with_no_freshness_data_is_noted_in_the_verdict(self):
        code, verdict, _, out = run_check({"changes": [hold_change("x")]})
        self.assertEqual(len(verdict["notes"]), 1, verdict)
        self.assertIn("no freshness data", verdict["notes"][0])
        self.assertIn("no freshness data", out)
        code, verdict, _, _ = run_check({"changes": [GOOD]})
        self.assertEqual(verdict["notes"], [])
        code, verdict, _, _ = run_check({"changes": [hold_change("x")]}, freshness={})
        self.assertEqual(verdict["notes"], [])

    def test_an_inline_hold_line_without_its_fields_is_refused(self):
        change = dict(hold_change("x"), plan="add `# marble-hold: calendar.service <4` above "
                      "the Image= line. reason: 4.0 removes CalDAV. lift: when upstream fixes "
                      "it. issue: https://forgejo.example/issues/31")
        code, _, feedback, _ = run_check({"changes": [change]})
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("`# marble-hold: calendar.service <4` needs", feedback)


class SecretRuleTest(unittest.TestCase):
    def test_a_plaintext_secret_is_refused_and_never_echoed(self):
        marker = "s3cr3t-must-not-print"
        _, feedback = refused(dict(GOOD, plan=f"set Password={marker} in calendar.env"))
        self.assertIn("carries a value in plaintext", feedback)
        self.assertNotIn(marker, feedback)

    def test_a_secret_in_a_url_is_refused(self):
        _, feedback = refused(dict(GOOD, plan="push with https://tao:hunter2@example/push"))
        self.assertIn("a URL carries a user and a password", feedback)
        self.assertNotIn("hunter2", feedback)

    def test_a_private_key_is_refused_without_its_body(self):
        body = "MIIEpAIBAAKCAQEA-and-so-on"
        _, feedback = refused(dict(GOOD, plan=f"write -----BEGIN RSA PRIVATE KEY-----\n{body}"))
        self.assertIn("a private key is written out", feedback)
        self.assertNotIn(body, feedback)

    def test_a_reference_to_a_secret_file_passes(self):
        code, verdict, _, _ = run_check(
            {"changes": [dict(GOOD, plan="point the unit's EnvironmentFile= at "
                                          "/run/secrets/calendar_token and restart it")]})
        self.assertEqual(code, classify.EX_OK)
        self.assertTrue(verdict["ok"])


class AnswerClaimTest(unittest.TestCase):
    def test_an_answer_that_claims_a_fix_without_a_change_is_refused(self):
        code, verdict, feedback, _ = run_check(
            {"changes": [], "answer": "The binding_sha256 was updated to 95cc11fc, resolving the error."})
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("makes no change", feedback)

    def test_an_answer_that_reports_what_it_found_passes(self):
        code, verdict, _, _ = run_check(
            {"changes": [], "answer": "The checkpoint fails because the Zerobyte job changed after its "
                                      "update. Tao must approve a new binding; this pass changes nothing."})
        self.assertEqual(code, classify.EX_OK, verdict)

    def test_an_answer_with_a_change_may_say_what_it_will_fix(self):
        code, verdict, _, _ = run_check({"changes": [GOOD], "answer": "This pass has fixed the image tag."})
        self.assertEqual(code, classify.EX_OK, verdict)


class CannotRunTest(unittest.TestCase):
    """75 spends no attempt; 78 is a "cannot run" that Gas City 1.5.1 reads like 1."""

    def test_a_missing_units_map_cannot_run_and_says_so_in_a_config_verdict(self):
        code, verdict, feedback, _ = run_check({"changes": [GOOD]}, units=None)
        self.assertEqual(code, classify.EX_CONFIG)
        self.assertEqual((verdict["ok"], verdict["kind"]), (False, "config"))
        self.assertIn("units.json is missing", verdict["problems"][0])
        self.assertIn("not in your plan", feedback)

    def test_every_cannot_run_verdict_is_kind_config(self):
        for name, kwargs in (("no units.json", {"units": None}), ("empty units.json", {"units": {}}),
                             ("no images", {"units": {"a.service": {"files": []}}}),
                             ("no clone", {"repo": False}), ("no origin/main", {"origin_main": False})):
            with self.subTest(name):
                code, verdict, _, _ = run_check({"changes": [GOOD]}, **kwargs)
                self.assertEqual(code, classify.EX_CONFIG)
                self.assertEqual(verdict.get("kind"), "config")

    def test_a_refused_plan_is_not_kind_config(self):
        _, verdict, _, _ = run_check({"changes": [dict(GOOD, units=["nope.service"])]})
        self.assertNotIn("kind", verdict)

    def test_an_empty_units_map_cannot_run(self):
        code, _, _, _ = run_check({"changes": [GOOD]}, units={})
        self.assertEqual(code, classify.EX_CONFIG)

    def test_a_missing_repository_cannot_run(self):
        code, _, _, _ = run_check({"changes": [GOOD]}, repo=False)
        self.assertEqual(code, classify.EX_CONFIG)

    def test_a_missing_repository_still_leaves_a_verdict_and_feedback(self):
        # home-manager-832c.11.38 M3: an exit 78 with no verdict made plan.py
        # fail the pass as a bug; a refused verdict makes it report the reason.
        code, verdict, feedback, _ = run_check({"changes": [GOOD]}, repo=False)
        self.assertEqual(code, classify.EX_CONFIG)
        self.assertIs(verdict["ok"], False)
        self.assertIn("is not a directory", verdict["problems"][0])
        self.assertIn("is not a directory", feedback)

    def test_a_clone_without_origin_main_leaves_a_verdict(self):
        code, verdict, feedback, _ = run_check({"changes": [GOOD]}, origin_main=False)
        self.assertEqual(code, classify.EX_CONFIG)
        self.assertIs(verdict["ok"], False)
        self.assertIn("no origin/main", feedback)

    def test_a_missing_plan_is_a_refusal_not_a_crash(self):
        code, verdict, feedback, _ = run_check(ABSENT)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("classify.json is missing", feedback)

    def test_a_plan_that_is_not_json_is_a_refusal(self):
        code, _, feedback, _ = run_check("{not json")
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("classify.json is missing or not JSON", feedback)

    def test_a_plan_that_is_not_an_object_is_a_refusal(self):
        code, _, feedback, _ = run_check(["a change"])
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("not an object with a `changes` list", feedback)


class PassDirectoryTest(unittest.TestCase):
    """The check gets no step identity: it finds the pass through bd, like plan.py."""

    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("MARBLE_PASS_DIR", None)
        self.addCleanup(self.env.stop)

    def test_the_root_bead_names_the_pass_directory(self):
        root = json.dumps({"id": "ma-step1", "metadata": {"gc.root_bead_id": "ma-root1"}})
        with patch.object(classify, "PASSES", Path("/srv/marble/passes")), \
                patch.object(classify.subprocess, "run",
                             return_value=SimpleNamespace(returncode=0, stdout=root, stderr="")):
            os.environ["GC_BEAD_ID"] = "ma-step1"
            self.assertEqual(classify.resolve_pass_dir(), Path("/srv/marble/passes/ma-root1"))

    def test_bd_not_on_the_path_cannot_run(self):
        os.environ["GC_BEAD_ID"] = "ma-step1"
        with patch.object(classify.subprocess, "run", side_effect=FileNotFoundError("bd")):
            with self.assertRaises(classify.Missing):
                classify.resolve_pass_dir()

    def test_bd_failing_is_temporary(self):
        os.environ["GC_BEAD_ID"] = "ma-step1"
        with patch.object(classify.subprocess, "run",
                          return_value=SimpleNamespace(returncode=1, stdout="", stderr="no store")):
            with self.assertRaises(classify.Unreachable):
                classify.resolve_pass_dir()

    def test_no_bead_no_pass_cannot_run(self):
        with self.assertRaises(classify.Missing):
            classify.resolve_pass_dir()


class FormulaTest(unittest.TestCase):
    """The refusal is the step's native check, not a Python veto on the plan step."""

    @classmethod
    def setUpClass(cls):
        with (CITY / "formulas" / "maintenance-pass.toml").open("rb") as handle:
            cls.steps = {step["id"]: step for step in tomllib.load(handle)["steps"]}

    def test_the_classify_step_carries_the_check(self):
        check = self.steps["classify"]["check"]
        self.assertEqual(check["max_attempts"], 3)
        self.assertEqual(check["check"], {"mode": "exec", "path": "assets/checks/classify.py",
                                          "timeout": "60s"})

    def test_the_plan_step_cannot_host_a_check(self):
        # gascity formula spec v2, section 3.1: a check cannot combine with on_complete.
        self.assertIn("on_complete", self.steps["plan"])
        self.assertNotIn("check", self.steps["plan"])

    def test_the_prompt_has_the_model_run_the_check_itself_before_it_closes(self):
        prompt = " ".join(self.steps["classify"]["description"].split())
        command = ("MARBLE_PASS_DIR=/srv/marble/passes/<pass> python3 "
                   "/srv/marble/city/assets/checks/classify.py")
        self.assertIn(command, prompt)
        self.assertIn("run the check again", prompt)
        self.assertLess(prompt.index(command), prompt.index("Then close this bead with"))

    def test_the_prompt_caps_the_self_check_and_names_its_exits(self):
        spec = importlib.util.spec_from_file_location("exitcodes", CITY / "assets" / "exitcodes.py")
        codes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(codes)
        prompt = " ".join(self.steps["classify"]["description"].split())
        self.assertIn("/srv/marble/city/assets/checks/classify.py --self-check", prompt)
        self.assertNotIn("at most 3 runs in all", prompt)
        self.assertIn("Drop a change you cannot fix", prompt)
        self.assertIn("If it prints a Python traceback, stop", prompt)
        self.assertNotIn("three attempts before the pass fails", prompt)
        self.assertIn(f"If it exits {codes.EX_REFUSED}, read `classify-feedback.md`", prompt)
        self.assertIn(f"If it exits {codes.EX_TEMPFAIL} (the city or bd did not answer) or "
                      f"{codes.EX_CONFIG} (the check cannot run here", prompt)
        named = {int(n) for n in re.findall(r"\bexits (\d+)", prompt)}
        self.assertLessEqual(named, {codes.EX_OK, codes.EX_REFUSED, codes.EX_TEMPFAIL,
                                     codes.EX_CONFIG})

    def test_the_prompt_has_every_retry_read_the_feedback_first(self):
        prompt = " ".join(self.steps["classify"]["description"].split())
        self.assertIn("On every attempt after the first, read `classify-feedback.md` before "
                      "anything else, and fix each problem it lists", prompt)

    def test_the_prompt_holds_only_for_a_break(self):
        prompt = " ".join(self.steps["classify"]["description"].split())
        self.assertNotIn("prefer holds", prompt)
        self.assertIn("Hold only when the release notes show a break", prompt)
        self.assertIn("need no change and no hold", prompt)
        self.assertIn("Never hold a locally built image", prompt)

    def test_the_prompt_sends_the_model_to_the_feedback_file(self):
        prompt = " ".join(self.steps["classify"]["description"].split())
        self.assertIn("classify-feedback.md", prompt)
        self.assertIn("tests behaviour, not whether a unit is running", prompt)
        self.assertIn("A secret never appears in the plan", prompt)


if __name__ == "__main__":
    unittest.main()


class TestLocalAutoUpdateClassifyGuard(unittest.TestCase):
    def test_rejects_autoupdate_registry_on_localhost_image(self):
        units = {"marble.service": {"image": "localhost/marble:edge-20261209", "auto_update": None}}
        change = {
            "class": "config",
            "title": "Make marble.service float via AutoUpdate registry",
            "plan": "Add AutoUpdate=registry to marble.service in openclaw.quadlets",
            "files": ["openclaw.quadlets"],
            "units": ["marble.service"],
            "check": "podman healthcheck run marble",
        }
        problems = classify.change_problems("c1", change, units, repo=Path("."))
        self.assertTrue(any("AutoUpdate=registry" in p and "localhost/marble" in p for p in problems), problems)


class TombstoneRuleTest(unittest.TestCase):
    """A change a pass undid is not planned again under a reworded title (bead
    home-manager-832c.17: gcg-182551 re-planned gcg-174659's undone seekarr
    health check as "... service" instead of "... container")."""

    REVERT = "91f19450fed809472e1714ee336cdb8e6b107229"

    def tomb(self, **over):
        row = {"attempts": 1, "change": "c1", "files": ["openclaw.quadlets"],
               "units": ["calendar.service"], "pass": "gcg-174659",
               "title": "Add health check to calendar container",
               "fingerprint": "add health check to calendar container|openclaw.quadlets|calendar.service",
               "reason": "settle check failed; reverted in 91f19450f", "revert_sha": self.REVERT,
               "recorded_at": "2026-12-10T22:37:17Z", "expires_at": "2099-12-24T22:37:17Z"}
        row.update(over)
        return row

    def check(self, change, *rows):
        with tempfile.TemporaryDirectory() as d:
            ledger = Path(d) / "tombstones.json"
            ledger.write_text(json.dumps(list(rows)))
            return run_check({"changes": [change]}, extra_env={"MARBLE_TOMBSTONES": str(ledger)})

    def change(self, **over):
        row = {"class": "config", "title": "Add health check to calendar service",
               "plan": "Add HealthCmd to calendar in openclaw.quadlets",
               "files": ["openclaw.quadlets"], "units": ["calendar.service"],
               "check": "podman healthcheck run calendar"}
        row.update(over)
        return row

    def test_reworded_repeat_is_refused(self):
        code, verdict, feedback, _ = self.check(self.change(), self.tomb())
        self.assertEqual(code, classify.EX_REFUSED)
        problem = " ".join(verdict["problems"])
        self.assertIn("undid it on 2026-12-10", problem)
        self.assertIn("91f19450f", problem)
        self.assertIn("comes back only once", feedback)

    def test_one_retry_that_names_the_revert_passes(self):
        change = self.change(plan="Revert 91f1945 used curl, which the image lacks; use python urllib")
        code, verdict, _, _ = self.check(change, self.tomb())
        self.assertEqual(code, classify.EX_OK, verdict)

    def test_second_failure_refuses_even_a_named_retry(self):
        change = self.change(plan="Revert 91f1945 used curl; use python urllib")
        code, verdict, _, _ = self.check(change, self.tomb(attempts=2))
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("failed 2 times", " ".join(verdict["problems"]))

    def test_other_unit_or_expired_tombstone_passes(self):
        other = self.change(title="Add health check to radicale container", units=["radicale.service"],
                            check="podman healthcheck run radicale")
        self.assertEqual(self.check(other, self.tomb())[0], classify.EX_OK)
        expired = self.tomb(expires_at="2000-01-01T00:00:00Z")
        self.assertEqual(self.check(self.change(), expired)[0], classify.EX_OK)

    def test_a_different_fix_to_the_same_feature_passes(self):
        for title in ("Raise calendar health check timeout", "Remove calendar health check"):
            change = self.change(title=title, plan="change the timeout")
            self.assertEqual(self.check(change, self.tomb())[0], classify.EX_OK, title)

    def test_without_a_revert_sha_the_plan_names_the_pass(self):
        tomb = self.tomb(revert_sha="")
        code, verdict, _, _ = self.check(self.change(), tomb)
        self.assertEqual(code, classify.EX_REFUSED)
        self.assertIn("name `gcg-174659`", " ".join(verdict["problems"]))
        retry = self.change(plan="gcg-174659 used curl, which the image lacks; use python urllib")
        self.assertEqual(self.check(retry, tomb)[0], classify.EX_OK)

    def test_unrelated_change_to_the_same_unit_passes(self):
        change = self.change(title="Float the calendar image", plan="use the latest tag",
                             check="podman healthcheck run calendar")
        self.assertEqual(self.check(change, self.tomb())[0], classify.EX_OK)
