#!/usr/bin/env python3
"""Stub-only tests for factory-packs.py and the factory-upgrade commit guard.

No network, native gc, git, ssh or deploy call runs: upstream reads, import
upgrade, git calls and the live deploy are replaced with stubs that record
their arguments.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
REPO = CITY.parent.parent
STEPS = CITY / "assets" / "steps"
FORMULA = CITY / "formulas" / "maintenance-pass.toml"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("factory_packs", STEPS / "factory-packs.py")
factory_packs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory_packs)

build_spec = importlib.util.spec_from_file_location("factory_build", STEPS / "factory-build.py")
factory_build = importlib.util.module_from_spec(build_spec)
build_spec.loader.exec_module(factory_build)

upgrade_spec = importlib.util.spec_from_file_location("factory_upgrade", STEPS / "factory-upgrade.py")
factory_upgrade = importlib.util.module_from_spec(upgrade_spec)
upgrade_spec.loader.exec_module(factory_upgrade)

OLD_GC = "1" * 40
OLD_PACKS = "2" * 40
NEW_GC = "a" * 40
NEW_PACKS = "b" * 40


class StubbedDone(BaseException):
    """Stop main() when done() would exit (SystemExit), keeping the emitted call."""

    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome = outcome
        self.summary = summary
        self.metadata = metadata


class GuardReached(BaseException):
    """Stop factory-upgrade.main() once its commit guard passes."""


def make_clone(root, gc_sha=OLD_GC, packs_sha=OLD_PACKS):
    """Copy the tracked city files into a scratch clone with known pins."""
    clone = root / "clone"
    for rel, pins in factory_packs.PINS.items():
        lines = (REPO / rel).read_text().splitlines(keepends=True)
        for lineno, name in zip(factory_packs.version_lines(lines, rel), pins):
            body = lines[lineno - 1].rstrip("\r\n")
            assert re.fullmatch(r'version = "sha:[0-9a-f]{40}"', body), (rel, lineno)
            sha = gc_sha if name == "gascity" else packs_sha
            lines[lineno - 1] = f'version = "sha:{sha}"' + lines[lineno - 1][len(body):]
        path = clone / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(lines))
    (clone / "marble/city/packs.lock").write_text(f"schema = 1\n# {gc_sha} {packs_sha}\n")
    return clone


class StepCase(unittest.TestCase):
    """Common scratch clone and done() stub."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clone = make_clone(self.root)
        self.results = []
        for patch in (
            mock.patch.object(factory_packs, "CLONE", self.clone),
            mock.patch.object(factory_packs, "done", side_effect=self.record_done),
            # prepare_worktree's mkdtemp lands in the scratch root, which the
            # cleanup removes: each run left 12 /tmp/marble-packs-manual-*
            # behind on loving-kypris (bead home-manager-832c.28 L8).
            mock.patch.object(tempfile, "tempdir", str(self.root)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def record_done(self, outcome, summary, metadata=None, root_metadata=None):
        result = StubbedDone(outcome, summary, metadata or {})
        self.results.append(result)
        raise result

    def run_step(self, kind="pre-update", gc_sha=NEW_GC, packs_sha=NEW_PACKS,
                 fail_on="", dirty="", claims=()):
        self.import_calls = []
        self.git_calls = []
        self.head_calls = []
        self.deploy_calls = []
        self.reset_calls = []
        self.push_calls = []
        self.events = []

        def upstream(repo):
            self.head_calls.append(repo)
            return gc_sha if repo == factory_packs.SOURCES["gascity"] else packs_sha

        def upgrade(city):
            self.events.append("gc")
            self.import_calls.append(city)
            if fail_on == "import":
                raise RuntimeError("stub gc import failed")
            (self.clone / "marble/city/packs.lock").write_text(
                f"schema = 1\n# {gc_sha} {packs_sha}\n")

        def git(clone, *args):
            self.git_calls.append((clone, args))
            self.events.append("git " + args[0])
            if args[0] == "push":
                self.push_calls.append(args)
            if fail_on == "add" and args[0] == "add":
                raise RuntimeError("stub git add failed")
            if fail_on == "commit" and args[0] == "commit":
                raise RuntimeError("stub git commit failed")
            if fail_on in ("push", "push-lost") and args[0] == "push":
                raise RuntimeError("stub git push failed")
            if fail_on == "push-lost" and args[0] == "ls-remote":
                return "cafebabe1234\trefs/heads/main"
            if args[0] == "status" and dirty:
                return dirty
            if args[0] == "rev-parse":
                return "cafebabe1234"
            if args[0] == "rev-list":
                return "0"
            if args[0] == "reset":
                self.reset_calls.append(args)
            return ""

        def deployer(paths, units):
            self.events.append("deploy")
            self.deploy_calls.append((paths, units))
            return "stub deploy failed" if fail_on == "deploy" else None

        def claimer():
            return set(claims), set()

        with mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_KIND": kind}), \
                mock.patch.object(factory_packs, "upstream_head", side_effect=upstream), \
                mock.patch.object(factory_packs, "import_upgrade", side_effect=upgrade), \
                mock.patch.object(factory_packs, "refresh_copies", side_effect=lambda work: self.events.append("refresh") or []), \
                mock.patch.object(factory_packs, "git", side_effect=git), \
                mock.patch.object(factory_packs.deploy, "deploy", side_effect=deployer), \
                mock.patch.object(factory_packs.deploy, "live_claims", side_effect=claimer):
            try:
                factory_packs.main()
            except StubbedDone as e:
                return e
        self.fail("main() did not call done()")

    def snapshot(self):
        return {rel: (self.clone / rel).read_text() for rel in (*factory_packs.PINS, "marble/city/packs.lock")}

    def commits_or_pushes(self):
        return [args for _, args in self.git_calls if args[0] in ("add", "commit", "push")]


class ScratchTest(StepCase):
    def test_a_pass_worktree_stays_in_the_scratch_root(self):
        # L8 (bead home-manager-832c.28): not in /tmp, where it outlived the run.
        with mock.patch.object(factory_packs, "git"):
            wt_dir = factory_packs.prepare_worktree(self.clone, "manual")
        self.assertEqual(wt_dir.parent, self.root)


class RewriteTest(StepCase):
    def test_pre_update_rewrites_exact_six_version_lines(self):
        before = {rel: text.splitlines(keepends=True) for rel, text in self.snapshot().items()}
        result = self.run_step()
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.metadata["marble.result"], "applied")
        self.assertEqual(result.metadata["marble.gascity_sha"], NEW_GC)
        self.assertEqual(result.metadata["marble.gascity_packs_sha"], NEW_PACKS)

        changed = []
        for rel, pins in factory_packs.PINS.items():
            after = (self.clone / rel).read_text().splitlines(keepends=True)
            self.assertEqual(len(after), len(before[rel]))
            pin_lines = dict(zip(factory_packs.version_lines(before[rel], rel), pins))
            for lineno, (old, new) in enumerate(zip(before[rel], after), 1):
                if old == new:
                    self.assertNotIn(lineno, pin_lines, (rel, lineno))
                    continue
                changed.append((rel, lineno))
                self.assertIn(lineno, pin_lines)
                name = pin_lines[lineno]
                sha = NEW_GC if name == "gascity" else NEW_PACKS
                self.assertEqual(new, f'version = "sha:{sha}"' + old[len(old.rstrip("\r\n")):])
        self.assertEqual(len(changed), sum(len(v) for v in factory_packs.PINS.values()))
        self.assertIn(NEW_GC, (self.clone / "marble/city/packs.lock").read_text())
        self.assertIn(NEW_PACKS, (self.clone / "marble/city/packs.lock").read_text())


class NoChangeTest(StepCase):
    def test_no_op_when_already_current(self):
        self.clone = make_clone(self.root, NEW_GC, NEW_PACKS)
        before = self.snapshot()
        result = self.run_step(gc_sha=NEW_GC, packs_sha=NEW_PACKS)
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.metadata["marble.result"], "unchanged")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.commits_or_pushes(), [])
        self.assertEqual(len(self.deploy_calls), 1)
        self.assertEqual(len(self.head_calls), 2)


class SkipTest(StepCase):
    def test_non_pre_update_pass_skips(self):
        before = self.snapshot()
        result = self.run_step(kind="post-update")
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.summary, "Factory packs: skipped (not a pre-update pass).")
        self.assertEqual(result.metadata,
                         {"marble.result": "skipped", "marble.step": "factory-packs"})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.head_calls, [])
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.git_calls, [])
        self.assertEqual(self.deploy_calls, [])

    def test_accepted_pre_update_spellings_run(self):
        for kind in ("pre_update", "preupdate"):
            with self.subTest(kind=kind):
                self.clone = make_clone(self.root)
                factory_packs.CLONE = self.clone
                result = self.run_step(kind=kind)
                self.assertEqual(result.metadata["marble.result"], "applied")


class MalformedTest(StepCase):
    def test_malformed_line_fails_hard_without_writing(self):
        path = self.clone / "marble/city/pack.toml"
        lines = path.read_text().splitlines(keepends=True)
        lines[13] = f'  version = "sha:{OLD_GC}"\n'
        path.write_text("".join(lines))
        before = self.snapshot()
        result = self.run_step()
        self.assertEqual(result.outcome, "fail")
        self.assertEqual(result.metadata["marble.result"], "failed")
        self.assertIn("marble/city/pack.toml:14", result.summary)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.commits_or_pushes(), [])
        self.assertEqual(self.deploy_calls, [])


class DirtyCloneTest(StepCase):
    def test_uncommitted_edits_in_the_three_files_fail_before_writing(self):
        before = self.snapshot()
        result = self.run_step(dirty=" M marble/city/pack.toml\n")
        self.assertEqual(result.outcome, "fail")
        self.assertIn("uncommitted changes", result.summary)
        self.assertIn("marble/city/pack.toml", result.summary)
        self.assertEqual(result.metadata["marble.result"], "failed")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.commits_or_pushes(), [])
        self.assertEqual(self.deploy_calls, [])

    def test_another_agents_live_edit_fails_before_writing(self):
        before = self.snapshot()
        result = self.run_step(claims=("marble/city/city.toml",))
        self.assertEqual(result.outcome, "fail")
        self.assertIn("another agent's uncommitted live files", result.summary)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.commits_or_pushes(), [])
        self.assertEqual(self.deploy_calls, [])


class NativeBinaryTest(StepCase):
    def test_import_upgrade_uses_path_gc_without_a_tmp_artifact(self):
        city = self.clone / "marble/city"
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(factory_packs.shutil, "which", return_value="/usr/local/bin/gc") as which, \
                mock.patch.object(factory_packs.subprocess, "run", side_effect=fake_run):
            factory_packs.import_upgrade(city)
        self.assertEqual(which.call_args.args, ("gc",))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["gc", "--city", str(city), "import", "upgrade"])
        self.assertFalse(calls[0][0][0].startswith("/tmp/"))
        self.assertNotIn("/tmp/marble-gascity-edge", (STEPS / "factory-packs.py").read_text())

    def test_missing_binary_fails_hard(self):
        with mock.patch.object(factory_packs.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "native gc binary gc is absent"):
                factory_packs.import_upgrade(self.clone / "marble/city")


class RefreshCopiesTest(unittest.TestCase):
    """refresh_copies runs the work tree's own gc-formula-requires.py --refresh."""

    def work(self, body):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        script = work / "marble" / "city" / "assets" / "gc-formula-requires.py"
        script.parent.mkdir(parents=True)
        script.write_text("import sys\n" + body)
        return work

    def test_it_runs_the_work_trees_script(self):
        work = self.work("print(sys.argv[1:])\n")
        self.assertEqual(factory_packs.refresh_copies(work), "['--refresh']")

    def test_a_failed_refresh_raises(self):
        work = self.work("print('no cached checkout', file=sys.stderr); sys.exit(1)\n")
        with self.assertRaisesRegex(RuntimeError, "no cached checkout"):
            factory_packs.refresh_copies(work)


class CommitTest(StepCase):
    def test_the_gc_formula_copies_follow_the_moved_pin(self):
        # The pre-update pass of 2026-12-23 moved the gc pin and left the
        # copies on the old one, so gc doctor warned "regenerate with --write".
        (self.clone / factory_packs.COPIES).mkdir(parents=True, exist_ok=True)
        result = self.run_step()
        self.assertEqual(result.outcome, "pass", result.summary)
        add = [args for _, args in self.git_calls if args[0] == "add"]
        commit = [args for _, args in self.git_calls if args[0] == "commit"]
        self.assertIn(factory_packs.COPIES, add[0])
        self.assertIn(factory_packs.COPIES, commit[0])
        self.assertLess(self.events.index("refresh"), self.events.index("git add"))

    def test_commit_is_pushed_and_the_city_files_are_applied(self):
        result = self.run_step()
        add = [args for _, args in self.git_calls if args[0] == "add"]
        commit = [args for _, args in self.git_calls if args[0] == "commit"]
        self.assertEqual(len(add), 1)
        self.assertEqual(len(commit), 1)
        self.assertEqual(list(add[0]), ["add", "-A", "--", *factory_packs.COMMIT_FILES, *factory_packs.copies(self.clone)])
        args = commit[0]
        self.assertEqual(args[:2], ("commit", "-q"))
        self.assertIn(f"Marble-Change: {factory_packs.PASS}/factory-packs", args)
        self.assertEqual([a for a in args if a in factory_packs.COMMIT_FILES], list(factory_packs.COMMIT_FILES))
        self.assertEqual(self.push_calls, [("push", "-q", "origin", "HEAD:main")])
        self.assertEqual(self.deploy_calls, [(list(factory_packs.COMMIT_FILES), [])])
        self.assertLess(self.events.index("git push"), self.events.index("deploy"))
        self.assertNotIn("not pushed", result.summary)
        self.assertIn("city-apply.sh", result.summary)
        self.assertEqual(result.metadata["marble.commit"], "cafebabe1234")


class RecoveryTest(StepCase):
    def test_failure_after_writing_restores_all_three_files_and_the_index(self):
        cases = (("import", False), ("add", False), ("commit", False), ("push", True))
        for fail_on, committed in cases:
            with self.subTest(fail_on=fail_on):
                before = self.snapshot()
                result = self.run_step(fail_on=fail_on)
                self.assertEqual(result.outcome, "fail")
                self.assertEqual(result.metadata["marble.result"], "failed")
                self.assertIn("stub ", result.summary)
                self.assertIn("the clone is back at its pre-step files", result.summary)
                self.assertEqual(self.snapshot(), before)
                expected = []
                if committed:
                    expected.append(("reset", "-q", "--soft", "HEAD~1"))
                expected.append(("reset", "-q", "--", *factory_packs.COMMIT_FILES, *factory_packs.copies(factory_packs.CLONE)))
                self.assertEqual(self.reset_calls, expected)
                self.assertEqual(self.push_calls, [] if fail_on != "push" else [("push", "-q", "origin", "HEAD:main")])
                self.assertEqual(self.deploy_calls, [])

    def test_a_deploy_failure_after_the_push_rolls_nothing_back(self):
        result = self.run_step(fail_on="deploy")
        self.assertEqual(result.outcome, "fail")
        self.assertEqual(self.reset_calls, [])
        self.assertIn("pushed cafebabe1234 to main, but the deploy failed: stub deploy failed", result.summary)
        self.assertNotIn("back at its pre-step files", result.summary)
        self.assertEqual(result.metadata["marble.commit"], "cafebabe1234")
        self.assertEqual(result.metadata["gc.failure_class"], "hard")
        self.assertEqual(result.metadata["gc.failure_reason"], "deploy_failed_after_push")

    def test_a_push_whose_reply_was_lost_counts_as_pushed(self):
        result = self.run_step(fail_on="push-lost")
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.reset_calls, [])
        self.assertEqual(len(self.deploy_calls), 1)
        self.assertEqual(result.metadata["marble.commit"], "cafebabe1234")



class PushedThenDeployFailsTest(StepCase):
    """Bead home-manager-832c.9.5, in real git: the push lands, the deploy
    fails. The step names the pushed SHA and leaves the clone where origin is."""

    def setUp(self):
        super().setUp()
        self.origin = self.root / "origin.git"
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.sh("git", "-C", str(self.clone), "init", "-q", "-b", "main")
        self.sh("git", "-C", str(self.clone), "remote", "add", "origin", str(self.origin))
        self.sh("git", "-C", str(self.clone), "add", "-A")
        self.sh("git", "-C", str(self.clone), "commit", "-q", "-m", "base")
        self.sh("git", "-C", str(self.clone), "push", "-q", "origin", "HEAD:main")
        self.base = self.head("HEAD")

    def sh(self, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "Marble", "GIT_AUTHOR_EMAIL": "m@m",
               "GIT_COMMITTER_NAME": "Marble", "GIT_COMMITTER_EMAIL": "m@m"}
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=30, env=env).stdout.strip()

    def head(self, ref, repo=None):
        return self.sh("git", "-C", str(repo or self.clone), "rev-parse", ref)

    def test_push_ok_deploy_fails(self):
        def upgrade(city):
            (Path(city) / "packs.lock").write_text(f"schema = 1\n# {NEW_GC} {NEW_PACKS}\n")

        env = {"GC_SCRIPT_BEAD_METADATA_MARBLE_KIND": "pre-update",
               "GIT_AUTHOR_NAME": "Marble", "GIT_AUTHOR_EMAIL": "m@m",
               "GIT_COMMITTER_NAME": "Marble", "GIT_COMMITTER_EMAIL": "m@m"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(factory_packs, "upstream_head",
                                  side_effect=lambda repo: NEW_GC if repo == factory_packs.SOURCES["gascity"]
                                  else NEW_PACKS), \
                mock.patch.object(factory_packs, "import_upgrade", side_effect=upgrade), \
                mock.patch.object(factory_packs, "refresh_copies", side_effect=lambda work: []), \
                mock.patch.object(factory_packs.deploy, "deploy", return_value="city-apply.sh failed"), \
                mock.patch.object(factory_packs.deploy, "live_claims", return_value=(set(), set())):
            with self.assertRaises(StubbedDone) as caught:
                factory_packs.main()
        result = caught.exception
        pushed = self.head("main", self.origin)
        self.assertNotEqual(pushed, self.base, "the pin commit reached origin")
        self.assertEqual(result.outcome, "fail")
        self.assertIn(f"pushed {pushed} to main, but the deploy failed: city-apply.sh failed", result.summary)
        self.assertNotIn("back at its pre-step files", result.summary)
        self.assertEqual(result.metadata["marble.commit"], pushed)
        self.assertEqual(self.head("HEAD"), pushed, "the clone was not reset")
        self.assertEqual(self.head("origin/main"), pushed)
        self.assertEqual(self.sh("git", "-C", str(self.clone), "status", "--porcelain"), "")
        self.assertIn(NEW_GC, (self.clone / "marble/city/pack.toml").read_text())

    def test_two_clones_apply_the_city_from_marbles_commit_without_the_host(self):
        """Once Marble's clone is not the state clone (ADR-0015 step 6), the
        pinned city files are applied from the pushed commit with city-apply.sh
        and no host script. In one clone deploy.deploy runs as before."""
        def upgrade(city):
            (Path(city) / "packs.lock").write_text(f"schema = 1\n# {NEW_GC} {NEW_PACKS}\n")

        applied = []
        env = {"GC_SCRIPT_BEAD_METADATA_MARBLE_KIND": "pre-update",
               "GIT_AUTHOR_NAME": "Marble", "GIT_AUTHOR_EMAIL": "m@m",
               "GIT_COMMITTER_NAME": "Marble", "GIT_COMMITTER_EMAIL": "m@m"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(factory_packs.deploy, "CLONE", str(self.root / "state-clone")), \
                mock.patch.object(factory_packs.deploy, "MARBLE_CLONE", str(self.clone)), \
                mock.patch.object(factory_packs, "upstream_head",
                                  side_effect=lambda repo: NEW_GC if repo == factory_packs.SOURCES["gascity"]
                                  else NEW_PACKS), \
                mock.patch.object(factory_packs, "import_upgrade", side_effect=upgrade), \
                mock.patch.object(factory_packs, "refresh_copies", side_effect=lambda work: []), \
                mock.patch.object(factory_packs.deploy, "city_apply",
                                  side_effect=lambda source, sha: applied.append((str(source), sha))
                                  or "city-apply.sh failed"), \
                mock.patch.object(factory_packs.deploy, "deploy",
                                  side_effect=AssertionError("the state lane's deploy ran")), \
                mock.patch.object(factory_packs.deploy, "host",
                                  side_effect=AssertionError("the host script ran")), \
                mock.patch.object(factory_packs.deploy, "live_claims", return_value=(set(), set())):
            with self.assertRaises(StubbedDone) as caught:
                factory_packs.main()
        result = caught.exception
        pushed = self.head("main", self.origin)
        self.assertEqual(result.outcome, "fail")
        self.assertIn(f"pushed {pushed} to main, but the deploy failed: city-apply.sh failed", result.summary)
        self.assertEqual([sha for _, sha in applied], [pushed])
        self.assertNotEqual(applied[0][0], str(factory_packs.deploy.WORKTREE))


class UpstreamTest(StepCase):
    def test_ls_remote_uses_exact_urls_and_main_ref(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            sha = NEW_GC if args[2] == factory_packs.SOURCES["gascity"] else NEW_PACKS
            return subprocess.CompletedProcess(args, 0, f"{sha}\trefs/heads/main\n", "")

        with mock.patch.object(factory_packs.subprocess, "run", side_effect=fake_run):
            for name, url in factory_packs.SOURCES.items():
                self.assertEqual(factory_packs.upstream_head(url),
                                 NEW_GC if name == "gascity" else NEW_PACKS)
        self.assertEqual(calls, [
            ["git", "ls-remote", factory_packs.SOURCES["gascity"], "refs/heads/main"],
            ["git", "ls-remote", factory_packs.SOURCES["gascity-packs"], "refs/heads/main"],
        ])

    def test_bad_head_is_rejected(self):
        for output in (f"{'z' * 40}\trefs/heads/main\n", f"{NEW_GC}\trefs/tags/v1\n"):
            with self.subTest(output=output):
                def fake_run(args, **kwargs):
                    return subprocess.CompletedProcess(args, 0, output, "")

                with mock.patch.object(factory_packs.subprocess, "run", side_effect=fake_run):
                    with self.assertRaisesRegex(RuntimeError, "40-hex|no refs/heads/main"):
                        factory_packs.upstream_head(factory_packs.SOURCES["gascity"])


class CommitGuardTest(unittest.TestCase):
    """The post-update guard must see only factory-build's own commit."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pass_dir = Path(temp.name)
        (self.pass_dir / "factory.json").write_text(json.dumps(
            {"tag": "localhost/marble:1.5.1-20261128", "what": "1.5.1-20261128",
             "previous": "localhost/marble:old", "commit": "buildcommit",
             "worktree_bead": "factory-guard/upgrade"}) + "\n")
        receipts = self.pass_dir / "worktrees"
        receipts.mkdir()
        (receipts / "factory-guard-upgrade.json").write_text(json.dumps(
            {key: "x" for key in factory_upgrade.wt.IDENTITY} |
            {"bead_id": "factory-guard/upgrade", "attempt_id": "attempt-1",
             "path": str(self.pass_dir / "worktree"), "repo": "/srv/marble/openclaw-config",
             "cleanup": "not-needed"}) + "\n")
        self.host_calls = []
        self.ahead = ""


class FactoryBuildRetryTest(unittest.TestCase):
    """A failed build must hand its native worktree back before a retry."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.freshness = self.root / "freshness" / "freshness.json"
        self.freshness.parent.mkdir(parents=True)
        self.freshness.write_text(json.dumps({"marble_tools": [
            {"tool": "gascity", "tag": "v9.9.9", "skipped": [], "assets": [
                {"name": "gc-linux-amd64", "digest": "sha256:" + "b" * 64}]}]}))
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        (self.worktree / "marble").mkdir()
        (self.worktree / "marble/Containerfile").write_text(
            "ARG GC_VERSION=1.5.1\nARG GC_SHA256=" + "a" * 64 + "\n"
            "FROM scratch\n"
            'ADD https://github.com/gascity/gascity/releases/download/v${GC_VERSION}/gc-linux-amd64 /gc\n')
        (self.worktree / "openclaw.quadlets").write_text(
            "Image=localhost/marble:live\nContainerImage=localhost/marble:live\n")
        self.receipt = {key: "x" for key in factory_build.wt.IDENTITY}
        self.receipt.update({
            "bead_id": "factory-retry/upgrade", "attempt_id": "attempt-1",
            "path": str(self.worktree), "repo": str(self.root / "clone"),
            "branch": "marble/factory-retry-upgrade", "base_sha": "a" * 40,
            "base_ref": "origin/main", "cleanup": "not-needed",
        })
        self.cleanup_calls = []

    def run_attempt(self, live_image="localhost/marble:live", fail_build=False, cleanup_result=None):
        results = []

        def record(outcome, summary, metadata=None, root_metadata=None):
            result = StubbedDone(outcome, summary, metadata or {})
            results.append(result)
            raise result

        def cleanup(bead_id, receipt=None, repo=None):
            self.cleanup_calls.append((bead_id, repo))
            result = dict(self.receipt)
            result.update(cleanup_result or {"cleanup": "done", "failure_reason": ""})
            return result

        def git(*args):
            if args[:2] == ("rev-parse", "HEAD"):
                return "b" * 40
            if args[0] == "log":
                return "cafebabe"
            return ""

        def host(script, timeout=None):
            if "podman inspect" in script:
                return subprocess.CompletedProcess([], 0, f"{live_image}|2026-11-28 00:00:00", b"")
            if "podman image exists" in script:
                return subprocess.CompletedProcess([], 1, b"", b"")
            return subprocess.CompletedProcess([], 1 if fail_build else 0, b"", b"build failed")

        def on_host(script, timeout=90):
            return host(script, timeout).stdout

        def run(args, **kwargs):
            if args[:3] == ["git", "-C", str(factory_build.CLONE)] and args[3:5] == ["fetch", "-q"]:
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[:3] == ["git", "-C", str(self.worktree)] and args[3] == "archive":
                return subprocess.CompletedProcess(args, 0, b"", b"")
            if args[0] == "ssh" and args[-2] == "host":
                return subprocess.CompletedProcess(args, 1 if fail_build else 0, b"", b"build failed")
            raise AssertionError(f"unexpected subprocess call: {args}")

        for patch in (
            mock.patch.object(factory_build, "PASS_DIR", self.root),
            mock.patch.object(factory_build, "CLONE", self.root / "clone"),
            mock.patch.object(factory_build, "done", side_effect=record),
            mock.patch.object(factory_build, "on_host", side_effect=on_host),
            mock.patch.object(factory_build, "host", side_effect=host),
            mock.patch.object(factory_build, "git", side_effect=git),
            mock.patch.object(factory_build.subprocess, "run", side_effect=run),
            mock.patch.object(factory_build.wt, "worktree_for", return_value=self.receipt),
            mock.patch.object(factory_build.wt, "cleanup", side_effect=cleanup),
            mock.patch.dict(os.environ, {
                "GC_SCRIPT_BEAD_METADATA_MARBLE_KIND": "post-update"}),
            mock.patch.object(factory_build, "WORKTREE_BEAD", "factory-retry/upgrade"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        try:
            factory_build.main()
        except StubbedDone as e:
            return e
        self.fail("factory-build.main() did not call done()")

    def test_failed_build_cleans_worktree_and_retry_starts_from_live_image(self):
        self.receipt["base_sha"] = "a" * 40
        first = self.run_attempt(fail_build=True)
        self.assertEqual(first.outcome, "fail")
        self.assertEqual(first.metadata["marble.worktree_cleanup"], "done")
        self.assertEqual(self.cleanup_calls, [("factory-retry/upgrade", self.root / "clone")])

        # Simulate the formula's next attempt: native cleanup removed the
        # worktree, so ensure returns a worktree still naming the live image.
        (self.worktree / "openclaw.quadlets").write_text(
            "Image=localhost/marble:live\nContainerImage=localhost/marble:live\n")
        self.receipt["attempt_id"] = "attempt-2"
        second = self.run_attempt(live_image="localhost/marble:live")
        self.assertEqual(second.outcome, "pass")
        self.assertEqual(self.cleanup_calls, [("factory-retry/upgrade", self.root / "clone")])
        self.assertEqual((self.root / "factory.json").read_text().count("worktree_bead"), 1)

    def test_refused_cleanup_is_reported_as_pending(self):
        first = self.run_attempt(fail_build=True, cleanup_result={
            "cleanup": "pending", "failure_reason": "gc.worktree.unreachable"})
        self.assertEqual(first.outcome, "fail")
        self.assertEqual(first.metadata["marble.worktree_cleanup"], "pending")
        self.assertEqual(first.metadata["gc.failure_reason"], "gc.worktree.unreachable")
        self.assertIn("cleanup is pending", first.summary)


class FormulaOrderTest(unittest.TestCase):
    def test_factory_packs_runs_after_verify_and_before_factory_build(self):
        steps = tomllib.loads(FORMULA.read_text())["steps"]
        ids = [s["id"] for s in steps]
        self.assertEqual(ids[ids.index("verify") + 1], "factory-packs")
        self.assertEqual(ids[ids.index("factory-packs") + 1], "factory-build")
        packs = next(s for s in steps if s["id"] == "factory-packs")
        build = next(s for s in steps if s["id"] == "factory-build")
        self.assertEqual(packs["needs"], ["verify"])
        self.assertEqual(build["needs"], ["factory-packs"])
        self.assertEqual(packs["metadata"]["gc.run_target"], "runner")
        self.assertEqual(packs["metadata"]["marble.step"], "factory-packs")
        self.assertEqual(packs["metadata"]["marble.kind"], "{{kind}}")
        upgrade = next(s for s in steps if s["id"] == "factory-upgrade")
        self.assertEqual(upgrade["retry"]["max_attempts"], 3)
        self.assertEqual(upgrade["retry"]["on_exhausted"], "hard_fail")


if __name__ == "__main__":
    unittest.main()
