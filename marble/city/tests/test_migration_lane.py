#!/usr/bin/env python3
"""The migration lane (#1109): classify -> plan.py -> the migrations step -> marble-migration.

plan.py sets migration-class changes aside in migrations.json and hands the rest
to marble-change; assets/steps/migrations.py hands each migration to
formulas/marble-migration.toml. The classify check refuses a migration while the
stage scripts are stubs (MIGRATION_STAGES_BUILT)."""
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

MOVE = dict(tc.GOOD, **{"class": "migration"}, title="Move the database to postgres 17",
            plan="move the database to postgres:17", units=["db.service"], database="db.service")


def capture_into(outputs):
    def capture(outcome, summary, metadata=None, root_metadata=None, **_):
        outputs.append((outcome, summary, metadata))
        raise SystemExit(0)
    return capture


class LaneTest(unittest.TestCase):
    def run_lane(self, proposed):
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
            fake_plan = type("P", (), {"MIGRATIONS": plan.MIGRATIONS, "verify_after_fanout": lambda: None})
            with patch.object(migrations, "PASS_DIR", Path(directory)), \
                    patch.object(migrations, "_plan", lambda: fake_plan), \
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

    def test_no_migration_hands_on_nothing(self):
        _, handed = self.run_lane([tc.GOOD])
        self.assertEqual(json.loads(handed[2]["gc.output_json"]), {"migrations": []})

    def test_the_pass_wires_the_migrations_step_before_verify(self):
        with (CITY / "formulas" / "maintenance-pass.toml").open("rb") as f:
            steps = {s["id"]: s for s in tomllib.load(f)["steps"]}
        step = steps["migrations"]
        self.assertEqual(step["needs"], ["plan"])
        self.assertEqual(step["on_complete"]["bond"], "marble-migration")
        self.assertEqual(step["on_complete"]["for_each"], "output.migrations")
        self.assertEqual(step["on_complete"]["vars"]["database"], "{item.database}")
        self.assertIn("migrations", steps["verify"]["needs"])
        with (CITY / "formulas" / "marble-migration.toml").open("rb") as f:
            wanted = set(tomllib.load(f)["vars"])
        self.assertEqual(set(step["on_complete"]["vars"]), wanted)


if __name__ == "__main__":
    unittest.main()
