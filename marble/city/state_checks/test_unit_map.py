#!/usr/bin/env python3
"""The unit map, read from the units the state repo actually ships (ADR-0015 step 4).

A state check: deploy.unit_map() (Marble's parser) against the real bundle and
systemd user units, and the facts in marble/city/tests/fixtures/units-map.json
against them. Pass ma-piu11 named calendar units that do not exist (ticket
home-manager-832c.5.7); the map is the contract the classify prompt names.
Moved from marble/city/tests/test_unit_map.py (class RealStackTest).
"""
import importlib.util
import json
import re
import sys
import unittest

from state_checkout import CITY, STATE

STEPS = CITY / "assets" / "steps"
REPO = STATE
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("deploy_unit_map_state", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

FIXTURE = json.loads((CITY / "tests" / "fixtures" / "units-map.json").read_text())


def unit_map():
    """The map for the state checkout's real bundle and systemd user units."""
    return deploy.unit_map(quadlet_dir=REPO, unit_dir=REPO / "systemd" / "user", stack_root=REPO)


class RealStackTest(unittest.TestCase):
    """The map, read from the units this repository actually ships."""

    @classmethod
    def setUpClass(cls):
        cls.units = unit_map()

    def test_the_map_holds_every_unit_and_only_these_fields(self):
        # One entry for each part of the bundle, each loose Quadlet file and each
        # systemd user unit, and nothing else. A fixed count in the fixture failed
        # every time a unit was added (bead home-manager-832c.18).
        suffixes = deploy.QUADLET_UNITS.values()
        parts = set(re.findall(r"^# FileName=(\S+?)\r?$", (REPO / "openclaw.quadlets").read_text(), flags=re.M))
        loose = {p.stem + deploy.QUADLET_UNITS[p.suffix[1:]] for p in REPO.iterdir()
                 if p.is_file() and p.suffix[1:] in deploy.QUADLET_UNITS}
        user = {p.name.removesuffix(".d") for p in (REPO / "systemd" / "user").iterdir() if "@" not in p.name}

        def defined(unit):
            return unit in user or unit in loose or any(unit == part + s for part in parts for s in suffixes)

        self.assertEqual([unit for unit in self.units if not defined(unit)], [])
        for part in sorted(parts):
            with self.subTest(part=part):
                self.assertTrue(any(part + s in self.units for s in suffixes), part)
        for unit, entry in self.units.items():
            with self.subTest(unit=unit):
                self.assertEqual(sorted(entry), FIXTURE["fields"])

    def test_the_fixtures_facts_hold(self):
        for unit, expected in FIXTURE["units"].items():
            with self.subTest(unit=unit):
                self.assertIn(unit, self.units)
                for field, value in expected.items():
                    self.assertEqual(self.units[unit][field], value, f"{unit} {field}")

    def test_an_environment_file_is_not_a_bind_mount(self):
        self.assertIn("shared.env", self.units["blot.service"]["environment_files"])
        self.assertNotIn("shared.env", self.units["blot.service"]["files"])

    def test_a_script_a_host_unit_starts_is_a_file_it_reads(self):
        self.assertEqual(self.units["db-logical-backup.service"]["files"], ["host/db-backup.py"])

    def test_every_systemd_user_unit_file_is_in_the_map(self):
        for path in sorted((REPO / "systemd" / "user").iterdir()):
            name = path.name.removesuffix(".d")
            if "@" in name:  # an instance template has no unit to act on
                continue
            if "." not in name:  # service.d/ is for every service (ticket #1105)
                continue
            with self.subTest(unit=name):
                self.assertIn(name, self.units)

    def test_the_names_ma_piu11_made_up_are_absent(self):
        for unit in FIXTURE["ma_piu11"]["named"]:
            with self.subTest(unit=unit):
                self.assertNotIn(unit, self.units)

    def test_the_units_ma_piu11_meant_are_present(self):
        for unit in FIXTURE["ma_piu11"]["meant"]:
            with self.subTest(unit=unit):
                self.assertEqual(self.units[unit]["section"], "Container")


if __name__ == "__main__":
    unittest.main()
