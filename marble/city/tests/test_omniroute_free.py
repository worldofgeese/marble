#!/usr/bin/env python3
"""The marble-free combo follows the marble model allowlist (bead 832c.10.3).

OmniRoute is the gateway marble reaches for chat, and the key it holds is
restricted to `combo/marble-free` with an empty `allowedModels` list, so the
combo is the only thing that key can reach. The combo's models are derived at
run time from `PROVIDERS` in `assets/providers.json` — the one model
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
import re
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
ACCOUNT_ID = "0123456789abcdef0123456789abcdef"  # shape of a Cloudflare account id


def load_defs():
    return omniroute_free.read_defs(DEFS)


def temp_allowlist(entries):
    """Write a throwaway providers.json carrying the given (provider, models) rows."""
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    with handle:
        json.dump({"preferred": "opencode/x", "providers": [
            {"id": provider, "label": provider, "shared": True, "models": models}
            for provider, models in entries]}, handle)
    return Path(handle.name)


def NO_CATALOG(api, defs):
    """No live catalog in a test: every member stays, unverified."""
    return None, lambda provider: (None, "no catalog in the test")


KEY_ROW = {"id": "key-1", "name": "marble", "isActive": True,
           "modelAccessMode": "restricted", "allowedModels": [],
           "allowedCombos": ["combo/marble-free"]}


class FakeGateway:
    """In-memory stand-in for the dashboard API."""

    def __init__(self, state=None):
        self.state = state or {"connections": [], "combo": None}
        # The restricted inference key the dashboard holds (bead
        # home-manager-832c.10.23): the applier reads it and keeps its models.
        self.state.setdefault("keys", [dict(KEY_ROW)])
        self.writes = []

    def call(self, method, path, body=None, timeout=None):
        if method == "GET" and path == "/api/keys":
            return {"keys": [dict(row, key=PLACEHOLDER) for row in self.state["keys"]]}
        self.writes.append((method, path, body))
        body = dict(body or {})
        if method == "PATCH" and path.startswith("/api/keys/"):
            for row in self.state["keys"]:
                if row["id"] == path.rsplit("/", 1)[1]:
                    row.update(body)
        elif method == "POST" and path == "/api/providers":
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
                                   "models": [{"model": ref} for ref in body["models"]],
                                   "config": dict(body.get("config") or {})}
        elif method == "PUT" and path.startswith("/api/combos/"):
            self.state["combo"].update(models=[{"model": ref} for ref in body["models"]],
                                       strategy=body.get("strategy"),
                                       config=dict(body.get("config") or {}))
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

    def test_the_cloudflare_models_join_the_combo_after_kilo(self):
        models = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())
        cloudflare = [ref for ref in models if ref.startswith("cloudflare-ai/")]
        self.assertEqual(cloudflare,
                         ["cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                          "cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct"])
        kilo = [ref for ref in models if ref.startswith("kilo-gateway/")]
        self.assertLess(models.index(kilo[-1]), models.index(cloudflare[0]))

    def test_the_cloudflare_pool_blocks_every_model_it_lists(self):
        # 10,000 neurons a day is one account-wide pool across every @cf model, so
        # a block on one id has to block the rest: PROVIDERS marks it shared. The
        # pick reaches it through the gateway like every other provider (bead
        # home-manager-832c.10.23), never by calling cloudflare-ai itself.
        spec = importlib.util.spec_from_file_location("pick_model_shared",
                                                     ASSETS / "steps" / "pick-model.py")
        pick = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pick)
        shared = {provider: keyless
                  for provider, _label, keyless, _models in pick.PROVIDERS}
        self.assertTrue(shared["cloudflare-ai"])
        self.assertFalse(shared["groq"])
        self.assertEqual(pick.combo_only(), set())

        def free_models(provider):
            if provider not in ("opencode", "omniroute"):
                raise AssertionError(f"the pick called {provider} without the gateway")
            if provider == "opencode":
                return {}
            return {f"omniroute/{ref}": {"cost": {"input": 0, "output": 0}}
                    for ref in ("cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                                "cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct")}

        # The routing rule, not the session limits (which rule both @cf ids out
        # of a session today, beads home-manager-832c.10.22 and .10.24).
        tried = []
        with mock.patch.object(pick, "free_models", free_models), \
                mock.patch.object(pick, "session_unfit", return_value={}):
            found = pick.candidates(set(), tried)
        self.assertEqual([(model, provider) for model, provider, _ in found],
                         [("omniroute/cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                           "cloudflare-ai"),
                          ("omniroute/cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct",
                           "cloudflare-ai")])
        self.assertEqual(pick.blocked_providers(
            {"cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast": {}}), {"cloudflare-ai"})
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
        self.assertEqual(sorted(names), ["groq_api_key", "nvidia_api_key",
                                         "omniroute_cloudflare_account",
                                         "omniroute_cloudflare_key",
                                         "omniroute_cohere_key", "omniroute_gemini_key",
                                         "omniroute_kilo_key"])

    def test_the_cloudflare_connection_carries_its_account_as_provider_specific_data(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        omniroute_free.apply_changes(
            plan, self.defs, gateway.call,
            secret=lambda name: (ACCOUNT_ID if name == "omniroute_cloudflare_account"
                                 else PLACEHOLDER))
        created = [body for method, path, body in gateway.writes
                   if method == "POST" and path == "/api/providers"
                   and body.get("provider") == "cloudflare-ai"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["providerSpecificData"], {"accountId": ACCOUNT_ID})
        # The executor reads the account id from providerSpecificData only: a
        # top-level field is not what the gateway's cloudflare-ai executor reads.
        self.assertNotIn("accountId", created[0])
        self.assertNotIn(ACCOUNT_ID, json.dumps(plan))

    def test_a_refused_connection_never_echoes_the_account_id(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)

        def refuses(method, path, body=None, timeout=None):
            if method == "POST" and path == "/api/providers":
                raise omniroute_free.Rejected(
                    f"POST /api/providers answered 400: unknown account {ACCOUNT_ID}")
            return gateway.call(method, path, body, timeout)

        report = omniroute_free.apply_changes(
            plan, self.defs, refuses,
            secret=lambda name: (ACCOUNT_ID if name == "omniroute_cloudflare_account"
                                 else PLACEHOLDER))
        self.assertIn("cloudflare-ai", [item["provider"] for item in report["failed"]])
        self.assertNotIn(ACCOUNT_ID, json.dumps(report))
        self.assertIn(omniroute_free.REDACTED, json.dumps(report["failed"]))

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
        kept = [ref for ref in self.models if not ref.startswith("groq/")]
        state = {"connections": [{"id": "nvidia", "provider": "nvidia",
                                  "name": "NVIDIA API catalog",
                                  "url": "https://integrate.api.nvidia.com/v1"}],
                 "combo": {"id": "marble-free", "name": "marble-free",
                           "strategy": "priority",
                           "models": [{"model": ref} for ref in self.models],
                           "config": dict(self.defs["combo"].get("config") or {})}}
        plan = omniroute_free.plan_changes(self.defs, self.models, state)
        self.assertEqual(plan["combo"]["action"], "unchanged")
        gateway = FakeGateway(state)
        report = omniroute_free.apply_changes(
            plan, self.defs, self.refuses_groq(gateway), secret=lambda name: PLACEHOLDER)
        self.assertEqual(omniroute_free.combo_model_refs(gateway.state["combo"]), kept)
        self.assertEqual(report["models"], kept)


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
            omniroute_free.read_providers(), self.config(), load_defs()), [])

    def test_the_gateway_block_lists_its_combo_then_every_allowlist_model(self):
        whitelists = omniroute_free.opencode_whitelists(omniroute_free.read_providers(),
                                                        load_defs())
        self.assertEqual(list(whitelists), ["omniroute"])
        ids = whitelists["omniroute"]
        self.assertEqual(ids[0], "marble-free")
        self.assertIn("nvidia/nvidia/nemotron-3-ultra-550b-a55b", ids)
        self.assertIn("groq/openai/gpt-oss-120b", ids)
        self.assertIn("cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct", ids)

    def test_every_provider_is_reachable_through_the_gateway(self):
        # Bead home-manager-832c.10.23: every PROVIDERS entry with a model list
        # is a gateway route the pass can name, and the restricted key the
        # applier keeps may name exactly those models.
        defs = load_defs()
        entries = omniroute_free.read_providers()
        allow = omniroute_free.combo_models(entries, defs)
        keyed = omniroute_free.key_models(allow, defs)
        routes = set(self.config()["provider"]["omniroute"]["whitelist"])
        for provider, models in entries:
            if models is None:
                self.assertIn(provider, defs["direct_only"])  # Zen: keyless, built in
                continue
            for ref in models:
                plain = ref.split("/", 1)[1] if provider == "omniroute" else ref
                self.assertIn(plain, routes, ref)
                if provider != "omniroute":
                    self.assertIn(ref, keyed, ref)
        self.assertEqual(set(omniroute_free.route_probes(keyed)),
                         {provider for provider, models in entries
                          if models and provider != "omniroute"})

    def test_the_pass_config_reads_only_the_gateway_key(self):
        text = omniroute_free.OPENCODE_CONFIG.read_text()
        self.assertEqual(re.findall(r"/run/secrets/(\w+)", text),
                         ["factory_omniroute_api_key"])

    def test_a_direct_provider_block_is_refused(self):
        entries = omniroute_free.read_providers()
        defs = load_defs()
        config = self.config()
        config["provider"]["groq"] = {"options": {"apiKey": "{file:/run/secrets/groq_api_key}"},
                                      "whitelist": ["openai/gpt-oss-120b"]}
        violations = omniroute_free.check_opencode(entries, config, defs)
        self.assertTrue(any("'groq'" in violation and "gateway" in violation
                            for violation in violations), violations)

    def test_a_gateway_block_with_another_key_is_refused(self):
        config = self.config()
        config["provider"]["omniroute"]["options"]["apiKey"] = "{file:/run/secrets/groq_api_key}"
        violations = omniroute_free.check_opencode(omniroute_free.read_providers(), config,
                                                   load_defs())
        self.assertTrue(any("factory_omniroute_api_key" in violation
                            for violation in violations), violations)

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
        config["provider"]["omniroute"]["whitelist"].append("nvidia/nvidia/llama-4-maverick")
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


class ProviderFallback(unittest.TestCase):
    """Each free provider joins the combo behind the ones before it (832c.10.4)."""

    def setUp(self):
        self.defs = load_defs()
        self.models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)

    def models_of(self, provider):
        return [ref for ref in self.models if ref.startswith(provider + "/")]

    def assert_after(self, provider, previous):
        refs = self.models_of(provider)
        self.assertTrue(refs, f"{provider} contributes no combo model")
        self.assertLess(self.models.index(self.models_of(previous)[-1]),
                        self.models.index(refs[0]))

    def test_gemini_models_join_the_combo_after_groq(self):
        self.assertEqual(self.models_of("gemini"),
                         ["gemini/gemini-3-flash-preview", "gemini/gemini-3.1-flash-lite",
                          "gemini/gemini-3.5-flash-lite", "gemini/gemma-4-31b-it"])
        self.assert_after("gemini", "groq")

    def test_cohere_models_join_the_combo_after_gemini(self):
        self.assertEqual(self.models_of("cohere"),
                         ["cohere/command-a-03-2025", "cohere/command-r-plus-08-2024"])
        self.assert_after("cohere", "gemini")

    def test_kilo_models_join_the_combo_after_cohere(self):
        self.assertEqual(self.models_of("kilo-gateway"),
                         ["kilo-gateway/kilo-auto/free",
                          "kilo-gateway/nvidia/nemotron-3.5-lightning:free",
                          "kilo-gateway/nvidia/nemotron-3-ultra-550b-a55b:free",
                          "kilo-gateway/nvidia/nemotron-3.5-super-vl:free",
                          "kilo-gateway/particle-ai/particle-1:free"])
        self.assert_after("kilo-gateway", "cohere")

    def test_the_new_connections_read_their_own_secret(self):
        for provider, name, url in (
                ("gemini", "omniroute_gemini_key",
                 "https://generativelanguage.googleapis.com/v1beta/models"),
                ("cohere", "omniroute_cohere_key", "https://api.cohere.com/compatibility/v1"),
                ("kilo-gateway", "omniroute_kilo_key", "https://api.kilo.ai/api/gateway")):
            conn = next(conn for conn in self.defs["connections"]
                        if conn["provider"] == provider)
            self.assertEqual(conn["secret"], name)
            self.assertEqual(conn["url"], url)
            self.assertNotIn("apiKey", json.dumps(conn))

    def test_the_trial_providers_do_not_share_their_quota_with_others(self):
        shared = {provider: keyless for provider, _label, keyless, _models
                  in _providers(path=omniroute_free.PROVIDERS_FILE)}
        self.assertFalse(shared["gemini"])
        self.assertTrue(shared["cohere"])  # one monthly trial pool, one block
        self.assertFalse(shared["kilo-gateway"])


def _providers(path):
    """The allowlist rows with their labels and shared flag, for the flag tests."""
    return omniroute_free.model_providers.rows(path)


class DeferredProviders(unittest.TestCase):
    """A validated key the gateway cannot use yet stays out of the combo."""

    def setUp(self):
        self.defs = load_defs()

    def test_a_deferred_provider_is_never_connected_or_in_the_combo(self):
        models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)
        connected = {conn["provider"] for conn in self.defs["connections"]}
        for provider in self.defs["deferred"]:
            self.assertNotIn(provider, connected)
            self.assertFalse([ref for ref in models if ref.startswith(provider + "/")])

    def test_each_deferred_entry_says_why(self):
        for provider, reason in self.defs["deferred"].items():
            self.assertTrue(provider)
            self.assertGreater(len(reason.strip()), 40, provider)

    def test_the_plan_reports_the_deferred_providers(self):
        models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)
        plan = omniroute_free.plan_changes(self.defs, models,
                                           {"connections": [], "combo": None})
        self.assertEqual(sorted(plan["deferred"]), sorted(self.defs["deferred"]))
        self.assertNotIn(PLACEHOLDER, json.dumps(plan))

    def test_the_cloudflare_connection_names_the_account_id_requirement(self):
        conn = next(conn for conn in self.defs["connections"]
                    if conn["provider"] == "cloudflare-ai")
        self.assertEqual(conn["secret"], "omniroute_cloudflare_key")
        self.assertEqual(conn["account_secret"], "omniroute_cloudflare_account")
        self.assertEqual(conn["url"], "https://api.cloudflare.com/client/v4/accounts")
        # The account id is not a key, but it is still not a literal in the tree:
        # no 32-hex Cloudflare account id may appear here.
        self.assertFalse(re.search(r"\b[0-9a-f]{32}\b", DEFS.read_text()))
        for conn in self.defs["connections"]:
            self.assertNotIn("accountId", json.dumps(conn))
        self.assertNotIn("cloudflare-ai", self.defs["deferred"])

    def test_a_combo_only_provider_is_connected_and_has_a_reason(self):
        connected = {conn["provider"] for conn in self.defs["connections"]}
        allowed = {provider for provider, models in omniroute_free.read_providers()
                   if models is not None}
        for provider, reason in self.defs["combo_only"].items():
            self.assertIn(provider, connected)
            self.assertIn(provider, allowed)
            self.assertGreater(len(reason.strip()), 40, provider)

    def test_a_combo_only_provider_without_a_connection_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "defs.json")
            defs = json.loads(DEFS.read_text())
            defs["combo_only"] = {"cloudflare-ai": "served only through the combo, a test"}
            defs["connections"] = [conn for conn in defs["connections"]
                                    if conn["provider"] != "cloudflare-ai"]
            path.write_text(json.dumps(defs))
            with self.assertRaises(omniroute_free.Drift):
                omniroute_free.read_defs(path)

    def test_a_combo_only_provider_that_is_also_deferred_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "defs.json")
            defs = json.loads(DEFS.read_text())
            defs["deferred"]["cloudflare-ai"] = "deferred and connected at once"
            path.write_text(json.dumps(defs))
            with self.assertRaises(omniroute_free.Drift):
                omniroute_free.read_defs(path)

    def test_a_deferred_provider_that_is_also_connected_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "defs.json")
            defs = json.loads(DEFS.read_text())
            defs["deferred"]["example-deferred"] = "no working route yet"
            defs["connections"].append({"provider": "example-deferred",
                                        "url": "https://example.invalid"})
            path.write_text(json.dumps(defs))
            with self.assertRaises(omniroute_free.Drift):
                omniroute_free.read_defs(path)

    def test_a_deferred_entry_without_a_reason_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "defs.json")
            defs = json.loads(DEFS.read_text())
            defs["deferred"]["sambanova"] = "  "
            path.write_text(json.dumps(defs))
            with self.assertRaises(omniroute_free.Drift):
                omniroute_free.read_defs(path)

    def test_an_unknown_top_level_key_is_still_ignored(self):
        # deferred is additive: an old file without it still reads.
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "defs.json")
            defs = json.loads(DEFS.read_text())
            defs.pop("deferred")
            path.write_text(json.dumps(defs))
            self.assertNotIn("deferred", omniroute_free.read_defs(path))


class RefusedNewProvider(unittest.TestCase):
    """A provider that refuses its key costs only its own models, and exits 1."""

    def setUp(self):
        self.defs = load_defs()
        self.models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)

    @staticmethod
    def refuses(provider, gateway):
        def call(method, path, body=None, timeout=None):
            if (method == "POST" and path == "/api/providers"
                    and (body or {}).get("provider") == provider):
                raise omniroute_free.Rejected("POST /api/providers answered 401: bad key")
            return gateway.call(method, path, body, timeout)
        return call

    def test_a_refused_gemini_key_leaves_the_combo_without_gemini(self):
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        report = omniroute_free.apply_changes(
            plan, self.defs, self.refuses("gemini", gateway), secret=lambda name: PLACEHOLDER)
        self.assertEqual([item["provider"] for item in report["failed"]], ["gemini"])
        self.assertFalse([ref for ref in report["models"] if ref.startswith("gemini/")])
        self.assertEqual(omniroute_free.combo_model_refs(gateway.state["combo"]),
                         report["models"])
        self.assertTrue([ref for ref in report["models"] if ref.startswith("cohere/")])

    def test_a_refused_provider_makes_the_apply_exit_one(self):
        gateway = FakeGateway()
        call = self.refuses("kilo-gateway", gateway)

        class FakeApi:
            def __init__(self_inner, base, password, timeout=None):
                self_inner.base = base
                self_inner.opener = None

            def login(self_inner):
                return None

            def call(self_inner, method, path, body=None, timeout=None):
                return call(method, path, body, timeout)

        output = io.StringIO()
        argv = ["omniroute-free.py", "--apply"]
        with mock.patch.object(omniroute_free, "Api", FakeApi), \
                mock.patch.object(omniroute_free, "read_secret",
                                  lambda name, root=None: PLACEHOLDER), \
                mock.patch.object(omniroute_free, "RANKING_FILE",
                                  Path("/nonexistent/model-ranking.json")), \
                mock.patch.object(omniroute_free, "live_catalogs", NO_CATALOG), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            code = omniroute_free.main()
        self.assertEqual(code, 1)
        result = json.loads(output.getvalue())
        self.assertEqual([item["provider"] for item in result["failed"]], ["kilo-gateway"])
        self.assertNotIn(PLACEHOLDER, output.getvalue())
        stitched = omniroute_free.combo_model_refs(gateway.state["combo"])
        self.assertFalse([ref for ref in stitched if ref.startswith("kilo-gateway/")])
        self.assertTrue([ref for ref in stitched if ref.startswith("gemini/")])


class NoSecretInOutput(unittest.TestCase):
    """No credential value can reach a plan, a report or the standard streams."""

    def setUp(self):
        self.defs = load_defs()
        self.models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)

    def test_every_secret_value_stays_off_every_output(self):
        values = {name: f"value-of-{name}" for name in
                  ("nvidia_api_key", "groq_api_key", "omniroute_gemini_key",
                   "omniroute_cohere_key", "omniroute_kilo_key",
                   "omniroute_cloudflare_key", "omniroute_cloudflare_account")}
        gateway = FakeGateway()
        plan = omniroute_free.plan_changes(self.defs, self.models, gateway.state)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            report = omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                                  secret=lambda name: values[name])
        sent = json.dumps([body for _method, _path, body in gateway.writes])
        for name, value in values.items():
            self.assertIn(value, sent, f"{name} never reached the gateway")
            self.assertNotIn(value, out.getvalue())
            self.assertNotIn(value, err.getvalue())
            self.assertNotIn(value, json.dumps(report))
            self.assertNotIn(value, json.dumps(plan))
        self.assertNotIn(PLACEHOLDER, out.getvalue() + err.getvalue())

    def test_a_deferred_reason_holds_no_credential(self):
        raw = DEFS.read_text()
        for marker in ("apiKey", "Bearer", "Authorization", "x-goog-api-key"):
            self.assertNotIn(marker, raw)
        for name in ("omniroute_gemini_key", "omniroute_cohere_key", "omniroute_kilo_key",
                     "omniroute_cloudflare_key", "omniroute_cloudflare_account"):
            self.assertIn(name, raw)  # the name may appear; the value may not



class FakeApi:
    """The applier only reads `base` and `opener` off the session."""

    base = "http://omniroute.invalid"
    opener = None


def live_state(defs, combo=None):
    """The gateway state a healthy deployment holds, built from the definitions."""
    return {"connections": [{"id": conn["provider"], "provider": conn["provider"],
                             "name": conn.get("name") or conn["provider"],
                             "url": conn["url"]} for conn in defs["connections"]],
            "combo": combo}


class StaleKey(unittest.TestCase):
    """`--apply` re-pushes a stored key the gateway's own connection test refuses.

    The deployment mounts the secret; the connection holds a copy. When the
    secret rotates, the copy goes stale and `call_logs` shows 401 while the
    mounted secret is right, so the applier has to test the connection rather
    than trust its own earlier write (bead home-manager-832c.10.11).
    """

    def setUp(self):
        self.defs = load_defs()
        self.models = omniroute_free.combo_models(omniroute_free.read_providers(), self.defs)
        self.state = live_state(self.defs)

    def probe(self, answers):
        return omniroute_free.probe_connections(
            FakeApi(), self.state, self.defs,
            send=lambda ident: answers.get(ident, (200, {"success": True})))

    def test_a_refused_key_is_re_pushed_and_the_plan_names_it(self):
        broken, tests = self.probe({"nvidia": (401, {"success": False,
                                                    "error": "Invalid API key"})})
        self.assertEqual(broken, {"nvidia": 401})
        self.assertFalse(tests["nvidia"]["ok"])
        self.assertTrue(tests["groq"]["ok"])
        plan = omniroute_free.plan_changes(self.defs, self.models, self.state, broken)
        self.assertEqual([want["provider"] for want in plan["update"]], ["nvidia"])
        self.assertTrue(plan["update"][0]["rekey"])
        self.assertIn("credential", plan["update"][0]["drift"])
        gateway = FakeGateway(self.state)
        result = omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                              secret=lambda name: PLACEHOLDER)
        self.assertEqual(result["changes"][0]["action"], "rekeyed")
        patched = [body for method, path, body in gateway.writes if method == "PATCH"]
        self.assertEqual(len(patched), 1)
        self.assertEqual(patched[0]["apiKey"], PLACEHOLDER)
        self.assertNotIn(PLACEHOLDER, json.dumps(result))
        self.assertEqual(
            omniroute_free.plan_changes(self.defs, self.models, gateway.state, {})["update"], [])

    def test_a_healthy_gateway_is_not_re_pushed(self):
        broken, tests = self.probe({})
        self.assertEqual(broken, {})
        self.assertTrue(all(test["ok"] for test in tests.values()))
        plan = omniroute_free.plan_changes(self.defs, self.models, self.state, broken)
        self.assertEqual(plan["update"], [])
        self.assertEqual(sorted(plan["unchanged"]),
                         sorted(conn["provider"] for conn in self.defs["connections"]))
        gateway = FakeGateway(self.state)
        result = omniroute_free.apply_changes(plan, self.defs, gateway.call,
                                              secret=lambda name: PLACEHOLDER)
        self.assertNotIn("rekeyed", [change["action"] for change in result["changes"]])
        for method, path, body in gateway.writes:
            self.assertNotIn("apiKey", body or {})

    def test_a_status_that_is_not_a_refusal_leaves_the_key_alone(self):
        broken, tests = self.probe({"nvidia": (500, {}), "groq": (429, None)})
        self.assertEqual(broken, {})
        self.assertEqual(tests["nvidia"]["status"], 500)
        self.assertFalse(tests["nvidia"]["ok"])

    def test_a_success_false_answer_counts_as_a_refusal(self):
        broken, tests = self.probe({"cohere": (200, {"success": False,
                                                     "error": "Invalid API key"})})
        self.assertEqual(broken, {"cohere": 200})
        self.assertFalse(tests["cohere"]["ok"])

    def test_a_valid_false_answer_counts_as_a_refusal(self):
        # The live gateway's shape (2026-12-01): HTTP 200, the verdict in `valid`.
        stale = {"valid": False, "error": "Invalid API key",
                 "diagnosis": {"type": "upstream_auth_error", "code": "auth_failed"}}
        broken, tests = self.probe({"nvidia": (200, stale)})
        self.assertEqual(broken, {"nvidia": 200})
        self.assertFalse(tests["nvidia"]["ok"])
        plan = omniroute_free.plan_changes(self.defs, self.models, self.state, broken)
        self.assertEqual([want["provider"] for want in plan["update"]], ["nvidia"])
        self.assertTrue(plan["update"][0]["rekey"])

    def test_the_test_verdict_reads_both_payload_shapes(self):
        ok = omniroute_free.test_ok
        self.assertTrue(ok(200, {"success": True}))
        self.assertTrue(ok(200, {"valid": True, "latencyMs": 120}))
        self.assertTrue(ok(200, None))
        self.assertFalse(ok(200, {"success": False}))
        self.assertFalse(ok(200, {"valid": False}))
        self.assertFalse(ok(200, {"diagnosis": {"type": "upstream_auth_error"}}))
        self.assertFalse(ok(200, {"diagnosis": {"code": "auth_failed"}}))
        self.assertFalse(ok(401, {"success": True}))

    def test_an_unreachable_provider_is_reported_but_not_repaired(self):
        def send(ident):
            raise omniroute_free.Unreachable("timed out")

        broken, tests = omniroute_free.probe_connections(FakeApi(), self.state, self.defs,
                                                         send=send)
        self.assertEqual(broken, {})
        self.assertIsNone(tests["nvidia"]["status"])
        self.assertFalse(tests["nvidia"]["ok"])

    def test_a_rekey_with_no_credential_named_fails_that_connection_only(self):
        defs = load_defs()
        next(conn for conn in defs["connections"] if conn["provider"] == "nvidia").pop("secret")
        plan = omniroute_free.plan_changes(defs, self.models, self.state, {"nvidia": 401})
        gateway = FakeGateway(self.state)
        result = omniroute_free.apply_changes(plan, defs, gateway.call,
                                              secret=lambda name: PLACEHOLDER)
        self.assertEqual([item["provider"] for item in result["failed"]], ["nvidia"])
        self.assertIn("no credential", result["failed"][0]["error"])
        self.assertEqual([body for method, path, body in gateway.writes
                          if method == "PATCH"], [])

    def test_only_a_declared_connection_is_tested(self):
        self.state["connections"].append({"id": "extra", "provider": "openrouter",
                                          "name": "x", "url": "https://example.invalid"})
        seen = []

        def send(ident):
            seen.append(ident)
            return 200, {"success": True}

        omniroute_free.probe_connections(FakeApi(), self.state, self.defs, send=send)
        self.assertEqual(sorted(seen),
                         sorted(conn["provider"] for conn in self.defs["connections"]))
        self.assertNotIn("openrouter", seen)


class RankedOrder(unittest.TestCase):
    """The ranking decides the combo's order; the allowlist keeps its membership."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "model-ranking.json"
        self.allow = omniroute_free.combo_models(omniroute_free.read_providers(), load_defs())

    def tearDown(self):
        self._tmp.cleanup()

    def ranking(self, combo):
        self.path.write_text(json.dumps({"head": combo[0] if combo else None, "combo": combo}))

    def test_the_ranking_reorders_the_combo_and_may_leave_out_a_retired_model(self):
        head = "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b"
        second = "cohere/command-a-03-2025"
        retired = "groq/openai/gpt-oss-120b"
        chosen = [head, second] + [ref for ref in self.allow if ref not in (head, second, retired)]
        self.ranking(chosen)
        self.assertEqual(omniroute_free.ranking_models(self.path, self.allow), chosen)
        self.assertNotIn(retired, omniroute_free.ranking_models(self.path, self.allow))
        plan = omniroute_free.plan_changes(load_defs(), chosen, live_state(load_defs()))
        self.assertEqual(plan["combo"]["models"], chosen)
        self.assertEqual(plan["combo"]["models"][0], head)

    def test_a_model_the_allowlist_does_not_hold_never_joins_the_combo(self):
        self.ranking(["evil/model", "cohere/command-a-03-2025"])
        self.assertEqual(omniroute_free.ranking_models(self.path, self.allow),
                         ["cohere/command-a-03-2025"])

    def test_a_ranking_that_names_no_allowlist_model_is_refused(self):
        self.ranking(["evil/model"])
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.ranking_models(self.path, self.allow)

    def test_a_missing_ranking_is_refused(self):
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.ranking_models(self.path, self.allow)

    def test_with_no_flag_the_stored_ranking_decides_the_order(self):
        chosen = list(reversed(self.allow))
        self.ranking(chosen)
        models, order = omniroute_free.combo_order(self.allow, None, self.path)
        self.assertEqual(models, chosen)
        self.assertEqual(order["source"], "ranking")

    def test_no_ranking_on_disk_falls_back_to_providers_order_with_a_note(self):
        models, order = omniroute_free.combo_order(self.allow, None, self.path)
        self.assertEqual(models, self.allow)
        self.assertEqual(order["source"], "providers")
        self.assertIn(str(self.path), order["note"])

    def test_no_ranking_flag_opts_out(self):
        self.ranking(list(reversed(self.allow)))
        models, order = omniroute_free.combo_order(self.allow, None, None)
        self.assertEqual(models, self.allow)
        self.assertEqual(order["source"], "providers")

    def run_main(self, argv, gateway):
        class Session:
            def __init__(self_inner, base, password, timeout=None):
                self_inner.base = base
                self_inner.opener = None

            def login(self_inner):
                return None

            def call(self_inner, method, path, body=None, timeout=None):
                if method == "GET" and path == "/api/providers":
                    return {"connections": gateway.state["connections"]}
                if method == "GET" and path == "/api/combos":
                    combo = gateway.state["combo"]
                    return {"combos": [combo] if combo else []}
                return gateway.call(method, path, body, timeout)

        output = io.StringIO()
        with mock.patch.object(omniroute_free, "Api", Session), \
                mock.patch.object(omniroute_free, "read_secret",
                                  lambda name, root=None: PLACEHOLDER), \
                mock.patch.object(omniroute_free, "probe_connections",
                                  lambda api, state, defs: ({}, {})), \
                mock.patch.object(omniroute_free, "RANKING_FILE", self.path), \
                mock.patch.object(omniroute_free, "live_catalogs",
                                  getattr(self, "catalogs", NO_CATALOG)), \
                mock.patch.object(sys, "argv", ["omniroute-free.py", *argv]), \
                contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            code = omniroute_free.main()
        return code, json.loads(output.getvalue())

    def test_a_plain_apply_keeps_the_ranked_order_and_a_second_is_a_no_op(self):
        chosen = list(reversed(self.allow))
        self.ranking(chosen)
        gateway = FakeGateway(live_state(load_defs(), {
            "id": "marble-free", "name": "marble-free", "strategy": "priority",
            "models": [{"model": ref} for ref in self.allow]}))
        code, result = self.run_main(["--apply"], gateway)
        self.assertEqual(code, 0)
        self.assertEqual(result["order"]["source"], "ranking")
        self.assertEqual(omniroute_free.combo_model_refs(gateway.state["combo"]), chosen)
        self.assertEqual(result["remaining"]["combo"], "unchanged")
        writes = len(gateway.writes)
        code, result = self.run_main(["--apply"], gateway)
        self.assertEqual(code, 0)
        self.assertEqual(result["plan"]["combo"]["action"], "unchanged")
        self.assertEqual(gateway.writes[writes:], [])

    def test_verify_fails_when_the_live_order_is_not_the_ranking(self):
        self.ranking(list(reversed(self.allow)))
        gateway = FakeGateway(live_state(load_defs(), {
            "id": "marble-free", "name": "marble-free", "strategy": "priority",
            "models": [{"model": ref} for ref in self.allow]}))
        with mock.patch.object(omniroute_free, "request",
                               lambda *a, **k: (200, {"valid": True})), \
                mock.patch.object(omniroute_free, "guard_proof",
                                  lambda *a, **k: {"ok": True}), \
                mock.patch.object(omniroute_free, "SECRETS", Path(self._tmp.name)):
            (Path(self._tmp.name) / omniroute_free.INFERENCE_SECRET).write_text("x")
            code, result = self.run_main(["--verify"], gateway)
            self.assertEqual(code, 1)
            self.assertFalse(result["comboOrder"]["ok"])
            gateway.state["combo"]["models"] = [{"model": ref}
                                                for ref in reversed(self.allow)]
            code, result = self.run_main(["--verify"], gateway)
            self.assertEqual(code, 1)  # the key does not name the allowlist yet
            self.assertEqual(result["keyModels"]["missing"], sorted(omniroute_free.key_models(self.allow, omniroute_free.read_defs(omniroute_free.DEFS_FILE))))
            gateway.state["keys"][0]["allowedModels"] = list(omniroute_free.key_models(self.allow, omniroute_free.read_defs(omniroute_free.DEFS_FILE)))
            code, result = self.run_main(["--verify"], gateway)
        self.assertEqual(code, 0)
        self.assertTrue(result["comboOrder"]["ok"])

    def test_a_ranking_that_is_not_json_is_refused(self):
        self.path.write_text("{not json")
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.ranking_models(self.path, self.allow)


class CatalogMembers(unittest.TestCase):
    """A combo member its provider's own catalog does not list leaves the combo
    with a recorded reason (bead home-manager-q1kv); the gateway's model map
    alone never drops one, because it omits ids the gateway routes."""

    setUp, tearDown = RankedOrder.setUp, RankedOrder.tearDown
    ranking, run_main = RankedOrder.ranking, RankedOrder.run_main
    MINIMAX = "nvidia/minimaxai/minimax-m3.1-flash"
    NEMOTRON = "nvidia/nvidia/nemotron-3-ultra-550b-a55b"

    def upstream(self, listings):
        asked = []

        def fetch(provider):
            asked.append(provider)
            ids = listings.get(provider)
            return (ids, None) if ids is not None else (None, "no credential mounted")
        return fetch, asked

    def test_a_member_its_provider_does_not_list_is_dropped_with_a_reason(self):
        fetch, _ = self.upstream({"nvidia": ["nvidia/nemotron-3-ultra-550b-a55b"]})
        kept, dropped, unverified = omniroute_free.catalog_members(
            [self.MINIMAX, self.NEMOTRON], {"nvidia": []}, fetch)
        self.assertEqual(kept, [self.NEMOTRON])
        self.assertEqual([item["model"] for item in dropped], [self.MINIMAX])
        self.assertIn("does not list 'minimaxai/minimax-m3.1-flash'", dropped[0]["reason"])
        self.assertEqual(unverified, [])

    def test_the_gateway_map_omitting_a_routable_id_does_not_drop_it(self):
        # The live state on 2026-12-01: /api/pricing/models lists 12 nvidia ids
        # without MiniMax; NVIDIA's own /v1/models lists it and the gateway
        # routes it (200).
        fetch, asked = self.upstream({"nvidia": ["minimaxai/minimax-m3.1-flash",
                                                 "nvidia/nemotron-3-ultra-550b-a55b"]})
        kept, dropped, _ = omniroute_free.catalog_members(
            [self.MINIMAX, self.NEMOTRON],
            {"nvidia": ["nvidia/nemotron-3-ultra-550b-a55b"]}, fetch)
        self.assertEqual(kept, [self.MINIMAX, self.NEMOTRON])
        self.assertEqual(dropped, [])
        self.assertEqual(asked, ["nvidia"])  # one listing per provider, only when needed

    def test_an_unreadable_provider_catalog_keeps_the_member_unverified(self):
        fetch, _ = self.upstream({})
        kept, dropped, unverified = omniroute_free.catalog_members(
            [self.MINIMAX], None, fetch)
        self.assertEqual((kept, dropped), ([self.MINIMAX], []))
        self.assertIn("no credential mounted", unverified[0]["reason"])

    def test_a_combo_with_no_listed_member_is_refused(self):
        fetch, _ = self.upstream({"nvidia": ["something/else"]})
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.catalog_members([self.MINIMAX], None, fetch)

    def test_apply_drops_the_unlisted_member_and_records_why(self):
        # The member NVIDIA's own catalog leaves out must be one the allowlist
        # holds, so the test takes it from the real allowlist.
        gone = "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b"
        self.assertIn(gone, self.allow)
        chosen = list(self.allow)
        self.ranking(chosen)
        listings = {"nvidia": [ref.partition("/")[2] for ref in self.allow
                               if ref.startswith("nvidia/") and ref != gone]}
        self.catalogs = lambda api, defs: (None, self.upstream(listings)[0])
        gateway = FakeGateway(live_state(load_defs()))
        code, result = self.run_main(["--apply"], gateway)
        self.assertEqual(code, 0)
        live = omniroute_free.combo_model_refs(gateway.state["combo"])
        self.assertNotIn(gone, live)
        self.assertEqual(live, [ref for ref in chosen if ref != gone])
        self.assertEqual([item["model"] for item in result["droppedByCatalog"]], [gone])
        self.assertTrue(result["droppedByCatalog"][0]["reason"])
        # The restricted key still names the whole allowlist: pick-model.py's
        # per-provider routes are not the combo's business.
        self.assertIn(gone, gateway.state["keys"][0]["allowedModels"])

HEALTH_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "combo-health-24h.json"


class ComboHealth(unittest.TestCase):
    """--health: the gateway's per-member counts, read behind the dashboard login
    (orders/combo-health.toml). The fixture is a real 24 h answer, trimmed."""

    def payload(self):
        return json.loads(HEALTH_FIXTURE.read_text())

    def test_the_sample_reads_per_member_with_a_percentage_rate(self):
        members = omniroute_free.combo_health(self.payload(), "marble-free")
        combo = next(c for c in self.payload()["combos"] if c["comboName"] == "marble-free")
        self.assertEqual(sorted(members), sorted(combo["models"]))
        self.assertEqual(members["nvidia/nvidia/nemotron-3-ultra-550b-a55b"],
                         {"requests": 1, "successRate": 100, "lastStatus": "ok",
                          "lastUsedAt": "2026-12-23T14:24:50.153Z"})
        self.assertEqual(members["gemini/gemini-3-flash-preview"],
                         {"requests": 0, "successRate": 0, "lastStatus": None,
                          "lastUsedAt": None})
        # Another combo's members never leak in.
        self.assertNotIn("cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast", members)

    def test_a_ref_held_twice_is_merged_and_weighted(self):
        payload = {"combos": [{"comboName": "marble-free", "targetHealth": [
            {"model": "a/x", "requests": 10, "successRate": 0, "lastStatus": "error",
             "lastUsedAt": "2026-12-23T10:00:00.000Z"},
            {"model": "a/x", "requests": 30, "successRate": 50, "lastStatus": "ok",
             "lastUsedAt": "2026-12-23T11:00:00.000Z"},
            {"model": "a/y", "requests": True, "successRate": "100"},
            "not a target", {"requests": 5}]}]}
        members = omniroute_free.combo_health(payload, "marble-free")
        self.assertEqual(members["a/x"], {"requests": 40, "successRate": 37.5,
                                          "lastStatus": "ok",
                                          "lastUsedAt": "2026-12-23T11:00:00.000Z"})
        self.assertEqual(members["a/y"], {"requests": 0, "successRate": None,
                                          "lastStatus": None, "lastUsedAt": None})
        self.assertEqual(sorted(members), ["a/x", "a/y"])

    def test_a_missing_combo_is_refused(self):
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_health(self.payload(), "no-such-combo")
        with self.assertRaises(omniroute_free.Drift):
            omniroute_free.combo_health({"error": "x"}, "marble-free")

    def run_health(self, login=None, argv=("--health",)):
        seen = []
        payload = self.payload()

        class Session:
            def __init__(self_inner, base, password, timeout=None):
                self_inner.base = base
                self_inner.opener = None

            def login(self_inner):
                if login:
                    raise login

            def call(self_inner, method, path, body=None, timeout=None):
                seen.append((method, path))
                return payload

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(omniroute_free, "Api", Session), \
                mock.patch.object(omniroute_free, "read_secret",
                                  lambda name, root=None: PLACEHOLDER), \
                mock.patch.object(sys, "argv", ["omniroute-free.py", *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = omniroute_free.main()
        return code, out.getvalue(), err.getvalue(), seen

    def test_main_prints_one_report_and_reads_one_path(self):
        code, out, err, seen = self.run_health()
        self.assertEqual(code, 0)
        self.assertEqual(seen, [("GET", "/api/usage/combo-health?range=24h")])
        report = json.loads(out)
        self.assertEqual(sorted(report), ["checkedAt", "combo", "members", "ok", "range"])
        self.assertEqual((report["ok"], report["range"], report["combo"]),
                         (True, "24h", load_defs()["combo"]["name"]))
        self.assertRegex(report["checkedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        for row in report["members"].values():
            self.assertEqual(sorted(row), ["lastStatus", "lastUsedAt", "requests", "successRate"])
        self.assertNotIn(PLACEHOLDER, out + err)

    def test_an_unreachable_gateway_is_a_tempfail_and_a_refused_login_is_one(self):
        code, out, _err, seen = self.run_health(login=omniroute_free.Unreachable("down"))
        self.assertEqual((code, out, seen), (omniroute_free.EX_TEMPFAIL, "", []))
        code, out, _err, seen = self.run_health(login=omniroute_free.Rejected("401"))
        self.assertEqual((code, out, seen), (omniroute_free.EX_REFUSED, "", []))

    def test_health_does_not_combine(self):
        for other in ("--apply", "--verify", "--check-free-only", "--check-opencode"):
            with self.subTest(other=other):
                code, _out, _err, seen = self.run_health(argv=("--health", other))
                self.assertEqual((code, seen), (omniroute_free.EX_CONFIG, []))


if __name__ == "__main__":
    unittest.main()


class ComboConfigTests(unittest.TestCase):
    def test_combo_config_drift_triggers_update_and_pushes_config(self):
        defs = {
            "connections": [{"provider": "nvidia", "name": "NVIDIA", "url": "https://integrate.api.nvidia.com/v1", "secret": "k"}],
            "combo": {"name": "marble-free", "strategy": "priority", "config": {"maxRetries": 0, "fallbackDelayMs": 0}},
        }
        models = ["nvidia/nvidia/nemotron-3-ultra-550b-a55b"]
        state = {
            "connections": [{"id": "c1", "provider": "nvidia", "name": "NVIDIA", "url": "https://integrate.api.nvidia.com/v1"}],
            "combo": {"id": "cb1", "name": "marble-free", "strategy": "priority", "models": models, "config": {}},
        }
        plan = omniroute_free.plan_changes(defs, models, state)
        self.assertEqual(plan["combo"]["action"], "update")
        self.assertEqual(plan["combo"]["config"], {"maxRetries": 0, "fallbackDelayMs": 0})

        calls = []
        omniroute_free.apply_changes(plan, defs, lambda m, p, b=None: calls.append((m, p, b)))
        self.assertEqual(calls, [("PUT", "/api/combos/cb1", {
            "models": models,
            "strategy": "priority",
            "config": {"maxRetries": 0, "fallbackDelayMs": 0},
        })])

        # Once live matches declared keys (even with extra gateway keys), no drift.
        state["combo"]["config"] = {"maxRetries": 0, "fallbackDelayMs": 0, "extraDefault": True}
        plan2 = omniroute_free.plan_changes(defs, models, state)
        self.assertEqual(plan2["combo"]["action"], "unchanged")
