#!/usr/bin/env python3
"""Tests for tdarr-watch.py: every threshold, the first-run baseline, one mail
per episode after two bad runs in a row, the all-clear after two clean runs, a
source that does not answer (or answers in part), the drift check, the state
file, and the time budget. The Tdarr API is a local HTTP server that answers
from tests/fixtures/tdarr-watch.json, and fake `ssh` and `gc` commands on PATH
stand in for the hosts and the mailbox. The tests write only inside their
temporary directories.
"""
import contextlib
import copy
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("tdarr_watch", ASSETS / "tdarr-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "tdarr-watch.json").read_text())
LIVE_WORKERS = set(FIXTURE["nodes"]["3XH8uXT"]["workers"])
NOW = datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc)
NOW_MS = 1797055200000
HOUR_MS = 3600 * 1000
MIN = timedelta(minutes=15)  # one run of the order
ROTATED = 1104466817  # the inode of Tdarr_Node_Log.txt.1 in the fixture
CURRENT = 1103294890  # the inode of Tdarr_Node_Log.txt


class Tdarr(BaseHTTPRequestHandler):
    """Answers like the Tdarr API, from the test's copy of the fixture."""
    answers = None
    down = False
    auth = False
    asked = []

    def log_message(self, *args):
        pass

    def reply(self, body):
        if Tdarr.down or Tdarr.auth:
            self.send_response(503 if Tdarr.down else 401)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        a = Tdarr.answers
        Tdarr.asked.append(self.path)
        self.reply({"/api/v2/status": a["status"], "/api/v2/get-nodes": a["nodes"]}
                   .get(self.path, {}))

    def do_POST(self):
        a = Tdarr.answers
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))["data"]
        if self.path == "/api/v2/cruddb":
            Tdarr.asked.append(data["collection"])
            self.reply({"StatisticsJSONDB": a["statistics"], "StagedJSONDB": a["staged"],
                        "SettingsGlobalJSONDB": a["globalsettings"]}[data["collection"]])
        else:  # status-tables: newest first, one page
            Tdarr.asked.append(data["opts"]["table"])
            rows = a[data["opts"]["table"]]
            sort = data["sorts"][0]["id"]
            rows = sorted(rows, key=lambda r: r.get(sort) or 0, reverse=True)
            self.reply({"array": rows[:data["pageSize"]], "totalCount": len(rows)})


class Watch(unittest.TestCase):
    """One city: a Tdarr server, the two hosts and human's mailbox, all fake."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Tdarr)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        Tdarr.answers, Tdarr.down, Tdarr.auth, Tdarr.asked = copy.deepcopy(FIXTURE), False, False, []
        self.a, self.follow, self.tick_pct, self.tick_ts = Tdarr.answers, True, True, True
        self.a["globalsettings"]["autoAcceptTranscodes"] = False
        self.a["globalsettings"]["stagedFileLimit"] = "1"
        self.a["nodes"]["3XH8uXT"]["workerLimits"]["transcodegpu"] = 0
        self.host("host", FIXTURE["kypris"])
        self.host("mother", FIXTURE["mother"])
        self.mails = self.root / "mails.jsonl"
        self.fake("ssh", "#!/bin/sh\n"
                         "host=$5\n"  # ssh -o BatchMode=yes -o ConnectTimeout=10 <host> <cmd>
                         f"d='{self.root}'\n"
                         "printf '%s' \"$6\" > \"$d/$host.cmd\"\n"
                         "cat \"$d/$host.out\"\n"
                         "exit $(cat \"$d/$host.rc\")\n")
        self.good_gc()
        patches = [patch.object(watch, "TDARR", f"http://127.0.0.1:{self.server.server_port}"),
                   patch.object(watch, "STATE", self.root / "state" / "tdarr-watch.json"),
                   patch.dict(watch.SOURCES, {"runtime": lambda limit: {
                       "uid_access": True, "hashes_match": True, "dependency_ok": True, "policy_approved": True,
                       "archive_age": 30, "free": 2_000_000_000_000,
                       "controller_at": getattr(self, "test_now", NOW).isoformat(), "job_end": None}}),
                   patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def good_gc(self):
        self.fake("gc", "#!/usr/bin/env python3\n"
                        "import json, sys\n"
                        f"log = '{self.mails}'\n"
                        "argv = sys.argv[1:]\n"
                        "key = argv[argv.index('--dedup') + 1]\n"
                        "seen = [json.loads(l)['key'] for l in open(log)] "
                        "if __import__('os').path.exists(log) else []\n"
                        "open(log, 'a').write(json.dumps({'argv': argv, 'key': key}) + '\\n')\n"
                        "print(json.dumps({'ok': True, 'already_done': key in seen}))\n")

    def bad_gc(self):
        self.fake("gc", "#!/bin/sh\necho 'gc: mail store busy' >&2\nexit 1\n")

    def fake(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o755)

    def host(self, name, out, rc=0):
        (self.root / f"{name}.out").write_text(out)
        (self.root / f"{name}.rc").write_text(str(rc))

    def command(self, name):
        return (self.root / f"{name}.cmd").read_text()

    def output(self, base, drop, parts):
        s = watch.sections(base)
        for name in drop:
            s.pop(name, None)
        s.update(parts)
        s["end"] = s.pop("end", [])  # @@end stays last
        if "end" in drop:
            del s["end"]
        return "".join(f"@@{k}\n" + "".join(f"{l}\n" for l in v) for k, v in s.items())

    def kypris(self, drop=(), rc=0, **parts):
        self.host("host", self.output(FIXTURE["kypris"], drop, parts), rc)

    def mother(self, drop=(), rc=0, **parts):
        self.host("mother", self.output(FIXTURE["mother"], drop, parts), rc)

    def seen(self, ms):
        """The node's lastSeenTime, fixed from now on (else it follows the clock)."""
        self.a["nodes"]["3XH8uXT"]["lastSeenTime"] = ms
        self.follow = False

    def run_watch(self, at=NOW, argv=()):
        self.test_now = at
        at_ms = int(at.timestamp() * 1000)
        node = self.a["nodes"].get("3XH8uXT", {})
        if self.follow and node:
            node["lastSeenTime"] = at_ms - 60000
        for wid, worker in node.get("workers", {}).items():
            if wid in LIVE_WORKERS and self.tick_ts:
                worker["statusTs"] = at_ms - 1500
            if wid in LIVE_WORKERS and self.tick_pct:
                worker["percentage"] = round(worker["percentage"] + 0.37, 2)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = watch.main(argv=list(argv), now=at)
        self.out, self.err = out.getvalue(), err.getvalue()
        self.assertNotIn("Traceback", self.err)
        return code

    def twice(self, at=NOW):
        """Two runs in a row (an episode opens on the second); the last code."""
        self.run_watch(at)
        return self.run_watch(at + MIN)

    def sent(self):
        """[(subject, text, key)] of every gc mail call so far."""
        if not self.mails.exists():
            return []
        calls = [json.loads(l)["argv"] for l in self.mails.read_text().splitlines()]
        return [(c[c.index("-s") + 1], c[c.index("-m") + 1], c[c.index("--dedup") + 1])
                for c in calls]

    def history(self, kind: str) -> list:
        return [(r["subject"], r["body"], r["key"])
                for file in (watch.STATE.parent / "attention").glob("*.jsonl")
                for r in map(json.loads, file.read_text().splitlines()) if r["kind"] == kind]

    def started(self):
        """A watch past its first run: baseline durable, no owner mail."""
        self.assertEqual(self.run_watch(), 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.history("tdarr-baseline")), 1)

    def subjects(self):
        return [s for s, _, _ in self.sent()]

    def state(self):
        return json.loads(watch.STATE.read_text())


class FirstRun(Watch):
    def test_saves_the_baseline_and_sends_one_summary(self):
        self.assertEqual(self.run_watch(), 0)
        [(subject, text, key)] = self.history("tdarr-baseline")
        self.assertEqual(self.sent(), [])
        self.assertEqual(subject, "Marble: Tdarr — watch started")
        self.assertIn("8 transcode errors now", text)
        self.assertIn("0 health errors now", text)
        self.assertIn("Failed to install import-fresh@3.3.1", text)
        self.assertTrue(key.startswith("tdarr-baseline-"))
        state = self.state()
        self.assertEqual(state["errors"]["transcode"]["count"], 8)
        self.assertEqual(state["node_log"], {"inode": CURRENT, "size": 5751424,
                                             "offset": 5745867})

    def test_a_healthy_city_sends_nothing_for_hours(self):
        """Live-shaped: thousands queued, two workers moving slowly, StagedJSONDB
        full of processing and queued:requireGPU jobs, auto-accept on."""
        self.started()
        for n in range(1, 13):  # three hours, no file finished after the first 10 minutes
            self.assertEqual(self.run_watch(NOW + n * MIN), 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.state()["episodes"], {})

    def test_checks_acceptance_even_when_nothing_waits(self):
        self.run_watch()
        self.assertIn("SettingsGlobalJSONDB", Tdarr.asked)

    def test_never_writes_the_secret_key_anywhere(self):
        self.a["staged"].append({"_id": "/media/a.mkv", "status": "transcodeSuccess",
                                 "start": NOW_MS})
        self.twice()
        self.assertIn("SettingsGlobalJSONDB", Tdarr.asked)
        self.assertNotIn("fixture-not-a-secret", watch.STATE.read_text())
        self.assertNotIn("fixture-not-a-secret", str(self.history("tdarr-baseline")) + self.out)

    def test_a_failed_baseline_record_is_tried_again(self):
        with patch("marble_core.adapters.gc_mail.GcMailNotifier.record", side_effect=OSError("full")):
            self.assertEqual(self.run_watch(), 1)
        self.assertNotIn("errors", self.state())
        self.run_watch(NOW + MIN)
        self.assertEqual(self.subjects(), ["Marble: operational history unavailable"])
        self.assertEqual(len(self.history("tdarr-baseline")), 1)


class Errors(Watch):
    def rise(self):
        self.a["statistics"]["table3Count"] = 10
        for n in (1, 2):
            self.a["table3"].append({"file": f"/media/movies/New{n}.mkv",
                                     "lastTranscodeDate": NOW_MS + n * 1000,
                                     "transcodeErrorReason": "pnpm add failed: EEXIST"})

    def test_only_a_complete_review_only_batch_is_local(self):
        self.started()
        self.rise()
        for row in self.a["table3"][-2:]:
            row["transcodeErrorReason"] = ("Reviewed media policy: Tdarr_Plugin_local_Policy_Production "
                                           "v1.0.0: [DP2:CONTENT:METADATA_AMBIGUOUS] review required")
        self.run_watch(NOW + MIN)
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.history("tdarr-review")), 1)
        self.assertEqual(self.state()["errors"]["transcode"]["count"], 10)
        self.a["statistics"]["table3Count"] += 2
        self.a["table3"].extend([dict(self.a["table3"][-1], lastTranscodeDate=NOW_MS + 3000),
                                 {"lastTranscodeDate": NOW_MS + 4000,
                                  "transcodeErrorReason": "[DP2:VERIFY:OUTPUT_INVALID] rejected"}])
        self.run_watch(NOW + 2 * MIN)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("OUTPUT_INVALID", self.sent()[0][1])

    def test_a_rise_names_the_new_messages_once_at_once(self):
        self.started()
        self.rise()
        self.run_watch(NOW + MIN)
        [(subject, text, key)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — transcode errors rose")
        self.assertIn("2 new transcode errors, 10 in all", text)
        self.assertIn("pnpm add failed: EEXIST (New2.mkv, New1.mkv)", text)
        self.assertNotIn("import-fresh", text)  # the old error is not news
        self.run_watch(NOW + 2 * MIN)
        self.assertEqual(len(self.sent()), 1)  # the new baseline holds

    def test_a_failed_mail_keeps_the_old_baseline(self):
        self.started()
        self.rise()
        self.bad_gc()
        self.assertEqual(self.run_watch(NOW + MIN), 1)
        self.assertEqual(self.state()["errors"]["transcode"]["count"], 8)
        self.good_gc()
        self.run_watch(NOW + 2 * MIN)
        [(subject, text, _)] = self.sent()
        self.assertIn("2 new transcode errors, 10 in all", text)
        self.assertEqual(self.state()["errors"]["transcode"]["count"], 10)

    def test_health_errors_count_too(self):
        self.started()
        self.a["statistics"]["table6Count"] = 1
        self.a["table6"].append({"file": "/media/a.mkv", "lastHealthCheckDate": NOW_MS})
        self.run_watch(NOW + MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — health errors rose"])

    def test_a_fall_lowers_the_baseline_silently(self):
        self.started()
        self.a["statistics"]["table3Count"] = 3
        self.run_watch(NOW + MIN)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.state()["errors"]["transcode"]["count"], 3)


class Workers(Watch):
    def worker(self, **fields):
        self.a["nodes"]["3XH8uXT"]["workers"] = {"w1": dict(
            {"file": "/media/tv/Long.mkv", "startTime": NOW_MS - HOUR_MS,
             "percentage": 40.0, "statusTs": NOW_MS - 60000}, **fields)}

    def test_a_worker_under_the_limits_is_quiet(self):
        self.started()
        self.worker()
        self.twice()
        self.assertEqual(self.sent(), [])

    def test_a_long_transcode_that_keeps_moving_is_quiet(self):
        self.started()
        self.a["nodes"]["3XH8uXT"]["workers"]["jaded-jay"]["startTime"] = NOW_MS - 30 * HOUR_MS
        for n in range(1, 9):
            self.run_watch(NOW + n * MIN)
        self.assertEqual(self.sent(), [])

    def test_a_percentage_that_stops_moving_for_an_hour(self):
        self.started()
        self.tick_pct = False  # statusTs still fresh: the node reports, ffmpeg is stuck
        for n in range(1, 4):
            self.run_watch(NOW + n * MIN)
        self.assertEqual(self.sent(), [])
        self.run_watch(NOW + timedelta(minutes=61))
        self.assertEqual(self.sent(), [])  # one bad run is not yet an episode
        self.run_watch(NOW + timedelta(minutes=76))
        self.assertEqual(self.sent(), [])
        [(subject, text, _), _] = self.history("tdarr-delay")  # both workers
        self.assertEqual(subject, "Marble: Tdarr — worker making no progress")
        self.assertIn("has stayed at 68.93% for 76 minutes, on S02E01.mkv", text)

    def test_a_worker_status_older_than_30_minutes(self):
        self.started()
        self.worker(statusTs=NOW_MS - 31 * 60000)
        self.run_watch()
        self.assertEqual(self.sent(), [])
        self.run_watch(NOW + MIN)
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — worker stopped reporting")
        self.assertIn("LovingKypris worker w1 has sent no status for 46 minutes", text)

    def test_a_status_at_29_minutes_is_quiet(self):
        self.started()
        self.worker(statusTs=NOW_MS - 29 * 60000)
        self.run_watch()
        self.assertEqual(self.sent(), [])


class Staged(Watch):
    def test_jobs_in_flight_are_quiet_with_auto_accept_on(self):
        """The fixture's live rows: processing and queued:requireGPU with an old
        `start`, no createdAt."""
        self.started()
        self.assertTrue(any(e["status"] == "processing" for e in self.a["staged"]))
        self.assertTrue(any(e["status"].startswith("queued:") for e in self.a["staged"]))
        self.run_watch(NOW + 12 * MIN)
        self.run_watch(NOW + 13 * MIN)
        self.assertEqual(self.sent(), [])

    def test_unsafe_acceptance_pages_on_first_sample_and_only_once(self):
        self.started()
        self.a["globalsettings"]["autoAcceptTranscodes"] = True
        self.run_watch(NOW + MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — Tdarr acceptance setting"])
        self.run_watch(NOW + 2 * MIN)
        self.assertEqual(len(self.sent()), 1)

    def test_a_finished_file_waiting_while_auto_accept_is_on(self):
        self.started()
        self.a["globalsettings"]["autoAcceptTranscodes"] = True
        self.a["staged"].append({"_id": "/media/tv/A.mkv", "status": "transcodeSuccess",
                                 "start": NOW_MS - 60000})
        self.twice()
        sent = {subject: text for subject, text, _ in self.sent()}
        self.assertIn("Marble: Tdarr — Tdarr acceptance setting", sent)
        self.assertIn("1 finished file waits in staging", sent["Marble: Tdarr — staged file while auto-accept is on"])

    def test_a_file_waiting_for_review_over_2_hours(self):
        self.started()
        self.a["globalsettings"]["autoAcceptTranscodes"] = False
        # started 3 hours ago, but a long transcode is no wait: the wait starts now
        self.a["staged"].append({"_id": "/media/tv/A.mkv", "status": "requireReview",
                                 "start": NOW_MS - 3 * HOUR_MS})
        self.twice()
        self.assertEqual(self.sent(), [])
        self.twice(NOW + timedelta(hours=2, minutes=1))
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — staged file waiting")
        self.assertIn("A.mkv (needs review) has waited 2 hours", text)

    def test_a_rerun_job_waits_from_its_new_start(self):
        self.started()
        self.a["globalsettings"]["autoAcceptTranscodes"] = False
        entry = {"_id": "/media/tv/A.mkv", "status": "conditionsMet", "start": NOW_MS}
        self.a["staged"].append(entry)
        self.run_watch()
        entry["start"] = NOW_MS + 2 * HOUR_MS  # requeued and run again
        self.twice(NOW + timedelta(hours=2, minutes=30))
        self.assertEqual(self.sent(), [])


class Node(Watch):
    def test_drained_or_single_worker_is_allowed(self):
        node = self.a["nodes"]["3XH8uXT"]
        node["workerLimits"]["transcodecpu"] = 0
        data = {"tdarr": {"nodes": {"node": node}}}
        self.assertNotIn("node-limits", {f.id for f in watch.check_node(data, {}, NOW)})
        node["workerLimits"]["transcodegpu"] = 1
        self.assertNotIn("node-limits", {f.id for f in watch.check_node(data, {}, NOW)})
        node["workerLimits"]["transcodecpu"] = 1
        self.assertIn("node-limits", {f.id for f in watch.check_node(data, {}, NOW)})

    def test_the_node_is_missing(self):
        self.started()
        self.follow = False
        del self.a["nodes"]["3XH8uXT"]
        self.twice()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node missing"])

    def test_the_midnight_node_update_does_not_mail(self):
        self.started()
        node = self.a["nodes"].pop("3XH8uXT")
        self.run_watch(NOW + MIN)
        self.a["nodes"]["3XH8uXT"] = node
        self.kypris(drop=("now", "stat", "bad", "plugins"), **{"node-rc": ["125"]})
        self.run_watch(NOW + 2 * MIN)
        self.kypris()
        self.run_watch(NOW + 3 * MIN)
        self.run_watch(NOW + 4 * MIN)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.state()["episodes"], {})

    def test_the_node_was_last_seen_over_5_minutes_ago(self):
        self.started()
        self.seen(NOW_MS - 6 * 60000)
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — node not seen")
        self.assertIn("21 minutes ago", text)

    def test_changed_worker_limits(self):
        self.started()
        self.a["nodes"]["3XH8uXT"]["workerLimits"]["healthcheckcpu"] = 2
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — node worker limits changed")
        self.assertIn("healthcheckcpu is 2, expected 0", text)


class Queue(Watch):
    def test_queued_with_no_worker_and_no_completion_for_2_hours(self):
        self.started()
        self.a["nodes"]["3XH8uXT"]["workers"] = {}
        self.a["statistics"]["table1Count"] = 4
        self.a["table2"][0]["lastTranscodeDate"] = NOW_MS - 3 * HOUR_MS
        self.twice()
        self.assertEqual(self.sent(), [])
        [(subject, text, _)] = self.history("tdarr-delay")
        self.assertEqual(subject, "Marble: Tdarr — queue stalled")
        self.assertIn("4 files wait in the transcode queue", text)
        self.assertIn("finished 3 hours ago", text)
        self.twice(NOW + timedelta(hours=24))
        self.assertEqual(self.subjects(), ["Marble: Tdarr — queue stalled"])

    def test_moving_workers_keep_a_long_backlog_quiet(self):
        self.started()
        self.a["table2"][0]["lastTranscodeDate"] = NOW_MS - 5 * HOUR_MS
        self.twice(NOW + MIN)
        self.assertEqual(self.sent(), [])

    def test_workers_that_stopped_moving_do_not_hold_it(self):
        self.started()
        self.tick_pct = self.tick_ts = False
        self.twice(NOW + timedelta(hours=2, minutes=15))
        self.assertIn("Marble: Tdarr — queue stalled", [r[0] for r in self.history("tdarr-delay")])

    def test_queued_with_a_recent_completion_is_quiet(self):
        self.started()
        self.a["nodes"]["3XH8uXT"]["workers"] = {}
        self.twice()
        self.assertEqual(self.sent(), [])

    def test_an_empty_queue_is_quiet_however_old_the_last_file(self):
        self.started()
        self.a["nodes"]["3XH8uXT"]["workers"] = {}
        self.a["statistics"]["table1Count"] = 0
        self.a["table2"][0]["lastTranscodeDate"] = NOW_MS - 30 * HOUR_MS
        self.twice()
        self.assertEqual(self.sent(), [])


class NodeLog(Watch):
    OLD = ["5734717:[2026-12-11T16:29:17.751] [ERROR] old Failed to install x",
           "5745867:[2026-12-11T20:13:09.454] [ERROR] old Failed to install x"]

    def test_new_install_failures_after_the_saved_offset(self):
        self.started()
        self.kypris(stat=[f"{CURRENT} 5760000"], bad=self.OLD + [
            "5755000:[2026-12-12T06:55:00.001] [ERROR] Tdarr_Node - pnpm add y: ENOENT"])
        self.run_watch(NOW + MIN)
        [(subject, text, key)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — node log errors")
        self.assertIn("1 new error line", text)
        self.assertIn("pnpm add y: ENOENT", text)
        self.assertNotIn("old Failed", text)
        self.assertEqual(key, f"tdarr-node-log-{CURRENT}-5755000")
        self.run_watch(NOW + 2 * MIN)
        self.assertEqual(len(self.sent()), 1)

    def test_a_line_in_the_same_second_or_the_repeated_dst_hour_counts(self):
        self.started()
        self.kypris(stat=[f"{CURRENT} 5760000"], bad=self.OLD + [
            "5746000:[2026-12-11T20:13:09.900] [ERROR] same second ENOENT",
            "5747000:[2026-12-11T19:30:00.000] [ERROR] clock turned back EEXIST"])
        self.run_watch(NOW + MIN)
        [(_, text, _)] = self.sent()
        self.assertIn("2 new error lines", text)
        self.assertIn("same second ENOENT", text)
        self.assertIn("clock turned back EEXIST", text)

    def test_a_rotated_log_reads_the_rest_of_the_old_file_and_all_of_the_new(self):
        self.started()
        self.kypris(stat=["1105000000 4000"], stat1=[f"{CURRENT} 10485700"],
                    bad1=self.OLD + ["10485000:[2026-12-12T06:50:00.000] [ERROR] before ENOENT"],
                    bad=["1200:[2026-12-12T06:58:00.000] [ERROR] after EEXIST"])
        self.run_watch(NOW + MIN)
        [(_, text, key)] = self.sent()
        self.assertIn("2 new error lines", text)
        self.assertIn("before ENOENT", text)
        self.assertIn("after EEXIST", text)
        self.assertNotIn("old Failed", text)
        self.assertEqual(key, "tdarr-node-log-1105000000-1200")

    def test_a_failed_mail_keeps_the_old_offset(self):
        self.started()
        self.kypris(stat=[f"{CURRENT} 5760000"], bad=self.OLD + [
            "5755000:[2026-12-12T06:55:00.001] [ERROR] Tdarr_Node - pnpm add y: ENOENT"])
        self.bad_gc()
        self.assertEqual(self.run_watch(NOW + MIN), 1)
        self.assertEqual(self.state()["node_log"]["offset"], 5745867)
        self.good_gc()
        self.run_watch(NOW + 2 * MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node log errors"])

    def test_no_plugin_download_for_3_hours(self):
        self.started()
        self.kypris(plugins=["[2026-12-12T03:59:00.000] [INFO] Finished downloading plugins"])
        self.twice()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node plugins not updated"])

    def test_a_download_under_3_hours_is_quiet(self):
        self.started()
        self.kypris(plugins=["[2026-12-12T04:01:00.000] [INFO] Finished downloading plugins"])
        self.twice()
        self.assertEqual(self.sent(), [])

    def test_no_plugin_line_at_all_is_unknown_not_stale(self):
        self.started()
        self.kypris(plugins=[])
        self.twice()
        self.assertEqual(self.sent(), [])

    def test_the_plugin_line_is_read_from_the_rotated_log_too(self):
        watch.fetch_kypris(20)
        self.assertIn(f"cat {watch.NODE_LOG}.1 {watch.NODE_LOG}", self.command("host"))

    def test_a_stopped_node_container(self):
        self.started()
        self.kypris(drop=("now", "stat", "stat1", "bad", "bad1", "plugins"),
                    **{"node-rc": ["125"]})
        self.run_watch()
        self.assertEqual(self.sent(), [])  # a restart is one run
        self.run_watch(NOW + MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node log unreadable"])
        self.assertIn("exited 125", self.sent()[0][1])


class PartialAnswers(Watch):
    """A host-side timeout, a non-zero exit or a missing section is never data."""

    def open_plugins_episode(self):
        self.started()
        self.kypris(plugins=["[2026-12-12T03:59:00.000] [INFO] Finished downloading plugins"])
        self.twice()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node plugins not updated"])

    def test_a_host_timeout_does_not_clear_or_fire(self):
        self.open_plugins_episode()
        self.host("host", "@@now\n2026-12-12T07:00:00\n@@stat\n", rc=124)
        self.twice(NOW + 2 * MIN)
        self.assertEqual(self.subjects()[1:], ["Marble: Tdarr — cannot reach kypris"])
        self.assertIn("exit 124", self.sent()[-1][1])
        self.assertIn("node-plugins", self.state()["episodes"])

    def test_any_non_zero_exit_is_unreachable(self):
        self.started()
        self.host("host", FIXTURE["kypris"], rc=1)
        self.twice()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — cannot reach kypris"])

    def test_an_answer_with_no_end_is_unreachable(self):
        self.started()
        self.kypris(drop=("end",))
        self.twice()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — cannot reach kypris"])

    def test_a_missing_section_skips_the_check_and_keeps_its_episode(self):
        self.open_plugins_episode()
        self.kypris(drop=("now",))
        self.twice(NOW + 2 * MIN)
        self.twice(NOW + 4 * MIN)
        self.assertEqual(len(self.sent()), 1)  # no all-clear, no node-log-unreadable
        self.assertIn("node-plugins", self.state()["episodes"])


class Space(Watch):
    def test_jellyfin_transcode_over_80_percent(self):
        self.started()
        self.host("mother", FIXTURE["mother"].replace("6291456     0   6291456       0%",
                                                      "6291456 5300000 991456      85%"))
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — Jellyfin transcode space")
        self.assertIn("85% full", text)

    def test_a_jellyfin_restart_does_not_mail(self):
        self.started()
        self.mother(transcode=[])
        self.run_watch()
        self.mother()
        self.twice(NOW + MIN)
        self.assertEqual(self.sent(), [])

    def test_80_percent_is_quiet(self):
        self.started()
        self.host("mother", FIXTURE["mother"].replace("6291456     0   6291456       0%",
                                                      "6291456 5033165 1258291      80%"))
        self.twice()
        self.assertEqual(self.sent(), [])

    def test_nas_free_under_10_percent(self):
        self.started()
        self.host("mother", FIXTURE["mother"].replace(
            "16870539264 9573085808 7297453456      57%",
            "16870539264 15520000000 1350539264      92%"))
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — NAS space")
        self.assertIn("8.0% free", text)


class Drift(Watch):
    REPORT = ["Tdarr drift check: DRIFT",
              "  DRIFT settings global.json /autoAcceptTranscodes: git true live false",
              "  DRIFT file run-tdarr.sh: git 0123456789ab live ba9876543210",
              "  INFO  image server: id changed", ""]

    def test_drift_mails_the_first_report_lines(self):
        self.started()
        self.mother(**{"drift-rc": ["1"], "drift": self.REPORT})
        self.run_watch()
        self.assertEqual(self.sent(), [])
        self.run_watch(NOW + MIN)
        [(subject, text, key)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — Tdarr config drift")
        self.assertIn("found 2 differences", text)
        self.assertIn("DRIFT settings global.json /autoAcceptTranscodes: git true live false",
                      text)
        self.assertIn("DRIFT file run-tdarr.sh", text)
        self.assertNotIn("INFO", text)
        self.assertEqual(key, f"tdarr-drift-{int(NOW.timestamp())}")

    def test_exit_2_is_its_own_episode(self):
        self.started()
        self.mother(**{"drift-rc": ["2"], "drift": [
            "error: SourceError: GET /api/v2/get-nodes: timed out"]})
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — Tdarr drift check cannot run")
        self.assertIn("exited 2", text)
        self.assertIn("SourceError: GET /api/v2/get-nodes", text)

    def test_a_missing_script(self):
        self.started()
        self.mother(**{"drift-rc": ["missing"]}, drop=("drift",))
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — Tdarr drift check cannot run")
        self.assertIn("drift-check.py is not on mother", text)

    def test_one_failed_run_does_not_mail(self):
        self.started()
        self.mother(**{"drift-rc": ["2"], "drift": ["error: x"]})
        self.run_watch()
        self.mother()
        self.twice(NOW + MIN)
        self.assertEqual(self.sent(), [])

    def test_the_mother_command_runs_the_drift_check_under_timeout(self):
        watch.fetch_mother(80)
        command = self.command("mother")
        self.assertTrue(command.startswith("timeout --kill-after=5 75 bash -c "), command)
        self.assertIn(f"cd {watch.DOCKER_DIR} && timeout 60 python3 tdarr/drift-check.py "
                      f"--node-ssh \"\"", command)

    def test_a_short_share_shortens_the_drift_check(self):
        watch.fetch_mother(40)
        self.assertIn("timeout 25 python3 tdarr/drift-check.py", self.command("mother"))

    def test_no_time_for_the_drift_check_skips_it(self):
        self.started()
        self.mother(**{"drift-rc": ["2"], "drift": ["error: x"]})
        self.twice()
        self.mother(**{"drift-rc": ["skipped"]}, drop=("drift",))
        self.twice(NOW + 2 * MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — Tdarr drift check cannot run"])
        self.assertIn("drift-check", self.state()["episodes"])


class Episodes(Watch):
    def stale(self):
        self.seen(NOW_MS - 10 * 60000)

    def test_one_mail_per_episode_then_an_all_clear(self):
        self.started()
        self.stale()
        self.run_watch()
        self.assertEqual(self.sent(), [])
        for n in (1, 2, 3):
            self.run_watch(NOW + n * MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node not seen"])
        first_key = self.sent()[0][2]
        self.assertEqual(first_key, f"tdarr-node-stale-{int(NOW.timestamp())}")
        self.follow = True
        self.run_watch(NOW + 4 * MIN)
        self.assertEqual(len(self.sent()), 1)  # one clean run is not yet the end
        self.run_watch(NOW + 5 * MIN)
        self.assertEqual(len(self.sent()), 1)
        [(subject, text, key)] = self.history("tdarr-recovery")
        self.assertEqual(subject, "[silent] Marble: Tdarr — node not seen is fine again")
        self.assertIn("It lasted 75 minutes", text)
        self.assertEqual(key, first_key + "-clear")
        self.assertEqual(self.state()["episodes"], {})

    def test_a_bad_run_between_clean_ones_keeps_the_episode(self):
        self.started()
        self.stale()
        self.twice()
        self.seen(NOW_MS + 30 * 60000)
        self.run_watch(NOW + 2 * MIN)
        self.seen(NOW_MS)
        self.run_watch(NOW + 3 * MIN)
        self.seen(NOW_MS + 60 * 60000)
        self.run_watch(NOW + 4 * MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node not seen"])

    def test_a_new_episode_mails_again_with_a_new_key(self):
        self.test_one_mail_per_episode_then_an_all_clear()
        self.seen(NOW_MS)
        self.twice(NOW + timedelta(hours=2))
        subject, _, key = self.sent()[-1]
        self.assertEqual(subject, "Marble: Tdarr — node not seen")
        self.assertEqual(key, f"tdarr-node-stale-{int((NOW + timedelta(hours=2)).timestamp())}")

    def test_a_failed_mail_is_tried_again_next_run(self):
        self.started()
        self.stale()
        self.run_watch()
        self.bad_gc()
        self.assertEqual(self.run_watch(NOW + MIN), 1)
        self.assertIn("node-stale: cannot mail: gc: mail store busy", self.err)
        self.assertFalse(self.state()["episodes"]["node-stale"]["alerted"])
        self.good_gc()
        self.run_watch(NOW + 2 * MIN)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node not seen"])


class Unreachable(Watch):
    def test_the_0504_tdarr_self_update_does_not_mail(self):
        self.started()
        Tdarr.down = True
        self.run_watch(NOW + MIN)
        Tdarr.down = False
        self.twice(NOW + 2 * MIN)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.state()["episodes"], {})

    def test_a_down_tdarr_is_its_own_episode_and_keeps_the_others(self):
        self.started()
        self.seen(NOW_MS - 10 * 60000)
        self.twice()
        Tdarr.down = True
        self.assertEqual(self.twice(NOW + 2 * MIN), 0)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node not seen",
                                           "Marble: Tdarr — cannot reach tdarr"])
        self.assertIn("cannot reach the Tdarr server on mother", self.sent()[-1][1])
        self.assertIn("node-stale", self.state()["episodes"])  # an outage is not a recovery
        self.run_watch(NOW + 4 * MIN)
        self.assertEqual(len(self.sent()), 2)
        Tdarr.down = False
        self.seen(NOW_MS + 90 * 60000)
        self.twice(NOW + 5 * MIN)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(sorted(x[0] for x in self.history("tdarr-recovery")), [
            "[silent] Marble: Tdarr — cannot reach tdarr is fine again",
            "[silent] Marble: Tdarr — node not seen is fine again"])

    def test_an_api_that_asks_for_auth(self):
        self.started()
        Tdarr.auth = True
        self.twice()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — Tdarr API needs auth")
        self.assertIn("HTTP 401", text)

    def test_a_host_ssh_refuses(self):
        self.started()
        self.host("host", "", rc=255)
        self.assertEqual(self.twice(), 0)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — cannot reach kypris"])

    def test_mother_refuses_but_tdarr_still_runs(self):
        self.started()
        self.host("mother", "", rc=255)
        self.seen(NOW_MS - 10 * 60000)
        self.twice()
        self.assertEqual(sorted(self.subjects()), ["Marble: Tdarr — cannot reach mother",
                                                   "Marble: Tdarr — node not seen"])


class StateFile(Watch):
    def write(self, text):
        watch.STATE.parent.mkdir(parents=True, exist_ok=True)
        watch.STATE.write_text(text)

    def test_episodes_as_a_list_is_reset_logged_and_kept(self):
        self.started()
        state = self.state()
        state["episodes"] = []
        self.write(json.dumps(state))
        self.assertEqual(self.run_watch(NOW + MIN), 0)
        self.assertIn("episodes is not an object", self.err)
        self.assertIn('"episodes": []', watch.STATE.with_suffix(".json.bad").read_text())
        self.assertEqual(self.state()["errors"]["transcode"]["count"], 8)  # the rest stays
        self.assertEqual(self.sent(), [])

    def test_an_episode_without_since_is_dropped(self):
        self.started()
        state = self.state()
        state["episodes"] = {"node-stale": {"alerted": True}, "nas-space": "x"}
        self.write(json.dumps(state))
        self.assertEqual(self.run_watch(NOW + MIN), 0)
        self.assertIn("2 bad entries in episodes", self.err)
        self.assertEqual(self.state()["episodes"], {})

    def test_wrong_types_elsewhere(self):
        self.started()
        state = self.state()
        state["errors"]["transcode"] = {"count": "8"}
        state["node_log"] = {"inode": "x"}
        state["workers"] = {"jaded-jay": {"moved": 5}}
        self.write(json.dumps(state))
        self.assertEqual(self.run_watch(NOW + MIN), 0)
        self.assertIn("1 bad entry in errors", self.err)
        self.assertIn("node_log has the wrong shape", self.err)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — error baseline lost"])

    def test_not_json(self):
        self.write("{not json")
        self.assertEqual(self.run_watch(), 0)
        self.assertIn("not JSON", self.err)
        self.assertEqual(watch.STATE.with_suffix(".json.bad").read_text(), "{not json")
        self.assertEqual(self.subjects(), ["Marble: Tdarr — error baseline lost"])

    def test_a_dry_run_keeps_no_copy(self):
        self.write("[]")
        self.run_watch(argv=["--dry-run"])
        self.assertIn("not a JSON object", self.err)
        self.assertFalse(watch.STATE.with_suffix(".json.bad").exists())


class RuntimeChecks(unittest.TestCase):
    def test_skipped_runs_are_counted_and_expire(self):
        state = {}
        watch.record_run(state, NOW - timedelta(hours=25), ["old"])
        watch.record_run(state, NOW - MIN, ["source:mother:time-budget"] * 2)
        watch.record_run(state, NOW, [])
        summary = watch.skip_summary(state, NOW)
        self.assertEqual(summary["runs"], 2)
        self.assertEqual(summary["reasons"], {"source:mother:time-budget": 1})
        self.assertEqual(summary["coverage"]["observed_span_seconds"], int(MIN.total_seconds()))
        self.assertEqual(summary["coverage"]["end_gap_seconds"], 0)
        self.assertEqual(summary["coverage"]["gaps_over_20m"], 1)

    def test_skip_summary_shows_missing_window_edges_and_internal_gaps(self):
        state = {}
        for minutes in (60, 45, 10):
            watch.record_run(state, NOW - timedelta(minutes=minutes), [])
        coverage = watch.skip_summary(state, NOW)["coverage"]
        self.assertEqual(coverage["start_gap_seconds"], 23 * 3600)
        self.assertEqual(coverage["end_gap_seconds"], 600)
        self.assertEqual(coverage["max_gap_seconds"], 23 * 3600)
        self.assertEqual(coverage["gaps_over_20m"], 2)
        self.assertEqual(watch.skip_summary({}, NOW)["coverage"]["max_gap_seconds"], 86400)

    def test_runtime_requires_fresh_independent_evidence(self):
        runtime = {"uid_access": True, "hashes_match": True, "dependency_ok": True, "policy_approved": True,
                   "archive_age": 30, "free": 2_000_000_000_000,
                   "controller_at": NOW.isoformat(), "job_end": NOW_MS - 60000,
                   "report_match": False}
        self.assertEqual(watch.check_runtime({"runtime": runtime}, {}, NOW), [])
        self.assertEqual([f.id for f in watch.check_runtime(
            {"runtime": dict(runtime, route_held=True)}, {}, NOW)], ["runtime-route-held"])
        runtime.update(uid_access=False, hashes_match=False, dependency_ok=False, policy_approved=False,
                       archive_age=5401, free=1, controller_at=(NOW - 46 * MIN).isoformat(),
                       job_end=NOW_MS - 31 * 60000)
        ids = {f.id for f in watch.check_runtime({"runtime": runtime}, {}, NOW)}
        self.assertEqual(ids, {"runtime-uid_access", "runtime-hashes_match", "runtime-dependency_ok", "runtime-policy_approved",
                               "runtime-archive", "runtime-budget", "runtime-controller", "runtime-report"})
        runtime["report_match"] = True
        self.assertNotIn("runtime-report", {f.id for f in watch.check_runtime({"runtime": runtime}, {}, NOW)})

    def test_unknown_acceptance_is_not_safe(self):
        for value in (None, True):
            findings = watch.check_acceptance({"tdarr": {"auto_accept": value, "stage_limit": "1", "staged": []}}, {}, NOW)
            self.assertEqual([f.id for f in findings], ["acceptance-setting"])
        self.assertEqual(watch.check_acceptance({"tdarr": {"auto_accept": False, "stage_limit": "1", "staged": []}}, {}, NOW), [])
        for limit in (None, 0, 100):
            findings = watch.check_acceptance({"tdarr": {"auto_accept": False, "stage_limit": limit}}, {}, NOW)
            self.assertEqual([f.id for f in findings], ["stage-limit"])


class Budget(Watch):
    def record(self):
        limits = {}
        for name, fetch in list(watch.SOURCES.items()):
            def recorder(limit, name=name, fetch=fetch):
                limits[name] = limit
                return fetch(limit)
            self.enterContext(patch.dict(watch.SOURCES, {name: recorder}))
        return limits

    def test_each_source_gets_its_share_of_the_time_left(self):
        limits = self.record()
        with patch.object(watch, "time_left", return_value=140):
            self.run_watch()
        self.assertEqual(limits, {"tdarr": 12.5, "kypris": 100 / 7, "mother": 50, "runtime": 55})
        self.assertTrue(self.command("host").startswith("timeout --kill-after=5 "))
        self.assertTrue(self.command("mother").startswith("timeout --kill-after=5 45 bash -c "))

    def test_a_short_run_skips_sources_and_keeps_their_episodes(self):
        self.started()
        self.host("mother", "", rc=255)
        self.twice()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — cannot reach mother"])
        with patch.object(watch, "time_left", return_value=44):
            self.twice(NOW + 2 * MIN)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("unreachable-mother", self.state()["episodes"])
        for source in ("tdarr", "kypris", "mother"):
            self.assertIn(f"source {source} skipped", self.err)


class DryRun(Watch):
    def test_prints_the_mails_and_writes_nothing(self):
        self.assertEqual(self.run_watch(argv=["--dry-run"]), 0)
        self.assertIn("would record: Marble: Tdarr — watch started", self.out)
        self.assertIn("open problems: none", self.out)
        self.assertFalse(watch.STATE.exists())
        self.assertEqual(self.sent(), [])


class Order(unittest.TestCase):
    def test_the_order_runs_the_script_every_15_minutes_with_no_model(self):
        order = tomllib.loads((CITY / "orders" / "tdarr-watch.toml").read_text())["order"]
        self.assertEqual((order["trigger"], order["interval"], order["exec"], order["timeout"]),
                         ("cooldown", "15m", "assets/tdarr-watch.py", "240s"))
        self.assertNotIn("formula", order)
        self.assertTrue(os.access(ASSETS / "tdarr-watch.py", os.X_OK))

    def test_the_shares_and_the_mails_fit_the_order(self):
        worst = sum(cap for _, _, cap in watch.SHARES) + watch.MAIL_RESERVE
        self.assertLessEqual(worst, watch.ORDER_TIMEOUT - 10)


if __name__ == "__main__":
    unittest.main()
