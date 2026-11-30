#!/usr/bin/env python3
"""Tests for suspension-watch.py: the grace period, the dedup key, the
recorded-hold exemption, and the mail. Every gc and bd call is mocked. The
tests make no real writes.
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("suspension_watch", ASSETS / "suspension-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)


class Due(unittest.TestCase):
    def test_quiet_before_grace(self):
        self.assertFalse(watch.due(watch.GRACE - timedelta(seconds=1)))

    def test_mails_at_grace(self):
        self.assertTrue(watch.due(watch.GRACE))

    def test_mails_however_long_it_lasts(self):
        # gc mail --dedup suppresses the repeat, so the watch asks every run.
        self.assertTrue(watch.due(watch.GRACE + timedelta(hours=3)))
        self.assertTrue(watch.due(watch.GRACE + timedelta(days=2, hours=14)))


class Key(unittest.TestCase):
    def test_one_key_per_episode(self):
        started = datetime(2026, 11, 27, 4, 41, 45, tzinfo=timezone.utc)
        self.assertEqual(watch.key("runner", started), "marble-suspension-runner-1795754505")
        self.assertNotEqual(watch.key("runner", started + timedelta(seconds=1)),
                            watch.key("runner", started))

    def test_each_agent_has_its_own_key(self):
        started = datetime(2026, 11, 27, 4, 41, 45, tzinfo=timezone.utc)
        self.assertNotEqual(watch.key("runner", started), watch.key("maintainer", started))


class Suspended(unittest.TestCase):
    def test_only_the_production_agents_that_are_suspended(self):
        listing = {"agents": [
            {"name": "runner", "suspended": True},
            {"name": "maintainer", "suspended": True},
            {"name": "bd.dog", "suspended": True},  # a pack agent: its pack's business
            {"name": "control-dispatcher", "suspended": False},
        ]}
        import json
        with patch.object(watch, "run", return_value=json.dumps(listing)):
            self.assertEqual(watch.suspended_agents(), ["runner", "maintainer"])


class Since(unittest.TestCase):
    def city(self, text, mtime=None):
        root = Path(tempfile.mkdtemp())
        agent = root / "agents" / "runner"
        agent.mkdir(parents=True)
        path = agent / "agent.toml"
        path.write_text(text)
        if mtime:
            os.utime(path, (mtime, mtime))
        return root

    def test_reads_the_write_that_set_the_flag(self):
        stamp = datetime(2026, 11, 27, 4, 41, 45, tzinfo=timezone.utc)
        root = self.city('name = "runner"\nsuspended = true\n', stamp.timestamp())
        with patch.object(watch, "CITY", root):
            self.assertEqual(watch.since("runner"), stamp.replace(microsecond=0))

    def test_a_file_without_the_flag_has_no_time(self):
        root = self.city('name = "runner"\n')
        with patch.object(watch, "CITY", root):
            self.assertIsNone(watch.since("runner"))

    def test_a_missing_agent_has_no_time(self):
        with patch.object(watch, "CITY", Path(tempfile.mkdtemp())):
            self.assertIsNone(watch.since("runner"))


class Holds(unittest.TestCase):
    def test_returns_open_hold_beads(self):
        listing = [{"id": "ma-hold1", "status": "open",
                    "metadata": {"marble.hold": "runner"}}]
        import json
        with patch.object(watch, "run", return_value=json.dumps(listing)) as run:
            self.assertEqual(watch.holds("runner"), ["ma-hold1"])
        self.assertEqual(run.call_args[0][:2], ("bd", "list"))
        self.assertIn("marble.hold=runner", run.call_args[0])

    def test_no_bead_means_no_hold(self):
        with patch.object(watch, "run", return_value=""):
            self.assertEqual(watch.holds("runner"), [])


class Main(unittest.TestCase):
    def run_watch(self, age, holds=(), suspended=("runner",)):
        sent = []
        with patch.object(watch, "suspended_agents", return_value=list(suspended)), \
             patch.object(watch, "since", return_value=NOW - age), \
             patch.object(watch, "holds", return_value=list(holds)), \
             patch.object(watch, "mail", side_effect=lambda name, a, s: sent.append(name)):
            self.assertEqual(watch.main(), 0)
        return sent

    def test_mails_an_unexplained_suspension(self):
        self.assertEqual(self.run_watch(timedelta(hours=2)), ["runner"])

    def test_quiet_while_a_hold_is_recorded(self):
        self.assertEqual(self.run_watch(timedelta(hours=2), holds=["ma-hold1"]), [])

    def test_quiet_inside_the_grace_period(self):
        self.assertEqual(self.run_watch(timedelta(minutes=5)), [])

    def test_a_failed_mail_is_reported_not_raised(self):
        import subprocess
        with patch.object(watch, "suspended_agents", return_value=["runner"]), \
             patch.object(watch, "since", return_value=NOW - timedelta(hours=2)), \
             patch.object(watch, "holds", return_value=[]), \
             patch.object(watch, "mail", side_effect=subprocess.CalledProcessError(1, "gc")):
            self.assertEqual(watch.main(), 1)


class Body(unittest.TestCase):
    def test_names_the_resume_command_and_the_recorded_hold(self):
        text = watch.body("maintainer", timedelta(days=2, hours=1))
        self.assertIn("for 2 days 1 hour", text)
        self.assertIn("marble gc agent resume maintainer", text)
        self.assertIn('{"marble.hold":"maintainer"}', text)
        self.assertIn("gc resume", text)

    def test_says_minutes_and_hours(self):
        self.assertEqual(watch.said(timedelta(minutes=16)), "16 minutes")
        self.assertEqual(watch.said(timedelta(minutes=1)), "1 minute")
        self.assertEqual(watch.said(timedelta(hours=1)), "1 hour")
        self.assertEqual(watch.said(timedelta(hours=3)), "3 hours")
        self.assertEqual(watch.said(timedelta(days=1, hours=2)), "1 day 2 hours")


if __name__ == "__main__":
    unittest.main()
