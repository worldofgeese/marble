"""The `# owner-keep:` markers in the real state hold (ADR-0015 step 4).

A state check: Marble's owner-keep parser (marble_core/domain/owner_keep.py)
against the real bundle and the docs that show the syntax. Moved from
marble/city/tests/test_owner_keep_gate.py.
"""
import sys
import unittest

from state_checkout import CITY, STATE

sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True

from marble_core.domain import owner_keep  # noqa: E402

REPO = STATE


class DocsTest(unittest.TestCase):
    # The Marble runbook returns to marble/city/tests when the docs move (step 6).
    def test_the_docs_that_show_the_syntax_carry_no_marker(self):
        for path in ("docs/runbooks/marble.md", "AGENTS.md"):
            self.assertEqual(owner_keep.markers((REPO / path).read_text()), [], path)


class CheckoutMarkersTest(unittest.TestCase):
    """The markers the checkout carries are well formed and hold on main."""

    def test_every_marker_in_the_bundle_has_a_reason_a_date_and_holds(self):
        text = (REPO / "openclaw.quadlets").read_text()
        keeps = owner_keep.kept(text, name="openclaw.quadlets")
        self.assertIn(("foundryvtt.container", "CONTAINER_PRESERVE_CONFIG=true"),
                      [(u, t) for u, t, _ in keeps])
        sections = owner_keep.sections(text, name="openclaw.quadlets")
        for unit, token, marker in keeps:
            with self.subTest(unit=unit, token=token):
                self.assertTrue(marker.reason, "a marker needs reason=\"...\"")
                self.assertRegex(marker.decided, r"^\d{4}-\d{2}-\d{2}$")
                self.assertTrue(owner_keep.holds(sections[unit], token))


if __name__ == "__main__":
    unittest.main()
