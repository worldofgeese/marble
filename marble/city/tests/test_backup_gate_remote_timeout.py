#!/usr/bin/env python3
"""The backup gate's host script carries its budget to the host: killing ssh
does not stop the script there (home-manager-832c.5.8.2)."""
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("backup_gate_rt", ASSETS / "backup_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class RemoteTimeoutTest(unittest.TestCase):
    def test_the_host_script_runs_under_timeout(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"], seen["timeout"] = cmd, kw.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch.object(gate.subprocess, "run", side_effect=fake_run):
            gate._ssh_host("systemctl show x", timeout=60)
        self.assertEqual((seen["cmd"][0], seen["cmd"][-2]), ("ssh", "host"))
        self.assertIn("BatchMode=yes", seen["cmd"])
        self.assertTrue(seen["cmd"][-1].startswith("timeout --kill-after=5 50 bash -c "), seen["cmd"][2])
        self.assertEqual(seen["timeout"], 60)


if __name__ == "__main__":
    unittest.main()
