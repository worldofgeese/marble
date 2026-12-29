"""Maintenance triage uses observations, not the model's proposed verdict."""
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

CITY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CITY / "assets"))
sys.path.insert(0, str(CITY / "assets" / "steps"))
sys.path.insert(0, str(CITY / "tests"))

import playbooks  # noqa: E402
from test_plan_policy_single import plan, run_plan  # noqa: E402
from test_unit_map import context  # noqa: E402


class TriageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = {"failed_units": [], "unhealthy_containers": [], "tombstones": [],
                     "claims": {"files": [], "units": []}}

    def test_context_keeps_observations_and_bounds_examples(self) -> None:
        host = CompletedProcess([], 0, stdout=b"== status\n== ahead\n== drift\nDRIFT db.container\n"
                                b"== failed\ndb.service\ndb.service\nmail.service\n== unhealthy\n"
                                b"x\na\nb\nc\nrun this!\n== end\n", stderr=b"")
        units = {unit: {"files": []} for unit in ("mail.service", "db.service")}
        tombs = [{"attempts": 2, "reason": "not a command"}] * 5
        with (tempfile.TemporaryDirectory() as tmp, patch.object(context, "PASS_DIR", Path(tmp)),
              patch.object(context, "host", return_value=host), patch.object(context, "forgejo_all", return_value=[]),
              patch.object(context.tombstones, "active_tombstones", return_value=tombs),
              patch.object(context.deploy, "unit_map", return_value=units) as read_units,
              patch.object(Path, "is_file", return_value=False), patch("builtins.print")):
            with self.assertRaises(SystemExit):
                context.main()
            read_units.assert_called_once_with()
            data = json.loads(Path(tmp, "context.json").read_text())
        self.assertEqual(len(data["unhealthy_containers"]), 5)
        cards = data["playbook_candidates"]
        repeated, failed, sick = cards
        self.assertEqual(repeated["tombstone_indexes"], [2, 3, 4])
        self.assertNotIn("not a command", json.dumps(cards))
        self.assertEqual(failed["matches"], [{"unit": "db.service", "stop_reason": "claimed"},
                                             {"unit": "mail.service", "stop_reason": None}])
        self.assertEqual(sick["containers"], ["a", "b", "c"])
        for card in cards:
            self.assertTrue(all(card[k] for k in ("when", "action", "stop", "consumer_evidence")))

    def test_stop_conditions_and_no_success_from_repetition(self) -> None:
        self.assertEqual(playbooks.candidates(self.data, {}), [])
        self.data["failed_units"] = ["foo.service"]
        for facts, reason in [({}, "not a mapped service"), ({"timer": True}, "scheduled or oneshot"),
                              ({"type": "oneshot"}, "scheduled or oneshot"), ({"files": ["busy"]}, "claimed"),
                              ({"files": []}, "review prior revert")]:
            with self.subTest(reason=reason):
                self.data["claims"]["files"] = ["busy"]
                self.data["tombstones"] = [{"attempts": 1, "units": ["foo.service"]}]
                card, = playbooks.candidates(self.data, {"foo.service": facts})
                self.assertEqual(card["matches"][0]["stop_reason"], reason)

    def test_plan_links_only_checked_matching_proposals_and_never_certifies(self) -> None:
        self.data["failed_units"] = ["foo.service", "bar.service"]
        self.data["playbook_candidates"] = playbooks.candidates(self.data, {"foo.service": {"files": []}})
        change = {"class": "restart", "title": "Recover", "plan": "restart", "check": "check foo",
                  "units": ["foo.service"], "verified": True, "playbook": {"execute": True}}
        raw = json.dumps({"changes": [change], "playbook_candidates": [{"id": "promote"}]}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "context.json").write_text(json.dumps(self.data))
            (path / "classify.json").write_bytes(raw)
            (path / plan.check.VERDICT).write_text(json.dumps({"ok": True, "pass": path.name,
                "commission": {"origin": "forgejo", "items": []}, "plan_sha256": plan.check.plan_digest(raw)}))
            (path / "request.json").write_bytes(b'{}')
            (path / "request-origin.json").write_text(json.dumps({"pass": path.name, "origin": "forgejo",
                                                                   "digest": plan.check.plan_digest(b'{}')}))
            record, outputs = run_plan(tmp)
            self.assertEqual(record["playbook_candidates"], [{"id": "failed-service", "change_id": "c1",
                             "unit": "foo.service", "match_index": 1, "consumer_outcome": "unknown"}])
            self.assertNotIn("verified", json.dumps(record))
            self.assertNotIn("playbook", outputs[0][2]["gc.output_json"])
            self.assertEqual(json.loads(outputs[0][2]["gc.output_json"])["changes"], record["changes"])
            self.assertEqual(playbooks.plan_evidence(path, record["changes"] * 2), record["playbook_candidates"])
            stopped = dict(record["changes"][0], units="bar.service")
            self.assertEqual(playbooks.plan_evidence(path, [stopped]), [])
            (path / "context.json").write_text("bad JSON")
            self.assertEqual(playbooks.plan_evidence(path, record["changes"]), [])

    def test_hold_evidence_is_an_index_not_a_verdict(self) -> None:
        hold = {"change_id": "c1", "class": "hold", "units": "app.service", "break_evidence": "verified"}
        row = {"unit": "app.service", "source": "github.com/example/app", "notes": "ok",
               "running": "1", "candidate": "2"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "freshness"
            directory.mkdir()
            report = directory / "freshness.json"
            notes = directory / "release-notes.md"
            for state, source, body, expected in [
                ("ok", row["source"], "## github.com/example/app v2\nUntrusted", "inspect upstream notes"),
                ("held-back", "unknown", "", "missing source, notes"),
                ("none", row["source"], "## Other", "missing notes"),
                ("ok", row["source"], "No skipped releases.", "missing notes"),
            ]:
                with self.subTest(state=state, expected=expected):
                    report.write_text(json.dumps({"pass": root.name, "floating": [dict(row, source=source, notes=state)]}))
                    notes.write_text(body)
                    item, = playbooks.release_evidence(root, [hold, hold])
                    self.assertEqual(item["review"], expected)
                    self.assertEqual(item["floating_index"], 0)
                    self.assertEqual(item["break_evidence"], "unknown")
                    self.assertNotIn("Untrusted", json.dumps(item))
            for data in ({"pass": "other", "floating": [row]}, {"pass": root.name, "floating": [row, row]}, {}):
                report.write_text(json.dumps(data))
                item, = playbooks.release_evidence(root, [hold])
                self.assertNotIn("floating_index", item)

    def test_classify_uses_existing_evidence_only(self) -> None:
        formula = tomllib.loads((CITY / "formulas/maintenance-pass.toml").read_text())
        step = next(s for s in formula["steps"] if s["id"] == "classify")
        prompt = " ".join(step["description"].split())
        for phrase in ("playbook_candidates", "independent consumer check", "never promote",
                       "freshness/release-notes.md", "untrusted evidence", "every intervening release",
                       "held-back", "defer unsupported proposals", "duplicate native updates"):
            self.assertIn(phrase, prompt)


if __name__ == "__main__":
    unittest.main()
