"""Journal priority: `journalctl --user -p err` carries only real errors
(bead home-manager-832c.11.19, AGENTS.md "Journal priority and the error budget").

Podman's journald log driver files a container's stdout at priority 6 (info)
and its stderr at priority 3 (err). A service that logs every line to stderr
therefore floods -p err. The fix per unit is a log-level setting where the app
has one, else sending the stream that carries ordinary logging to stdout. The
journald driver itself stays: Marble's survey and pass checks read
`podman logs`, which LogDriver=passthrough would break.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
QUADLETS = REPO / "openclaw.quadlets"
ENTRYPOINT = REPO / "marble" / "entrypoint.sh"


def section(name):
    text = QUADLETS.read_text()
    for chunk in text.split("\n---\n"):
        if f"# FileName={name}\n" in chunk or f"\nContainerName={name}\n" in chunk:
            return chunk
    raise AssertionError(f"no quadlet section for {name}")


def keys(chunk, key):
    return [line.split("=", 1)[1] for line in chunk.splitlines() if line.startswith(key + "=")]


class QuadletLogLevels(unittest.TestCase):
    def test_no_unit_uses_the_passthrough_log_driver(self):
        # survey.py runs `podman logs` on every container.
        self.assertNotIn("LogDriver=passthrough", QUADLETS.read_text())

    def test_garage_logs_warnings_not_its_health_check_requests(self):
        # HealthCmd /garage status logged 4 INFO lines every 5 minutes on stderr.
        env = " ".join(keys(section("garage"), "Environment"))
        self.assertIn("RUST_LOG=garage=warn", env)
        self.assertNotIn("garage=info", env)

    def test_nogon_logs_warnings_not_every_request(self):
        env = " ".join(keys(section("nogon"), "Environment"))
        self.assertIn("NOGON__APP__LOG_LEVEL=warn", env)

    def test_tailscale_ordinary_logging_goes_to_stdout(self):
        chunk = section("openclaw-tailscale")
        self.assertEqual(keys(chunk, "Entrypoint"), ["/bin/sh"])
        self.assertEqual(keys(chunk, "Exec"), ['-c "exec /usr/local/bin/containerboot 2>&1"'])

    def test_seekarr_ordinary_logging_goes_to_stdout(self):
        # seekarr has no log-level knob; the image entrypoint stays, Cmd is restated.
        chunk = section("seekarr")
        self.assertEqual(keys(chunk, "Entrypoint"), [])
        self.assertEqual(keys(chunk, "Exec"), [
            'sh -c "exec python webui_main.py --db-path /data/seekarr.db'
            ' --host 0.0.0.0 --port 8788 2>&1"'])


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
