#!/usr/bin/env python3
"""Idle control-loop CPU knobs in marble/city/city.toml (bead home-manager-832c.11.28.1).

On 2026-12-01 the marble container sat at ~3.9 cores with no pass open. Two of
the measured sources are cut with native Gas City knobs: the core pack's
cross-rig-deps order (Marble has no cross-rig deps) and the 2 s nudge poller
cycle.
"""
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1] / "city.toml"
AGENTS = CITY.parent / "agents"


def city():
    with CITY.open("rb") as handle:
        return tomllib.load(handle)


class IdleCpuKnobs(unittest.TestCase):
    def test_cross_rig_deps_is_skipped_with_its_lift_condition(self):
        self.assertIn("cross-rig-deps", city()["orders"]["skip"])
        text = CITY.read_text()
        self.assertIn("depends_on_external", text)
        self.assertIn("Lift this skip if Marble ever links beads", text)

    def test_the_skip_keeps_the_existing_entries(self):
        skip = city()["orders"]["skip"]
        self.assertIn("mol-dog-stale-db", skip)
        # binding-snapshot was lifted when the factory moved to Gas City edge
        # with commit-aligned packs (beads home-manager-832c.9.1 and .15.7).
        self.assertNotIn("binding-snapshot", skip)

    def test_the_nudge_poller_runs_slower_than_the_2s_default(self):
        interval = city()["session"]["nudge_poll_interval"]
        self.assertTrue(interval.endswith("s"))
        self.assertGreaterEqual(int(interval[:-1]), 10)
        # Slower, but still far below a pass step's minutes.
        self.assertLessEqual(int(interval[:-1]), 30)


class DoltRemotesPatrol(unittest.TestCase):
    def test_the_patrol_is_skipped_with_its_lift_condition(self):
        # bead home-manager-832c.33: Marble has no Dolt remote by design.
        self.assertIn("dolt-remotes-patrol", city()["orders"]["skip"])
        text = CITY.read_text()
        self.assertIn("Lift this skip if Marble should push Dolt off", text)
        self.assertIn("GC_DOLT_REMOTE_OC", text)


class WakeNudgeOrders(unittest.TestCase):
    """nudge-on-route and cascade-nudge-on-blocker-close (bead home-manager-832c.11.28.1.1).

    Both only wake warm-idle workers. Skipping them is safe while no Marble
    agent waits in its session for routed work; the second test holds that.
    """

    def test_both_wake_nudge_orders_are_skipped_with_their_lift_condition(self):
        skip = city()["orders"]["skip"]
        self.assertIn("nudge-on-route", skip)
        self.assertIn("cascade-nudge-on-blocker-close", skip)
        text = CITY.read_text()
        self.assertIn("Lift this\n# skip if Marble adds an agent that stays alive between steps", text)

    def test_no_marble_agent_waits_in_its_session_for_routed_work(self):
        agents = sorted(p for p in AGENTS.iterdir() if (p / "agent.toml").is_file())
        self.assertEqual([p.name for p in agents], ["fault", "maintainer", "reviewer", "runner", "scout", "shepherd"])
        for agent in agents:
            with (agent / "agent.toml").open("rb") as handle:
                conf = tomllib.load(handle)
            with self.subTest(agent=agent.name):
                # The fault agent runs up to 3 sessions, one per fault bead
                # (ticket #1107); each still works one routed step and ends.
                self.assertLessEqual(conf.get("max_active_sessions", 1), 3 if agent.name == "fault" else 1)
                if conf.get("lifecycle") == "one_shot":
                    continue
                # A non-one_shot agent must claim its one step on start and end
                # its session after it, so a routed step always gets a fresh
                # session from the reconciler instead of a nudge.
                prompt = (agent / "prompt.template.md").read_text()
                self.assertIn("Each session works exactly one routed step", prompt)
                self.assertIn("gc hook --claim", prompt)


if __name__ == "__main__":
    unittest.main()
