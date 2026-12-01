#!/usr/bin/env python3
"""Stub-only tests for the host logical-dump helper (no podman, no network)."""
import importlib.util
import json
import sqlite3
import sys
import tempfile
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
        self.assertEqual(set(db_backup.PGSQL) | set(db_backup.REDIS) | set(db_backup.SQLITE), {
            "readeck", "miniflux", "tracearr", "joshu",
            "blot-redis", "tracearr-redis", "vaultwarden"})
        for name in db_backup.PGSQL:
            self.assertIn(name, db_backup.PROOF_SQL)
        for name, spec in db_backup.PGSQL.items():
            self.assertTrue(spec["owner"])
            self.assertTrue(spec["bin"].endswith("/"))
            self.assertTrue(spec["db"])
            self.assertIn(name, db_backup.PROOF_SQL)


class SqliteTest(unittest.TestCase):
    """The Vaultwarden copy: SQLite's online backup of a live WAL database."""

    SPEC = {"volume": "unused", "file": "db.sqlite3", "tables": ("users", "ciphers")}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.source, self.stage = root / "db.sqlite3", root / "stage"
        self.stage.mkdir()
        # A writer that keeps its connection open with uncheckpointed WAL
        # frames, as the running app does.
        self.app = sqlite3.connect(self.source)
        self.app.execute("PRAGMA journal_mode=WAL")
        self.app.execute("PRAGMA wal_autocheckpoint=0")
        self.app.execute("CREATE TABLE users (id)")
        self.app.execute("CREATE TABLE ciphers (id)")
        self.app.executemany("INSERT INTO users VALUES (?)", [(n,) for n in range(3)])
        self.app.executemany("INSERT INTO ciphers VALUES (?)", [(n,) for n in range(5)])
        self.app.commit()

    def tearDown(self):
        self.app.close()
        self.tmp.cleanup()

    def test_the_copy_holds_the_committed_wal_rows_and_its_proof(self):
        self.assertTrue(Path(str(self.source) + "-wal").stat().st_size > 0)
        entry = db_backup.dump_sqlite("vw", self.SPEC, self.stage, source=self.source)
        self.assertEqual(entry["kind"], "sqlite")
        self.assertEqual(entry["proof"], {"users": 3, "ciphers": 5})
        self.assertEqual(set(entry["artifacts"]), {"vw.sqlite3", "vw.info.json"})
        info = json.loads((self.stage / "vw.info.json").read_text())
        self.assertEqual(info["integrity"], "ok")
        # A self-contained file: no -wal beside the copy is needed to read it.
        self.assertFalse((self.stage / "vw.sqlite3-wal").exists())
        self.assertEqual(self.stage.joinpath("vw.sqlite3").stat().st_mode & 0o777, 0o600)
        results = {}
        db_backup.restore_sqlite("vw", self.SPEC, entry, self.stage, results)
        self.assertTrue(results["vw"]["ok"], results)

    def test_the_live_file_is_never_written(self):
        before = self.source.read_bytes()
        db_backup.dump_sqlite("vw", self.SPEC, self.stage, source=self.source)
        self.assertEqual(self.source.read_bytes(), before)

    def test_a_missing_table_fails_the_dump(self):
        spec = dict(self.SPEC, tables=("users", "folders"))
        with self.assertRaises(db_backup.Failure):
            db_backup.dump_sqlite("vw", spec, self.stage, source=self.source)

    def test_restore_reports_a_count_that_moved(self):
        entry = db_backup.dump_sqlite("vw", self.SPEC, self.stage, source=self.source)
        entry = dict(entry, proof={"users": 4, "ciphers": 5})
        results = {}
        db_backup.restore_sqlite("vw", self.SPEC, entry, self.stage, results)
        self.assertFalse(results["vw"]["ok"])


if __name__ == "__main__":
    unittest.main()
