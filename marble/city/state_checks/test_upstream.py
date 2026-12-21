"""Only the marble unit holds the upstream filing token (ADR-0015 step 4).

A state check: Marble's rule that upstream.py is the one path that files
upstream issues, checked against the real bundle. Moved from
marble/city/tests/test_upstream.py (class OnePath).
"""
import re
import unittest

from state_checkout import STATE

REPO = STATE


class OnePath(unittest.TestCase):
    def test_the_filing_token_is_mounted_into_one_unit_only(self):
        units = (REPO / "openclaw.quadlets").read_text().split("\n---\n")
        holders = [re.search(r"# FileName=(\S+)", u).group(1) for u in units if "factory_github_token" in u]
        self.assertEqual(holders, ["marble"])


if __name__ == "__main__":
    unittest.main()
