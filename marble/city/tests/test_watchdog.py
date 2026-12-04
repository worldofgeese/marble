#!/usr/bin/env python3
"""Tests for marble/marble-watchdog.py: a pass counts as finished only when its
root passed, two failed scheduled passes in a row alarm, and a workflow open
for 6 hours alarms. The history is a read-only copy of Marble's real count
steps and workflow roots (fixtures/watchdog-history.json, taken 2026-12-01),
which holds the 15 root-failed passes of the 360 review and the 18-hour
ma-h3jwh. No call reaches podman or Telegram.
"""
import contextlib
import hashlib
import hmac
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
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
        if args[:2] == ("gc", "ready"):
            status = args[args.index("--status") + 1]
            field = args[args.index("--metadata-field") + 1]
            pool = HISTORY["steps"] if field == "marble.step=count" else HISTORY["roots"]
            return [b for b in pool if b.get("status") == status]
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


class MissedWindow(unittest.TestCase):
    """A scheduled window that closes without its pass starting alarms
    (bead home-manager-832c.11.17.1). ma-h3jwh (post-update-pass, open
    11-27 05:15 to 23:15) kept the 11-27 22:00 pre-update-pass from starting."""

    def test_windows_come_from_the_pass_orders(self):
        self.assertEqual(sorted(watchdog.windows()),
                         [("post-update-pass", "05:15", "07:00"),
                          ("pre-update-pass", "22:00", "23:00")])

    def test_window_eaten_by_ma_h3jwh_alarms(self):
        found = found_at(at("2026-11-27T23:00:00Z"))
        text = found["missed-pre-update-pass"][0]
        self.assertIn("pre-update-pass window 2026-11-27 22:00–23:00 UTC closed", text)
        self.assertIn("ma-h3jwh", text)
        self.assertIsNone(found["missed-post-update-pass"])

    def test_no_alarm_while_the_window_is_open(self):
        # 22:30: the last closed pre-update window is 11-26's, not tonight's.
        found = found_at(at("2026-11-27T22:30:00Z"))
        self.assertNotIn("2026-11-27 22:00", found["missed-pre-update-pass"][0]
                         if found["missed-pre-update-pass"] else "")

    def test_clears_when_the_next_window_starts_its_pass(self):
        # 11-28 22:00: ma-vrgq6 started in the window.
        self.assertIsNone(found_at(at("2026-11-28T23:00:00Z"))["missed-pre-update-pass"])

    def test_a_pass_started_in_the_window_is_not_missed(self):
        roots = [{"id": "ma-x", "title": "post-update-pass", "created_at": "2026-12-01T05:15:30Z",
                  "status": "closed", "closed_at": "2026-12-01T06:00:00Z", "metadata": {}}]
        self.assertEqual(watchdog.missed_windows(
            roots, at("2026-12-01T07:00:00Z"), [("post-update-pass", "05:15", "07:00")]), [])

    def test_no_open_workflow_says_the_order_did_not_fire(self):
        missed = watchdog.missed_windows([], at("2026-12-01T07:10:00Z"),
                                         [("post-update-pass", "05:15", "07:00")])
        self.assertEqual([(f, watchdog.show(b), watchdog.show(e), busy) for f, b, e, busy in missed],
                         [("post-update-pass", "2026-12-01 05:15 UTC", "2026-12-01 07:00 UTC", [])])


class Deadman(unittest.TestCase):
    """kypris-deadman's own cron is watched from here (bead home-manager-832c.12.6.2)."""
    NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

    def status(self, minutes_ago):
        last = int((self.NOW - timedelta(minutes=minutes_ago)).timestamp())
        return lambda: {"ok": True, "last_check": last, "senders": []}

    @staticmethod
    def failing(code=None):
        def status():
            if code:
                raise urllib.error.HTTPError(watchdog.DEADMAN_URL, code, "x", {}, None)
            raise urllib.error.URLError("no route")
        return status

    def test_fresh_cron_is_quiet(self):
        self.assertIsNone(watchdog.check_deadman(self.NOW, {}, self.status(4)))

    def test_cron_older_than_30_min_alarms(self):
        self.assertIsNone(watchdog.check_deadman(self.NOW, {}, self.status(29)))
        loud, clear = watchdog.check_deadman(self.NOW, {}, self.status(31))
        self.assertIn("last ran its cron at 2026-12-01 11:29 UTC, 31 min ago", loud)
        self.assertIn("runs its cron again", clear)

    def test_never_ran(self):
        loud, _ = watchdog.check_deadman(self.NOW, {}, lambda: {"last_check": 0})
        self.assertIn("never ran its cron", loud)

    def test_one_failed_read_is_quiet_two_alarm(self):
        state = {}
        self.assertIsNone(watchdog.check_deadman(self.NOW, state, self.failing(401)))
        self.assertEqual(state[watchdog.DEADMAN_MISSES], 1)
        loud, _ = watchdog.check_deadman(self.NOW, state, self.failing(401))
        self.assertIn("failed on 2 watchdog runs in a row (HTTP 401)", loud)
        self.assertIn("bot token", loud)
        self.assertIsNotNone(watchdog.check_deadman(self.NOW, state, self.failing()))

    def test_a_good_read_resets_the_count(self):
        state = {}
        watchdog.check_deadman(self.NOW, state, self.failing())
        watchdog.check_deadman(self.NOW, state, self.status(1))
        self.assertNotIn(watchdog.DEADMAN_MISSES, state)
        self.assertIsNone(watchdog.check_deadman(self.NOW, state, self.failing()))

    def test_status_uses_the_ping_hmac_and_user_agent(self):
        seen = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(request, timeout):
            seen["url"], seen["headers"] = request.full_url, dict(request.header_items())
            return Response(b'{"last_check": 5}')
        with patch.object(watchdog.urllib.request, "urlopen", urlopen):
            self.assertEqual(watchdog.deadman_status("tok")["last_check"], 5)
        key = hmac.new(b"tok", b"deadman-heartbeat", hashlib.sha256).hexdigest()
        self.assertEqual(seen["url"], watchdog.DEADMAN_URL + "/status")
        self.assertEqual(seen["headers"]["Authorization"], f"Bearer {key}")
        self.assertNotIn("Python-urllib", seen["headers"]["User-agent"])

    def test_rehearsal_one_alert_then_one_clear(self):
        """main() on three hourly runs: stale cron -> loud, still stale -> nothing,
        fresh -> silent clear. Factory checks all well; nothing reaches podman."""
        sent = []
        runs = [(self.NOW, 45), (self.NOW + timedelta(hours=1), 105),
                (self.NOW + timedelta(hours=2), 3)]
        with tempfile.TemporaryDirectory() as tmp:
            for now, ago in runs:
                last = int((now - timedelta(minutes=ago)).timestamp())
                with patch.object(watchdog, "STATE", Path(tmp) / "state.json"), \
                        patch.object(watchdog, "check", lambda now: {"stale": None}), \
                        patch.object(watchdog, "bot_token", lambda: "tok"), \
                        patch.object(watchdog, "deadman_status", lambda t, last=last: {"last_check": last}), \
                        patch.object(watchdog, "send", lambda t, text, silent: sent.append((text, silent)) or True), \
                        patch.dict(watchdog.os.environ, {"MARBLE_WATCHDOG_NOW": now.isoformat()}), \
                        patch.object(sys, "argv", ["marble-watchdog.py"]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(watchdog.main(), 0)
            self.assertEqual(json.loads((Path(tmp) / "state.json").read_text()), {})
        self.assertEqual(len(sent), 2, sent)
        self.assertIn("kypris-deadman last ran its cron", sent[0][0])
        self.assertFalse(sent[0][1])
        self.assertEqual(sent[1], ("Marble: the dead-man checker kypris-deadman runs its cron again.", True))


if __name__ == "__main__":
    unittest.main()
