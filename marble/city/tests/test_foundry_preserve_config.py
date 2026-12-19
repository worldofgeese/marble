#!/usr/bin/env python3
"""Foundry keeps its own config: an owner decision, not a cleanup target.

On 2026-12-16 pass gcg-336422 removed CONTAINER_PRESERVE_CONFIG=true from the
foundryvtt unit because the entrypoint logs warnings about it (commit f65ed2b).
On the next start the launcher regenerated Config/options.json and admin.txt
from the units variables and the owners hand-kept settings were lost. The
owner decided on 2026-12-19 that the setting stays. This test pins it, and
pins the `# owner-keep:` marker that makes the deploy step refuse a change
that removes it (marble_core/domain/owner_keep.py).
"""
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "marble" / "city" / "assets"))
from marble_core.domain import owner_keep  # noqa: E402


def section(bundle, name):
    parts = re.split(r"^---\s*$", bundle, flags=re.M)
    hits = [p for p in parts if re.search(rf"^# FileName={re.escape(name)}\s*$", p, flags=re.M)]
    if len(hits) != 1:
        raise AssertionError(f"expected one {name} section, found {len(hits)}")
    return hits[0]


class FoundryPreserveConfig(unittest.TestCase):
    def test_foundryvtt_unit_preserves_config(self):
        text = section((REPO / "openclaw.quadlets").read_text(), "foundryvtt")
        env = " ".join(line.split("=", 1)[1] for line in text.splitlines()
                       if line.startswith("Environment="))
        self.assertIn("CONTAINER_PRESERVE_CONFIG=true", env.split(),
                      "the foundryvtt unit must keep CONTAINER_PRESERVE_CONFIG=true (owner decision 2026-12-19)")

    def test_foundryvtt_unit_carries_its_owner_keep_marker(self):
        text = section((REPO / "openclaw.quadlets").read_text(), "foundryvtt")
        kept = [m for m in owner_keep.markers(text) if "CONTAINER_PRESERVE_CONFIG=true" in m.tokens]
        self.assertEqual(len(kept), 1, "the foundryvtt unit must mark CONTAINER_PRESERVE_CONFIG=true owner-keep")
        self.assertTrue(kept[0].reason)
        self.assertEqual(kept[0].decided, "2026-12-19")
        self.assertTrue(owner_keep.holds(text, "CONTAINER_PRESERVE_CONFIG=true"))


if __name__ == "__main__":
    unittest.main()
