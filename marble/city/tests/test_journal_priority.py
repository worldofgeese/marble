"""Journal priority: `journalctl --user -p err` carries only real errors
(bead home-manager-832c.11.19, AGENTS.md "Journal priority and the error budget").

Podman's journald log driver files a container's stdout at priority 6 (info)
and its stderr at priority 3 (err). A service that logs every line to stderr
therefore floods -p err. The fix per unit is a log-level setting where the app
has one, else sending the stream that carries ordinary logging to stdout. The
journald driver itself stays: Marble's survey and pass checks read
`podman logs`, which LogDriver=passthrough would break.

The bundle's log levels are state; the state repo's tests/test_journal_priority.py
checks them. This file checks Marble's own entrypoint.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

MARBLE = Path(__file__).resolve().parents[2]
ENTRYPOINT = MARBLE / "entrypoint.sh"


class MarbleSupervisorStream(unittest.TestCase):
    def test_the_supervisor_log_reaches_stdout_not_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_ = tmp / "bin"
            bin_.mkdir()
            for tool in ("git", "dolt", "fj", "install", "timeout", "ln"):
                (bin_ / tool).write_text("#!/usr/bin/env bash\nexit 0\n")
                (bin_ / tool).chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", HOME=str(tmp))
            proc = subprocess.run(
                ["bash", str(ENTRYPOINT), "bash", "-c", "echo supervisor-log >&2"],
                env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("supervisor-log", proc.stdout)
        self.assertNotIn("supervisor-log", proc.stderr)


if __name__ == "__main__":
    unittest.main()
