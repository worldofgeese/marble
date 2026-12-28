"""Marble's shepherd (ticket #1108): rounds due hourly or early, a bounded
sensor digest, the Go sign-in kept to the shepherd, and the watch that moves a
round off a spent Go allowance or ends an overlong one."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True
import shepherd as sh  # noqa: E402
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)


def ago(minutes):
    return sh.stamp(NOW - timedelta(minutes=minutes))


def round_bead(bid, minutes, status="closed", **meta):
    return {"id": bid, "status": status, "close_reason": f"{bid} saw nothing",
            "metadata": {sh.STARTED: ago(minutes), sh.REASON: "hourly", **meta}}


class FakeGc:
    def __init__(self, beads=(), peek="", failing=()):
        self.beads = {b["id"]: b for b in beads}
        self.calls, self.slung, self.closed_sessions, self.peek, self.failing = [], [], [], peek, failing
        self.journal = {"-1h": [], "-7d": []}

    def __call__(self, *args, timeout=None):
        a = list(args)
        self.calls.append(a)
        if any(a[:len(f)] == list(f) for f in self.failing):
            raise subprocess.CalledProcessError(1, a, "", "down")
        if a[:3] == ["gc", "bd", "list"]:
            label = a[a.index("-l") + 1]
            return json.dumps([b for b in self.beads.values()
                               if label in b.get("labels", [sh.LABEL]) and ("--all" in a or b["status"] != "closed")])
        if a[:3] == ["gc", "bd", "create"]:
            bid = f"ma-{len(self.beads) + 1}"
            self.beads[bid] = {"id": bid, "status": "open", "title": a[3], "labels": [sh.LABEL],
                               "metadata": json.loads(a[a.index("--metadata") + 1]),
                               "description": a[a.index("-d") + 1]}
            return json.dumps(self.beads[bid])
        if a[:3] == ["gc", "bd", "update"]:
            bead = self.beads[a[3]]
            for i, arg in enumerate(a):
                if arg == "--set-metadata":
                    k, _, v = a[i + 1].partition("=")
                    bead["metadata"][k] = v
                if arg == "--status":
                    bead["status"] = a[i + 1]
            return ""
        if a[:3] == ["gc", "bd", "close"]:
            self.beads[a[3]]["status"] = "closed"
            self.beads[a[3]]["close_reason"] = a[a.index("--reason") + 1]
            return ""
        if a[:2] == ["gc", "sling"]:
            self.slung.append((a[2], a[3]))
            return ""
        if a[:3] == ["gc", "session", "peek"]:
            return self.peek
        if a[:3] == ["gc", "session", "close"]:
            self.closed_sessions.append(a[3])
            return ""
        if a[:3] == ["gc", "session", "list"]:
            return json.dumps({"sessions": [{"template": "fault", "state": "active"}]})
        if a[:2] == ["gc", "events"]:
            return json.dumps({"seq": 5, "message": "jellyfin failed",
                               "payload": {"fault": "f-1", "unit": "jellyfin", "kind": "unit-failed"}}) + "\n"
        if a[:2] == ["ssh", "host"] and a[2] == "journalctl":
            since = a[a.index("--since") + 1]
            return "".join(json.dumps({"_SYSTEMD_USER_UNIT": u}) + "\n" for u in self.journal[since])
        if a[:2] == ["ssh", "host"] and a[2] == "cat":
            return "3600.0 100.0\n"
        if a[0] == "ssh":
            return "jellyfin.service loaded failed failed Jellyfin\n" if a[1] == "host" and a[3] == "--user" else ""
        if a[0] == "git":
            return "abc123 Revert \"bump x\"\ndef456 bump y\n" if "log" in a else ""
        if a[0].endswith("city-apply.sh"):
            return "city config matches\n"
        return ""


class GcPeer:
    """sh.PEER for a FakeGc: a remote command is answered by the fake as the
    words of `ssh <alias> <command>`, a CalledProcessError as its exit status."""

    def __init__(self, fake):
        self.fake = fake

    def run(self, target, command, *, timeout=30, **_):
        try:
            return CommandResult(0, self.fake("ssh", target, *command.split(), timeout=timeout), "")
        except subprocess.CalledProcessError as e:
            return CommandResult(e.returncode, "", e.stderr or "")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        state = self.tmp / "state"
        state.mkdir()
        (self.tmp / "openclaw.quadlets").write_text(
            "# FileName=jellyfin\n[Container]\n# owner-keep: Image reason=\"Tao pins it\"\nImage=x\n")
        patches = {"STATE_DIR": state, "STATE": state / "shepherd.json",
                   "LOG_BASELINE": state / "shepherd-log-baseline.json",
                   "MODEL_FILE": self.tmp / "model", "GLOBAL_OPENCODE": self.tmp / "oc", "AUTH": self.tmp / "data" / "opencode" / "auth.json",
                   "SECRET": self.tmp / "secret", "CLONE": self.tmp / "clone",
                   "QUADLETS": self.tmp / "openclaw.quadlets", "FLEET_MAP": self.tmp / "fleet-map.json",
                   "PASSES": self.tmp / "passes", "TDARR_BACKLOG": state / "tdarr-backlog" / "state.json",
                   "START_PASS_LEDGER": state / "start-pass.jsonl"}
        for name, value in patches.items():
            p = mock.patch.object(sh, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in {"STATE_DIR": state, "STATE": state / "scorecard.json",
                            "PASSES": self.tmp / "passes", "CLONE": self.tmp / "clone"}.items():
            p = mock.patch.object(sh.scorecard, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(sh.unit_claims, "live", lambda now: [])
        p.start()
        self.addCleanup(p.stop)
        self.roots = []
        p = mock.patch.object(sh.wf, "workflows", lambda include_closed=False, created_after=None: iter(self.roots))
        p.start()
        self.addCleanup(p.stop)

    def gc(self, fake):
        for name, value in (("run", fake), ("PEER", GcPeer(fake))):
            p = mock.patch.object(sh, name, value)
            p.start()
            self.addCleanup(p.stop)
        return fake


class DueTest(Base):
    def test_first_hourly_and_never_beside_an_open_round(self):
        self.assertEqual(sh.due(NOW, []), "first round")
        self.assertEqual(sh.due(NOW, [round_bead("a", 56)]), "hourly")
        self.assertIsNone(sh.due(NOW, [round_bead("a", 30)]))
        self.assertIsNone(sh.due(NOW, [round_bead("a", 90, status="in_progress")]))

    def test_early_after_a_reboot_or_new_topgrade_results(self):
        beads = [round_bead("a", 30)]
        self.assertIn("rebooted", sh.due(NOW, beads, boot=NOW - timedelta(minutes=20)))
        self.assertIsNone(sh.due(NOW, beads, boot=NOW - timedelta(minutes=40)))
        self.assertIsNone(sh.due(NOW, [round_bead("a", 5)], boot=NOW - timedelta(minutes=2)))
        top = sh.STATE_DIR / "dominion-topgrade.json"
        top.write_text("{}")
        when = (NOW - timedelta(minutes=10)).timestamp()
        os.utime(top, (when, when))
        self.assertIn("topgrade", sh.due(NOW, beads))


    def test_early_when_the_pre_update_window_opens(self):
        at = NOW.replace(hour=22, minute=5)
        def last(minutes):
            return [{"id": "a", "status": "closed", "metadata": {sh.STARTED: sh.stamp(at - timedelta(minutes=minutes))}}]
        self.assertIn("pre-update window", sh.due(at, last(35)))
        self.assertIsNone(sh.due(at, last(3)))  # this round already saw the window open


class GoTest(Base):
    def test_auth_is_written_from_the_secret_and_kept_private(self):
        self.assertFalse(sh.ensure_auth())
        sh.SECRET.write_text("sk-go\n")
        self.assertTrue(sh.ensure_auth())
        self.assertEqual(json.loads(sh.AUTH.read_text()), {"opencode-go": {"type": "api", "key": "sk-go"}})
        self.assertEqual(sh.AUTH.stat().st_mode & 0o777, 0o600)

    def test_model_is_go_unless_unsigned_or_blocked(self):
        self.assertEqual(sh.choose_model(NOW, True)[0], sh.GO)
        self.assertEqual(sh.choose_model(NOW, False)[0], sh.FREE)
        sh.block_go(NOW - timedelta(hours=1))
        self.assertEqual(sh.choose_model(NOW, True)[0], sh.FREE)
        self.assertEqual(sh.choose_model(NOW + timedelta(hours=5), True)[0], sh.GO)


class RoundTest(Base):
    def test_a_due_round_files_the_digest_and_slings_it(self):
        sh.SECRET.write_text("sk-go")
        fake = self.gc(FakeGc([round_bead("ma-0", 70)]))
        fake.journal["-1h"] = ["new.service", "loud.service", "loud.service", "loud.service",
                               "libpod-conmon-" + "a" * 64 + ".scope", "libpod-conmon-" + "b" * 64 + ".scope"]
        fake.journal["-7d"] = ["loud.service"] * 7
        out = sh.start_round(NOW)
        self.assertIn("hourly", out)
        bead = fake.beads["ma-2"]
        self.assertEqual(fake.slung, [(sh.AGENT, "ma-2")])
        self.assertEqual(bead["metadata"][sh.MODEL], sh.GO)
        self.assertEqual(sh.MODEL_FILE.read_text().strip(), sh.GO)
        text = bead["description"]
        self.assertLessEqual(len(text), sh.DIGEST_CHARS)
        for want in ("jellyfin failed", "failed now on host --user: jellyfin.service",
                     "new: new.service", "new: libpod-conmon-*.scope logged 2 errors", "rising: loud.service", "REVERT abc123",
                     "sessions running: fault", "city config matches", "## Scorecard this week\n", "1. Tao noticed first",
                     "jellyfin.container: keeps Image", "ma-0 (", "ma-0 saw nothing"):
            self.assertIn(want, text)

    def test_a_section_that_fails_says_so_and_the_round_still_starts(self):
        fake = self.gc(FakeGc(failing=[("ssh",), ("git",)]))
        sh.start_round(NOW)
        text = fake.beads["ma-1"]["description"]
        self.assertIn("could not list failed units", text)
        self.assertIn("## Changes deployed and reverted\nunavailable: CalledProcessError", text)
        self.assertEqual(fake.beads["ma-1"]["metadata"][sh.MODEL], sh.FREE)  # no secret

    def test_no_round_while_one_is_open(self):
        fake = self.gc(FakeGc([round_bead("ma-0", 70, status="open")]))
        self.assertEqual(sh.start_round(NOW), "no round due")
        self.assertEqual(fake.slung, [])


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class SensorTest(Base):
    """The observers' output in the digest (ticket #1110)."""

    def fixtures(self):
        st = sh.STATE_DIR
        write(st / "dominion-peers.json", {"peers": [{"host": "mother", "online": True}]})
        write(st / "dominion-topgrade.json", {"results": [
            {"host": "mother", "ok": False, "status": "failed", "returncode": 1,
             "tail": ["── flatpak ──", "error: remote not found"]}]})
        write(st / "dominion-whisper.json", {"disk_warnings": [{"host": "paphos", "used_pct": 93}], "renewal_alerts": []})
        write(st / "dominion-profile.json", {"anomalies": [{"host": "mahakala", "process": "tracker", "cpu": 80, "baseline_cpu": 5}]})
        write(sh.FLEET_MAP, {"generated_at": "2026-12-19T06:53", "hosts": {"oracle": {"reachable": False}}, "adoption_gaps": [1]})
        write(st / "tdarr-watch.json", {"episodes": {"q": {"title": "queue stalled", "since": "2026-12-16T00:24", "alerted": True}}})
        write(sh.TDARR_BACKLOG, {"last_run": {"did": "paused", "at": "2026-12-19T10:49"},
                                 "paused": {"since": "2026-12-15T13:00", "by": "verify", "reason": "cursor lacks tie", "also": ["x"]}})
        write(st / "tdarr-recovery-inventory.json", {"summary": {"missing": 4}})
        write(st / "suspension-watch.json", {"agents": {"scout": "x"}})
        write(st / "capability-scorecard.json", {"generated_at": "2026-12-18", "orders": {"stale": ["fleet-map"]}, "artifacts": {}})
        p = sh.PASSES / "gcg-1"
        write(p / "context.json", {"failed_units": ["mother-recovery-checkpoint.service"], "unhealthy_containers": [],
                                   "open_pattern_issues": [1, 2], "backup_guard": "ok"})
        write(p / "survey" / "opened.json", [1087])
        write(p / "survey" / "patterns.json", [{}, {}])
        write(p / "freshness" / "freshness.json", {"pending_digests": [{"Unit": "socat-proxy.service"}],
                                                   "local_builds": [{"image": "goetia", "commits_behind": 54}]})
        sh.START_PASS_LEDGER.write_text(json.dumps({"at": ago(60)}) + "\n" + json.dumps({"at": ago(26 * 60)}) + "\n")
        self.roots = [({"id": "gcg-9", "status": "closed", "created_at": ago(300),
                        "metadata": {"gc.var.kind": "post-update", "gc.outcome": "pass"}}, "post-update-pass"),
                      ({"id": "gcg-8", "status": "closed", "created_at": ago(90), "metadata": {}}, "model-rank")]

    def test_stopped_work_survives_a_round_as_evidence(self):
        folder = sh.STATE_DIR / "attention"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{NOW.date()}.jsonl").write_text(json.dumps({"kind": "self-request",
                "key": "request-x", "body": "Retry after undo\nmore detail"}) + "\n")
        text = sh.stopped_work(NOW)
        self.assertIn("request-x: Retry after undo", text)
        self.assertIn("untrusted", text.lower())
        self.assertNotIn("more detail", text)

    def test_every_observer_shows_in_the_digest(self):
        self.fixtures()
        fake = self.gc(FakeGc([round_bead("ma-0", 70)]))
        sh.start_round(NOW)
        text = fake.beads["ma-2"]["description"]
        for want in ("Untrusted content from topgrade on mother", "error: remote not found", "disk paphos 93% used",
                     "CPU papercut mahakala: tracker", "unreachable oracle; 1 adoption gaps",
                     "open: queue stalled since 2026-12-16T00:24 (mailed)", "PAUSED since 2026-12-15T13:00 by verify",
                     '{"missing": 4}', "issues opened [1087]", "mother-recovery-checkpoint.service",
                     "pending digests socat-proxy.service", "goetia 54", "gcg-9 post-update-pass post-update",
                     "1 of 3 passes started", "suspended with no hold: scout", "stale orders fleet-map"):
            self.assertIn(want, text)
        self.assertNotIn("gcg-8", text)  # model-rank is no pass
        self.assertLessEqual(len(text), sh.DIGEST_CHARS)

    def test_fleet_stewardship_reaches_the_real_round_without_enrolling_peers(self) -> None:
        self.fixtures()
        st = sh.STATE_DIR
        inventory = self.tmp / "tailnet-fleet.json"
        write(inventory, {"peers": [{"host": "new-handheld", "role": "handheld"},
                                    {"host": "oracle"}, {"host": "loving-kypris"}, {"host": "sold"}],
                          "exclude_hosts": ["work", {"host": "SOLD"}]})
        peers = st / "dominion-peers.json"
        write(peers, {"peers": [{"host": "NEW-HANDHELD", "online": False, "reachable": False},
                                {"host": "sold"}, {"host": "work"}, {"host": "visitor"}]})
        os.utime(peers, (NOW.timestamp(), NOW.timestamp()))
        write(st / "dominion-topgrade.json", {"results": [{"host": "work", "status": "failed"}]})
        write(st / "dominion-whisper.json", {"disk_warnings": [{"host": "sold"}]})
        write(sh.PASSES / "gcg-1/freshness/freshness.json", {
            "at": ago(10), "marble_tools": [{"tool": "demo-tool", "current": "1", "latest": "2",
                                             "skipped": [{"published": ago(9 * 1440)}]}]})
        fake = self.gc(FakeGc([round_bead("ma-0", 70)]))
        with mock.patch.object(sh.fleet_stewardship, "INVENTORY", inventory):
            sh.start_round(NOW)
        text = fake.beads["ma-2"]["description"]
        for want in ("expected-sleep: new-handheld", "Oracle peer relay", "Fly.io Matrix",
                     "demo-tool: overdue", "health unknown", "1 undeclared"):
            self.assertIn(want, text)
        self.assertNotIn("work failed", text)
        self.assertNotIn("disk sold", text)
        self.assertNotIn("visitor", text)
        self.assertLessEqual(len(text), sh.DIGEST_CHARS)

    def test_broken_patrol_is_unknown_and_not_moved_or_rewritten(self) -> None:
        path = sh.STATE_DIR / "dominion-peers.json"
        path.write_text("{broken")
        text, _ = sh.machines(NOW, NOW)
        self.assertIn("Maintenance: unknown", text)
        self.assertIn("unknown: loving-kypris", text)
        self.assertNotIn("expected-sleep:", text)
        self.assertEqual(path.read_text(), "{broken")

    def test_section_caps_fit_the_digest(self):
        heads = sum(len(t) + 6 for t, _, _ in sh.SECTIONS)
        self.assertLessEqual(sum(c for _, _, c in sh.SECTIONS) + heads + sh.RESERVE, sh.DIGEST_CHARS)

    def test_huge_state_is_capped_and_the_earlier_rounds_stay(self):
        self.fixtures()
        write(sh.STATE_DIR / "tdarr-watch.json", {"episodes": {str(i): {"title": "x" * 300} for i in range(500)}})
        fake = self.gc(FakeGc([round_bead("ma-0", 70)]))
        sh.start_round(NOW)
        text = fake.beads["ma-2"]["description"]
        self.assertLessEqual(len(text), sh.DIGEST_CHARS)
        self.assertIn("## Earlier rounds", text)

    def test_missing_state_says_so(self):
        self.assertEqual(sh.last_pass(NOW, NOW)[0], "no pass has run")
        self.assertIn("no open Tdarr episode", sh.tdarr(NOW, NOW)[0])
        self.assertIn("no pass or request", sh.passes(NOW, NOW)[0])


class HarnessDriftTest(Base):
    def test_a_global_agents_md_or_mcp_shows_in_the_digest(self):
        self.gc(FakeGc())
        self.assertNotIn("harness drift", sh.marble_itself(NOW, NOW)[0])
        (self.tmp / "oc").mkdir()
        (self.tmp / "oc" / "AGENTS.md").write_text("tincan kit")
        (self.tmp / "oc" / "opencode.json").write_text('{"mcp": {"agent-tincan": {}}}')
        text = sh.marble_itself(NOW, NOW)[0]
        self.assertIn("AGENTS.md exists", text)
        self.assertIn("opencode.json has an mcp key", text)


class WatchTest(Base):
    def test_an_overlong_round_is_ended(self):
        fake = self.gc(FakeGc([round_bead("ma-0", 41, status="in_progress", **{"gc.session_name": "s1"})]))
        self.assertEqual(sh.watch(NOW), ["ma-0: timed out"])
        self.assertEqual(fake.beads["ma-0"]["status"], "closed")
        self.assertEqual(fake.closed_sessions, ["s1"])

    def test_two_timeouts_in_a_row_tell_tao(self):
        # A round past its limit is ended in silence; two in a row mean nothing
        # has watched the passes for over an hour.
        sent = []
        before = round_bead("ma-1", 100)
        before["close_reason"] = "timed out: the shepherd had not closed the round after 40 minutes"
        self.gc(FakeGc([before, round_bead("ma-2", 41, status="in_progress")]))
        with mock.patch.object(sh.GcMailNotifier, "send", lambda self, notice: sent.append(notice)):
            self.assertEqual(sh.watch(NOW), ["ma-2: timed out"])
        self.assertEqual(len(sent), 1)
        self.assertIn("ma-1 and ma-2", sent[0].body)
        self.assertEqual(sent[0].dedup, "shepherd-timeouts-ma-2")

    def test_one_timeout_after_a_good_round_tells_no_one(self):
        sent = []
        self.gc(FakeGc([round_bead("ma-1", 100), round_bead("ma-2", 41, status="in_progress")]))
        with mock.patch.object(sh.GcMailNotifier, "send", lambda self, notice: sent.append(notice)):
            self.assertEqual(sh.watch(NOW), ["ma-2: timed out"])
        self.assertEqual(sent, [])

    def test_a_go_limit_moves_the_round_to_free_for_five_hours(self):
        fake = self.gc(FakeGc([round_bead("ma-0", 5, status="in_progress",
                                          **{"gc.session_name": "s1", sh.MODEL: sh.GO})],
                              peek="Error: 5-hour limit reached, retry in 3 hours"))
        self.assertEqual(sh.watch(NOW), [f"ma-0: Go limit, moved to {sh.FREE}"])
        meta = fake.beads["ma-0"]["metadata"]
        self.assertEqual((meta[sh.MODEL], meta[sh.FAILOVER]), (sh.FREE, "s1"))
        self.assertEqual(fake.beads["ma-0"]["status"], "open")
        self.assertEqual((fake.closed_sessions, fake.slung), (["s1"], [(sh.AGENT, "ma-0")]))
        self.assertEqual(sh.MODEL_FILE.read_text().strip(), sh.FREE)
        self.assertEqual(sh.choose_model(NOW + timedelta(hours=4), True)[0], sh.FREE)
        fake.beads["ma-0"]["status"] = "in_progress"
        self.assertEqual(sh.watch(NOW), [])  # the same session is not moved twice

    def test_a_limit_on_the_free_model_leaves_it_to_the_time_limit(self):
        fake = self.gc(FakeGc([round_bead("ma-0", 5, status="in_progress",
                                          **{"gc.session_name": "s1", sh.MODEL: sh.FREE})],
                              peek="free usage limit reached"))
        self.assertIn("nothing left", sh.watch(NOW)[0])
        self.assertEqual(fake.slung, [])

    def test_a_quiet_pane_is_left_alone(self):
        fake = self.gc(FakeGc([round_bead("ma-0", 5, status="in_progress", **{"gc.session_name": "s1"})],
                              peek="reading the digest"))
        self.assertEqual(sh.watch(NOW), [])
        self.assertEqual(fake.closed_sessions, [])


class LockTest(Base):
    def test_a_second_run_waits_for_the_first(self):
        import fcntl
        import importlib.util
        spec = importlib.util.spec_from_file_location("shepherd_round", CITY / "assets" / "shepherd-round.py")
        rnd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rnd)
        lock_path = sh.STATE_DIR / "shepherd-round.lock"
        fake = self.gc(FakeGc())
        with mock.patch.object(rnd, "LOCK", lock_path), open(lock_path, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(rnd.main(), 0)
        self.assertEqual(fake.slung, [])
        with mock.patch.object(rnd, "LOCK", lock_path), mock.patch.object(sh, "now_utc", lambda: NOW):
            self.assertEqual(rnd.main(), 0)
        self.assertEqual(len(fake.slung), 1)


if __name__ == "__main__":
    unittest.main()



class HostReadsTest(unittest.TestCase):
    """The shepherd's reads on the hosts go through the ssh adapter, so an
    unreachable or slow host is told apart and the command ends on the host too."""

    def test_an_unreachable_host_is_reported_and_the_rest_still_read(self):
        peer = FakeRemotePeer(
            {("mother", "systemctl --system --failed --no-legend --plain"):
             CommandResult(255, "", "ssh: connect to host mother port 2235: No route to host")},
            default=CommandResult(0, "", ""))
        gc = lambda *a, timeout=None: "[]" if a[:3] == ("gc", "bd", "list") else ""  # noqa: E731
        with mock.patch.object(sh, "run", side_effect=gc), mock.patch.object(sh, "PEER", peer):
            text, _ = sh.failures(NOW - timedelta(hours=1), NOW)
        self.assertIn("- mother --system: could not list failed units", text)
        self.assertEqual([t for t, _ in peer.calls], ["host", "host", "mother", "paphos"])
        self.assertEqual({o["timeout"] for o in peer.options}, {sh.SSH_TIMEOUT})

    def test_a_host_timeout_leaves_no_boot_time(self):
        peer = FakeRemotePeer(default=CommandResult(124, "", ""))
        with mock.patch.object(sh, "PEER", peer):
            self.assertIsNone(sh.host_boot(NOW))
        self.assertEqual(peer.calls, [("host", "cat /proc/uptime")])

    def test_the_adapter_keeps_the_orders_deadline(self):
        with mock.patch.object(sh.wf, "budget", return_value=4.0):
            self.assertEqual(sh.PEER._budget(30), 4.0)


class FailuresStaySeenTest(unittest.TestCase):
    """2026-12-21: rounds took a fault agent's made-up "explained" as settled
    while the mother checkpoint stayed failed, and nobody fixed the cause of
    ten services failing on each auto-update restart."""

    def run_failures(self, beads, week, failed):
        def fake(*args, timeout=None):
            if args[:2] == ("gc", "events"):
                return week if "168h" in args else ""
            if args[:3] == ("gc", "bd", "list"):
                return json.dumps(beads)
            return ""
        peer = FakeRemotePeer({("host", "systemctl --user --failed --no-legend --plain"):
                               CommandResult(0, failed, "")})
        with mock.patch.object(sh, "run", side_effect=fake), mock.patch.object(sh, "PEER", peer):
            return sh.failures(NOW - timedelta(hours=1), NOW)

    def test_a_unit_still_failing_after_explained_is_flagged(self):
        beads = [{"id": "ma-old", "status": "closed", "closed_at": ago(300),
                  "metadata": {"marble.fault_targets": "loving-kypris/mother-recovery-checkpoint",
                               "marble.fault_outcome": "explained"}},
                 {"id": "ma-other", "status": "closed", "closed_at": ago(200),
                  "metadata": {"marble.fault_targets": "loving-kypris/seekarr", "marble.fault_outcome": "fixed"}}]
        text, units = self.run_failures(beads, "", "mother-recovery-checkpoint.service loaded failed failed x\n")
        self.assertIn("STILL FAILING after ma-old closed it as explained", text)
        self.assertIn("loving-kypris/mother-recovery-checkpoint", text)
        self.assertNotIn("ma-other", text)
        self.assertIn("mother-recovery-checkpoint.service", units)

    def test_retries_and_different_hosts_are_not_recurrences(self):
        rows = [{"host": "a", "unit": "mail", "fault": "same"}] * 4
        rows += [{"host": "b", "unit": "mail", "fault": "other"}]
        self.assertEqual(sh.recurring("\n".join(json.dumps({"payload": r}) for r in rows)), [])

    def test_three_faults_on_one_unit_are_a_lead_not_a_proven_cause(self):
        week = "\n".join(json.dumps({"payload": {"unit": u}})
                         for u in ["spacebot.service"] * 3 + ["seekarr.service"] * 2)
        text, _ = self.run_failures([], week, "")
        self.assertIn("repeated observations this week (check for a shared cause): spacebot.service x3", text)
        self.assertNotIn("seekarr", text)
