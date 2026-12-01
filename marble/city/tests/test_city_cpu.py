#!/usr/bin/env python3
"""Idle control-loop CPU knobs in marble/city/city.toml (bead home-manager-832c.11.28.1).

On 2026-12-01 the marble container sat at ~3.9 cores with no pass open. Two of
the measured sources are cut with native Gas City knobs: the core pack's
cross-rig-deps order (Marble has no cross-rig deps) and the 2 s nudge poller
cycle.
"""
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1] / "city.toml"


def city():
    with CITY.open("rb") as handle:
        return tomllib.load(handle)


class IdleCpuKnobs(unittest.TestCase):
    def test_cross_rig_deps_is_skipped_with_its_lift_condition(self):
        self.assertIn("cross-rig-deps", city()["orders"]["skip"])
        text = CITY.read_text()
        self.assertIn("depends_on_external", text)
        self.assertIn("Lift this skip if Marble ever links beads", text)

    def test_the_skip_keeps_the_existing_entries(self):
        skip = city()["orders"]["skip"]
        self.assertIn("mol-dog-stale-db", skip)
        self.assertIn("binding-snapshot", skip)

    def test_the_nudge_poller_runs_slower_than_the_2s_default(self):
        interval = city()["session"]["nudge_poll_interval"]
        self.assertTrue(interval.endswith("s"))
        self.assertGreaterEqual(int(interval[:-1]), 10)
        # Slower, but still far below a pass step's minutes.
        self.assertLessEqual(int(interval[:-1]), 30)


if __name__ == "__main__":
    unittest.main()
