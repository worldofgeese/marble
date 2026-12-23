#!/usr/bin/env python3
"""The survey writes only redacted logs into the pass directory (bead
home-manager-832c.11.27). Every secret below is synthetic; nothing touches a
host or the network.
"""
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("survey_redact", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)
import _redact  # noqa: E402

# Synthetic, built at run time so no token-shaped literal sits in the repo.
R = "Zq7Xw2Lp9Vt4Nb6Hc1Md8Ke3Rf5Gy0Ja"
SECRETS = {
    "openai": "sk-proj-" + R,
    "anthropic": "sk-ant-api03-" + R,
    "nvidia": "nvapi-" + R,
    "github": "ghp_" + R + "abcd",
    "github_pat": "github_pat_11" + R,
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0." + R,
    "aws_id": "AKIA" + "Q7X2L9V4N6B1H8M3",
    "bearer": "b3" + R,
    "password": "hunter2-correct-horse",
    "url_pass": "s3cr3t-pw",
    "query": "cs_live_" + R,
    "json_key": "k9" + R,
}
LOG = "\n".join([
    f"2026-11-30T19:46:40Z ERROR auth failed key={SECRETS['openai']}",
    f"WARN using {SECRETS['anthropic']} for fallback",
    f"error: nvidia rejected {SECRETS['nvidia']}",
    f"git push failed token {SECRETS['github']}",
    f"export GH={SECRETS['github_pat']}",
    f"ERROR Authorization: Bearer {SECRETS['bearer']}",
    f"cookie session={SECRETS['jwt']} expired",
    f"aws error id {SECRETS['aws_id']} denied",
    f"POSTGRES_PASSWORD={SECRETS['password']} failed",
    f"connect failed postgres://marble:{SECRETS['url_pass']}@db:5432/x",
    f"WARN URL=https://pay.example.com/p/session?secret={SECRETS['query']}&x=1",
    f'{{"level":"error","api_key": "{SECRETS["json_key"]}"}}',
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW",
    "-----END OPENSSH PRIVATE KEY-----",
]) + "\n"
# Look-alikes that are not secrets and must survive untouched.
BENIGN = "\n".join([
    "WARN fetch https://www.goodreads.com/book/show/1-ask-sk--the-quiet-hours-of-being-another",
    "Error: You did not provide an API key. You need to provide your API key in the "
    "Authorization header, using Bearer auth",
    "ERROR token: null",
    "tokens=1234 errors=0",
    "the task-runner finished",
]) + "\n"


def tar_of(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"./{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def no_secret_in(test, text):
    for kind, value in SECRETS.items():
        test.assertNotIn(value, text, f"{kind} secret survived")
    test.assertNotIn("b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ", text, "private key survived")


class RedactTest(unittest.TestCase):
    def test_every_kind_is_masked(self):
        text, count = _redact.redact(LOG)
        no_secret_in(self, text)
        self.assertGreaterEqual(count, len(SECRETS))
        # The prefix that names the kind of key stays, for diagnosis.
        self.assertIn("nvapi-<redacted>", text)
        self.assertIn("postgres://marble:<redacted>@db", text)
        self.assertIn('"api_key": "<redacted>"', text)

    def test_benign_lines_survive(self):
        self.assertEqual(_redact.redact(BENIGN), (BENIGN, 0))

    def test_idempotent(self):
        once, _ = _redact.redact(LOG)
        self.assertEqual(_redact.redact(once), (once, 0))

    def test_json_stays_json(self):
        doc = json.dumps([{"Names": ["a"], "Command": ["--api-key", "x"],
                           "Env": {"API_KEY": SECRETS["json_key"]}}])
        text, _ = _redact.redact(doc)
        self.assertNotIn(SECRETS["json_key"], text)
        json.loads(text)

    def test_a_json_escaped_secret_is_redacted_in_the_pattern(self):
        # The capture redacts raw text, where `\u0073k-` hides the key's prefix;
        # survey.structured() decodes the record, so it redacts the message again.
        key = SECRETS["openai"]
        escaped = "\\u%04x" % ord(key[0]) + key[1:]
        line = json.dumps({"level": "error", "msg": f"rejected {key}"}).replace(key, escaped)
        raw, _ = _redact.redact(line)
        self.assertIn(escaped, raw)  # the raw redaction misses it
        self.assertNotIn(key, survey.pattern_of(raw))
        self.assertTrue(survey.is_problem(raw))

    def test_linear_on_hyphenated_runs(self):
        # blot's 27 MB log took 14 s when the field regex scanned a lazy key
        # prefix from every `-`; a capture must stay well inside the step.
        import time
        text = ("ab-" * 1000 + " ") * 30
        start = time.monotonic()
        _redact.redact(text)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_undecodable_bytes_survive(self):
        data = b"\xff\xfe ok " + f"key={SECRETS['openai']}".encode()
        clean, count = _redact.redact_bytes(data)
        self.assertTrue(clean.startswith(b"\xff\xfe ok "))
        self.assertEqual(count, 1)


class CaptureTest(unittest.TestCase):
    """capture() must never write a raw secret to the pass directory."""

    def test_capture_writes_only_redacted_logs(self):
        unit = {"PODMAN_SYSTEMD_UNIT": "x.service"}
        containers = json.dumps([{"Names": ["leaky"], "Labels": unit},
                                 {"Names": ["calm"], "Labels": unit}])
        stdout = tar_of({"containers.json": containers, "leaky.log": LOG,
                         "calm.log": BENIGN})
        proc = subprocess.CompletedProcess([], 0, stdout, b"")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(survey, "host", return_value=proc):
            logs = Path(d) / "survey" / "logs"
            found, warnings = survey.capture(logs)
            self.assertEqual([c["Names"][0] for c in found], ["leaky", "calm"])
            for path in logs.rglob("*"):
                if path.is_file():
                    no_secret_in(self, path.read_text())
            self.assertEqual((logs / "calm.log").read_text(), BENIGN)
            patterns, lines = survey.survey(logs, found)
            self.assertGreater(lines["leaky"], 0)
            no_secret_in(self, json.dumps(patterns))

    def test_capture_rejects_escaping_members(self):
        stdout = tar_of({"../escape.log": LOG})
        proc = subprocess.CompletedProcess([], 0, stdout, b"")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(survey, "host", return_value=proc):
            with self.assertRaises(tarfile.FilterError):
                survey.capture(Path(d) / "logs")
            self.assertFalse((Path(d) / "escape.log").exists())

    def test_mother_journal_is_redacted(self):
        collect = lambda: ({"host": "mother", "reached": True, "commands": []},  # noqa: E731
                           {"sshd": LOG})
        with tempfile.TemporaryDirectory() as d:
            survey.survey_mother(Path(d), collect=collect)
            no_secret_in(self, (Path(d) / survey.mother.HOST / "sshd.log").read_text())


class ScrubTest(unittest.TestCase):
    def test_scrub_in_place_prints_counts_only(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "ma-x" / "survey" / "logs" / "nogon.log"
            log.parent.mkdir(parents=True)
            log.write_text(LOG)
            log.chmod(0o640)
            (log.parent / "calm.log").write_text(BENIGN)
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                self.assertEqual(_redact.main(["--scrub", d]), 0)
            no_secret_in(self, log.read_text())
            no_secret_in(self, out.getvalue())
            self.assertEqual(log.stat().st_mode & 0o777, 0o640)
            self.assertEqual((log.parent / "calm.log").read_text(), BENIGN)
            self.assertRegex(out.getvalue(), r"^scanned 2 files, redacted \d+ values in 1 files\n$")
            self.assertEqual(_redact.scrub([d])[1:], (0, 0))


if __name__ == "__main__":
    unittest.main()
