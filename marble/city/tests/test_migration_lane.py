#!/usr/bin/env python3
"""The migration lane (#1109): classify -> plan.py -> the migrations step -> marble-migration.

plan.py sets migration-class changes aside in migrations.json and hands the rest
to marble-change; assets/steps/migrations.py hands each migration to
formulas/marble-migration.toml, after migrations-wait has made it wait for the
pass's marble-change fan-out (#1114). The classify check refuses every migration
when the lane is switched off (MIGRATION_STAGES_BUILT)."""
import importlib.util
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
CITY = TESTS.parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(CITY / "assets" / "steps"))
sys.dont_write_bytecode = True

import test_classify_check as tc  # noqa: E402
from test_plan_classes import plan  # noqa: E402

spec = importlib.util.spec_from_file_location("migrations_step", CITY / "assets" / "steps" / "migrations.py")
migrations = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrations)
spec = importlib.util.spec_from_file_location("migrations_wait_step",
                                              CITY / "assets" / "steps" / "migrations-wait.py")
waiting = importlib.util.module_from_spec(spec)
spec.loader.exec_module(waiting)

MOVE = dict(tc.GOOD, **{"class": "migration"}, title="Move the database to postgres 17",
            plan="move the database to postgres:17", units=["db.service"], database="db.service")


def capture_into(outputs):
    def capture(outcome, summary, metadata=None, root_metadata=None, **_):
        outputs.append((outcome, summary, metadata))
        raise SystemExit(0)
    return capture


class LaneTest(unittest.TestCase):
    def run_lane(self, proposed, waited=True):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(tc.classify, "MIGRATION_STAGES_BUILT", True):
            code, verdict, _, _ = tc.run_check({"changes": proposed}, keep=directory)
            self.assertEqual(code, 0, verdict)
            planned, handed = [], []
            with patch.object(plan, "PASS_DIR", Path(directory)), \
                    patch.object(plan, "verify_after_fanout"), patch.object(plan, "write_source"), \
                    patch.object(plan, "done", side_effect=capture_into(planned)):
                with self.assertRaises(SystemExit):
                    plan.main()
            if waited:
                (Path(directory) / waiting.WAITED).write_text(json.dumps({"ok": True, "fanouts": 1}))
            fake_plan = type("P", (), {"MIGRATIONS": plan.MIGRATIONS, "verify_after_fanout": lambda: None})
            with patch.object(migrations, "PASS_DIR", Path(directory)), \
                    patch.object(migrations, "_fanout", lambda: fake_plan), \
                    patch.object(migrations, "done", side_effect=capture_into(handed)):
                with self.assertRaises(SystemExit):
                    migrations.main()
            return planned[0], handed[0]

    def test_a_migration_goes_to_marble_migration_and_the_rest_to_marble_change(self):
        planned, handed = self.run_lane([tc.GOOD, MOVE])
        changes = json.loads(planned[2]["gc.output_json"])["changes"]
        self.assertEqual([c["class"] for c in changes], ["config"])
        self.assertEqual(planned[2]["marble.changes"], 2)
        self.assertEqual(handed[0], "pass")
        moved = json.loads(handed[2]["gc.output_json"])["migrations"]
        self.assertEqual([(m["change_id"], m["database"]) for m in moved], [("c2", "db.service")])

    def test_a_migration_that_never_waited_is_not_handed_on(self):
        _, handed = self.run_lane([tc.GOOD, MOVE], waited=False)
        self.assertEqual(handed[0], "fail")
        self.assertIn("migrations-wait did not make them wait", handed[1])
        self.assertEqual(json.loads(handed[2]["gc.output_json"]), {"migrations": []})

    def test_no_migration_hands_on_nothing(self):
        _, handed = self.run_lane([tc.GOOD])
        self.assertEqual(json.loads(handed[2]["gc.output_json"]), {"migrations": []})

    def test_the_pass_wires_the_migrations_step_before_verify(self):
        with (CITY / "formulas" / "maintenance-pass.toml").open("rb") as f:
            steps = {s["id"]: s for s in tomllib.load(f)["steps"]}
        step = steps["migrations"]
        self.assertEqual(step["needs"], ["plan", "migrations-wait"])
        self.assertEqual(steps["migrations-wait"]["needs"], ["plan"])
        self.assertEqual(step["on_complete"]["bond"], "marble-migration")
        self.assertEqual(step["on_complete"]["for_each"], "output.migrations")
        self.assertEqual(step["on_complete"]["vars"]["database"], "{item.database}")
        self.assertIn("migrations", steps["verify"]["needs"])
        with (CITY / "formulas" / "marble-migration.toml").open("rb") as f:
            wanted = set(tomllib.load(f)["vars"])
        self.assertEqual(set(step["on_complete"]["vars"]), wanted)


    def test_the_migration_runs_its_stages_in_order(self):
        with (CITY / "formulas" / "marble-migration.toml").open("rb") as f:
            templates = tomllib.load(f)["template"]
        ids = [t["id"].removeprefix("{target}.") for t in templates]
        self.assertEqual(ids, ["prepare", "apply", "backup", "rehearse", "push", "deploy",
                               "settle", "undo", "finish"])
        for before, template in zip(templates, templates[1:]):
            self.assertEqual(template["needs"], [before["id"]])
        steps = {t["id"].removeprefix("{target}."): (t["metadata"].get("marble.step"), t)
                 for t in templates}
        for stage, (script, _) in steps.items():
            if script:
                self.assertTrue((CITY / "assets" / "steps" / f"{script}.py").exists(), script)
        self.assertEqual(steps["apply"][1]["metadata"]["gc.run_target"], "maintainer")
        for stage in ("settle", "undo"):
            self.assertEqual(steps[stage][1]["check"]["check"]["path"], "assets/checks/health.py")
        receipt = steps["prepare"][1]["metadata"]["marble.worktree_receipt"]
        for stage in ("apply", "backup", "rehearse", "push", "deploy", "undo", "finish"):
            self.assertEqual(steps[stage][1]["metadata"]["marble.worktree_receipt"], receipt, stage)

    def wait(self, migrations_json, files=None):
        outputs, waited = [], []
        with tempfile.TemporaryDirectory() as directory:
            if migrations_json is not None:
                (Path(directory) / plan.MIGRATIONS).write_text(json.dumps(migrations_json))
            fake_plan = type("P", (), {"MIGRATIONS": plan.MIGRATIONS,
                                       "wait_for_fanout": lambda step, need_fanout=True, bond=None:
                                       waited.append((step, need_fanout, bond)) or 1})
            with patch.object(waiting, "PASS_DIR", Path(directory)), \
                    patch.object(waiting, "_fanout", lambda: fake_plan), \
                    patch.object(waiting, "done", side_effect=capture_into(outputs)):
                with self.assertRaises(SystemExit):
                    waiting.main()
            if files is not None:
                files.extend(p.name for p in Path(directory).iterdir())
        return outputs[0], waited

    def test_migrations_wait_for_the_pass_changes(self):
        files = []
        (outcome, _, _), waited = self.wait({"migrations": [{"change_id": "c2"}]}, files)
        self.assertEqual((outcome, waited), ("pass", [("migrations", False, "marble-change")]))
        self.assertIn(waiting.WAITED, files)

    def test_the_wait_skips_the_migrations_own_fan_out(self):
        beads = [{"id": "m", "metadata": {"marble.step": "migrations"}, "dependencies": []},
                 {"id": "f1", "metadata": {"gc.kind": "fanout", "gc.bond": "marble-change"}},
                 {"id": "f2", "metadata": {"gc.kind": "fanout", "gc.bond": "marble-migration"}}]
        added = []
        fake_workflows = type("W", (), {"ALL_STATUSES": (), "list_beads": staticmethod(lambda *a, **k: beads)})
        with patch.dict(sys.modules, {"workflows": fake_workflows}), \
                patch.object(plan.subprocess, "run", lambda cmd, **_: added.append(cmd[-2:])):
            self.assertEqual(plan.wait_for_fanout("migrations", need_fanout=False, bond="marble-change"), 1)
        self.assertEqual(added, [["m", "f1"]])

    def test_a_pass_with_no_migration_waits_for_nothing(self):
        for migrations_json in (None, {"migrations": []}):
            (outcome, _, _), waited = self.wait(migrations_json)
            self.assertEqual((outcome, waited), ("pass", []))


if __name__ == "__main__":
    unittest.main()
