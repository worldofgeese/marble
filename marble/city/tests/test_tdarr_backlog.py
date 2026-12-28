#!/usr/bin/env python3
"""Tests for the Tdarr backlog controller (bead home-manager-zv28.11): the pure
rules in marble_core/domain/tdarr_backlog.py, and whole runs of
assets/tdarr-backlog.py with Tdarr, mother and the mailbox faked. The fakes
answer from tests/fixtures/tdarr-backlog.json, trimmed read-only answers of the
live Tdarr 3.12 server and of the gate script on mother. The tests write only
inside their temporary directories.
"""
import contextlib
import copy
import fcntl
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

from marble_core.domain import tdarr_backlog as rules  # noqa: E402

spec = importlib.util.spec_from_file_location("tdarr_backlog_script", ASSETS / "tdarr-backlog.py")
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)
real_rollout_ready = script.rollout_ready
real_rollout_limit = script.rollout.limit
real_route_matrix_ready = script.route_matrix_ready

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "tdarr-backlog.json").read_text())
CPH = ZoneInfo("Europe/Copenhagen")
NOW = datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc)  # 07:00 in Copenhagen, before the summary


def local(hour, minute=0, day=12):
    return datetime(2026, 12, day, hour, minute, tzinfo=CPH)


def census(count=8, start=0):
    """Census lines: sizes descending, so smallest-first differs from census order."""
    lines = []
    for i in range(start, start + count):
        lines.append({"path": f"tv/Show/Season 1/Show.-.S01E{i:02d}.mp4",
                      "size": 2_000_000_000 - i * 10_000_000, "mtime": 1782057163.25 + i,
                      "inode": 1000 + i, "class": "mdat_first", "reason": ""})
    lines.append({"path": "movies/Fine (2000)/Fine.mp4", "size": 5, "mtime": 1.0,
                  "inode": 1, "class": "faststart", "reason": ""})
    return [json.dumps(line) for line in lines]


def line(path, size, i=0):
    return json.dumps({"path": path, "size": size, "mtime": 1782057163.25 + i,
                       "inode": 5000 + i, "class": "mdat_first", "reason": ""})


# The deliberate messages of the v2.2 plugins (main.body.js:3-4, verify.body.js:172), with the
# display-name prefix Tdarr puts in front of every failure.
DECISION = "H264 QSV 8-bit AAC Direct Play: Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay v2.2: "
DECIDED = ". Failing the job instead of skipping it."
VERIFY = ("Verify transcode output before replacement: Tdarr_Plugin_local_Verify_Output "
          "(policy v2.2): output rejected, original left untouched: ")
DECISION_ERROR = DECISION + "moov box missing: the file is not a well-formed MP4" + DECIDED
VERIFY_ERROR = VERIFY + "output duration 1320.40 s differs from the original 1402.00 s"
INSTALL_ERROR = FIXTURE["table3"]["array"][0]["transcodeErrorReason"]


def facts(**over):
    base = rules.parse_mother(script.sections(FIXTURE["mother_gate"]))
    base.update(over)
    return base


def idle_tdarr():
    nodes = copy.deepcopy(FIXTURE["nodes"])
    for node in nodes.values():
        node["workers"] = {}
    return {"nodes": nodes, "queue": {"array": [], "totalCount": 0}, "staged": [],
            "errors": copy.deepcopy(FIXTURE["table3"]["array"]), "rows": {}}


def probe_row(video, audio, duration, pix_fmt="yuv420p", bits="8"):
    """A Tdarr file row. The live server keeps codec_name, width, height and
    bit_rate; pix_fmt and bits_per_raw_sample (None: left out, as on the live
    server) are what the plugin's copy rule also needs."""
    found = copy.deepcopy(FIXTURE["file"])
    codec, width, height, rate = video
    streams = [{"codec_type": "video", "codec_name": codec, "width": width, "height": height}]
    if pix_fmt:
        streams[0]["pix_fmt"] = pix_fmt
    if bits:
        streams[0]["bits_per_raw_sample"] = bits
    if rate:
        streams[0]["bit_rate"] = rate
    for codec, channels, rate in audio:
        streams.append({"codec_type": "audio", "codec_name": codec, "channels": channels})
        if rate:
            streams[-1]["bit_rate"] = rate
    found["ffProbeData"] = {"format": {}, "streams": streams}
    if duration:
        found["duration"] = duration
    return found


def row(path, decision, when_ms, reason=None):
    """A row of a census file: 1080p H.264 at 3.38 Mb/s, one 193 kb/s AAC track,
    74 minutes (about 2 GB, the size of the census() files)."""
    found = probe_row(video=("h264", 1920, 1040, "3382420"), audio=[("aac", 2, "193433")],
                      duration=4468)
    found.update(_id=rules.tdarr_id(path), file=rules.tdarr_id(path),
                 TranscodeDecisionMaker=decision, lastTranscodeDate=when_ms)
    if reason:
        found["transcodeErrorReason"] = reason
    return found


# ---------------------------------------------------------------- pure rules

class Census(unittest.TestCase):
    def test_keeps_only_backlog_lines_in_census_order(self):
        entries = rules.parse_census(census(3))
        self.assertEqual([e["path"].rsplit(".", 2)[-2][-6:] for e in entries],
                         ["S01E00", "S01E01", "S01E02"])
        self.assertEqual(set(entries[0]), {"path", "size", "mtime", "inode"})
        self.assertNotIn("inode", rules.parse_census(['{"class": "mdat_first", "path": "a.mp4", '
                                                      '"size": 1, "mtime": 1}'])[0])

    def test_a_bad_line_refuses_the_whole_import(self):
        for bad in ['{"class": "mdat_first", "path": "/abs.mp4", "size": 1, "mtime": 1}',
                    '{"class": "mdat_first", "path": "a/../b.mp4", "size": 1, "mtime": 1}',
                    '{"class": "mdat_first", "path": "a.mp4", "size": "1", "mtime": 1}',
                    '{"class": "mdat_first", "path": "a.mp4", "size": 1}', "not json"]:
            with self.subTest(bad=bad), self.assertRaises(rules.CensusError):
                rules.parse_census(census(2) + [bad])

    def test_duplicates_and_empty_census_refuse(self):
        with self.assertRaises(rules.CensusError):
            rules.parse_census(census(2) + census(1))
        with self.assertRaises(rules.CensusError):
            rules.parse_census(census(0))

    def test_ids_map_to_tdarr_and_the_nas(self):
        self.assertEqual(rules.tdarr_id("movies/a.mp4"), "/media/movies/a.mp4")
        self.assertEqual(rules.nas_path("movies/a.mp4"), "/volume1/video/movies/a.mp4")
        self.assertTrue(FIXTURE["file"]["_id"].startswith(rules.TDARR_ROOT))

    def test_census_recheck(self):
        entry = {"path": "a.mp4", "size": 100, "mtime": 1782057163.9, "inode": 7}
        self.assertIsNone(rules.census_check(entry, (100, 1782057163, 7)))
        self.assertIsNone(rules.census_check(entry, (100, 1782057164, 7)))
        self.assertEqual(rules.census_check(entry, (101, 1782057163, 7)), "changed")
        self.assertEqual(rules.census_check(entry, (100, 1782057170, 7)), "changed")
        self.assertEqual(rules.census_check(entry, (100, 1782057163, 8)), "changed")  # replaced
        self.assertEqual(rules.census_check(entry, None), "missing")
        del entry["inode"]  # an older census without inodes
        self.assertIsNone(rules.census_check(entry, (100, 1782057163, 8)))

    def test_a_success_counts_only_when_the_file_was_replaced(self):
        entry = {"path": "a.mp4", "size": 100, "mtime": 1782057163.9, "inode": 7}
        sent = 1797060000000
        self.assertTrue(rules.replaced(entry, (95, 1797060100, 9), sent))
        self.assertFalse(rules.replaced(entry, (100, 1782057163, 7), sent))  # untouched
        self.assertFalse(rules.replaced(entry, (95, 1790000000, 9), sent))  # before the submit
        self.assertFalse(rules.replaced(entry, None, sent))


class Window(unittest.TestCase):
    def test_quiet_hours_edges(self):
        self.assertFalse(rules.quiet(local(3, 59)))
        self.assertTrue(rules.quiet(local(4, 0)))
        self.assertTrue(rules.quiet(local(6, 29)))
        self.assertFalse(rules.quiet(local(6, 30)))

    def test_the_window_is_copenhagen_time_not_the_containers(self):
        utc = datetime(2026, 12, 12, 3, 0, tzinfo=timezone.utc)  # 04:00 CET
        self.assertTrue(rules.quiet(utc.astimezone(script.ZONE)))
        summer = datetime(2026, 7, 1, 2, 0, tzinfo=timezone.utc)  # 04:00 CEST
        self.assertTrue(rules.quiet(summer.astimezone(script.ZONE)))
        self.assertFalse(rules.quiet(datetime(2026, 7, 1, 4, 30, tzinfo=timezone.utc)
                                     .astimezone(script.ZONE)))

    def test_a_batch_must_end_before_the_quiet_hours(self):
        self.assertEqual(rules.seconds_to_quiet(local(3, 30)), 1800)
        self.assertEqual(rules.seconds_to_quiet(local(6, 30)), 21.5 * 3600)
        self.assertEqual(rules.early_gates([], local(3, 30), 5e9), [])  # 1500 s
        self.assertIn("run past", rules.early_gates([], local(3, 30), 7e9)[0])  # 2100 s
        self.assertIn("quiet hours", rules.early_gates([], local(5, 0), 1)[0])


class NodeUpdate(unittest.TestCase):
    """The tdarr-node auto-update window is in UTC: the same instants in winter
    (CET, 00:30-02:00 local) and summer (CEST, 01:30-03:00 local)."""

    def utc(self, hour, minute=0, day=12, month=12, year=2026):
        return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)

    def test_window_edges_in_utc(self):
        for month, day in ((12, 12), (7, 1)):
            with self.subTest(month=month):
                at = lambda h, m: self.utc(h, m, day, month).astimezone(CPH)  # noqa: E731
                self.assertFalse(rules.node_update(at(23, 29)))
                self.assertTrue(rules.node_update(at(23, 30)))
                self.assertTrue(rules.node_update(at(0, 0)))
                self.assertTrue(rules.node_update(at(0, 30)))
                self.assertTrue(rules.node_update(at(0, 59)))
                self.assertFalse(rules.node_update(at(1, 0)))
        self.assertEqual(self.utc(23, 30).astimezone(CPH).hour, 0)  # 00:30 CET
        self.assertEqual(self.utc(23, 30, 1, 7).astimezone(CPH).hour, 1)  # 01:30 CEST

    def test_across_a_dst_change_the_window_stays_put_in_utc(self):
        # 2027-03-28: CET -> CEST at 01:00 UTC; 2026-10-25: CEST -> CET at 01:00 UTC
        for day, month, year in ((27, 3, 2027), (28, 3, 2027), (24, 10, 2026), (25, 10, 2026)):
            with self.subTest(day=day, month=month):
                start = self.utc(23, 30, day, month, year).astimezone(CPH)
                self.assertTrue(rules.node_update(start))
                self.assertFalse(rules.node_update(start - timedelta(minutes=1)))
                self.assertTrue(rules.node_update(start + timedelta(minutes=89)))
                self.assertFalse(rules.node_update(start + timedelta(minutes=90)))
        # a run in the night of the change, local 01:00 CET = 00:00 UTC: inside
        self.assertTrue(rules.node_update(datetime(2027, 3, 28, 1, 0, tzinfo=CPH)))
        # 03:00 CEST just after the spring change = 01:00 UTC: outside; 01:59 CET inside
        self.assertFalse(rules.node_update(datetime(2027, 3, 28, 3, 0, tzinfo=CPH)))
        self.assertTrue(rules.node_update(datetime(2027, 3, 28, 1, 59, tzinfo=CPH)))
        # the autumn night: 02:30 CET (the second pass) = 01:30 UTC: outside
        self.assertFalse(rules.node_update(datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=CPH)))
        # 01:15 local on the autumn night is 23:15 UTC (CEST, the first pass)
        self.assertFalse(rules.node_update(datetime(2026, 10, 25, 1, 15, tzinfo=CPH)))

    def test_a_batch_must_end_before_23_45_utc(self):
        at = self.utc(23, 0).astimezone(CPH)  # 00:00 CET
        self.assertEqual(rules.seconds_to_node_update(at), 2700)
        self.assertEqual(rules.seconds_to_node_update(self.utc(23, 45)), 24 * 3600)
        self.assertEqual(rules.seconds_to_node_update(self.utc(0, 30)), 23.25 * 3600)
        self.assertEqual(rules.early_gates([], at, 9e9), [])  # 2700 s
        self.assertIn("run past 23:45 UTC", rules.early_gates([], at, 9.1e9)[0])
        self.assertIn("auto-update window 23:30-01:00 UTC",
                      rules.early_gates([], self.utc(23, 30).astimezone(CPH), 1)[0])
        # summer: the same UTC instant, an hour later on the local clock
        summer = self.utc(23, 0, 1, 7).astimezone(CPH)  # 01:00 CEST
        self.assertEqual(rules.seconds_to_node_update(summer), 2700)
        self.assertIn("run past 23:45 UTC", rules.early_gates([], summer, 9.1e9)[0])

    def test_both_windows_across_the_spring_change(self):
        # 2027-03-28 03:00 CEST = 01:00 UTC: outside both, quiet hours an hour away
        night = datetime(2027, 3, 28, 3, 0, tzinfo=CPH)
        self.assertEqual(rules.early_gates([], night, 1), [])
        self.assertIn("run past 04:00", rules.early_gates([], night, 13e9)[0])  # 3900 s
        # 05:00 CEST: quiet hours, not the node window
        reasons = rules.early_gates([], datetime(2027, 3, 28, 5, 0, tzinfo=CPH), 1)
        self.assertEqual(len(reasons), 1)
        self.assertIn("quiet hours", reasons[0])

    def test_a_run_in_the_window_does_not_submit(self):
        run = Run("test_import_from_stdin")
        run.setUp()
        try:
            run.main(now=self.utc(23, 40))
            self.assertEqual(run.submitted, [])
            self.assertIn("auto-update window", run.out)
            self.assertNotIn("mother", run.calls)
            self.assertEqual(run.mails, [])
        finally:
            run.doCleanups()


class Junk(unittest.TestCase):
    def test_samples(self):
        for path in ("movies/X (2000)/Sample/x.mp4", "movies/X/samples/a.mp4",
                     "movies/Drive.2011/Drive.2011.1080p-DON-Sample.mp4", "movies/Y/y.SAMPLE.mp4",
                     "movies/Y/sample.mp4", "movies/Y/sample-stalker.1979.mp4",
                     "movies/Y/Y sample.mp4", "movies/Y/y_sample_1.mp4"):
            with self.subTest(path=path):
                self.assertTrue(rules.is_sample(path))
        for path in ("movies/Samplers (2000)/Samplers.mp4", "tv/Free Samples/S01E01.mp4",
                     "movies/Z/Zsample.mp4", "movies/Z/sampled.mp4", "movies/Z/Examples.mp4",
                     "tv/Sample Show/Season 1/x.mp4"):
            with self.subTest(path=path):
                self.assertFalse(rules.is_sample(path))

    def test_extras(self):
        for path in ("tv/Mad Men/Featurettes/Season 1/Clip 1.mp4", "movies/X/extras/a.mp4",
                     "movies/X/Behind_The_Scenes/a.mp4", "movies/X/behind-the-scenes/a.mp4",
                     "movies/X/Deleted Scenes/a.mp4", "movies/X/INTERVIEWS/a.mp4",
                     "movies/X/Scenes/a.mp4", "movies/X/Shorts/a.mp4",
                     "movies/X/Trailers/a.mp4", "movies/X/Other/a.mp4"):
            with self.subTest(path=path):
                self.assertTrue(rules.is_extra(path))
        for path in ("movies/X/Trailers.mp4", "movies/Shorts (2009)/Shorts.mp4",
                     "tv/Other Show/S01E01.mp4", "movies/X/Featurette.mp4"):
            with self.subTest(path=path):
                self.assertFalse(rules.is_extra(path))

    def test_the_backlog_leaves_samples_out_and_counts_what_moves(self):
        entries = rules.parse_census(census(2) + [
            line("movies/A/Sample/a.mp4", 5_000_000, 1), line("movies/B/b-sample.mp4", 6_000_000, 2),
            line("tv/C/Featurettes/c.mp4", 50_000_000, 3), line("tv/C/S01E01.mp4", 77_100, 4),
            line("tv/C/Extras/tiny.mp4", 1_000, 5)])
        backlog, counts = rules.backlog_from_census(entries)
        self.assertEqual(counts, {"census": 7, "samples": 2, "extras": 1, "tiny": 2})
        self.assertEqual([e["path"] for e in backlog],
                         [e["path"] for e in entries if "ample" not in e["path"]])
        self.assertEqual([rules.group(e) for e in backlog], [0, 0, 1, 2, 2])


class Plugins(unittest.TestCase):
    def test_v2_classification_uses_bounded_reason_not_filename(self):
        content = DECISION + "[DP2:CONTENT:NAME_CONFLICT] /media/timeout EIO/film.mp4"
        verify = ("Verify transcode output before replacement: "
                  "Tdarr_Plugin_local_Verify_Output (policy v2.3.2): "
                  "[DP2:VERIFY:TRACK_MISSING] /media/ENOSPC/movie.mp4")
        self.assertEqual(rules.result_category(content), ("content", "NAME_CONFLICT"))
        self.assertEqual(rules.result_category(verify), ("verify", "TRACK_MISSING"))
        for reason in (content.replace("NAME_CONFLICT", "UNSUPPORTED"),
                       content.replace("DP2", "DP9"), "prefix " + content,
                       content.replace("CONTENT", "VERIFY")):
            self.assertEqual(rules.result_category(reason)[0], "unknown")
            self.assertFalse(rules.plugin_error(reason))

    def test_transport_truncation_and_literal_filenames(self):
        for prefix in (DECISION + "[DP1:CONTENT] ",
                       "Verify transcode output before replacement: "
                       "Tdarr_Plugin_local_Verify_Output (policy v2.3.2): [DP1:VERIFY] "):
            message = prefix + "folder also holds /media/timeout EIO/" + "映画" * 650
            self.assertTrue(rules.plugin_error(message[:500]))
            self.assertTrue(rules.plugin_error(message.encode()[:500].decode(errors="ignore")))
            self.assertFalse(rules.plugin_error("could not start " + message))
            self.assertFalse(rules.plugin_error(prefix.rstrip()))

    def test_tool_error_and_unknown_codes_still_stop(self):
        for msg in ("[DP1:TOOL] ENOSPC", "[DP1:UNKNOWN] x", "[DP1:VERIFY] wrong plugin"):
            self.assertFalse(rules.plugin_error(DECISION + msg + DECIDED))

    def test_the_deliberate_messages_of_our_plugins_are_decisions(self):
        for reason in (DECISION_ERROR, VERIFY_ERROR,
                       DECISION + "VocalBoost tag missing after the transcode" + DECIDED,
                       VERIFY + "audio stream 1 codec mp3, expected aac; moov is not first",
                       VERIFY + "decode at 600.0 s failed (exit 1): [h264 @ 0x5581] error "
                       "while decoding MB 23 41",
                       VERIFY + "output ffprobe exited 1: Invalid data found when processing",
                       "Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay v2.10: x" + DECIDED):
            with self.subTest(reason=reason):
                self.assertTrue(rules.plugin_error(reason))
                self.assertFalse(rules.tool_failure(reason))

    def test_a_marker_that_shows_a_tool_failure_still_pauses(self):
        for detail in ("output ffprobe could not run: spawnSync ffprobe ENOENT",
                       "decode at 600.0 s could not run: spawnSync ffmpeg ETIMEDOUT",
                       "decode at 600.0 s failed (exit null): ",
                       "decode at 10.0 s failed (exit 137): Killed",
                       "output ffprobe exited 255: Exiting normally, received signal 15.",
                       "output ffprobe JSON unreadable: Unexpected end of JSON input",
                       "original library file cannot be read now: EIO: i/o error, stat '/m'",
                       "output cannot be read for the faststart check: EXDEV: cross-device",
                       "originalLibraryFile is missing",
                       "the decode check timed out", "MFX session: Device creation failed: -3"):
            with self.subTest(detail=detail):
                self.assertTrue(rules.tool_failure(VERIFY + detail))
                self.assertFalse(rules.plugin_error(VERIFY + detail))
        for detail in ("live ffprobe audio tag check failed: Command failed: ffprobe -v error",
                       "faststart check could not read the file: EACCES: permission denied",
                       "scan metadata missing (ffProbeData.streams absent or empty); ffprobe "
                       "failed or the file is unreadable",
                       "ENOSPC: no space left on device, write", "EROFS: read-only file system",
                       "EBUSY: resource busy or locked"):
            with self.subTest(detail=detail):
                self.assertFalse(rules.plugin_error(DECISION + detail + DECIDED))

    def test_anything_without_the_exact_marker_is_not_a_decision(self):
        live = {r["transcodeErrorReason"] for r in FIXTURE["table3"]["array"]}
        self.assertEqual(len(live), 1)
        for reason in sorted(live) + [
                "H264 QSV 8-bit AAC Direct Play: Cannot find module 'import-fresh'",
                "H264 QSV 8-bit AAC Direct Play: the moov box is missing",  # display name only
                "Verify_Output: duration differs", "the verifier rejected the output",
                DECISION + "moov box missing",  # cut short: no fixed ending
                VERIFY.replace("untouched", "in place") + "x",
                "Tdarr_Plugin_local_Verify_Output (policy v2.2): output rejected, original "
                "left untouched: ",  # no reason
                "Verify transcode output before replacement: ffprobe found no streams",
                "H264 QSV 8-bit AAC Direct Play: Worker died", "ffmpeg exited with code 137",
                "Transcode error", "", None, 42]:
            with self.subTest(reason=reason):
                self.assertFalse(rules.plugin_error(reason))

    def test_classify(self):
        sent = 1797060000000
        for reason, kind in ((DECISION_ERROR, "plugin-error"), (VERIFY_ERROR, "plugin-error"),
                             (VERIFY + "decode at 1.0 s could not run: spawnSync ffmpeg EIO",
                              "error"), (INSTALL_ERROR, "error")):
            with self.subTest(reason=reason):
                found = row("a", "Transcode error", sent + 1, reason)
                self.assertEqual(rules.classify(found, sent), (kind, reason))


class Clock(unittest.TestCase):
    def test_time_to_the_quiet_hours_counts_real_seconds_across_a_clock_change(self):
        self.assertEqual(rules.seconds_to_quiet(local(1)), 3 * 3600)
        spring = datetime(2027, 3, 28, 1, 0, tzinfo=CPH)  # 02:00 jumps to 03:00
        self.assertEqual(rules.seconds_to_quiet(spring), 2 * 3600)
        autumn = datetime(2026, 10, 25, 1, 0, tzinfo=CPH)  # 03:00 goes back to 02:00
        self.assertEqual(rules.seconds_to_quiet(autumn), 4 * 3600)
        self.assertEqual(rules.seconds_to_quiet(local(23)), 5 * 3600)
        self.assertEqual(rules.seconds_to_quiet(local(6, 30)), 21.5 * 3600)


class Busy(unittest.TestCase):
    def test_live_fixture_with_working_nodes_is_busy(self):
        tdarr = idle_tdarr()
        tdarr["nodes"] = FIXTURE["nodes"]
        self.assertEqual(rules.tdarr_busy(tdarr, "LovingKypris"), ["2 Tdarr workers busy"])

    def test_idle_tdarr_is_free(self):
        self.assertEqual(rules.tdarr_busy(idle_tdarr(), "LovingKypris"), [])

    def test_queue_staged_and_missing_node(self):
        tdarr = idle_tdarr()
        tdarr["queue"] = {"array": [{}], "totalCount": 3}
        tdarr["staged"] = [{"_id": "x"}]
        self.assertEqual(rules.tdarr_busy(tdarr, "LovingKypris"),
                         ["3 files in the Tdarr queue", "1 file staged in Tdarr"])
        self.assertIn("not connected", rules.tdarr_busy(idle_tdarr(), "Other")[-1])

    def test_a_paused_node_or_one_without_transcode_workers_takes_no_batch(self):
        tdarr = idle_tdarr()
        tdarr["nodes"]["3XH8uXT"]["nodePaused"] = True
        self.assertEqual(rules.tdarr_busy(tdarr, "LovingKypris"),
                         ["Tdarr node LovingKypris is paused"])
        tdarr = idle_tdarr()
        tdarr["nodes"]["3XH8uXT"]["workerLimits"].update(transcodecpu=0, transcodegpu=0)
        self.assertEqual(rules.tdarr_busy(tdarr, "LovingKypris"),
                         ["Tdarr node LovingKypris has no transcode workers"])
        tdarr["nodes"]["3XH8uXT"]["workerLimits"]["transcodegpu"] = 1
        self.assertEqual(rules.tdarr_busy(tdarr, "LovingKypris"), [])


class Mother(unittest.TestCase):
    def test_parses_the_live_gate_output(self):
        found = facts()
        self.assertEqual(found["load5"], 3.0)
        self.assertEqual(found["free_bytes"], 7287563264 * 1024)
        self.assertEqual(found["cache_bytes"], 107277676 * 1024)
        self.assertEqual(found["snapshots"], "off")
        self.assertEqual(found["playing"], 0)
        self.assertEqual(rules.nas_gates(found), [])

    def gate(self, old, new):
        return rules.parse_mother(script.sections(FIXTURE["mother_gate"].replace(old, new)))

    def test_playback_present_and_absent(self):
        open_file = "@@media\n/data/tvshows/Show/S01E01.mp4\n/data/movies/X/X.mp4\n@@end"
        self.assertEqual(self.gate("@@media\n@@end", open_file)["playing"], 2)
        self.assertIn("Jellyfin has 2", rules.nas_gates(self.gate("@@media\n@@end", open_file))[0])
        self.assertEqual(self.gate("true 30932\n", "false 0\n")["playing"], 0)
        self.assertIsNone(self.gate("true 30932\n", "error\n")["playing"])
        self.assertIsNone(self.gate("@@end", "")["playing"])  # cut short

    def test_playback_unknown_when_the_fd_lists_were_not_read(self):
        # sudo refused, or Jellyfin's own fd list unreadable, or ps failed (no pid read)
        for fdok in ("0 0", "3 0", "", "x"):
            with self.subTest(fdok=fdok):
                self.assertIsNone(self.gate("@@fdok\n1 1 1", f"@@fdok\n{fdok}")["playing"])
        self.assertIsNone(self.gate("@@fdok\n1 1 1\n", "")["playing"])
        self.assertEqual(self.gate("@@fdok\n1 1 1", "@@fdok\n3 1 3")["playing"], 0)
        self.assertIsNone(self.gate("@@fdok\n1 1 1", "@@fdok\n2 1 3")["playing"])  # one unread
        self.assertIsNone(self.gate("@@fdok\n1 1 1", "@@fdok\n1 1")["playing"])  # old format

    def test_without_sudo_nothing_sudo_read_counts(self):
        found = self.gate("@@jellyfin", "@@nosudo\n@@jellyfin")
        self.assertFalse(found["sudo"])
        self.assertEqual([found[k] for k in ("cache_bytes", "snapshots", "playing", "recycle")],
                         [None] * 4)
        self.assertEqual(rules.nas_gates(found)[0], "sudo -n does not work on mother")
        self.assertTrue(facts()["sudo"])

    def test_recycle(self):
        self.assertEqual(facts()["recycle"], {"bytes": 4096})
        self.assertEqual(self.gate("4\t/volume1/video/#recycle", "none")["recycle"],
                         {"bytes": None})
        self.assertIsNone(self.gate("4\t/volume1/video/#recycle\n", "")["recycle"])
        self.assertIn("cannot read", rules.nas_gates(facts(recycle=None))[0])
        grew = rules.recycle_grew
        self.assertIsNone(grew(None, {"bytes": 10**9}))  # no baseline yet
        self.assertIsNone(grew({"bytes": None}, {"bytes": None}))  # still no folder
        self.assertIsNone(grew({"bytes": 4096}, {"bytes": 4096}))
        self.assertIsNone(grew({"bytes": 8192}, {"bytes": 4096}))  # emptied
        self.assertIn("grew from", grew({"bytes": 4096}, {"bytes": 2_000_000_000}))
        self.assertIn("appeared", grew({"bytes": None}, {"bytes": 4096}))
        self.assertIsNone(self.gate("/data/movies\n/data/tvshows\n", "")["playing"])  # no mounts

    def test_snapshots(self):
        self.assertEqual(self.gate("[disabled]", "[enabled]")["snapshots"], "on")
        self.assertEqual(self.gate("has 0 snapshots", "has 2 snapshots")["snapshots"], "on")
        self.assertEqual(self.gate("            State: [disabled]", "none")["snapshots"], "off")
        self.assertIsNone(self.gate("There has 0 snapshots of share [video]", "")["snapshots"])
        self.assertIn("takes snapshots", rules.nas_gates(facts(snapshots="on"))[0])

    def test_thresholds(self):
        self.assertEqual(rules.nas_gates(facts(load5=4.0)), [])
        self.assertIn("load 4.01", rules.nas_gates(facts(load5=4.01))[0])
        self.assertEqual(rules.nas_gates(facts(free_bytes=1_500_000_000_000)), [])
        self.assertIn("below 1.5 TB", rules.nas_gates(facts(free_bytes=1_499_999_999_999))[0])
        self.assertEqual(rules.nas_gates(facts(cache_bytes=150_000_000_000)), [])
        self.assertIn("above 150 GB", rules.nas_gates(facts(cache_bytes=150_000_000_001))[0])

    def test_unknown_blocks(self):
        for key in ("load5", "free_bytes", "cache_bytes", "snapshots", "playing"):
            with self.subTest(key=key):
                self.assertIn("cannot", rules.nas_gates(facts(**{key: None}))[0])
        self.assertEqual(rules.nas_gates(None), ["cannot read the NAS"])


class Batches(unittest.TestCase):
    def test_rollout_requires_verified_tiers(self):
        from marble_core.domain import tdarr_rollout as rollout
        state = {}
        self.assertEqual(rollout.limit(state), 1)
        self.assertFalse(rollout.record_clean_batch(state, ["verified"]))
        for tier, next_tier in ((1, 5), (5, 10), (10, 25), (25, 25)):
            self.assertEqual(rollout.limit(state), tier)
            self.assertTrue(rollout.record_clean_batch(state, ["verified"] * tier, True))
            self.assertEqual(rollout.limit(state), next_tier)

    def test_measure_with_the_smallest_files_of_300_mb_then_extras_and_tiny_files_last(self):
        sizes = [("tv/A/S01E01.mp4", 2_000_000_000), ("tv/A/S01E02.mp4", 400_000_000),
                 ("tv/A/Featurettes/Making Of.mp4", 350_000_000),
                 ("tv/A/S01E03.mp4", 299_999_999), ("tv/A/S01E04.mp4", 500_000),
                 ("tv/A/S01E05.mp4", 300_000_000), ("tv/A/Extras/Gag Reel.mp4", 20_000_000),
                 ("tv/A/S01E06.mp4", 900_000_000)]
        entries = rules.parse_census([line(p, n, i) for i, (p, n) in enumerate(sizes)])
        names = lambda picked: [e["path"].split("/")[-1] for e in picked]  # noqa: E731
        self.assertEqual(names(rules.pick(entries, {}, 25)),
                         ["S01E05.mp4", "S01E02.mp4", "S01E06.mp4", "S01E01.mp4",  # measure
                          "S01E03.mp4", "Making Of.mp4", "Gag Reel.mp4", "S01E04.mp4"])
        files = {f"x{i}": {"status": "ok", "batch": 1} for i in range(50)}  # measured
        self.assertEqual(names(rules.pick(entries, files, 25)),
                         ["S01E01.mp4", "S01E02.mp4", "S01E03.mp4", "S01E05.mp4", "S01E06.mp4",
                          "Making Of.mp4", "Gag Reel.mp4", "S01E04.mp4"])
        self.assertEqual(names(rules.pick(entries, {}, 2)), ["S01E05.mp4", "S01E02.mp4"])

    def test_smallest_first_for_the_first_50_then_census_order(self):
        entries = rules.parse_census(census(60))
        first = rules.pick(entries, {}, 5)
        self.assertEqual([e["path"] for e in first],
                         [e["path"] for e in sorted(entries, key=lambda e: e["size"])[:5]])
        files = {e["path"]: {"status": "ok", "batch": 1} for e in first}
        files.update({e["path"]: {"status": "ok", "batch": 2}
                      for e in sorted(entries, key=lambda e: e["size"])[5:48]})
        mixed = rules.pick(entries, files, 5)  # 48 submitted: 2 more small, then census order
        pending = [e for e in entries if e["path"] not in files]
        smallest = sorted(pending, key=lambda e: e["size"])[:2]
        self.assertEqual(mixed[:2], smallest)
        self.assertEqual(mixed[2:], [e for e in pending if e not in smallest][:3])
        files.update({e["path"]: {"status": "ok", "batch": 3} for e in mixed[:2]})
        self.assertEqual(rules.pick(entries, files, 3),
                         [e for e in entries if e["path"] not in files][:3])

    def test_skipped_files_are_not_picked_and_do_not_count_as_submitted(self):
        entries = rules.parse_census(census(6))
        files = {entries[-1]["path"]: {"status": "changed", "batch": None}}
        self.assertNotIn(entries[-1], rules.pick(entries, files, 10))

    def test_classify_tdarr_rows(self):
        sent = 1_797_060_000_000
        self.assertEqual(rules.classify(FIXTURE["file"], sent), ("pending", ""))  # old row
        self.assertEqual(rules.classify(row("a", "Queued", sent + 1), sent)[0], "pending")
        self.assertEqual(rules.classify(row("a", "Transcode success", sent + 1), sent)[0], "ok")
        self.assertEqual(rules.classify(row("a", "Not required", sent + 1), sent)[0],
                         "not-required")
        self.assertEqual(rules.classify(row("a", "Transcode error", sent + 1, VERIFY_ERROR),
                                        sent)[0], "plugin-error")
        self.assertEqual(rules.classify(row("a", "Transcode error", sent + 1,
                                            "Verify_Output: duration differs"), sent)[0],
                         "error")
        live = FIXTURE["table3"]["array"][0]
        self.assertEqual(rules.classify(live, live["lastTranscodeDate"]),
                         ("error", live["transcodeErrorReason"]))
        self.assertEqual(rules.classify(None, sent)[0], "gone")
        # Not required without a new date: done once the file was seen Queued
        self.assertEqual(rules.classify(row("a", "Not required", sent - 10**9), sent)[0],
                         "pending")
        self.assertEqual(rules.classify(row("a", "Not required", sent - 10**9), sent, True)[0],
                         "not-required")
        self.assertEqual(rules.classify(row("a", "Queued", sent + 1), sent, True)[0], "pending")
        self.assertEqual(rules.classify(row("a", "Transcode success", "soon"), sent)[0],
                         "pending")  # a date that is not a number
        self.assertEqual(rules.classify(row("a", "Transcode success", str(sent + 1)), sent)[0],
                         "ok")
        # a clock difference up to the slack still counts
        self.assertEqual(rules.classify(row("a", "Transcode success", sent - 60_000), sent)[0],
                         "ok")

    def test_size_bounds_follow_the_expected_work(self):
        # A live backlog row: 1080p h264 at 3.38 Mb/s and one 193 kb/s AAC track, 6787 s.
        sd = probe_row(video=("h264", 1920, 1040, "3382420"), audio=[("aac", 2, "193433")],
                       duration=6787)
        size = 2_899_543_757
        work = rules.expected_work(sd, size)
        self.assertEqual(work["kind"], "audio")
        # copy (1.0) and a 192k re-encode (~1.0) both fit; a cut-off file does not
        self.assertTrue(rules.size_ok(size, size, work))
        self.assertTrue(rules.size_ok(size, int(size * 0.96), work))
        self.assertFalse(rules.size_ok(size, int(size * 0.90), work))
        self.assertFalse(rules.size_ok(size, int(size * 1.10), work))
        # an SD episode with two tracks: dropping one stereo track to 192k is legitimate
        two = probe_row(video=("h264", 720, 404, "386729"),
                        audio=[("aac", 2, "640000"), ("aac", 2, "640000")], duration=1300)
        work = rules.expected_work(two, 270_000_000)
        self.assertLess(work["min"], 0.5)
        self.assertTrue(rules.size_ok(270_000_000, int(270_000_000 * work["min"]) + 1, work))
        self.assertFalse(rules.size_ok(270_000_000, int(270_000_000 * work["min"]) - 1, work))
        # a video transcode only flags gross truncation or blow-up
        hevc = probe_row(video=("hevc", 3840, 2160, None), audio=[("eac3", 6, None)],
                         duration=6000)
        work = rules.expected_work(hevc, 10_000_000_000)
        self.assertEqual((work["kind"], work["min"], work["max"]), ("video", 0.1, 2.0))
        self.assertTrue(rules.size_ok(10**10, 4 * 10**9, work))
        self.assertFalse(rules.size_ok(10**10, 9 * 10**8, work))
        self.assertEqual(rules.expected_work(probe_row(video=("h264", 3840, 2160, "1"),
                                                       audio=[], duration=1), 10)["kind"],
                         "video")
        # rates or duration unknown: wide bounds; no streams at all: unknown
        work = rules.expected_work(probe_row(video=("h264", 1280, 720, None),
                                             audio=[("aac", 2, None)], duration=None), 100)
        self.assertEqual((work["kind"], work["min"], work["max"]), ("unknown", 0.5, 2.0))
        work = rules.expected_work(probe_row(video=("h264", 1280, 720, "1"),
                                             audio=[("aac", 2, None)], duration=60), 100)
        self.assertEqual((work["kind"], work["min"], work["max"]), ("unknown", 0.5, 2.0))
        self.assertEqual(rules.expected_work(FIXTURE["file"], 100)["kind"], "unknown")
        self.assertEqual(rules.expected_work(None, 100)["kind"], "unknown")
        self.assertFalse(rules.size_ok(0, 0, rules.expected_work(None, 100)))

    def test_verifier_thresholds(self):
        self.assertIsNone(rules.verify_breach(["ok"] * 49 + ["plugin-error"]))
        self.assertIsNone(rules.verify_breach(["ok"] * 38 + ["plugin-error", "ok"] * 2))  # 5%
        mixed = (["plugin-error"] + ["ok"] * 15) * 3 + ["ok", "ok"]  # 3 in 50 = 6%
        self.assertIn("3 plugin failures in the last 50", rules.verify_breach(mixed))
        self.assertIn("in a row", rules.verify_breach(["ok"] * 47 + ["plugin-error"] * 3))
        self.assertIsNone(rules.verify_breach(["ok"] * 4 + ["plugin-error"]))
        old = ["plugin-error"] * 2 + ["ok"] * 50  # out of the window
        self.assertIsNone(rules.verify_breach(old))

    def test_new_errors_outside_the_batch(self):
        rows = FIXTURE["table3"]["array"]
        seen = rows[1]["lastTranscodeDate"]
        state = rules.fresh_state()
        self.assertEqual(rules.new_errors(rows, seen, state), rows[:1])
        path = rows[0]["_id"][len(rules.TDARR_ROOT):]
        # the open batch's files are left to the batch check
        state["batches"] = [{"n": 1, "files": [path], "outcomes": {}, "closed": None}]
        self.assertEqual(rules.new_errors(rows, seen, state), [])
        # a closed batch file: only rows newer than its recorded outcome count
        state["batches"][0]["closed"] = NOW.isoformat()
        state["files"][path] = {"status": "ok", "batch": 1,
                                "row_ms": rows[0]["lastTranscodeDate"]}
        self.assertEqual(rules.new_errors(rows, seen, state), [])
        state["files"][path]["row_ms"] = rows[0]["lastTranscodeDate"] - 1
        self.assertEqual(rules.new_errors(rows, seen, state), rows[:1])
        state["files"][path] = {"status": "ok", "batch": 1}  # submitted, no outcome row
        self.assertEqual(rules.new_errors(rows, seen, state), rows[:1])
        self.assertEqual(rules.newest(rows), rows[0]["lastTranscodeDate"])


class PauseAndState(unittest.TestCase):
    def test_pause_mails_once_and_resume_clears(self):
        state = rules.fresh_state()
        state["streak"] = 40
        note = rules.pause(state, "first", NOW)
        self.assertEqual(note["key"], rules.pause_mail_key("first", NOW.date().isoformat()))
        self.assertTrue(note["key"].startswith("tdarr-backlog-pause-2026-12-12-"))
        self.assertNotEqual(rules.pause_mail_key("first", "2026-12-12"),
                            rules.pause_mail_key("other", "2026-12-12"))
        self.assertNotEqual(rules.pause_mail_key("first", "2026-12-12"),
                            rules.pause_mail_key("first", "2026-12-13"))
        self.assertIsNone(rules.pause(state, "second", NOW + timedelta(minutes=15)))
        self.assertEqual(state["paused"]["also"], ["second"])
        self.assertTrue(rules.resume(state, NOW))
        self.assertIsNone(state["paused"])
        self.assertEqual(state["streak"], 0)
        self.assertFalse(rules.resume(state, NOW))
        self.assertIsNone(rules.pause(state, "by hand", NOW, by="hand"))  # no mail

    def test_the_plugin_copy_rule(self):
        def video(**over):
            stream = {"codec_type": "video", "codec_name": "h264", "width": 1920,
                      "bit_rate": "3382420", "pix_fmt": "yuv420p", "bits_per_raw_sample": "8"}
            stream.update(over)
            return {k: v for k, v in stream.items() if v is not None}
        self.assertIs(rules.plugin_copies_video(video()), True)
        self.assertIs(rules.plugin_copies_video(video(bit_rate="10000000")), True)
        for over in ({"codec_name": "hevc"}, {"bits_per_raw_sample": "10"},
                     {"pix_fmt": "yuv420p10le"}, {"pix_fmt": "yuv444p"}, {"width": 1921},
                     {"bit_rate": "10000001"}):
            with self.subTest(no=over):
                self.assertIs(rules.plugin_copies_video(video(**over)), False)
        for gone in ("codec_name", "bits_per_raw_sample", "pix_fmt", "width", "bit_rate"):
            with self.subTest(unknown=gone):
                self.assertIsNone(rules.plugin_copies_video(video(**{gone: None})))
        # a known no decides it, whatever else is unknown
        self.assertIs(rules.plugin_copies_video(video(codec_name="hevc", pix_fmt=None)), False)
        self.assertIs(rules.plugin_copies_video(video(width=3840, bit_rate=None)), False)
        # the row as the live server keeps it: no pix_fmt, no bits_per_raw_sample
        live = probe_row(video=("h264", 1920, 1040, "3382420"), audio=[("aac", 2, "193433")],
                         duration=6787, pix_fmt=None, bits=None)
        self.assertEqual(rules.expected_work(live, 2_899_543_757),
                         {"kind": "unknown", "min": 0.5, "max": 2.0})
        # the plugin judges the first video stream that is no cover picture
        cover = probe_row(video=("h264", 1920, 1040, "3382420"), audio=[("aac", 2, "193433")],
                          duration=6787)
        cover["ffProbeData"]["streams"].insert(0, {"codec_type": "video", "codec_name": "mjpeg",
                                                   "width": 600})
        self.assertEqual(rules.expected_work(cover, 2_899_543_757)["kind"], "audio")
        self.assertEqual(rules.PLUGIN_MAX_BITRATE_KBPS, 10_000)

    def test_check_state_rejects_wrong_shapes(self):
        rules.check_state(rules.fresh_state())
        batch = {"n": 1, "submitted": NOW.isoformat(), "submitted_ms": 1, "files": [],
                 "outcomes": {}}
        rules.check_state(dict(rules.fresh_state(), batches=[batch]))
        good = {"status": "ok", "batch": 1, "at": NOW.isoformat(),
                "work": {"kind": "audio", "min": 0.9, "max": 1.1}}
        rules.check_state(dict(rules.fresh_state(), files={"a": good}, next_batch=3,
                               returned={"b": {"at": NOW.isoformat()}},
                               batches=[dict(batch, seen_queued=["a"], held=NOW.isoformat(),
                                             submit_error="timed out", bytes=5,
                                             recycle={"bytes": 4},
                                             before={"a": {"decision": "Not required",
                                                           "ms": 1}})]))
        for broken in ([], {"version": 1}, dict(rules.fresh_state(), version=3),
                       dict(rules.fresh_state(), batches=[{"files": []}]),
                       dict(rules.fresh_state(), batches=[dict(batch, submitted_ms=None)]),
                       dict(rules.fresh_state(), batches=[dict(batch, submitted="soon")]),
                       dict(rules.fresh_state(), files={"a": {"batch": 1}}),
                       dict(rules.fresh_state(), outbox=[{"subject": "x"}]),
                       dict(rules.fresh_state(), paused={"since": "x"}),
                       dict(rules.fresh_state(), paused="yes"),
                       dict(rules.fresh_state(), errors_seen_ms="soon"),
                       dict(rules.fresh_state(), errors_seen_ms=True),
                       dict(rules.fresh_state(), summary_date=5),
                       dict(rules.fresh_state(), last_submit=[]),
                       dict(rules.fresh_state(), last_run="x"),
                       dict(rules.fresh_state(), history=[1]),
                       dict(rules.fresh_state(), recycle={"bytes": "4"}),
                       dict(rules.fresh_state(), files={"a": dict(good, batch="1")}),
                       dict(rules.fresh_state(), files={"a": dict(good, row_ms="x")}),
                       dict(rules.fresh_state(), files={"a": dict(good, work={"min": 1})}),
                       dict(rules.fresh_state(), files={"a": dict(good, work=[0.9, 1.1])}),
                       dict(rules.fresh_state(), files={"a": {"status": "ok", "batch": 1}}),
                       dict(rules.fresh_state(), files={"a": dict(good, at="soon")}),
                       dict(rules.fresh_state(), next_batch=True),
                       dict(rules.fresh_state(), resumes=[{}]),
                       dict(rules.fresh_state(), resumes=["x"]),
                       dict(rules.fresh_state(), resumes=[{"at": "soon"}]),
                       dict(rules.fresh_state(), returned=[]),
                       dict(rules.fresh_state(), batches=[dict(batch, seen_queued="a")]),
                       dict(rules.fresh_state(), batches=[dict(batch, seen_queued=[1])]),
                       dict(rules.fresh_state(), batches=[dict(batch, held=5)]),
                       dict(rules.fresh_state(), batches=[dict(batch, submit_error=["x"])]),
                       dict(rules.fresh_state(), batches=[dict(batch, bytes="5")]),
                       dict(rules.fresh_state(), batches=[dict(batch, recycle={"bytes": "4"})]),
                       dict(rules.fresh_state(), batches=[dict(batch, recycle=4)]),
                       dict(rules.fresh_state(), batches=[dict(batch, before={"a": {}})]),
                       dict(rules.fresh_state(), batches=[dict(batch, abandoned="yes")]),
                       dict(rules.fresh_state(), batches=[dict(batch, verified="yes")]),
                       dict(rules.fresh_state(), batches=[dict(batch, outcomes={"a": 1})]),
                       dict(rules.fresh_state(), batches=[dict(batch, files=[1])]),
                       dict(rules.fresh_state(), batches=[dict(batch, closed=5)])):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                rules.check_state(broken)


# ---------------------------------------------------------------- whole runs

class Run(unittest.TestCase):
    """One controller: a temporary state dir, and fakes for Tdarr, mother and gc."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="tdarr-backlog-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.lines = census(8)
        self.entries = rules.parse_census(self.lines)
        self.size = {e["path"]: e["size"] for e in self.entries}
        self.tdarr = idle_tdarr()
        self.rows = {e["path"]: row(e["path"], "Transcode success", 1782057175068)
                     for e in self.entries}
        self.nas = {e["path"]: (e["size"], int(e["mtime"]), e["inode"]) for e in self.entries}
        self.mother = facts()
        self.submitted, self.mails, self.calls = [], [], []
        self.history = []
        record = patch("marble_core.adapters.gc_mail.GcMailNotifier.record",
                       side_effect=lambda n: self.history.append({"subject": n.subject,
                                                                 "text": n.body, "key": n.dedup}))
        record.start()
        self.addCleanup(record.stop)
        self.mail_fails = False
        for name, fake in (("STATE_DIR", self.dir),
                           ("fetch_tdarr", self.fake_tdarr), ("file_rows", self.fake_rows),
                           ("stat_files", self.fake_stat), ("mother_facts", self.fake_mother),
                           ("admitted_paths", lambda: {rules.nas_path(e["path"]) for e in self.entries}),
                           ("read_admissions", self.fake_admissions),
                           ("rollout_ready", lambda state, now: True),
                           ("route_matrix_ready", lambda state: True),
                           ("batch_route_matches", lambda state, admission: True),
                           ("submit", self.fake_submit), ("run", self.fake_run)):
            patcher = patch.object(script, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(script.rollout, "limit", return_value=5)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.main(["--import-census", str(self.write_census())])

    def write_census(self):
        path = self.dir / f"census-{len(list(self.dir.glob('census-*')))}.jsonl"
        path.write_text("\n".join(self.lines) + "\n")
        return path

    # fakes
    def fake_tdarr(self, paths):
        self.calls.append("tdarr")
        if self.tdarr is None:
            raise script.TransientRead("/api/v2/get-nodes: connection refused")
        return dict(copy.deepcopy(self.tdarr), rows=self.fake_rows(paths))

    def fake_rows(self, paths):
        return {p: copy.deepcopy(self.rows.get(p)) for p in paths}

    def fake_stat(self, paths):
        self.calls.append("stat")
        return {p: self.nas.get(p) for p in paths}

    def fake_admissions(self, paths):
        entries = {e["path"]: e for e in self.entries}
        result = {}
        for p in paths:
            e = entries[p]
            size, mtime, inode = self.nas.get(p) or (e["size"], int(e["mtime"]), e["inode"])
            result[p] = {"fingerprint": {"device": 1, "inode": inode, "bytes": size,
                "mtime_ns": mtime * 1000000000, "ctime_ns": mtime * 1000000000, "sha256": "a" * 64},
                "policy": "b" * 64, "receipt_sha256": "c" * 64,
                "manifest_sha256": "d" * 64, "route": "cpu"}
        return result

    def fake_mother(self):
        self.calls.append("mother")
        return dict(self.mother)

    def fake_submit(self, paths):
        self.submitted.append(list(paths))
        for p in paths:
            self.rows[p]["TranscodeDecisionMaker"] = "Queued"

    def fake_run(self, *args, timeout=None):
        if self.mail_fails:
            raise subprocess.CalledProcessError(1, args, stderr="gc: mail store busy")
        self.mails.append({"subject": args[5], "text": args[7], "key": args[9]})
        return '{"ok": true}\n'

    # helpers
    def main(self, argv=(), now=NOW):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(list(argv), now=now)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def state(self):
        return json.loads((self.dir / "state.json").read_text())

    def finish(self, paths, now, decision="Transcode success", reason=None, size=None):
        for p in paths:
            self.rows[p] = row(p, decision, int(now.timestamp() * 1000), reason)
            if size is not None:  # Tdarr replaced the file: new size, time and inode
                self.nas[p] = (int(self.size[p] * size), int(now.timestamp()), 9000)

    # tests
    def test_retry_is_single_generation_and_preserves_failure(self):
        path = self.entries[0]["path"]
        state = self.state()
        state["paused"] = {"reason": "test hold", "since": NOW.isoformat()}
        state["files"][path] = {"status": "needs-attention", "reason": "original failure",
                                "at": NOW.isoformat()}
        script.save_state(state)
        fp = self.fake_admissions([path])[path]["fingerprint"]
        with patch.object(script, "fingerprint_file", return_value=fp):
            self.assertEqual(self.main(["--request-retry", path, "--retry-policy", "b" * 64,
                                        "--dry-run"]), 0)
            self.assertNotIn("retry_requests", self.state())
            self.assertEqual(self.main(["--request-retry", path, "--retry-policy", "b" * 64]), 0)
            self.assertEqual(self.main(["--request-retry", path, "--retry-policy", "b" * 64]), 0)
        self.assertEqual(self.state()["files"][path]["reason"], "original failure")
        self.assertEqual(self.main(["--resume"]), 0)
        self.main()
        self.assertEqual(self.submitted, [[path]])
        self.assertEqual(self.state()["retry_requests"][path]["status"], "submitted")

    def test_rollout_waits_for_native_and_device_evidence(self):
        state = {"files": {}, "batches": [{"n": 11, "files": ["tv/A.mkv"],
            "closed": "now", "outcomes": {"tv/A.mkv": "ok"},
            "admissions": {"tv/A.mkv": {"policy": "b" * 64, "route": "cpu"}}}]}
        key = rules.nas_path("tv/A.mkv")
        with patch.object(script.rollout, "limit", return_value=1):
            with patch.object(script, "ssh_mother", return_value="{}"):
                self.assertFalse(real_rollout_ready(state, NOW))
            with patch.object(script, "ssh_mother", return_value=json.dumps(
                    {key: {"verified": True, "device_verified": False}})):
                self.assertFalse(real_rollout_ready(state, NOW))
            with patch.object(script, "ssh_mother", return_value=json.dumps(
                    {key: {"verified": True, "device_verified": True, "route_device_verified": True}})):
                self.assertTrue(real_rollout_ready(state, NOW))
        self.assertEqual(state["rollout"]["tier"], 5)
        self.assertTrue(state["batches"][0]["rollout_verified"])

    @patch.object(script.rollout, "limit", new=real_rollout_limit)
    def test_partial_rollout_is_accounted_without_advancing(self):
        paths = ["tv/A.mkv", "tv/B.mkv"]
        state = {"rollout": {"tier": 5, "policy": "b" * 64, "route": "cpu"}, "files": {}, "batches": [{"n": 12, "files": paths,
            "closed": "now", "rollout_tier": 5, "outcomes": dict.fromkeys(paths, "ok"),
            "admissions": dict.fromkeys(paths, {"policy": "b" * 64, "route": "cpu"})}]}
        evidence = {rules.nas_path(p): {"verified": True, "device_verified": False,
                                       "route_device_verified": True} for p in paths}
        with patch.object(script, "ssh_mother", return_value=json.dumps(evidence)):
            self.assertTrue(real_rollout_ready(state, NOW))
        self.assertEqual(state["rollout"]["tier"], 5)
        self.assertIn("rollout_accounted", state["batches"][0])
        self.assertNotIn("rollout_verified", state["batches"][0])
        with patch.object(script, "ssh_mother", side_effect=AssertionError("already accounted")):
            self.assertTrue(real_rollout_ready(state, NOW))

    @patch.object(script.rollout, "limit", new=real_rollout_limit)
    def test_rollout_rejects_changed_tier_and_failed_promotion(self):
        path = "tv/A.mkv"
        batch = {"n": 13, "files": [path], "closed": "now", "rollout_tier": 5,
                 "outcomes": {path: "ok"}, "admissions": {path: {"policy": "b" * 64, "route": "cpu"}}}
        state = {"rollout": {"tier": 1}, "files": {}, "batches": [batch]}
        evidence = {rules.nas_path(path): {"verified": True, "device_verified": True, "route_device_verified": True}}
        with patch.object(script, "ssh_mother", return_value=json.dumps(evidence)), \
             patch.object(script, "stop") as stop:
            self.assertFalse(real_rollout_ready(state, NOW))
            stop.assert_called_once()
        batch["rollout_tier"] = 1
        with patch.object(script, "ssh_mother", return_value=json.dumps(evidence)), \
             patch.object(script.rollout, "record_clean_batch", return_value=False):
            self.assertFalse(real_rollout_ready(state, NOW))
        self.assertNotIn("rollout_verified", batch)

    @patch.object(script.rollout, "limit", new=real_rollout_limit)
    def test_rollout_rehearsal_all_tiers_and_mixed_failure(self):
        state = {"files": {}, "batches": []}
        for tier, following in ((1, 5), (5, 10), (10, 25), (25, 25)):
            paths = ["tv/fixture-%d.mkv" % i for i in range(tier)]
            batch = {"n": tier, "files": paths, "closed": "now", "rollout_tier": tier,
                     "outcomes": dict.fromkeys(paths, "ok"),
                     "admissions": dict.fromkeys(paths, {"policy": "b" * 64, "route": "cpu"})}
            state["batches"].append(batch)
            evidence = {rules.nas_path(p): {"verified": True, "device_verified": True,
                                            "route_device_verified": True} for p in paths}
            with patch.object(script, "ssh_mother", return_value=json.dumps(evidence)):
                self.assertTrue(real_rollout_ready(state, NOW))
            state = json.loads(json.dumps(state))  # restart from persisted state
            self.assertEqual(state["rollout"]["tier"], following)
        bad = {"n": 26, "files": ["tv/bad.mkv"], "closed": "now", "rollout_tier": 25,
               "outcomes": {"tv/bad.mkv": "failed"}, "admissions": {"tv/bad.mkv": {}}}
        state["batches"].append(bad)
        with patch.object(script, "stop") as stop:
            self.assertFalse(real_rollout_ready(state, NOW))
            stop.assert_called_once()
        self.assertEqual(state["rollout"]["tier"], 1)
        self.assertNotIn("rollout_verified", bad)

    @patch.object(script.rollout, "limit", new=real_rollout_limit)
    def test_expanded_dispatch_rechecks_current_signed_matrix(self):
        state = {"rollout": {"tier": 5, "policy": "b" * 64, "route": "cpu"}}
        with patch.object(script, "ssh_mother", return_value="false"):
            self.assertFalse(real_route_matrix_ready(state))
        with patch.object(script, "ssh_mother", return_value="true") as ssh:
            self.assertTrue(real_route_matrix_ready(state))
            self.assertIn("--device-matrix", ssh.call_args.args[0])
        state["rollout"].pop("policy")
        with patch.object(script, "ssh_mother", side_effect=AssertionError("no policy")):
            self.assertFalse(real_route_matrix_ready(state))

    def test_import_is_once_and_dry_run_import_writes_nothing(self):
        self.assertEqual(len((self.dir / "backlog.jsonl").read_text().splitlines()), 8)
        self.assertEqual(self.main(["--import-census", str(self.write_census())]), 2)
        self.assertIn("imported once", self.err)
        other = self.dir / "other"
        with patch.object(script, "STATE_DIR", other):
            self.assertEqual(self.main(["--import-census", str(self.write_census()),
                                        "--dry-run"]), 0)
        self.assertFalse(other.exists())

    def test_import_from_stdin(self):
        other = self.dir / "stdin"
        with patch.object(script, "STATE_DIR", other), \
                patch.object(sys, "stdin", io.StringIO("\n".join(census(3)))):
            self.assertEqual(self.main(["--import-census", "-"]), 0)
        self.assertEqual(len((other / "backlog.jsonl").read_text().splitlines()), 3)

    def test_no_import_does_nothing(self):
        empty = self.dir / "empty"
        for argv, made in (((), False), (("--dry-run",), False), ((), True)):
            if made:
                empty.mkdir()
            with self.subTest(argv=argv, made=made), patch.object(script, "STATE_DIR", empty):
                self.assertEqual(self.main(argv), 0)
                self.assertIn("no backlog imported", self.err)
                self.assertEqual(self.out, "")
        self.assertEqual(list(empty.iterdir()), [])
        self.assertEqual((self.submitted, self.mails, self.calls), ([], [], []))

    def use_census(self, lines):
        for name in ("backlog.jsonl", "import.json", "state.json"):
            (self.dir / name).unlink()
        self.lines = lines
        self.entries = rules.parse_census(lines)
        self.size = {e["path"]: e["size"] for e in self.entries}
        self.rows = {e["path"]: row(e["path"], "Transcode success", 1782057175068)
                     for e in self.entries}
        self.nas = {e["path"]: (e["size"], int(e["mtime"]), e["inode"]) for e in self.entries}
        self.assertEqual(self.main(["--import-census", str(self.write_census())]), 0)

    def test_the_import_leaves_out_samples_and_says_what_it_moved(self):
        self.use_census(census(3) + [
            line("movies/A/Sample/a.mp4", 5_000_000, 1), line("tv/C/Featurettes/c.mp4", 90_000_000, 2),
            line("tv/C/S09E01.mp4", 77_100, 3)])
        self.assertIn("6 mdat_first files; 1 samples left out", self.out)
        self.assertIn("1 extras go after the films and episodes, 1 files under 1 MB go last",
                      self.out)
        backlog = (self.dir / "backlog.jsonl").read_text()
        self.assertNotIn("Sample", backlog)
        self.assertEqual(len(backlog.splitlines()), 5)
        counts = json.loads((self.dir / "import.json").read_text())["counts"]
        self.assertEqual(counts, {"census": 6, "samples": 1, "extras": 1, "tiny": 1})
        self.main()
        self.assertEqual([p.split("/")[-1] for p in self.submitted[0]],
                         ["Show.-.S01E02.mp4", "Show.-.S01E01.mp4", "Show.-.S01E00.mp4",
                          "c.mp4", "S09E01.mp4"])

    def test_a_census_of_only_samples_is_not_imported(self):
        (self.dir / "backlog.jsonl").unlink()
        (self.dir / "state.json").unlink()
        self.lines = [line("movies/A/Sample/a.mp4", 5_000_000)]
        self.assertEqual(self.main(["--import-census", str(self.write_census())]), 2)
        self.assertIn("only samples", self.err)
        self.assertFalse((self.dir / "backlog.jsonl").exists())

    def test_a_decision_plugin_error_needs_attention_and_goes_on(self):
        self.main()
        self.seed_history(["ok"] * 50)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason=DECISION_ERROR)
        self.main(now=later)
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertEqual(state["files"][self.submitted[0][0]]["status"], "needs-attention")
        self.assertEqual(state.get("verification_history", []).count("plugin-error"), 0)
        self.main(now=later + timedelta(minutes=15))
        self.assertEqual(len(self.submitted), 2)

    def test_a_failed_dependency_install_under_the_plugin_name_pauses(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason=INSTALL_ERROR)
        self.main(now=later)
        state = self.state()
        self.assertIn("Failed to install", state["paused"]["reason"])
        self.assertEqual(state["files"][self.submitted[0][0]]["status"], "error")

    def test_a_plugin_decision_on_a_file_under_1_mb_needs_attention_only(self):
        self.use_census([line(f"tv/T/S01E0{i}.mp4", 400_000 + i, i) for i in range(3)])
        self.main()
        self.assertEqual(len(self.submitted[0]), 3)  # nothing to measure with: census order
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, decision="Transcode error",
                    reason=DECISION_ERROR)
        self.main(now=later)
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertEqual({state["files"][p]["status"] for p in self.submitted[0]},
                         {"needs-attention"})
        self.assertNotIn("plugin-error", state["history"])
        self.assertEqual(state["streak"], 0)

    def test_any_other_error_on_a_file_under_1_mb_pauses(self):
        self.use_census([line("tv/T/S01E01.mp4", 400_000)])
        self.main()
        self.finish(self.submitted[0], NOW + timedelta(minutes=30), decision="Transcode error",
                    reason="ffmpeg exited with code 1")
        self.main(now=NOW + timedelta(minutes=30))
        self.assertIn("ffmpeg exited with code 1", self.state()["paused"]["reason"])

    def test_a_tool_failure_on_a_file_under_1_mb_still_pauses(self):
        self.use_census([line("tv/T/S01E01.mp4", 400_000)])
        self.main()
        self.finish(self.submitted[0], NOW + timedelta(minutes=30), decision="Transcode error",
                    reason="H264 QSV 8-bit AAC Direct Play: ENOSPC: no space left on device")
        self.main(now=NOW + timedelta(minutes=30))
        self.assertIn("ENOSPC", self.state()["paused"]["reason"])

    def test_a_tiny_file_that_tdarr_lost_still_pauses(self):
        self.use_census([line("tv/T/S01E01.mp4", 400_000)])
        self.main()
        del self.rows["tv/T/S01E01.mp4"]
        self.main(now=NOW + timedelta(minutes=30))
        self.assertIn("lost the row", self.state()["paused"]["reason"])

    def error_row(self, path, reason, minutes):
        found = row(path, "Transcode error",
                    int((NOW + timedelta(minutes=minutes)).timestamp() * 1000), reason)
        self.tdarr["errors"].insert(0, found)

    def test_a_plugin_error_on_a_backlog_file_outside_a_batch_needs_attention(self):
        self.main()  # baseline, batch 1 takes 5 of the 8
        self.seed_history(["ok"] * 50)
        left = [e["path"] for e in self.entries if e["path"] not in self.submitted[0]]
        self.error_row(left[0], VERIFY_ERROR, 10)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertEqual(state["files"][left[0]]["status"], "needs-attention")
        self.assertIsNone(state["files"][left[0]]["batch"])
        self.assertEqual(state["history"][-1], "plugin-error")
        self.main(now=NOW + timedelta(minutes=30))  # the same row again: counted once
        self.assertEqual(self.state()["history"].count("plugin-error"), 1)

    def test_three_verifier_errors_outside_a_batch_in_a_row_pause(self):
        self.main()
        self.seed_history(["ok"] * 50)
        left = [e["path"] for e in self.entries if e["path"] not in self.submitted[0]]
        for i, path in enumerate(left):
            self.error_row(path, VERIFY_ERROR, 10 + i)
        self.main(now=NOW + timedelta(minutes=15))
        self.assertIn("3 plugin failures in a row", self.state()["paused"]["reason"])

    def test_three_content_holds_do_not_trip_verification_breaker(self):
        self.main()
        self.seed_history(["ok"] * 50)
        left = [e["path"] for e in self.entries if e["path"] not in self.submitted[0]]
        for i, path in enumerate(left):
            self.error_row(path, DECISION_ERROR, 10 + i)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertEqual(state["verification_history"], ["ok"] * 50)
        self.assertTrue(all(state["files"][p]["status"] == "needs-attention" for p in left))

    def test_other_new_error_rows_still_pause(self):
        for which, reason in ((0, INSTALL_ERROR),
                              (1, "ffmpeg exited with code 137"),
                              (2, VERIFY + "decode at 600.0 s could not run: spawnSync ffmpeg "
                               "ENOENT"),
                              (0, DECISION + "faststart check could not read the file: EIO: "
                               "i/o error, read" + DECIDED),
                              (1, "Verify_Output: duration differs")):
            with self.subTest(which=which, reason=reason):
                self.tdarr = idle_tdarr()
                (self.dir / "state.json").write_text(json.dumps(rules.fresh_state()))
                self.main()
                left = [e["path"] for e in self.entries if e["path"] not in self.submitted[-1]]
                path = "tv/Not In Census/x.mkv" if which is None else left[which]
                self.error_row(path, reason, 10)
                self.main(now=NOW + timedelta(minutes=15))
                self.assertIn("new Tdarr error row", self.state()["paused"]["reason"])

    def test_external_content_hold_does_not_enrol_the_historical_census(self):
        self.main()
        path = "tv/Not In Census/new.mkv"
        self.error_row(path, DECISION_ERROR, 10)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertNotIn(path, state["files"])
        self.assertIn(rules.tdarr_id(path), state["held_imports"])

    def test_new_error_at_cursor_timestamp_is_recorded_once(self):
        self.main()
        left = [e["path"] for e in self.entries if e["path"] not in self.submitted[0]]
        self.error_row(left[0], DECISION_ERROR, 10)
        self.main(now=NOW + timedelta(minutes=15))
        self.error_row(left[1], DECISION_ERROR, 10)
        self.main(now=NOW + timedelta(minutes=30))
        state = self.state()
        self.assertEqual(state["files"][left[1]]["status"], "needs-attention")
        self.assertIn(rules.tdarr_id(left[1]), state["errors_seen_ids"])
        self.assertEqual(len(state["error_dispositions"]), 2)

    def test_first_run_sets_the_error_baseline_and_submits_5_smallest(self):
        self.assertEqual(self.main(), 0)
        state = self.state()
        self.assertEqual(state["errors_seen_ms"], FIXTURE["table3"]["array"][0]["lastTranscodeDate"])
        smallest = [e["path"] for e in sorted(self.entries, key=lambda e: e["size"])[:5]]
        self.assertEqual(self.submitted, [smallest])
        self.assertEqual(state["batches"][0]["files"], smallest)
        self.assertEqual({state["files"][p]["status"] for p in smallest}, {"queued"})
        self.assertEqual(self.mails, [])  # submitting is silent
        self.assertIn("submitted batch 1: 5 files", self.out)

    def test_never_more_than_one_batch_in_flight(self):
        self.main()
        self.calls.clear()
        later = NOW + timedelta(minutes=15)
        self.assertEqual(self.main(now=later), 0)
        self.assertEqual(len(self.submitted), 1)
        self.assertIn("batch 1 in flight (0/5 done)", self.out)
        self.assertNotIn("mother", self.calls)

    def test_a_finished_batch_is_checked_then_the_next_goes(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Not required", size=1.0)
        self.assertEqual(self.main(now=later), 0)
        state = self.state()
        self.assertTrue(state["batches"][0]["closed"])
        self.assertEqual(state["streak"], 5)
        self.assertEqual(state["files"][self.submitted[0][0]]["status"], "not-required")
        self.assertEqual(len(self.submitted), 2)
        self.assertEqual(len(self.submitted[1]), 3)  # the 3 left
        self.assertEqual(self.mails, [])

    def test_a_partly_finished_batch_waits(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0][:2], later, size=1.0)
        self.main(now=later)
        self.assertEqual(len(self.submitted), 1)
        self.assertIn("(2/5 done)", self.out)

    def test_size_outside_the_ratio_pauses_and_mails(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, size=0.85)
        self.main(now=later)
        state = self.state()
        self.assertEqual(state["files"][self.submitted[0][0]]["status"], "size-mismatch")
        self.assertIn("outside 0.95-1.05x", state["paused"]["reason"])
        self.assertIn("(audio work)", state["paused"]["reason"])
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        self.assertEqual(len(self.submitted), 1)

    def test_a_verifier_error_marks_needs_attention_and_goes_on_below_the_threshold(self):
        self.main()
        self.seed_history(["ok"] * 45)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason=VERIFY + "audio stream count 1, expected 2")
        self.main(now=later)
        state = self.state()
        self.assertEqual(state["files"][self.submitted[0][0]]["status"], "needs-attention")
        self.assertIn("Verify_Output", state["files"][self.submitted[0][0]]["reason"])
        self.assertIsNone(state["paused"])
        self.assertEqual(len(self.submitted), 2)
        self.main(["--status"], now=later)
        self.assertIn("needs attention: " + self.submitted[0][0], self.out)

    def seed_history(self, history):
        state = self.state()
        state["history"] = history
        state["verification_history"] = list(history)
        (self.dir / "state.json").write_text(json.dumps(state))

    def test_three_verifier_errors_in_a_row_pause(self):
        self.main()
        self.seed_history(["ok"] * 50)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:3], later, decision="Transcode error",
                    reason=VERIFY + "moov is not first")
        self.main(now=later)
        state = self.state()
        self.assertIn("3 plugin failures in a row", state["paused"]["reason"])
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(len(self.submitted), 1)

    def test_an_early_verifier_error_does_not_apply_partial_sample_percentage(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][-1:], later, decision="Transcode error",
                    reason=VERIFY + "moov is not first")
        self.main(now=later)
        self.assertIsNone(self.state()["paused"])

    def test_any_other_error_on_a_backlog_file_pauses(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason="ffmpeg exited 1")
        self.main(now=later)
        self.assertIn("Tdarr error for backlog file", self.state()["paused"]["reason"])
        self.assertEqual(self.state()["files"][self.submitted[0][0]]["status"], "error")

    def test_a_new_error_row_for_any_other_file_pauses(self):
        self.main()
        later = NOW + timedelta(minutes=15)
        other = copy.deepcopy(FIXTURE["table3"]["array"][0])
        other.update(_id="/media/tv/Other/x.mkv", lastTranscodeDate=int(later.timestamp() * 1000))
        self.tdarr["errors"].insert(0, other)
        self.main(now=later)
        state = self.state()
        self.assertIn("1 new Tdarr error row(s) outside the batch in flight",
                      state["paused"]["reason"])
        self.assertIn("Failed to install import-fresh", state["paused"]["reason"])
        self.assertEqual(len(self.mails), 1)
        self.main(now=later + timedelta(minutes=15))  # paused: observe, but do not dispatch
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.calls.count("tdarr"), 3)
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.state()["paused_observation"]["batch"], 1)

    def test_an_old_error_row_does_not_pause(self):
        self.main()
        self.main(now=NOW + timedelta(minutes=15))
        self.assertIsNone(self.state()["paused"])

    def test_pause_and_resume_by_hand(self):
        self.assertEqual(self.main(["--pause", "watching a film"]), 0)
        self.assertEqual(self.state()["paused"]["by"], "hand")
        self.main(now=NOW + timedelta(minutes=15))
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.mails, [])  # a person paused it
        self.assertIn("tdarr", self.calls)
        self.assertEqual(self.main(["--resume"]), 0)
        self.assertIsNone(self.state()["paused"])
        self.assertEqual(self.state()["resumes"][0]["was"]["reason"], "watching a film")
        self.main(now=NOW + timedelta(minutes=30))
        self.assertEqual(len(self.submitted), 1)

    def test_quiet_hours_skip_silently_without_calling_mother(self):
        quiet = datetime(2026, 12, 12, 4, 0, tzinfo=timezone.utc)  # 05:00 in Copenhagen
        self.assertEqual(self.main(now=quiet), 0)
        self.assertEqual(self.submitted, [])
        self.assertNotIn("mother", self.calls)
        self.assertIn("quiet hours", self.state()["last_run"]["did"])
        self.assertEqual(self.mails, [])

    def test_playback_skips_silently(self):
        self.mother["playing"] = 1
        self.main()
        self.assertEqual(self.submitted, [])
        self.assertIn("Jellyfin has 1", self.out)
        self.assertEqual(self.mails, [])

    def test_a_busy_queue_skips(self):
        self.tdarr["queue"] = {"array": [{}], "totalCount": 2}
        self.main()
        self.assertEqual(self.submitted, [])
        self.assertNotIn("mother", self.calls)
        self.assertIn("2 files in the Tdarr queue", self.out)

    def test_nas_gates_skip(self):
        for key, value, said in (("load5", 6.2, "load 6.20"), ("free_bytes", 10**12, "TB free"),
                                 ("cache_bytes", 200e9, "tdarr-cache"),
                                 ("snapshots", "on", "snapshots")):
            with self.subTest(key=key):
                self.mother = dict(facts(), **{key: value})
                self.main()
                self.assertEqual(self.submitted, [])
                self.assertIn(said, self.out)

    def test_census_mismatch_skips_the_file(self):
        smallest = [e["path"] for e in sorted(self.entries, key=lambda e: e["size"])]
        self.nas[smallest[0]] = (self.size[smallest[0]] + 1, 1797000000, 1007)
        self.nas[smallest[1]] = None
        del self.rows[smallest[2]]
        same = self.nas[smallest[3]]
        self.nas[smallest[3]] = (same[0], same[1], 4242)  # replaced by a copy: other inode
        self.main()
        state = self.state()
        self.assertEqual(state["files"][smallest[0]]["status"], "changed")
        self.assertEqual(state["files"][smallest[1]]["status"], "missing")
        self.assertEqual(state["files"][smallest[2]]["status"], "unknown")
        self.assertEqual(state["files"][smallest[3]]["status"], "changed")
        self.assertEqual(self.submitted, [smallest[4:8]])
        self.assertEqual(self.mails, [])

    def test_a_corrupt_state_is_kept_and_pauses(self):
        self.main()
        (self.dir / "state.json").write_text('{"version": 1, "files": ')
        self.assertEqual(self.main(now=NOW + timedelta(minutes=15)), 0)
        self.assertEqual((self.dir / "state.json.bad").read_text(), '{"version": 1, "files": ')
        state = self.state()
        self.assertIn("state file was unreadable", state["paused"]["reason"])
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        self.assertIn("cannot read state.json", self.err)
        self.assertEqual(len(self.submitted), 1)

    def test_a_failed_mail_is_kept_and_sent_next_run(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.2)
        self.mail_fails = True
        self.assertEqual(self.main(now=later), 1)
        self.assertIn("kept for the next run", self.err)
        self.assertEqual(len(self.state()["outbox"]), 1)
        self.mail_fails = False
        self.assertEqual(self.main(now=later + timedelta(minutes=15)), 0)
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        self.assertEqual(self.state()["outbox"], [])

    def test_dry_run_writes_nothing_and_submits_nothing(self):
        before = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(self.main(["--dry-run"]), 0)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), before)
        self.assertEqual(self.submitted, [])
        self.assertIn("would queue /media/tv/Show", self.out)
        self.assertIn("would submit batch 1: 5 files", self.out)
        self.assertIn("dry run: wrote nothing", self.out)

    def test_dry_run_prints_mail_instead_of_sending(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=0.5)
        before = (self.dir / "state.json").read_text()
        self.main(["--dry-run"], now=later)
        self.assertIn("would mail: Marble: Tdarr backlog paused", self.out)
        self.assertEqual(self.mails, [])
        self.assertEqual((self.dir / "state.json").read_text(), before)

    def test_a_failed_submit_keeps_the_batch_pauses_and_mails(self):
        def refuse(paths):
            raise script.Unreachable("/api/v2/bulk-update-files: HTTP Error 500")
        with patch.object(script, "submit", refuse):
            self.main()
        state = self.state()
        sent = state["batches"][0]["files"]
        self.assertEqual(len(sent), 5)
        self.assertEqual({state["files"][p]["status"] for p in sent}, {"queued"})
        self.assertIn("failed after it may have reached Tdarr (/api/v2/bulk-update-files: "
                      "HTTP Error 500)", state["paused"]["reason"])
        self.assertIn("0 of its 5 files", state["paused"]["reason"])
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        # A resume cannot prove the request was never applied.
        self.assertEqual(self.main(["--resume"]), 2)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertEqual(state["batches"][0]["files"], sent)
        self.assertFalse(state["batches"][0]["verified"])
        self.assertEqual(self.submitted, [])

    def test_a_failed_submit_and_read_back_hold_the_batch(self):
        def refuse(paths):
            raise script.Unreachable("/api/v2/bulk-update-files: timed out")

        reads = []

        def unread(paths):
            reads.append(paths)
            if len(reads) > 1:  # the read after the submit
                raise script.Unreachable("getById: timed out")
            return self.fake_rows(paths)
        with patch.object(script, "submit", refuse), patch.object(script, "file_rows", unread):
            self.main()
        state = self.state()
        self.assertIn("reading the rows back failed too", state["paused"]["reason"])
        self.assertTrue(state["batches"][0]["held"])
        self.assertEqual(len(self.mails), 1)

    def test_a_submit_tdarr_applies_late_is_still_watched(self):
        late = []
        with patch.object(script, "submit", lambda paths: late.extend(paths)):
            self.main()
        state = self.state()
        self.assertIn("Tdarr answered the submit of batch 1, and Tdarr shows 0 of its 5",
                      state["paused"]["reason"])
        self.assertEqual(len(state["batches"][0]["files"]), 5)
        for p in late:  # Tdarr applies the update after the read-back
            self.rows[p]["TranscodeDecisionMaker"] = "Queued"
        self.assertEqual(self.main(["--resume"]), 2)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertTrue(state["batches"][0]["verified"])
        self.assertEqual(state["batches"][0]["files"], late)
        self.assertIsNotNone(state["paused"])
        self.assertEqual(self.main(["--resume"]), 0)
        self.main(now=NOW + timedelta(minutes=30))
        self.assertIn("batch 1 in flight (0/5 done)", self.out)
        later = NOW + timedelta(minutes=45)
        self.finish(late, later, size=1.0)
        self.main(now=later)
        self.assertTrue(self.state()["batches"][0]["closed"])

    def test_a_stuck_batch_pauses(self):
        self.main()
        self.main(now=NOW + timedelta(hours=11))
        self.assertIsNone(self.state()["paused"])
        self.main(now=NOW + timedelta(hours=12, minutes=15))
        self.assertIn("not done 12 hours after its submit or the last resume",
                      self.state()["paused"]["reason"])

    def test_the_stuck_timer_starts_again_at_a_resume(self):
        self.main()
        self.main(now=NOW + timedelta(hours=12, minutes=15))
        self.assertIn("not done 12 hours", self.state()["paused"]["reason"])
        self.main(["--resume"], now=NOW + timedelta(hours=12, minutes=20))
        self.main(now=NOW + timedelta(hours=12, minutes=30))
        self.assertIsNone(self.state()["paused"])
        self.main(now=NOW + timedelta(hours=24, minutes=15))
        self.assertIsNone(self.state()["paused"])
        self.main(now=NOW + timedelta(hours=24, minutes=30))
        self.assertIn("not done 12 hours", self.state()["paused"]["reason"])

    def test_abandon_batch_returns_unseen_files_once(self):
        self.main()
        first = self.submitted[0]
        self.main(now=NOW + timedelta(hours=12, minutes=15))  # paused: stuck
        state = self.state()  # Tdarr was never seen to hold two of them
        state["batches"][0]["seen_queued"] = first[:3]
        (self.dir / "state.json").write_text(json.dumps(state))
        before = (self.dir / "state.json").read_text()
        self.assertEqual(self.main(["--abandon-batch", "Tdarr lost it", "--dry-run"]), 0)
        self.assertEqual((self.dir / "state.json").read_text(), before)
        self.assertEqual(self.main(["--abandon-batch", " "]), 2)
        at = NOW + timedelta(hours=13)
        self.assertEqual(self.main(["--abandon-batch", "Tdarr lost it"], now=at), 0)
        self.assertIn("batch 1 abandoned: Tdarr lost it. The pause stays", self.out)
        state = self.state()
        batch = state["batches"][0]
        self.assertEqual(batch["closed"], at.isoformat())
        self.assertEqual(batch["abandoned"]["why"], "Tdarr lost it")
        self.assertEqual({state["files"][p]["status"] for p in first[:3]}, {"needs-attention"})
        self.assertIn("Tdarr held it Queued", state["files"][first[0]]["reason"])
        for p in first[3:]:
            self.assertNotIn(p, state["files"])
            self.assertEqual(state["returned"][p]["batch"], 1)
        self.assertIsNotNone(state["paused"])  # the pause stays
        self.assertEqual(self.main(["--abandon-batch", "again"], now=at), 0)
        self.assertIn("no batch is open", self.out)
        # resumed, the two go to Tdarr again, in a new batch with a new number
        for p in first[3:]:
            self.rows[p]["TranscodeDecisionMaker"] = "Transcode success"
        self.main(["--resume"], now=at)
        self.main(now=at + timedelta(minutes=15))
        again = self.submitted[1]
        self.assertTrue(set(first[3:]) <= set(again))
        self.assertFalse(set(first[:3]) & set(again))
        self.assertEqual(self.state()["batches"][1]["n"], 2)
        # given up a second time, they need attention: no third try
        self.main(["--pause", "stuck again"], now=at + timedelta(minutes=20))
        self.main(["--abandon-batch", "still lost"], now=at + timedelta(minutes=25))
        state = self.state()
        for p in first[3:]:
            self.assertEqual(state["files"][p]["status"], "needs-attention")
            self.assertIn("returned to the backlog once already", state["files"][p]["reason"])

    def test_a_partial_take_cannot_resume_or_resubmit(self):
        def three(paths):  # Tdarr takes 3 of the 5
            self.submitted.append(list(paths))
            for p in paths[:3]:
                self.rows[p]["TranscodeDecisionMaker"] = "Queued"
        with patch.object(script, "submit", three):
            self.main()
        first = self.submitted[0]
        self.assertIn("Tdarr shows 3 of its 5 files as taken", self.state()["paused"]["reason"])
        for p in first[:3]:  # decided during the pause, with the old date
            self.rows[p]["TranscodeDecisionMaker"] = "Not required"
        self.assertEqual(self.main(["--resume"]), 2)
        later = NOW + timedelta(minutes=15)
        self.main(now=later)
        state = self.state()
        batch = state["batches"][0]
        self.assertEqual(batch["files"], first)
        self.assertFalse(batch["verified"])
        self.assertFalse(batch["closed"])
        self.main(now=later + timedelta(minutes=15))
        self.assertEqual(self.submitted, [first])
        self.assertEqual([b["n"] for b in self.state()["batches"]], [1])

    def test_a_file_seen_queued_is_taken_though_its_row_ends_as_before(self):
        def three(paths):  # Tdarr takes 3 of the 5
            self.submitted.append(list(paths))
            for p in paths[:3]:
                self.rows[p]["TranscodeDecisionMaker"] = "Queued"
        with patch.object(script, "submit", three):
            self.main()
        first = self.submitted[0]
        batch = self.state()["batches"][0]
        self.assertEqual(batch["seen_queued"], first[:3])
        for p in first[:3]:  # back to exactly what the row showed before the submit
            self.rows[p]["TranscodeDecisionMaker"] = "Transcode success"
            self.assertFalse(rules.moved(self.rows[p], batch["before"][p]))
            self.assertTrue(script.taken(self.rows[p], batch, p))
        self.assertFalse(script.taken(self.rows[first[3]], batch, first[3]))
        self.assertEqual(self.main(["--resume"]), 2)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertEqual(state["batches"][0]["files"], first)
        self.assertEqual(self.submitted, [first])

    def test_a_second_abandon_of_a_returned_file_needs_attention_unseen(self):
        with patch.object(script, "submit", lambda paths: self.submitted.append(list(paths))):
            self.main()  # Tdarr shows none Queued: held, paused
        first = self.submitted[0]
        self.assertEqual(self.state()["batches"][0].get("seen_queued", []), [])
        self.main(["--abandon-batch", "never taken"], now=NOW + timedelta(minutes=5))
        state = self.state()
        self.assertEqual(set(state["returned"]), set(first))
        self.main(["--resume"], now=NOW + timedelta(minutes=10))
        with patch.object(script, "submit", lambda paths: self.submitted.append(list(paths))):
            self.main(now=NOW + timedelta(minutes=15))  # again none Queued
        again = self.submitted[1]
        self.assertTrue(set(first) & set(again))
        self.assertEqual(self.state()["batches"][-1].get("seen_queued", []), [])
        self.main(["--abandon-batch", "still never taken"], now=NOW + timedelta(minutes=20))
        state = self.state()
        for p in set(first) & set(again):
            self.assertEqual(state["files"][p]["status"], "needs-attention")
            self.assertTrue(state["files"][p]["reason"].endswith(
                "it was returned to the backlog once already"))
            self.assertNotIn("Queued", state["files"][p]["reason"])

    def test_a_failed_write_leaves_no_temp_file(self):
        target = self.dir / "atomic.json"
        with patch.object(script.os, "fsync", side_effect=OSError(28, "No space left")):
            with self.assertRaises(OSError):
                script.write_atomic(target, "{}")
        self.assertFalse(target.exists())
        self.assertEqual(list(self.dir.glob(".atomic.json.*.tmp")), [])

    def test_a_row_that_moved_since_the_submit_counts_as_taken(self):
        def decided(paths):  # Tdarr decides at once, keeping the old date
            self.submitted.append(list(paths))
            for p in paths:
                self.rows[p]["TranscodeDecisionMaker"] = "Not required"
        with patch.object(script, "submit", decided):
            self.main()
        state = self.state()
        self.assertIsNone(state["paused"])
        batch = state["batches"][0]
        self.assertTrue(batch["verified"])
        self.assertEqual(batch["before"][batch["files"][0]],
                         {"decision": "Transcode success", "ms": 1782057175068})
        self.main(now=NOW + timedelta(minutes=15))
        self.assertTrue(self.state()["batches"][0]["closed"])

    def test_an_unconfirmed_batch_number_is_not_reused(self):
        with patch.object(script, "submit", lambda paths: None):  # Tdarr took none
            self.main()
        self.assertEqual(self.main(["--resume"]), 2)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertEqual([b["n"] for b in state["batches"]], [1])
        self.assertEqual(state["next_batch"], 2)

    def test_a_save_that_fails_before_the_submit_skips_and_mails_once(self):
        calls = []

        def full(path, text):
            calls.append(path)
            raise OSError(28, "No space left on device",
                          str(path.parent / f".state.json.{4000 + len(calls)}.tmp"))
        with patch.object(script, "write_atomic", full):
            for minutes in (0, 15, 30):
                self.assertEqual(self.main(now=NOW + timedelta(minutes=minutes)), 1)
        self.assertEqual(self.submitted, [])
        self.assertIn("cannot save the state before the submit", self.err + self.out)
        self.assertEqual({m["key"] for m in self.mails},
                         {"tdarr-backlog-save-failed-2026-12-12"})  # gc --dedup: one mail
        self.assertEqual(self.state()["batches"], [])

    def test_a_crash_key_ignores_paths_and_numbers(self):
        one = rules.crash_mail(OSError(28, "No space left on device",
                                       "/srv/marble/state/.state.json.4001.tmp"), "2026-12-12")
        two = rules.crash_mail(OSError(28, "No space left on device",
                                       "/srv/marble/state/.state.json.4002.tmp"), "2026-12-12")
        self.assertEqual(one["key"], two["key"])
        self.assertIn(".state.json.4001.tmp", one["text"])
        other = rules.crash_mail(KeyError("seen_queued"), "2026-12-12")
        self.assertNotEqual(one["key"], other["key"])

    def test_tdarr_down_skips_silently(self):
        self.tdarr = None
        self.assertEqual(self.main(), 0)
        self.assertIn("skip: Tdarr", self.out)
        self.assertEqual(self.mails, [])

    def test_the_daily_summary_is_recorded_once_after_8(self):
        self.main(now=datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc))  # 07:00 CPH
        self.assertEqual(self.mails, [])
        self.main(now=datetime(2026, 12, 12, 7, 15, tzinfo=timezone.utc))
        self.main(now=datetime(2026, 12, 12, 7, 30, tzinfo=timezone.utc))
        self.assertEqual(self.mails, [])
        summaries = self.history
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["key"], "tdarr-backlog-summary-2026-12-12")
        self.assertIn("Processed 0 of 8 backlog files", summaries[0]["text"])
        self.assertIn("Remaining: 8 files", summaries[0]["text"])
        self.assertTrue(summaries[0]["subject"].startswith("[silent]"))

    def test_status_shows_progress_and_pace(self):
        self.main()
        later = NOW + timedelta(hours=1)
        self.finish(self.submitted[0], later, size=1.0)
        self.main(now=later)
        self.assertEqual(self.main(["--status"], now=later), 0)
        self.assertIn("backlog: 8 files", self.out)
        self.assertIn("processed: 5", self.out)
        self.assertIn("in flight: batch 2", self.out)
        self.assertIn("pace: about", self.out)
        self.assertIn("paused: no", self.out)

    # submits Tdarr may or may not have taken
    def test_a_submit_that_times_out_after_tdarr_took_it_keeps_the_batch(self):
        def slow(paths):
            self.fake_submit(paths)
            raise script.Unreachable("/api/v2/bulk-update-files: timed out")
        with patch.object(script, "submit", slow):
            self.main()
        batch = self.state()["batches"][0]
        self.assertTrue(batch["verified"])
        self.assertIn("timed out", batch["submit_error"])
        self.assertIsNone(self.state()["paused"])
        self.main(now=NOW + timedelta(minutes=15))
        self.assertIn("batch 1 in flight", self.out)

    def test_a_refused_connection_drops_the_batch_without_asking_tdarr(self):
        def refused(paths):
            raise script.Unreachable("refused") from ConnectionRefusedError()
        with patch.object(script, "submit", refused):
            self.main()
        self.assertEqual(self.state()["batches"], [])
        self.assertIn("before it reached Tdarr", self.out)

    def test_tdarr_queued_part_of_the_batch_keeps_it_and_pauses(self):
        def part(paths):
            self.fake_submit(paths[:3])
        with patch.object(script, "submit", part):
            self.main()
        state = self.state()
        sent = self.submitted[0]
        self.assertEqual(len(sent), 3)
        self.assertEqual(len(state["batches"][0]["files"]), 5)  # kept whole while paused
        self.assertIn("shows 3 of its 5 files as taken", state["paused"]["reason"])
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.main(["--resume"]), 2)
        self.main(now=NOW + timedelta(minutes=15))
        state = self.state()
        self.assertEqual(len(state["batches"][0]["files"]), 5)
        self.assertFalse(state["batches"][0]["verified"])
        self.assertEqual(sum(1 for f in state["files"].values() if f["status"] == "queued"), 5)

    def test_tdarr_answered_but_queued_nothing_pauses(self):
        with patch.object(script, "submit", lambda paths: None):
            self.main()
        state = self.state()
        self.assertEqual(len(state["batches"]), 1)
        self.assertIn("shows 0 of its 5 files as taken", state["paused"]["reason"])
        self.assertEqual(self.main(["--resume"]), 2)
        with patch.object(script, "submit", lambda paths: None):
            self.main(now=NOW + timedelta(minutes=15))
        self.assertEqual(self.state()["batches"][0]["files"], state["batches"][0]["files"])
        self.assertIsNotNone(self.state()["paused"])

    def test_the_next_run_checks_the_submit_when_this_one_could_not(self):
        reads = []

        def flaky(paths):
            reads.append(paths)
            if len(reads) == 2:  # the read after the submit
                raise script.Unreachable("getById: timed out")
            return self.fake_rows(paths)
        with patch.object(script, "file_rows", flaky):
            self.main()
        self.assertFalse(self.state()["batches"][0]["verified"])
        self.assertIn("the next run checks", self.out)
        self.main(now=NOW + timedelta(minutes=15))
        self.assertTrue(self.state()["batches"][0]["verified"])
        self.assertIsNone(self.state()["paused"])

    def test_not_required_without_a_new_date_ends_the_file(self):
        self.main()
        for p in self.submitted[0]:  # Tdarr wrote the decision but kept the old date
            self.rows[p] = row(p, "Not required", 1782057175068)
        self.main(now=NOW + timedelta(minutes=30))
        state = self.state()
        self.assertTrue(state["batches"][0]["closed"])
        self.assertEqual({state["files"][p]["status"] for p in self.submitted[0]},
                         {"not-required"})

    def test_too_little_time_left_waits_for_the_next_run(self):
        with patch.object(script, "time_left", lambda: 10.0):
            self.main()
        self.assertEqual(self.submitted, [])
        self.assertIn("s left in this run", self.out)
        self.assertEqual(self.state()["batches"], [])

    def test_the_quiet_hours_are_checked_again_just_before_the_submit(self):
        almost = datetime(2026, 12, 12, 2, 59, tzinfo=timezone.utc)  # 03:59 in Copenhagen
        with patch.object(rules, "SECONDS_PER_GB", 0.001), \
                patch.object(script, "elapsed", lambda: timedelta(seconds=90)):
            self.main(now=almost)
        self.assertEqual(self.submitted, [])
        self.assertIn("quiet hours", self.out)
        with patch.object(rules, "SECONDS_PER_GB", 0.001):
            self.main(now=almost)
        self.assertEqual(len(self.submitted), 1)

    # errors that are not news
    def test_the_recorded_error_row_seen_late_does_not_pause_but_a_newer_one_does(self):
        self.main()
        self.seed_history(["ok"] * 50)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason=VERIFY + "moov is not first")
        self.main(now=later)  # the row ends the file; table3 does not show it yet
        self.assertIsNone(self.state()["paused"])
        late = copy.deepcopy(self.rows[self.submitted[0][0]])
        self.tdarr["errors"].insert(0, late)
        self.main(now=later + timedelta(minutes=15))
        self.assertIsNone(self.state()["paused"])
        # a newer error for the same file (Tdarr tried it again) is news
        again = copy.deepcopy(late)
        again.update(lastTranscodeDate=late["lastTranscodeDate"] + 60_000,
                     transcodeErrorReason=INSTALL_ERROR)
        self.tdarr["errors"].insert(0, again)
        self.main(now=later + timedelta(minutes=30))
        self.assertIn("1 new Tdarr error row(s) outside the batch in flight",
                      self.state()["paused"]["reason"])

    def test_resume_takes_a_new_error_baseline(self):
        self.main(["--pause", "maintenance"])
        other = copy.deepcopy(FIXTURE["table3"]["array"][0])
        other.update(_id="/media/tv/Other/x.mkv",
                     lastTranscodeDate=int((NOW + timedelta(hours=1)).timestamp() * 1000))
        self.tdarr["errors"].insert(0, other)
        self.main(["--resume"])
        self.main(now=NOW + timedelta(hours=2))
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertEqual(state["errors_seen_ms"], other["lastTranscodeDate"])
        self.assertEqual(len(self.submitted), 1)

    def test_the_recycle_folder_growing_since_the_last_batch_pauses(self):
        self.main()
        self.assertEqual(self.state()["recycle"], {"bytes": 4096})
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.mother["recycle"] = {"bytes": 3_000_000_000}
        self.main(now=later)
        state = self.state()
        self.assertIn("#recycle grew from", state["paused"]["reason"])
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        # after a resume the folder's size is the new baseline
        self.main(["--resume"])
        self.main(now=later + timedelta(minutes=15))
        self.assertEqual(len(self.submitted), 2)
        self.assertEqual(self.state()["recycle"], {"bytes": 3_000_000_000})

    def test_no_recycle_folder_passes(self):
        self.mother["recycle"] = {"bytes": None}
        self.main()
        self.assertEqual(len(self.submitted), 1)

    def test_a_paused_tdarr_node_takes_no_batch(self):
        self.tdarr["nodes"]["3XH8uXT"]["nodePaused"] = True
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.submitted, [])
        self.assertIn("is paused", self.out)
        self.assertEqual(self.mails, [])

    def test_a_file_already_queued_in_tdarr_is_left_to_tdarr(self):
        smallest = [e["path"] for e in sorted(self.entries, key=lambda e: e["size"])]
        self.rows[smallest[0]]["TranscodeDecisionMaker"] = "Queued"
        self.main()
        self.assertEqual(self.submitted, [smallest[1:6]])
        self.assertNotIn(smallest[0], self.state()["files"])  # tried again later

    def test_a_success_that_did_not_replace_the_file_pauses(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        old = self.submitted[0][0]
        self.nas[old] = (self.size[old], int(self.entries[0]["mtime"]), 1000)  # untouched
        self.main(now=later)
        state = self.state()
        self.assertIn("is not newer than the census and the submit", state["paused"]["reason"])
        self.assertEqual(len(self.submitted), 1)

    def test_a_state_that_cannot_be_saved_sends_no_mail(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.2)
        with patch.object(script, "write_atomic", side_effect=OSError("read-only file system")):
            self.assertEqual(self.main(now=later), 1)
        self.assertIn("no other mail goes", self.err)
        self.assertEqual([m["subject"] for m in self.mails],
                         ["Marble: Tdarr backlog controller cannot save its state"])
        self.mails.clear()
        self.assertIsNone(self.state()["paused"])  # the last good state
        self.main(now=later + timedelta(minutes=15))  # the next run finds it again
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        self.main(now=later + timedelta(minutes=30))
        self.assertEqual([m["subject"] for m in self.mails],
                         ["Marble: Tdarr backlog paused"])
        self.assertEqual(len(self.history), 1)

    def test_an_unexpected_error_mails_with_a_daily_key(self):
        with patch.object(script, "check_errors", side_effect=RuntimeError("boom")):
            self.assertEqual(self.main(), 1)
            self.assertEqual(self.main(now=NOW + timedelta(minutes=15)), 1)
        self.assertIn("unexpected error: RuntimeError: boom", self.err)
        self.assertEqual([m["subject"] for m in self.mails],
                         ["Marble: Tdarr backlog controller failed"] * 2)
        self.assertEqual(self.mails[0]["key"], self.mails[1]["key"])  # gc keeps one
        self.assertTrue(self.mails[0]["key"].startswith("tdarr-backlog-crash-2026-12-12-"))
        self.assertIn("boom", self.mails[0]["text"])
        self.assertEqual(self.submitted, [])

    def test_a_missing_state_after_the_import_pauses_and_mails(self):
        self.main()
        (self.dir / "state.json").unlink()
        self.assertEqual(self.main(["--resume"]), 2)  # nothing to resume from yet
        self.assertEqual(self.main(now=NOW + timedelta(minutes=15)), 0)
        state = self.state()
        self.assertIn("state.json is missing", state["paused"]["reason"])
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.main(["--status"]), 0)
        self.assertEqual(self.main(["--resume"]), 0)

    def test_the_import_writes_the_first_state(self):
        state = self.state()
        self.assertEqual((state["batches"], state["files"], state["paused"]), ([], {}, None))

    # one writer, and states nobody has looked at
    def hold_lock(self):
        handle = open(self.dir / "lock", "a")
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.addCleanup(handle.close)

    def test_a_run_skips_while_another_holds_the_lock(self):
        self.hold_lock()
        self.assertEqual(self.main(), 0)
        self.assertIn("held by another run", self.out)
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.calls, [])
        with patch.object(script, "LOCK_WAIT", 0):
            self.assertEqual(self.main(["--pause", "x"]), 2)
        self.assertIsNone(self.state()["paused"])

    def test_resume_refuses_an_unreadable_state(self):
        (self.dir / "state.json").write_text("{")
        self.assertEqual(self.main(["--resume"]), 2)
        self.assertEqual((self.dir / "state.json").read_text(), "{")
        self.assertIn("read the .bad copy", self.err)

    def test_an_unreadable_state_that_cannot_be_copied_is_left_alone(self):
        (self.dir / "state.json").write_text("{")
        with patch.object(script.shutil, "copy2", side_effect=OSError("disk full")):
            self.assertEqual(self.main(), 1)
        self.assertEqual((self.dir / "state.json").read_text(), "{")
        self.assertEqual(self.submitted, [])

    def test_a_pause_needs_a_reason(self):
        self.assertEqual(self.main(["--pause", " "]), 2)
        self.assertEqual(self.submitted, [])

    def test_an_unreadable_backlog_stops_the_run(self):
        (self.dir / "backlog.jsonl").write_text("{not json\n")
        self.assertEqual(self.main(), 1)
        self.assertIn("cannot read", self.err)
        self.assertEqual(self.submitted, [])

    def test_the_summary_names_the_last_run(self):
        self.main(now=datetime(2026, 12, 12, 7, 15, tzinfo=timezone.utc))
        self.main(now=datetime(2026, 12, 13, 7, 15, tzinfo=timezone.utc))
        summary = self.history[-1]
        self.assertIn("Last batch submitted 2026-12-12T07:15", summary["text"])
        self.assertIn("Last run: submitted batch 1: 5 files", summary["text"])


class ReconcileOnly(unittest.TestCase):
    def test_v1_migration_backs_up_original_and_keeps_cursor_uncertain(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            state = rules.fresh_state()
            state.update(version=1, errors_seen_ms=1000)
            raw = json.dumps(state) + "\n"
            (directory / "state.json").write_text(raw)
            with patch.object(script, "STATE_DIR", directory):
                migrated, problem = script.load_state(NOW, False)
            self.assertIsNone(problem)
            self.assertEqual(migrated["version"], 2)
            self.assertIn("tie evidence", migrated["paused"]["reason"])
            self.assertNotIn("errors_seen_ids", migrated)
            backups = list(directory.glob("state.v1.*.json"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), raw)
            self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual((directory / "state.json").read_text(), raw)

    def test_v1_migration_fails_closed_when_backup_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            state = dict(rules.fresh_state(), version=1)
            path = directory / "state.json"
            raw = json.dumps(state)
            path.write_text(raw)
            with patch.object(script, "STATE_DIR", directory), \
                    patch.object(script, "write_atomic", side_effect=OSError("full")):
                with self.assertRaises(script.Fatal):
                    script.load_state(NOW, False)
            self.assertEqual(path.read_text(), raw)

    def test_v1_state_cannot_resume_before_migration(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            state = dict(rules.fresh_state(), version=1,
                         paused={"reason": "hold", "since": NOW.isoformat()})
            (directory / "state.json").write_text(json.dumps(state))
            (directory / "backlog.jsonl").write_text("")
            with patch.object(script, "STATE_DIR", directory), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(script.main(["--resume"], NOW), 2)
            self.assertEqual(json.loads((directory / "state.json").read_text()), state)

    def test_51_external_holds_are_recorded_and_cursor_is_tie_safe(self):
        state = rules.fresh_state()
        state.update(errors_seen_ms=1000, errors_seen_ids=["/media/old"])
        rows = [{"_id": f"/media/import-{index}", "lastTranscodeDate": 1000,
                 "transcodeErrorReason": DECISION_ERROR} for index in range(51)]
        with contextlib.redirect_stdout(io.StringIO()):
            script.check_errors(state, {"errors": rows}, [], NOW)
        self.assertIsNone(state["paused"])
        self.assertEqual(len(state["held_imports"]), 51)
        self.assertEqual(len(state["error_dispositions"]), 51)
        self.assertEqual(len(state["errors_seen_ids"]), 52)
        self.assertEqual(state["files"], {})
        with contextlib.redirect_stdout(io.StringIO()):
            script.check_errors(state, {"errors": rows}, [], NOW)
        self.assertEqual(len(state["error_dispositions"]), 51)

    def test_old_cursor_without_tie_evidence_stops_without_advancing(self):
        state = rules.fresh_state()
        state["errors_seen_ms"] = 1000
        with contextlib.redirect_stdout(io.StringIO()):
            script.check_errors(state, {"errors": []}, [], NOW)
        self.assertIn("tie evidence", state["paused"]["reason"])
        self.assertEqual(state["errors_seen_ms"], 1000)

    def test_matching_generation_remains_uncredited_and_mismatch_is_held(self):
        path = "movies/example.mp4"
        state = rules.fresh_state()
        state["batches"] = [{"n": 10, "files": [path], "outcomes": {},
                             "submitted_ms": 1_000_000, "closed": None}]
        entry = {"path": path, "inode": 12}
        row = {"TranscodeDecisionMaker": "Transcode success", "lastTranscodeDate": 1_010_000,
               "statSync": {"mtimeMs": 1_009_000}, "file_size": 2.0}
        before = copy.deepcopy(state)
        _, found = script.reconcile_observations(state, [entry], {path: row},
                                                 {path: (2097152, 1009, 13)})
        self.assertEqual(found, [(path, "matching-row-needs-attribution")])
        self.assertEqual(state, before)
        _, found = script.reconcile_observations(state, [entry], {path: row},
                                                 {path: (2097153, 1008, 13)})
        self.assertEqual(found, [(path, "generation-mismatch")])

    def test_command_observes_paused_batch_without_dispatch_or_save(self):
        with tempfile.TemporaryDirectory() as temp:
            state = rules.fresh_state()
            state["paused"] = {"reason": "hold", "since": NOW.isoformat()}
            state["batches"] = [{"n": 10, "files": [], "outcomes": {}, "closed": None,
                                 "submitted_ms": 1, "submitted": NOW.isoformat()}]
            directory = Path(temp)
            (directory / "state.json").write_text(json.dumps(state))
            (directory / "backlog.jsonl").write_text("")
            before = (directory / "state.json").read_bytes()
            with patch.object(script, "STATE_DIR", directory), \
                    patch.object(script, "file_rows", return_value={}), \
                    patch.object(script, "stat_files", return_value={}), \
                    patch.object(script, "submit", side_effect=AssertionError("submitted")), \
                    patch.object(script, "save_state", side_effect=AssertionError("saved")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(script.main(["--reconcile-only", "--dry-run"], NOW), 0)
            self.assertEqual((directory / "state.json").read_bytes(), before)


class Order(unittest.TestCase):
    def test_the_order_runs_the_script_every_15_minutes(self):
        order = tomllib.loads((CITY / "orders" / "tdarr-backlog.toml").read_text())["order"]
        self.assertEqual(order["exec"], "assets/tdarr-backlog.py")
        self.assertEqual(order["interval"], "15m")
        self.assertEqual(order["timeout"], f"{script.ORDER_TIMEOUT}s")

    def test_the_only_write_to_tdarr_is_the_explicit_queue(self):
        source = (ASSETS / "tdarr-backlog.py").read_text()
        self.assertEqual(source.count('"/api/v2/bulk-update-files"'), 1)
        self.assertNotIn('"mode": "update"', source)
        for mode in ("insert", "update", "removeOne", "removeAll"):
            self.assertNotIn(f'"{mode}")', source)

    def test_the_gate_script_only_reads(self):
        for word in (" rm ", " mv ", "create", "delete", "set ", ">"):
            with self.subTest(word=word):
                self.assertNotIn(word, script.GATE_SCRIPT.replace("2>/dev/null", "")
                                 .replace("set -- $j", "").replace("set -o pipefail", "")
                                 .replace("->", ""))


class Adapters(unittest.TestCase):
    """The real I/O helpers, with a local bash and a fake HTTP."""

    def test_the_stat_script_takes_any_path_from_stdin(self):
        root = Path(tempfile.mkdtemp(prefix="tdarr-backlog-stat-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        names = ["tv/A Show/it's \"q\" & $HOME.mp4", "-lead/x\\back.mp4", "plain.mp4"]
        for i, name in enumerate(names):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(b"x" * (i + 1))
        out = subprocess.run(["bash", "-c", script.stat_script(str(root) + "/")],
                             input="".join(n + "\n" for n in names + ["gone.mp4"]),
                             capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual([line.split()[0] for line in out[:3]], ["1", "2", "3"])
        self.assertEqual([int(line.split()[2]) for line in out[:3]],
                         [(root / n).stat().st_ino for n in names])
        self.assertEqual(out[3], "missing")

    def test_stat_files_reads_size_mtime_and_inode(self):
        with patch.object(script, "ssh_mother", lambda cmd, stdin: "5 1797000000 42\nmissing\n"):
            self.assertEqual(script.stat_files(["a.mp4", "b.mp4"]),
                             {"a.mp4": (5, 1797000000, 42), "b.mp4": None})
        for bad in ("5 1797000000\nmissing\n", "x y z\nmissing\n", "5 1 2\n"):
            with self.subTest(bad=bad), patch.object(script, "ssh_mother", lambda c, i: bad), \
                    self.assertRaises(script.Unreachable):
                script.stat_files(["a.mp4", "b.mp4"])

    def fake_http(self, answers):
        def http(path, payload=None, raw=False):
            data = (payload or {}).get("data", {})
            if path == "/api/v2/get-nodes":
                return answers.get("nodes", FIXTURE["nodes"])
            if path == "/api/v2/client/status-tables":
                name = data["opts"]["table"]
                if name == "table3" and name not in answers:
                    result = copy.deepcopy(FIXTURE[name])
                    result["totalCount"] = len(result["array"])
                    return result
                return answers.get(name, FIXTURE[name])
            if path == "/api/v2/cruddb" and data["collection"] == "StagedJSONDB":
                return answers.get("staged", [])
            if path == "/api/v2/cruddb" and data["mode"] == "getById":
                return FIXTURE["file"] if data["docID"] == FIXTURE["file"]["_id"] else None
            raise AssertionError(path)
        return http

    def test_fetch_tdarr_reads_the_live_shapes(self):
        path = FIXTURE["file"]["_id"][len(rules.TDARR_ROOT):]
        with patch.object(script, "http", self.fake_http({})):
            found = script.fetch_tdarr([path, "tv/none.mp4"])
        self.assertEqual(found["rows"], {path: FIXTURE["file"], "tv/none.mp4": None})
        self.assertEqual(found["errors"], FIXTURE["table3"]["array"])
        self.assertIn("2 Tdarr workers busy", rules.tdarr_busy(found, script.NODE_NAME))

    def test_error_pagination_reads_51_and_rejects_an_incomplete_page(self):
        rows = [{"_id": f"/media/{i}", "lastTranscodeDate": 1000 - i,
                 "transcodeErrorReason": "failure"} for i in range(51)]
        def fake_table(name, size, sort=None, start=0):
            return {"totalCount": len(rows), "array": rows[start:start + size]}
        with patch.object(script, "table", side_effect=fake_table):
            self.assertEqual(script.read_error_rows(), rows)
        def incomplete(name, size, sort=None, start=0):
            return {"totalCount": len(rows), "array": rows[:size] if start == 0 else []}
        with patch.object(script, "table", side_effect=incomplete):
            with self.assertRaises(script.Unreachable):
                script.read_error_rows()
        duplicate = [rows[0], dict(rows[0], lastTranscodeDate=999)]
        with patch.object(script, "table", return_value={"totalCount": 2, "array": duplicate}):
            with self.assertRaises(script.Unreachable):
                script.read_error_rows()
        calls = 0
        def changed(name, size, sort=None, start=0):
            nonlocal calls
            calls += 1
            result = copy.deepcopy(rows[0])
            if calls == 2:
                result["transcodeErrorReason"] = "different"
            return {"totalCount": 1, "array": [result]}
        with patch.object(script, "table", side_effect=changed):
            with self.assertRaises(script.Unreachable):
                script.read_error_rows()

    def test_an_unexpected_shape_is_unreachable(self):
        node = {k: v for k, v in FIXTURE["nodes"]["3XH8uXT"].items() if k != "nodePaused"}
        for answers in ({"nodes": [1]}, {"table3": [1]}, {"table1": "x"}, {"staged": {"a": 1}},
                        {"table3": {"array": ["x"]}}, {"table1": {"array": []}},
                        {"table1": {"totalCount": "0", "array": []}},
                        {"table1": {"totalCount": True, "array": []}},
                        {"table3": {"totalCount": 7}}, {"table3": {"totalCount": 7, "array": {}}},
                        {"table1": None}, {"nodes": None}, {"staged": None},
                        {"nodes": {"3XH8uXT": node}},
                        {"nodes": {"3XH8uXT": dict(node, nodePaused=False, workerLimits={})}},
                        {"nodes": {"3XH8uXT": dict(node, nodePaused="no")}}):
            with self.subTest(answers=answers), \
                    patch.object(script, "http", self.fake_http(answers)), \
                    self.assertRaises(script.Unreachable):
                script.fetch_tdarr([])

    def test_a_submit_that_never_left_is_told_apart_from_a_timeout(self):
        def wrapped(cause):
            try:
                raise script.Unreachable("x") from cause
            except script.Unreachable as e:
                return e
        self.assertTrue(script.never_sent(wrapped(urllib.error.URLError(ConnectionRefusedError()))))
        self.assertTrue(script.never_sent(wrapped(ConnectionRefusedError())))
        self.assertFalse(script.never_sent(wrapped(TimeoutError("timed out"))))
        self.assertFalse(script.never_sent(wrapped(urllib.error.URLError(TimeoutError()))))
        self.assertFalse(script.never_sent(wrapped(
            urllib.error.HTTPError("u", 500, "boom", {}, io.BytesIO()))))
        self.assertFalse(script.never_sent(script.Unreachable("budget")))



@unittest.skipUnless(shutil.which("bash") and shutil.which("awk"), "needs bash and awk")
class GateScript(unittest.TestCase):
    """The gate script itself, run by bash against a fake mother: stub
    commands on PATH (sudo, docker, ps, df, the Synology tools) and a fake
    /proc and /volume1 under a temporary root."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="tdarr-backlog-gate-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        sh = shutil.which("sh")
        stubs = {
            "sudo": '[ "$1" = -n ] && shift\n[ -n "$FAKE_NOSUDO" ] && exit 1\n'
                    'case "$*" in *"/proc/$FAKE_FD_DENY/fd"*) [ -n "$FAKE_FD_DENY" ] && exit 1;; '
                    'esac\nexec "$@"',
            "docker": 'case "$*" in *Mounts*) printf "%s\\n" "/volume1/video/movies|/data/movies" '
                      '"/volume1/video/tv|/data/tvshows/" "/volume1/docker/jf|/config";; '
                      '*) echo "$FAKE_JELLYFIN";; esac',
            "ps": 'printf "%s\\n" "  100     1" "  200   100" "  300   200" "  999     1"',
            "df": 'echo "Filesystem 1024-blocks Used Available Capacity Mounted on"\n'
                  'echo "/dev/vg1000/lv 16870539264 9582976000 7287563264 57% /volume1"',
            "synosharesnapshot": 'case "$1" in list) echo "There has 0 snapshots of share [video]";;'
                                 ' shareconf) echo "schedule_task_id=$FAKE_TASK";; esac',
            "synoschedtask": 'echo "            State: [enabled]"',
        }
        for name, body in stubs.items():
            (bin_dir / name).write_text(f"#!{sh}\n{body}\n")
            (bin_dir / name).chmod(0o755)
        proc = self.root / "proc"
        (proc / "loadavg").parent.mkdir(parents=True)
        (proc / "loadavg").write_text("3.94 3.00 3.25 1/1468 15066\n")
        fds = {"100": {"1": "/dev/null", "7": "/config/data/jellyfin.db"},
               "200": {"3": "/data/tvshows/Show/Season 1/S01E01.mp4", "4": "pipe:[1]"},
               "300": {"5": "/data/movies/X (2000)/X.mp4"}, "999": {"9": "/data/movies/Y.mp4"}}
        for pid, links in fds.items():
            (proc / pid / "fd").mkdir(parents=True)
            for fd, target in links.items():
                (proc / pid / "fd" / fd).symlink_to(target)
        (self.root / "volume1/video/tdarr-cache").mkdir(parents=True)
        (self.root / "volume1/video/tdarr-cache/part.mkv").write_bytes(b"x" * 8192)
        (self.root / "volume1/video/#recycle").mkdir()
        text = script.GATE_SCRIPT
        for old, new in (("/proc/", f"{proc}/"),
                         ("/volume1/video/tdarr-cache", f"{self.root}/volume1/video/tdarr-cache"),
                         ("'/volume1/video/#recycle'", f"'{self.root}/volume1/video/#recycle'"),
                         ("/usr/syno/sbin/synosharesnapshot", str(bin_dir / "synosharesnapshot")),
                         ("/usr/syno/bin/synoschedtask", str(bin_dir / "synoschedtask")),
                         ("/usr/local/bin/docker", str(bin_dir / "docker"))):
            self.assertIn(old, text)
            text = text.replace(old, new)
        self.text = text
        self.env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_JELLYFIN": "true 100",
                    "FAKE_TASK": "", "FAKE_NOSUDO": "", "FAKE_FD_DENY": ""}

    def run_gate(self, **env):
        out = subprocess.run(["bash", "-s"], input=self.text, capture_output=True, text=True,
                             env=dict(self.env, **env), check=True, timeout=30).stdout
        return script.sections(out), rules.parse_mother(script.sections(out))

    def test_playback_under_the_container_mounts_of_jellyfin_and_its_children(self):
        parts, found = self.run_gate()
        self.assertEqual(parts["fdok"], ["3 1 3"])  # 100, 200, 300; 999 is not below Jellyfin
        self.assertEqual(sorted(parts["media"]), ["/data/movies/X (2000)/X.mp4",
                                                  "/data/tvshows/Show/Season 1/S01E01.mp4"])
        self.assertEqual(found["playing"], 2)
        self.assertEqual(found["load5"], 3.0)
        self.assertEqual(found["free_bytes"], 7287563264 * 1024)
        self.assertGreater(found["cache_bytes"], 0)
        self.assertEqual(found["snapshots"], "off")
        self.assertIsNotNone(found["recycle"]["bytes"])
        self.assertTrue(found["sudo"])

    def test_one_unreadable_fd_list_blocks(self):
        parts, found = self.run_gate(FAKE_FD_DENY="300")
        self.assertEqual(parts["fdok"], ["2 1 3"])
        self.assertIsNone(found["playing"])
        self.assertIn("cannot tell whether Jellyfin is playing", rules.nas_gates(found))

    def test_jellyfin_stopped_plays_nothing(self):
        _, found = self.run_gate(FAKE_JELLYFIN="false 0")
        self.assertEqual(found["playing"], 0)

    def test_no_sudo_blocks(self):
        parts, found = self.run_gate(FAKE_NOSUDO="1")
        self.assertIn("nosudo", parts)
        self.assertEqual(rules.nas_gates(found)[0], "sudo -n does not work on mother")

    def test_a_snapshot_task_that_is_enabled_blocks(self):
        _, found = self.run_gate(FAKE_TASK="7")
        self.assertEqual(found["snapshots"], "on")

    def test_no_recycle_folder(self):
        (self.root / "volume1/video/#recycle").rmdir()
        parts, found = self.run_gate()
        self.assertEqual(parts["recycle"], ["none"])
        self.assertEqual(found["recycle"], {"bytes": None})


class SearchAccountingStatusTests(unittest.TestCase):
    def test_search_summary_understands_every_scheduled_outcome(self):
        import runpy
        outcomes = runpy.run_path(str(ASSETS / "tdarr-recovery-search.py"))["OUTCOMES"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "search.json"
            for outcome in sorted(outcomes):
                path.write_text(json.dumps(dict(observed_at=100, outcome=outcome)))
                line = script.recovery_service_status(path, "search", 110)
                if outcome == "waiting-for-idle":
                    self.assertIn("waiting for playback or downloads to finish", line)
            path.write_text(json.dumps(dict(observed_at=100, outcome="untrusted")))
            with self.assertRaises(ValueError):
                script.recovery_service_status(path, "search", 110)

    def test_status_uses_cached_counts_and_rejects_inconsistent_totals(self):
        data = {"observed_at": 100, "searches_today": 6, "daily_limit": None, "searches_total": 7,
                "distinct_operations": 6, "active_operations": 0, "latest_outcomes": {"blocked": 6},
                "allowance_available_at": 200, "next_cooldown_end": None}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "accounting.json"
            path.write_text(json.dumps(data))
            self.assertIn("6 searches today", script.search_accounting_status(path, 110))
            path.write_text(json.dumps(dict(data, distinct_operations=2)))
            with self.assertRaises(ValueError):
                script.search_accounting_status(path, 110)


if __name__ == "__main__":
    unittest.main()
