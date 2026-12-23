#!/usr/bin/env python3
"""Tests for the undo step (ticket home-manager-832c.5.5).

The undo step is what a failed settle leads to: it reverts the change on main,
puts the old version back with the same restart set, and hands the restored
units to the same health script the settle step uses. These tests pin the
formula shape, the parity rule that makes a second run converge, the skip when
settle passed, the request the check reads, and that no failure can end as
success.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
FORMULA = (CITY / "formulas" / "marble-change.toml").read_text()

sys.path.insert(0, str(STEPS))
try:
    spec = importlib.util.spec_from_file_location("undo_step", STEPS / "undo.py")
    undo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(undo)
finally:
    sys.path.remove(str(STEPS))


class Done(Exception):
    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome, self.summary, self.metadata = outcome, summary, metadata


def stub_git(answers, history=None):
    """A git that answers by the start of its arguments, and records each call."""
    calls = []
    if history is not None:
        answers = list(answers) + [("log --format=", history)]

    def run(repo, *args):
        key = " ".join(args)
        calls.append((str(repo),) + args)
        for prefix, answer in answers:
            if key.startswith(prefix):
                return answer
        raise AssertionError(f"unexpected git: {key}")

    return run, calls


def history(*commits):
    """origin/main as `git log --format=%H%x1f%B%x1e` prints it, newest first.

    Each commit is (sha, message lines)."""
    return "".join(f"{sha}\x1f" + "\n".join(lines) + "\x1e" for sha, lines in commits)


class FormulaTest(unittest.TestCase):
    """The formula declares the undo step after the settle step, and bounds it."""

    def template(self, step):
        return next(t for t in tomllib.loads(FORMULA)["template"]
                    if t["id"] == "{target}." + step)

    def test_the_undo_step_runs_after_the_settle_step(self):
        step = self.template("undo")
        self.assertEqual(step["needs"], ["{target}.settle"])
        self.assertEqual(step["metadata"]["marble.step"], "undo")
        self.assertEqual(step["metadata"]["marble.change"], "{change_id}")

    def test_the_undo_check_is_the_same_script_with_bounded_attempts(self):
        step = self.template("undo")
        self.assertEqual(step["check"]["max_attempts"], 5)
        self.assertEqual(step["check"]["check"]["path"],
                         self.template("settle")["check"]["check"]["path"])
        self.assertEqual(step["check"]["check"]["timeout"], "60s")

    def test_the_undo_iteration_is_there_and_executable(self):
        script = STEPS / "undo.py"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK), f"{script} is not executable")

    def test_the_formula_has_no_wait_in_it(self):
        self.assertNotIn("sleep", FORMULA)


class ParityTest(unittest.TestCase):
    """A commit is applied while an even number of commits revert it."""

    def setUp(self):
        holder = mock.patch.object(undo, "PASS", "p1")
        holder.start()
        self.addCleanup(holder.stop)
        self.addCleanup(setattr, undo, "_HISTORY", None)

    def applied(self, commits):
        undo._HISTORY = list(commits)
        return undo.applied_commits("c1")

    def test_a_change_that_main_holds_is_applied(self):
        self.assertEqual(self.applied([("c1sha", ["fix: x", "", "Marble-Change: p1/c1"])]), ["c1sha"])

    def test_a_change_that_main_reverted_is_not_applied(self):
        self.assertEqual(self.applied([
            ("r1", ["Revert \"fix: x\"", "", "This reverts commit c1sha."]),
            ("c1sha", ["fix: x", "", "Marble-Change: p1/c1"]),
        ]), [])

    def test_a_revert_of_the_revert_puts_the_change_back(self):
        self.assertEqual(self.applied([
            ("r2", ["Reapply \"fix: x\"", "", "This reverts commit r1."]),
            ("r1", ["Revert \"fix: x\"", "", "This reverts commit c1sha."]),
            ("c1sha", ["fix: x", "", "Marble-Change: p1/c1"]),
        ]), ["c1sha"])

    def test_another_change_and_another_pass_do_not_count(self):
        self.assertEqual(self.applied([
            ("c2sha", ["fix: y", "", "Marble-Change: p1/c10"]),
            ("c3sha", ["fix: z", "", "Marble-Change: p2/c1"]),
        ]), [])

    def test_the_newest_applied_commit_is_reverted_first(self):
        self.assertEqual(self.applied([
            ("b2", ["fix: two", "", "Marble-Change: p1/c1"]),
            ("b1", ["fix: one", "", "Marble-Change: p1/c1"]),
        ]), ["b2", "b1"])


class RestoreTest(unittest.TestCase):
    """The revert is a real commit in a real repository, and it names the files."""

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Marble")
        self.git("config", "user.email", "marble@example.invalid")
        (self.repo / "keep.txt").write_text("old\n")
        self.git("add", "--", "keep.txt")
        self.git("commit", "-q", "-m", "chore: keep")
        (self.repo / "added.txt").write_text("new\n")
        self.git("add", "--", "added.txt")
        self.git("commit", "-q", "-m", "fix: add a file", "-m", "Marble-Change: p1/c1")
        self.sha = self.git("rev-parse", "HEAD")

    def test_the_revert_commit_restores_the_old_tree(self):
        paths, head = undo.restore([self.sha], self.repo)
        self.assertEqual(paths, ["added.txt"])
        self.assertNotEqual(head, self.sha)
        self.assertFalse((self.repo / "added.txt").exists())
        self.assertIn(f"This reverts commit {self.sha}.", self.git("log", "-1", "--format=%B"))

    def test_a_second_revert_of_the_same_commit_conflicts(self):
        undo.restore([self.sha], self.repo)
        with self.assertRaises(undo.UndoError):
            undo.restore([self.sha], self.repo)


class MainTest(unittest.TestCase):
    """Settle decides whether there is anything to undo, and every error fails."""

    PLAN = {"changes": [{"change_id": "c1", "title": "a fix", "check": "curl -f localhost"}]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pass_dir = Path(temp.name) / "passes" / "p1"
        self.pass_dir.mkdir(parents=True)
        (self.pass_dir / "plan.json").write_text(json.dumps(self.PLAN))
        (self.pass_dir / "state").mkdir()

    def run_main(self, verdict=("passed", None), record=("applied", {"marble.units": "a.service",
                                                                     "marble.kinds": '{"a.service": "service"}'}, None),
                 cid="c1", operation=None):
        captured = []

        def done(outcome, summary, metadata=None, root_metadata=None):
            captured.append((outcome, summary, metadata or {}))
            return Done(outcome, summary, metadata or {})

        patches = [mock.patch.object(undo, "PASS_DIR", self.pass_dir),
                   mock.patch.object(undo, "settle_result", return_value=verdict),
                   mock.patch.object(undo.settle, "deploy_record", return_value=record),
                   mock.patch.object(undo.settle, "write_request",
                                     side_effect=self.capture_request),
                   mock.patch.object(undo, "done", done),
                   mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": cid}),
                   mock.patch.object(undo.unit_claims, "held_by_others",
                                     return_value=list(getattr(self, "held", [])))]
        if operation is not None:
            patches.append(mock.patch.object(undo, "undo", side_effect=operation))
        with self.subTest(cid=cid):
            for patch in patches:
                patch.start()
            try:
                undo.main()
            finally:
                for patch in reversed(patches):
                    patch.stop()
        return captured, getattr(self, "request", None)

    def capture_request(self, request):
        self.request = request

    def test_a_settle_that_passed_leaves_nothing_to_undo(self):
        captured, request = self.run_main()
        self.assertEqual(captured[0][0], "pass")
        self.assertEqual(captured[0][2]["marble.undo"], "skipped")
        self.assertEqual(request["kind"], "undo")
        self.assertEqual(request["deploy"], "skipped")
        self.assertEqual(request["feedback"], "c1-undo-check-feedback.md")

    def test_a_unit_a_fault_agent_claimed_is_handed_over_by_an_undo(self):
        seen = []
        def fake_undo(cid, change, meta, feedback, claimed=""):
            seen.append((cid, claimed))
            return Done("pass", "undone", {"marble.undo": "undone"})
        self.held = ["loving-kypris/a (held by fault-agent for ma-f1)"]
        self.run_main(operation=fake_undo)
        self.assertEqual(seen, [("c1", "loving-kypris/a (held by fault-agent for ma-f1)")])

    def test_a_missing_settle_bead_leaves_nothing_to_undo(self):
        captured, _ = self.run_main(verdict=("missing", None))
        self.assertEqual(captured[0][2]["marble.undo"], "skipped")

    def test_a_settle_that_failed_asks_for_the_undo(self):
        seen = []

        def fake_undo(cid, change, meta, feedback):
            seen.append((cid, change["title"], feedback))
            return Done("pass", "undone", {"marble.undo": "undone"})

        self.run_main(verdict=("failed", None), operation=fake_undo)
        self.assertEqual(seen, [("c1", "a fix", "c1-undo-check-feedback.md")])

    def test_a_settle_that_cannot_be_read_fails_the_step(self):
        captured, _ = self.run_main(verdict=("unreadable", "bd said no"))
        self.assertEqual(captured[0][0], "fail")
        self.assertIn("bd said no", captured[0][1])

    def test_a_deploy_that_applied_nothing_leaves_nothing_to_undo(self):
        captured, request = self.run_main(verdict=("failed", None),
                                          record=("skipped", {}, None))
        self.assertEqual(captured[0][2]["marble.undo"], "skipped")
        self.assertEqual(request["deploy"], "skipped")

    def test_an_unknown_change_fails_the_step(self):
        captured, _ = self.run_main(cid="c9")
        self.assertEqual(captured[0][0], "fail")
        self.assertIn("not in plan.json", captured[0][1])

    def test_no_change_metadata_fails_the_step(self):
        captured, _ = self.run_main(cid="")
        self.assertEqual(captured[0][0], "fail")


class UndoTest(unittest.TestCase):
    """The operation: converge, push, redeploy, and never claim success."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pass_dir = Path(temp.name)
        holder = mock.patch.object(undo, "PASS_DIR", self.pass_dir)
        holder.start()
        self.addCleanup(holder.stop)
        # A revert writes a tombstone, a failed-pass capture and a model
        # outcome. Run in the container, these tests once wrote 14 fake
        # reverts of omniroute/marble-free into the live ledgers, which
        # demote that model; each ledger goes to scratch here.
        scratch = self.pass_dir / "state"
        holder = mock.patch.dict(os.environ, {
            "MARBLE_TOMBSTONES": str(scratch / "tombstones.json"),
            "MARBLE_FAILED_CAPTURES": str(scratch / "failed-passes"),
            "MARBLE_MODEL_OUTCOMES": str(scratch / "model-outcomes.json"),
        })
        holder.start()
        self.addCleanup(holder.stop)
        self.addCleanup(setattr, undo, "_HISTORY", None)
        holder = mock.patch.object(undo, "PASS", "p1")
        holder.start()
        self.addCleanup(holder.stop)
        self.requests = []
        holder = mock.patch.object(undo.settle, "write_request",
                                   side_effect=self.requests.append)
        holder.start()
        self.addCleanup(holder.stop)
        holder = mock.patch.object(undo, "drop", return_value=None)
        holder.start()
        self.addCleanup(holder.stop)

    def run_undo(self, change, meta, git, restore=None, redeploy=None, evidence=None):
        captured = []

        def done(outcome, summary, metadata=None, root_metadata=None):
            captured.append((outcome, summary, metadata or {}))
            return Done(outcome, summary, metadata or {})

        patches = [mock.patch.object(undo, "git", side_effect=git),
                   mock.patch.object(undo, "checkout", return_value=Path("/tmp/undo-tree")),
                   mock.patch.object(undo, "restore", side_effect=restore),
                   mock.patch.object(undo, "redeploy", side_effect=redeploy),
                   mock.patch.object(undo, "done", done),
                   mock.patch.object(undo, "evidence", return_value=evidence or {})]
        for patch in patches:
            patch.start()
        try:
            undo.undo("c1", change, meta, "c1-undo-check-feedback.md")
        finally:
            for patch in reversed(patches):
                patch.stop()
        return captured

    CHANGE = {"change_id": "c1", "title": "a fix", "check": "curl -f localhost"}
    META = {"marble.units": "a.service b.timer", "marble.kinds": '{"b.timer": "timer"}'}

    def test_a_failed_change_is_reverted_pushed_and_put_back(self):
        git, calls = stub_git([("fetch", ""), ("rev-parse origin/main", "main1"),
                               ("push", ""), ("rev-parse HEAD", "revert1")],
                              history=history(("c1sha", ["fix: x", "", "Marble-Change: p1/c1"])))
        orders = []

        def restore(order, root):
            orders.append((order, root))
            return ["marble/city/a.py"], "revert1"

        captured = self.run_undo(self.CHANGE, self.META, git, restore=restore,
                                 redeploy=lambda paths, units, kinds, root, head: None)
        self.assertEqual(captured[0][0], "pass")
        self.assertEqual(captured[0][2]["marble.undo"], "undone")
        self.assertEqual(orders, [(["c1sha"], Path("/tmp/undo-tree"))])
        self.assertIn("push", " ".join(" ".join(c[1:]) for c in calls))
        self.assertEqual(self.requests[0]["deploy"], "applied")
        self.assertEqual(self.requests[0]["units"], ["a.service", "b.timer"])
        record_ = json.loads((self.pass_dir / "c1-undo.json").read_text())
        self.assertEqual(record_["status"], "undone")
        self.assertEqual(record_["revert"], "revert1")
        self.assertEqual(record_["units"], ["a.service", "b.timer"])

    REVERTED = (("revert1", ["Revert \"fix: x\"", "", "This reverts commit c1sha."]),
                ("c1sha", ["fix: x", "", "Marble-Change: p1/c1"]))

    def assert_not_redone(self, head_now, *commits):
        git, _ = stub_git([("fetch", ""), ("rev-parse origin/main", head_now)],
                          history=history(*commits))
        captured = self.run_undo(
            self.CHANGE, self.META, git,
            restore=lambda *a: self.fail("the worktree must not be used again"),
            redeploy=lambda *a: self.fail("the units must not be restarted again"),
            evidence={"status": "undone", "head": "revert1", "revert": "revert1"})
        self.assertEqual(captured[0][0], "pass")
        self.assertEqual(captured[0][2]["marble.undo"], "undone")
        self.assertIn("already undone", captured[0][1])
        self.assertEqual(self.requests[0]["deploy"], "applied")

    def test_a_second_attempt_does_not_deploy_again(self):
        self.assert_not_redone("revert1", *self.REVERTED)

    def test_another_push_after_the_undo_does_not_deploy_again(self):
        self.assert_not_redone("other1", ("other1", ["feat: y"]), *self.REVERTED)

    def test_a_change_applied_again_after_the_undo_is_undone_again(self):
        git, _ = stub_git([("fetch", ""), ("rev-parse", "again1"), ("push", "")],
                          history=history(
                              ("again1", ["Revert \"Revert \"fix: x\"\"", "",
                                          "This reverts commit revert1."]), *self.REVERTED))
        orders = []
        self.run_undo(self.CHANGE, self.META, git,
                      restore=lambda order, root: orders.append(order) or (["a.py"], "again2"),
                      redeploy=lambda *a: None,
                      evidence={"status": "undone", "head": "revert1", "revert": "revert1"})
        self.assertEqual(orders, [["c1sha"]])

    def push_race(self, pushes):
        """An undo whose pushes answer in turn: True lands, False is rejected."""
        answers = list(pushes)
        calls = []

        def git(repo, *args):
            key = " ".join(args)
            calls.append(key)
            if key.startswith("fetch") or key.startswith("rebase"):
                return ""
            if key.startswith("rev-parse origin/main"):
                return "main1"
            if key.startswith("rev-parse HEAD"):
                return "rebased1"
            if key.startswith("log --format="):
                return history(("c1sha", ["fix: x", "", "Marble-Change: p1/c1"]))
            if key.startswith("push"):
                if answers.pop(0):
                    return ""
                raise undo.UndoError("git push failed: non-fast-forward")
            raise AssertionError(key)

        captured = self.run_undo(self.CHANGE, self.META, git,
                                 restore=lambda order, root: (["a.py"], "revert1"),
                                 redeploy=lambda *a: None)
        return captured, calls

    def test_a_push_another_agent_won_is_rebased_and_pushed_again(self):
        captured, calls = self.push_race([False, True])
        self.assertEqual(captured[0][2]["marble.undo"], "undone")
        self.assertEqual(captured[0][2]["marble.revert"], "rebased1")
        self.assertIn("rebase -q origin/main", calls)
        self.assertEqual(sum(c.startswith("push") for c in calls), 2)

    def test_a_push_rejected_twice_fails_the_undo(self):
        with self.assertRaises(undo.UndoError):
            self.push_race([False, False])

    def test_an_install_that_fails_never_reports_success(self):
        git, _ = stub_git([("fetch", ""), ("rev-parse origin/main", "main1"), ("push", ""),
                           ("rev-parse HEAD", "revert1")],
                          history=history(("c1sha", ["fix: x", "", "Marble-Change: p1/c1"])))
        with self.assertRaises(undo.UndoError):
            self.run_undo(self.CHANGE, self.META, git,
                          restore=lambda order, root: (["a.py"], "revert1"),
                          redeploy=lambda *a: "putting the old version back failed (exit 12): boom")

    def test_a_revert_already_on_main_only_redeploys(self):
        git, calls = stub_git([("fetch", ""), ("rev-parse origin/main", "main9"),
                               ("show --name-only --format= c1sha", "marble/city/a.py\n")],
                              history=history(
                                  ("r1", ["Revert \"fix: x\"", "", "This reverts commit c1sha."]),
                                  ("c1sha", ["fix: x", "", "Marble-Change: p1/c1"])))
        seen = []

        def redeploy(paths, units, kinds, root, head):
            seen.append((paths, units, kinds, head))
            return None

        captured = self.run_undo(self.CHANGE, self.META, git,
                                 restore=lambda *a: self.fail("nothing to revert"),
                                 redeploy=redeploy)
        self.assertEqual(captured[0][2]["marble.undo"], "undone")
        self.assertEqual(seen[0][0], ["marble/city/a.py"])
        self.assertEqual(seen[0][3], "main9")
        self.assertNotIn("push", " ".join(" ".join(c[1:]) for c in calls))

    def test_no_commit_on_main_skips_cleanly(self):
        git, _ = stub_git([("fetch", ""), ("rev-parse origin/main", "main1")],
                          history=history())
        captured = self.run_undo(self.CHANGE, self.META, git,
                                 restore=lambda *a: self.fail("should not restore"),
                                 redeploy=lambda *a: self.fail("should not redeploy"))
        self.assertEqual(captured[0][0], "pass")
        self.assertEqual(captured[0][2]["marble.undo"], "skipped")
        self.assertIn("no commit landed on main", captured[0][1])

    def test_the_step_is_executable(self):
        self.assertTrue(os.access(STEPS / "undo.py", os.X_OK))




class SettleResultIsolationTest(unittest.TestCase):
    """settle_result() must ignore failed settle beads from earlier passes."""

    def test_ignores_failed_settle_from_earlier_pass(self):
        beads = [
            {"id": "s-old", "metadata": {"gc.root_bead_id": "gcg-old", "marble.step": "settle",
                                          "marble.change": "c1", "gc.outcome": "fail"}},
            {"id": "s-new", "metadata": {"gc.root_bead_id": "gcg-new", "marble.step": "settle",
                                          "marble.change": "c1", "gc.outcome": "pass"}},
        ]
        proc = mock.Mock(returncode=0, stdout=json.dumps(beads), stderr="")
        with mock.patch.object(undo, "PASS", "gcg-new"),              mock.patch.object(undo.subprocess, "run", return_value=proc):
            verdict, err = undo.settle_result("c1")
        self.assertIsNone(err)
        self.assertEqual(verdict, "passed")



class RecordRevertTest(unittest.TestCase):
    """A tombstone that cannot be written is said, not lost; a handover records none."""
    def test_a_failed_tombstone_write_is_said(self):
        err = mock.MagicMock()
        with mock.patch.object(undo.tombstones, "record_tombstone", side_effect=OSError("disk full")), \
             mock.patch.object(undo.sys, "stderr", err), \
             mock.patch.object(undo.deploy, "notice") as notice:
            undo.record_revert("c1", {"title": "t"}, ["a.txt"], ["x.service"], "abc", "")
        self.assertIn("could not record the revert of c1: disk full",
                      "".join(c.args[0] for c in err.write.call_args_list))
        notice.assert_called_once()
        self.assertIn("disk full", notice.call_args.args[1])

    def test_a_handover_records_nothing(self):
        with mock.patch.object(undo.tombstones, "record_tombstone") as rec:
            undo.record_revert("c1", {}, ["a.txt"], [], "abc", "fault-agent")
        rec.assert_not_called()

if __name__ == "__main__":
    unittest.main()
