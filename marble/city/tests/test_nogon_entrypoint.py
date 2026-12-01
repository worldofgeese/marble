#!/usr/bin/env python3
"""nogon-entrypoint.sh strips query strings and fragments from every URL nogon
logs, so visited-page secrets never reach the journal (bead
home-manager-832c.11.27.2). The fake nogon below prints lines shaped like the
real zerolog console output; every secret is synthetic.
"""
import os
import shutil
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ENTRYPOINT = REPO / "nogon-entrypoint.sh"
SECRET = "live_" + "Zq7Xw2Lp9Vt4Nb6Hc1Md8Ke3Rf5Gy0Ja"

LINES = [
    "2026-11-30T19:46:40Z | WARN   | extractor/extractor.go:322 > Failed to extract content"
    ' error="the Node field is nil" Extractor=Readability URL=https://pay.example.com/c/pay?secret=' + SECRET + "#frag",
    "2026-11-30T19:46:40Z | ERROR  | server/endpoints.go:844 > failed to create index"
    ' error="context canceled" URL="https://pay.example.com/a b?secret=' + SECRET + '"',
    "2026-11-30T19:46:41Z | INFO   | server/server.go:465 > WEB LoadTimeMS=0.1 Method=GET"
    " Status=200 URL=/api/search?q=" + SECRET,
    '2026-11-30T19:46:42Z | ERROR  | x.go:1 > fetch failed error="Get \\"https://h.example/p?token='
    + SECRET + '\\": EOF" URL=https://h.example/p#' + SECRET,
    "2026-11-30T19:46:43Z | INFO   | server/server.go:465 > WEB Method=GET Status=200 URL=/health",
]
EXPECTED = [
    "2026-11-30T19:46:40Z | WARN   | extractor/extractor.go:322 > Failed to extract content"
    ' error="the Node field is nil" Extractor=Readability URL=https://pay.example.com/c/pay?<redacted>',
    "2026-11-30T19:46:40Z | ERROR  | server/endpoints.go:844 > failed to create index"
    ' error="context canceled" URL="https://pay.example.com/a b?<redacted>"',
    "2026-11-30T19:46:41Z | INFO   | server/server.go:465 > WEB LoadTimeMS=0.1 Method=GET"
    " Status=200 URL=/api/search?<redacted>",
    '2026-11-30T19:46:42Z | ERROR  | x.go:1 > fetch failed error="Get \\"https://h.example/p?<redacted>\\": EOF"'
    " URL=https://h.example/p?<redacted>",
    "2026-11-30T19:46:43Z | INFO   | server/server.go:465 > WEB Method=GET Status=200 URL=/health",
]


@unittest.skipUnless(shutil.which("awk") and shutil.which("mkfifo"), "needs awk and mkfifo")
class NogonEntrypointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = Path(self.tmp.name) / "nogon"

    def run_entrypoint(self, body, *args, timeout=20):
        self.fake.write_text("#!/bin/sh\n" + body)
        self.fake.chmod(0o755)
        env = dict(os.environ, NOGON_BIN=str(self.fake), TMPDIR=self.tmp.name)
        return subprocess.run(
            ["sh", str(ENTRYPOINT), *args], env=env, capture_output=True, text=True, timeout=timeout
        )

    def test_query_strings_and_fragments_are_redacted(self):
        body = "".join(
            "printf '%s\\n' " + "'" + line.replace("'", "'\\''") + "'" + (" >&2" if i % 2 else "") + "\n"
            for i, line in enumerate(LINES)
        )
        proc = self.run_entrypoint(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)
        self.assertEqual(sorted(proc.stderr.splitlines()), sorted(EXPECTED))
        self.assertEqual(proc.stdout, "")

    def test_arguments_and_exit_status_pass_through(self):
        proc = self.run_entrypoint('echo "args=$*"\nexit 3\n', "listen", "--flag")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(proc.stderr.strip(), "args=listen --flag")
        self.assertEqual(os.listdir(self.tmp.name), ["nogon"], "the fifo is removed")

    def test_sigterm_reaches_nogon_for_a_clean_shutdown(self):
        self.fake.write_text(
            "#!/bin/sh\ntrap 'echo stopping URL=/x?k=" + SECRET + "; exit 0' TERM\n"
            "echo ready\nwhile :; do sleep 0.1; done\n"
        )
        self.fake.chmod(0o755)
        env = dict(os.environ, NOGON_BIN=str(self.fake), TMPDIR=self.tmp.name)
        proc = subprocess.Popen(
            ["sh", str(ENTRYPOINT)], env=env, stderr=subprocess.PIPE, text=True
        )
        self.assertEqual(proc.stderr.readline().strip(), "ready", "lines are not held back")
        proc.send_signal(signal.SIGTERM)
        rest = proc.stderr.read()
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(rest.strip(), "stopping URL=/x?<redacted>")


if __name__ == "__main__":
    unittest.main()
