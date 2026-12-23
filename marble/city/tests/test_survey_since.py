#!/usr/bin/env python3
"""The capture reads each container's log from the previous survey's capture
time on (E1 of the log-pattern triage, 2026-12-23): a line logged once at a
container's start no longer counts as seen on every pass, so its issue can go
silent and close (#1118, #1140, #794). Fake pass directories and a stubbed
host; nothing touches a host or the network."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("survey_since", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)

NOW = 1_798_000_000


def tar_of(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"./{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def a_pass(root, name, mtime, started=None):
    """passes/<name>/survey/patterns.json with the given mtime, and its
    capture.json when started is given."""
    survey_dir = root / name / "survey"
    survey_dir.mkdir(parents=True)
    patterns = survey_dir / "patterns.json"
    patterns.write_text("[]\n")
    os.utime(patterns, (mtime, mtime))
    if started is not None:
        (survey_dir / "capture.json").write_text(json.dumps({"started": started}))
    return survey_dir


class SinceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        patcher = mock.patch.object(survey, "PASS_DIR", self.root / "ma-cur")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def since(self):
        return survey.capture_since(self.root, now=NOW)

    def test_first_pass_reads_the_fallback(self):
        self.assertEqual(self.since(), "25h")

    def test_reads_from_the_previous_capture(self):
        a_pass(self.root, "ma-a", NOW - 7200, started=NOW - 7300)
        a_pass(self.root, "ma-b", NOW - 3600, started=NOW - 3700)
        self.assertEqual(self.since(), str(NOW - 3700))

    def test_the_current_pass_is_not_its_own_previous(self):
        # A rerun of the step reads from the pass before, not from its own capture.
        a_pass(self.root, "ma-a", NOW - 7200, started=NOW - 7300)
        a_pass(self.root, "ma-cur", NOW - 60, started=NOW - 90)
        self.assertEqual(self.since(), str(NOW - 7300))

    def test_a_pass_without_a_pattern_list_is_not_history(self):
        # It captured but died before patterns.json: its window was never
        # counted, so the next pass reads it again.
        a_pass(self.root, "ma-a", NOW - 7200, started=NOW - 7300)
        died = self.root / "ma-died" / "survey"
        died.mkdir(parents=True)
        (died / "capture.json").write_text(json.dumps({"started": NOW - 600}))
        self.assertEqual(self.since(), str(NOW - 7300))

    def test_a_pass_from_before_the_record_reads_the_fallback(self):
        a_pass(self.root, "ma-a", NOW - 3600)
        self.assertEqual(self.since(), "25h")

    def test_a_long_gap_is_capped(self):
        a_pass(self.root, "ma-a", NOW - 10 * 86400, started=NOW - 10 * 86400)
        self.assertEqual(self.since(), "72h")

    def test_a_bad_or_future_time_reads_the_fallback(self):
        survey_dir = a_pass(self.root, "ma-a", NOW - 3600, started=NOW + 600)
        self.assertEqual(self.since(), "25h")
        for bad in ('{"started": "1798000000"}', '{"started": true}', "not json", "[]"):
            (survey_dir / "capture.json").write_text(bad)
            self.assertEqual(self.since(), "25h", bad)


class CaptureTest(unittest.TestCase):
    def run_capture(self, d, since, files):
        proc = subprocess.CompletedProcess([], 0, tar_of(files), b"")
        with mock.patch.object(survey, "host", return_value=proc) as host:
            logs = Path(d) / "survey" / "logs"
            survey.capture(logs, since)
        return host.call_args.args[0], logs

    def test_the_capture_reads_since_and_records_its_time(self):
        with tempfile.TemporaryDirectory() as d:
            script, logs = self.run_capture(d, str(NOW - 3600), {
                "containers.json": "[]", "capture.time": f"{NOW}\n"})
            self.assertTrue(script.startswith(f"SINCE={NOW - 3600}\n"))
            self.assertIn('podman logs --since "$SINCE" "$n"', script)
            # The clock is read before the first log, so no line falls between two captures.
            self.assertLess(script.index("date -u +%s"), script.index("podman logs"))
            record = json.loads((logs.parent / "capture.json").read_text())
            self.assertEqual(record, {"started": NOW, "since": str(NOW - 3600)})

    def test_the_next_pass_reads_from_this_capture(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.run_capture(root / "ma-a", "25h", {"containers.json": "[]",
                                                    "capture.time": f"{NOW - 600}\n"})
            (root / "ma-a" / "survey" / "patterns.json").write_text("[]\n")
            with mock.patch.object(survey, "PASS_DIR", root / "ma-b"):
                self.assertEqual(survey.capture_since(root, now=NOW), str(NOW - 600))

    def test_no_time_in_the_capture_leaves_no_record(self):
        with tempfile.TemporaryDirectory() as d:
            _, logs = self.run_capture(d, "25h", {"containers.json": "[]"})
            self.assertFalse((logs.parent / "capture.json").exists())

    def test_a_since_that_is_not_a_time_is_refused(self):
        for bad in ("1h; rm -rf /", "$(id)", "", "2026-12-23T10:00:00Z"):
            with self.assertRaises(ValueError):
                survey.capture(Path("/nonexistent"), bad)


if __name__ == "__main__":
    unittest.main()
