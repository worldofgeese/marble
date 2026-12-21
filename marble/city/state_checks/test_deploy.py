#!/usr/bin/env python3
"""The vendor timer drop-in in the real stack (ADR-0015 step 4).

A state check: deploy.py's unit kinds against the real systemd user units.
podman-auto-update.service and its .timer live in /usr/lib/systemd/user; the
state repo holds only podman-auto-update.service.d/*.conf (bead
home-manager-832c.8.8.1). marble/city/tests/test_deploy.py (VendorTimerTest)
tests the same logic on a fixture copy; this check keeps that copy's premise
true for the real stack.
"""
import importlib.util
import sys
import unittest

from state_checkout import CITY, STATE

STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("deploy_vendor_timer_state", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

DROP_IN = "systemd/user/podman-auto-update.service.d/20-backup-first.conf"


class VendorTimerTest(unittest.TestCase):
    def test_the_repo_ships_the_drop_in_and_not_the_timer(self):
        self.assertTrue((STATE / DROP_IN).is_file())
        self.assertFalse((STATE / "systemd/user/podman-auto-update.timer").exists(),
                         "the timer is the host's, not the repo's")

    def test_the_vendor_unit_is_a_timer_kind(self):
        kinds = deploy.unit_kinds(["podman-auto-update.service"], quadlet_dir=STATE,
                                  unit_dir=STATE / "systemd" / "user")
        self.assertEqual(kinds, {"podman-auto-update.service": "timer"})

    def test_the_unit_map_says_a_timer_runs_it(self):
        units = deploy.unit_map(quadlet_dir=STATE, unit_dir=STATE / "systemd" / "user", stack_root=STATE)
        self.assertTrue(units["podman-auto-update.service"]["timer"])


if __name__ == "__main__":
    unittest.main()
