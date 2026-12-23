import importlib.util
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "marble/city/assets"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Wave2FixesTests(unittest.TestCase):
    def test_backup_gate_per_database_verdict_allows_miniflux_when_joshu_fails(self):
        bg = load("backup_gate_w2", "marble/city/assets/backup_gate.py")
        now = 1_800_000_000
        receipt = {
            "format": 2,
            "ok": False,
            "created": "2027-01-15T04:20:00+00:00",
            "databases": {
                "joshu": {"ok": False, "error": "dump corrupt"},
                "miniflux": {"ok": True},
                "tracearr": {"ok": True},
                "tracearr-redis": {"ok": True},
            },
        }
        summary = bg.summarize(receipt, now=bg.datetime.fromisoformat(receipt["created"]).timestamp() + 3600)
        self.assertFalse(summary["ok"])
        self.assertIsNone(bg.restore_problem_for("miniflux.service", {"receipt_databases": ["miniflux"]}, summary))
        self.assertIsNone(bg.restore_problem_for("tracearr.service", {"receipt_databases": ["tracearr", "tracearr-redis"]}, summary))
        prob = bg.restore_problem_for("joshu.service", {"receipt_databases": ["joshu"]}, summary)
        self.assertIsNotNone(prob)
        self.assertIn("joshu", prob)

    def test_run_step_runs_factory_packs_without_model(self):
        rs = load("run_step_w2", "marble/city/assets/run-step.py")
        for step in ("factory-packs", "factory-build", "factory-upgrade"):
            self.assertIn(step, rs.RUN_WITHOUT_MODEL)
    def test_factory_build_input_runs_without_model(self):
        # factory-build reads freshness/freshness.json; a pass with no model
        # must still produce it, or the factory never ships on such a day.
        rs = load("run_step_w2b", "marble/city/assets/run-step.py")
        text = (ROOT / "marble/city/assets/steps/factory-build.py").read_text(encoding="utf-8")
        self.assertIn('"freshness" / "freshness.json"', text)
        self.assertIn("freshness", rs.RUN_WITHOUT_MODEL)

    def test_a_pass_with_no_model_still_reads_the_stack(self):
        # Pass gcg-602113 had no free model: survey and context were skipped,
        # so stale log-pattern issues stayed open and verify and freshness had
        # no context map to check against. Every step before classify (the
        # first model step) only reads the stack.
        import tomllib
        rs = load("run_step_w2c", "marble/city/assets/run-step.py")
        steps = tomllib.loads((ROOT / "marble/city/formulas/maintenance-pass.toml").read_text())["steps"]
        ids = [s["id"] for s in steps]
        readers = ids[ids.index("pick-model") + 1:ids.index("classify")]
        self.assertEqual(readers, ["survey", "context", "freshness"])
        for step in readers:
            self.assertIn(step, rs.RUN_WITHOUT_MODEL)

    def test_factory_upgrade_excludes_rotating_events_jsonl(self):
        text = (ROOT / "marble/city/assets/steps/factory-upgrade.py").read_text(encoding="utf-8")
        self.assertIn("--exclude=./city/.gc/events.jsonl.rotating-*", text)

    def test_reclaim_worktrees_preserves_unmerged_before_removing(self):
        rw = load("reclaim_worktrees_w2", "marble/city/assets/reclaim_worktrees.py")
        calls = []
        def fake_runner(cmd, cwd=None, timeout=60):
            calls.append(cmd)
            if "rev-parse" in cmd:
                return 0, "abc12345", ""
            if "--is-ancestor" in cmd:
                return 1, "", ""  # unmerged!
            if "push" in cmd:
                return 0, "", ""
            if "ls-remote" in cmd:
                return 0, "abc12345\trefs/heads/marble-preserved/ma-old", ""
            if "worktree" in cmd and "remove" in cmd:
                return 0, "", ""
            return 0, "", ""
        res = rw.reclaim_worktree(pathlib.Path("/repo"), pathlib.Path("/wt/ma-old"), runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["preserved_ref"], "refs/heads/marble-preserved/ma-old")
        self.assertTrue(any("push" in c for c in calls))
        self.assertTrue(any("remove" in c for c in calls))

    def test_city_apply_marks_partial_manifest(self):
        text = (ROOT / "marble/city-apply.sh").read_text(encoding="utf-8")
        self.assertIn("status partial", text)
        self.assertIn("$manifest.tmp", text)


if __name__ == "__main__":
    unittest.main()
