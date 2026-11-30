#!/usr/bin/env python3
"""The marble-free combo follows the marble model allowlist (bead 832c.10.3).

OmniRoute is the gateway marble reaches for chat, and the key it holds is
restricted to `combo/marble-free` with an empty `allowedModels` list, so the
combo is the only thing that key can reach. The combo's models are derived at
run time from `PROVIDERS` in `assets/steps/pick-model.py` — the one model
allowlist in the tree — and the checks below pin that derivation, the drift
guard that fires when the allowlist grows, the applier's idempotence, and the
free-only cost check, so a hand-edited combo cannot quietly appear.

No API, no key, no container: the gateway state is built in memory and the
credentials are placeholders that never leave the test.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("omniroute_free", ASSETS / "omniroute-free.py")
omniroute_free = importlib.util.module_from_spec(spec)
spec.loader.exec_module(omniroute_free)

DEFS = ASSETS / "omniroute-free.json"
PLACEHOLDER = "placeholder-not-a-credential"


def load_defs():
    return omniroute_free.read_defs(DEFS)


def temp_allowlist(entries):
    """Write a throwaway pick-model.py carrying the given (provider, models) rows."""
    handle = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
    with handle:
        handle.write("PROVIDERS = [\n")
        for provider, models in entries:
            handle.write(f"    ({provider!r}, {provider!r}, True, {models!r}),\n")
        handle.write("]\n")
    return Path(handle.name)


class FakeGateway:
    """In-memory stand-in for the dashboard API."""

    def __init__(self, state=None):
        self.state = state or {"connections": [], "combo": None}
        self.writes = []

    def call(self, method, path, body=None, timeout=None):
        self.writes.append((method, path, body))
        body = dict(body or {})
        if method == "POST" and path == "/api/providers":
            self.state["connections"].append({
                "id": body["provider"], "provider": body["provider"],
                "name": body["name"], "url": body["url"]})
        elif method == "PATCH" and path.startswith("/api/providers/"):
            for conn in self.state["connections"]:
                if conn["id"] == path.rsplit("/", 1)[1]:
                    conn.update({k: v for k, v in body.items() if k != "apiKey"})
        elif method == "POST" and path == "/api/combos":
            self.state["combo"] = {"id": body["name"], "name": body["name"],
                                   "strategy": body.get("strategy"),
                                   "models": [{"model": ref} for ref in body["models"]]}
        elif method == "PUT" and path.startswith("/api/combos/"):
            self.state["combo"].update(models=[{"model": ref} for ref in body["models"]],
                                       strategy=body.get("strategy"))
        return {}


class AllowlistDerivation(unittest.TestCase):
    def test_combo_models_are_exactly_the_allowlist_models(self):
        entries = omniroute_free.read_providers()
        gateway = load_defs().get("gateway_provider")
        allowed = [ref for provider, models in entries
                   if models and provider != gateway for ref in models]
        self.assertEqual(omniroute_free.combo_models(entries, load_defs()), allowed)

    def test_the_gateway_entry_never_joins_its_own_combo(self):
        defs = load_defs()
        models = omniroute_free.combo_models(omniroute_free.read_providers(), defs)
        self.assertTrue(models)
        self.assertFalse([ref for ref in models if ref.startswith(defs["gateway_provider"] + "/")])

    def test_a_gateway_provider_that_is_a_connection_is_rejected(self):
        defs = load_defs()
        defs["connections"].append({"provider": defs["gateway_provider"],
                                    "url": "http://omniroute:20129/v1"})
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_models(omniroute_free.read_providers(), defs)

    def test_a_gateway_provider_outside_the_allowlist_is_rejected(self):
        defs = load_defs()
        defs["gateway_provider"] = "openrouter"
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_models(omniroute_free.read_providers(), defs)

    def test_every_connected_provider_serves_an_allowlist_model(self):
        entries = dict(omniroute_free.read_providers())
        for conn in load_defs()["connections"]:
            self.assertIn(conn["provider"], entries)
            self.assertTrue(entries[conn["provider"]],
                            f"{conn['provider']} is connected but allows no models")

    def test_new_allowlist_provider_without_a_connection_is_rejected(self):
        live = list(omniroute_free.read_providers())
        path = temp_allowlist(live + [("cerebras", ["cerebras/llama-3.3-70b"])])
        entries = omniroute_free.read_providers(path)
        path.unlink()
        self.assertEqual(len(entries), len(live) + 1)
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_models(entries, load_defs())

    def test_allowlist_provider_without_models_needs_direct_only(self):
        path = temp_allowlist([("opencode", None)])
        entries = omniroute_free.read_providers(path)
        path.unlink()
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_models(entries, load_defs())

    def test_connection_outside_the_allowlist_is_rejected(self):
        defs = load_defs()
        defs["connections"].append({"provider": "cerebras", "url": "https://example.invalid/v1"})
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_models(omniroute_free.read_providers(), defs)

    def test_the_groq_models_join_the_combo_after_nvidia(self):
        models = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())
        groq = [ref for ref in models if ref.startswith("groq/")]
        self.assertEqual(groq, ["groq/openai/gpt-oss-120b", "groq/qwen/qwen3.8-27b"])
        nvidia = [ref for ref in models if ref.startswith("nvidia/")]
        self.assertTrue(nvidia)
        self.assertLess(models.index(nvidia[-1]), models.index(groq[0]))

    def test_a_provider_without_a_held_connection_leaves_the_combo(self):
        models = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())
        kept = omniroute_free.served_models(models, [{"provider": "groq", "error": "502"}])
        self.assertEqual(kept, [ref for ref in models if not ref.startswith("groq/")])
        self.assertTrue(kept)

    def test_model_reference_must_carry_its_provider_prefix(self):
        defs = load_defs()
        path = temp_allowlist([("nvidia", ["minimaxai/minimax-m3.1-flash"])])
        entries = omniroute_free.read_providers(path)
        path.unlink()
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_models(entries, defs)


class Planner(unittest.TestCase):
    def setUp(self):
        self.defs = load_defs()
        self.models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)

    def test_plan_on_an_empty_gateway_creates_one_connection_and_the_combo(self):
        plan = omniroute_free.plan_changes(self.defs, self.models,
                                           {"connections": [], "combo": None})
        self.assertEqual([conn["provider"] for conn in plan["create"]],
                         [conn["provider"] for conn in self.defs["connections"]])
        self.assertEqual(plan["combo"]["action"], "create")
        self.assertEqual(plan["combo"]["models"], self.models)

    def test_plan_after_apply_is_a_no_op(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                     secret=lambda name: PLACEHOLDER)
        second = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        self.assertEqual(second["create"], [])
        self.assertEqual(second["update"], [])
        self.assertEqual(second["combo"]["action"], "unchanged")
        self.assertEqual(second["unchanged"],
                         [conn["provider"] for conn in self.defs["connections"]])

    def test_apply_second_time_writes_nothing(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                     secret=lambda name: PLACEHOLDER)
        written = len(gateway.writes)
        second = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        omniroute_free.apply_changes(second, self.defs, gateway.call,
                                     secret=lambda name: PLACEHOLDER)
        self.assertEqual(len(gateway.writes), written)

    def test_a_changed_combo_is_updated_in_place(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                     secret=lambda name: PLACEHOLDER)
        gateway.state["combo"]["models"] = [{"model": "nvidia/gpt-oss-120b"}]
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        self.assertEqual(plan["combo"]["action"], "update")
        omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                     secret=lambda name: PLACEHOLDER)
        self.assertEqual(omniroute_free.combo_model_refs(gateway.state["combo"]),
                         self.models)

    def test_a_stray_live_connection_is_reported(self):
        state = {"connections": [{"id": "x", "provider": "openrouter", "name": "OpenRouter"}],
                 "combo": None}
        plan = omniroute_free.plan_changes(self.defs, self.models, state)
        self.assertEqual(plan["extra"], ["openrouter"])

    def test_the_plan_carries_no_credential(self):
        plan = omniroute_free.plan_changes(self.defs, self.models,
                                           {"connections": [], "combo": None})
        self.assertNotIn(PLACEHOLDER, json.dumps(plan))
        self.assertNotIn("apiKey", json.dumps(plan))

    def test_the_secret_value_reaches_the_gateway_and_nothing_else(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                         secret=lambda name: PLACEHOLDER)
        bodies = json.dumps([body for _method, _path, body in gateway.writes])
        self.assertIn(PLACEHOLDER, bodies)
        self.assertNotIn(PLACEHOLDER, output.getvalue())

    def test_each_connection_reads_the_secret_its_definitions_name(self):
        gateway = FakeGateway()
        names = []

        def secret(name):
            names.append(name)
            return PLACEHOLDER

        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        omniroute_free.apply_changes(plan, self.defs, gateway.call, secret=secret)
        self.assertEqual(sorted(names), ["groq_api_key", "nvidia_api_key"])

    def test_the_groq_connection_names_only_a_secret(self):
        conn = next(conn for conn in self.defs["connections"] if conn["provider"] == "groq")
        self.assertEqual(conn["secret"], "groq_api_key")
        self.assertEqual(conn["url"], "https://api.groq.com/openai/v1")
        self.assertNotIn("apiKey", json.dumps(conn))


class RefusedConnection(unittest.TestCase):
    """A connection the gateway refuses costs its models, never the whole combo."""

    def setUp(self):
        self.defs = load_defs()
        self.models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)

    @staticmethod
    def refuses_groq(gateway):
        def call(method, path, body=None, timeout=None):
            if (method == "POST" and path == "/api/providers"
                    and (body or {}).get("provider") == "groq"):
                raise omniroute_free.Rejected("POST /api/providers answered 502")
            return gateway.call(method, path, body, timeout)
        return call

    def test_a_refused_groq_connection_leaves_the_combo_without_groq(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        report = omniroute_free.apply_changes(
            plan, self.defs, self.refuses_groq(gateway), secret=lambda name: PLACEHOLDER)
        self.assertEqual([item["provider"] for item in report["failed"]], ["groq"])
        self.assertFalse([ref for ref in report["models"] if ref.startswith("groq/")])
        self.assertEqual(omniroute_free.combo_model_refs(gateway.state["combo"]),
                         report["models"])
        self.assertNotIn(PLACEHOLDER, json.dumps(report))

    def test_a_refused_groq_connection_rewrites_a_combo_that_had_it(self):
        nvidia = [ref for ref in self.models if ref.startswith("nvidia/")]
        state = {"connections": [{"id": "nvidia", "provider": "nvidia",
                                  "name": "NVIDIA API catalog",
                                  "url": "https://integrate.api.nvidia.com/v1"}],
                 "combo": {"id": "marble-free", "name": "marble-free",
                           "strategy": "priority",
                           "models": [{"model": ref} for ref in self.models]}}
        plan = omniroute_free.plan_changes(self.defs, self.models, state)
        self.assertEqual(plan["combo"]["action"], "unchanged")
        gateway = FakeGateway(state)
        report = omniroute_free.apply_changes(
            plan, self.defs, self.refuses_groq(gateway), secret=lambda name: PLACEHOLDER)
        self.assertEqual(omniroute_free.combo_model_refs(gateway.state["combo"]), nvidia)
        self.assertEqual(report["models"], nvidia)


class Definitions(unittest.TestCase):
    def test_definitions_name_secrets_not_values(self):
        raw = DEFS.read_text()
        self.assertNotIn("apiKey", raw)
        self.assertNotIn("Bearer", raw)
        for conn in load_defs()["connections"]:
            self.assertLessEqual(set(conn), omniroute_free.CONNECTION_KEYS)
            if "secret" in conn:
                self.assertRegex(conn["secret"], r"^[a-z0-9_]+$")

    def test_the_guard_reads_only_run_secrets(self):
        self.assertEqual(omniroute_free.SECRETS, Path("/run/secrets"))
        with tempfile.TemporaryDirectory() as root:
            Path(root, "nvidia_api_key").write_text(PLACEHOLDER + "\n")
            self.assertEqual(omniroute_free.read_secret("nvidia_api_key", Path(root)),
                             PLACEHOLDER)
            with self.assertRaises(omniroute_free.Unreachable):
                omniroute_free.read_secret("missing_secret", Path(root))

    def test_the_definitions_file_parses_and_declares_direct_only(self):
        defs = load_defs()
        connected = {conn["provider"] for conn in defs["connections"]}
        for provider, models in omniroute_free.read_providers():
            self.assertTrue(models is not None or provider in defs["direct_only"])
            self.assertFalse(models is not None and provider in defs["direct_only"])
            self.assertTrue(models is None or provider in connected
                            or provider == defs["gateway_provider"])


class OpencodeAllowlist(unittest.TestCase):
    """opencode.json's whitelists follow PROVIDERS, not a second copy (832c.10.8)."""

    def config(self):
        return json.loads(omniroute_free.OPENCODE_CONFIG.read_text())

    def test_the_repository_config_matches_the_allowlist(self):
        self.assertEqual(omniroute_free.check_opencode(
            omniroute_free.read_providers(), self.config()), [])

    def test_the_provider_prefix_is_stripped_once(self):
        whitelists = omniroute_free.opencode_whitelists(omniroute_free.read_providers())
        self.assertEqual(whitelists["nvidia"], ["nvidia/nemotron-3-ultra-550b-a55b",
                                                 "minimaxai/minimax-m3.1-flash"])
        self.assertEqual(whitelists["omniroute"], ["marble-free"])
        self.assertEqual(whitelists["groq"], ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])

    def test_groq_is_a_direct_provider_not_only_a_combo_upstream(self):
        # The combo reaches Groq through the gateway; pick-model reaches the same
        # two ids directly, so opencode.json must whitelist them (832c.10.4).
        block = self.config()["provider"]["groq"]
        self.assertEqual(block["whitelist"], ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertEqual(sorted(block["models"]),
                         ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertEqual(block["options"]["apiKey"], "{file:/run/secrets/groq_api_key}")
        self.assertNotIn("factory_omniroute_api_key", json.dumps(block))

    def test_a_model_added_to_the_allowlist_only_is_drift(self):
        entries = []
        for provider, models in omniroute_free.read_providers():
            if provider == "nvidia":
                models = list(models) + ["nvidia/nvidia/llama-4-maverick"]
            entries.append((provider, models))
        violations = omniroute_free.check_opencode(entries, self.config())
        self.assertTrue(any("llama-4-maverick" in violation for violation in violations))

    def test_a_model_added_to_the_config_only_is_drift(self):
        config = self.config()
        config["provider"]["nvidia"]["whitelist"].append("nvidia/llama-4-maverick")
        violations = omniroute_free.check_opencode(omniroute_free.read_providers(), config)
        self.assertTrue(any("whitelist" in violation for violation in violations))

    def test_a_wildcard_whitelist_is_drift(self):
        config = self.config()
        config["provider"]["omniroute"]["whitelist"] = ["*"]
        violations = omniroute_free.check_opencode(omniroute_free.read_providers(), config)
        self.assertTrue(any("any 'omniroute' model" in violation for violation in violations))

    def test_a_provider_block_outside_the_allowlist_is_drift(self):
        config = self.config()
        config["provider"]["openrouter"] = {"whitelist": ["anything"]}
        violations = omniroute_free.check_opencode(omniroute_free.read_providers(), config)
        self.assertTrue(any("openrouter" in violation for violation in violations))


class FreeOnly(unittest.TestCase):
    def setUp(self):
        self.entries = omniroute_free.read_providers()
        self.defs = load_defs()

    def catalog(self, cost=None):
        catalog = {}
        for provider, models in self.entries:
            for ref in models or []:
                model = ref.split("/", 1)[1]
                entry = {"id": model, "name": model}
                if cost is not None:
                    entry["cost"] = cost
                catalog.setdefault(provider, {"models": []})["models"].append(entry)
        return catalog

    def test_a_zero_cost_catalog_passes(self):
        violations, notes = omniroute_free.check_free_only(
            self.entries, self.defs, self.catalog({"input": 0, "output": 0}))
        self.assertEqual(violations, [])
        self.assertEqual(notes, [])

    def test_a_missing_catalog_is_a_note_not_a_pass(self):
        violations, notes = omniroute_free.check_free_only(self.entries, self.defs, {})
        self.assertEqual(violations, [])
        self.assertTrue(all("no cost metadata" in note for note in notes))

    def test_a_paid_model_is_rejected(self):
        models = omniroute_free.combo_models(self.entries, self.defs)
        violations, _notes = omniroute_free.check_free_only(
            self.entries, self.defs, self.catalog({"input": 0, "output": 0.6}))
        self.assertEqual(len(violations), len(models))
        self.assertTrue(all("non-zero cost" in violation for violation in violations))

    def test_a_priced_prompt_token_is_rejected(self):
        violations, _notes = omniroute_free.check_free_only(
            self.entries, self.defs, self.catalog({"prompt": "0.00000004",
                                                   "completion": "0"}))
        self.assertTrue(violations)

    def test_an_undeclared_live_connection_is_rejected(self):
        state = {"connections": [{"provider": "openrouter"}], "combo": None}
        violations, _notes = omniroute_free.check_free_only(
            self.entries, self.defs, self.catalog({"input": 0}), state=state)
        self.assertTrue(any("openrouter" in violation for violation in violations))

    def test_a_connection_outside_the_allowlist_is_rejected(self):
        self.defs["connections"].append({"provider": "cerebras", "url": "https://x/v1"})
        violations, _notes = omniroute_free.check_free_only(
            self.entries, self.defs, self.catalog({"input": 0}))
        self.assertTrue(any("cerebras" in violation for violation in violations))


class GuardProof(unittest.TestCase):
    def fake_request(self, combo, listing, forbidden, served, completion_status=200):
        def request(url, method="GET", body=None, headers=None, timeout=None, opener=None):
            if url.endswith("/v1/models"):
                if not headers:
                    return 401, None
                return 200, {"data": [{"id": ref} for ref in listing]}
            model = (body or {}).get("model")
            if model == omniroute_free.FORBIDDEN_MODEL:
                return forbidden, None
            if model in (combo, f"combo/{combo}"):
                return completion_status, {"model": served}
            return 500, None
        return request

    def test_the_combo_listing_is_accepted(self):
        combo = "marble-free"
        models = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())
        fake = self.fake_request(combo, [combo], 403, models[0])
        with mock.patch.object(omniroute_free, "request", fake):
            proof = omniroute_free.guard_proof("http://omniroute:20129", PLACEHOLDER,
                                               combo, models)
        self.assertTrue(proof["ok"], proof)
        self.assertEqual(proof["unauthenticatedStatus"], 401)
        self.assertEqual(proof["forbiddenStatus"], 403)
        self.assertNotIn(PLACEHOLDER, json.dumps(proof))

    def test_an_off_allowlist_listing_fails_the_proof(self):
        combo = "marble-free"
        models = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())
        fake = self.fake_request(combo, [combo, "gpt-4o"], 403, models[0])
        with mock.patch.object(omniroute_free, "request", fake):
            proof = omniroute_free.guard_proof("http://omniroute:20129", PLACEHOLDER,
                                               combo, models)
        self.assertFalse(proof["ok"])
        self.assertFalse(proof["onlyAllowlisted"])

    def test_a_wrong_forbidden_status_fails_the_proof(self):
        combo = "marble-free"
        models = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())
        fake = self.fake_request(combo, [combo], 200, models[0])
        with mock.patch.object(omniroute_free, "request", fake):
            proof = omniroute_free.guard_proof("http://omniroute:20129", PLACEHOLDER,
                                               combo, models)
        self.assertFalse(proof["ok"])


if __name__ == "__main__":
    unittest.main()
