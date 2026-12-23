#!/usr/bin/env python3
"""The daily worktree sweep takes only what an ended pass left behind
(assets/reclaim_worktrees.py --sweep, orders/worktree-reclaim.toml)."""
import importlib.util
import json
import os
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


if __name__ == "__main__":
    unittest.main()
