#!/usr/bin/env python3
"""Tests for nudge-marker-sweep.py (bead home-manager-k79c): dead sessions'
unconfirmed-nudge markers go, live and fresh ones stay, a directory holding
anything else stays, and an unreadable session list removes nothing. gc is
mocked; every write is inside a temporary directory.
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("nudge_marker_sweep",
                                              ASSETS / "nudge-marker-sweep.py")
sweep = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sweep)

OLD = time.time() - 3600


def listing(*names):
    return json.dumps({"schema_version": "1", "sessions": [
        {"id": f"ma-{i}", "session_name": n, "state": "active"} for i, n in enumerate(names)]})


class Sweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "sessions"
        self.dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, name, files=("nudge-unconfirmed.log",), mtime=OLD):
        d = self.dir / name
        d.mkdir()
        for f in files:
            (d / f).write_text("session: x\n")
            os.utime(d / f, (mtime, mtime))
        return d

    def run_main(self, out):
        with mock.patch.object(sweep, "SESSIONS", self.dir), \
                mock.patch.object(sweep, "run", return_value=out) as run:
            code = sweep.main()
        return code, run

    def test_dead_sessions_markers_and_empty_dirs_go(self):
        dead = self.session("core__control-dispatcher-ma-wisp-02j768o")
        both = self.session("maintainer-ma-wisp-1",
                            ("nudge-unconfirmed.log", "startup-nudge-unconfirmed.log"))
        code, run = self.run_main(listing())
        self.assertEqual(code, 0)
        self.assertFalse(dead.exists())
        self.assertFalse(both.exists())
        self.assertEqual(run.call_args.args,
                         ("gc", "session", "list", "--state", "all", "--json"))

    def test_live_session_keeps_its_marker(self):
        live = self.session("runner-ma-wisp-opu0y")
        self.run_main(listing("runner-ma-wisp-opu0y"))
        self.assertTrue((live / "nudge-unconfirmed.log").exists())

    def test_fresh_marker_stays(self):
        fresh = self.session("maintainer-ma-wisp-new", mtime=time.time())
        self.run_main(listing())
        self.assertTrue((fresh / "nudge-unconfirmed.log").exists())

    def test_other_files_keep_the_directory(self):
        d = self.session("maintainer-ma-wisp-2", ("nudge-unconfirmed.log", "start-stderr.log"))
        self.run_main(listing())
        self.assertFalse((d / "nudge-unconfirmed.log").exists())
        self.assertTrue((d / "start-stderr.log").exists())

    def test_unreadable_list_removes_nothing(self):
        d = self.session("maintainer-ma-wisp-3")
        for out in ("", "{}", "not json", json.dumps({"sessions": None})):
            with self.subTest(out=out):
                code, _ = self.run_main(out)
                self.assertEqual(code, 1)
                self.assertTrue((d / "nudge-unconfirmed.log").exists())

    def test_failing_gc_removes_nothing(self):
        d = self.session("maintainer-ma-wisp-4")
        with mock.patch.object(sweep, "SESSIONS", self.dir), \
                mock.patch.object(sweep, "run", side_effect=OSError("gc gone")):
            self.assertEqual(sweep.main(), 1)
        self.assertTrue((d / "nudge-unconfirmed.log").exists())

    def test_missing_sessions_dir_is_fine(self):
        with mock.patch.object(sweep, "SESSIONS", self.dir / "absent"), \
                mock.patch.object(sweep, "run", return_value=listing()):
            self.assertEqual(sweep.main(), 0)

    def test_sweeps_the_dir_the_doctor_reads(self):
        # citylayout.SessionDiagnosticsDir: RuntimePath(city, "sessions") = .gc/sessions
        self.assertEqual(sweep.SESSIONS, CITY / ".gc" / "sessions")
        self.assertEqual(set(sweep.MARKERS),
                         {"nudge-unconfirmed.log", "startup-nudge-unconfirmed.log"})


class Order(unittest.TestCase):
    def test_a_recurring_exec_order_runs_the_sweep(self):
        order = tomllib.loads((CITY / "orders" / "nudge-marker-sweep.toml").read_text())["order"]
        self.assertEqual(order["trigger"], "cooldown")
        self.assertEqual(order["interval"], "30m")
        self.assertEqual(order["exec"], "assets/nudge-marker-sweep.py")
        self.assertTrue(os.access(CITY / order["exec"], os.X_OK))


if __name__ == "__main__":
    unittest.main()
