#!/usr/bin/env python3
"""Tests for stall-watch.py's finish of half-done session closes (bead
home-manager-832c.11.25, home-manager-rdrh).

Gas City 1.5.1 can leave a session bead open in its close code (dead-runtime),
which its reconciler then skips for ever. Every gc and bd call is mocked with
the shape of the live row ma-wisp-pcinij from 2026-12-01.
"""
import importlib.util
import json
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("stall_watch", ASSETS / "stall-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NOW = datetime(2026, 12, 1, 0, 45, tzinfo=timezone.utc)
DEAD = {"id": "ma-wisp-pcinij", "status": "open", "issue_type": "session",
        "updated_at": "2026-12-01T00:42:45Z",
        "metadata": {"state": "dead-runtime", "session_name": "runner-ma-wisp-pcinij",
                     "template": "runner", "gc.trigger_bead_id": "ma-9qeve",
                     "unknown_state_first_seen": "2026-12-01T00:42:45Z"}}
AWAKE = {"id": "ma-wisp-xmm9u", "status": "open", "updated_at": "2026-12-01T00:00:00Z",
         "metadata": {"state": "awake", "session_name": "maintainer-ma-wisp-xmm9u"}}


class Fake:
    def __init__(self, rows, close_fails=False):
        self.rows, self.close_fails, self.calls = rows, close_fails, []

    def __call__(self, *args, timeout=90):
        self.calls.append(args)
        if args[:2] == ("bd", "list"):
            return json.dumps(self.rows)
        if args[:3] == ("gc", "session", "close") and self.close_fails:
            raise subprocess.CalledProcessError(1, args, stderr="store busy")
        return ""

    def called(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == prefix]


class FinishInterruptedClose(unittest.TestCase):
    def finish(self, fake, now=NOW):
        with patch.object(watch, "run", fake):
            return watch.finish_interrupted_closes(now)

    def test_lists_ephemeral_session_beads(self):
        fake = Fake([])
        self.assertEqual(self.finish(fake), [])
        listing = fake.called("bd", "list")[0]
        # Session beads are wisps: without --include-ephemeral bd hides them.
        self.assertIn("--include-ephemeral", listing)
        self.assertIn("session", listing)

    def test_closes_a_dead_runtime_row_and_records_it(self):
        fake = Fake([DEAD, AWAKE])
        acted = self.finish(fake)
        self.assertEqual(fake.called("gc", "session", "close"),
                         [("gc", "session", "close", "ma-wisp-pcinij")])
        self.assertEqual(len(acted), 1)
        self.assertIn("dead-runtime", acted[0])
        event = fake.called("gc", "event", "emit")[0]
        self.assertEqual(event[3], watch.INTERRUPTED_EVENT)
        payload = json.loads(event[event.index("--payload") + 1])
        self.assertEqual(payload["session"], "ma-wisp-pcinij")
        self.assertEqual(payload["trigger"], "ma-9qeve")
        note = fake.called("bd", "update", "ma-9qeve")[0]
        self.assertIn("runner-ma-wisp-pcinij", note[-1])

    def test_waits_for_the_reconciler_first(self):
        fake = Fake([DEAD])
        self.finish(fake, now=datetime(2026, 12, 1, 0, 43, tzinfo=timezone.utc))
        self.assertEqual(fake.called("gc", "session", "close"), [])

    def test_without_the_marker_counts_from_the_last_write(self):
        row = json.loads(json.dumps(DEAD))
        del row["metadata"]["unknown_state_first_seen"]
        fake = Fake([row])
        self.finish(fake)
        self.assertEqual(len(fake.called("gc", "session", "close")), 1)

    def test_leaves_rollback_codes_and_known_states(self):
        rows = []
        for state in ("gc_swept", "duplicate", "idle", "awake", "asleep", "active"):
            row = json.loads(json.dumps(DEAD))
            row["metadata"]["state"] = state
            rows.append(row)
        fake = Fake(rows)
        self.assertEqual(self.finish(fake), [])
        self.assertEqual(fake.called("gc", "session", "close"), [])

    def test_every_releasing_code_is_closed(self):
        rows = []
        for n, state in enumerate(watch.INTERRUPTED_CLOSES):
            row = json.loads(json.dumps(DEAD))
            row["id"], row["metadata"]["state"] = f"ma-wisp-{n}", state
            rows.append(row)
        fake = Fake(rows)
        self.finish(fake)
        self.assertEqual(len(fake.called("gc", "session", "close")), len(rows))

    def test_a_failed_close_is_reported_and_retried_next_run(self):
        fake = Fake([DEAD], close_fails=True)
        acted = self.finish(fake)
        self.assertIn("close not finished", acted[0])
        self.assertIn("store busy", acted[0])
        self.assertEqual(fake.called("gc", "event", "emit"), [])

    def test_a_listing_failure_does_not_stop_the_watch(self):
        def broken(*args, timeout=90):
            raise subprocess.CalledProcessError(1, args, stderr="dolt down")
        with patch.object(watch, "run", broken):
            acted = watch.finish_interrupted_closes(NOW)
        self.assertEqual(len(acted), 1)
        self.assertIn("not read", acted[0])


if __name__ == "__main__":
    unittest.main()
