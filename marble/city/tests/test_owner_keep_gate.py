#!/usr/bin/env python3
"""The owner-keep gate: a Marble change may not remove what the owner keeps.

On 2026-12-16 pass gcg-336422 removed CONTAINER_PRESERVE_CONFIG=true from the
foundryvtt unit (commit f65ed2b) and the owner's Foundry settings were lost. A
`# owner-keep:` marker in a unit section now names such a setting, and the push
step refuses a change that drops it (marble_core/domain/owner_keep.py,
deploy.gate_owner_keep). No host, no Forgejo, no pass: git is replaced, or is a
real git in a scratch repository.
"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
REPO = CITY.parents[1]
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.path.insert(0, str(ASSETS / "checks"))
sys.dont_write_bytecode = True

from marble_core.domain import owner_keep  # noqa: E402

# A unique module name: other tests load deploy.py into the same interpreter.
spec = importlib.util.spec_from_file_location("deploy_owner_keep", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

MARKER = ('# owner-keep: CONTAINER_PRESERVE_CONFIG=true reason="the launcher rewrites the config" '
          'decided=2026-12-19')
FOUNDRY = ("# FileName=foundryvtt\n[Container]\nContainerName=foundry\n" + MARKER + "\n"
           "Environment=CONTAINER_PRESERVE_CONFIG=true FOUNDRY_WORLD=savage-rifts\n"
           "Image=docker.io/felddy/foundryvtt:14\n")
RADICALE = "# FileName=radicale\n[Container]\nImage=docker.io/kozea/radicale:stable\n"
BUNDLE = FOUNDRY + "---\n" + RADICALE


def edit(text, old, new):
    assert old in text, old
    return text.replace(old, new)


class ParseTest(unittest.TestCase):
    def test_a_marker_keeps_its_tokens_its_reason_and_its_date(self):
        [marker] = owner_keep.markers(FOUNDRY)
        self.assertEqual(marker.tokens, ("CONTAINER_PRESERVE_CONFIG=true",))
        self.assertEqual(marker.reason, "the launcher rewrites the config")
        self.assertEqual(marker.decided, "2026-12-19")

    def test_a_marker_may_keep_several_tokens_and_a_quoted_one(self):
        [marker] = owner_keep.markers('#  owner-keep: A=1 B=2 "Exec=x y" reason="r" decided=2026-01-02\n')
        self.assertEqual(marker.tokens, ("A=1", "B=2", "Exec=x y"))

    def test_an_indented_marker_is_an_example_not_a_marker(self):
        self.assertEqual(owner_keep.markers('  # owner-keep: <TOKEN> reason="<why>" decided=YYYY-MM-DD\n'), [])

    def test_the_docs_that_show_the_syntax_carry_no_marker(self):
        for path in ("docs/runbooks/marble.md", "AGENTS.md"):
            self.assertEqual(owner_keep.markers((REPO / path).read_text()), [], path)

    def test_sections_are_named_by_file_name_and_kind(self):
        text = ("# FileName=marble\n[Container]\nImage=localhost/marble:1\n---\n"
                "# FileName=marble\n[Build]\nImageTag=localhost/marble:1\n")
        self.assertEqual(sorted(owner_keep.sections(text)), ["marble.build", "marble.container"])

    def test_a_token_counts_only_on_a_setting_line_and_as_a_whole_word(self):
        self.assertTrue(owner_keep.holds(FOUNDRY, "CONTAINER_PRESERVE_CONFIG=true"))
        self.assertFalse(owner_keep.holds(MARKER, "CONTAINER_PRESERVE_CONFIG=true"),
                         "the marker itself must not satisfy its own token")
        self.assertFalse(owner_keep.holds("Environment=CONTAINER_PRESERVE_CONFIG=trueish\n",
                                          "CONTAINER_PRESERVE_CONFIG=true"))
        self.assertFalse(owner_keep.holds("Environment=MY_CONTAINER_PRESERVE_CONFIG=true\n",
                                          "CONTAINER_PRESERVE_CONFIG=true"))


class ProblemsTest(unittest.TestCase):
    def whats(self, new, old=BUNDLE):
        return sorted((p["what"], p["unit"], tuple(p["tokens"])) for p in owner_keep.problems(old, new))

    def test_removing_a_kept_token_is_a_problem_naming_unit_token_and_reason(self):
        new = edit(BUNDLE, "CONTAINER_PRESERVE_CONFIG=true FOUNDRY", "FOUNDRY")
        found = owner_keep.problems(BUNDLE, new)
        self.assertEqual([(p["what"], p["unit"], p["tokens"]) for p in found],
                         [("token", "foundryvtt.container", ["CONTAINER_PRESERVE_CONFIG=true"])])
        line = owner_keep.describe(found[0])
        self.assertIn("foundryvtt.container", line)
        self.assertIn("`CONTAINER_PRESERVE_CONFIG=true`", line)
        self.assertIn("the launcher rewrites the config", line)
        self.assertIn("2026-12-19", line)

    def test_commenting_a_kept_token_out_removes_it(self):
        new = edit(BUNDLE, "Environment=CONTAINER", "#Environment=CONTAINER")
        self.assertEqual(self.whats(new), [("token", "foundryvtt.container",
                                            ("CONTAINER_PRESERVE_CONFIG=true",))])

    def test_indenting_the_marker_drops_it(self):
        new = edit(BUNDLE, MARKER, "  " + MARKER)
        self.assertEqual([w for w, _, _ in self.whats(new)], ["marker"])

    def test_dropping_the_marker_is_a_problem_even_when_the_token_stays(self):
        new = edit(BUNDLE, MARKER + "\n", "")
        self.assertEqual(self.whats(new), [("marker", "foundryvtt.container",
                                            ("CONTAINER_PRESERVE_CONFIG=true",))])

    def test_weakening_the_marker_is_a_problem(self):
        new = edit(BUNDLE, 'reason="the launcher rewrites the config"', 'reason="optional"')
        self.assertEqual([w for w, _, _ in self.whats(new)], ["marker"])

    def test_dropping_marker_and_token_reports_both(self):
        new = edit(edit(BUNDLE, MARKER + "\n", ""), "CONTAINER_PRESERVE_CONFIG=true ", "")
        self.assertEqual([w for w, _, _ in self.whats(new)], ["marker", "token"])

    def test_removing_the_marked_section_is_a_problem(self):
        self.assertEqual(self.whats(RADICALE), [("section", "foundryvtt.container",
                                                 ("CONTAINER_PRESERVE_CONFIG=true",))])

    def test_deleting_the_file_is_a_problem(self):
        self.assertEqual([w for w, _, _ in self.whats("")], ["section"])

    def test_an_unrelated_edit_is_no_problem(self):
        new = edit(edit(BUNDLE, "FOUNDRY_WORLD=savage-rifts", "FOUNDRY_WORLD=other"),
                   "radicale:stable", "radicale:latest")
        self.assertEqual(owner_keep.problems(BUNDLE, new), [])

    def test_moving_lines_inside_the_section_is_no_problem(self):
        new = edit(BUNDLE, "ContainerName=foundry\n" + MARKER + "\n", MARKER + "\nContainerName=foundry\n")
        self.assertEqual(owner_keep.problems(BUNDLE, new), [])

    def test_no_marker_no_problem(self):
        self.assertEqual(owner_keep.problems(RADICALE, ""), [])
        self.assertEqual(owner_keep.problems(RADICALE, "# FileName=radicale\n[Container]\n"), [])

    def test_another_units_section_does_not_satisfy_the_token(self):
        new = edit(BUNDLE, "CONTAINER_PRESERVE_CONFIG=true FOUNDRY", "FOUNDRY")
        new = edit(new, "Image=docker.io/kozea", "Environment=CONTAINER_PRESERVE_CONFIG=true\nImage=docker.io/kozea")
        self.assertEqual([w for w, _, _ in self.whats(new)], ["token"])

    def test_a_file_outside_the_bundle_is_one_section(self):
        old = "[Service]\n# owner-keep: Restart=always reason=\"r\" decided=2026-12-19\nRestart=always\n"
        found = owner_keep.problems(old, "[Service]\n# owner-keep: Restart=always reason=\"r\" "
                                         "decided=2026-12-19\n", file="systemd/user/x.service", bundle=False)
        self.assertEqual([(p["what"], p["unit"]) for p in found], [("token", "systemd/user/x.service")])
        self.assertIn("systemd/user/x.service", owner_keep.describe(found[0]))

    def test_a_token_missing_on_main_already_is_not_blamed_on_the_change(self):
        old = edit(BUNDLE, "CONTAINER_PRESERVE_CONFIG=true FOUNDRY", "FOUNDRY")
        self.assertEqual(owner_keep.problems(old, old), [])

    def test_the_report_refuses_with_its_reason_and_is_json_safe(self):
        report = owner_keep.report(owner_keep.problems(BUNDLE, RADICALE))
        self.assertEqual(report["state"], "refused")
        self.assertEqual(report["reason"], "owner_keep_refused")
        self.assertIn("foundryvtt.container", report["message"])
        json.dumps(report)
        self.assertEqual(owner_keep.report([])["state"], "allowed")


class PlanRemovalsTest(unittest.TestCase):
    keeps = owner_keep.kept(BUNDLE)

    def test_a_plan_that_says_it_removes_a_kept_key_is_named(self):
        found = owner_keep.plan_removals("Quiet foundry: remove CONTAINER_PRESERVE_CONFIG, the "
                                         "entrypoint warns about it.", self.keeps)
        self.assertEqual([(p["unit"], p["tokens"]) for p in found],
                         [("foundryvtt.container", ["CONTAINER_PRESERVE_CONFIG=true"])])

    def test_a_plan_that_keeps_it_is_not(self):
        self.assertEqual(owner_keep.plan_removals(
            "Set FOUNDRY_WORLD=other and keep CONTAINER_PRESERVE_CONFIG=true. Remove the old "
            "FOUNDRY_PROXY_PORT line.", self.keeps), [])


class DeployGateTest(unittest.TestCase):
    """deploy.gate_owner_keep reads both trees through git; git is replaced."""

    def setUp(self):
        self.files = {"origin/main:openclaw.quadlets": BUNDLE, "origin/main:AGENTS.md": "# AGENTS\n"}
        self.status = "M\topenclaw.quadlets"
        patch = mock.patch.object(deploy, "git", side_effect=self.git)
        patch.start()
        self.addCleanup(patch.stop)

    def git(self, *args, check=True):
        if args[:2] == ("diff", "--name-status"):
            self.assertEqual(args[-1], "origin/main..HEAD")
            return self.status
        if args[0] == "show":
            if args[1] not in self.files:
                raise RuntimeError(f"git show failed: {args[1]}")
            return self.files[args[1]]
        raise AssertionError(f"unexpected git {args}")

    def test_a_change_that_removes_a_kept_token_is_refused(self):
        self.files["HEAD:openclaw.quadlets"] = edit(BUNDLE, "CONTAINER_PRESERVE_CONFIG=true FOUNDRY", "FOUNDRY")
        report = deploy.gate_owner_keep()
        self.assertEqual(report["state"], "refused")
        self.assertEqual(report["reason"], "owner_keep_refused")
        self.assertIn("foundryvtt.container", report["message"])
        self.assertIn("CONTAINER_PRESERVE_CONFIG=true", report["message"])
        self.assertIn("the launcher rewrites the config", report["message"])

    def test_an_unrelated_edit_of_the_bundle_is_allowed(self):
        self.files["HEAD:openclaw.quadlets"] = edit(BUNDLE, "radicale:stable", "radicale:latest")
        self.assertIsNone(deploy.gate_owner_keep())

    def test_a_change_to_files_without_markers_reads_only_their_old_side(self):
        self.status = "M\tAGENTS.md\nA\tdocs/new.md"
        self.assertIsNone(deploy.gate_owner_keep())

    def test_a_rename_reads_the_old_name_and_a_deletion_is_empty(self):
        self.status = "D\topenclaw.quadlets"
        self.assertEqual(deploy.gate_owner_keep()["problems"][0]["what"], "section")
        self.status = "R090\topenclaw.quadlets\tbundle.quadlets"
        self.files["HEAD:bundle.quadlets"] = BUNDLE
        self.assertIsNone(deploy.gate_owner_keep(), "the renamed file still keeps its tokens")
        self.files["HEAD:bundle.quadlets"] = RADICALE
        self.assertEqual(deploy.gate_owner_keep()["problems"][0]["what"], "section")

    def test_an_unreadable_new_side_raises(self):
        with self.assertRaises(RuntimeError):
            deploy.gate_owner_keep()


class RealGitTest(unittest.TestCase):
    """The same gate over a real git in a scratch repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.run_git("init", "-q", "-b", "main")
        (self.root / "openclaw.quadlets").write_text(BUNDLE)
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "-m", "base")
        self.run_git("update-ref", "refs/remotes/origin/main", "HEAD")
        patch = mock.patch.object(deploy, "WORKTREE", str(self.root))
        patch.start()
        self.addCleanup(patch.stop)

    def run_git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)

    def commit(self, text):
        (self.root / "openclaw.quadlets").write_text(text)
        self.run_git("commit", "-q", "-am", "change")

    def test_the_f65ed2b_change_is_refused(self):
        self.commit(edit(BUNDLE, "CONTAINER_PRESERVE_CONFIG=true FOUNDRY", "FOUNDRY"))
        report = deploy.gate_owner_keep()
        self.assertEqual(report["state"], "refused")
        self.assertEqual([p["what"] for p in report["problems"]], ["token"])

    def test_an_unrelated_change_is_allowed(self):
        self.commit(edit(BUNDLE, "FOUNDRY_WORLD=savage-rifts", "FOUNDRY_WORLD=other"))
        self.assertIsNone(deploy.gate_owner_keep())


class Done(Exception):
    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome, self.summary, self.metadata = outcome, summary, metadata or {}


class PushRefusalTest(unittest.TestCase):
    """push_main refuses before the backup gate and before any push."""

    CHANGE = {"change_id": "c1", "class": "config", "title": "Quiet foundry", "issue": "",
              "files": "openclaw.quadlets", "units": "foundryvtt.service", "plan": "p", "check": "true"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pass_dir = Path(tmp.name)
        (self.pass_dir / "plan.json").write_text(json.dumps({"changes": [self.CHANGE]}))
        self.new = edit(BUNDLE, "CONTAINER_PRESERVE_CONFIG=true FOUNDRY", "FOUNDRY")
        self.runs = []
        patches = [
            mock.patch.object(deploy, "PASS", "p1"),
            mock.patch.object(deploy, "PASS_DIR", self.pass_dir),
            mock.patch.dict("os.environ", {"GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE": "c1",
                                           "MARBLE_PASS_DIR": str(self.pass_dir)}),
            mock.patch.object(deploy, "RECEIPT", ("p1/m1.apply", {"attempt_id": "a1", "branch": "b"})),
            mock.patch.object(deploy.wt, "read_receipt",
                              return_value={"attempt_id": "a1", "cleanup": "done"}),
            mock.patch.object(deploy, "verify_worktree"),
            mock.patch.object(deploy, "done", side_effect=self.done),
            mock.patch.object(deploy, "git", side_effect=self.git),
            mock.patch.object(deploy, "live_claims", return_value=(set(), set())),
            mock.patch.object(deploy, "gate_backups", side_effect=AssertionError("backup gate ran")),
            mock.patch.object(deploy, "restart_units", return_value=["foundryvtt.service"]),
            mock.patch.object(deploy, "host", side_effect=AssertionError("the host was called")),
            mock.patch.object(deploy.subprocess, "run", side_effect=self.fake_run),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def done(outcome, summary, metadata=None, *args, **kwargs):
        raise Done(outcome, summary, metadata)

    def fake_run(self, args, **kwargs):
        self.runs.append(list(args))
        raise AssertionError(f"unexpected run {args}")

    def git(self, *args, check=True):
        answers = {("rev-list",): "c0ffee1", ("diff", "--name-only"): "openclaw.quadlets",
                   ("diff", "--name-status"): "M\topenclaw.quadlets",
                   ("diff", "-U0"): "", ("log", "-1", "--format=%an"): "Marble",
                   ("log", "-1", "--format=%B"): "config: x\n\nMarble-Change: p1/c1",
                   ("show", "origin/main:openclaw.quadlets"): BUNDLE,
                   ("show", "HEAD:openclaw.quadlets"): self.new, ("fetch",): ""}
        for key, value in answers.items():
            if args[:len(key)] == key:
                return value
        raise AssertionError(f"unexpected git {args}")

    def test_a_refusal_fails_hard_names_the_marker_and_pushes_nothing(self):
        with self.assertRaises(Done) as caught:
            deploy.push_main()
        done = caught.exception
        self.assertEqual(done.outcome, "fail")
        self.assertIn("not deployed", done.summary)
        self.assertIn("CONTAINER_PRESERVE_CONFIG=true", done.summary)
        self.assertIn("the launcher rewrites the config", done.summary)
        self.assertEqual(done.metadata["gc.failure_class"], "hard")
        self.assertEqual(done.metadata["gc.failure_reason"], "owner_keep_refused")
        self.assertEqual(done.metadata["marble.owner_keep"], "owner-keep.json")
        self.assertEqual(done.metadata["marble.result"], "failed")
        self.assertEqual(self.runs, [], "nothing was pushed")
        record = json.loads((self.pass_dir / "push-c1.json").read_text())
        self.assertEqual(record["result"], "failed")
        gate = json.loads((self.pass_dir / "owner-keep.json").read_text())
        self.assertEqual(gate["state"], "refused")


class CheckoutMarkersTest(unittest.TestCase):
    """The markers the checkout carries are well formed and hold on main."""

    def test_every_marker_in_the_bundle_has_a_reason_a_date_and_holds(self):
        text = (REPO / "openclaw.quadlets").read_text()
        keeps = owner_keep.kept(text, name="openclaw.quadlets")
        self.assertIn(("foundryvtt.container", "CONTAINER_PRESERVE_CONFIG=true"),
                      [(u, t) for u, t, _ in keeps])
        sections = owner_keep.sections(text, name="openclaw.quadlets")
        for unit, token, marker in keeps:
            with self.subTest(unit=unit, token=token):
                self.assertTrue(marker.reason, "a marker needs reason=\"...\"")
                self.assertRegex(marker.decided, r"^\d{4}-\d{2}-\d{2}$")
                self.assertTrue(owner_keep.holds(sections[unit], token))


class ClassifyTest(unittest.TestCase):
    """The plan check refuses a plan that says it removes a kept setting."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("classify_owner_keep", ASSETS / "checks" / "classify.py")
        self.classify = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.classify)

    def change(self, plan):
        return {"title": "Quiet foundry", "class": "config", "files": ["openclaw.quadlets"],
                "units": [], "plan": plan, "check": "podman logs --since 10m foundry | grep -q ready"}

    def test_a_plan_removing_the_kept_setting_is_refused(self):
        problems = self.classify.change_problems(
            1, self.change("Remove CONTAINER_PRESERVE_CONFIG=true from the foundryvtt unit."), {}, REPO)
        hits = [p for p in problems if "owner-keep" in p]
        self.assertEqual(len(hits), 1, problems)
        self.assertIn("foundryvtt.container", hits[0])

    def test_a_plan_leaving_it_alone_is_not(self):
        problems = self.classify.change_problems(
            1, self.change("Set FOUNDRY_WORLD to another world."), {}, REPO)
        self.assertEqual([p for p in problems if "owner-keep" in p], [])


if __name__ == "__main__":
    unittest.main()
