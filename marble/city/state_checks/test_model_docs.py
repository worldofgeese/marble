#!/usr/bin/env python3
"""GLOSSARY.md defines the maintenance order the way the orders run (bead home-manager-832c.11.23).

A state check (ADR-0015 step 4): the glossary is in the state repo. Moved from
marble/city/tests/test_model_docs.py. It returns there when the docs move (step 6).
"""
import re
import tomllib
import unittest

from state_checkout import CITY, STATE

REPO = STATE


def glossary_entry(term):
    text = (REPO / "GLOSSARY.md").read_text()
    m = re.search(rf"^\*\*{re.escape(term)}\*\*:\n(.*?)(?=^\*\*|\Z)", text, re.M | re.S)
    if not m:
        raise AssertionError(f"GLOSSARY.md has no entry {term!r}")
    return m.group(1)


class GlossaryOrders(unittest.TestCase):
    def test_maintenance_order_names_the_pass_orders_triggers(self):
        entry = glossary_entry("Maintenance order")
        for name in ("pre-update-pass", "post-update-pass", "maintenance-pass"):
            order = tomllib.loads((CITY / "orders" / f"{name}.toml").read_text())["order"]
            self.assertIn(order["trigger"], entry, name)
        self.assertNotIn("whose schedule trigger", entry)


if __name__ == "__main__":
    unittest.main()
