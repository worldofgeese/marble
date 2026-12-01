#!/usr/bin/env python3
"""The model allowlist is data, assets/providers.json (bead home-manager-832c.10.16).

pick-model.py, omniroute-free.py, model_catalog.py and model_rank.py read the
same rows through assets/model_providers.py; none parses Python source, so a
refactor of pick-model.py can no longer break three readers at parse time.
"""
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(ASSETS / "steps"))

import model_providers  # noqa: E402
import model_rank  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


of = load("omniroute_free", ASSETS / "omniroute-free.py")
pick = load("marble_pick_model_data", ASSETS / "steps" / "pick-model.py")


class OneTable(unittest.TestCase):
    def test_no_asset_parses_python_source_for_the_allowlist(self):
        offenders = [str(path.relative_to(ASSETS)) for path in ASSETS.rglob("*.py")
                     if re.search(r"\bast\.(parse|literal_eval)\b", path.read_text())]
        self.assertEqual(offenders, [])

    def test_pick_model_holds_no_provider_literal(self):
        source = (ASSETS / "steps" / "pick-model.py").read_text()
        self.assertNotRegex(source, r"(?m)^PROVIDERS = \[")
        self.assertNotRegex(source, r'(?m)^PREFERRED = "')

    def test_every_reader_sees_the_same_rows(self):
        rows = model_providers.rows()
        self.assertEqual(pick.PROVIDERS, rows)
        self.assertEqual(pick.PREFERRED, model_providers.preferred())
        self.assertEqual(of.read_providers(), [(p, m) for p, _l, _s, m in rows])
        gateway = of.read_defs()["gateway_provider"]
        self.assertEqual(model_rank.allowlist(),
                         [ref for p, _l, _s, m in rows if p != gateway for ref in (m or [])])
        self.assertEqual(model_rank.allowlist(), of.combo_models(of.read_providers(), of.read_defs()))

    def test_every_row_says_why(self):
        for row in model_providers.load()["providers"]:
            self.assertGreater(len(row.get("why") or ""), 40, row["id"])


class Shape(unittest.TestCase):
    def write(self, document):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        with handle:
            json.dump(document, handle)
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    def test_a_malformed_table_is_drift_for_the_applier_and_bad_for_the_ranking(self):
        bad = self.write({"preferred": "x", "providers": [{"id": "groq", "label": "g",
                                                           "shared": "no", "models": None}]})
        with self.assertRaises(of.Drift):
            of.read_providers(bad)
        with self.assertRaises(model_rank.Bad):
            model_rank.allowlist(bad)

    def test_a_provider_listed_twice_is_refused(self):
        row = {"id": "groq", "label": "g", "shared": False, "models": ["groq/a"]}
        with self.assertRaises(model_providers.Bad):
            model_providers.rows(self.write({"preferred": "x", "providers": [row, row]}))

    def test_a_missing_table_is_drift(self):
        with self.assertRaises(of.Drift):
            of.read_providers(ASSETS / "no-such-providers.json")


class AdrMatches(unittest.TestCase):
    """ADR-0003 states the allowlist and who decides membership vs order
    (bead home-manager-832c.10.20); it must not drift from the table."""
    ADR = (ASSETS.parents[2] / "docs" / "adr"
           / "0003-free-inference-through-omniroute.md").read_text()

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
