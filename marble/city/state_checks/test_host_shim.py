#!/usr/bin/env python3
"""The host's login shim redacts secrets the way Marble's does (ADR-0015 step 4).

A state check: host/host-shell.sh lives in the state repo, and Marble's rule is
that it logs a request the same way as marble/city/assets/host-shell.sh. The
stub PATH and log files come from marble/city/tests/test_host_shell.py.
Moved from that file.
"""
import importlib.util
import subprocess
import unittest

from state_checkout import CITY, STATE

spec = importlib.util.spec_from_file_location("city_test_host_shell", CITY / "tests" / "test_host_shell.py")
city = importlib.util.module_from_spec(spec)
spec.loader.exec_module(city)
BASH = city.BASH


class HostShim(unittest.TestCase):
    setUp = city.HostShellLogsWithoutFiltering.setUp
    tearDown = city.HostShellLogsWithoutFiltering.tearDown

    def test_the_host_shim_redacts_the_same_way(self):
        wrapper = STATE / "host" / "host-shell.sh"
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home),
               "SSH_ORIGINAL_COMMAND": "env SWAMP_API_KEY=swamp_jaQLAhVRwQgHQLMCuMgGq true"}
        result = subprocess.run([BASH, str(wrapper)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        journal = self.journal.read_text()
        self.assertIn("ssh: env SWAMP_API_KEY=<redacted> true", journal)
        self.assertNotIn("jaQLAhVRwQgHQLMCuMgGq", journal)



if __name__ == "__main__":
    unittest.main()
