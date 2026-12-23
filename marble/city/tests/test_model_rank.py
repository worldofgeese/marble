#!/usr/bin/env python3
"""Marble ranks its free models from evidence, then orders the combo by it
(bead home-manager-832c.10.11).

The combo's order used to be the allowlist's order, which is provider-grouped:
every GPU-hosted model came before every Google model whatever the measured
strength. The ranking is now a checked-in evidence table, a cached catalog and
the tiers a pass records, rendered by `assets/model_rank.py` into one document
that the applier reads (`omniroute-free.py --ranking`). These checks pin the
merge rules (a human pin, then a cited measurement, then a pass's tier, then the
models nothing vouches for, last and in catalog order), the retirement and
outage behaviour, the staleness gate the order fires on, and that no ranking
artifact can carry a credential.

No API, no key, no container: the catalog is a fixture, the evidence table is a
fixture, and the "secret" is a placeholder that never leaves the test.
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import shutil
import tempfile
import tomllib
import unittest
from unittest import mock
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import model_catalog  # noqa: E402
import model_rank  # noqa: E402

PLACEHOLDER = "placeholder-not-a-credential"
TODAY = date(2026, 11, 30)
LMARENA_DAY = "2026-11-22"
AA_DAY = "2026-11-30"


def expires(observed, days=90):
    return (date.fromisoformat(observed) + timedelta(days=days)).isoformat()


def sources():
    return {
        "lmarena": {"label": "LMArena", "url": "https://lmarena.invalid",
                    "observed": LMARENA_DAY,
                    "normalize": {"kind": "linear", "from": [1300, 1500], "to": [0, 100]}},
        "aa": {"label": "Artificial Analysis", "url": "https://aa.invalid",
               "observed": AA_DAY,
               "normalize": {"kind": "aa-to-elo", "intercept": 1348.4,
                             "slope": 4.4437, "then": "lmarena"}},
    }


def evidence_rows():
    """ref -> (source, raw, score): the scores the normalization must produce."""
    return {
        "nvidia/nem-a": ("lmarena", 1500, 100.0),
        "gemini/gem-a": ("lmarena", 1450, 75.0),
        "groq/gpt-oss": ("aa", 10, 46.42),
        "cohere/cmd-a": ("lmarena", 1350, 25.0),
    }


def evidence_table(rows=None):
    rows = evidence_rows() if rows is None else rows
    models = {}
    for ref, (source, raw, score) in rows.items():
        observed = sources()[source]["observed"]
        models[ref] = {"score": score, "raw": raw, "source": source,
                       "observed": observed, "expires": expires(observed),
                       "note": f"fixture measurement for {ref}"}
    return {"schema": 1, "ranked_at": TODAY.isoformat(), "sources": sources(),
            "tiers": {"scale": {"1": 70, "2": 60, "3": 50, "4": 40, "5": 30}},
            "models": models}


def catalog(providers=None, retired=None):
    return {"schema": 1, "updated": f"{LMARENA_DAY}T00:00:00Z", "gateway": "/api/pricing/models",
            "providers": providers if providers is not None else {
                "gemini": {"ok": True, "models": ["gem-a"]},
                "nvidia": {"ok": True, "models": ["nem-a"]},
                "groq": {"ok": True, "models": ["gpt-oss"]},
                "cohere": {"ok": True, "models": ["cmd-a", "cmd-unknown"]},
            },
            "retired": retired or {}}


ALLOWED = ["nvidia/nem-a", "gemini/gem-a", "groq/gpt-oss", "cohere/cmd-a",
           "cohere/cmd-unknown"]


class State(unittest.TestCase):
    """A throwaway state directory: catalog.json, tiers.json, the ranking."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.evidence = self.root / "model-rank.json"
        self.evidence.write_text(json.dumps(evidence_table()))
        gate = mock.patch.object(model_rank, "pass_gate", return_value=None)
        gate.start()
        self.addCleanup(gate.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def store(self, catalog_doc=None, tiers_doc=None):
        (self.state / "catalog.json").write_text(json.dumps(catalog_doc or catalog()))
        if tiers_doc is not None:
            (self.state / "tiers.json").write_text(json.dumps(tiers_doc))

    def render(self, today=TODAY, allowed=ALLOWED):
        return model_rank.render(today, self.state, self.evidence, allowed)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = model_rank.main(["--state-dir", str(self.state),
                                    "--evidence", str(self.evidence), *args])
        return code


class Ranking(State):
    """The merge rules, in order: pin, cited, classified, unvouched last."""

    def test_the_strongest_cited_model_leads_and_the_combo_follows_it(self):
        self.store()
        document = self.render()
        self.assertEqual(document["order"],
                         ["nvidia/nem-a", "gemini/gem-a", "groq/gpt-oss",
                          "cohere/cmd-a", "cohere/cmd-unknown"])
        self.assertEqual(document["head"], "nvidia/nem-a")
        self.assertEqual(document["combo"], ALLOWED)
        self.assertEqual(document["counts"]["ranked"], 4)
        self.assertEqual(document["counts"]["unranked"], 1)

    def test_a_second_source_is_normalized_onto_the_same_scale(self):
        self.store()
        rows = {row["ref"]: row for row in self.render()["models"]}
        self.assertEqual(rows["groq/gpt-oss"]["score"], 46.42)
        self.assertEqual(rows["groq/gpt-oss"]["source"], "aa")

    def test_an_unvouched_model_stays_last_even_when_the_catalog_lists_it_first(self):
        self.store(catalog_doc=catalog(providers={
            "cohere": {"ok": True, "models": ["cmd-unknown"]},
            "nvidia": {"ok": True, "models": ["nem-a"]},
            "gemini": {"ok": True, "models": ["gem-a"]},
            "groq": {"ok": True, "models": ["gpt-oss"]},
        }))
        document = self.render()
        self.assertEqual(document["order"][-1], "cohere/cmd-unknown")
        self.assertEqual(document["unranked"], ["cohere/cmd-unknown"])
        row = document["models"][-1]
        self.assertEqual(row["status"], "unranked")
        self.assertIsNone(row["score"])
        self.assertIn("no entry in model-rank.json", row["reason"])

    def test_an_unvouched_model_is_never_promoted_by_the_catalog_alone(self):
        self.store()
        document = self.render()
        promoted = [row for row in document["models"]
                    if row["status"] != "unranked" and row["ref"] == "cohere/cmd-unknown"]
        self.assertEqual(promoted, [])
        # Only a recorded tier can move it, and the tier is the pass's evidence.
        tiers = {"models": {"cohere/cmd-unknown": {
            "status": "classified", "tier": "2", "reason": "answered every probe",
            "at": TODAY.isoformat(), "expires": expires(TODAY.isoformat())}}}
        self.store(tiers_doc=tiers)
        document = self.render()
        row = next(row for row in document["models"] if row["ref"] == "cohere/cmd-unknown")
        self.assertEqual(row["status"], "classified")
        self.assertEqual(row["score"], 60.0)
        self.assertEqual(document["order"][0], "nvidia/nem-a")

    def test_a_classified_model_ranks_between_the_cited_and_the_unvouched(self):
        self.store(tiers_doc={"models": {
            "cohere/cmd-a": {"status": "classified", "tier": "2",
                             "reason": "retired from the floor table, still served",
                             "at": TODAY.isoformat(),
                             "expires": expires(TODAY.isoformat())}}})
        table = evidence_table()
        del table["models"]["cohere/cmd-a"]
        self.evidence.write_text(json.dumps(table))
        document = self.render()
        refs = document["order"]
        self.assertEqual(refs[-2:], ["cohere/cmd-a", "cohere/cmd-unknown"])
        row = next(row for row in document["models"] if row["ref"] == "cohere/cmd-a")
        self.assertEqual((row["status"], row["source"]), ("classified", "tier"))

    def test_a_human_pin_leads_even_with_a_lower_score(self):
        self.store(tiers_doc={"models": {"cohere/cmd-a": {
            "status": "human_pin", "rank": 1, "reason": "Tao wants it first"}}})
        document = self.render()
        self.assertEqual(document["order"][0], "cohere/cmd-a")
        self.assertEqual(document["head"], "cohere/cmd-a")
        self.assertEqual(document["models"][0]["status"], "human_pin")

    def test_a_retired_model_leaves_the_ranking_even_with_evidence(self):
        self.store(catalog_doc=catalog(retired={"nvidia/nem-a": LMARENA_DAY}))
        document = self.render()
        self.assertNotIn("nvidia/nem-a", document["order"])
        self.assertNotIn("nvidia/nem-a", document["combo"])
        self.assertEqual(document["head"], "gemini/gem-a")
        self.assertIn("nvidia/nem-a", document["dropped"])

    def test_an_expired_citation_is_still_ranked_and_flagged(self):
        self.store()
        later = date(2100, 1, 1)
        document = self.render(today=later)
        row = next(row for row in document["models"] if row["ref"] == "nvidia/nem-a")
        self.assertEqual(row["status"], "ranked")
        self.assertFalse(row["fresh"])

    def test_a_provider_outage_keeps_that_provider_models(self):
        self.store(catalog_doc=catalog(providers={
            "gemini": {"ok": False, "models": ["gem-a"], "checked": f"{LMARENA_DAY}T00:00:00Z"},
            "nvidia": {"ok": True, "models": ["nem-a"]},
        }))
        document = self.render()
        self.assertEqual(document["order"][:2], ["nvidia/nem-a", "gemini/gem-a"])
        self.assertEqual(document["head"], "nvidia/nem-a")

    def test_the_render_is_deterministic(self):
        self.store()
        self.assertEqual(self.render(), self.render())

    def test_a_blank_note_fails_the_render(self):
        table = evidence_table()
        table["models"]["nvidia/nem-a"]["note"] = "  "
        self.evidence.write_text(json.dumps(table))
        self.store()
        with self.assertRaises(model_rank.Bad):
            self.render()

    def test_a_score_that_disagrees_with_its_raw_value_is_refused(self):
        table = evidence_table()
        table["models"]["nvidia/nem-a"]["score"] = 99.0
        self.evidence.write_text(json.dumps(table))
        self.store()
        with self.assertRaises(model_rank.Bad):
            self.render()

    def test_an_expiry_that_is_not_observed_plus_ninety_days_is_refused(self):
        table = evidence_table()
        table["models"]["nvidia/nem-a"]["expires"] = "2030-01-01"
        self.evidence.write_text(json.dumps(table))
        self.store()
        with self.assertRaises(model_rank.Bad):
            self.render()

    def test_a_model_the_allowlist_does_not_hold_never_joins_the_combo(self):
        self.store()
        document = self.render(allowed=["nvidia/nem-a", "gemini/gem-a"])
        self.assertEqual(document["combo"], ["nvidia/nem-a", "gemini/gem-a"])
        self.assertIn("groq/gpt-oss", document["order"])
        self.assertNotIn("groq/gpt-oss", document["combo"])
        self.assertEqual(document["dropped"], [])


class Membership(State):
    """providers.json decides membership; the ranking only reports what it leaves out
    (bead home-manager-832c.10.18, decision (b))."""

    def test_a_ranked_model_the_table_does_not_admit_is_listed_with_its_reason(self):
        self.store()
        document = self.render(allowed=["nvidia/nem-a", "gemini/gem-a"])
        outside = {entry["ref"]: entry for entry in document["not_admitted"]}
        self.assertEqual(sorted(outside), ["cohere/cmd-a", "groq/gpt-oss"])
        self.assertEqual(outside["groq/gpt-oss"]["status"], "ranked")
        self.assertEqual(outside["groq/gpt-oss"]["reason"],
                         "providers.json does not admit its provider")
        self.assertEqual(document["counts"]["not_admitted"], 2)
        rows = {row["ref"]: row for row in document["models"]}
        self.assertFalse(rows["groq/gpt-oss"]["admitted"])
        self.assertTrue(rows["nvidia/nem-a"]["admitted"])
        self.assertFalse(set(outside) & set(document["combo"]))

    def test_a_model_off_an_admitted_provider_list_says_so(self):
        self.store()
        document = self.render(allowed=["gemini/gem-a", "cohere/cmd-unknown"])
        outside = {entry["ref"]: entry["reason"] for entry in document["not_admitted"]}
        self.assertEqual(outside["cohere/cmd-a"],
                         "providers.json admits its provider but not this model")

    def test_the_head_is_never_a_model_the_table_does_not_admit(self):
        # The top-ranked model is not admitted and nothing admitted can serve:
        # the old fallback named the top-ranked model as the head anyway.
        self.store()
        document = self.render(allowed=[])
        self.assertEqual(document["combo"], [])
        self.assertIsNone(document["head"])
        document = self.render(allowed=["gemini/gem-a"])
        self.assertEqual(document["order"][0], "nvidia/nem-a")
        self.assertEqual(document["head"], "gemini/gem-a")

    def test_the_live_table_keeps_the_combo_inside_its_membership(self):
        self.store()
        allowed = model_rank.allowlist()
        document = self.render(allowed=allowed)
        self.assertTrue(set(document["combo"]) <= set(allowed))
        self.assertTrue(document["head"] is None or document["head"] in allowed)
        self.assertFalse({entry["ref"] for entry in document["not_admitted"]} & set(allowed))


class Staleness(State):
    """The order's gate: render, compare with the stored ranking, say why."""

    def test_no_stored_ranking_is_due(self):
        self.store()
        self.assertEqual(self.run_cli("--status"), 0)

    def vouch_everything(self):
        self.store(tiers_doc={"models": {"cohere/cmd-unknown": {
            "status": "classified", "tier": "5", "reason": "no measurable score",
            "at": TODAY.isoformat(), "expires": expires(TODAY.isoformat())}}})

    def test_a_fresh_render_is_not_due(self):
        self.vouch_everything()
        self.assertEqual(self.run_cli("--render"), 0)
        self.assertEqual(self.run_cli("--status"), 1)

    def test_a_new_catalog_model_is_due_and_named(self):
        self.vouch_everything()
        self.assertEqual(self.run_cli("--render"), 0)
        self.store(catalog(providers={
            "gemini": {"ok": True, "models": ["gem-a"]},
            "nvidia": {"ok": True, "models": ["nem-a"]},
            "groq": {"ok": True, "models": ["gpt-oss"]},
            "cohere": {"ok": True, "models": ["cmd-a", "cmd-unknown"]},
            "kilo-gateway": {"ok": True, "models": ["kilo-auto/free"]},
        }))
        self.assertEqual(self.run_cli("--status"), 0)

    def test_a_provider_that_did_not_answer_is_due(self):
        self.vouch_everything()
        self.run_cli("--render")
        document = json.loads((self.state / "catalog.json").read_text())
        document["providers"]["groq"] = {"ok": False, "models": ["gpt-oss"],
                                         "checked": f"{TODAY.isoformat()}T00:00:00Z"}
        (self.state / "catalog.json").write_text(json.dumps(document))
        self.assertEqual(self.run_cli("--status"), 0)

    def due_ranking(self, updated):
        doc = catalog()
        doc["updated"] = updated
        self.store(doc)  # no stored ranking: due

    def test_a_due_ranking_waits_out_the_minimum_interval(self):
        now = datetime.now(timezone.utc)
        self.due_ranking((now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(self.run_cli("--status"), 1)
        self.due_ranking((now - timedelta(minutes=61)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(self.run_cli("--status"), 0)

    def test_a_due_ranking_yields_to_an_open_or_due_pass(self):
        self.due_ranking("2026-11-22T00:00:00Z")
        with mock.patch.object(model_rank, "pass_gate", return_value="ma-x is open"):
            self.assertEqual(self.run_cli("--status"), 1)
        self.assertEqual(self.run_cli("--status"), 0)

    def test_an_unreadable_pass_gate_holds_the_ranking_back(self):
        self.due_ranking("2026-11-22T00:00:00Z")
        mock.patch.stopall()
        with mock.patch.object(model_rank, "ASSETS", self.root):  # no order-check.py
            sys.modules.pop("order_check", None)
            self.assertIn("could not be read", model_rank.pass_gate())
            self.assertEqual(self.run_cli("--status"), 1)

    def test_a_ranking_from_yesterday_is_current_because_only_the_inputs_count(self):
        self.vouch_everything()
        self.assertEqual(self.run_cli("--render", "--today", "2026-11-29"), 0)
        self.assertEqual(self.run_cli("--status", "--today", "2026-11-30"), 1)


class Check(State):
    """--check exit codes: 0 current, 1 differs, 75 unwritable, 78 unusable."""

    def test_a_fresh_write_checks_clean_and_a_hand_edit_does_not(self):
        self.store()
        self.assertEqual(self.run_cli("--render"), 0)
        self.assertEqual(self.run_cli("--check"), 0)
        stored = json.loads((self.state / "model-ranking.json").read_text())
        stored["order"] = list(reversed(stored["order"]))
        (self.state / "model-ranking.json").write_text(json.dumps(stored))
        self.assertEqual(self.run_cli("--check"), 1)

    def test_a_missing_ranking_is_not_current(self):
        self.store()
        self.assertEqual(self.run_cli("--check"), 1)

    def test_an_unwritable_state_directory_exits_75(self):
        self.store()
        blocked = self.root / "blocked"
        blocked.write_text("not a directory")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = model_rank.main(["--state-dir", str(blocked),
                                    "--evidence", str(self.evidence), "--render"])
        self.assertEqual(code, 75)

    def test_an_unusable_evidence_table_exits_78(self):
        (self.evidence).write_text("{not json")
        self.store()
        self.assertEqual(self.run_cli("--status"), 78)
        self.assertEqual(self.run_cli("--check"), 78)

    def test_the_write_keeps_the_previous_ranking(self):
        self.store()
        self.assertEqual(self.run_cli("--render"), 0)
        first = json.loads((self.state / "model-ranking.json").read_text())
        self.store(catalog_doc=catalog(retired={"nvidia/nem-a": LMARENA_DAY}))
        self.assertEqual(self.run_cli("--render"), 0)
        previous = json.loads((self.state / "ranking.prev.json").read_text())
        self.assertEqual(previous["head"], first["head"])


class Artifacts(State):
    """Nothing a ranking writes may carry a credential."""

    SHAPES = ("/run/secrets", "apiKey", "api_key", "Bearer ", PLACEHOLDER,
              "omniroute_initial_password")

    def test_no_ranking_artifact_carries_a_credential(self):
        self.store()
        self.assertEqual(self.run_cli("--render"), 0)
        written = sorted(self.state.iterdir()) + sorted((CITY / "assets").glob("model-rank.json"))
        self.assertTrue(written)
        for path in written:
            text = path.read_text()
            for shape in self.SHAPES:
                self.assertNotIn(shape, text, f"{path} carries {shape}")

    def test_the_pass_artifact_is_written_for_the_report(self):
        pass_dir = self.root / "pass"
        (pass_dir / "models").mkdir(parents=True)
        self.store()
        document = self.render()
        previous = {}
        artifact = dict(document, movement=model_rank.movement(previous, document))
        (pass_dir / "models" / "ranking.json").write_text(json.dumps(artifact))
        self.assertEqual(artifact["movement"]["moved"], 0)
        self.assertTrue(artifact["movement"]["changed"])

    def test_movement_counts_the_models_that_changed_place(self):
        self.store()
        document = self.render()
        order = document["order"]
        moved = dict(document, order=order[1:] + order[:1], head=order[1])
        movement = model_rank.movement(document, moved)
        self.assertEqual(movement["moved"], len(order))
        self.assertEqual(movement["previousHead"], document["head"])
        self.assertTrue(movement["headChanged"])
        self.assertEqual(movement["gone"], [])
        self.assertEqual(movement["added"], [])


class Catalog(unittest.TestCase):
    """The discovery half: parse, merge, TTL, and never empty a provider."""

    def moment(self, text="2026-11-30T12:00:00Z"):
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    def test_a_grouped_provider_list_reads_like_a_map(self):
        payload = {"data": [{"provider": "gemini", "models": ["models/gem-a"]},
                            {"provider": "groq", "models": [{"id": "gpt-oss"}]}]}
        self.assertEqual(model_catalog.parse_gateway(payload),
                         {"gemini": ["gem-a"], "groq": ["gpt-oss"]})

    def test_a_provider_map_reads_its_model_lists(self):
        payload = {"providers": {"nvidia": {"models": [{"name": "nem-a"}]}}}
        self.assertEqual(model_catalog.parse_gateway(payload), {"nvidia": ["nem-a"]})

    def test_an_unreadable_answer_is_none(self):
        self.assertIsNone(model_catalog.parse_gateway([]))
        self.assertIsNone(model_catalog.parse_gateway({"_meta": 1}))

    def test_retired_models_are_recorded_and_un_retired_when_they_return(self):
        previous = {"providers": {"gemini": {"ok": True, "source": "/api/pricing/models",
                                             "checked": "2026-11-30T00:00:00Z",
                                             "models": ["gem-a", "gem-old"]}}}
        merged = model_catalog.merge(previous, {"gemini": ["gem-a"]},
                                     "/api/pricing/models", self.moment())
        self.assertEqual(merged["providers"]["gemini"]["models"], ["gem-a"])
        self.assertIn("gemini/gem-old", merged["retired"])
        back = model_catalog.merge(merged, {"gemini": ["gem-a", "gem-old"]},
                                   "/api/pricing/models", self.moment("2026-12-01T12:00:00Z"))
        self.assertNotIn("gemini/gem-old", back["retired"])

    def test_a_provider_the_gateway_dropped_keeps_its_models_inside_the_retry_window(self):
        previous = {"providers": {"groq": {"ok": True, "source": "/api/pricing/models",
                                           "checked": "2026-11-30T11:55:00Z",
                                           "models": ["gpt-oss"]}}}
        merged = model_catalog.merge(previous, {"gemini": ["gem-a"]},
                                     "/api/pricing/models", self.moment())
        self.assertEqual(merged["providers"]["groq"]["models"], ["gpt-oss"])

    def test_a_provider_that_failed_is_due_after_the_retry_window(self):
        block = {"ok": False, "checked": "2026-11-30T11:00:00Z"}
        self.assertFalse(model_catalog.due(block, self.moment("2026-11-30T11:10:00Z")))
        self.assertTrue(model_catalog.due(block, self.moment("2026-11-30T11:30:00Z")))

    def test_a_healthy_block_is_due_after_the_ttl(self):
        block = {"ok": True, "checked": "2026-11-27T12:00:00Z"}
        self.assertFalse(model_catalog.due(block, self.moment()))
        self.assertTrue(model_catalog.due(block, self.moment("2026-11-30T12:01:00Z")))

    def test_a_stale_block_is_named_in_the_reasons(self):
        providers = {"gemini": {"ok": True, "checked": "2026-11-01T00:00:00Z",
                                "models": ["gem-a"]}}
        merged = model_catalog.merge({"providers": providers}, {},
                                     "/api/pricing/models", self.moment())
        self.assertTrue(merged["stale"])
        self.assertIn("gemini: older than 72h", merged["stale_reasons"])


class Unlisted(unittest.TestCase):
    """A provider nothing lists (cloudflare-ai) is checked, not stale forever
    (bead home-manager-832c.10.15)."""

    def test_a_provider_without_a_listing_is_fresh_after_one_refresh(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "catalog.json").write_text(json.dumps({"providers": {
            "cloudflare-ai": {"ok": False, "checked": "2026-11-30T00:00:00Z",
                              "source": "none", "models": [],
                              "error": "no upstream endpoint known"}}}))
        defs = {"gateway": "http://gw.invalid", "connections": [
            {"provider": "groq", "secret": "g"},
            {"provider": "cloudflare-ai", "secret": "c"}]}
        entries = [("groq", ["groq/gpt-oss"]),
                   ("cloudflare-ai", ["cloudflare-ai/@cf/meta/llama"])]

        class Api:
            base = "http://gw.invalid"
            opener = None

            def __init__(self, *_):
                pass

            def login(self):
                pass

        answer = ("/api/pricing/models", {"groq": ["gpt-oss"]}, False)
        with mock.patch.object(model_catalog, "read_defs", return_value=defs), \
                mock.patch.object(model_catalog, "read_providers", return_value=entries), \
                mock.patch.object(model_catalog, "read_secret", return_value=PLACEHOLDER), \
                mock.patch.object(model_catalog, "Api", Api), \
                mock.patch.object(model_catalog, "fetch_gateway", return_value=answer), \
                mock.patch.object(model_catalog, "fetch_upstream") as upstream:
            document = model_catalog.refresh(tmp, secrets=tmp)
        upstream.assert_not_called()
        block = document["providers"]["cloudflare-ai"]
        self.assertTrue(block["ok"])
        self.assertEqual(block["source"], model_catalog.UNLISTED)
        self.assertIsNone(block["error"])
        self.assertFalse(document["stale"], document["stale_reasons"])
        self.assertEqual(document["retry"], [])


class Wiring(unittest.TestCase):
    """The city primitives that carry the ranking: order, formula, steps, mount."""

    def formula(self):
        with (CITY / "formulas" / "model-rank.toml").open("rb") as handle:
            return tomllib.load(handle)

    def test_the_formula_has_exactly_one_model_step(self):
        steps = self.formula()["steps"]
        model = [step for step in steps if (step.get("metadata") or {}).get("gc.run_target") == "maintainer"]
        self.assertEqual([step["id"] for step in model], ["classify"])
        self.assertTrue(all((step.get("metadata") or {}).get("marble.step")
                            for step in steps if step not in model))

    def test_every_step_needs_a_step_that_comes_before_it(self):
        steps = self.formula()["steps"]
        seen = []
        for step in steps:
            for need in step.get("needs") or []:
                self.assertIn(need, seen, f"{step['id']} needs {need}, which is not before it")
            seen.append(step["id"])

    def test_every_runner_step_names_a_script_that_exists(self):
        for step in self.formula()["steps"]:
            name = (step.get("metadata") or {}).get("marble.step")
            if not name:
                continue
            self.assertTrue((ASSETS / "steps" / f"{name}.py").exists(),
                            f"no assets/steps/{name}.py")

    def test_the_model_step_check_is_the_tier_check(self):
        classify = next(step for step in self.formula()["steps"] if step["id"] == "classify")
        check = classify["check"]["check"]
        self.assertEqual(check["path"], "assets/checks/classify-tiers.py")
        self.assertTrue((CITY / check["path"]).exists())

    def test_the_model_step_runs_the_tier_check_itself_and_reads_its_feedback(self):
        classify = next(step for step in self.formula()["steps"] if step["id"] == "classify")
        prompt = " ".join(classify["description"].split())
        command = ("MARBLE_PASS_DIR=/srv/marble/passes/<pass> python3 "
                   "/srv/marble/city/assets/checks/classify-tiers.py --self-check")
        self.assertIn(command, prompt)
        self.assertNotIn("at most 3 runs in all", prompt)
        self.assertIn("Put a\ncandidate you cannot fix in tier 5".replace("\n", " "), prompt)
        self.assertIn("If it prints a Python traceback, stop", prompt)
        spec = importlib.util.spec_from_file_location("exitcodes", CITY / "assets" / "exitcodes.py")
        codes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(codes)
        self.assertIn(f"If it exits {codes.EX_REFUSED}, read", prompt)
        self.assertIn(f"If it exits {codes.EX_TEMPFAIL} (bd did not answer) or "
                      f"{codes.EX_CONFIG} (the check cannot run here", prompt)
        self.assertLess(prompt.index(command), prompt.index("Then close this bead with"))
        self.assertIn("On every attempt after the first, read `models/classify-feedback.md` "
                      "before anything else, and fix each problem it lists", prompt)
    def test_the_order_fires_on_our_own_staleness_check(self):
        with (CITY / "orders" / "model-rank.toml").open("rb") as handle:
            order = tomllib.load(handle)["order"]
        self.assertEqual(order["trigger"], "condition")
        self.assertEqual(order["check"], "python3 assets/model_rank.py --status")
        self.assertEqual(order["formula"], "model-rank")
        # gc 1.5.1 ignores cooldown on a condition order; the check holds it.
        self.assertNotIn("cooldown", order)
        self.assertEqual(model_rank.MIN_INTERVAL, timedelta(hours=1))

    def test_the_report_line_names_the_head_the_moves_and_the_unranked(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "models").mkdir()
        movement = {"moved": 3, "previousHead": "gemini/gem-a",
                    "headChanged": True, "changed": True,
                    "added": [], "gone": []}
        (tmp / "models" / "ranking.json").write_text(json.dumps({
            "head": "nvidia/nem-a", "counts": {"ranked": 15, "unranked": 2},
            "movement": movement}))
        spec = importlib.util.spec_from_file_location("report", ASSETS / "steps" / "report.py")
        report = importlib.util.module_from_spec(spec)
        sys.modules["report"] = report
        spec.loader.exec_module(report)
        line = report.ranking_line(tmp)
        self.assertIn("nvidia/nem-a", line)
        self.assertIn("3 re-ranked", line)
        self.assertIn("2 unranked", line)
        self.assertIn("was gemini/gem-a", line)
        (tmp / "models" / "ranking.json").unlink()
        self.assertIsNone(report.ranking_line(tmp))

    def test_the_report_line_says_when_nothing_moved(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "models").mkdir()
        (tmp / "models" / "ranking.json").write_text(json.dumps({
            "head": "nvidia/nem-a", "counts": {"ranked": 15, "unranked": 2},
            "movement": {"moved": 0, "previousHead": "nvidia/nem-a", "changed": False}}))
        spec = importlib.util.spec_from_file_location("report", ASSETS / "steps" / "report.py")
        report = importlib.util.module_from_spec(spec)
        sys.modules["report"] = report
        spec.loader.exec_module(report)
        self.assertIn("unchanged", report.ranking_line(tmp))


class TierCheck(unittest.TestCase):
    """assets/checks/classify-tiers.py: 0 pass, 1 refused, 78 cannot run."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pass_dir = Path(self._tmp.name)
        (self.pass_dir / "models").mkdir()
        (self.pass_dir / "models" / "candidates.json").write_text(json.dumps(
            {"candidates": ["cohere/cmd-unknown", "kilo-gateway/kilo-auto/free"]}))
        self.script = CITY / "assets" / "checks" / "classify-tiers.py"

    def tearDown(self):
        self._tmp.cleanup()

    def answer(self, models):
        (self.pass_dir / "models" / "classified.json").write_text(
            json.dumps({"models": models}))

    def run_check(self, env=None, args=()):
        environment = dict(os.environ)
        environment.pop("MARBLE_PASS_DIR", None)
        environment.pop("MARBLE_SELF_CHECK", None)
        environment.update(env or {"MARBLE_PASS_DIR": str(self.pass_dir)})
        proc = subprocess.run([sys.executable, str(self.script), *args], capture_output=True,
                              text=True, env=environment, timeout=60)
        return proc.returncode

    def test_a_complete_answer_passes(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "1180 Elo on the free board"},
                     "kilo-gateway/kilo-auto/free": {"tier": "5", "reason": "no measurable score"}})
        self.assertEqual(self.run_check(), 0)
        self.assertFalse((self.pass_dir / "models" / "classify-feedback.md").exists())

    def test_resolves_pass_dir_from_gc_bead_id_without_marble_pass_dir(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "1180 Elo on the free board"},
                     "kilo-gateway/kilo-auto/free": {"tier": "5", "reason": "no measurable score"}})
        passes_root = Path(self._tmp.name) / "passes"
        root_dir = passes_root / "ma-root99"
        (root_dir / "models").mkdir(parents=True)
        (root_dir / "models" / "candidates.json").write_text(
            (self.pass_dir / "models" / "candidates.json").read_text())
        (root_dir / "models" / "classified.json").write_text(
            (self.pass_dir / "models" / "classified.json").read_text())
        bin_dir = Path(self._tmp.name) / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "gc"
        payload = json.dumps([{"id": "ma-step1", "metadata": {"gc.root_bead_id": "ma-root99"}}])
        stub.write_text(f"#!/bin/sh\nprintf %s {payload!r}\n")
        stub.chmod(0o755)
        env = {
            "GC_BEAD_ID": "ma-step1",
            "MARBLE_PASSES_DIR": str(passes_root),
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        }
        self.assertEqual(self.run_check(env=env), 0)

    def test_a_self_check_writes_the_feedback_but_never_the_verdict(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "1180 Elo on the free board"}})
        for args, env in ((("--self-check",), None),
                          ((), {"MARBLE_PASS_DIR": str(self.pass_dir), "MARBLE_SELF_CHECK": "1"})):
            with self.subTest(args=args, env=env):
                self.assertEqual(self.run_check(env=env, args=args), 1)
                self.assertTrue((self.pass_dir / "models" / "classify-feedback.md").exists())
                self.assertFalse((self.pass_dir / "models" / "classify-check.json").exists())
    def test_a_missing_model_is_refused_and_explained(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "1180 Elo on the free board"}})
        self.assertEqual(self.run_check(), 1)
        feedback = (self.pass_dir / "models" / "classify-feedback.md").read_text()
        self.assertIn("kilo-gateway/kilo-auto/free", feedback)

    def test_an_id_that_is_not_a_candidate_is_refused(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "1180 Elo on the free board"},
                     "kilo-gateway/kilo-auto/free": {"tier": "5", "reason": "no measurable score"},
                     "gemini/gem-promoted": {"tier": "1", "reason": "trust me, it is the best"}})
        self.assertEqual(self.run_check(), 1)
        self.assertIn("gemini/gem-promoted",
                      (self.pass_dir / "models" / "classify-feedback.md").read_text())

    def test_a_tier_outside_the_scale_is_refused(self):
        self.answer({"cohere/cmd-unknown": {"tier": "9", "reason": "1180 Elo on the free board"},
                     "kilo-gateway/kilo-auto/free": {"tier": "5", "reason": "no measurable score"}})
        self.assertEqual(self.run_check(), 1)

    def test_a_blank_reason_is_refused(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "  x  "},
                     "kilo-gateway/kilo-auto/free": {"tier": "5", "reason": "no measurable score"}})
        self.assertEqual(self.run_check(), 1)

    def test_a_reason_that_carries_a_credential_is_refused(self):
        self.answer({"cohere/cmd-unknown": {"tier": "4", "reason": "key AIzaSyD-1234567890abcdefghijklmnop"},
                     "kilo-gateway/kilo-auto/free": {"tier": "5", "reason": "no measurable score"}})
        self.assertEqual(self.run_check(), 1)
        self.assertIn("credential",
                      (self.pass_dir / "models" / "classify-feedback.md").read_text())

    def test_a_pass_with_no_candidates_passes(self):
        (self.pass_dir / "models" / "candidates.json").write_text(json.dumps({"candidates": []}))
        self.assertEqual(self.run_check(), 0)

    def test_no_pass_directory_cannot_run(self):
        self.assertEqual(self.run_check(env={"MARBLE_PASS_DIR": ""}), 78)


class TierStep(unittest.TestCase):
    """assets/steps/record-tiers.py: the only writer of the tier file."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.pass_dir = self.root / "pass"
        (self.pass_dir / "models").mkdir(parents=True)
        self.script = CITY / "assets" / "steps" / "record-tiers.py"

    def tearDown(self):
        self._tmp.cleanup()

    def prepare(self, candidates, answer):
        (self.pass_dir / "models" / "candidates.json").write_text(
            json.dumps({"candidates": candidates}))
        if answer is not None:
            (self.pass_dir / "models" / "classified.json").write_text(
                json.dumps({"models": answer}))

    def run_step(self):
        environment = dict(os.environ)
        environment.update({"MARBLE_PASS": "tiers", "MARBLE_PASS_DIR": str(self.pass_dir),
                            "MARBLE_MODEL_STATE": str(self.state)})
        proc = subprocess.run([sys.executable, str(self.script)], capture_output=True,
                              text=True, env=environment, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_a_vouched_tier_lands_in_the_tier_file_and_the_ranking(self):
        self.prepare(["kilo-gateway/kilo-auto/free", "cohere/command-r-plus-08-2024"],
                     {"kilo-gateway/kilo-auto/free": {"tier": "5",
                                                     "reason": "no published score at all"}})
        outcome = self.run_step()
        self.assertEqual(outcome["outcome"], "pass")
        tiers = json.loads((self.state / "tiers.json").read_text())["models"]
        self.assertEqual(tiers["kilo-gateway/kilo-auto/free"]["status"], "classified")
        self.assertEqual(tiers["kilo-gateway/kilo-auto/free"]["tier"], "5")
        ranking = json.loads((self.state / "model-ranking.json").read_text())
        rows = {row["ref"]: row for row in ranking["models"]}
        self.assertEqual(rows["kilo-gateway/kilo-auto/free"]["status"], "classified")
        self.assertNotIn("kilo-gateway/kilo-auto/free", ranking["unranked"])

    def test_a_tier_for_something_that_is_not_a_candidate_is_refused(self):
        self.prepare(["kilo-gateway/kilo-auto/free"],
                     {"gemini/gem-promoted": {"tier": "1",
                                              "reason": "the pass felt like it"}})
        outcome = self.run_step()
        self.assertEqual(outcome["outcome"], "fail")
        self.assertIn("not one of this pass's candidates", outcome["summary"])
        self.assertFalse((self.state / "tiers.json").exists())

    def test_no_answer_leaves_the_tier_file_alone(self):
        self.prepare(["kilo-gateway/kilo-auto/free"], None)
        self.assertEqual(self.run_step()["outcome"], "skipped")
        self.assertFalse((self.state / "tiers.json").exists())


def limits(models=None, prompt_tokens=64000, max_tokens=32000):
    return {"note": "fixture limits", "session": {
                "prompt_tokens": prompt_tokens, "max_tokens": max_tokens,
                "observed": AA_DAY, "note": "fixture session"},
            "models": models if models is not None else {
                "groq/gpt-oss": {"max_input": 8000, "observed": AA_DAY,
                                 "note": "413 TPM 8000 on a session prompt"},
                "cohere/cmd-a": {"max_output": 8192, "observed": AA_DAY,
                                 "note": "400 max tokens <= 8192"}}}


class SessionLimits(State):
    """Beads home-manager-832c.10.22, .10.17, .10.24: a member that fails every
    session-sized request (413 on its prompt cap, 400 on its output cap) keeps
    its rank but leaves the combo, with the reason recorded."""

    def with_limits(self, section):
        table = evidence_table()
        table["limits"] = section
        self.evidence.write_text(json.dumps(table))
        self.store()

    def test_a_model_that_cannot_take_a_session_leaves_the_combo_with_its_reason(self):
        self.with_limits(limits())
        document = self.render()
        self.assertEqual(document["combo"], ["nvidia/nem-a", "gemini/gem-a", "cohere/cmd-unknown"])
        self.assertIn("groq/gpt-oss", document["order"])
        self.assertEqual(sorted(document["unfit"]), ["cohere/cmd-a", "groq/gpt-oss"])
        self.assertIn("8000 prompt tokens", document["unfit"]["groq/gpt-oss"])
        self.assertIn("output at 8192", document["unfit"]["cohere/cmd-a"])
        self.assertEqual(document["dropped"], ["cohere/cmd-a", "groq/gpt-oss"])
        row = next(row for row in document["models"] if row["ref"] == "groq/gpt-oss")
        self.assertEqual(row["status"], "ranked")
        self.assertIn("unfit", row)

    def test_a_cap_that_takes_the_session_keeps_the_model(self):
        self.with_limits(limits(prompt_tokens=6000, max_tokens=4096))
        document = self.render()
        self.assertEqual(document["combo"], ALLOWED)
        self.assertEqual(document["unfit"], {})

    def test_the_head_is_the_first_model_that_can_serve(self):
        self.with_limits(limits(models={"nvidia/nem-a": {
            "max_input": 1000, "observed": AA_DAY, "note": "tiny window"}}))
        self.assertEqual(self.render()["head"], "gemini/gem-a")

    def test_an_unauditable_limit_is_refused(self):
        for bad in ({"max_input": 8000, "observed": AA_DAY, "note": " "},
                    {"max_input": "8000", "observed": AA_DAY, "note": "n"},
                    {"max_input": 0, "observed": AA_DAY, "note": "n"},
                    {"max_input": 8000, "observed": "soon", "note": "n"},
                    {"observed": AA_DAY, "note": "no cap at all"}):
            self.with_limits(limits(models={"groq/gpt-oss": bad}))
            with self.assertRaises(model_rank.Bad, msg=bad):
                self.render()

    def test_the_checked_in_limits_keep_every_combo_member_session_sized(self):
        # The live table (2026-12-01 measurements through the gateway): Groq's
        # 7-8k tokens a minute, Cohere's 8192/4096 output caps and Workers AI's
        # 24-32k windows fail every session; NVIDIA, Gemini and Kilo stay.
        table = model_rank.read_json(model_rank.EVIDENCE_FILE, "evidence table")
        document = model_rank.build(table, {}, {}, TODAY)
        self.assertEqual(sorted(document["unfit"]), [
            "cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            "cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct",
            "cohere/command-a-03-2025", "cohere/command-r-plus-08-2024",
            "groq/openai/gpt-oss-120b", "groq/qwen/qwen3.8-27b"])
        self.assertTrue(document["combo"])
        self.assertFalse(set(document["combo"]) & set(document["unfit"]))
        self.assertEqual({ref.split("/")[0] for ref in document["combo"]},
                         {"nvidia", "gemini", "kilo-gateway"})


NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def health(members, checked=NOW):
    """A combo-health report as assets/combo-health.py stores it."""
    return {"ok": True, "checkedAt": stamp(checked), "range": "24h", "combo": "marble-free",
            "members": {ref: {"requests": count, "successRate": rate,
                              "lastStatus": "error" if rate == 0 else "ok",
                              "lastUsedAt": stamp(checked)}
                        for ref, (count, rate) in members.items()}}


class GatewayHealth(State):
    """A member the gateway says answers nothing leaves the combo
    (orders/combo-health.toml): 2026-12-19 to 12-23 the combo head answered none
    of 1401 requests and every combo request waited on it."""

    def setUp(self):
        super().setUp()
        self.store()
        self.baseline = self.render_at()

    def write_health(self, report):
        (self.state / "gateway-health.json").write_text(
            report if isinstance(report, str) else json.dumps(report))

    def render_at(self, now=NOW):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            document = model_rank.render(TODAY, self.state, self.evidence, ALLOWED, now=now)
        self.stderr = err.getvalue()
        return document

    def test_a_later_report_on_the_same_dead_member_renders_the_same(self):
        # The reason names no count and no stamp, so a fresh report on a
        # member that is still dead does not make the model-rank order due.
        self.write_health(health({"nvidia/nem-a": (10, 0), "gemini/gem-a": (40, 100)}))
        first = self.render_at()
        self.write_health(health({"nvidia/nem-a": (37, 0), "gemini/gem-a": (90, 100)}))
        second = self.render_at()
        self.assertEqual(model_rank.core(first), model_rank.core(second))

    def test_ten_requests_and_none_answered_leaves_the_combo(self):
        self.write_health(health({"nvidia/nem-a": (10, 0), "gemini/gem-a": (40, 100)}))
        document = self.render_at()
        self.assertEqual(self.baseline["head"], "nvidia/nem-a")
        self.assertNotIn("nvidia/nem-a", document["combo"])
        self.assertEqual(document["head"], "gemini/gem-a")
        why = "the gateway answered none of 10 or more requests in 24 h"
        row = next(row for row in document["models"] if row["ref"] == "nvidia/nem-a")
        self.assertEqual(row["unfit"], why)
        self.assertEqual(row["status"], "ranked")  # keeps its row and its place
        self.assertEqual(document["order"], self.baseline["order"])
        self.assertEqual(document["unfit"], {"nvidia/nem-a": why})
        self.assertEqual(document["not_answering"], ["nvidia/nem-a"])
        self.assertIn("nvidia/nem-a", document["dropped"])
        self.assertEqual(document["counts"]["combo"], self.baseline["counts"]["combo"] - 1)
        self.assertIn("1 not answering at the gateway", model_rank.summary(document))

    def test_nine_requests_are_not_enough_to_judge(self):
        self.write_health(health({"nvidia/nem-a": (9, 0)}))
        self.assertEqual(self.render_at(), self.baseline)

    def test_any_success_keeps_the_member(self):
        self.write_health(health({"nvidia/nem-a": (1401, 0.5)}))
        self.assertEqual(self.render_at(), self.baseline)
        self.write_health(health({"nvidia/nem-a": (1401, None)}))
        self.assertEqual(self.render_at(), self.baseline)

    def test_a_quiet_report_leaves_the_render_byte_for_byte(self):
        self.write_health(health({ref: (50, 100) for ref in ALLOWED}))
        self.assertEqual(self.render_at(), self.baseline)

    def test_a_missing_or_old_report_is_ignored_without_a_word(self):
        self.assertEqual(self.render_at(), self.baseline)
        self.write_health(health({"nvidia/nem-a": (10, 0)}, checked=NOW - timedelta(hours=6, seconds=1)))
        self.assertEqual(self.render_at(), self.baseline)
        self.assertEqual(self.stderr, "")
        self.write_health(health({"nvidia/nem-a": (10, 0)}, checked=NOW - timedelta(hours=5)))
        self.assertNotIn("nvidia/nem-a", self.render_at()["combo"])

    def test_a_broken_report_is_ignored_with_a_note_never_exit_78(self):
        broken = ["{not json", json.dumps({"ok": False}),
                  json.dumps({"ok": True, "checkedAt": stamp(NOW), "members": []}),
                  json.dumps({"ok": True, "checkedAt": "yesterday", "members": {}}),
                  json.dumps({"ok": True, "checkedAt": stamp(NOW),
                              "members": {"nvidia/nem-a": {"requests": "ten", "successRate": 0}}})]
        for text in broken:
            with self.subTest(text=text):
                self.write_health(text)
                self.assertEqual(self.render_at(), self.baseline)
                self.assertIn("ignoring", self.stderr)
                self.assertEqual(self.run_cli("--render"), 0)

    def test_the_last_member_is_never_dropped(self):
        self.write_health(health({ref: (12, 0) for ref in ALLOWED}))
        document = self.render_at()
        self.assertEqual(document["combo"], self.baseline["combo"])
        self.assertTrue(document["head"])
        self.assertEqual(document["not_answering_kept"]["refs"], sorted(self.baseline["combo"]))
        self.assertNotIn("not_answering", document)
        self.assertEqual(document["unfit"], {})
        self.assertIn("the combo is kept whole", model_rank.summary(document))

    def test_all_but_one_dead_leaves_that_one(self):
        alive = self.baseline["combo"][-1]
        self.write_health(health({ref: (12, 0) for ref in ALLOWED if ref != alive}))
        document = self.render_at()
        self.assertEqual(document["combo"], [alive])
        self.assertEqual(document["head"], alive)

    def test_a_dropped_member_rejoins_when_the_gateway_has_no_count_for_it(self):
        # Out of the combo it gets no traffic: the next report has no row (or
        # fewer than 10 requests) for it, so the ranking takes it back.
        self.write_health(health({"nvidia/nem-a": (10, 0)}))
        self.assertNotIn("nvidia/nem-a", self.render_at()["combo"])
        self.write_health(health({"gemini/gem-a": (30, 100)}))
        self.assertEqual(self.render_at(), self.baseline)

    def test_a_member_going_dead_makes_the_order_due(self):
        self.vouch_everything()
        self.assertEqual(self.run_cli("--render"), 0)
        self.assertEqual(self.run_cli("--status"), 1)
        stored = json.loads((self.state / "model-ranking.json").read_text())
        head = stored["head"]
        self.write_health(health({head: (25, 0)}, checked=datetime.now(timezone.utc)))
        self.assertEqual(self.run_cli("--check"), 1)
        self.assertEqual(self.run_cli("--status"), 0)
        self.assertEqual(self.run_cli("--render"), 0)
        fresh = json.loads((self.state / "model-ranking.json").read_text())
        self.assertNotIn(head, fresh["combo"])
        self.assertIn(head, fresh["unfit"])
        self.assertEqual(self.run_cli("--status"), 1)

    vouch_everything = Staleness.vouch_everything

    def test_the_rule_is_pure(self):
        report = health({"a/x": (10, 0), "a/y": (9, 0), "a/z": (10, 1), "a/w": (0, 0)})
        self.assertEqual(sorted(model_rank.not_answering(report)), ["a/x"])
        self.assertEqual(model_rank.not_answering(None), {})
        self.assertEqual(model_rank.DEAD_MIN_REQUESTS, 10)


if __name__ == "__main__":
    unittest.main()
