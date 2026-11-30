#!/usr/bin/env python3
"""The city's retention settings keep `gc doctor` green and the log bounded.

Gas City fails the event log at a hardcoded 100 MB while rotation defaults to
256 MiB, and it warns above 501 closed order-tracking beads, which the 7 d
default reaches in a week at this city's order cadence. Both limits live in
`marble/city/city.toml`; the checks below are the ones the values were chosen
for (bead home-manager-832c.11.3).
"""
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1] / "city.toml"

# gc doctor's own numbers: `events-log-size` compares against 100 MB, and
# `order-tracking-retention` warns at 501 closed order-tracking beads.
DOCTOR_EVENTS_BYTES = 100_000_000
DOCTOR_TRACKING_BEADS = 501

MIB = 1024 * 1024

# Measured on the live city on 30 Nov 2026: 52,300 closed order-tracking beads
# over 7 days across 28 orders, i.e. about 311 an hour, and the pruning sweep
# always keeps the newest 10 closed beads of every order.
TRACKING_CLOSED_PER_HOUR = 311
TRACKING_ORDERS = 28


def city():
    with CITY.open("rb") as handle:
        return tomllib.load(handle)


def minutes(value):
    """Go duration with the units the schema accepts: h, m, d."""
    units = {"h": 60, "m": 1, "d": 1440}
    total, number = 0, ""
    for char in value:
        if char.isdigit():
            number += char
            continue
        if char not in units or not number:
            raise AssertionError(f"unexpected duration {value!r}")
        total += int(number) * units[char]
        number = ""
    if number:
        raise AssertionError(f"duration {value!r} has no unit")
    return total


class EventsRotation(unittest.TestCase):
    def rotation(self):
        return city()["events"]["rotation"]

    def test_the_log_rotates_before_the_doctor_warns(self):
        # The failure this fixes: rotation defaulted to 256 MiB, so events.jsonl
        # reached 106 MB and the doctor failed the check.
        self.assertLess(self.rotation()["max_size_bytes"], DOCTOR_EVENTS_BYTES)

    def test_the_log_does_not_rotate_constantly(self):
        self.assertGreaterEqual(self.rotation()["max_size_bytes"], 32 * MIB)

    def test_archives_are_retained(self):
        self.assertGreater(minutes(self.rotation()["archive_retain_age"]), 0)


class OrderTrackingRetention(unittest.TestCase):
    def policy(self):
        return city()["beads"]["policies"]["order_tracking"]

    def test_pruning_is_configured(self):
        self.assertIn("delete_after_close", self.policy())

    def test_the_window_stays_below_the_doctor_count(self):
        window = minutes(self.policy()["delete_after_close"])
        kept = window / 60 * TRACKING_CLOSED_PER_HOUR + TRACKING_ORDERS * 10
        self.assertLess(kept, DOCTOR_TRACKING_BEADS)
