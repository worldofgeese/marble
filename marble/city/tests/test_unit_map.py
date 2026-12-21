#!/usr/bin/env python3
"""The unit map the context step writes, and the classify prompt that points at it.

Pass ma-piu11 named calendar units that do not exist and wrote checks against
them (ticket home-manager-832c.5.7). The context step now writes units.json from
the same parser the deploy restarts with, and the classify prompt may name only
what that map holds. These tests pin the map's facts for this repository's own
bundle and systemd user units, and the sentences in the prompt that make the map
the contract.

The map here reads a copy of the state repo (fixtures/state/). The checks
against the real bundle and units are in marble/city/state_checks/test_unit_map.py.

The map keys off the live checkout's directory name (deploy.STACK_NAME,
`openclaw-config`), not the name of the copy it reads, so the suite runs from a
checkout or extract under any name (ticket home-manager-832c.11.14).
"""
import importlib.util
import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
REPO = Path(__file__).resolve().parent / "fixtures" / "state"  # a copy, see fixtures/state/README.md
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

# A unique module name: test_deploy.py, test_native_worktree.py and
# test_factory_packs.py also load deploy.py into the same interpreter.
spec = importlib.util.spec_from_file_location("deploy_unit_map", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
spec = importlib.util.spec_from_file_location("context_unit_map", STEPS / "context.py")
context = importlib.util.module_from_spec(spec)
spec.loader.exec_module(context)


def unit_map():
    """The map for the fixture copy of the bundle and systemd user units."""
    return deploy.unit_map(quadlet_dir=REPO, unit_dir=REPO / "systemd" / "user", stack_root=REPO)


class DeterminismTest(unittest.TestCase):
    def test_two_runs_are_byte_identical(self):
        first = json.dumps(unit_map(), indent=2, sort_keys=True)
        second = json.dumps(unit_map(), indent=2, sort_keys=True)
        self.assertEqual(first, second)

    def test_the_directory_the_step_runs_in_does_not_change_the_map(self):
        # The step runs from whatever cwd the pass was started in; only the
        # stack root selects the units.
        reference = unit_map()
        here = Path.cwd()
        try:
            for elsewhere in (str(STEPS), "/"):
                os.chdir(elsewhere)
                with self.subTest(cwd=elsewhere):
                    self.assertEqual(unit_map(), reference)
        finally:
            os.chdir(here)


class ContextStepTest(unittest.TestCase):
    """What the step writes: the map as deterministic JSON, or a failed step."""

    def test_the_step_writes_the_map_byte_identically(self):
        units = unit_map()
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(context, "PASS_DIR", Path(tmp)), \
             mock.patch.object(context.deploy, "unit_map", return_value=units):
            count = context.write_unit_map()
            written = (Path(tmp) / "units.json").read_text()
        self.assertEqual(count, len(units))
        self.assertEqual(written, json.dumps(units, indent=2, sort_keys=True) + "\n")

    def test_an_empty_checkout_fails_the_step_instead_of_writing_an_empty_map(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(context, "PASS_DIR", Path(tmp)), \
             mock.patch.object(context.deploy, "unit_map", return_value={}), \
             mock.patch("builtins.print") as printed:
            with self.assertRaises(SystemExit):
                context.write_unit_map()
            self.assertFalse((Path(tmp) / "units.json").exists())
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("The unit map is empty", result["summary"])


class ClassifyPromptTest(unittest.TestCase):
    """The classify prompt names the map and says a name outside it is not real."""

    @classmethod
    def setUpClass(cls):
        with (CITY / "formulas" / "maintenance-pass.toml").open("rb") as handle:
            formula = tomllib.load(handle)
        step = next(s for s in formula["steps"] if s["id"] == "classify")
        cls.prompt = " ".join(step["description"].split())

    def test_the_prompt_reads_the_map(self):
        self.assertIn("`units.json`: every unit", self.prompt)
        for field in ("section", "image", "AutoUpdate", "`files`", "`environment_files`",
                      "`health_cmd`", "`type`", "`timer`"):
            with self.subTest(field=field):
                self.assertIn(field, self.prompt)

    def test_a_name_outside_the_map_does_not_exist(self):
        self.assertIn("Name only units and files from it", self.prompt)
        self.assertIn("the check refuses others", self.prompt)

    def test_the_prompt_keeps_the_rules_the_map_does_not_replace(self):
        # bead 5.2: only units that read a changed file restart.
        self.assertIn("nothing cascades through `Requires=`", self.prompt)
        # bead 6.1: the class enum.
        self.assertIn("`class` is one of log-noise, docs, config, security, secret, suppression, "
                      "restart, hold, migration, deletion or factory", self.prompt)


if __name__ == "__main__":
    unittest.main()
