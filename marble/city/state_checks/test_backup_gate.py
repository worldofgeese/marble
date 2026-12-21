#!/usr/bin/env python3
"""The backup gate's migrating-units file against the real tree (ADR-0015 step 4).

A state check: marble/city/assets/migrating-units.json must describe the units
the state repo actually ships, not a memory of them. marble/city/tests/
test_backup_gate.py runs the same checks on a fixture copy.
"""
import importlib.util
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from state_checkout import CITY, STATE

ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("deploy_backup_gate_state", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
backup_gate = deploy.backup_gate


class DeterminationTest(unittest.TestCase):
    def setUp(self):
        self.rows = backup_gate.load()
        self.texts = deploy._unit_texts(STATE, STATE / "systemd" / "user")

    def test_every_row_names_a_unit_the_bundle_still_defines(self):
        for unit in self.rows:
            self.assertIn(unit, self.texts, f"{unit} is not a unit in the state checkout")

    def test_every_rows_evidence_still_holds(self):
        for unit, row in self.rows.items():
            with self.subTest(unit=unit):
                lines, problems, summary = backup_gate.evidence(
                    unit, row, self.texts.get(unit, ""), "", STATE)
                self.assertEqual(problems, [])
                self.assertEqual(len(lines), len(row["evidence"]))


class RepoRootTest(unittest.TestCase):
    def test_a_city_copy_in_the_checkout_reads_that_checkout(self):
        # The gate finds the checkout by its bundle, three levels above assets/.
        # The state checkout has no marble/ after ADR-0015 step 6, so the copy
        # is placed in a temporary checkout that holds the real bundle.
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            shutil.copy(STATE / backup_gate.BUNDLE, root / backup_gate.BUNDLE)
            here = root / "marble" / "city" / "assets" / "backup_gate.py"
            self.assertEqual(backup_gate.repo_root(here, clone=root / "no-clone", env={}), root)

    def test_marble_state_checkout_names_the_real_checkout(self):
        here = Path(tempfile.gettempdir()) / "marble" / "marble" / "city" / "assets" / "backup_gate.py"
        env = {backup_gate.STATE_CHECKOUT: str(STATE)}
        self.assertEqual(backup_gate.repo_root(here, clone=STATE / "no-clone", env=env), STATE)


if __name__ == "__main__":
    unittest.main()
