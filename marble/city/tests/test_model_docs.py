#!/usr/bin/env python3
"""The model docs say what the code does (bead home-manager-832c.11.23).

pick-model.py's docstring lists the candidates the pick tries, and GLOSSARY.md
defines the maintenance order. Both drifted from the code: the docstring named
a FALLBACKS list that no longer exists once the allowlist became
assets/providers.json (bead home-manager-832c.10.16), and the glossary said a
schedule trigger starts the passes while the pass orders use a condition
trigger and a manual one. These checks tie the text to the data it describes.
The glossary check is in marble/city/state_checks/test_model_docs.py.
"""
import ast
import re
import sys
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
PICK = CITY / "assets" / "steps" / "pick-model.py"
sys.path.insert(0, str(CITY / "assets"))
import model_providers  # noqa: E402


class PickModelDocstring(unittest.TestCase):
    def setUp(self):
        self.tree = ast.parse(PICK.read_text())
        self.doc = ast.get_docstring(self.tree)

    def test_one_numbered_item_per_provider_row(self):
        items = re.findall(r"^(\d+)\. ", self.doc, re.M)
        self.assertEqual([int(i) for i in items], list(range(1, len(model_providers.rows()) + 1)))

    def test_names_no_constant_the_module_lacks(self):
        defined = {t.id for node in ast.walk(self.tree) if isinstance(node, ast.Assign)
                   for t in node.targets if isinstance(t, ast.Name)}
        named = set(re.findall(r"\b[A-Z][A-Z_]{3,}\b", self.doc))
        self.assertEqual(named - defined - {"NVIDIA", "JSON", "UTC", "TTL"}, set())


if __name__ == "__main__":
    unittest.main()
