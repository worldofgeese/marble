#!/usr/bin/env python3
"""The dispatch budget is raised so one slow sweep cannot starve the rotation.

gc 1.5.1 deletes one order-tracking bead per `bd` subprocess (~2.7 s a bead), so
the 30 m retention sweep holds a dispatch slot for minutes and burns its 5 m
order timeout. At the default budget of 4 it starved the 30 s/1 m health orders
and `gc doctor --check order-firing-current` errored on 2026-11-30. The raise in
`marble/city/city.toml` is an interim mitigation (bead home-manager-potl) to be
removed once gc batches deletes (upstream 7f092064, bead home-manager-yepc).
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
        # 27 clock-driven orders, 30 s patrol, tightest interval 1 m: two
        # passes need ceil(27 / 2) = 14 slots (bead home-manager-832c.11.9).
        self.assertGreaterEqual(city()["orders"]["max_dispatches_per_tick"], 14)


class HealthOrderCadence(unittest.TestCase):
    """The 30 s pack health orders keep their every-second-tick cadence.

    A 30 s cooldown on a 30 s patrol fires every 60 s, which doctor calls
    overdue at 45 s; 1 m slipped to every third tick (90 s). 50 s keeps the
    60 s cadence and puts the overdue line at 75 s.
    """

    NAMES = {"dolt-health", "beads-health", "gate-sweep"}

    def test_the_30s_pack_orders_are_overridden_to_50s(self):
        overrides = {
            o["name"]: o for o in city()["orders"].get("overrides", [])
        }
        self.assertLessEqual(self.NAMES, set(overrides))
        for name in self.NAMES:
            self.assertEqual(overrides[name].get("interval"), "50s", name)
            self.assertNotIn("rig", overrides[name], name)

    def test_the_comment_records_why_and_when_to_lift_it(self):
        text = CITY.read_text()
        self.assertIn("order-firing-current called them overdue", text)
        self.assertIn("every third tick", text)
        self.assertIn("home-manager-00vs", text)


if __name__ == "__main__":
    unittest.main()
