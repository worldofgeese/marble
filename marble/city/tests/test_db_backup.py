#!/usr/bin/env python3
"""Stub-only tests for the host logical-dump helper (no podman, no network)."""
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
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


class MigrationReadbackTest(unittest.TestCase):
    """`verify`, the migration's backup readback (#1114)."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        current = self.root / db_backup.CURRENT
        current.mkdir()
        (current / "miniflux.dump").write_bytes(b"dump")
        digest = db_backup.sha256(current / "miniflux.dump")
        self.manifest = {"format": db_backup.FORMAT, "created": "2026-12-19T21:00:00+00:00",
                         "artifacts": {"miniflux.dump": digest},
                         "databases": {"miniflux": {"kind": "postgres", "server_version_num": 190001,
                                                    "proof": {"users": 2},
                                                    "artifacts": {"miniflux.dump": digest}}}}
        (current / db_backup.MANIFEST).write_text(json.dumps(self.manifest))

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_artifacts_read_back(self):
        receipt = db_backup.verify_backup(self.root, "miniflux")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["created"], "2026-12-19T21:00:00+00:00")
        self.assertEqual(receipt["server_version_num"], 190001)

    def test_a_changed_artifact_fails(self):
        (self.root / db_backup.CURRENT / "miniflux.dump").write_bytes(b"other")
        with self.assertRaisesRegex(db_backup.Failure, "do not read back"):
            db_backup.verify_backup(self.root, "miniflux")

    def test_a_failed_backup_fails(self):
        (self.root / db_backup.CURRENT / db_backup.FAILED).write_text("dump failed")
        with self.assertRaisesRegex(db_backup.Failure, "the last backup failed"):
            db_backup.verify_backup(self.root, "miniflux")

    def test_only_the_postgresql_databases_migrate(self):
        for name in ("joshu", "blot-redis", "vaultwarden", "nope"):
            with self.assertRaises(db_backup.Failure, msg=name):
                db_backup.migration_spec(name)
        self.assertTrue(db_backup.migration_spec("miniflux"))

    def test_the_city_names_a_database_by_its_container(self):
        with unittest.mock.patch.object(db_backup, "verify_backup",
                                        lambda root, name: {"ok": True, "name": name}), \
                unittest.mock.patch("builtins.print") as printed:
            code = db_backup.main(["verify", "--root", self.tmp.name, "--name", "miniflux-db"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(printed.call_args[0][0])["name"], "miniflux")

    def test_a_quiet_database_passes_and_a_written_one_fails(self):
        spec = {**db_backup.PGSQL["miniflux"], "name": "miniflux"}
        answers = {db_backup.QUIET_SQL: ["0"], db_backup.WRITES_SQL: ["7", "7", "9"],
                   db_backup.TERMINATE_SQL: ["1"]}
        def live(spec, sql):
            return answers[sql].pop(0) if len(answers[sql]) > 1 else answers[sql][0]
        with unittest.mock.patch.object(db_backup, "live_sql", live), \
                unittest.mock.patch.object(db_backup.time, "sleep"):
            writes = db_backup.quiesce(spec)
            self.assertEqual(writes, 7)
            db_backup.still_quiet(spec, writes)
            with self.assertRaisesRegex(db_backup.Failure, "changed during the copy"):
                db_backup.still_quiet(spec, writes)

    def test_a_client_that_keeps_connecting_stops_the_cutover(self):
        spec = {**db_backup.PGSQL["miniflux"], "name": "miniflux"}
        with unittest.mock.patch.object(db_backup, "live_sql", lambda spec, sql: "1"), \
                unittest.mock.patch.object(db_backup.time, "sleep"):
            with self.assertRaisesRegex(db_backup.Failure, "still connects"):
                db_backup.quiesce(spec)

    def test_the_copy_must_keep_its_data_on_the_mount(self):
        spec = {**db_backup.PGSQL["miniflux"], "name": "miniflux"}
        (self.root / "miniflux.catalog.json").write_text(json.dumps({"tables": []}))
        for directory, ok in (("/var/lib/postgresql/18/docker", True), ("/var/lib/postgresql", True),
                              ("/var/lib/postgresql-other", False), ("/pgdata", False)):
            with unittest.mock.patch.object(db_backup, "pg_proof", lambda *a, **k: ({"users": 2}, 0)), \
                    unittest.mock.patch.object(db_backup, "catalog_tables", lambda c: 0), \
                    unittest.mock.patch.object(db_backup, "exec_", lambda *a, **k: directory + "\n"), \
                    unittest.mock.patch.object(db_backup, "server_version", lambda c, s: 200000):
                result = db_backup.restore_check("miniflux", spec, "s", self.root, {"proof": {"users": 2}},
                                                 "miniflux", "/var/lib/postgresql")
            self.assertEqual(result["ok"], ok, directory)

    def test_the_lock_is_not_waited_for_forever(self):
        with open(self.root / "lock", "a+") as held, open(self.root / "lock", "a+") as lock:
            db_backup.fcntl.flock(held, db_backup.fcntl.LOCK_EX)
            with unittest.mock.patch.object(db_backup.time, "sleep"):
                with self.assertRaisesRegex(db_backup.Failure, "holds the lock"):
                    db_backup.take_lock(lock, wait=0)

    def test_a_cutover_needs_every_argument(self):
        with self.assertRaises(SystemExit), unittest.mock.patch("sys.stderr"):
            db_backup.main(["cutover", "--name", "miniflux", "--image", "postgres:20"])


if __name__ == "__main__":
    unittest.main()
