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


DECISION_ERROR = ("H264 QSV 8-bit AAC Direct Play: Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay "
                  "v2.2: audio stream 1 is not AAC after the transcode. Failing the job instead")
VERIFY_ERROR = ("Verify transcode output before replacement: Tdarr_Plugin_local_Verify_Output "
                "(policy v2.2): output rejected, original left in place: moov not first")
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


def row(path, decision, when_ms, reason=None):
    found = copy.deepcopy(FIXTURE["file"])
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
        self.assertEqual(set(entries[0]), {"path", "size", "mtime"})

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
        entry = {"path": "a.mp4", "size": 100, "mtime": 1782057163.9}
        self.assertIsNone(rules.census_check(entry, (100, 1782057163)))
        self.assertIsNone(rules.census_check(entry, (100, 1782057164)))
        self.assertEqual(rules.census_check(entry, (101, 1782057163)), "changed")
        self.assertEqual(rules.census_check(entry, (100, 1782057170)), "changed")
        self.assertEqual(rules.census_check(entry, None), "missing")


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
    def test_errors_from_our_plugins_checks(self):
        for reason in (DECISION_ERROR, VERIFY_ERROR, "Verify_Output: duration differs",
                       "H264 QSV 8-bit AAC Direct Play: scan metadata missing (ffProbeData"
                       ".streams absent or empty); ffprobe failed or the file is unreadable",
                       "Verify transcode output before replacement: ffprobe found no streams",
                       "the verifier rejected the output"):
            with self.subTest(reason=reason):
                self.assertTrue(rules.plugin_error(reason))

    def test_failures_under_the_plugins_are_not_plugin_errors(self):
        live = {r["transcodeErrorReason"] for r in FIXTURE["table3"]["array"]}
        self.assertEqual(len(live), 1)
        for reason in sorted(live) + [
                "H264 QSV 8-bit AAC Direct Play: Cannot find module 'import-fresh'",
                "Verify transcode output before replacement: ffprobe could not run: "
                "spawn ffprobe ENOENT",
                "Verify transcode output before replacement: ffprobe exited 1: "
                "/media/x.mp4: No such file or directory",
                "H264 QSV 8-bit AAC Direct Play: Worker died", "H264 QSV 8-bit AAC Direct Play: "
                "ENOSPC: no space left on device", "ffmpeg exited with code 137",
                "Transcode error", "", None]:
            with self.subTest(reason=reason):
                self.assertFalse(rules.plugin_error(reason))

    def test_classify(self):
        sent = 1797060000000
        for reason, kind in ((DECISION_ERROR, "plugin-error"), (VERIFY_ERROR, "plugin-error"),
                             (INSTALL_ERROR, "error")):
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
                self.assertIsNone(self.gate("@@fdok\n1 1", f"@@fdok\n{fdok}")["playing"])
        self.assertIsNone(self.gate("@@fdok\n1 1\n", "")["playing"])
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
    def test_size_grows_from_5_to_25_over_100_clean_files(self):
        self.assertEqual([rules.batch_size(s) for s in (0, 4, 5, 50, 99, 100, 500)],
                         [5, 5, 6, 15, 24, 25, 25])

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
        self.assertEqual(rules.classify(row("a", "Transcode error", sent + 1,
                                            "Verify_Output: duration differs"), sent)[0],
                         "plugin-error")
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

    def test_size_ratio_edges(self):
        self.assertTrue(rules.size_ok(1000, 900))
        self.assertTrue(rules.size_ok(1000, 1100))
        self.assertFalse(rules.size_ok(1000, 899))
        self.assertFalse(rules.size_ok(1000, 1101))

    def test_verifier_thresholds(self):
        self.assertIsNone(rules.verify_breach(["ok"] * 49 + ["plugin-error"]))
        self.assertIsNone(rules.verify_breach(["ok"] * 38 + ["plugin-error", "ok"] * 2))  # 5%
        mixed = (["plugin-error"] + ["ok"] * 15) * 3 + ["ok", "ok"]  # 3 in 50 = 6%
        self.assertIn("3 plugin failures in the last 50", rules.verify_breach(mixed))
        self.assertIn("in a row", rules.verify_breach(["ok"] * 47 + ["plugin-error"] * 3))
        self.assertIn("in the last 5", rules.verify_breach(["ok"] * 4 + ["plugin-error"]))
        old = ["plugin-error"] * 2 + ["ok"] * 50  # out of the window
        self.assertIsNone(rules.verify_breach(old))

    def test_new_errors_outside_the_batch(self):
        rows = FIXTURE["table3"]["array"]
        seen = rows[1]["lastTranscodeDate"]
        self.assertEqual(rules.new_errors(rows, seen, set()), rows[:1])
        self.assertEqual(rules.new_errors(rows, seen, {rows[0]["_id"]}), [])
        self.assertEqual(rules.newest(rows), rows[0]["lastTranscodeDate"])


class PauseAndState(unittest.TestCase):
    def test_pause_mails_once_and_resume_clears(self):
        state = rules.fresh_state()
        state["streak"] = 40
        note = rules.pause(state, "first", NOW)
        self.assertEqual(note["key"], f"tdarr-backlog-pause-{int(NOW.timestamp())}")
        self.assertIsNone(rules.pause(state, "second", NOW + timedelta(minutes=15)))
        self.assertEqual(state["paused"]["also"], ["second"])
        self.assertTrue(rules.resume(state, NOW))
        self.assertIsNone(state["paused"])
        self.assertEqual(state["streak"], 0)
        self.assertFalse(rules.resume(state, NOW))
        self.assertIsNone(rules.pause(state, "by hand", NOW, by="hand"))  # no mail

    def test_check_state_rejects_wrong_shapes(self):
        rules.check_state(rules.fresh_state())
        batch = {"n": 1, "submitted": NOW.isoformat(), "submitted_ms": 1, "files": [],
                 "outcomes": {}}
        rules.check_state(dict(rules.fresh_state(), batches=[batch]))
        for broken in ([], {"version": 1}, dict(rules.fresh_state(), version=2),
                       dict(rules.fresh_state(), batches=[{"files": []}]),
                       dict(rules.fresh_state(), batches=[dict(batch, submitted_ms=None)]),
                       dict(rules.fresh_state(), batches=[dict(batch, submitted="soon")]),
                       dict(rules.fresh_state(), files={"a": {"batch": 1}}),
                       dict(rules.fresh_state(), outbox=[{"subject": "x"}]),
                       dict(rules.fresh_state(), paused={"since": "x"}),
                       dict(rules.fresh_state(), paused="yes")):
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
        self.nas = {e["path"]: (e["size"], int(e["mtime"])) for e in self.entries}
        self.mother = facts()
        self.submitted, self.mails, self.calls = [], [], []
        self.mail_fails = False
        for name, fake in (("STATE_DIR", self.dir),
                           ("fetch_tdarr", self.fake_tdarr), ("file_rows", self.fake_rows),
                           ("stat_files", self.fake_stat), ("mother_facts", self.fake_mother),
                           ("submit", self.fake_submit), ("run", self.fake_run)):
            patcher = patch.object(script, name, fake)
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
            raise script.Unreachable("/api/v2/get-nodes: connection refused")
        return dict(copy.deepcopy(self.tdarr), rows=self.fake_rows(paths))

    def fake_rows(self, paths):
        return {p: copy.deepcopy(self.rows.get(p)) for p in paths}

    def fake_stat(self, paths):
        self.calls.append("stat")
        return {p: self.nas.get(p) for p in paths}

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
            if size is not None:
                self.nas[p] = (int(self.size[p] * size), 1797060000)

    # tests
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
        (self.dir / "backlog.jsonl").unlink()
        (self.dir / "import.json").unlink()
        self.lines = lines
        self.entries = rules.parse_census(lines)
        self.size = {e["path"]: e["size"] for e in self.entries}
        self.rows = {e["path"]: row(e["path"], "Transcode success", 1782057175068)
                     for e in self.entries}
        self.nas = {e["path"]: (e["size"], int(e["mtime"])) for e in self.entries}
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
        self.assertEqual(state["history"].count("plugin-error"), 1)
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

    def test_an_error_on_a_file_under_1_mb_needs_attention_only(self):
        self.use_census([line(f"tv/T/S01E0{i}.mp4", 400_000 + i, i) for i in range(3)])
        self.main()
        self.assertEqual(len(self.submitted[0]), 3)  # nothing to measure with: census order
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, decision="Transcode error",
                    reason="ffmpeg exited with code 1")
        self.main(now=later)
        state = self.state()
        self.assertIsNone(state["paused"])
        self.assertEqual({state["files"][p]["status"] for p in self.submitted[0]},
                         {"needs-attention"})
        self.assertNotIn("plugin-error", state["history"])
        self.assertEqual(state["streak"], 0)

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

    def test_three_plugin_errors_outside_a_batch_in_a_row_pause(self):
        self.main()
        self.seed_history(["ok"] * 50)
        left = [e["path"] for e in self.entries if e["path"] not in self.submitted[0]]
        for i, path in enumerate(left):
            self.error_row(path, DECISION_ERROR, 10 + i)
        self.main(now=NOW + timedelta(minutes=15))
        self.assertIn("3 plugin failures in a row", self.state()["paused"]["reason"])

    def test_other_new_error_rows_still_pause(self):
        for which, reason in ((0, INSTALL_ERROR), (None, VERIFY_ERROR),
                              (1, "ffmpeg exited with code 137")):
            with self.subTest(which=which, reason=reason):
                self.tdarr = idle_tdarr()
                (self.dir / "state.json").unlink(missing_ok=True)
                self.main()
                left = [e["path"] for e in self.entries if e["path"] not in self.submitted[-1]]
                path = "tv/Not In Census/x.mkv" if which is None else left[which]
                self.error_row(path, reason, 10)
                self.main(now=NOW + timedelta(minutes=15))
                self.assertIn("new Tdarr error row", self.state()["paused"]["reason"])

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
        self.assertIn("outside 0.9-1.1x", state["paused"]["reason"])
        self.assertEqual([m["subject"] for m in self.mails], ["Marble: Tdarr backlog paused"])
        self.assertEqual(len(self.submitted), 1)

    def test_a_verifier_error_marks_needs_attention_and_goes_on_below_the_threshold(self):
        self.main()
        self.seed_history(["ok"] * 45)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason="Verify_Output: audio stream count differs")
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
        (self.dir / "state.json").write_text(json.dumps(state))

    def test_three_verifier_errors_in_a_row_pause(self):
        self.main()
        self.seed_history(["ok"] * 50)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:3], later, decision="Transcode error",
                    reason="Verify_Output: moov not first")
        self.main(now=later)
        state = self.state()
        self.assertIn("3 plugin failures in a row", state["paused"]["reason"])
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(len(self.submitted), 1)

    def test_an_early_verifier_error_is_over_5_percent_and_pauses(self):
        self.main()
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][-1:], later, decision="Transcode error",
                    reason="Verify_Output: moov not first")
        self.main(now=later)
        self.assertIn("1 plugin failures in the last 5", self.state()["paused"]["reason"])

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
        self.assertIn("1 new Tdarr error row(s) for files outside", state["paused"]["reason"])
        self.assertIn("Failed to install import-fresh", state["paused"]["reason"])
        self.assertEqual(len(self.mails), 1)
        self.main(now=later + timedelta(minutes=15))  # paused: no Tdarr read, no new mail
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.calls.count("tdarr"), 2)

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
        self.assertNotIn("tdarr", self.calls)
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
        self.nas[smallest[0]] = (self.size[smallest[0]] + 1, 1797000000)
        self.nas[smallest[1]] = None
        del self.rows[smallest[2]]
        self.main()
        state = self.state()
        self.assertEqual(state["files"][smallest[0]]["status"], "changed")
        self.assertEqual(state["files"][smallest[1]]["status"], "missing")
        self.assertEqual(state["files"][smallest[2]]["status"], "unknown")
        self.assertEqual(self.submitted, [smallest[3:8]])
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

    def test_a_failed_submit_drops_the_batch(self):
        def refuse(paths):
            raise script.Unreachable("/api/v2/bulk-update-files: HTTP Error 500")
        with patch.object(script, "submit", refuse):
            self.main()
        state = self.state()
        self.assertEqual(state["batches"], [])
        self.assertEqual(state["files"], {})
        self.assertIn("submit failed", self.out)

    def test_a_stuck_batch_pauses(self):
        self.main()
        self.main(now=NOW + timedelta(hours=11))
        self.assertIsNone(self.state()["paused"])
        self.main(now=NOW + timedelta(hours=12, minutes=15))
        self.assertIn("not done after 12 hours", self.state()["paused"]["reason"])

    def test_tdarr_down_skips_silently(self):
        self.tdarr = None
        self.assertEqual(self.main(), 0)
        self.assertIn("skip: Tdarr", self.out)
        self.assertEqual(self.mails, [])

    def test_the_daily_summary_mails_once_a_day_after_8(self):
        self.main(now=datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc))  # 07:00 CPH
        self.assertEqual(self.mails, [])
        self.main(now=datetime(2026, 12, 12, 7, 15, tzinfo=timezone.utc))
        self.main(now=datetime(2026, 12, 12, 7, 30, tzinfo=timezone.utc))
        summaries = [m for m in self.mails if "daily summary" in m["subject"]]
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

    def test_tdarr_queued_part_of_the_batch_cuts_it_and_pauses(self):
        def part(paths):
            self.fake_submit(paths[:3])
        with patch.object(script, "submit", part):
            self.main()
        state = self.state()
        sent = self.submitted[0]
        self.assertEqual(state["batches"][0]["files"], sent)
        self.assertEqual(len(sent), 3)
        self.assertIn("queued only 3 of the 5", state["paused"]["reason"])
        self.assertEqual(sum(1 for f in state["files"].values() if f["status"] == "queued"), 3)
        self.assertEqual(len(self.mails), 1)

    def test_tdarr_answered_but_queued_nothing_pauses(self):
        with patch.object(script, "submit", lambda paths: None):
            self.main()
        state = self.state()
        self.assertEqual(state["batches"], [])
        self.assertEqual(state["files"], {})
        self.assertIn("queued none", state["paused"]["reason"])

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
    def test_an_error_row_for_a_submitted_file_seen_late_does_not_pause(self):
        self.main()
        self.seed_history(["ok"] * 50)
        later = NOW + timedelta(minutes=30)
        self.finish(self.submitted[0], later, size=1.0)
        self.finish(self.submitted[0][:1], later, decision="Transcode error",
                    reason="Verify_Output: moov not first")
        self.main(now=later)  # the row ends the file; table3 does not show it yet
        self.assertIsNone(self.state()["paused"])
        late = copy.deepcopy(self.rows[self.submitted[0][0]])
        self.tdarr["errors"].insert(0, late)
        self.main(now=later + timedelta(minutes=15))
        self.assertIsNone(self.state()["paused"])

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
        self.assertFalse((self.dir / "state.json").exists())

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
        summary = [m for m in self.mails if "daily summary" in m["subject"]][-1]
        self.assertIn("Last batch submitted 2026-12-12T07:15", summary["text"])
        self.assertIn("Last run: submitted batch 1: 5 files", summary["text"])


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
        self.assertEqual(out[3], "missing")

    def fake_http(self, answers):
        def http(path, payload=None, raw=False):
            data = (payload or {}).get("data", {})
            if path == "/api/v2/get-nodes":
                return answers.get("nodes", FIXTURE["nodes"])
            if path == "/api/v2/client/status-tables":
                return answers.get(data["opts"]["table"], FIXTURE[data["opts"]["table"]])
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

    def test_an_unexpected_shape_is_unreachable(self):
        for answers in ({"nodes": [1]}, {"table3": [1]}, {"table1": "x"}, {"staged": {"a": 1}},
                        {"table3": {"array": ["x"]}}):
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


if __name__ == "__main__":
    unittest.main()
