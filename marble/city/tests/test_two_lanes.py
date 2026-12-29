#!/usr/bin/env python3
"""Two lanes, dark launch (ADR-0015 step 5).

A path under marble/ is the Marble lane, every other path the state lane. These
tests run the push and the deploy with real git: each lane gets a clone of its
own bare "remote", so the split path is proven before step 6 makes it real,
and both lanes also point at one repository, as they do today. The host, the
claims, the backup gate and city-apply.sh are replaced.
"""
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("deploy_two_lanes", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
REAL_DEPLOY = deploy.deploy  # LanesTest replaces deploy.deploy

TWO = {"change_id": "c1", "class": "factory", "title": "Two lanes", "issue": "",
       "files": "marble/city/assets/x.py,openclaw.quadlets", "units": "radicale.service",
       "plan": "p", "check": "true"}
GIT_ENV = {"GIT_AUTHOR_NAME": "Marble", "GIT_AUTHOR_EMAIL": "marble@example.invalid",
           "GIT_COMMITTER_NAME": "Marble", "GIT_COMMITTER_EMAIL": "marble@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class Done(Exception):
    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome, self.summary, self.metadata = outcome, summary, metadata or {}


def fake_done(outcome, summary, metadata=None, root_metadata=None, transient=None, reason=None):
    raise Done(outcome, summary, metadata)


def run(*args, cwd=None):
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=60,
                          env={**os.environ, **GIT_ENV})
    if proc.returncode != 0:
        raise AssertionError(f"{' '.join(args)}: {proc.stderr}")
    return proc.stdout.strip()


def make_remote(root, name, files):
    """A bare remote with one commit holding files, and a clone of it."""
    bare, clone = root / f"{name}.git", root / name
    run("git", "init", "-q", "--bare", "-b", "main", str(bare))
    run("git", "clone", "-q", str(bare), str(clone))
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
    run("git", "-C", str(clone), "add", "-A")
    run("git", "-C", str(clone), "commit", "-q", "-m", "base")
    run("git", "-C", str(clone), "push", "-q", "origin", "HEAD:main")
    return bare, clone


def worktree(clone, path, branch):
    run("git", "-C", str(clone), "worktree", "add", "-q", "-b", branch, str(path), "origin/main")
    return path


def commit(tree, files, tag="Marble-Change: p1/c1"):
    for path, text in files.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text)
    run("git", "-C", str(tree), "add", "-A")
    run("git", "-C", str(tree), "commit", "-q", "-m", "change", "-m", tag)
    return run("git", "-C", str(tree), "rev-parse", "HEAD")


def main_of(bare):
    return run("git", "--git-dir", str(bare), "rev-parse", "main")


def paths_of(bare, sha):
    return run("git", "--git-dir", str(bare), "show", "--name-only", "--format=", sha).split()


BASE = {"marble/city/assets/x.py": "x = 1\n", "openclaw.quadlets": "# bundle\n", "AGENTS.md": "a\n"}


class LanesTest(unittest.TestCase):
    """Shared set-up: a pass directory, the gates replaced, real git."""

    split = True  # two repositories (after step 6); False: one, as today

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pass_dir = self.root / "pass"
        self.pass_dir.mkdir()
        (self.pass_dir / "plan.json").write_text(json.dumps({"commission": {"origin": "forgejo"}, "changes": [TWO]}))
        if self.split:
            self.state_bare, self.state_clone = make_remote(
                self.root, "state", {"openclaw.quadlets": "# bundle\n", "AGENTS.md": "a\n"})
            self.marble_bare, self.marble_clone = make_remote(
                self.root, "marble", {"marble/city/assets/x.py": "x = 1\n"})
        else:
            self.state_bare, self.state_clone = make_remote(self.root, "one", BASE)
            self.marble_bare, self.marble_clone = self.state_bare, self.state_clone
        self.state_tree = worktree(self.state_clone, self.root / "wt-state", "marble/c1-apply")
        self.marble_tree = worktree(self.marble_clone, self.root / "wt-marble", "marble/c1-apply.marble")
        self.applies, self.installs, self.notices = [], [], []
        patches = [
            mock.patch.object(deploy, "PASS", "p1"),
            mock.patch.object(deploy, "PASS_DIR", self.pass_dir),
            mock.patch.dict("os.environ", {"GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1",
                                           "MARBLE_PASS_DIR": str(self.pass_dir)}),
            mock.patch.object(deploy, "CLONE", str(self.state_clone)),
            mock.patch.object(deploy, "MARBLE_CLONE", str(self.marble_clone)),
            mock.patch.object(deploy, "RECEIPT_CLONE", str(self.state_clone)),
            mock.patch.object(deploy, "RECEIPT", ("p1/c1.apply", {"attempt_id": "a1", "branch": "b"})),
            mock.patch.object(deploy, "WORKTREE", str(self.state_tree)),
            mock.patch.object(deploy, "MARBLE_LANE", ("p1/c1.apply.marble",
                                                      {"attempt_id": "a2", "branch": "b2"})),
            mock.patch.object(deploy, "MARBLE_WORKTREE", str(self.marble_tree)),
            mock.patch.object(deploy, "MARBLE_LANE_ERROR", ""),
            mock.patch.object(deploy.wt, "read_receipt",
                              side_effect=lambda bead, pass_dir=None: {
                                  "attempt_id": "a2" if bead.endswith(".marble") else "a1",
                                  "cleanup": "pending"}),
            mock.patch.object(deploy.wt, "cleanup", return_value={"cleanup": "done"}),
            mock.patch.object(deploy, "verify_worktree"),
            mock.patch.object(deploy, "verify_marble_worktree"),
            mock.patch.object(deploy, "done", side_effect=fake_done),
            mock.patch.object(deploy, "live_claims", return_value=(set(), set())),
            mock.patch.object(deploy, "gate_backups", return_value=None),
            mock.patch.object(deploy.unit_claims, "held_by_others", return_value=[]),
            mock.patch.object(deploy, "restart_units",
                              side_effect=lambda paths, units, **kw:
                              ["radicale.service"] if "openclaw.quadlets" in paths else []),
            mock.patch.object(deploy, "unit_kinds", return_value={}),
            mock.patch.object(deploy, "city_apply", side_effect=self.city_apply),
            mock.patch.object(deploy, "deploy", side_effect=self.install),
            mock.patch.object(deploy, "notice", side_effect=lambda *a, **k: self.notices.append(a)),
            mock.patch.object(deploy, "host", side_effect=AssertionError("the host was called")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def city_apply(self, source, sha):
        self.applies.append((str(source), sha))
        return None

    def install(self, paths, units, sha=None, source=None):
        self.installs.append((list(paths), list(units), sha, source and str(source)))
        return None

    def record(self):
        return json.loads((self.pass_dir / "push-c1.json").read_text())

    def push(self):
        with self.assertRaises(Done) as caught:
            deploy.push_main()
        return caught.exception

    def deploy_step(self):
        with self.assertRaises(Done) as caught:
            deploy.main()
        return caught.exception


class SplitReposTest(LanesTest):
    """Each lane in its own repository, with its own remote."""

    def test_a_change_in_both_lanes_pushes_each_side_to_its_own_main(self):
        marble = commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        state = commit(self.state_tree, {"openclaw.quadlets": "# bundle 2\n"})
        done = self.push()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(main_of(self.marble_bare), marble)
        self.assertEqual(main_of(self.state_bare), state)
        record = self.record()
        self.assertEqual(record["result"], "pushed")
        self.assertEqual(set(record["lanes"]), {"marble", "state"})
        self.assertEqual(record["lanes"]["marble"]["head"], marble)
        self.assertEqual(record["lanes"]["marble"]["paths"], ["marble/city/assets/x.py"])
        self.assertFalse(record["lanes"]["marble"]["host"])
        self.assertEqual(record["lanes"]["state"]["head"], state)
        self.assertTrue(record["lanes"]["state"]["host"])
        self.assertEqual(record["head"], state)
        self.assertEqual(record["restart"], ["radicale.service"])
        self.assertEqual(done.metadata["marble.commit"], state)
        self.assertEqual(done.metadata["marble.marble_commit"], marble)

        done = self.deploy_step()
        self.assertEqual(done.outcome, "pass", done.summary)
        # The Marble side goes to the city from its own worktree, with no host
        # script; the host script installs the state side only.
        self.assertEqual(self.applies, [(str(self.marble_tree), marble)])
        self.assertEqual(self.installs, [(["openclaw.quadlets"], ["radicale.service"], state, None)])
        self.assertEqual(done.metadata["marble.units"], "radicale.service")
        self.assertEqual(done.metadata["marble.marble_worktree_cleanup"], "done")

    def test_a_marble_file_in_the_state_worktree_is_refused(self):
        commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        commit(self.state_tree, {"openclaw.quadlets": "# 2\n", "marble/city/assets/x.py": "x = 3\n"})
        done = self.push()
        self.assertEqual(done.outcome, "skipped")
        self.assertIn("belongs in the Marble side's worktree", done.summary)
        self.assertEqual(len(run("git", "--git-dir", str(self.marble_bare), "log", "--format=%H",
                                 "main").split()), 1)

    def test_a_state_file_in_the_marble_worktree_is_refused_before_anything_goes_out(self):
        (self.marble_tree / "openclaw.quadlets").write_text("# not here\n")
        commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        commit(self.state_tree, {"openclaw.quadlets": "# 2\n"})
        base_state, base_marble = main_of(self.state_bare), main_of(self.marble_bare)
        done = self.push()
        self.assertEqual(done.outcome, "skipped")
        self.assertIn("does not belong in the Marble side's worktree", done.summary)
        self.assertEqual((main_of(self.state_bare), main_of(self.marble_bare)), (base_state, base_marble))

    def test_a_foreign_commit_on_the_marble_side_stops_both_sides(self):
        commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"}, tag="Marble-Change: p0/c9")
        commit(self.state_tree, {"openclaw.quadlets": "# 2\n"})
        base_state = main_of(self.state_bare)
        done = self.push()
        self.assertEqual(done.outcome, "skipped")
        self.assertIn("Marble side's commits", done.summary)
        self.assertEqual(main_of(self.state_bare), base_state)

    def test_a_deleted_test_on_the_marble_side_is_refused(self):
        # A test on Marble's main, which the change then deletes.
        seed = worktree(self.marble_clone, self.root / "wt-seed", "seed")
        commit(seed, {"marble/city/tests/test_x.py": "def test_x():\n    pass\n"})
        run("git", "-C", str(seed), "push", "-q", "origin", "HEAD:main")
        run("git", "-C", str(self.marble_tree), "fetch", "-q", "origin")
        run("git", "-C", str(self.marble_tree), "reset", "-q", "--hard", "origin/main")
        run("git", "-C", str(self.marble_tree), "rm", "-q", "marble/city/tests/test_x.py")
        run("git", "-C", str(self.marble_tree), "commit", "-q", "-m", "rm", "-m", "Marble-Change: p1/c1")
        commit(self.state_tree, {"openclaw.quadlets": "# 2\n"})
        files = dict(TWO, files=TWO["files"] + ",marble/city/tests/test_x.py")
        (self.pass_dir / "plan.json").write_text(json.dumps({"commission": {"origin": "forgejo"}, "changes": [files]}))
        done = self.push()
        self.assertEqual(done.outcome, "skipped")
        self.assertIn("deletes the test marble/city/tests/test_x.py", done.summary)

    def test_a_marble_only_change_in_its_own_worktree_needs_no_host(self):
        # One lane: the change's own worktree is the Marble one, from Marble's clone.
        marble = commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        with mock.patch.object(deploy, "WORKTREE", str(self.marble_tree)), \
                mock.patch.object(deploy, "RECEIPT_CLONE", str(self.marble_clone)), \
                mock.patch.object(deploy, "MARBLE_LANE", None), \
                mock.patch.object(deploy, "MARBLE_WORKTREE", None), \
                mock.patch.object(deploy, "live_claims", side_effect=AssertionError("host claims read")):
            done = self.push()
            self.assertEqual(done.outcome, "pass", done.summary)
            self.assertEqual(main_of(self.marble_bare), marble)
            record = self.record()
            self.assertEqual(list(record["lanes"]), ["marble"])
            self.assertEqual(record["lanes"]["marble"]["worktree"], "own")
            self.assertEqual(record["restart"], [])
            done = self.deploy_step()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(self.applies, [(str(self.marble_tree), marble)])
        self.assertEqual(self.installs, [])
        self.assertEqual(done.metadata["marble.units"], "")

    def marble_only(self):
        """Patches for a one-lane Marble change in its own worktree; no host gate may run."""
        return [mock.patch.object(deploy, "WORKTREE", str(self.marble_tree)),
                mock.patch.object(deploy, "RECEIPT_CLONE", str(self.marble_clone)),
                mock.patch.object(deploy, "MARBLE_LANE", None),
                mock.patch.object(deploy, "MARBLE_WORKTREE", None),
                mock.patch.object(deploy, "live_claims", side_effect=AssertionError("host claims read")),
                mock.patch.object(deploy, "gate_backups", side_effect=AssertionError("backup gate run"))]

    def test_a_city_only_apply_still_checks_the_claims_on_its_units(self):
        # ADR-0015: a city-only apply needs no host gate, but a fault agent's
        # claim on a unit the change names still drops it before the push.
        commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        before = main_of(self.marble_bare)
        with contextlib.ExitStack() as stack:
            for p in self.marble_only():
                stack.enter_context(p)
            held = stack.enter_context(mock.patch.object(
                deploy.unit_claims, "held_by_others", return_value=["radicale.service"]))
            done = self.push()
        self.assertEqual(done.outcome, "skipped", done.summary)
        self.assertIn("another agent's claim on radicale.service", done.summary)
        held.assert_called_once_with({"radicale.service"}, holder="p1")
        self.assertEqual(main_of(self.marble_bare), before)

    def test_a_city_only_apply_with_no_claim_pushes_without_host_gates(self):
        marble = commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        with contextlib.ExitStack() as stack:
            for p in self.marble_only():
                stack.enter_context(p)
            held = stack.enter_context(mock.patch.object(
                deploy.unit_claims, "held_by_others", return_value=[]))
            done = self.push()
        self.assertEqual(done.outcome, "pass", done.summary)
        held.assert_called_once_with({"radicale.service"}, holder="p1")
        self.assertEqual(main_of(self.marble_bare), marble)

    def test_the_state_deploy_refuses_a_marble_path(self):
        # After the split the host checkout has no marble/: the host script
        # must never be asked to install one.
        err = REAL_DEPLOY(["openclaw.quadlets", "marble/entrypoint.sh"], ["marble.service"])
        self.assertIn("Marble-lane paths (marble/entrypoint.sh)", err)
        self.assertIn("nothing was installed", err)

    def test_a_state_push_that_fails_after_the_marble_push_still_deploys_the_marble_side(self):
        marble = commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        commit(self.state_tree, {"openclaw.quadlets": "# 2\n"})
        # Another agent moves the state repo's main after the fetch.
        other = worktree(self.state_clone, self.root / "wt-other", "other")
        commit(other, {"AGENTS.md": "b\n"}, tag="x")
        real_push = deploy.push_worktree

        def push(tree):
            if str(tree) == str(self.state_tree):
                run("git", "-C", str(other), "push", "-q", "origin", "HEAD:main")
            return real_push(tree)

        with mock.patch.object(deploy, "push_worktree", side_effect=push):
            done = self.push()
        self.assertEqual(done.outcome, "fail")
        self.assertEqual(done.metadata["gc.failure_reason"], "state_side_not_pushed")
        self.assertEqual(main_of(self.marble_bare), marble)
        record = self.record()
        self.assertEqual(record["result"], "pushed")
        self.assertEqual(list(record["lanes"]), ["marble"])
        self.assertIn("state side's push failed", record["dropped"])
        self.assertTrue(self.notices)
        done = self.deploy_step()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(self.applies, [(str(self.marble_tree), marble)])
        self.assertEqual(self.installs, [])

    def test_a_push_step_that_stopped_deploys_only_commits_main_holds(self):
        commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        state = commit(self.state_tree, {"openclaw.quadlets": "# 2\n"})
        lanes_ = {"state": {"worktree": "own", "base": "b", "head": state,
                            "paths": ["openclaw.quadlets"], "host": True}}
        (self.pass_dir / "push-c1.json").write_text(json.dumps({
            "pass": "p1", "change": "c1", "result": "pushing", "head": state, "base": "b",
            "paths": ["openclaw.quadlets"], "units": [], "restart": [], "gate": "", "lanes": lanes_}))
        with mock.patch.object(deploy, "MARBLE_LANE", None):
            done = self.deploy_step()
        self.assertEqual(done.outcome, "skipped")
        self.assertIn("the state side", done.summary)
        self.assertEqual(self.installs, [])


class SplitHalfTest(LanesTest):
    """The push step died after the Marble side reached main and before the
    state side did (item 5 of the step-5 review)."""

    def test_the_deploy_applies_the_marble_side_and_fails_with_a_notice(self):
        marble = commit(self.marble_tree, {"marble/city/assets/x.py": "x = 2\n"})
        commit(self.state_tree, {"openclaw.quadlets": "# bundle 2\n"})
        base = main_of(self.state_bare)
        self.assertEqual(self.push().outcome, "pass")
        # As if the state push never happened: main back at its base, the
        # record left at "pushing".
        run("git", "--git-dir", str(self.state_bare), "update-ref", "refs/heads/main", base)
        run("git", "-C", str(self.state_tree), "fetch", "-q", "origin")
        record = self.record()
        (self.pass_dir / "push-c1.json").write_text(json.dumps({**record, "result": "pushing"}))
        done = self.deploy_step()
        self.assertEqual(done.outcome, "fail", done.summary)
        self.assertEqual(done.metadata["gc.failure_reason"], "state_side_not_pushed")
        self.assertEqual(self.applies, [(str(self.marble_tree), marble)])
        self.assertEqual(self.installs, [])
        self.assertEqual([n[0] for n in self.notices], ["a two-lane change landed half"])


class OneRepoTest(LanesTest):
    """Both lanes in one repository, as until ADR-0015 step 6: the lanes are
    dormant and every step behaves exactly as before them."""

    split = False

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(deploy, "MARBLE_LANE", None),
                  mock.patch.object(deploy, "MARBLE_WORKTREE", None)):
            p.start()
            self.addCleanup(p.stop)

    def test_the_deploy_still_installs_a_marble_path_through_the_host(self):
        # One repository: the host checkout holds marble/, as today.
        ran = []
        with mock.patch.object(deploy, "host", side_effect=lambda script, timeout=None:
                               ran.append(script) or subprocess.CompletedProcess([], 0, b"", b"")):
            self.assertIsNone(REAL_DEPLOY(["marble/entrypoint.sh"], ["marble.service"]))
        self.assertEqual(len(ran), 1)

    def test_the_lanes_are_dormant(self):
        self.assertFalse(deploy.two_clones())
        self.assertIsNone(deploy.marble_lane_identity())

    def test_a_change_in_both_lanes_is_one_commit_through_the_host_gates(self):
        head = commit(self.state_tree, {"marble/city/assets/x.py": "x = 2\n",
                                        "openclaw.quadlets": "# bundle 2\n"})
        with mock.patch.object(deploy, "live_claims", return_value=(set(), set())) as claims, \
                mock.patch.object(deploy.unit_claims, "held_by_others", return_value=[]) as held, \
                mock.patch.object(deploy, "gate_backups", return_value=None) as backups, \
                mock.patch.object(deploy, "push_lanes", side_effect=AssertionError("push_lanes ran")):
            done = self.push()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertTrue(claims.called and held.called and backups.called)
        self.assertEqual(main_of(self.state_bare), head)
        self.assertNotIn("marble.marble_commit", done.metadata)
        record = self.record()
        self.assertNotIn("lanes", record)
        self.assertEqual(record["head"], head)
        self.assertEqual(sorted(record["paths"]), ["marble/city/assets/x.py", "openclaw.quadlets"])
        with mock.patch.object(deploy, "deploy_lanes", side_effect=AssertionError("deploy_lanes ran")):
            done = self.deploy_step()
        self.assertEqual(done.outcome, "pass", done.summary)
        # The old path: the host script pulls, pins and installs, then applies the city.
        self.assertEqual(len(self.installs), 1)
        self.assertEqual(sorted(self.installs[0][0]), ["marble/city/assets/x.py", "openclaw.quadlets"])
        self.assertEqual(self.installs[0][2:], (head, None))
        self.assertEqual(self.applies, [])
        self.assertNotIn("marble.marble_worktree_cleanup", done.metadata)

    def test_a_marble_only_change_still_takes_the_host_path(self):
        head = commit(self.state_tree, {"marble/city/assets/x.py": "x = 2\n"})
        (self.pass_dir / "plan.json").write_text(json.dumps({"commission": {"origin": "forgejo"}, "changes": [
            dict(TWO, files="marble/city/assets/x.py", units="")]}))
        with mock.patch.object(deploy, "live_claims", return_value=(set(), set())) as claims:
            done = self.push()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertTrue(claims.called)
        self.assertNotIn("lanes", self.record())
        done = self.deploy_step()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(self.installs, [(["marble/city/assets/x.py"], [], head, None)])
        self.assertEqual(self.applies, [])

    def test_only_state_paths_and_bind_mounts_take_the_host_path(self):
        # 03a884c: the host watchdog no longer reads marble/city/orders.
        self.assertFalse(deploy.needs_host(["marble/city/orders/a.toml"], [], restart=[]))
        self.assertFalse(deploy.needs_host(["marble/city/assets/x.py"], [], restart=[]))
        self.assertTrue(deploy.needs_host(["AGENTS.md"], [], restart=[]))

    def test_an_old_push_record_without_lanes_deploys_as_before(self):
        state = commit(self.state_tree, {"marble/city/assets/x.py": "x = 9\n"})
        (self.pass_dir / "push-c1.json").write_text(json.dumps({
            "pass": "p1", "change": "c1", "result": "pushed", "head": state, "base": "b",
            "paths": ["marble/city/assets/x.py"], "units": [], "restart": [], "gate": ""}))
        done = self.deploy_step()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(self.installs, [(["marble/city/assets/x.py"], [], state, None)])


class ReceiptCloneTest(unittest.TestCase):
    def test_a_receipt_from_marbles_own_clone_is_checked_against_it(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            with mock.patch.object(deploy, "CLONE", a), mock.patch.object(deploy, "MARBLE_CLONE", b):
                self.assertEqual(deploy.receipt_clone({"repo": b}), b)
                self.assertEqual(deploy.receipt_clone({"repo": a}), a)
                self.assertEqual(deploy.receipt_clone({"repo": "/elsewhere"}), a)
            with mock.patch.object(deploy, "CLONE", a), mock.patch.object(deploy, "MARBLE_CLONE", a):
                self.assertEqual(deploy.receipt_clone({"repo": a}), a)


undo_spec = importlib.util.spec_from_file_location("undo_two_lanes", STEPS / "undo.py")
undo = importlib.util.module_from_spec(undo_spec)
undo_spec.loader.exec_module(undo)


class UndoLanesTest(unittest.TestCase):
    """undo finds the change's commits by trailer in each clone and reverts
    the state side first, then Marble's (ADR-0015 step 5.5)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hosts, self.applies, self.pushes, self.sources = [], [], [], []

    def lanes(self, split):
        if split:
            state_bare, state = make_remote(self.root, "state", {"openclaw.quadlets": "# 1\n"})
            marble_bare, marble = make_remote(self.root, "marble", {"marble/city/assets/x.py": "x = 1\n"})
        else:
            state_bare, state = make_remote(self.root, "one", BASE)
            marble_bare, marble = state_bare, state
        for clone, files in ((marble, {"marble/city/assets/x.py": "x = 2\n"}),
                             (state, {"openclaw.quadlets": "# 2\n"})):
            tree = worktree(clone, self.root / f"wt-{len(self.pushes)}", f"b{len(self.pushes)}")
            run("git", "-C", str(tree), "pull", "-q", "origin", "main")
            commit(tree, files)
            run("git", "-C", str(tree), "push", "-q", "origin", "HEAD:main")
            self.pushes.append(tree)
        return state_bare, state, marble_bare, marble

    def run_undo(self, state, marble):
        def host(script, timeout=None):
            self.hosts.append(script)
            return subprocess.CompletedProcess([], 0, b"", b"")

        def apply(source, sha):
            self.applies.append(sha)
            # The clone the city is applied from: the worktree's common git dir.
            common = run("git", "-C", str(source), "rev-parse", "--path-format=absolute",
                         "--git-common-dir")
            self.sources.append(Path(common).parent.resolve())

        change = {"change_id": "c1", "title": "Two lanes", "files": TWO["files"], "check": "true"}
        with mock.patch.object(undo, "PASS", "p1"), \
                mock.patch.object(undo, "PASS_DIR", self.root), \
                mock.patch.object(undo.deploy, "CLONE", str(state)), \
                mock.patch.object(undo.deploy, "MARBLE_CLONE", str(marble)), \
                mock.patch.object(undo.deploy, "host", side_effect=host), \
                mock.patch.object(undo.deploy, "city_apply", side_effect=apply), \
                mock.patch.object(undo, "write_request"), \
                mock.patch.object(undo.tombstones, "record_tombstone"), \
                mock.patch.object(undo.tombstones, "capture_failed_pass"), \
                mock.patch.object(undo.model_outcomes, "record_outcome"), \
                mock.patch.object(undo, "done", side_effect=fake_done), \
                mock.patch.dict("os.environ", GIT_ENV):
            with self.assertRaises(Done) as caught:
                undo.undo("c1", change, {"marble.units": "radicale.service"}, "f.md")
        return caught.exception

    def test_split_reverts_the_state_side_then_marbles_each_in_its_own_repo(self):
        state_bare, state, marble_bare, marble = self.lanes(split=True)
        done = self.run_undo(state, marble)
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(run("git", "--git-dir", str(state_bare), "show", "main:openclaw.quadlets"), "# 1")
        self.assertEqual(run("git", "--git-dir", str(marble_bare), "show", "main:marble/city/assets/x.py"),
                         "x = 1")
        # The state side goes back through the host script, the Marble side to
        # the city alone, after it.
        self.assertEqual(len(self.hosts), 1)
        self.assertEqual(self.applies, [main_of(marble_bare)])
        # The city is applied from a worktree of Marble's clone.
        self.assertEqual(self.sources, [marble.resolve()])
        body = json.loads((self.root / "c1-undo.json").read_text())
        self.assertEqual(body["head"], main_of(state_bare))
        self.assertEqual(body["heads"], {str(state): main_of(state_bare), str(marble): main_of(marble_bare)})
        self.assertEqual(len(body["reverted"]), 2)
        self.assertEqual(done.metadata["marble.commit"], main_of(state_bare))

        # A second attempt finds both mains still at the undo: nothing is redone.
        done = self.run_undo(state, marble)
        self.assertIn("already undone", done.summary)
        self.assertEqual(len(self.hosts), 1)

    def test_split_refuses_a_city_apply_from_a_state_worktree(self):
        _, state, _, marble = self.lanes(split=True)
        with mock.patch.object(undo.deploy, "CLONE", str(state)), \
                mock.patch.object(undo.deploy, "MARBLE_CLONE", str(marble)):
            paths = ["marble/city/assets/x.py"]
            self.assertIsNone(undo.city_root_problem(paths, self.pushes[0]))  # Marble's worktree
            problem = undo.city_root_problem(paths, self.pushes[1])  # the state clone's
            self.assertIn("not of Marble's clone", problem)
            self.assertIsNone(undo.city_root_problem(["openclaw.quadlets"], self.pushes[1]))
        with mock.patch.object(undo.deploy, "CLONE", str(state)), \
                mock.patch.object(undo.deploy, "MARBLE_CLONE", str(state)):
            self.assertIsNone(undo.city_root_problem(paths, self.pushes[1]))  # one repo: as before

    def test_one_repo_reverts_both_commits_in_one_worktree_as_before(self):
        state_bare, state, _, marble = self.lanes(split=False)
        with mock.patch.object(undo, "undo_lanes", side_effect=AssertionError("undo_lanes ran")):
            done = self.run_undo(state, marble)
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(run("git", "--git-dir", str(state_bare), "show", "main:openclaw.quadlets"),
                         "# bundle")
        self.assertEqual(run("git", "--git-dir", str(state_bare), "show", "main:marble/city/assets/x.py"),
                         "x = 1")
        self.assertEqual(len(self.hosts), 1)
        self.assertEqual(self.applies, [main_of(state_bare)])
        self.assertEqual(self.sources, [state.resolve()])
        body = json.loads((self.root / "c1-undo.json").read_text())
        # The old undo record: one head, no per-clone heads.
        self.assertNotIn("heads", body)
        self.assertEqual(body["head"], main_of(state_bare))


if __name__ == "__main__":
    unittest.main()
