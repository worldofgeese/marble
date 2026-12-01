#!/usr/bin/env python3
"""The nightly restore test of the logical dumps and its receipt (bead 832c.8.8.2).

restore-proof.json used to be a one-off: written only when every restore ran to
the end, so a failed night left the last passing receipt in place, and nothing
ran it on a schedule. These checks pin the timer's slot against the host's other
night work, the unit it starts, and the receipt db-backup.py writes on a pass
and on a failure, with row and table counts.

Unit files are read as text and restores are stubbed; no systemd or podman.
"""
import configparser
import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[3]
USER_UNITS = REPO / "systemd" / "user"
TIMER = USER_UNITS / "db-restore-test.timer"
SERVICE = USER_UNITS / "db-restore-test.service"
ASSETS = REPO / "marble" / "city" / "assets"
sys.dont_write_bytecode = True


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


db_backup = load("db_backup_restore", REPO / "marble" / "db-backup.py")
zerobyte = load("zerobyte_restore", ASSETS / "zerobyte.py")


def unit(path):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def hhmm(text):
    hour, minute = map(int, text.split(":"))
    return hour * 60 + minute


def timer_minute():
    calendar = unit(TIMER).get("Timer", "OnCalendar")
    match = re.fullmatch(r"\*-\*-\* (\d\d):(\d\d):00 UTC", calendar)
    assert match, calendar
    return int(match[1]) * 60 + int(match[2])


def run_minutes():
    match = re.fullmatch(r"(\d+)min", unit(SERVICE).get("Service", "TimeoutStartSec"))
    assert match
    return int(match[1])


class ScheduleTest(unittest.TestCase):
    # UTC windows nothing else may share: the dump (21:40) through the
    # pre-update copies, podman auto-update, the mother checkpoint and the Garage
    # snapshot (00:50); the 04:00 image prune; the post-update pass.
    BUSY = [(hhmm("21:40"), hhmm("24:00")), (0, hhmm("01:00")),
            (hhmm("04:00"), hhmm("04:10")), (hhmm("05:15"), hhmm("07:00"))]

    def test_the_run_never_overlaps_backup_update_or_pass_work(self):
        start = timer_minute()
        end = start + run_minutes()
        for low, high in self.BUSY:
            with self.subTest(window=(low, high)):
                self.assertFalse(start < high and low < end, (start, end))

    def test_the_run_misses_zerobyte_daily_slots_in_winter_and_summer(self):
        plan = zerobyte.load_schedule_plan()
        local = ZoneInfo(plan["timezone"])
        start = timer_minute()
        daily = [job for job in plan["jobs"] if job["group"] == "daily" and job["cron"]]
        self.assertTrue(daily)
        for day in ("2026-01-15", "2026-03-29", "2026-07-15", "2026-10-25", "2026-12-01"):
            base = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            run = (base + timedelta(minutes=start),
                   base + timedelta(minutes=start + run_minutes()))
            for job in daily:
                minute, hour = map(int, job["cron"].split()[:2])
                slot = datetime.fromisoformat(day).replace(
                    hour=hour, minute=minute, tzinfo=local).astimezone(timezone.utc)
                with self.subTest(day=day, job=job["name"]):
                    self.assertFalse(run[0] < slot + timedelta(minutes=10) and slot < run[1])

    def test_a_missed_night_does_not_fire_at_boot(self):
        # Persistent=true would catch up inside whatever window the host boots in.
        self.assertEqual(unit(TIMER).get("Timer", "Persistent"), "false")
        self.assertIn("timers.target", unit(TIMER).get("Install", "WantedBy").split())


class ServiceTest(unittest.TestCase):
    def test_it_runs_the_pinned_restore_test(self):
        service = unit(SERVICE)
        self.assertEqual(service.get("Service", "Type"), "oneshot")
        self.assertEqual(
            service.get("Service", "ExecStart"),
            "/usr/bin/python3 %h/.local/share/openclaw-host/current/marble/db-backup.py "
            "restore-test")
        self.assertIn("db-logical-backup.service", service.get("Unit", "After").split())


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "current").mkdir()
        manifest = {"format": db_backup.FORMAT, "created": "2026-12-01T00:00:00+00:00",
                    "databases": {"a": {"kind": "redis"}, "b": {"kind": "redis"}}}
        (self.root / "current" / "manifest.json").write_text(json.dumps(manifest))
        # The receipt a previous, passing night left behind.
        (self.root / "restore-proof.json").write_text(json.dumps(
            {"format": 1, "created": "2026-11-30T06:32:43+00:00", "ok": True}))

    def tearDown(self):
        self.tmp.cleanup()

    def receipt(self):
        return json.loads((self.root / "restore-proof.json").read_text())

    def test_a_failed_restore_replaces_the_old_passing_receipt(self):
        def restore(name, entry, current, results):
            if name == "b":
                raise db_backup.Failure("b: server did not become ready")
            results[name] = {"ok": True}
        with mock.patch.dict(db_backup.RESTORERS, redis=restore), \
                mock.patch("sys.stderr"):
            self.assertEqual(db_backup.restore_test(self.root), 1)
        receipt = self.receipt()
        self.assertFalse(receipt["ok"])
        self.assertIn("server did not become ready", receipt["error"])
        self.assertEqual(receipt["manifest"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(set(receipt["databases"]), {"a"})
        self.assertNotEqual(receipt["created"], "2026-11-30T06:32:43+00:00")

    def test_a_missing_manifest_still_writes_a_failing_receipt(self):
        (self.root / "current" / "manifest.json").unlink()
        with mock.patch("sys.stderr"):
            self.assertEqual(db_backup.restore_test(self.root), 1)
        self.assertFalse(self.receipt()["ok"])
        self.assertIn("manifest.json", self.receipt()["error"])

    def test_a_pass_records_times_and_every_database(self):
        def restore(name, entry, current, results):
            results[name] = {"ok": True, "actual": 1}
        with mock.patch.dict(db_backup.RESTORERS, redis=restore):
            self.assertEqual(db_backup.restore_test(self.root), 0)
        receipt = self.receipt()
        self.assertTrue(receipt["ok"])
        self.assertIsNone(receipt["error"])
        self.assertEqual(receipt["format"], db_backup.PROOF_FORMAT)
        self.assertEqual(set(receipt["databases"]), {"a", "b"})
        self.assertLessEqual(receipt["started"], receipt["created"])
        self.assertGreaterEqual(receipt["seconds"], 0)


class TableCountTest(unittest.TestCase):
    CATALOG = {"relations": [
        {"schema": "public", "name": "t1", "kind": "r"},
        {"schema": "public", "name": "t1_pkey", "kind": "i"},
        {"schema": "public", "name": "p", "kind": "p"},
        {"schema": "drizzle", "name": "m", "kind": "r"},
        {"schema": "_timescaledb_internal", "name": "_hyper_1_1_chunk", "kind": "r"},
        {"schema": "_timescaledb_catalog", "name": "hypertable", "kind": "r"},
        {"schema": "_timescaledb_cache", "name": "cache_inval", "kind": "r"},
        {"schema": "timescaledb_information", "name": "x", "kind": "v"},
        {"schema": "pg_toast", "name": "pg_toast_1", "kind": "t"},
    ]}

    def test_the_catalog_counts_the_apps_tables_only(self):
        # Chunk names are not stable across a restore; timescale schemas are skipped.
        self.assertEqual(db_backup.catalog_tables(self.CATALOG), 3)

    def test_the_sql_skips_the_same_schemas(self):
        self.assertIn(db_backup.TABLE_SCHEMA_SKIP, db_backup.PG_TABLES_SQL)
        self.assertIn("relkind IN ('r','p')", db_backup.PG_TABLES_SQL)

    def test_a_missing_table_fails_the_postgres_restore(self):
        entry = {"proof": {"users": 1}}
        results = {}
        db_backup.record_postgres("x", entry, {"users": 1}, 3, "img", 4, results)
        self.assertFalse(results["x"]["ok"])
        self.assertEqual((results["x"]["tables"], results["x"]["expected_tables"]), (3, 4))
        db_backup.record_postgres("x", entry, {"users": 1}, 4, "img", 4, results)
        self.assertTrue(results["x"]["ok"])

    def test_a_missing_sqlite_table_fails_the_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            source = stage / "src.sqlite3"
            with sqlite3.connect(source) as live:
                live.execute("CREATE TABLE users (id)")
                live.execute("CREATE TABLE extra (id)")
            spec = {"tables": ("users",)}
            entry = db_backup.dump_sqlite("vw", spec, stage, source=source)
            self.assertEqual(entry["tables"], 2)
            results = {}
            db_backup.restore_sqlite("vw", spec, dict(entry, tables=3), stage, results)
            self.assertFalse(results["vw"]["ok"])
            db_backup.restore_sqlite("vw", spec, entry, stage, results)
            self.assertTrue(results["vw"]["ok"], results)


if __name__ == "__main__":
    unittest.main()
