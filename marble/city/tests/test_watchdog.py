#!/usr/bin/env python3
"""Tests for marble/marble-watchdog.py: a pass counts as finished only when its
root passed, two failed scheduled passes in a row alarm, and a workflow open
for 6 hours alarms. The history is a read-only copy of Marble's real count
steps and workflow roots (fixtures/watchdog-history.json, taken 2026-12-01),
which holds the 15 root-failed passes of the 360 review and the 18-hour
ma-h3jwh. No call reaches podman or Telegram.
"""
import contextlib
import importlib.util
import io
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location(
    "marble_watchdog", HERE.parents[1] / "marble-watchdog.py")
watchdog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watchdog)

HISTORY = json.loads((HERE / "fixtures" / "watchdog-history.json").read_text())
ROOT_FAILED = ["ma-swj9", "ma-bj8h", "ma-kgrh", "ma-mdpt", "ma-5fll", "ma-4mpk", "ma-xhmh",
               "ma-gccs9", "ma-vrgq6", "ma-2z61d", "ma-2ygeg", "ma-bji06", "ma-15yl1",
               "ma-piu11", "ma-6d7bn"]


def at(text):
    return watchdog.parse_time(text)


def found_at(now):
    """check() at `now` against the fixture history, with no unread mail."""
    def factory(*args):
        if args[:2] == ("bd", "list"):
            field = args[args.index("--metadata-field") + 1]
            return HISTORY["steps"] if field == "marble.step=count" else HISTORY["roots"]
        if args[:3] == ("gc", "mail", "inbox"):
            return {"messages": []}
        raise AssertionError(f"unexpected call {args}")
    with patch.object(watchdog, "factory", factory):
        return watchdog.check(now)


def root(rid, **changes):
    bead = dict(next(r for r in HISTORY["roots"] if r["id"] == rid))
    bead.update(changes)
    return bead


class Finished(unittest.TestCase):
    def test_fixture_holds_the_15_root_failures_with_passing_count_steps(self):
        counted = {s["metadata"].get("gc.root_bead_id") for s in HISTORY["steps"]
                   if s["metadata"].get("gc.outcome") == "pass"}
        for rid in ROOT_FAILED:
            self.assertIn(rid, counted)
            self.assertTrue(watchdog.failed(root(rid)), rid)

    def test_root_fail_with_count_pass_is_not_finished(self):
        for rid in ROOT_FAILED:
            self.assertFalse(watchdog.finished(root(rid)), rid)

    def test_passing_root_is_finished(self):
        self.assertTrue(watchdog.finished(root("ma-c3510")))

    def test_open_root_is_neither(self):
        bead = root("ma-c3510", status="in_progress", closed_at=None)
        self.assertFalse(watchdog.finished(bead))
        self.assertFalse(watchdog.failed(bead))

    def test_last_finished_skips_failed_roots(self):
        now = at("2026-11-30T07:00:00Z")
        steps = watchdog.as_of(HISTORY["steps"], now)
        roots = watchdog.as_of(HISTORY["roots"], now)
        self.assertEqual(watchdog.last_finished_pass(steps, roots)[0], "ma-vobbu")


class AsOf(unittest.TestCase):
    def test_later_beads_dropped_and_later_closes_undone(self):
        now = at("2026-11-27T12:00:00Z")
        roots = {r["id"]: r for r in watchdog.as_of(HISTORY["roots"], now)}
        self.assertNotIn("ma-c3510", roots)
        self.assertEqual(roots["ma-h3jwh"]["status"], "in_progress")
        self.assertNotIn("gc.outcome", roots["ma-h3jwh"]["metadata"])


class Alarms(unittest.TestCase):
    def test_stale_after_piu11_and_6d7bn(self):
        # ma-vobbu (11-29 06:39) is the last passing pass; piu11 and 6d7bn failed.
        found = found_at(at("2026-11-30T07:00:00Z"))
        self.assertIn("ma-vobbu", found["stale"][0])

    def test_two_scheduled_failures_in_a_row(self):
        found = found_at(at("2026-11-30T06:20:00Z"))
        self.assertIn("ma-piu11", found["failing"][0])
        self.assertIn("ma-6d7bn", found["failing"][0])
        self.assertIsNone(found["stale"])

    def test_one_failure_does_not_alarm(self):
        self.assertIsNone(found_at(at("2026-11-29T23:30:00Z"))["failing"])

    def test_manual_reruns_do_not_count_as_scheduled(self):
        # 11-28 19:45-11-29 01:27: one scheduled fail (vrgq6) among manual reruns.
        self.assertIsNone(found_at(at("2026-11-29T02:00:00Z"))["failing"])

    def test_clears_when_a_scheduled_pass_passes(self):
        self.assertIsNone(found_at(at("2026-11-30T23:00:00Z"))["failing"])

    def test_open_over_6_h(self):
        # ma-h3jwh opened 11-27 05:15 and closed 23:15.
        self.assertIsNone(found_at(at("2026-11-27T11:00:00Z"))["open"])
        found = found_at(at("2026-11-27T11:16:00Z"))
        self.assertIn("ma-h3jwh", found["open"][0])
        self.assertIsNone(found["stale"])
        self.assertIsNone(found_at(at("2026-11-27T23:30:00Z"))["open"])

    def test_all_well_after_a_good_pass(self):
        found = found_at(at("2026-11-30T23:00:00Z"))
        self.assertFalse(any(found.values()), found)


class Run(unittest.TestCase):
    def test_new_problem_sent_once_then_cleared(self):
        now = datetime(2026, 11, 30, 7, tzinfo=timezone.utc)
        sent = []
        state = {}
        found = {"open": ("loud", "quiet"), "stale": None}
        with contextlib.redirect_stdout(io.StringIO()):
            self._run(now, state, found, sent)
        self.assertEqual(sent, [("loud", False), ("quiet", True)])
        self.assertEqual(state, {})

    def _run(self, now, state, found, sent):
        watchdog.run(now, state, found, lambda t, s: sent.append((t, s)) or True)
        watchdog.run(now + timedelta(hours=1), state, found, lambda t, s: sent.append((t, s)) or True)
        watchdog.run(now + timedelta(hours=2), state, {"open": None},
                     lambda t, s: sent.append((t, s)) or True)


if __name__ == "__main__":
    unittest.main()
