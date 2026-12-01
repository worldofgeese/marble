#!/usr/bin/env python3
"""Run fleet-maintenance/'s own tests (the Mother checkpoint, bead
home-manager-832c.8.9.2) in this suite, so the one gate command covers them.
They import their modules by bare name, so fleet-maintenance/ goes on sys.path.
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[3] / "fleet-maintenance"
sys.dont_write_bytecode = True


def load_tests(loader, tests, pattern):
    sys.path.insert(0, str(HERE))
    for path in sorted(HERE.glob("test_*.py")):
        tests.addTests(loader.loadTestsFromName(path.stem))
    return tests
