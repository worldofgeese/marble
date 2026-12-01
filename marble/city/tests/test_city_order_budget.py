#!/usr/bin/env python3
"""The dispatch budget is raised so one slow sweep cannot starve the rotation.

gc 1.5.1 deletes one order-tracking bead per `bd` subprocess (~2.7 s a bead), so
the 30 m retention sweep holds a dispatch slot for minutes and burns its 5 m
order timeout. At the default budget of 4 it starved the 30 s/1 m health orders
and `gc doctor --check order-firing-current` errored on 2026-11-30. The raise in
`marble/city/city.toml` is an interim mitigation (bead home-manager-potl) to be
removed once gc batches deletes (upstream a1eb65702f #9097,
bead home-manager-832c.9.1).
"""
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1] / "city.toml"

# gc's built-in default when `orders.max_dispatches_per_tick` is unset.
DEFAULT_BUDGET = 4


def city():
    with CITY.open("rb") as handle:
        return tomllib.load(handle)


def comment_above(key):
    """The contiguous `#` lines directly above `key = ...` in city.toml."""
    lines, found = CITY.read_text().splitlines(), None
    for index, line in enumerate(lines):
        if line.split("=")[0].strip() == key:
            found = index
            break
    if found is None:
        raise AssertionError(f"{key} is not set in {CITY}")
    comments = []
    for line in reversed(lines[:found]):
        if not line.lstrip().startswith("#"):
            break
        comments.append(line.lstrip("# "))
    return " ".join(reversed(comments))


class DispatchBudget(unittest.TestCase):
    def test_the_budget_is_raised_above_the_default(self):
        budget = city()["orders"]["max_dispatches_per_tick"]
        self.assertIsInstance(budget, int)
        self.assertGreater(budget, DEFAULT_BUDGET)

    def test_the_comment_records_why_and_how_to_remove_it(self):
        comment = comment_above("max_dispatches_per_tick")
        # Why: the sweep is slow and hogs a slot; its starvation is observable.
        self.assertIn("sweep", comment)
        self.assertIn("order-firing-current", comment)
        # It is a stopgap, and the real fix is the upstream batching one.
        self.assertIn("interim", comment.lower())
        self.assertIn("home-manager-yepc", comment)


    def test_the_budget_fits_the_ring_in_two_patrol_passes(self):
        # 29 clock-driven orders, 30 s patrol, tightest interval 1 m: two
        # passes need ceil(29 / 2) = 15 slots (bead home-manager-832c.11.9;
        # nudge-marker-sweep added the 28th, bead home-manager-k79c, and
        # tmux-server-keepalive the 29th, bead home-manager-qrnn).
        self.assertGreaterEqual(city()["orders"]["max_dispatches_per_tick"], 15)


class HealthOrderCadence(unittest.TestCase):
    """The 30 s pack health orders keep their shipped interval.

    1m and 50s overrides were both measured slower (80-120 s between fires)
    than the shipped 30 s (p50 60 s) on Marble's irregular patrol ticks.
    """

    NAMES = {"dolt-health", "beads-health", "gate-sweep"}

    def test_the_health_orders_are_not_overridden(self):
        overrides = {
            o["name"] for o in city()["orders"].get("overrides", [])
        }
        self.assertFalse(self.NAMES & overrides)

    def test_the_comment_records_the_measurement(self):
        text = CITY.read_text()
        self.assertIn("pushed them to 80-120 s", text)
        self.assertIn("home-manager-00vs", text)


if __name__ == "__main__":
    unittest.main()
