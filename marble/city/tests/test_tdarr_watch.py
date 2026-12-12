#!/usr/bin/env python3
"""Tests for tdarr-watch.py: every threshold, the first-run baseline, one mail
per episode, the all-clear, and a source that does not answer. The Tdarr API is
a local HTTP server that answers from tests/fixtures/tdarr-watch.json, and fake
`ssh` and `gc` commands on PATH stand in for the hosts and the mailbox. The
tests write only inside their temporary directories.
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
NOW = datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc)
NOW_MS = 1797055200000
HOUR_MS = 3600 * 1000


class Tdarr(BaseHTTPRequestHandler):
    """Answers like the Tdarr API, from the test's copy of the fixture."""
    answers = None
    down = False

    def log_message(self, *args):
        pass

    def reply(self, body):
        if Tdarr.down:
            self.send_response(503)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        a = Tdarr.answers
        self.reply({"/api/v2/status": a["status"], "/api/v2/get-nodes": a["nodes"]}
                   .get(self.path, {}))

    def do_POST(self):
        a = Tdarr.answers
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))["data"]
        if self.path == "/api/v2/cruddb":
            self.reply({"StatisticsJSONDB": a["statistics"], "StagedJSONDB": a["staged"],
                        "SettingsGlobalJSONDB": a["globalsettings"]}[data["collection"]])
        else:  # status-tables: newest first, one page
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
        Tdarr.answers, Tdarr.down = copy.deepcopy(FIXTURE), False
        self.a, self.follow = Tdarr.answers, True
        self.host("host", FIXTURE["kypris"])
        self.host("mother", FIXTURE["mother"])
        self.mails = self.root / "mails.jsonl"
        self.fake("ssh", "#!/bin/sh\n"
                         "host=$5\n"  # ssh -o BatchMode=yes -o ConnectTimeout=10 <host> <cmd>
                         f"d='{self.root}'\n"
                         "cat \"$d/$host.out\"\n"
                         "exit $(cat \"$d/$host.rc\")\n")
        self.fake("gc", "#!/usr/bin/env python3\n"
                        "import json, sys\n"
                        f"log = '{self.mails}'\n"
                        "argv = sys.argv[1:]\n"
                        "key = argv[argv.index('--dedup') + 1]\n"
                        "seen = [json.loads(l)['key'] for l in open(log)] "
                        "if __import__('os').path.exists(log) else []\n"
                        "open(log, 'a').write(json.dumps({'argv': argv, 'key': key}) + '\\n')\n"
                        "print(json.dumps({'ok': True, 'already_done': key in seen}))\n")
        patches = [patch.object(watch, "TDARR", f"http://127.0.0.1:{self.server.server_port}"),
                   patch.object(watch, "STATE", self.root / "state" / "tdarr-watch.json"),
                   patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o755)

    def host(self, name, out, rc=0):
        (self.root / f"{name}.out").write_text(out)
        (self.root / f"{name}.rc").write_text(str(rc))

    def kypris(self, **parts):
        s = watch.sections(FIXTURE["kypris"])
        s.update(parts)
        self.host("host", "".join(f"@@{k}\n" + "".join(f"{l}\n" for l in v)
                                  for k, v in s.items()))

    def seen(self, ms):
        """The node's lastSeenTime, fixed from now on (else it follows the clock)."""
        self.a["nodes"]["3XH8uXT"]["lastSeenTime"] = ms
        self.follow = False

    def run_watch(self, at=NOW, argv=()):
        if self.follow:
            self.a["nodes"]["3XH8uXT"]["lastSeenTime"] = int(at.timestamp() * 1000) - 60000
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = watch.main(argv=list(argv), now=at)
        self.out, self.err = out.getvalue(), err.getvalue()
        self.assertNotIn("Traceback", self.err)
        return code

    def sent(self):
        """[(subject, text, key)] of every gc mail call so far."""
        if not self.mails.exists():
            return []
        calls = [json.loads(l)["argv"] for l in self.mails.read_text().splitlines()]
        return [(c[c.index("-s") + 1], c[c.index("-m") + 1], c[c.index("--dedup") + 1])
                for c in calls]

    def started(self):
        """A watch past its first run: the baseline is saved and mailed."""
        self.assertEqual(self.run_watch(), 0)
        self.assertEqual(len(self.sent()), 1)
        self.mails.unlink()

    def subjects(self):
        return [s for s, _, _ in self.sent()]


class FirstRun(Watch):
    def test_saves_the_baseline_and_sends_one_summary(self):
        self.assertEqual(self.run_watch(), 0)
        [(subject, text, key)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — watch started")
        self.assertIn("8 transcode errors now", text)
        self.assertIn("0 health errors now", text)
        self.assertIn("Failed to install import-fresh@3.3.1", text)
        self.assertTrue(key.startswith("tdarr-baseline-"))
        state = json.loads(watch.STATE.read_text())
        self.assertEqual(state["errors"]["transcode"]["count"], 8)
        self.assertEqual(state["node_log"]["last_bad"], "2026-12-11T20:13:09")

    def test_a_healthy_city_sends_nothing_after_the_first_run(self):
        self.started()
        self.assertEqual(self.run_watch(NOW + timedelta(minutes=15)), 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(json.loads(watch.STATE.read_text())["episodes"], {})

    def test_never_writes_the_secret_key_anywhere(self):
        self.run_watch()
        self.assertNotIn("fixture-not-a-secret", watch.STATE.read_text())
        self.assertNotIn("fixture-not-a-secret", self.mails.read_text() + self.out)


class Errors(Watch):
    def test_a_rise_names_the_new_messages_once(self):
        self.started()
        self.a["statistics"]["table3Count"] = 10
        for n in (1, 2):
            self.a["table3"].append({"file": f"/media/movies/New{n}.mkv",
                                     "lastTranscodeDate": NOW_MS + n * 1000,
                                     "transcodeErrorReason": "pnpm add failed: EEXIST"})
        self.run_watch(NOW + timedelta(minutes=15))
        [(subject, text, key)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — transcode errors rose")
        self.assertIn("2 new transcode errors, 10 in all", text)
        self.assertIn("pnpm add failed: EEXIST (New2.mkv, New1.mkv)", text)
        self.assertNotIn("import-fresh", text)  # the old error is not news
        self.run_watch(NOW + timedelta(minutes=30))
        self.assertEqual(len(self.sent()), 1)  # the new baseline holds

    def test_health_errors_count_too(self):
        self.started()
        self.a["statistics"]["table6Count"] = 1
        self.a["table6"].append({"file": "/media/a.mkv", "lastHealthCheckDate": NOW_MS})
        self.run_watch(NOW + timedelta(minutes=15))
        self.assertEqual(self.subjects(), ["Marble: Tdarr — health errors rose"])

    def test_a_fall_lowers_the_baseline_silently(self):
        self.started()
        self.a["statistics"]["table3Count"] = 3
        self.run_watch(NOW + timedelta(minutes=15))
        self.assertEqual(self.sent(), [])
        self.assertEqual(json.loads(watch.STATE.read_text())["errors"]["transcode"]["count"], 3)


class Workers(Watch):
    def worker(self, **fields):
        self.a["nodes"]["3XH8uXT"]["workers"] = {"w1": dict(
            {"file": "/media/tv/Long.mkv", "startTime": NOW_MS - HOUR_MS,
             "statusTs": NOW_MS - 60000}, **fields)}

    def test_a_worker_under_the_limits_is_quiet(self):
        self.started()
        self.worker()
        self.run_watch()
        self.assertEqual(self.sent(), [])

    def test_a_worker_active_over_6_hours(self):
        self.started()
        self.worker(startTime=NOW_MS - 7 * HOUR_MS)
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — worker running too long")
        self.assertIn("LovingKypris worker w1 has run for 7 hours, on Long.mkv", text)

    def test_a_worker_status_older_than_30_minutes(self):
        self.started()
        self.worker(statusTs=NOW_MS - 31 * 60000)
        self.run_watch()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — worker stopped reporting"])

    def test_a_status_at_29_minutes_is_quiet(self):
        self.started()
        self.worker(statusTs=NOW_MS - 29 * 60000)
        self.run_watch()
        self.assertEqual(self.sent(), [])


class Staged(Watch):
    def test_any_staged_file_while_auto_accept_is_on(self):
        self.started()
        self.a["staged"] = [{"_id": "/media/tv/A.mkv", "createdAt": NOW_MS - 60000}]
        self.run_watch()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — staged file while auto-accept is on"])

    def test_a_staged_file_older_than_2_hours(self):
        self.started()
        self.a["globalsettings"]["autoAcceptTranscodes"] = False
        self.a["staged"] = [{"_id": "/media/tv/A.mkv", "createdAt": NOW_MS - 3 * HOUR_MS}]
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — staged file waiting")
        self.assertIn("A.mkv has waited 3 hours", text)

    def test_with_no_time_the_first_sighting_counts(self):
        self.started()
        self.a["globalsettings"]["autoAcceptTranscodes"] = False
        self.a["staged"] = [{"_id": "/media/tv/A.mkv"}]
        self.run_watch()
        self.assertEqual(self.sent(), [])
        self.run_watch(NOW + timedelta(hours=2, minutes=1))
        self.assertEqual(self.subjects(), ["Marble: Tdarr — staged file waiting"])


class Node(Watch):
    def test_the_node_is_missing(self):
        self.started()
        self.follow = False
        del self.a["nodes"]["3XH8uXT"]
        self.run_watch()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node missing"])

    def test_the_node_was_last_seen_over_5_minutes_ago(self):
        self.started()
        self.seen(NOW_MS - 6 * 60000)
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — node not seen")
        self.assertIn("6 minutes ago", text)

    def test_changed_worker_limits(self):
        self.started()
        self.a["nodes"]["3XH8uXT"]["workerLimits"]["healthcheckcpu"] = 2
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — node worker limits changed")
        self.assertIn("healthcheckcpu is 2, expected 0", text)


class Queue(Watch):
    def test_queued_with_no_completion_for_2_hours(self):
        self.started()
        self.a["statistics"]["table1Count"] = 4
        self.a["table2"][0]["lastTranscodeDate"] = NOW_MS - 3 * HOUR_MS
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — queue stalled")
        self.assertIn("4 files wait in the transcode queue", text)
        self.assertIn("finished 3 hours ago", text)

    def test_queued_with_a_recent_completion_is_quiet(self):
        self.started()
        self.a["statistics"]["table1Count"] = 4
        self.run_watch()
        self.assertEqual(self.sent(), [])

    def test_an_empty_queue_is_quiet_however_old_the_last_file(self):
        self.started()
        self.a["table2"][0]["lastTranscodeDate"] = NOW_MS - 30 * HOUR_MS
        self.run_watch()
        self.assertEqual(self.sent(), [])


class NodeLog(Watch):
    def test_new_install_failures_since_the_saved_time(self):
        self.started()
        self.kypris(bad=["[2026-12-11T20:13:09.454] [ERROR] old Failed to install x",
                         "[2026-12-12T06:55:00.001] [ERROR] Tdarr_Node - pnpm add y: ENOENT"])
        self.run_watch()
        [(subject, text, key)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — node log errors")
        self.assertIn("1 new error line", text)
        self.assertIn("pnpm add y: ENOENT", text)
        self.assertNotIn("old Failed", text)
        self.assertEqual(key, "tdarr-node-log-20261212065500")
        self.run_watch(NOW + timedelta(minutes=15))
        self.assertEqual(len(self.sent()), 1)

    def test_no_plugin_download_for_3_hours(self):
        self.started()
        self.kypris(plugins=["[2026-12-12T03:59:00.000] [INFO] Finished downloading plugins"])
        self.run_watch()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node plugins not updated"])

    def test_a_download_under_3_hours_is_quiet(self):
        self.started()
        self.kypris(plugins=["[2026-12-12T04:01:00.000] [INFO] Finished downloading plugins"])
        self.run_watch()
        self.assertEqual(self.sent(), [])

    def test_a_stopped_node_container(self):
        self.started()
        self.host("host", "@@conform\ninactive\n")
        self.run_watch()
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node log unreadable"])


class Space(Watch):
    def test_jellyfin_transcode_over_80_percent(self):
        self.started()
        self.host("mother", FIXTURE["mother"].replace("6291456     0   6291456       0%",
                                                      "6291456 5300000 991456      85%"))
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — Jellyfin transcode space")
        self.assertIn("85% full", text)

    def test_80_percent_is_quiet(self):
        self.started()
        self.host("mother", FIXTURE["mother"].replace("6291456     0   6291456       0%",
                                                      "6291456 5033165 1258291      80%"))
        self.run_watch()
        self.assertEqual(self.sent(), [])

    def test_nas_free_under_10_percent(self):
        self.started()
        self.host("mother", FIXTURE["mother"].replace(
            "16870539264 9573085808 7297453456      57%",
            "16870539264 15520000000 1350539264      92%"))
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — NAS space")
        self.assertIn("8.0% free", text)


class Conform(Watch):
    def test_media_conform_active(self):
        self.started()
        self.kypris(conform=["active"])
        self.run_watch()
        [(subject, text, _)] = self.sent()
        self.assertEqual(subject, "Marble: Tdarr — media-conform-v2 running")
        self.assertIn("systemctl --user stop media-conform-v2.service", text)


class Episodes(Watch):
    def stale(self):
        self.seen(NOW_MS - 10 * 60000)

    def test_one_mail_per_episode_then_an_all_clear(self):
        self.started()
        self.stale()
        self.run_watch()
        self.run_watch(NOW + timedelta(minutes=15))
        self.run_watch(NOW + timedelta(minutes=30))
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node not seen"])
        first_key = self.sent()[0][2]
        self.assertEqual(first_key, f"tdarr-node-stale-{int(NOW.timestamp())}")
        self.seen(NOW_MS + 45 * 60000)
        self.run_watch(NOW + timedelta(minutes=45))
        subject, text, key = self.sent()[-1]
        self.assertEqual(subject, "[silent] Marble: Tdarr — node not seen is fine again")
        self.assertIn("It lasted 45 minutes", text)
        self.assertEqual(key, first_key + "-clear")
        self.assertEqual(json.loads(watch.STATE.read_text())["episodes"], {})

    def test_a_new_episode_mails_again_with_a_new_key(self):
        self.test_one_mail_per_episode_then_an_all_clear()
        self.seen(NOW_MS)
        self.run_watch(NOW + timedelta(hours=1))
        subject, _, key = self.sent()[-1]
        self.assertEqual(subject, "Marble: Tdarr — node not seen")
        self.assertEqual(key, f"tdarr-node-stale-{int((NOW + timedelta(hours=1)).timestamp())}")

    def test_a_failed_mail_is_tried_again_next_run(self):
        self.started()
        self.stale()
        self.fake("gc", "#!/bin/sh\necho 'gc: mail store busy' >&2\nexit 1\n")
        self.assertEqual(self.run_watch(), 1)
        self.assertIn("node-stale: cannot mail: gc: mail store busy", self.err)
        self.assertFalse(json.loads(watch.STATE.read_text())["episodes"]["node-stale"]["alerted"])


class Unreachable(Watch):
    def test_a_down_tdarr_is_its_own_episode_and_keeps_the_others(self):
        self.started()
        self.seen(NOW_MS - 10 * 60000)
        self.run_watch()
        Tdarr.down = True
        self.assertEqual(self.run_watch(NOW + timedelta(minutes=15)), 0)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — node not seen",
                                           "Marble: Tdarr — cannot reach tdarr"])
        self.assertIn("cannot reach the Tdarr server on mother", self.sent()[-1][1])
        episodes = json.loads(watch.STATE.read_text())["episodes"]
        self.assertIn("node-stale", episodes)  # an outage is not a recovery
        self.run_watch(NOW + timedelta(minutes=30))
        self.assertEqual(len(self.sent()), 2)
        Tdarr.down = False
        self.seen(NOW_MS + 45 * 60000)
        self.run_watch(NOW + timedelta(minutes=45))
        self.assertEqual(sorted(self.subjects()[2:]), [
            "[silent] Marble: Tdarr — cannot reach tdarr is fine again",
            "[silent] Marble: Tdarr — node not seen is fine again"])

    def test_a_host_ssh_refuses(self):
        self.started()
        self.host("host", "", rc=255)
        self.assertEqual(self.run_watch(), 0)
        self.assertEqual(self.subjects(), ["Marble: Tdarr — cannot reach kypris"])
        self.assertNotIn("node log", " ".join(self.subjects()))

    def test_mother_refuses_but_tdarr_still_runs(self):
        self.started()
        self.host("mother", "", rc=255)
        self.seen(NOW_MS - 10 * 60000)
        self.run_watch()
        self.assertEqual(sorted(self.subjects()), ["Marble: Tdarr — cannot reach mother",
                                                   "Marble: Tdarr — node not seen"])


class DryRun(Watch):
    def test_prints_the_mails_and_writes_nothing(self):
        self.assertEqual(self.run_watch(argv=["--dry-run"]), 0)
        self.assertIn("would mail: Marble: Tdarr — watch started", self.out)
        self.assertIn("open problems: none", self.out)
        self.assertFalse(watch.STATE.exists())
        self.assertEqual(self.sent(), [])


class Order(unittest.TestCase):
    def test_the_order_runs_the_script_every_15_minutes_with_no_model(self):
        order = tomllib.loads((CITY / "orders" / "tdarr-watch.toml").read_text())["order"]
        self.assertEqual((order["trigger"], order["interval"], order["exec"], order["timeout"]),
                         ("cooldown", "15m", "assets/tdarr-watch.py", "120s"))
        self.assertNotIn("formula", order)
        self.assertTrue(os.access(ASSETS / "tdarr-watch.py", os.X_OK))


if __name__ == "__main__":
    unittest.main()
