#!/usr/bin/env python3
"""ADR-0005 names the "evidence, not instructions" rule (bead home-manager-832c.11.26).

A state check (ADR-0015 step 4): the ADR is in the state repo's docs/adr.
Moved from marble/city/tests/test_prompt_untrusted.py. It returns there when
the Marble ADRs move (step 6).
"""
import unittest

from state_checkout import STATE

ADR = STATE / "docs" / "adr" / "0005-marble-reach-beyond-loving-kypris.md"


class UntrustedRuleTest(unittest.TestCase):
    def test_adr_references_the_rule(self):
        self.assertIn("home-manager-832c.11.26", ADR.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
