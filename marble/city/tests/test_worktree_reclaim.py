#!/usr/bin/env python3
"""The daily worktree sweep takes only what an ended pass left behind
(assets/reclaim_worktrees.py --sweep, orders/worktree-reclaim.toml)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))


def load():
    spec = importlib.util.spec_from_file_location("reclaim_sweep", ASSETS / "reclaim_worktrees.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rw = load()
NOW = 1_800_000_000.0
OLD = NOW - rw.MIN_IDLE - 1


class BeadClosed(unittest.TestCase):
    def answer(self, rc, out):
        calls = []

        def runner(cmd, cwd=None, timeout=60):
            calls.append(cmd)
            return rc, out, ""
        return runner, calls

    def test_a_closed_bead_reads_as_closed(self):
        runner, calls = self.answer(0, json.dumps([{"id": "gcg-36865", "status": "closed"}]))
        self.assertTrue(rw.bead_closed("gcg-36865-upgrade", runner=runner))
        self.assertEqual(calls[0][:4], ["gc", "bd", "show", "gcg-36865"])

    def test_the_ma_prefix_names_its_bead(self):
        runner, calls = self.answer(0, json.dumps({"status": "closed"}))
        self.assertTrue(rw.bead_closed("ma-yfmp5-upgrade", runner=runner))
        self.assertEqual(calls[0][3], "ma-yfmp5")

    def test_anything_but_a_clear_closed_keeps_the_worktree(self):
        for rc, out in [(0, json.dumps([{"status": "in_progress"}])), (1, ""), (0, "not json"),
                        (0, "[]"), (0, json.dumps(["closed"]))]:
            with self.subTest(rc=rc, out=out):
                runner, _ = self.answer(rc, out)
                self.assertFalse(rw.bead_closed("gcg-1-upgrade", runner=runner))

    def test_a_name_with_no_bead_is_kept_without_asking(self):
        runner, calls = self.answer(0, json.dumps({"status": "closed"}))
        self.assertFalse(rw.bead_closed("manual", runner=runner))
        self.assertEqual(calls, [])


class RaceTolerance(unittest.TestCase):
    """Two runs at once (the order and a hand run, 2026-12-23) must not fail
    each other: the second push and the second remove find the work done."""

    def runner(self, push_rc, remote, remove_rc):
        def run(cmd, cwd=None, timeout=60):
            if "rev-parse" in cmd:
                return 0, "abc12345", ""
            if "--is-ancestor" in cmd:
                return 1, "", ""
            if "push" in cmd:
                return push_rc, "", "remote: error: cannot lock ref: reference already exists"
            if "ls-remote" in cmd:
                return 0, remote, ""
            if "remove" in cmd:
                return remove_rc, "", "fatal: is not a working tree"
            return 0, "", ""
        return run

    def test_a_refused_push_of_a_ref_that_already_holds_the_head_is_preserved(self):
        res = rw.reclaim_worktree(Path("/repo"), Path("/nowhere/gcg-1-upgrade"),
                                  runner=self.runner(1, "abc12345\trefs/heads/marble-preserved/gcg-1-upgrade", 0))
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "reclaimed")

    def test_a_refused_push_with_another_head_on_the_ref_still_fails(self):
        res = rw.reclaim_worktree(Path("/repo"), Path("/nowhere/gcg-1-upgrade"),
                                  runner=self.runner(1, "fff00000\trefs/heads/marble-preserved/gcg-1-upgrade", 0))
        self.assertFalse(res["ok"])
        self.assertEqual(res["action"], "preserve_failed")

    def test_a_worktree_already_gone_counts_as_reclaimed(self):
        res = rw.reclaim_worktree(Path("/repo"), Path("/nowhere/gcg-1-upgrade"),
                                  runner=self.runner(0, "abc12345\trefs/heads/marble-preserved/gcg-1-upgrade", 128))
        self.assertTrue(res["ok"])

    def test_a_failed_remove_of_a_worktree_still_there_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = rw.reclaim_worktree(Path("/repo"), Path(tmp),
                                      runner=self.runner(0, "abc12345\tref", 128))
        self.assertFalse(res["ok"])
        self.assertEqual(res["action"], "remove_failed")


class Sweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.reclaimed = []
        self._reclaim = rw.reclaim_worktree
        rw.reclaim_worktree = lambda repo, entry: (self.reclaimed.append(entry.name)
                                                   or {"worktree": entry.name, "action": "reclaimed", "ok": True})

    def tearDown(self):
        rw.reclaim_worktree = self._reclaim
        self.tmp.cleanup()

    def tree(self, name, mtime=OLD):
        path = self.root / name
        path.mkdir()
        os.utime(path, (mtime, mtime))
        return path

    def test_only_idle_worktrees_of_closed_beads_are_reclaimed(self):
        self.tree("gcg-1-upgrade")
        self.tree("gcg-2-upgrade")  # its bead is still open
        self.tree("gcg-3-upgrade", mtime=NOW - 60)  # closed, but touched a minute ago
        closed = {"gcg-1-upgrade", "gcg-3-upgrade"}
        results = rw.sweep(Path("/repo"), self.root, closed=closed.__contains__, now=NOW)
        self.assertEqual(self.reclaimed, ["gcg-1-upgrade"])
        kept = {r["worktree"] for r in results if r["action"] == "kept"}
        self.assertEqual(kept, {"gcg-2-upgrade", "gcg-3-upgrade"})

    def test_a_run_reclaims_at_most_its_limit(self):
        for n in range(5):
            self.tree(f"gcg-{n}-upgrade")
        rw.sweep(Path("/repo"), self.root, closed=lambda name: True, now=NOW, limit=3)
        self.assertEqual(len(self.reclaimed), 3)

    def test_a_missing_directory_is_an_empty_run(self):
        self.assertEqual(rw.sweep(Path("/repo"), self.root / "gone", closed=lambda n: True, now=NOW), [])


GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}


def _git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True,
                   env=dict(os.environ, **GIT_ENV))


class DirtyWorktreeTest(unittest.TestCase):
    """A worktree holding uncommitted edits is kept (`skipped_dirty`): the
    sweep's forced remove would discard them with no record, and preserving
    HEAD cannot save them. A clean worktree keeps the preserve-then-remove
    path. Real git, so the status the sweep reads is the status git writes."""

    def make_worktree(self, root):
        seed = root / "seed"
        seed.mkdir()
        _git("init", "-q", "-b", "main", str(seed))
        (seed / "file.txt").write_text("base\n")
        _git("-C", str(seed), "add", "-A")
        _git("-C", str(seed), "commit", "-q", "-m", "base")
        origin = root / "origin.git"
        _git("clone", "-q", "--bare", str(seed), str(origin))
        repo = root / "repo"
        _git("clone", "-q", str(origin), str(repo))
        worktree = root / "gcg-1-upgrade"
        _git("-C", str(repo), "worktree", "add", "-q", str(worktree))
        return repo, worktree

    def test_a_dirty_worktree_is_kept_with_its_edits(self):
        for edit in ("modified tracked file", "new untracked file", "staged edit"):
            with self.subTest(edit), tempfile.TemporaryDirectory() as tmp:
                repo, worktree = self.make_worktree(Path(tmp))
                if edit == "modified tracked file":
                    (worktree / "file.txt").write_text("edit\n")
                elif edit == "new untracked file":
                    (worktree / "new.txt").write_text("edit\n")
                else:
                    (worktree / "file.txt").write_text("edit\n")
                    _git("-C", str(worktree), "add", "file.txt")
                res = rw.reclaim_worktree(repo, worktree)
                self.assertEqual(res["action"], "skipped_dirty", res)
                self.assertTrue(res["ok"], res)
                self.assertTrue(worktree.exists())
                kept = (worktree / "new.txt") if edit == "new untracked file" \
                    else (worktree / "file.txt")
                self.assertEqual(kept.read_text(), "edit\n")

    def test_a_clean_worktree_is_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, worktree = self.make_worktree(Path(tmp))
            res = rw.reclaim_worktree(repo, worktree)
            self.assertEqual(res["action"], "reclaimed", res)
            self.assertTrue(res["ok"], res)
            self.assertIsNone(res["preserved_ref"])
            self.assertFalse(worktree.exists())

    def test_a_dirty_worktree_is_never_preserved_or_removed(self):
        calls = []

        def runner(cmd, cwd=None, timeout=60):
            calls.append(cmd)
            if "status" in cmd:
                return 0, " M file.txt", ""
            return 0, "abc12345", ""

        res = rw.reclaim_worktree(Path("/repo"), Path("/nowhere/gcg-1-upgrade"), runner=runner)
        self.assertEqual(res, {"worktree": "gcg-1-upgrade", "action": "skipped_dirty", "ok": True})
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("status", calls[0])
        self.assertIn("--porcelain", calls[0])

    def test_a_status_that_cannot_be_read_fails_closed(self):
        calls = []

        def runner(cmd, cwd=None, timeout=60):
            calls.append(cmd)
            return 128, "", "fatal: not a git repository"

        res = rw.reclaim_worktree(Path("/repo"), Path("/nowhere/gcg-1-upgrade"), runner=runner)
        self.assertEqual(res["action"], "error", res)
        self.assertFalse(res["ok"], res)
        self.assertEqual(len(calls), 1, calls)


if __name__ == "__main__":
    unittest.main()
