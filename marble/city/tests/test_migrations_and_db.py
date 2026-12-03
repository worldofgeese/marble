import importlib.util
import json
import pathlib
import tempfile
import unittest
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[3]

def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

migrate = load("migrate", "marble/city/assets/steps/migrate.py")
dbf = load("db_freshness", "marble/city/assets/db_freshness.py")


class MigrationAndDbTests(unittest.TestCase):
    def test_rehearse_runs_network_none_and_cleans_up_scratch_volume(self):
        calls = []
        def fake_runner(cmd, timeout=300):
            calls.append(cmd)
            return 0, "ok", ""
        with tempfile.TemporaryDirectory() as d:
            receipt_path = pathlib.Path(d) / "rehearse.json"
            r = migrate.rehearse(
                "readeck", "/srv/backups/readeck.dump", "postgres:18",
                ["pg_restore", "/backup"], ["psql", "-c", "SELECT 1"],
                receipt_path=receipt_path, runner=fake_runner,
            )
            self.assertTrue(r["ok"])
            self.assertTrue(r["network_isolated"])
            self.assertTrue(receipt_path.exists())
            # Verify --network none was enforced on both migrate and verify
            run_cmds = [c for c in calls if c[:2] == ["podman", "run"]]
            self.assertEqual(len(run_cmds), 2)
            for c in run_cmds:
                self.assertIn("--network", c)
                self.assertEqual(c[c.index("--network") + 1], "none")
            # Verify scratch volume cleaned up
            self.assertEqual(calls[-1][:3], ["podman", "volume", "rm"])

    def test_apply_enforces_rehearsal_and_2315_cutoff_and_auto_rollback(self):
        # 1. Refuses without passing rehearsal
        r = migrate.apply_and_verify("db", {"ok": False}, ["apply"], ["verify"], ["restore"], "/b")
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "precondition")

        # 2. Refuses past 23:15 UTC with exit 78
        late = datetime(2026, 12, 3, 23, 20, tzinfo=timezone.utc)
        r = migrate.apply_and_verify("db", {"ok": True}, ["apply"], ["verify"], ["restore"], "/b", now=late)
        self.assertFalse(r["ok"])
        self.assertEqual(r["exit_code"], 78)
        self.assertEqual(r["stage"], "cutoff")

        # 3. Triggers rollback when verify fails
        early = datetime(2026, 12, 3, 22, 30, tzinfo=timezone.utc)
        seq = iter([(0, "applied", ""), (1, "", "schema mismatch"), (0, "restored", ""), (0, "healthy", "")])
        r = migrate.apply_and_verify(
            "db", {"ok": True}, ["apply"], ["verify"], ["restore"], "/b",
            now=early, runner=lambda cmd, timeout=300: next(seq),
        )
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "verify_failed_rolled_back")
        self.assertTrue(r["rollback"]["ok"])

    def test_deletion_guard_and_formula_routing(self):
        self.assertTrue(migrate.check_deletion_guard("old_vol", None))
        self.assertTrue(migrate.check_deletion_guard("old_vol", {"backup_ok": True, "readback_ok": False, "backup_path": "/b"}))
        self.assertEqual(migrate.check_deletion_guard("old_vol", {"backup_ok": True, "readback_ok": True, "backup_path": "/b"}), [])
        self.assertEqual(migrate.plan_target_formula({"class": "migration"}), "marble-migration")
        self.assertEqual(migrate.plan_target_formula({"class": "config"}), "marble-change")

    def test_db_freshness_classifies_minor_and_major_and_forbids_autoupdate(self):
        res = dbf.classify_db_candidates(
            "readeck-db.service", "postgres", "17.2-alpine",
            ["17.2-alpine", "17.4-alpine", "18.1-alpine", "18.0-rc1-alpine"],
        )
        self.assertEqual(res["newest_minor"], "17.4-alpine")
        self.assertEqual(res["next_major"], "18.1-alpine")
        self.assertEqual(res["minor_class"], "version-bump")
        self.assertEqual(res["major_class"], "migration")

        probs = dbf.forbid_db_autoupdate({
            "readeck-db.service": {"image": "docker.io/library/postgres:17", "auto_update": "registry"},
            "readeck.service": {"image": "codeberg.org/readeck/readeck:latest", "auto_update": "registry"},
        })
        self.assertEqual(len(probs), 1)
        self.assertIn("readeck-db.service", probs[0])


if __name__ == "__main__":
    unittest.main()
