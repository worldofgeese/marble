#!/usr/bin/env python3
"""ADR-0003 matches assets/providers.json (bead home-manager-832c.10.20).

A state check (ADR-0015 step 4): the ADR is in the state repo's docs/adr.
Moved from marble/city/tests/test_providers_data.py. It returns there when
the Marble ADRs move (step 6).
"""
import sys
import unittest

from state_checkout import CITY, STATE

ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

import model_providers  # noqa: E402


class AdrMatches(unittest.TestCase):
    """ADR-0003 states the allowlist and who decides membership vs order
    (bead home-manager-832c.10.20); it must not drift from the table."""
    ADR = (STATE / "docs" / "adr" / "0003-free-inference-through-omniroute.md").read_text()

    def test_adr_names_the_table_and_no_retired_tool(self):
        self.assertIn("assets/providers.json", self.ADR)
        self.assertNotIn("check-free-only.py", self.ADR)
        self.assertNotIn("`PROVIDERS` in `pick-model.py`", self.ADR)

    def test_adr_counts_every_provider(self):
        words = {0: "no", 1: "one", 2: "two", 3: "three", 4: "four", 5: "five",
                 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}
        count = len(model_providers.rows())
        self.assertIn(f"{words.get(count, count)} providers", " ".join(self.ADR.split()))

    def test_adr_says_the_ranking_orders_and_never_adds_a_member(self):
        text = " ".join(self.ADR.split())
        self.assertIn("Membership and order", text)
        self.assertIn("The ranking orders only; it never adds a member", text)


if __name__ == "__main__":
    unittest.main()
