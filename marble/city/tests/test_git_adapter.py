#!/usr/bin/env python3
"""The one git adapter and the StateTree port (architecture review candidate 6).
A real git in a scratch repository with a bare remote; no host, no network.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))

from marble_core.adapters.git import Git, GitError  # noqa: E402
from marble_core.adapters.state_tree import DirTree, GitRefTree  # noqa: E402
from marble_core.ports.state_tree import StateTree  # noqa: E402

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
FILES = {
    "AGENTS.md": "agents\n",
    "openclaw.quadlets": "[calendar.container]\nImage=x:1\n",
    "systemd/user/a.service": "[Unit]\n",
    "systemd/user/a.service.d/override.conf": "[Service]\n",
    "marble/Containerfile": "FROM x\n",
}


class Scratch(unittest.TestCase):
    """A clone of a bare remote whose main holds FILES, fetched, so origin/main
    is FILES; the working tree is FILES too."""

    def setUp(self):
        self._env = mock.patch.dict(os.environ, GIT_ENV)
        self._env.start()
        self.addCleanup(self._env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.remote, self.clone = root / "remote.git", root / "clone"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.clone)], check=True,
                       capture_output=True)
        for name, text in FILES.items():
            (self.clone / name).parent.mkdir(parents=True, exist_ok=True)
            (self.clone / name).write_text(text)
        self.git = Git(self.clone)
        self.git.run("checkout", "-q", "-b", "main")
        self.git.run("add", "-A")
        self.git.run("commit", "-q", "-m", "files")
        self.git.run("push", "-q", "origin", "main")
        self.git.run("fetch", "-q", "origin")


class GitTest(Scratch):
    def test_run_strips_only_the_trailing_newline(self):
        self.assertRegex(self.git.run("rev-parse", "origin/main"), r"^[0-9a-f]{40}$")
        self.assertEqual(self.git.output("show", "origin/main:AGENTS.md"), "agents\n")
        self.assertEqual(self.git.run("show", "origin/main:AGENTS.md"), "agents")

    def test_failure_is_a_git_error_with_its_fields(self):
        with self.assertRaises(GitError) as caught:
            self.git.run("rev-parse", "--verify", "no-such-ref")
        e = caught.exception
        self.assertIsInstance(e, RuntimeError)  # old `except RuntimeError` callers still catch it
        self.assertEqual(e.args, ("rev-parse", "--verify", "no-such-ref"))
        self.assertNotEqual(e.rc, 0)
        self.assertIn("fatal", e.stderr_tail)
        self.assertTrue(str(e).startswith("git rev-parse --verify failed: "))

    def test_stderr_tail_keeps_the_end(self):
        proc = subprocess.CompletedProcess([], 1, "", "x" * 1000 + "the end")
        with self.assertRaises(GitError) as caught:
            Git("/r", runner=lambda *a, **k: proc).run("status")
        self.assertEqual(len(caught.exception.stderr_tail), 300)
        self.assertTrue(caught.exception.stderr_tail.endswith("the end"))

    def test_no_check_returns_stdout_of_a_failure(self):
        self.assertEqual(self.git.run("rev-parse", "--verify", "-q", "nope", check=False), "")

    def test_remote_ls_remote_without_a_folder(self):
        head = Git(None).run("ls-remote", str(self.remote), "refs/heads/main")
        self.assertTrue(head.startswith(self.git.run("rev-parse", "origin/main")))

    def test_timeout_reaches_the_runner_and_is_not_swallowed(self):
        seen = []

        def runner(cmd, **kwargs):
            seen.append((cmd, kwargs["timeout"]))
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        g = Git("/r", timeout=7, runner=runner)
        with self.assertRaises(subprocess.TimeoutExpired):
            g.run("fetch")
        with self.assertRaises(subprocess.TimeoutExpired):
            g.run("fetch", timeout=3)
        self.assertEqual(seen, [(["git", "-C", "/r", "fetch"], 7), (["git", "-C", "/r", "fetch"], 3)])

    def test_real_timeout(self):
        # A git alias that sleeps always outlasts the timeout; `git log` on a
        # small clone sometimes finished inside 0.001 s.
        with self.assertRaises(subprocess.TimeoutExpired):
            Git(self.clone, timeout=0.2).run("-c", "alias.nap=!sleep 5", "nap")

    def test_subprocess_run_is_looked_up_at_call_time(self):
        # steps/_common.py patches subprocess.run with the step's deadline.
        proc = subprocess.CompletedProcess([], 0, "patched\n", "")
        with mock.patch.object(subprocess, "run", return_value=proc) as run:
            self.assertEqual(Git("/r").run("status"), "patched")
        run.assert_called_once_with(["git", "-C", "/r", "status"], capture_output=True,
                                    text=True, timeout=120)


class StateTreeTest(Scratch):
    def trees(self):
        return {"git": GitRefTree(Git(self.clone)), "dir": DirTree(self.clone)}

    def test_both_are_state_trees(self):
        for tree in self.trees().values():
            self.assertIsInstance(tree, StateTree)
        self.assertNotIsInstance(self.clone, StateTree)

    def test_the_two_trees_agree(self):
        git, folder = self.trees()["git"], self.trees()["dir"]
        for path in [*FILES, "systemd/user", "systemd", "missing", "systemd/user/b.service"]:
            self.assertEqual(git.has(path), folder.has(path), path)
            self.assertEqual(git.read(path), folder.read(path), path)
        for prefix in ("", "systemd", "systemd/user/", "AGENTS.md", "missing"):
            self.assertEqual(git.list(prefix), folder.list(prefix), prefix)
        self.assertEqual(folder.list(""), sorted(FILES))  # .git is not part of the tree
        self.assertEqual(git.root, folder.root)

    def test_git_tree_reads_the_ref_not_the_working_tree(self):
        (self.clone / "AGENTS.md").write_text("local edit\n")
        (self.clone / "new.txt").write_text("not on main\n")
        tree = GitRefTree(Git(self.clone))
        self.assertEqual(tree.read("AGENTS.md"), "agents\n")
        self.assertFalse(tree.has("new.txt"))
        self.assertIsNone(tree.read("new.txt"))
        self.assertTrue(DirTree(self.clone).has("new.txt"))

    def test_git_tree_of_a_missing_ref(self):
        tree = GitRefTree(Git(self.clone), ref="origin/none")
        self.assertFalse(tree.has("AGENTS.md"))
        self.assertIsNone(tree.read("AGENTS.md"))
        with self.assertRaises(GitError):
            tree.list()


if __name__ == "__main__":
    unittest.main()
