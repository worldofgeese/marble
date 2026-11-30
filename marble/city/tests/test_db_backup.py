#!/usr/bin/env python3
"""Stub-only tests for the host logical-dump helper (no podman, no network)."""
import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "db-backup.py"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("db_backup", SCRIPT)
db_backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db_backup)


class RestoreGlobalsTest(unittest.TestCase):
    def test_bootstrap_roles_are_commented_and_alters_survive(self):
        raw = (b"CREATE ROLE postgres;\n"
               b"ALTER ROLE postgres WITH SUPERUSER LOGIN;\n"
               b"CREATE ROLE hindsight;\n"
               b"ALTER ROLE hindsight WITH NOSUPERUSER LOGIN;\n")
        prepared = db_backup.restore_globals(raw, "hindsight").decode()
        self.assertNotIn("CREATE ROLE postgres;", prepared)
        self.assertNotIn("CREATE ROLE hindsight;", prepared)
        self.assertIn("ALTER ROLE postgres WITH SUPERUSER LOGIN;", prepared)
        self.assertIn("ALTER ROLE hindsight WITH NOSUPERUSER LOGIN;", prepared)

    def test_missing_owner_role_is_rejected(self):
        with self.assertRaises(db_backup.Failure):
            db_backup.restore_globals(b"CREATE ROLE postgres;\n", "readeck")


class ArtifactPlanTest(unittest.TestCase):
    def test_every_live_database_has_a_proof(self):
        self.assertEqual(set(db_backup.PGSQL) | set(db_backup.REDIS), {
            "readeck", "miniflux", "tracearr", "joshu",
            "blot-redis", "tracearr-redis"})
        for name in db_backup.PGSQL:
            self.assertIn(name, db_backup.PROOF_SQL)
        for name, spec in db_backup.PGSQL.items():
            self.assertTrue(spec["owner"])
            self.assertTrue(spec["bin"].endswith("/"))
            self.assertTrue(spec["db"])
            self.assertIn(name, db_backup.PROOF_SQL)


if __name__ == "__main__":
    unittest.main()
