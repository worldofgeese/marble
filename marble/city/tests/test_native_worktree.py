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
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True
import _common  # noqa: E402

spec = importlib.util.spec_from_file_location("native_worktree", STEPS / "native_worktree.py")
wt = importlib.util.module_from_spec(spec)
sys.modules["native_worktree"] = wt
spec.loader.exec_module(wt)
REAL_NATIVE_CALL = wt.native_call

prep_spec = importlib.util.spec_from_file_location("prepare", STEPS / "prepare.py")
prepare = importlib.util.module_from_spec(prep_spec)
prep_spec.loader.exec_module(prepare)

deploy_spec = importlib.util.spec_from_file_location("deploy", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(deploy_spec)
sys.modules["deploy"] = deploy
deploy_spec.loader.exec_module(deploy)

sw_spec = importlib.util.spec_from_file_location("stall_watch", CITY / "assets" / "stall-watch.py")
stall_watch = importlib.util.module_from_spec(sw_spec)
sys.modules["stall_watch"] = stall_watch
sw_spec.loader.exec_module(stall_watch)

fu_spec = importlib.util.spec_from_file_location("factory_upgrade", STEPS / "factory-upgrade.py")
factory_upgrade = importlib.util.module_from_spec(fu_spec)
sys.modules["factory_upgrade"] = factory_upgrade
fu_spec.loader.exec_module(factory_upgrade)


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

    def test_receipt_less_orphan_is_cleaned_then_ensured_once(self):
        verbs = []
        calls = []
        orphan_base = "b" * 40

        def native_once(verb, *args):
            verbs.append(verb)
            calls.append((verb, args))
            if verb == "ensure" and verbs.count("ensure") == 1:
                raise wt.ReceiptError(
                    f'gc worktree ensure failed: verifying worktree "{self.worktree}" '
                    f'provenance: base SHA is "{orphan_base}", want "{self.base}"')
            if verb == "verify" and verbs.count("verify") == 1:
                result = self.native(verb, *args)
                result["provenance"]["base_sha"] = orphan_base
                result["provenance"]["attempt_id"] = "orphan-attempt"
                return result
            if verb == "cleanup":
                (self.worktree / ".git").unlink()
                self.worktree.rmdir()
            return self.native(verb, *args)

        with mock.patch.object(wt, "native_call", side_effect=native_once):
            receipt = wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                                path=self.worktree)
        self.assertEqual(verbs[:4], ["ensure", "verify", "cleanup", "ensure"])
        self.assertEqual(receipt["attempt_id"], "attempt-1")
        ensure_calls = [args for verb, args in calls if verb == "ensure"]
        verify_calls = [args for verb, args in calls if verb == "verify"]
        cleanup_calls = [args for verb, args in calls if verb == "cleanup"]
        self.assertEqual(len(ensure_calls), 2)
        self.assertEqual(len(cleanup_calls), 1)
        self.assertEqual(len(verify_calls), 2)
        base_of = lambda args: args[args.index("--base-sha") + 1]
        self.assertEqual(base_of(verify_calls[0]), orphan_base)
        self.assertEqual(base_of(cleanup_calls[0]), orphan_base)
        self.assertEqual(cleanup_calls[0][cleanup_calls[0].index("--attempt-id") + 1],
                         "orphan-attempt")
        self.assertEqual(base_of(ensure_calls[0]), self.base)
        self.assertEqual(base_of(ensure_calls[1]), self.base)
        self.assertFalse([c for c in self.calls if c[0] == "git" and any(
            "reset" in str(a) or "clean" in str(a) or "force" in str(a) for a in c[1])])

    def test_transient_ensure_failure_does_not_clean_the_path(self):
        verbs = []

        def native_once(verb, *args):
            verbs.append(verb)
            if verb == "ensure":
                raise wt.ReceiptError("gc worktree ensure gave no JSON (exit 127): command not found")
            return self.native(verb, *args)

        with mock.patch.object(wt, "native_call", side_effect=native_once):
            with self.assertRaisesRegex(wt.ReceiptError, "command not found"):
                wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                          path=self.worktree)
        self.assertEqual(verbs, ["ensure"])
        self.assertTrue(self.worktree.exists())

    def test_foreign_provenance_fails_closed_without_cleanup(self):
        verbs = []

        def native_once(verb, *args):
            verbs.append(verb)
            if verb == "ensure" and verbs.count("ensure") == 1:
                raise wt.ReceiptError(
                    f'verifying worktree "{self.worktree}" provenance: base SHA is '+
                    f'"{"b" * 40}", want "{self.base}"')
            if verb == "verify":
                raise wt.ReceiptError("ownership_mismatch")
            return self.native(verb, *args)

        with mock.patch.object(wt, "native_call", side_effect=native_once):
            with self.assertRaisesRegex(wt.ReceiptError, "cleanup: pending"):
                wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                          path=self.worktree)
        self.assertEqual(verbs, ["ensure", "verify"])
        self.assertTrue(self.worktree.exists())

    def test_native_error_keeps_stderr_provenance_detail(self):
        stderr = (f'gc worktree ensure: verifying worktree "{self.worktree}" provenance: '
                  f'base SHA is "{"b" * 40}", want "{self.base}"')
        result = subprocess.CompletedProcess([], 1, json.dumps({
            "schema_version": "1", "ok": False,
            "error": {"message": "command failed; see stderr for diagnostics"}}), stderr)
        with mock.patch.object(wt.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(wt.ReceiptError, 'base SHA is "' + "b" * 40 + '"'):
                REAL_NATIVE_CALL("ensure", "--json")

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
                wt.verify_identity(receipt, repo=self.repo)
        self.assertEqual(wt.read_receipt("m1.apply")["cleanup"], "not-needed")

    def test_wrong_identity_fails_closed(self):
        receipt = wt.ensure("m1.apply", repo=self.repo, root=self.worktree.parent,
                            path=self.worktree)
        receipt["attempt_id"] = "someone-else"
        wt.write_receipt("m1.apply", receipt)
        with mock.patch.object(wt, "native_call", return_value=self.native("verify")):
            with self.assertRaisesRegex(wt.ReceiptError, "different attempt id"):
                wt.verify(bead_id="m1.apply", repo=self.repo)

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
            # prepare records limits.json in its pass dir; never the live one.
            mock.patch.object(prepare, "PASS_DIR", self.root / "pass"),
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

    def fake_git(self, *args, repo=None):
        self.calls.append(args)
        if args[:1] == ("status",):
            return ""  # a clean shared clone: tidy_clone stashes nothing
        if args[:2] == ("rev-parse", "--abbrev-ref"):
            return "main"
        if args[:1] == ("rev-list",):
            return "0"  # and current: nothing to fast-forward
        return "abc1234"

    def test_prepare_uses_native_receipt_without_destructive_git(self):
        with self.assertRaises(Done) as caught:
            prepare.main()
        self.assertEqual(caught.exception.outcome, "pass")
        meta = caught.exception.metadata
        self.assertEqual(meta["marble.worktree_path"], str(self.root / "worktrees" / "m1-apply"))
        self.assertEqual(meta["marble.worktree_attempt_id"], "attempt-1")
        self.assertEqual([list(c) for c in self.calls], [
            ["fetch", "-q", "origin"],
            ["status", "--porcelain", "--untracked-files=no"],
            ["rev-parse", "--abbrev-ref", "HEAD"],
            ["rev-list", "--count", "HEAD..origin/main"],
            ["rev-parse", "--short", "origin/main"]])
        self.assertFalse(any("reset" in str(c) or "clean" in str(c) for c in self.calls))

    def test_prepare_hands_exact_receipt_identity_to_apply_and_deploy(self):
        formula = (CITY / "formulas" / "marble-change.toml").read_text()
        for step in ("prepare", "apply", "push", "deploy"):
            block = formula.split('id = "{target}.' + step + '"', 1)[1].split("[[template]]", 1)[0]
            self.assertIn('"marble.worktree_bead" = "{pass}/{target}.apply"', block)
            self.assertIn('"marble.worktree_receipt" = "{pass}/{target}.apply"', block)
            self.assertIn('"marble.worktree_pass" = "{pass}"', block)
        with mock.patch.dict(os.environ, {"MARBLE_PASS_DIR": "/srv/marble/passes/p1"}, clear=False):
            with self.assertRaises(Done) as caught:
                prepare.main()
        self.assertEqual(caught.exception.metadata["marble.worktree_pass"],
                         "/srv/marble/passes/p1")

    def test_prepare_fails_closed_when_native_identity_is_wrong(self):
        with mock.patch.object(prepare.wt, "worktree_for",
                               side_effect=prepare.wt.ReceiptError("worktree_dirty")):
            with self.assertRaises(Done) as caught:
                prepare.main()
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertEqual(caught.exception.metadata["gc.failure_reason"],
                         prepare.wt.FAIL_CLOSED)
        self.assertEqual(caught.exception.metadata["marble.worktree_cleanup"], "pending")


    def test_worktree_identity_is_unique_per_pass(self):
        """ma-e5fhd: the slot was named by step id, so an earlier pass's
        unmerged worktree at post-update-pass.plan.item.1.apply broke prepare."""
        formula = (CITY / "formulas" / "marble-change.toml").read_text()
        templates = set()
        for block in formula.split("[[template]]")[1:]:
            for key in ("marble.worktree_bead", "marble.worktree_receipt"):
                if f'"{key}" = ' in block:
                    templates.add(block.split(f'"{key}" = "', 1)[1].split('"', 1)[0])
        self.assertEqual(len(templates), 1, templates)
        template = templates.pop()
        target = "post-update-pass.plan.item.1"
        slots = {p: wt.component(template.replace("{pass}", p).replace("{target}", target))
                 for p in ("ma-e5fhd", "ma-next")}
        self.assertNotEqual(slots["ma-e5fhd"], slots["ma-next"])
        self.assertNotIn(target + ".apply", slots.values())
        self.assertEqual(slots["ma-e5fhd"], "ma-e5fhd-post-update-pass.plan.item.1.apply")

    def test_failed_prepare_closes_its_apply_step_as_skipped(self):
        """ma-e5fhd: prepare failed, yet the apply step ran and committed
        fcd2ace on top of a stale worktree. A failed prepare closes it."""
        bead = "ma-e5fhd/post-update-pass.plan.item.1.apply"
        steps = [
            {"id": "ma-apply", "status": "open", "metadata": {
                "gc.run_target": "maintainer", "gc.root_bead_id": "ma-e5fhd",
                "marble.change": "c1", "marble.worktree_bead": bead}},
            {"id": "ma-deploy", "status": "open", "metadata": {
                "gc.run_target": "runner", "gc.root_bead_id": "ma-e5fhd",
                "marble.change": "c1", "marble.worktree_bead": bead}},
            {"id": "ma-other", "status": "open", "metadata": {
                "gc.run_target": "maintainer", "gc.root_bead_id": "ma-e5fhd",
                "marble.change": "c1", "marble.worktree_bead": "ma-old/x.apply"}},
            {"id": "ma-done", "status": "closed", "metadata": {
                "gc.run_target": "maintainer", "gc.root_bead_id": "ma-e5fhd",
                "marble.change": "c1", "marble.worktree_bead": bead}},
        ]
        bd_calls = []

        def fake_bd(*args):
            bd_calls.append(args)
            return json.dumps(steps) if args[0] == "list" else ""

        error = prepare.wt.ReceiptError(
            "cleanup: pending for /srv/marble/city/.gc/worktrees/post-update-pass.plan.item.1.apply: "
            "gc worktree cleanup failed (exit 1): worktree HEAD is not merged into local base "
            '"origin/main" at c5d5e6da9e2472057f972594719a083a943916aa')
        summaries = []
        with mock.patch.object(prepare.wt, "worktree_for", side_effect=error), \
             mock.patch.object(prepare, "bd", side_effect=fake_bd), \
             mock.patch.object(prepare, "done", side_effect=lambda o, s, m=None, r=None: (
                 summaries.append(s), self.record(o, s, m, r))), \
             mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD": bead,
                                          "GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1",
                                          "MARBLE_PASS": "ma-e5fhd"}, clear=False):
            with self.assertRaises(Done) as caught:
                prepare.main()
        self.assertEqual(caught.exception.outcome, "fail")
        listed = [c for c in bd_calls if c[0] == "list"]
        self.assertEqual(len(listed), 1)
        self.assertIn("gc.root_bead_id=ma-e5fhd", listed[0])
        self.assertIn("marble.change=c1", listed[0])
        touched = [c[1] for c in bd_calls if c[0] in ("update", "close")]
        self.assertEqual(touched, ["ma-apply", "ma-apply"])
        update = next(c for c in bd_calls if c[0] == "update")
        self.assertIn("gc.outcome=skipped", update)
        close = next(c for c in bd_calls if c[0] == "close")
        self.assertNotIn("--force", close)
        self.assertIn("ma-apply was closed as skipped", summaries[0])

    def test_failed_prepare_still_fails_when_apply_cannot_be_closed(self):
        with mock.patch.object(prepare.wt, "worktree_for",
                               side_effect=prepare.wt.ReceiptError("worktree_dirty")), \
             mock.patch.object(prepare, "bd",
                               side_effect=subprocess.CalledProcessError(1, ["bd"])), \
             mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1",
                                          "MARBLE_PASS": "ma-e5fhd"}, clear=False):
            with self.assertRaises(Done) as caught:
                prepare.main()
        self.assertEqual(caught.exception.outcome, "fail")
        self.assertEqual(caught.exception.metadata["gc.failure_reason"], prepare.wt.FAIL_CLOSED)


class PrepareLanesTest(unittest.TestCase):
    """prepare gives each lane with files its own worktree (ADR-0015 step 5)."""

    OLD_KEYS = {"marble.worktree_receipt", "marble.worktree_pass", "marble.worktree_path",
                "marble.worktree_branch", "marble.worktree_base_sha",
                "marble.worktree_attempt_id", "marble.worktree_cleanup"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state, self.marble = self.root / "state", self.root / "marble"
        self.state.mkdir()
        self.marble.mkdir()
        self.made, self.fetched = [], []
        for patch in (
            mock.patch.object(prepare, "PASS_DIR", self.root),
            mock.patch.object(prepare, "CLONE", str(self.state)),
            mock.patch.object(prepare.wt, "worktree_for", side_effect=self.worktree_for),
            mock.patch.object(prepare, "git", side_effect=self.fake_git),
            mock.patch.object(prepare, "done", side_effect=self.record),
            mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD": "p1/c1.apply",
                                         "GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1"}, clear=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def plan(self, files, marble=None):
        (self.root / "plan.json").write_text(json.dumps({"changes": [
            {"change_id": "c1", "files": ",".join(files)}]}))
        return mock.patch.object(prepare, "MARBLE_CLONE", str(marble or self.state))

    def worktree_for(self, bead, base_ref=None, repo=None):
        self.made.append((bead, str(repo)))
        return {"path": f"/wt/{bead}", "branch": f"marble/{bead}", "base_sha": "a" * 40,
                "attempt_id": f"id-{bead}", "cleanup": "not-needed"}

    def fake_git(self, *args, repo=None):
        if args[0] == "fetch":
            self.fetched.append(str(repo))
        return "abc1234"

    def record(self, outcome, summary, metadata=None, root_metadata=None):
        raise Done(outcome, metadata)

    def prepare(self):
        with self.assertRaises(Done) as caught:
            prepare.main()
        self.assertEqual(caught.exception.outcome, "pass")
        return caught.exception.metadata

    def test_a_state_change_gets_one_worktree_and_todays_metadata(self):
        with self.plan(["openclaw.quadlets"], marble=self.marble):
            meta = self.prepare()
        self.assertEqual(self.made, [("p1/c1.apply", str(self.state))])
        self.assertEqual(set(meta), self.OLD_KEYS)

    def test_a_marble_change_works_in_marbles_own_clone(self):
        with self.plan(["marble/city/assets/x.py"], marble=self.marble):
            meta = self.prepare()
        self.assertEqual(self.made, [("p1/c1.apply", str(self.marble))])
        self.assertEqual(self.fetched, [str(self.marble)])
        self.assertEqual(set(meta), self.OLD_KEYS)

    def test_a_change_in_both_lanes_gets_a_second_worktree_from_marbles_clone(self):
        with self.plan(["marble/city/assets/x.py", "openclaw.quadlets"], marble=self.marble):
            meta = self.prepare()
        self.assertEqual(self.made, [("p1/c1.apply", str(self.state)),
                                     ("p1/c1.apply.marble", str(self.marble))])
        self.assertEqual(self.fetched, [str(self.state), str(self.marble)])
        self.assertEqual(meta["marble.worktree_path"], "/wt/p1/c1.apply")
        self.assertEqual(meta["marble.marble_worktree_bead"], "p1/c1.apply.marble")
        self.assertEqual(meta["marble.marble_worktree_path"], "/wt/p1/c1.apply.marble")
        self.assertTrue(self.OLD_KEYS < set(meta))

    def test_both_lanes_in_one_clone_get_one_worktree_as_before(self):
        """While Marble's clone is the state clone the lanes are dormant: one
        worktree from the state clone and today's metadata, whatever the files."""
        for files in (["marble/city/assets/x.py", "openclaw.quadlets"], ["marble/city/assets/x.py"]):
            self.made, self.fetched = [], []
            with self.plan(files):
                meta = self.prepare()
            self.assertEqual(self.made, [("p1/c1.apply", str(self.state))])
            self.assertEqual(self.fetched, [str(self.state)])
            self.assertEqual(set(meta), self.OLD_KEYS)

    def test_a_broken_plan_gets_the_state_worktree_as_before(self):
        (self.root / "plan.json").write_text(json.dumps({"changes": ["c1"]}))
        with mock.patch.object(prepare, "MARBLE_CLONE", str(self.marble)):
            meta = self.prepare()
        self.assertEqual(self.made, [("p1/c1.apply", str(self.state))])
        self.assertEqual(set(meta), self.OLD_KEYS)

    def test_no_plan_gets_the_state_worktree_as_before(self):
        with mock.patch.object(prepare, "MARBLE_CLONE", str(self.marble)):
            meta = self.prepare()
        self.assertEqual(self.made, [("p1/c1.apply", str(self.state))])
        self.assertEqual(set(meta), self.OLD_KEYS)


class DeployReceiptGuardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "plan.json").write_text(json.dumps({"changes": [{
            "change_id": "c1", "class": "fix", "title": "a fix", "files": "f",
            "units": "u", "check": "true", "issue": ""}]}))
        self.receipt = {key: "x" for key in wt.IDENTITY}
        self.receipt.update({
            "bead_id": "m1.apply", "attempt_id": "attempt-1", "branch": "marble/m1-apply",
            "path": str(self.root / "worktrees" / "m1-apply"), "repo": str(self.root / "repo"),
            "cleanup": "not-needed",
        })
        for patch in (
            mock.patch.object(_common, "PASS_DIR", self.root),
            mock.patch.dict(os.environ, {
                "GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD": "m1.apply",
                "GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1",
                "MARBLE_PASS_DIR": str(self.root),
                "MARBLE_CLONE": str(self.root / "repo")}, clear=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write_receipt(self, **overrides):
        receipt = {**self.receipt, **overrides}
        path = deploy.wt.receipt_path("m1.apply", pass_dir=self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt))
        return receipt

    def reload_deploy(self):
        deploy_spec.loader.exec_module(deploy)

    def test_deploy_uses_prepare_bead_and_verifies_before_push(self):
        self.write_receipt()
        identity_calls = []
        calls = []
        with mock.patch.object(sys.modules["native_worktree"], "verify_identity",
                               side_effect=lambda *a, **k: identity_calls.append((a, k))), \
             mock.patch.object(sys.modules["native_worktree"], "verify", return_value={}):
            self.reload_deploy()
        self.assertEqual(deploy.WORKTREE, self.receipt["path"])
        self.assertEqual(deploy.RECEIPT[0], "m1.apply")
        self.assertEqual(str(identity_calls[0][1]["repo"]), "/srv/marble/openclaw-config")
        def verify_identity(receipt, **kwargs):
            calls.append(("identity", receipt, kwargs))
            return receipt

        def verify(**kwargs):
            calls.append(("verify", kwargs))
            return {}

        identity = sys.modules["native_worktree"].verify_identity
        native_verify = sys.modules["native_worktree"].verify
        sys.modules["native_worktree"].verify_identity = verify_identity
        sys.modules["native_worktree"].verify = verify
        try:
            with mock.patch.object(deploy, "git", side_effect=["abc123", "abc123", "", "", "abc123", "abc123"]), \
                 mock.patch.object(deploy, "live_claims", return_value=(set(), set())), \
                 mock.patch.object(deploy, "done", side_effect=lambda outcome, summary, metadata=None, root_metadata=None: (_ for _ in ()).throw(Done(outcome, metadata or {}))), \
                 mock.patch.object(deploy.subprocess, "run", side_effect=lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr="")), \
                 mock.patch.object(deploy, "notice"), \
                 mock.patch.object(deploy, "restart_units", return_value=["a.service"]), \
                 mock.patch.object(deploy, "unit_kinds", return_value={"a.service": "service"}):
                with self.assertRaises(Done):
                    deploy.push_main()
        finally:
            sys.modules["native_worktree"].verify_identity = identity
            sys.modules["native_worktree"].verify = native_verify
        self.assertEqual(len(calls), 2, f"verification calls: {calls}")
        self.assertEqual([c[0] for c in calls], ["identity", "verify"])
        self.assertEqual(calls[0][1]["attempt_id"], "attempt-1")
        self.assertEqual(calls[1][1]["repo"], "/srv/marble/openclaw-config")

    def test_deploy_without_receipt_pushes_nothing(self):
        self.reload_deploy()
        self.assertIsNone(deploy.RECEIPT)
        with mock.patch.object(deploy, "git", return_value="abc123"), \
             mock.patch.object(deploy, "done", side_effect=lambda outcome, summary, metadata=None, root_metadata=None: (_ for _ in ()).throw(Done(outcome, metadata or {}))), \
             mock.patch.object(deploy.subprocess, "run", side_effect=AssertionError("unexpected push")):
            with self.assertRaises(Done) as caught:
                deploy.push_main()
        self.assertEqual(caught.exception.outcome, "fail")


class StallHandoffTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pass_dir = self.root / "passes" / "p1"
        receipts = self.pass_dir / "worktrees"
        receipts.mkdir(parents=True)
        receipt = {key: "x" for key in wt.IDENTITY}
        receipt.update({"bead_id": "m1.apply", "repo": str(self.root / "repo"),
                        "path": str(self.root / "worktree"), "branch": "marble/m1-apply",
                        "attempt_id": "attempt-1"})
        (receipts / "m1.apply.json").write_text(json.dumps(receipt))
        (receipts / "receipt-repo").write_text(str(self.root / "repo") + "\n")
        self.step = {"id": "m1.apply", "metadata": {
            "marble.change": "c1", "marble.worktree_receipt": "m1.apply",
            "marble.worktree_pass": str(self.pass_dir)}}
        for patch in (
            mock.patch.object(stall_watch, "run", return_value=""),
            mock.patch.object(stall_watch, "sessions", return_value=[]),
            mock.patch.object(stall_watch, "skip_model_steps"),
            mock.patch.object(stall_watch, "PASSES", self.root / "passes"),
            mock.patch.object(stall_watch.sys, "path", list(sys.path)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def end(self):
        notes = []
        with mock.patch.object(stall_watch, "run", side_effect=lambda *a, **k: notes.append((a, k)) or ""):
            stall_watch.end_model_work(self.step, "p1", "m1.apply",
                                       datetime(2026, 1, 1, tzinfo=timezone.utc))
        return notes

    def test_stall_watch_reads_prepare_pass_receipt(self):
        calls = []
        fake = SimpleNamespace(read_receipt=wt.read_receipt,
                               verify_identity=lambda *a, **k: calls.append("identity"),
                               verify=lambda *a, **k: calls.append("verify"))
        with mock.patch.dict(sys.modules, {"native_worktree": fake}):
            notes = self.end()
        self.assertEqual(calls, ["identity", "verify"])
        note = next(a.removeprefix("marble.notes=") for c in notes for a in c[0] if isinstance(a, str) and a.startswith("marble.notes="))
        self.assertIn("still matches its native receipt", note)
        self.assertNotIn("model-stalled", note)

    def test_stall_watch_checks_the_marble_sides_receipt_too(self):
        receipt = json.loads((self.pass_dir / "worktrees" / "m1.apply.json").read_text())
        marble = {**receipt, "bead_id": "m1.apply.marble", "path": str(self.root / "marble-wt")}
        (self.pass_dir / "worktrees" / "m1.apply.marble.json").write_text(json.dumps(marble))
        self.step["metadata"]["marble.marble_worktree_bead"] = "m1.apply.marble"
        calls = []
        fake = SimpleNamespace(read_receipt=wt.read_receipt,
                               verify_identity=lambda r, **k: calls.append(("identity", k["bead_id"])),
                               verify=lambda receipt, **k: calls.append(("verify", receipt["bead_id"])))
        with mock.patch.dict(sys.modules, {"native_worktree": fake}):
            notes = self.end()
        self.assertEqual(calls, [("identity", "m1.apply"), ("verify", "m1.apply"),
                                 ("identity", "m1.apply.marble"), ("verify", "m1.apply.marble")])
        note = next(a.removeprefix("marble.notes=") for c in notes for a in c[0] if isinstance(a, str) and a.startswith("marble.notes="))
        self.assertIn("still match their native receipts", note)
        (self.pass_dir / "worktrees" / "m1.apply.marble.json").unlink()
        with mock.patch.dict(sys.modules, {"native_worktree": fake}):
            notes = self.end()
        note = next(a.removeprefix("marble.notes=") for c in notes for a in c[0] if isinstance(a, str) and a.startswith("marble.notes="))
        self.assertIn("could not be verified", note)

    def test_missing_receipt_is_not_a_model_failure(self):
        (self.pass_dir / "worktrees" / "m1.apply.json").unlink()
        notes = self.end()
        note = next(a.removeprefix("marble.notes=") for c in notes for a in c[0] if isinstance(a, str) and a.startswith("marble.notes="))
        self.assertIn("could not be verified", note)
        self.assertNotIn("model-stalled", note)
        self.assertNotIn("model-stalled", str([c[1] for c in notes if c[0][:3] == ("gc", "bd", "update")]))


class FactoryUpgradeReceiptTest(unittest.TestCase):
    def test_raw_receipt_path_is_not_trusted(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        pass_dir = Path(temp.name)
        state = {"tag": "t", "previous": "o", "what": "tools", "commit": "abc",
                 "worktree_receipt": "/tmp/attacker-controlled.json",
                 "worktree_bead": "p/upgrade"}
        (pass_dir / "factory.json").write_text(json.dumps(state))
        calls = []
        with mock.patch.object(factory_upgrade, "PASS_DIR", pass_dir), \
             mock.patch.object(factory_upgrade, "done", side_effect=lambda outcome, summary, metadata=None, root_metadata=None: calls.append(((outcome, summary), metadata or {})) or (_ for _ in ()).throw(Done(outcome, metadata or {}))), \
             mock.patch.object(factory_upgrade.deploy, "git", side_effect=AssertionError("must not guard the shared clone")):
            with self.assertRaises(Done):
                factory_upgrade.main()
        self.assertEqual(calls[0][1]["gc.failure_reason"], "clone_commit_guard")
        self.assertIn("worktree receipt", calls[0][0][1])

if __name__ == "__main__":
    unittest.main()
