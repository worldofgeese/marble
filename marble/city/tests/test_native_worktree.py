#!/usr/bin/env python3
"""Stub-only tests for native gc worktree receipts and the prepare step.

No native gc, git, production path or pass directory is touched: the native
binary, git calls and the receipt directory are replaced with scratch stubs.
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

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("native_worktree", STEPS / "native_worktree.py")
wt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wt)

prep_spec = importlib.util.spec_from_file_location("prepare", STEPS / "prepare.py")
prepare = importlib.util.module_from_spec(prep_spec)
prep_spec.loader.exec_module(prepare)


class Done(BaseException):
    def __init__(self, outcome, metadata=None):
        super().__init__(outcome)
        self.outcome = outcome
        self.metadata = metadata or {}


class NativeWorktreeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        worktrees = self.root / "worktrees"
        worktrees.mkdir()
        self.worktree = worktrees / "m1-apply"
        self.worktree.mkdir()
        (self.worktree / ".git").write_text("gitdir: /fake\n")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.common = self.repo / ".git"
        self.base = "a" * 40
        self.calls = []
        self.receipts = self.root / "receipts"
        for patch in (
            mock.patch.object(wt, "RECEIPTS", self.receipts),
            mock.patch.object(wt, "CITY", self.root),
            mock.patch.object(wt, "GC", str(self.root / "gc")),
            mock.patch.object(wt, "git_common_dir", return_value=str(self.common)),
            mock.patch.object(wt, "native_call", side_effect=self.native),
            mock.patch.object(wt.subprocess, "run", side_effect=self.run_git),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def native(self, verb, *args):
        self.calls.append(("gc", verb, args))
        return {"ok": True, "provenance": {
            "bead_id": "m1.apply", "store_ref": "city", "repo_identity": str(self.common),
            "path": str(self.worktree), "branch": "marble/m1-apply",
            "base_ref": "origin/main", "base_sha": self.base, "creator": wt.CREATOR,
            "owner": wt.OWNER, "generation": wt.GENERATION, "lifecycle": wt.LIFECYCLE,
            "attempt_id": "attempt-1", "created_at": "now", "head": self.base}}

    def run_git(self, args, **kwargs):
        self.calls.append(("git", args))
        # subprocess.run receives the whole argv: [git, -C, <dir>, <cmd>, ...].
        verb = args[3] if len(args) > 3 and args[:2] == ["git", "-C"] else args[0]
        rest = args[4:] if verb == args[3] else args[1:]
        if verb == "rev-parse":
            if rest == ["--short", "origin/main"]:
                out = "abc1234"
            elif "--path-format=absolute" in rest:
                out = str(self.common) + "\n"
            else:
                out = self.base + "\n"
        elif verb == "symbolic-ref":
            out = "refs/heads/marble/m1-apply\n"
        else:
            out = ""
        return subprocess.CompletedProcess(args, 0, out, "")

    def test_ensure_publishes_exact_receipt_and_verifies(self):
        receipt = wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                            path=self.worktree)
        self.assertEqual(receipt["attempt_id"], "attempt-1")
        self.assertEqual(receipt["base_sha"], self.base)
        self.assertEqual(receipt["repo_identity"], str(self.common))
        self.assertEqual(wt.read_receipt("m1.apply"), receipt)
        self.assertEqual([c[1] for c in self.calls if c[0] == "gc"], ["ensure", "verify"])
        ensure_args = next(c[2] for c in self.calls if c[1] == "ensure")
        self.assertEqual(ensure_args[ensure_args.index("--repo") + 1], str(self.repo))
        self.assertEqual(ensure_args[ensure_args.index("--base-sha") + 1], self.base)
        self.assertIn("--store-ref", ensure_args)

    def test_verify_does_not_pass_the_unsupported_attempt_id_flag(self):
        wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent, path=self.worktree)
        self.calls.clear()
        wt.verify(receipt=wt.read_receipt("m1.apply"), repo=self.repo)
        verify_args = next(c[2] for c in self.calls if c[1] == "verify")
        self.assertNotIn("--attempt-id", verify_args)
        self.assertEqual(verify_args[verify_args.index("--base-sha") + 1], self.base)

    def test_dirty_worktree_fails_closed(self):
        receipt = wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                            path=self.worktree)
        original = wt.subprocess.run

        def dirty(args, **kwargs):
            if "--untracked-files=all" in args:
                return subprocess.CompletedProcess(args, 0, " M marble/Containerfile\n", "")
            return original(args, **kwargs)

        with mock.patch.object(wt.subprocess, "run", side_effect=dirty):
            with self.assertRaisesRegex(wt.ReceiptError, wt.DIRTY):
                wt.verify_identity(receipt)
        self.assertEqual(wt.read_receipt("m1.apply")["cleanup"], "not-needed")

    def test_wrong_identity_fails_closed(self):
        receipt = wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                            path=self.worktree)
        receipt["attempt_id"] = "someone-else"
        wt.write_receipt("m1.apply", receipt)
        with mock.patch.object(wt, "native_call", return_value=self.native("verify")):
            with self.assertRaisesRegex(wt.ReceiptError, "different attempt id"):
                wt.worktree_for("m1.apply", repo=self.repo)

    def test_native_cleanup_refusal_is_pending_and_never_forced(self):
        receipt = wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                            path=self.worktree)
        with mock.patch.object(wt, "native_call", side_effect=wt.ReceiptError("unmerged_commits")):
            result = wt.cleanup("m1.apply", repo=self.repo)
        self.assertEqual(result["cleanup"], "pending")
        self.assertEqual(result["failure_reason"], wt.FAIL_CLOSED)
        self.assertIn("unmerged_commits", result["cleanup_error"])
        self.assertEqual(self.read_calls(), [])
        self.assertEqual(wt.read_receipt("m1.apply")["cleanup"], "pending")

    def read_calls(self):
        return [c for c in self.calls if any("reset" in str(a) or "clean" in str(a)
                                             or "force" in str(a) for a in c) ]


class PrepareTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.results = []
        self.calls = []
        receipt = {
            "path": str(self.root / "worktrees" / "m1-apply"), "branch": "marble/m1-apply",
            "base_sha": "a" * 40, "attempt_id": "attempt-1", "cleanup": "not-needed",
        }
        for patch in (
            mock.patch.object(prepare.wt, "RECEIPTS", self.root / "receipts"),
            mock.patch.object(prepare.wt, "write_receipt",
                              side_effect=lambda b, r: self.root.joinpath("receipts").mkdir(exist_ok=True)),
            mock.patch.object(prepare.wt, "read_receipt", return_value=receipt),
            mock.patch.object(prepare.wt, "worktree_for", return_value=receipt),
            mock.patch.object(prepare, "git", side_effect=self.fake_git),
            mock.patch.object(prepare, "done", side_effect=self.record),
            mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD": "m1.apply"},
                            clear=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def record(self, outcome, summary, metadata=None, root_metadata=None):
        raise Done(outcome, metadata)

    def fake_git(self, *args):
        self.calls.append(args)
        return "abc1234"

    def test_prepare_uses_native_receipt_without_destructive_git(self):
        with self.assertRaises(Done) as caught:
            prepare.main()
        self.assertEqual(caught.exception.outcome, "pass")
        meta = caught.exception.metadata
        self.assertEqual(meta["marble.worktree_path"], str(self.root / "worktrees" / "m1-apply"))
        self.assertEqual(meta["marble.worktree_attempt_id"], "attempt-1")
        self.assertEqual([list(c) for c in self.calls], [["fetch", "-q", "origin"],
                                                         ["rev-parse", "--short", "origin/main"]])
        self.assertFalse(any("reset" in str(c) or "clean" in str(c) for c in self.calls))

    def test_prepare_fails_closed_when_native_identity_is_wrong(self):
        with mock.patch.object(prepare.wt, "worktree_for",
                               side_effect=prepare.wt.ReceiptError("worktree_dirty")):
            with self.assertRaises(Done) as caught:
                prepare.main()
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertEqual(caught.exception.metadata["gc.failure_reason"],
                         prepare.wt.FAIL_CLOSED)
        self.assertEqual(caught.exception.metadata["marble.worktree_cleanup"], "pending")


if __name__ == "__main__":
    unittest.main()
