"""Fault intake (ticket #1107): one fault agent per fault, repeats and
incidents grouped, a 15-minute cooldown per unit, a stop after 3 attempts."""
import importlib.util
import json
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
spec = importlib.util.spec_from_file_location("fault_intake", CITY / "assets" / "fault-intake.py")
fi = importlib.util.module_from_spec(spec)
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402
spec.loader.exec_module(fi)

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)


def ago(minutes):
    return fi.stamp(NOW - timedelta(minutes=minutes))


class FakeGc:
    def __init__(self):
        self.events, self.beads, self.emitted, self.slung, self.next = [], {}, [], [], 0
        self.closed_sessions = []

    def fault(self, unit, fault, host="loving-kypris"):
        seq = 100 + len(self.events)
        self.events.append({"seq": seq, "type": "homelab.fault", "subject": f"{host}/{unit}",
                            "message": f"{unit} failed",
                            "payload": {"fault": fault, "host": host, "unit": unit, "kind": "unit-failed"}})

    def bead(self, targets, status="open", started=0, closed=None, reason=""):
        self.next += 1
        bid = f"ma-{self.next}"
        self.beads[bid] = {"id": bid, "status": status, "close_reason": reason,
                           "closed_at": ago(closed) if closed is not None else None,
                           "metadata": {fi.TARGETS: targets, fi.STARTED: ago(started)}, "notes": ""}
        return bid

    def __call__(self, *args, timeout=None):
        a = list(args)
        if a[:3] == ["gc", "events", "--seq"]:
            return "999\n"
        if a[:2] == ["gc", "events"]:
            assert a[a.index("--since") + 1] == fi.LOOKBACK, a
            return "".join(json.dumps(e) + "\n" for e in self.events)
        if a[:3] == ["gc", "bd", "list"]:
            return json.dumps([b for b in self.beads.values() if "--all" in a or b["status"] != "closed"])
        if a[:3] == ["gc", "bd", "create"]:
            self.next += 1
            bid = f"ma-{self.next}"
            self.beads[bid] = {"id": bid, "status": "open", "title": a[3],
                               "metadata": json.loads(a[a.index("--metadata") + 1]),
                               "description": a[a.index("-d") + 1], "notes": ""}
            return json.dumps({"id": bid})
        if a[:3] == ["gc", "bd", "update"]:
            bead = self.beads[a[3]]
            for i, x in enumerate(a):
                if x == "--set-metadata":
                    k, v = a[i + 1].split("=", 1)
                    bead["metadata"][k] = v
                elif x == "--append-notes":
                    bead["notes"] += a[i + 1]
                elif x == "--status":
                    bead["status"] = a[i + 1]
                elif x == "-d":
                    bead["description"] = a[i + 1]
            return ""
        if a[:3] == ["gc", "bd", "close"]:
            self.beads[a[3]]["status"] = "closed"
            self.beads[a[3]]["close_reason"] = a[a.index("--reason") + 1]
            return ""
        if a[:3] == ["gc", "session", "close"]:
            self.closed_sessions.append(a[3])
            return ""
        if a[:2] == ["gc", "sling"]:
            self.slung.append(a[3])
            return ""
        if a[:3] == ["gc", "event", "emit"]:
            self.emitted.append(json.loads(a[a.index("--payload") + 1]))
            return ""
        raise AssertionError(a)


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.gc = FakeGc()
        self.tmp = tempfile.TemporaryDirectory()
        state = Path(self.tmp.name) / "fault-intake.json"
        self.refused = []
        self.taken = []
        def take(targets, holder, actor, now):
            self.taken.append((tuple(targets), holder))
            return ([], list(self.refused))
        self.peer = FakeRemotePeer(default=CommandResult(0, "2026-12-19T09:59 jellyfin[1]: config missing\n", ""))
        for p in (mock.patch.object(fi, "run", self.gc), mock.patch.object(fi, "STATE", state),
                  mock.patch.object(fi, "LOCK", state.with_suffix(".lock")),
                  mock.patch.object(fi, "now_utc", lambda: NOW), mock.patch.object(fi, "deadline"),
                  mock.patch.object(fi.unit_claims, "take", take),
                  mock.patch.object(fi, "PEER", self.peer)):
            p.start()
            self.addCleanup(p.stop)
        state.write_text(json.dumps({"cursor": 99}))
        self.state = state

    def tearDown(self):
        self.tmp.cleanup()

    def filed(self):
        return [b for b in self.gc.beads.values() if "description" in b]

    def test_an_unreachable_host_is_said_not_a_traceback(self):
        self.peer._default = CommandResult(255, "", "ssh: connect to host: timed out")
        self.assertEqual(fi.journal("loving-kypris/jellyfin"),
                         "\n\nJournal: could not read it (unreachable, exit 255).")

    def test_new_fault_files_claims_and_slings(self):
        self.gc.fault("jellyfin.service", "f-1")
        self.assertEqual(fi.main(), 0)
        [bead] = self.filed()
        self.assertEqual(bead["metadata"][fi.TARGETS], "loving-kypris/jellyfin")
        self.assertEqual(bead["metadata"][fi.ATTEMPT], "1")
        self.assertIn("f-1", bead["description"])
        self.assertIn("config missing", bead["description"])
        self.assertEqual(self.peer.calls, [("host", "journalctl --user -u jellyfin.service -n 20 "
                                                   "--no-pager -o short-iso")])
        self.assertIn("Gates:", bead["description"])
        self.assertEqual(self.gc.slung, [bead["id"]])
        self.assertEqual(self.taken, [(("loving-kypris/jellyfin",), bead["id"])])
        self.assertEqual(self.gc.emitted[-1]["state"], "working")
        self.assertEqual(json.loads(self.state.read_text())["cursor"], 100)
        self.gc.slung.clear()
        fi.main()  # the same event is not handled twice
        self.assertEqual(self.gc.slung, [])

    def test_repeat_joins_the_running_agent(self):
        bid = self.gc.bead("loving-kypris/jellyfin", started=10)
        self.gc.fault("jellyfin.service", "f-2")
        fi.main()
        self.assertEqual(self.gc.slung, [])
        self.assertIn("f-2", self.gc.beads[bid]["notes"])
        self.assertIn("f-2", self.gc.beads[bid]["metadata"][fi.FAULTS])

    def test_three_units_in_two_minutes_are_one_incident(self):
        for i, unit in enumerate(("a.service", "b.service", "c.service")):
            self.gc.fault(unit, f"f-{i}")
        fi.main()
        self.assertEqual(len(self.gc.slung), 1)
        [bead] = self.filed()
        self.assertEqual(bead["metadata"][fi.TARGETS].split(),
                         ["loving-kypris/a", "loving-kypris/b", "loving-kypris/c"])
        self.assertEqual(bead["metadata"][fi.INCIDENT], "yes")
        self.assertIn("shared cause", bead["notes"])

    def test_unrelated_fault_later_gets_its_own_agent(self):
        self.gc.bead("loving-kypris/a", started=5)
        self.gc.fault("b.service", "f-b")
        fi.main()
        self.assertEqual(len(self.gc.slung), 1)

    def test_cooldown_per_unit(self):
        self.gc.bead("loving-kypris/a", status="closed", started=20, closed=10)
        self.gc.fault("a.service", "f-a")
        self.gc.fault("b.service", "f-b")
        fi.main()
        self.assertEqual(len(self.gc.slung), 1)  # b only
        self.assertIn("cooldown", self.gc.emitted[0]["note"])

    def test_stops_after_three_attempts_in_an_hour(self):
        for m in (50, 34, 18):
            self.gc.bead("loving-kypris/a", status="closed", started=m, closed=m - 1, reason=f"restarted {m}")
        self.gc.fault("a.service", "f-a")
        fi.main()
        self.assertEqual(self.gc.slung, [])
        self.assertEqual(self.gc.emitted[0]["state"], "explained")
        self.assertIn("restarted 18", self.gc.emitted[0]["note"])

    def test_third_attempt_is_told_to_leave_it_safe(self):
        for m in (50, 30):
            self.gc.bead("loving-kypris/a", status="closed", started=m, closed=m - 5)
        self.gc.fault("a.service", "f-a")
        fi.main()
        [bead] = self.filed()
        self.assertEqual(bead["metadata"][fi.ATTEMPT], "3")
        self.assertIn("safe state", bead["description"])

    def test_refused_claim_says_change_nothing(self):
        self.refused = ["loving-kypris/a (held by shepherd for ma-9)"]
        self.gc.fault("a.service", "f-a")
        fi.main()
        [bead] = self.filed()
        self.assertIn("change nothing", bead["description"])

    def test_owner_keep_markers_reach_the_agent(self):
        quadlets = Path(self.tmp.name) / "openclaw.quadlets"
        quadlets.write_text("# FileName=jellyfin\n[Container]\n"
                            "# owner-keep: Memory=4G reason=\"transcodes\" decided=2026-12-19\nMemory=4G\n")
        with mock.patch.object(fi, "QUADLETS", quadlets):
            self.gc.fault("jellyfin.service", "f-1")
            fi.main()
        [bead] = self.filed()
        self.assertIn("keeps Memory=4G (transcodes)", bead["description"])

    def test_a_fault_agent_past_its_time_limit_is_ended(self):
        old = self.gc.bead("loving-kypris/a", status="in_progress", started=31)
        self.gc.beads[old]["metadata"]["gc.session_name"] = "fault-s1"
        young = self.gc.bead("loving-kypris/b", status="in_progress", started=5)
        fi.main()
        self.assertEqual(self.gc.beads[old]["status"], "closed")
        self.assertEqual(self.gc.beads[old]["metadata"]["marble.fault_outcome"], "failed")
        self.assertEqual(self.gc.closed_sessions, ["fault-s1"])
        self.assertEqual(self.gc.beads[young]["status"], "in_progress")

    def failover_setup(self, replacement):
        bid = self.gc.bead("loving-kypris/a", status="in_progress", started=3)
        self.gc.beads[bid]["metadata"]["gc.session_id"] = "s-1"
        model_file = Path(self.tmp.name) / "model"
        model_file.write_text("opencode/mimo-free\n")
        ledger = mock.Mock(MODEL_FILE=model_file)
        ledger.ref_of.side_effect = lambda m: m
        ledger.quota_key.side_effect = lambda p, m: m
        ledger.load_quotas.return_value = {}
        ledger.record_quota.return_value = {"until": "x"}
        ledger.next_free_model.return_value = (replacement, "zen", [])
        ledger.peek_quota.return_value = "free usage limit reached, retrying in 5 hours"
        ledger.model_in_use.return_value = "opencode/mimo-free"
        patcher = mock.patch.object(fi, "model_ledger", lambda: ledger)
        patcher.start()
        self.addCleanup(patcher.stop)
        return bid, model_file, ledger

    def test_a_fault_agent_on_a_spent_provider_moves_at_once(self):
        bid, model_file, pick = self.failover_setup("opencode/deepseek-free")
        fi.main()
        self.assertEqual(model_file.read_text().strip(), "opencode/deepseek-free")
        self.assertEqual(self.gc.slung, [bid])
        self.assertEqual(self.gc.beads[bid]["status"], "open")
        self.assertEqual(self.gc.beads[bid]["metadata"][fi.FAILOVER], "s-1")
        self.assertEqual(self.gc.closed_sessions, ["s-1"])
        self.assertIn("opencode/mimo-free", pick.next_free_model.call_args[0][0])
        # The block names the fault bead it was seen on, not a pass this order never ran.
        self.assertEqual(pick.record_quota.call_args[0][4], bid)
        self.gc.slung.clear()
        self.gc.beads[bid]["status"] = "in_progress"
        fi.main()  # the same session is not moved twice
        self.assertEqual(self.gc.slung, [])

    def test_no_free_model_leaves_the_bead_to_the_time_limit(self):
        bid, model_file, _pick = self.failover_setup(None)
        fi.main()
        self.assertEqual(model_file.read_text().strip(), "opencode/mimo-free")
        self.assertEqual(self.gc.slung, [])
        self.assertIn("no free model", self.gc.beads[bid]["notes"])

    def test_first_run_starts_at_head(self):
        self.state.unlink()
        self.gc.fault("a.service", "f-a")
        fi.main()
        self.assertEqual(json.loads(self.state.read_text())["cursor"], 999)
        self.assertEqual(self.gc.slung, [])


class OrdersTest(unittest.TestCase):
    def test_orders_replace_the_reflex(self):
        self.assertFalse((CITY / "orders" / "homelab-reflex.toml").exists())
        event = tomllib.loads((CITY / "orders" / "homelab-fault.toml").read_text())["order"]
        self.assertEqual((event["trigger"], event["on"], event["exec"]),
                         ("event", "homelab.fault", "assets/fault-intake.py"))
        self.assertNotIn("cooldown", event)
        sweep = tomllib.loads((CITY / "orders" / "homelab-fault-sweep.toml").read_text())["order"]
        self.assertEqual(sweep["exec"], "assets/fault-intake.py")
        agent = tomllib.loads((CITY / "agents" / "fault" / "agent.toml").read_text())
        self.assertGreaterEqual(agent["max_active_sessions"], 2)


if __name__ == "__main__":
    unittest.main()
