#!/usr/bin/env python3
"""Readers of the clones, ready for ADR-0015 step 6.

Until step 6 Marble's clone is the state clone; after it, Marble's code lives
in its own clone (MARBLE_SRC_REPO). Each reader here must work in both worlds:
one clone today, two after. The clones are real git, with a bare remote each
(test_two_lanes.make_remote).
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

from test_two_lanes import GIT_ENV, commit, make_remote, run, worktree  # noqa: E402
import scorecard as sc  # noqa: E402
import shepherd as sh  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reclaim = load("reclaim_split_prep", ASSETS / "reclaim_worktrees.py")
freshness = load("freshness_split_prep", STEPS / "freshness.py")

TAO_ENV = {**GIT_ENV, "GIT_AUTHOR_NAME": "Tao", "GIT_AUTHOR_EMAIL": "tao@example.invalid",
           "GIT_COMMITTER_NAME": "Tao", "GIT_COMMITTER_EMAIL": "tao@example.invalid"}


def runner(*args, timeout=None):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=60,
                          env={**os.environ, **GIT_ENV}).stdout


def push(clone, files, env=GIT_ENV, message="change"):
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True, env={**os.environ, **env})
    subprocess.run(["git", "-C", str(clone), "commit", "-q", "-m", message], check=True,
                   env={**os.environ, **env})
    run("git", "-C", str(clone), "push", "-q", "origin", "HEAD:main")


class Clones(unittest.TestCase):
    """A state clone and a Marble clone (split), or one clone for both."""

    split = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.since = datetime.now(timezone.utc) - timedelta(hours=1)
        if self.split:
            _, self.state = make_remote(self.root, "state", {"openclaw.quadlets": "# 1\n"})
            _, self.marble = make_remote(self.root, "marble", {"marble/city/x.py": "x = 1\n"})
        else:
            _, self.state = make_remote(self.root, "one", {"openclaw.quadlets": "# 1\n",
                                                           "marble/city/x.py": "x = 1\n"})
            self.marble = self.state
        # One more commit each: Tao's unit edit in the state repo, Marble's revert in Marble's.
        push(self.state, {"quadlets/x.container": "[Container]\n"}, TAO_ENV, "x: hand fix")
        push(self.marble, {"marble/city/x.py": "x = 2\n"}, GIT_ENV, "Revert \"x\"")

    def marble_clone(self):
        """The module setting: None while Marble's clone is the state clone."""
        return None if self.marble == self.state else self.marble


class SplitScorecardTest(Clones):
    def test_commits_are_read_in_each_clone_once(self):
        with mock.patch.object(sc, "CLONE", self.state), \
                mock.patch.object(sc, "MARBLE_CLONE", self.marble_clone()):
            got = sc.commits(runner, self.since)
        # Marble's base commit in each repository and its revert; Tao's unit edit.
        self.assertEqual(got["marble"], 3 if self.split else 2)
        self.assertEqual(len(got["reverts"]), 1)
        self.assertEqual(len(got["tao_units"]), 1)

    def test_the_same_clone_named_twice_counts_each_commit_once(self):
        with mock.patch.object(sc, "CLONE", self.marble), \
                mock.patch.object(sc, "MARBLE_CLONE", self.marble):
            once = sc.commits(runner, self.since)
        with mock.patch.object(sc, "CLONE", self.marble), mock.patch.object(sc, "MARBLE_CLONE", None):
            self.assertEqual(sc.commits(runner, self.since), once)


class OneRepoScorecardTest(SplitScorecardTest):
    split = False


class SplitShepherdTest(Clones):
    def changes(self):
        with mock.patch.object(sh, "CLONE", self.state), \
                mock.patch.object(sh, "MARBLE_CLONE", self.marble_clone()), \
                mock.patch.object(sh, "run", side_effect=runner):
            text, _ = sh.changes(self.since, None)
        return text.splitlines()

    def test_changes_list_each_commit_on_either_main_once(self):
        lines = self.changes()
        self.assertEqual(len(lines), 4 if self.split else 3)
        self.assertEqual(len(set(lines)), len(lines))
        self.assertTrue(any(line.startswith("- REVERT ") for line in lines))
        self.assertTrue(any("x: hand fix" in line for line in lines))


class OneRepoShepherdTest(SplitShepherdTest):
    split = False


class SplitReclaimTest(Clones):
    def test_each_worktree_is_reclaimed_in_the_clone_that_owns_it(self):
        trees = self.root / "worktrees"
        trees.mkdir()
        state_tree = worktree(self.state, trees / "ma-state", "ma-state")
        marble_tree = worktree(self.marble, trees / "ma-marble", "ma-marble")
        self.assertEqual(reclaim.owning_repo(state_tree, Path("/nowhere")).resolve(), self.state.resolve())
        self.assertEqual(reclaim.owning_repo(marble_tree, Path("/nowhere")).resolve(), self.marble.resolve())
        self.assertEqual(reclaim.owning_repo(self.root, Path("/nowhere")), Path("/nowhere"))
        with mock.patch("builtins.print"):
            self.assertEqual(reclaim.main(["reclaim", str(self.state), str(trees)]), 0)
        self.assertFalse(state_tree.exists())
        self.assertFalse(marble_tree.exists())
        for clone in {self.state, self.marble}:
            listed = run("git", "-C", str(clone), "worktree", "list", "--porcelain")
            self.assertNotIn("ma-", listed)


class OneRepoReclaimTest(SplitReclaimTest):
    split = False


class SplitFreshnessTest(Clones):
    HOST = "/var/home/worldofgeese/openclaw-config"

    def count(self, context):
        with mock.patch.object(freshness, "CLONE", self.state), \
                mock.patch.object(freshness, "SRC", self.marble):
            return freshness.commits_since(context, self.since.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_a_local_marble_context_is_counted_in_marbles_clone(self):
        count, source = self.count(self.HOST + "/marble")
        self.assertEqual(count, 2)  # the base commit and the revert
        self.assertEqual(source, "marble/marble" if self.split else "openclaw-config/marble")

    def test_a_local_state_context_is_counted_in_the_state_clone(self):
        count, source = self.count(self.HOST + "/quadlets")
        self.assertEqual((count, source), (1, "openclaw-config/quadlets"))

    def test_a_forgejo_context_with_a_ref_and_a_directory_asks_forgejo(self):
        asked = []

        def request(url, token):
            asked.append(url)
            # Forgejo on paphos ignores `since` and sends no usable total, so
            # freshness counts the listed commits newer than the cutoff (98e0de0).
            fresh = (self.since + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            stale = (self.since - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return [{"created": fresh}] * 3 + [{"created": stale}], {}

        context = "https://paphos.hound-celsius.ts.net/kypris/marble.git#main:marble"
        with mock.patch.object(freshness._common, "_request", side_effect=request):
            self.assertEqual(self.count(context), (3, context))
        self.assertIn("/repos/kypris/marble/commits?sha=main&", asked[0])
        self.assertIn("&path=marble&", asked[0])
        plain = "https://paphos.hound-celsius.ts.net/kypris/openclaw-config.git"
        with mock.patch.object(freshness._common, "_request", side_effect=request):
            self.assertEqual(self.count(plain), (3, plain))
        self.assertIn("/repos/kypris/openclaw-config/commits?sha=main&", asked[1])
        self.assertNotIn("path=", asked[1])


class OneRepoFreshnessTest(SplitFreshnessTest):
    split = False


if __name__ == "__main__":
    unittest.main()
