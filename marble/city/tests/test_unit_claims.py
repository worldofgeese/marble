"""Claim beads (ticket #1106): one bead per unit or machine, taken with bd's
atomic claim, a 45-minute lease, freed by the sweep."""
import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True
import unit_claims as uc  # noqa: E402

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)


class FakeBd:
    """The few bd commands the claims use, over an in-memory store."""

    def __init__(self):
        self.beads, self.next, self.calls = {}, 0, []
        self.down = False

    def add(self, target, holder, actor, until, created, status="in_progress"):
        self.next += 1
        bid = f"ma-{self.next}"
        self.beads[bid] = {"id": bid, "status": status, "assignee": actor, "labels": [uc.LABEL],
                           "created_at": created,
                           "metadata": {uc.TARGET: target, uc.HOLDER: holder, uc.UNTIL: until}}
        return bid

    def __call__(self, *args, timeout=None):
        self.calls.append(args)
        if self.down:
            raise subprocess.CalledProcessError(1, args, stderr="dolt is down")
        assert args[:2] == ("gc", "bd"), args
        cmd, rest = args[2], list(args[3:])
        if cmd == "list":
            return json.dumps([b for b in self.beads.values() if b["status"] != "closed"])
        if cmd == "create":
            meta = json.loads(rest[rest.index("--metadata") + 1])
            self.next += 1
            bid = f"ma-{self.next}"
            self.beads[bid] = {"id": bid, "status": "open", "assignee": None, "labels": [uc.LABEL],
                               "created_at": f"2026-12-19T10:00:{self.next:02d}Z", "metadata": meta}
            return json.dumps(self.beads[bid])
        if cmd == "update":
            bead = self.beads[rest[0]]
            if "--claim" in rest:
                actor = rest[rest.index("--actor") + 1]
                if bead["status"] == "in_progress" and bead["assignee"] != actor:
                    raise subprocess.CalledProcessError(1, args, stderr="issue already claimed")
                bead.update(status="in_progress", assignee=actor)
            if "--set-metadata" in rest:
                key, value = rest[rest.index("--set-metadata") + 1].split("=", 1)
                bead["metadata"][key] = value
            return ""
        if cmd == "close":
            self.beads[rest[0]]["status"] = "closed"
            return ""
        if cmd == "show":
            if rest[0] not in self.beads:
                raise subprocess.CalledProcessError(1, args, stderr=f"Error: issue {rest[0]} not found")
            return json.dumps([self.beads[rest[0]]])
        raise AssertionError(args)


class ClaimTest(unittest.TestCase):
    def setUp(self):
        self.bd = FakeBd()
        patch = mock.patch.object(uc.workflows, "run", self.bd)
        patch.start()
        self.addCleanup(patch.stop)

    def live(self):
        return {c["target"]: c for c in uc.live(NOW)}

    def test_targets_name_the_host_and_drop_service(self):
        self.assertEqual(uc.target("foundryvtt.service"), "loving-kypris/foundryvtt")
        self.assertEqual(uc.target("backup.timer"), "loving-kypris/backup.timer")
        self.assertEqual(uc.target("paphos/*"), "paphos/*")

    def test_a_machine_claim_covers_every_unit_on_it_only(self):
        self.assertTrue(uc.conflicts("loving-kypris/*", "loving-kypris/foundryvtt"))
        self.assertTrue(uc.conflicts("loving-kypris/foundryvtt", "loving-kypris/*"))
        self.assertFalse(uc.conflicts("paphos/*", "loving-kypris/foundryvtt"))
        self.assertFalse(uc.conflicts("loving-kypris/a", "loving-kypris/b"))

    def test_a_claim_is_an_in_progress_bead_with_a_45_minute_lease(self):
        ids, refused = uc.take(["foundryvtt.service"], "ma-fault1", "fault-agent", NOW)
        self.assertEqual(refused, [])
        [bid] = ids
        bead = self.bd.beads[bid]
        self.assertEqual((bead["status"], bead["assignee"]), ("in_progress", "fault-agent"))
        self.assertEqual(bead["metadata"][uc.UNTIL], "2026-12-19T10:45:00Z")
        self.assertIn(("gc", "bd", "update", bid, "--claim", "--actor", "fault-agent"), self.bd.calls)

    def test_a_second_agent_is_refused_and_told_who_holds_it(self):
        uc.take(["foundryvtt"], "ma-fault1", "fault-agent", NOW)
        ids, refused = uc.take(["foundryvtt"], "ma-pass2", "runner", NOW)
        self.assertEqual(ids, [])
        self.assertEqual(refused, ["loving-kypris/foundryvtt is held by fault-agent for ma-fault1"])

    def test_a_machine_claim_waits_for_unit_claims_and_the_other_way(self):
        uc.take(["foundryvtt"], "ma-fault1", "fault-agent", NOW)
        self.assertTrue(uc.take(["loving-kypris/*"], "ma-topgrade", "topgrade", NOW)[1])
        self.assertFalse(uc.take(["paphos/*"], "ma-topgrade", "topgrade", NOW)[1])
        self.assertTrue(uc.take(["paphos/caddy"], "ma-fault3", "fault-agent", NOW)[1])

    def test_an_incident_claims_all_its_units_or_none(self):
        uc.take(["b"], "ma-fault1", "fault-agent", NOW)
        ids, refused = uc.take(["a", "b", "c"], "ma-incident", "fault-agent", NOW)
        self.assertEqual(ids, [])
        self.assertEqual(sorted(self.live()), ["loving-kypris/b"])
        ids, refused = uc.take(["a", "c"], "ma-incident", "fault-agent", NOW)
        self.assertEqual((len(ids), refused), (2, []))

    def test_taking_again_renews_instead_of_adding_a_bead(self):
        [first], _ = uc.take(["a"], "ma-fault1", "fault-agent", NOW)
        [again], _ = uc.take(["a"], "ma-fault1", "fault-agent", NOW + timedelta(minutes=30))
        self.assertEqual(first, again)
        self.assertEqual(self.live()["loving-kypris/a"]["until"], NOW + timedelta(minutes=75))

    def test_two_agents_at_the_same_moment_leave_the_older_bead(self):
        # Another agent's bead was created first but not yet visible to the first check.
        real_live = uc.live
        calls = []

        def late(now=None):
            calls.append(1)
            if len(calls) == 2:  # after this agent created its own bead
                self.bd.add("loving-kypris/a", "ma-other", "other", "2026-12-19T10:45:00Z",
                            "2026-12-19T09:59:59Z")
            return real_live(now)
        with mock.patch.object(uc, "live", late):
            ids, refused = uc.take(["a"], "ma-fault1", "fault-agent", NOW)
        self.assertEqual(ids, [])
        self.assertEqual(refused, ["loving-kypris/a was claimed by another agent at the same moment"])
        self.assertEqual([c["holder"] for c in uc.live(NOW)], ["ma-other"])

    def test_renew_and_release(self):
        uc.take(["a", "b"], "ma-fault1", "fault-agent", NOW)
        self.assertEqual(len(uc.renew("ma-fault1", NOW + timedelta(minutes=40))), 2)
        self.assertEqual(self.live()["loving-kypris/a"]["until"], NOW + timedelta(minutes=85))
        self.assertEqual(len(uc.release("ma-fault1")), 2)
        self.assertEqual(uc.live(NOW), [])

    def test_an_expired_claim_blocks_nobody_and_the_sweep_frees_it(self):
        self.bd.add("loving-kypris/a", "ma-dead", "fault-agent", "2026-12-19T09:59:00Z", "2026-12-19T09:00:00Z")
        self.bd.beads["ma-dead"] = {"id": "ma-dead", "status": "in_progress", "metadata": {}}
        self.assertEqual(uc.held_by_others(["a"], now=NOW), [])
        freed = uc.sweep(NOW)
        self.assertEqual(len(freed), 1)
        self.assertIn("lease ran out at 2026-12-19T09:59:00Z", freed[0])
        self.assertEqual(uc.live(NOW), [])

    def test_the_sweep_frees_a_claim_whose_holder_closed_and_keeps_a_live_one(self):
        self.bd.beads["ma-done"] = {"id": "ma-done", "status": "closed", "metadata": {}}
        self.bd.beads["ma-busy"] = {"id": "ma-busy", "status": "in_progress", "metadata": {}}
        self.bd.add("loving-kypris/a", "ma-done", "fault-agent", "2026-12-19T10:30:00Z", "2026-12-19T09:50:00Z")
        self.bd.add("loving-kypris/b", "ma-busy", "fault-agent", "2026-12-19T10:30:00Z", "2026-12-19T09:50:00Z")
        self.bd.add("loving-kypris/c", "ma-gone", "fault-agent", "2026-12-19T10:30:00Z", "2026-12-19T09:50:00Z")
        freed = uc.sweep(NOW)
        self.assertEqual(len(freed), 2)
        self.assertEqual(sorted(self.live()), ["loving-kypris/b"])

    def test_a_gate_reads_other_holders_only(self):
        uc.take(["radicale"], "ma-fault1", "fault-agent", NOW)
        self.assertEqual(uc.held_by_others(["radicale.service"], holder="ma-pass", now=NOW),
                         ["loving-kypris/radicale (held by fault-agent for ma-fault1)"])
        self.assertEqual(uc.held_by_others(["radicale.service"], holder="ma-fault1", now=NOW), [])

    def test_bd_down_is_a_claim_error_and_takes_nothing(self):
        self.bd.down = True
        with self.assertRaises(uc.ClaimError):
            uc.held_by_others(["a"], now=NOW)
        self.assertEqual(uc.main(["list"]), 2)

    def test_the_cli_exits_1_on_a_refusal(self):
        uc.take(["a"], "ma-fault1", "fault-agent")  # the CLI uses the clock, so the claim must too
        self.assertEqual(uc.main(["take", "--holder", "ma-2", "--actor", "x", "a"]), 1)
        self.assertEqual(uc.main(["take", "--holder", "ma-2", "--actor", "x", "b"]), 0)


if __name__ == "__main__":
    unittest.main()
