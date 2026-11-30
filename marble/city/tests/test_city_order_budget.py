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


if __name__ == "__main__":
    unittest.main()
