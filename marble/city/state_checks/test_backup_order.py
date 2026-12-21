#!/usr/bin/env python3
"""The nightly logical dump runs before podman auto-update (bead 832c.8.8).

Migrate-on-start apps (assets/migrating-units.json) used to update at
00:00-00:15 UTC while their dump ran at 00:30, so the only pre-update copy was
~22 h old and the 00:30 dump captured the post-migration state. These checks
pin the host order: the auto-update unit requires and follows the dump, and the
dump's own timer fires before the auto-update window and outside the
pre-update pass window.

Reads the unit files only; no systemd needed. A state check (ADR-0015 step 4):
Marble's Zerobyte schedule against the real units in the state checkout.
"""
import configparser
import importlib.util
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from state_checkout import CITY, STATE

USER_UNITS = STATE / "systemd" / "user"
DROP_IN = USER_UNITS / "podman-auto-update.service.d" / "20-backup-first.conf"
DUMP_TIMER = USER_UNITS / "db-logical-backup.timer"
DUMP = "db-logical-backup.service"
# The vendor podman-auto-update.timer: OnCalendar=daily, RandomizedDelaySec=900.
AUTO_UPDATE_START_MINUTE = 0
# marble/city/orders/pre-update-pass.toml: 22:00-23:00 UTC.
PRE_UPDATE_PASS = (22 * 60, 23 * 60)
ASSETS = CITY / "assets"
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("zerobyte_order", ASSETS / "zerobyte.py")
zerobyte = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(zerobyte)
# A dump run takes ~30 s and a Zerobyte copy of these volumes at most ~62 s
# (measured 2026-12-01); the margins below are generous on both.
DUMP_MINUTES = 10
JOB_MINUTES = 5


def unit(path):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def words(parser, section, key):
    return parser.get(section, key, fallback="").split()


class BackupBeforeAutoUpdateTest(unittest.TestCase):
    def test_auto_update_requires_and_follows_the_dump(self):
        drop_in = unit(DROP_IN)
        self.assertIn(DUMP, words(drop_in, "Unit", "Requires"))
        self.assertIn(DUMP, words(drop_in, "Unit", "After"))

    def test_the_drop_in_only_adds_dependencies(self):
        # Wants= would let the update run after a failed dump.
        self.assertEqual(unit(DROP_IN).sections(), ["Unit"])
        self.assertNotIn(DUMP, words(unit(DROP_IN), "Unit", "Wants"))

    def test_the_dump_timer_fires_before_the_auto_update_window(self):
        calendar = unit(DUMP_TIMER).get("Timer", "OnCalendar")
        match = re.fullmatch(r"\*-\*-\* (\d\d):(\d\d):00 UTC", calendar)
        self.assertIsNotNone(match, calendar)
        minute = int(match[1]) * 60 + int(match[2])
        # Evening slot: a time after midnight would race or follow the update.
        self.assertGreater(minute, 12 * 60, calendar)
        self.assertLess(minute, 24 * 60 + AUTO_UPDATE_START_MINUTE - 15, calendar)
        start, end = PRE_UPDATE_PASS
        self.assertFalse(start <= minute < end, calendar)

    def test_pre_update_copies_follow_the_dump_and_precede_the_update_all_year(self):
        # Bead 832c.11.28.2.1.1: Zerobyte's crons are local (Europe/Copenhagen),
        # the host timers are UTC, so check both offsets on real dates.
        calendar = unit(DUMP_TIMER).get("Timer", "OnCalendar")
        hour, minute = map(int, re.fullmatch(r"\*-\*-\* (\d\d):(\d\d):00 UTC", calendar).groups())
        plan = zerobyte.load_schedule_plan()
        pre = [job for job in plan["jobs"] if job["group"] == "preUpdate"]
        self.assertTrue(pre)
        local = ZoneInfo(plan["timezone"])
        for day in ("2026-01-15", "2026-03-29", "2026-07-15", "2026-10-25", "2026-12-01"):
            # The update fires on `day` at 00:00-00:15 UTC; the dump the evening before.
            update = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            dump = update - timedelta(days=1) + timedelta(hours=hour, minutes=minute)
            for job in pre:
                cron_minute, cron_hour = map(int, job["cron"].split()[:2])
                start = datetime.fromisoformat(day).replace(
                    hour=cron_hour, minute=cron_minute, tzinfo=local).astimezone(timezone.utc)
                self.assertGreaterEqual(start, dump + timedelta(minutes=DUMP_MINUTES),
                                        (day, job["name"]))
                self.assertLessEqual(start + timedelta(minutes=JOB_MINUTES), update,
                                     (day, job["name"]))

    def test_the_dump_is_a_oneshot_so_after_waits_for_it_to_finish(self):
        service = unit(USER_UNITS / DUMP)
        self.assertEqual(service.get("Service", "Type"), "oneshot")
        self.assertNotIn("RemainAfterExit", service["Service"])


if __name__ == "__main__":
    unittest.main()
