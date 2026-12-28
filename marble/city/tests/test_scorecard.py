"""Marble's weekly scorecard (ticket #1111): the five outcome tests measured
from Telegram, commits, Atuin, topgrade, log patterns and fault events, kept
week by week, carried in every digest and sent to Tao on Sunday evening."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True
import scorecard as sc  # noqa: E402
import shepherd as sh  # noqa: E402
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402

NOW = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)  # a Sunday evening
MONDAY = datetime(2026, 12, 14, tzinfo=timezone.utc)
MARBLE = "marble@loving-kypris.hound-celsius.ts.net"
TAO = "tao@linux.com"


def at(days, hours=0):
    return sc.stamp(MONDAY + timedelta(days=days, hours=hours))


def event(ts, **payload):
    return json.dumps({"ts": ts, "payload": payload})


class Fake:
    """gc, git and gh as the scorecard calls them; hosts are the Atuin answers
    (exit status, output) that Base serves through a FakeRemotePeer."""

    def __init__(self):
        self.calls = []
        self.tao = [{"id": "t-1", "created_at": at(1, 9), "title": "jellyfin is down again"},
                    {"id": "t-2", "created_at": at(2, 9), "title": "thanks, all good"},
                    {"id": "t-0", "created_at": at(-2), "title": "last week"}]
        self.faults = [{"id": "f-1", "created_at": at(2, 8), "closed_at": at(2, 10)}]
        self.events = {
            "homelab.fault": [event(at(2, 8), fault="f-1", unit="sonarr"),
                              event(at(3, 8), fault="f-2", unit="radarr"),
                              event(at(4, 8), fault="f-3", unit="tdarr")],
            "homelab.fault.update": [event(at(2, 8.25), fault="f-1", state="fixed"),
                                     event(at(3, 10), fault="f-2", state="explained"),
                                     event(at(4, 8.1), fault="f-3", state="investigating")],
            "homelab.fault.escalated": [event(at(3, 8.5), fault="f-2")]}
        self.hosts = {"mother": (0, "2026-12-15 10:00:00\t0\tsystemctl --user restart jellyfin\n"
                                    "2026-12-15 10:01:00\t0\tls -la\n@@threads\n"
                                    + json.dumps({"started_at": "2026-12-15T11:00", "harness": "claude-code",
                                                  "preview": "why is   jellyfin down"}) + "\nnot json\n"),
                      "paphos": (3, ""), "oracle": (255, ""), "loving-kypris": (3, ""), "mahakala": (255, "")}

    def __call__(self, *args, timeout=None):
        a = list(args)
        self.calls.append(a)
        if a[:3] == ["gc", "bd", "list"]:
            return json.dumps(self.tao if a[a.index("-l") + 1] == "from-tao" else self.faults)
        if a[:2] == ["gc", "events"]:
            return "\n".join(self.events[a[a.index("--type") + 1]]) + "\nnot json\n"
        if a[0] == "git" and "-1" in a:
            return MARBLE + "\n" if a[-1].startswith("bbb") else TAO + "\n"
        if a[0] == "git" and "--name-only" in a:
            return (f"\x1eaaa1111\x1f{MARBLE}\x1ffix(jellyfin): raise memory\n\nopenclaw.quadlets\n"
                    f"\x1ebbb2222\x1f{MARBLE}\x1fRevert \"fix(sonarr): pin\"\n\nopenclaw.quadlets\n"
                    f"\x1eccc3333\x1f{TAO}\x1fjellyfin: hand fix\n\nquadlets/jellyfin.container\n"
                    f"\x1eddd4444\x1f{TAO}\x1fdocs only\n\nREADME.md\n")
        if a[0] == "git":
            return (f"\x1eeee5555\x1f{TAO}\x1fRevert \"marble change\"\x1fThis reverts commit bbb2222deadbeef.\n"
                    f"\x1efff6666\x1f{TAO}\x1fRevert \"mine\"\x1fThis reverts commit ccc3333deadbeef.\n")
        if a[:2] == ["gh", "api"] and "commits?" in a[2]:
            return json.dumps([{"sha": "1" * 40, "parents": [{}], "commit": {"message": "fix: launchd agent"}},
                               {"sha": "2" * 40, "parents": [{}, {}], "commit": {"message": "Merge pull request"}},
                               {"sha": "3" * 40, "parents": [{}], "commit": {"message": "chore(flake): bump"}},
                               {"sha": "4" * 40, "parents": [{}], "commit": {"message": "docs: readme"}}])
        if a[:2] == ["gh", "api"]:
            return json.dumps(["modules/launchd.nix"] if a[2].endswith("1" * 40) else ["README.md"])
        return ""


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / "state"
        for name, value in {"STATE_DIR": self.state, "STATE": self.state / "scorecard.json",
                            "PASSES": self.tmp / "passes", "CLONE": self.tmp / "clone"}.items():
            p = mock.patch.object(sc, name, value)
            p.start()
            self.addCleanup(p.stop)
        write(self.state / "dominion-peers.json", {"peers": [
            {"host": "mother", "online": True}, {"host": "paphos", "online": True},
            {"host": "oracle", "online": True}, {"host": "loving-kypris", "online": True},
            {"host": "mahakala", "online": False}, {"host": "desktop", "online": True, "os": "windows"}]})
        p = mock.patch.object(sh, "STATE_DIR", self.state)
        p.start()
        self.addCleanup(p.stop)
        self.fake = Fake()
        script = sc.atuin_script(MONDAY)
        self.peer = FakeRemotePeer({(h, script): CommandResult(code, out, "")
                                    for h, (code, out) in self.fake.hosts.items()})
        p = mock.patch.object(sc, "PEER", self.peer)
        p.start()
        self.addCleanup(p.stop)

    def topgrade(self, results, when):
        path = self.state / "dominion-topgrade.json"
        write(path, {"results": results})
        stamp = when.timestamp()
        os.utime(path, (stamp, stamp))


class WeekTest(Base):
    def test_the_week_starts_on_monday_utc(self):
        self.assertEqual(sc.week_start(NOW), MONDAY)
        self.assertEqual(sc.week_start(MONDAY), MONDAY)
        self.assertEqual(sc.week_id(NOW), "2026-W51")

    def test_the_card_is_due_on_sunday_morning_until_it_is_kept(self):
        self.assertTrue(sc.weekly_due(NOW))
        self.assertFalse(sc.weekly_due(NOW.replace(hour=7)))
        self.assertFalse(sc.weekly_due(NOW - timedelta(days=1)))
        sc.mark_week(NOW, self.fake)
        self.assertFalse(sc.weekly_due(NOW + timedelta(hours=2)))


class TestOneTest(Base):
    def test_messages_note_whether_a_fault_was_open(self):
        found = sc.tao_messages(self.fake, MONDAY)
        self.assertEqual([(m["id"], m["fault_open"]) for m in found], [("t-1", False), ("t-2", False)])
        self.fake.faults[0]["metadata"] = {"marble.fault_targets": "host/sonarr.service"}
        self.fake.tao[1]["title"] = "sonarr is down"
        self.assertTrue(sc.tao_messages(self.fake, MONDAY)[1]["fault_open"])

    def test_commits_find_reverts_hand_fixes_and_put_backs(self):
        c = sc.commits(self.fake, MONDAY)
        self.assertEqual(c["marble"], 2)
        self.assertEqual(c["reverts"], ['bbb2222 Revert "fix(sonarr): pin"'])
        self.assertEqual(c["tao_units"], ["ccc3333 jellyfin: hand fix"])
        self.assertEqual(len(c["put_back"]), 1)
        self.assertIn("undid Marble's bbb2222", c["put_back"][0])

    def test_den_skips_merges_and_the_flake_bump(self):
        self.assertEqual(sc.den_commits(self.fake, MONDAY), ["1111111 fix: launchd agent"])
        read = [c[2] for c in self.fake.calls if c[:2] == ["gh", "api"] and "commits/" in c[2]]
        self.assertEqual(len(read), 2)

    def test_atuin_tries_each_linux_peer_online_or_not(self):
        self.assertEqual(sc.fleet_hosts(), ["mother", "paphos", "oracle", "loving-kypris", "mahakala"])
        a = sc.atuin(self.peer, MONDAY, sc.fleet_hosts())
        self.assertEqual((a["read"], a["no_atuin"], a["unreachable"]),
                         (["mother"], ["paphos", "loving-kypris"], ["oracle", "mahakala"]))
        self.assertEqual({o["host_timeout"] for o in self.peer.options}, {False})
        self.assertEqual(a["commands"], ["2026-12-15 10:00 mother: systemctl --user restart jellyfin"])
        self.assertEqual(a["threads"], ["2026-12-15T11:00 mother claude-code: why is jellyfin down"])

    def test_refresh_keeps_the_slow_parts_for_the_week(self):
        sc.refresh(NOW, self.fake)
        slow = sc.load_state()["slow"]
        self.assertEqual(slow["week"], "2026-W51")
        self.assertEqual(slow["den"], ["1111111 fix: launchd agent"])
        self.assertEqual(slow["atuin"]["read"], ["mother"])
        m, _ = sc.measure(NOW, self.fake)
        self.assertEqual(len(m["atuin"]["commands"]), 1)
        m, _ = sc.measure(NOW + timedelta(days=1), self.fake)
        self.assertEqual(m["atuin"], {})  # last week's reading is not this week's


class OtherTests(Base):
    def test_topgrade_keeps_each_hosts_last_upgrade(self):
        self.topgrade([{"host": "mother", "ok": True, "status": "upgraded"}], MONDAY + timedelta(days=1))
        sc.measure(NOW, self.fake)
        self.topgrade([{"host": "mother", "ok": False, "status": "failed", "returncode": 1}],
                      MONDAY + timedelta(days=2))
        m, _ = sc.measure(NOW, self.fake)
        mother = m["topgrade"]["mother"]
        self.assertEqual((mother["status"], mother["reason"], mother["last_ok"]), ("failed", "exit 1", at(1)))
        self.assertEqual(sc.numbers(m)["topgrade_upgraded"], 1)

    def test_log_patterns_are_counted_by_day_from_the_baseline(self):
        ctx = sc.PASSES / "p-1" / "context.json"
        write(ctx, {"open_pattern_issues": list(range(400))})
        write(ctx.parent / "survey" / "opened.json", [1201, 1202])
        write(ctx.parent / "owner-keep.json", {"state": "refused"})
        when = (MONDAY + timedelta(days=2)).timestamp()
        os.utime(ctx, (when, when))
        p = sc.log_patterns(sc.load_state(), MONDAY)
        self.assertEqual(p["now"], 400)
        self.assertEqual(p["week_start"], 423)
        self.assertEqual(p["new"], ["1201", "1202"])

    def test_faults_within_30_minutes_later_and_open(self):
        f = sc.fault_times(self.fake, MONDAY, NOW)
        self.assertEqual((f["faults"], f["in_time"], f["escalated"]), (3, 1, 1))
        self.assertEqual(f["late"], ["radarr 120 min"])
        self.assertEqual(f["open"], ["tdarr"])
        since = [c[c.index("--since") + 1] for c in self.fake.calls if c[:2] == ["gc", "events"]]
        self.assertEqual(set(since), {"164h"})


class CardTest(Base):
    def test_runner_sends_one_keyed_summary_not_model_instructions(self):
        from marble_core.adapters.fakes import FakeNotifier
        notifier = FakeNotifier()
        with mock.patch.object(notifier, "send", return_value="sent") as send:
            sc.mark_week(NOW, self.fake, notifier=notifier)
            send.assert_called_once()
            notice = send.call_args.args[0]
            self.assertEqual(notice.dedup, "marble-week-2026-W51")
            self.assertIn("Consumer restoration evidence: 0", notice.body)
            self.assertIn("1 explanations", notice.body)
            self.assertFalse(sc.weekly_due(NOW))

    def test_short_card_has_the_five_tests(self):
        text = sc.card(NOW, self.fake)
        for start in ("1. Tao noticed first", "2. topgrade", "3. Open log patterns", "4. Faults", "5. Marble made"):
            self.assertIn(start, text)
        self.assertIn("2 of Tao's 2 Telegram messages had no matching open fault", text)
        self.assertIn("fixed or explained within 30 minutes 1", text)
        self.assertNotIn("untrusted", text)
        self.assertLess(len(text), 1400)

    def test_full_card_fences_tao_text_and_compares_with_last_week(self):
        sc.mark_week(NOW - timedelta(days=7), self.fake)
        sc.refresh(NOW, self.fake)
        text = sc.card(NOW, self.fake, full=True)
        self.assertIn("```untrusted\nt-1", text)
        self.assertIn("Atuin: Tao's unit commands", text)
        self.assertIn("(last week ", text)
        self.assertIn("Put back: eee5555", text)

    def test_a_failing_source_is_reported_not_raised(self):
        def broken(*a, timeout=None):
            raise subprocess.CalledProcessError(1, a, "", "down")
        text = sc.card(NOW, broken)
        self.assertIn("Telegram unavailable", text)
        self.assertIn("4. Faults: unavailable", text)

    def test_the_order_refreshes_within_its_timeout(self):
        order = tomllib.loads((CITY / "orders" / "scorecard.toml").read_text())["order"]
        self.assertEqual(order["exec"], "assets/scorecard.py --refresh")
        self.assertEqual(int(order["timeout"].rstrip("s")), sc.ORDER_TIMEOUT)
        # Atuin's ssh runs in parallel; den stops at its budget, then one more call each way.
        self.assertLess(sc.SSH_TIMEOUT + sc.DEN_BUDGET + 2 * sc.GH_TIMEOUT, sc.ORDER_TIMEOUT)


class ShepherdTest(Base):
    def test_sunday_round_is_the_weekly_one(self):
        beads = [{"id": "r", "status": "closed", "metadata": {sh.STARTED: sh.stamp(NOW - timedelta(minutes=20))}}]
        self.assertEqual(sh.due(NOW, beads), sh.WEEKLY)
        self.assertIsNone(sh.due(NOW.replace(hour=7), beads))
        sc.mark_week(NOW, self.fake)
        self.assertIsNone(sh.due(NOW, beads))

    def test_the_card_is_a_digest_section(self):
        self.assertIn("Scorecard this week", [t for t, _, _ in sh.SECTIONS])


if __name__ == "__main__":
    unittest.main()
