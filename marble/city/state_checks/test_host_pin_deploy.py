#!/usr/bin/env python3
"""The deploy pins the commit the host units run (bead home-manager-832c.11.18,
ADR-0015 step 4).

A state check: deploy.py's host script and unit map against the real state
checkout's host/host-pin.sh and systemd user units. These tests lived in
host/tests/test_host_pin.py; they moved here so host/tests needs nothing from
marble/. host/tests/test_host_pin.py still tests host-pin.sh on its own.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from state_checkout import CITY, STATE

STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.path.insert(0, str(STEPS.parent))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("deploy_host_pin_state", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

PIN = STATE / "host" / "host-pin.sh"
# The units host/tests/test_host_pin.py (UNITS) checks run the pinned copy, and
# the file each starts.
UNITS = {
    "db-logical-backup.service": "host/db-backup.py",
    "db-restore-test.service": "host/db-backup.py",
    "marble-watchdog.service": "host/marble-watchdog.py",
    "deadman-heartbeat.service": "host/deadman-ping.py",
    "fleet-tmp-clean.service": "systemd/tmpfiles/fleet-tmp.conf",
    "garage-image-update.service": "garage/update-image.sh",
    "tincan-image-update.service": "tincan/update-image.sh",
}
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}


class DeployPinsTest(unittest.TestCase):
    def test_the_deploy_still_knows_which_unit_reads_a_changed_script(self):
        for unit, rel in UNITS.items():
            with self.subTest(unit=unit):
                self.assertIn(unit, deploy.units_reading([rel], stack_root=STATE))

    def test_every_deploy_pins_the_pulled_commit_before_it_installs(self):
        cases = {"docs": (["README.md"], []),
                 "units": (["systemd/user/marble-watchdog.service"], ["marble-watchdog.service"]),
                 "bundle": (["openclaw.quadlets"], ["radicale.service"])}
        for name, (paths, units) in cases.items():
            with self.subTest(case=name):
                lines = deploy.host_script(paths, units, stack_root=STATE).splitlines()
                pull = lines.index("git pull -q --ff-only || exit 10")
                pin = next(i for i, l in enumerate(lines) if "host/host-pin.sh" in l)
                self.assertEqual(pin, pull + 1)
                self.assertIn("git show HEAD:host/host-pin.sh", lines[pin])
                self.assertTrue(lines[pin].endswith("|| exit 14"))

    def test_a_failed_pin_fails_the_deploy(self):
        proc = subprocess.CompletedProcess([], 14, b"", b"tar: short read")
        with mock.patch.object(deploy, "host", return_value=proc):
            err = deploy.deploy(["README.md"], [])
        self.assertIn("host/host-pin.sh", err)
        self.assertIn("tar: short read", err)


class PinStepTest(unittest.TestCase):
    """deploy.PIN_STEP, run as the host runs it, with the real host-pin.sh."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup, tmp)
        self.home = Path(tmp.name)
        self.repo = self.home / "openclaw-config"
        self.root = self.home / ".local" / "share" / "openclaw-host"
        self.env = {**os.environ, **GIT_ENV, "HOME": str(self.home)}
        self.env.pop("OPENCLAW_REPO", None)
        self.env.pop("OPENCLAW_PIN_ROOT", None)
        (self.repo / "host").mkdir(parents=True)
        (self.repo / "host" / "host-pin.sh").write_bytes(PIN.read_bytes())
        self.git("init", "-q")
        (self.repo / "job.py").write_text("v1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "v1")

    def _cleanup(self, tmp):
        subprocess.run(["chmod", "-R", "u+w", tmp.name], capture_output=True)
        tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_a_dirty_checkout_does_not_change_what_the_units_run(self):
        sha = self.git("rev-parse", "HEAD")
        (self.repo / "job.py").write_text("hand edit\n")
        (self.repo / "check-logseq-sync.cjs").write_text("stray\n")
        # The deploy's own step, as the host runs it after the fast-forward.
        proc = subprocess.run(["bash", "-c", f"set -u\ncd ~/openclaw-config\n{deploy.PIN_STEP}"],
                              env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        current = self.root / "current"
        self.assertEqual(os.readlink(current), sha)
        self.assertEqual((current / "job.py").read_text(), "v1\n")
        self.assertFalse((current / "check-logseq-sync.cjs").exists())
        self.assertEqual((current / ".pinned-sha").read_text().strip(), sha)


if __name__ == "__main__":
    unittest.main()
