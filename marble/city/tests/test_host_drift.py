#!/usr/bin/env python3
"""`quadlet-drift.py --host` finds host files that differ from this checkout
(bead home-manager-832c.8.9.2). The Mother checkpoint's files were copied by
hand from home-manager, and on 2026-11-29 mother_recovery.py was patched in
place and stayed uncommitted for days. Now fleet-maintenance/ and systemd/user
are the source, and host-drift.timer reports a hand patch the next day.
Every test works on a copy under a temporary HOME; nothing reads the real one.
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
DRIFT = REPO / "quadlet-drift.py"
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("quadlet_drift", DRIFT)
drift = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drift)

CHECKPOINT = ".local/share/fleet-maintenance/checkpoint"


def check(home):
    proc = subprocess.run([sys.executable, str(DRIFT), "--host", str(home)], capture_output=True, text=True,
                          timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return proc.returncode, proc.stdout


class HostDrift(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        for _, src, dst in drift.host_pairs(str(REPO), str(self.home)):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)

    def test_an_installed_copy_of_the_checkout_has_no_drift(self):
        self.assertEqual(check(self.home), (0, "no drift\n"))

    def test_a_hand_patched_checkpoint_script_is_drift_with_the_patch_shown(self):
        path = self.home / CHECKPOINT / "mother_recovery.py"
        path.write_text(path.read_text() + 'SOURCE_ALIASES = {"homes": "homes"}\n')
        code, out = check(self.home)
        self.assertEqual(code, 1)
        self.assertIn(f"DRIFT    fleet-maintenance/mother_recovery.py ({path})", out)
        self.assertIn('+SOURCE_ALIASES = {"homes": "homes"}', out)
        self.assertTrue(out.endswith("1 host file(s) differ\n"), out)

    def test_a_missing_unit_file_is_reported(self):
        (self.home / ".config/systemd/user/mother-recovery-checkpoint.service").unlink()
        code, out = check(self.home)
        self.assertEqual(code, 1)
        self.assertIn("MISSING  systemd/user/mother-recovery-checkpoint.service", out)

    def test_a_lost_executable_bit_is_drift(self):
        path = self.home / CHECKPOINT / "checkpoint-heartbeat.sh"
        path.chmod(0o644)
        code, out = check(self.home)
        self.assertEqual(code, 1)
        self.assertIn("not executable (the checkout's copy is)", out)

    def test_swamp_model_drift_is_found(self):
        path = self.home / ".local/share/fleet-maintenance/swamp/models/command/shell/mother-checkpoint.yaml"
        path.write_text(path.read_text().replace("timeout: 10800000", "timeout: 1"))
        code, out = check(self.home)
        self.assertEqual(code, 1)
        self.assertIn("DRIFT    fleet-maintenance/swamp/models/command/shell/mother-checkpoint.yaml", out)

    def test_files_nothing_lists_and_line_endings_are_not_drift(self):
        (self.home / CHECKPOINT / "mother_recovery.py.bak-20261129").write_text("old\n")
        (self.home / CHECKPOINT / "__pycache__").mkdir()
        (self.home / CHECKPOINT / "mother_checkpoint.py").chmod(0o755)  # an extra x bit runs nothing new
        path = self.home / CHECKPOINT / "README.md"
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(check(self.home), (0, "no drift\n"))


class Coverage(unittest.TestCase):
    """The files the checkpoint actually runs are the ones the check compares."""

    def installed(self):
        return {dst for _, _, dst in drift.host_pairs(str(REPO), "/H")}

    def test_every_file_the_checkpoint_unit_and_model_name_is_checked(self):
        unit = (REPO / "systemd/user/mother-recovery-checkpoint.service").read_text()
        model = (REPO / "fleet-maintenance/swamp/models/command/shell/mother-checkpoint.yaml").read_text()
        named = re.findall(r"%h/(\.local/share/fleet-maintenance/checkpoint/\S+)", unit)
        named += re.findall(r"/var/home/worldofgeese/(\.local/share/fleet-maintenance/checkpoint/\S+\.py)", model)
        self.assertEqual(len(named), 2, named)
        for rel in named:
            self.assertIn(f"/H/{rel}", self.installed())
        # mother_checkpoint.py sends mother_recovery.py from its own folder to mother
        self.assertIn(f"/H/{CHECKPOINT}/mother_recovery.py", self.installed())

    def test_every_checkout_file_of_the_checkpoint_except_tests_is_installed(self):
        sources = {p.name for p in (REPO / "fleet-maintenance").iterdir() if p.is_file()}
        checked = {Path(dst).name for _, _, dst in drift.host_pairs(str(REPO), "/H") if CHECKPOINT in dst}
        self.assertEqual(sources - checked, {n for n in sources if n.startswith("test_")})

    def test_the_drift_unit_runs_the_pinned_check_daily_and_alerts(self):
        unit = (REPO / "systemd/user/host-drift.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 %h/.local/share/openclaw-host/current/quadlet-drift.py --host",
                      unit)
        self.assertRegex(unit, r"(?m)^OnFailure=fleet-alert@%n\.service$")
        timer = (REPO / "systemd/user/host-drift.timer").read_text()
        hour, minute = map(int, re.search(r"(?m)^OnCalendar=\*-\*-\* (\d\d):(\d\d):00 UTC$", timer).groups())
        # outside the 22:00-23:00, 00:00-00:15 and 05:15-07:00 UTC windows
        self.assertFalse(hour == 22 or (hour == 0 and minute < 15) or (5 * 60 + 15 <= hour * 60 + minute < 7 * 60))


class DefaultModeUnchanged(unittest.TestCase):
    def test_the_bundle_check_the_deploy_runs_never_reads_host_files(self):
        with tempfile.TemporaryDirectory() as d:
            bundle = Path(d) / "x.quadlets"
            bundle.write_text("# FileName=a\n[Container]\nImage=x\n")
            (Path(d) / "a.container").write_text("# FileName=a\n[Container]\nImage=x\n")
            proc = subprocess.run([sys.executable, str(DRIFT), str(bundle), d], capture_output=True, text=True,
                                  timeout=60, env={**os.environ, "HOME": "/nonexistent"})
        self.assertEqual((proc.returncode, proc.stdout), (0, "no drift\n"))


if __name__ == "__main__":
    unittest.main()
