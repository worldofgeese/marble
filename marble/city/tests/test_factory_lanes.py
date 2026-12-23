#!/usr/bin/env python3
"""The factory upgrade in two lanes (ADR-0015 step 5.6), in real git.

factory-build makes commit A (the Containerfile, Marble's lane) and commit B
(the tag bump in openclaw.quadlets, the state lane), and builds the image from
`git archive <A> marble`. factory-upgrade ships A to Marble's main and B to the
state repo's main. Each case runs with each lane in a repository of its own
(after step 6) and with both in one (today). The host, the rehearsal and the
release reads are replaced.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, STEPS / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


factory_build = load("factory_build_lanes", "factory-build.py")
factory_upgrade = load("factory_upgrade_lanes", "factory-upgrade.py")

GIT_ENV = {"GIT_AUTHOR_NAME": "Marble", "GIT_AUTHOR_EMAIL": "marble@example.invalid",
           "GIT_COMMITTER_NAME": "Marble", "GIT_COMMITTER_EMAIL": "marble@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
CONTAINERFILE = "ARG GC_VERSION=1.5.1\nARG GC_SHA256=" + "a" * 64 + "\nFROM scratch\n"
BUNDLE = "Image=localhost/marble:live\nContainerImage=localhost/marble:live\n"
REAL_RUN = subprocess.run


class Done(Exception):
    def __init__(self, outcome, summary, metadata=None):
        super().__init__(summary)
        self.outcome, self.summary, self.metadata = outcome, summary, metadata or {}


def fake_done(outcome, summary, metadata=None, root_metadata=None):
    raise Done(outcome, summary, metadata)


def git(*args):
    proc = REAL_RUN(["git", *args], capture_output=True, text=True, timeout=60, env={**os.environ, **GIT_ENV})
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
    return proc.stdout.strip()


def remote(root, name, files):
    bare, clone = root / f"{name}.git", root / name
    git("init", "-q", "--bare", "-b", "main", str(bare))
    git("clone", "-q", str(bare), str(clone))
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
    git("-C", str(clone), "add", "-A")
    git("-C", str(clone), "commit", "-q", "-m", "base")
    git("-C", str(clone), "push", "-q", "origin", "HEAD:main")
    return bare, clone


class FactoryLanesTest(unittest.TestCase):
    split = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pass_dir = self.root / "pass"
        (self.pass_dir / "freshness").mkdir(parents=True)
        (self.pass_dir / "freshness" / "freshness.json").write_text(json.dumps({"marble_tools": []}))
        if self.split:
            self.state_bare, self.state = remote(self.root, "state", {"openclaw.quadlets": BUNDLE})
            self.marble_bare, self.marble = remote(self.root, "marble", {"marble/Containerfile": CONTAINERFILE})
        else:
            self.state_bare, self.state = remote(self.root, "one", {"openclaw.quadlets": BUNDLE,
                                                                    "marble/Containerfile": CONTAINERFILE})
            self.marble_bare, self.marble = self.state_bare, self.state
        self.receipts, self.archives = {}, []
        patch = mock.patch.dict(os.environ, GIT_ENV)
        patch.start()
        self.addCleanup(patch.stop)

    def worktree_for(self, bead, base_ref="origin/main", repo=None):
        path = self.root / f"wt-{len(self.receipts)}"
        branch = "marble/" + bead.replace("/", "-")
        git("-C", str(repo), "worktree", "add", "-q", "-b", branch, str(path), "origin/main")
        self.receipts[bead] = {"bead_id": bead, "path": str(path), "branch": branch, "repo": str(repo),
                               "base_sha": git("-C", str(path), "rev-parse", "HEAD"),
                               "attempt_id": "a1", "cleanup": "not-needed"}
        return self.receipts[bead]

    def build(self):
        def run(args, **kwargs):
            if args[0] == "ssh" and args[-2] == "host":
                return subprocess.CompletedProcess(args, 0, b"", b"")
            if "archive" in args:
                self.archives.append(args)
            return REAL_RUN(args, **kwargs)

        def host(script, timeout=None):
            return subprocess.CompletedProcess([], 1, b"", b"")  # no image has the tag yet

        with mock.patch.object(factory_build, "PASS", "p1"), \
                mock.patch.object(factory_build, "PASS_DIR", self.pass_dir), \
                mock.patch.object(factory_build, "CLONE", self.state), \
                mock.patch.object(factory_build, "MARBLE_CLONE", self.marble if self.split else None), \
                mock.patch.object(factory_build, "WORKTREE_BEAD", "p1/upgrade"), \
                mock.patch.object(factory_build, "MARBLE_WORKTREE_BEAD", "p1/upgrade.marble"), \
                mock.patch.object(factory_build, "WORKTREE", factory_build.WORKTREE), \
                mock.patch.object(factory_build, "MARBLE_WORKTREE", None), \
                mock.patch.object(factory_build, "on_host",
                                  return_value="localhost/marble:live|2026-11-28 00:00:00"), \
                mock.patch.object(factory_build, "host", side_effect=host), \
                mock.patch.object(factory_build, "edge_bump", return_value=None), \
                mock.patch.object(factory_build, "bumps",
                                  return_value=([("GC", "1.5.1", "1.6.0", "b" * 64)], [])), \
                mock.patch.object(factory_build, "fj_bump", return_value=None), \
                mock.patch.object(factory_build, "simple_english_bump", return_value=None), \
                mock.patch.object(factory_build.subprocess, "run", side_effect=run), \
                mock.patch.object(factory_build.wt, "worktree_for", side_effect=self.worktree_for), \
                mock.patch.object(factory_build, "done", side_effect=fake_done):
            with self.assertRaises(Done) as caught:
                factory_build.main()
        return caught.exception

    def upgrade(self, before_push=None, claims=(set(), set())):
        real_run = subprocess.run

        def run(args, **kwargs):
            if before_push and "push" in args:
                before_push(args)
            return real_run(args, **kwargs)

        ok = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(factory_upgrade, "PASS", "p1"), \
                mock.patch.object(factory_upgrade, "PASS_DIR", self.pass_dir), \
                mock.patch.object(factory_upgrade.deploy, "CLONE", str(self.state)), \
                mock.patch.object(factory_upgrade.deploy, "MARBLE_CLONE", str(self.marble)), \
                mock.patch.object(factory_upgrade.deploy, "WORKTREE", None), \
                mock.patch.object(factory_upgrade.deploy, "MARBLE_WORKTREE", None), \
                mock.patch.object(factory_upgrade.wt, "read_receipt",
                                  side_effect=lambda bead, pass_dir=None: self.receipts[bead]), \
                mock.patch.object(factory_upgrade.wt, "verify_identity"), \
                mock.patch.object(factory_upgrade.wt, "verify"), \
                mock.patch.object(factory_upgrade.wt, "cleanup"), \
                mock.patch.object(factory_upgrade, "rehearse", return_value=([], "", 0, 100)), \
                mock.patch.object(factory_upgrade, "verdict", return_value=None), \
                mock.patch.object(factory_upgrade, "budget", return_value=None), \
                mock.patch.object(factory_upgrade.deploy, "live_claims", return_value=claims), \
                mock.patch.object(factory_upgrade, "host", return_value=ok), \
                mock.patch.object(factory_upgrade.subprocess, "run", side_effect=run), \
                mock.patch.object(factory_upgrade, "done", side_effect=fake_done):
            with self.assertRaises(Done) as caught:
                factory_upgrade.main()
        return caught.exception

    def main_of(self, bare):
        return git("--git-dir", str(bare), "rev-parse", "main")

    def paths(self, bare, sha):
        return git("--git-dir", str(bare), "show", "--name-only", "--format=", sha).split()

    def built(self):
        done = self.build()
        self.assertEqual(done.outcome, "pass", done.summary)
        state = json.loads((self.pass_dir / "factory.json").read_text())
        a, b = state["marble_commit"], state["commit"]
        self.assertTrue(state["marble_commit_made"])
        self.assertEqual(done.metadata["marble.marble_commit"], a)
        self.assertEqual(done.metadata["marble.commit"], b)
        # The image is built from commit A, the Marble files only.
        self.assertEqual(len(self.archives), 1)
        self.assertEqual(self.archives[0][-2:], [a, "marble"])
        return state, a, b


class SplitFactoryTest(FactoryLanesTest):
    def test_a_goes_to_marbles_main_and_b_to_the_state_repos(self):
        state, a, b = self.built()
        self.assertEqual(state["marble_worktree_bead"], "p1/upgrade.marble")
        marble_tree = self.receipts["p1/upgrade.marble"]["path"]
        state_tree = self.receipts["p1/upgrade"]["path"]
        self.assertEqual(git("-C", marble_tree, "show", "--name-only", "--format=", a), "marble/Containerfile")
        self.assertEqual(git("-C", state_tree, "show", "--name-only", "--format=", b), "openclaw.quadlets")
        self.assertIn("Marble-Change: p1/upgrade", git("-C", marble_tree, "log", "-1", "--format=%B", a))

        done = self.upgrade()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(self.main_of(self.marble_bare), a)
        self.assertEqual(self.main_of(self.state_bare), b)

    def test_a_failed_marble_push_ships_nothing(self):
        self.built()
        base = self.main_of(self.state_bare)

        def move_marble_main(args):
            # Another agent moves Marble's main first: A's push is refused.
            if args[2] == self.receipts["p1/upgrade.marble"]["path"]:
                other = self.root / "wt-other"
                git("-C", str(self.marble), "worktree", "add", "-q", "-b", "other", str(other), "origin/main")
                (other / "README").write_text("x")
                git("-C", str(other), "add", "-A")
                git("-C", str(other), "commit", "-q", "-m", "other")
                git("-C", str(other), "push", "-q", "origin", "HEAD:main")

        done = self.upgrade(before_push=move_marble_main)
        self.assertEqual(done.outcome, "fail")
        self.assertEqual(done.metadata["gc.failure_reason"], "push_failed")
        self.assertIn("Marble's main", done.summary)
        self.assertEqual(self.main_of(self.state_bare), base)

    def test_a_retry_after_a_pushes_only_b(self):
        _, a, b = self.built()
        marble_tree = self.receipts["p1/upgrade.marble"]["path"]
        git("-C", marble_tree, "push", "-q", "origin", "HEAD:main")  # an earlier attempt got this far
        done = self.upgrade()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual((self.main_of(self.marble_bare), self.main_of(self.state_bare)), (a, b))

    def test_a_foreign_commit_in_marbles_worktree_stops_the_ship(self):
        self.built()
        marble_tree = Path(self.receipts["p1/upgrade.marble"]["path"])
        (marble_tree / "extra").write_text("x")
        git("-C", str(marble_tree), "add", "-A")
        git("-C", str(marble_tree), "commit", "-q", "-m", "a model's commit")
        done = self.upgrade()
        self.assertEqual(done.outcome, "fail")
        self.assertEqual(done.metadata["gc.failure_reason"], "clone_commit_guard")
        self.assertEqual(len(git("--git-dir", str(self.marble_bare), "log", "--format=%H", "main").split()), 1)


class OneRepoFactoryTest(FactoryLanesTest):
    """While Marble's clone is the state clone, the factory behaves exactly as
    before the lanes: one commit, the old factory.json, one push."""
    split = False

    def test_one_commit_ships_as_before(self):
        done = self.build()
        self.assertEqual(done.outcome, "pass", done.summary)
        state = json.loads((self.pass_dir / "factory.json").read_text())
        for key in ("marble_commit", "marble_commit_made", "marble_worktree_bead"):
            self.assertNotIn(key, state)
        self.assertNotIn("marble.marble_commit", done.metadata)
        commit = state["commit"]
        self.assertEqual(list(self.receipts), ["p1/upgrade"])
        tree = self.receipts["p1/upgrade"]["path"]
        self.assertEqual(git("-C", tree, "rev-list", "origin/main..HEAD").split(), [commit])
        self.assertEqual(sorted(git("-C", tree, "show", "--name-only", "--format=", commit).split()),
                         ["marble/Containerfile", "openclaw.quadlets"])
        self.assertEqual(self.archives[0][-2:], [commit, "marble"])
        done = self.upgrade()
        self.assertEqual(done.outcome, "pass", done.summary)
        self.assertEqual(self.main_of(self.state_bare), commit)

    def test_a_claim_on_the_containerfile_stops_the_ship(self):
        self.assertEqual(factory_upgrade.FILES, {"marble/Containerfile", "openclaw.quadlets"})
        self.build()
        before = self.main_of(self.state_bare)
        done = self.upgrade(claims=({"marble/Containerfile"}, set()))
        self.assertEqual(done.metadata, {"marble.result": "skipped"})
        self.assertIn("marble/Containerfile", done.summary)
        self.assertEqual(self.main_of(self.state_bare), before)


if __name__ == "__main__":
    unittest.main()
