"""Architectural fitness tests for marble_core Hexagonal Architecture & tiered model routing."""
import ast
import sys
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "assets"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))

from marble_core.adapters.fakes import FakeInference, FakeNotification, FakeRemotePeer, FakeSecretStore
from marble_core.adapters.omniroute import InferenceExhaustedError, OmniRouteInferenceAdapter
from marble_core.adapters.secrets_fs import FsSecretStore
from marble_core.app.tiered_complete import classify_intent, summarize_release_notes
from marble_core.domain.models import (
    clamp_max_tokens,
    eligible_models_for_tier,
    estimate_tokens,
    model_fits_tier,
    select_tier,
)
from marble_core.ports.inference import CompletionRequest

FORBIDDEN_PURE_IMPORTS = {
    "subprocess",
    "urllib",
    "http",
    "socket",
    "ssl",
    "ftplib",
    "shutil",
    "tempfile",
    "pathlib",
    "os",
}

SAMPLE_LIMITS = {
    "groq/openai/gpt-oss-120b": {"max_input": 8000},
    "groq/qwen/qwen3.8-27b": {"max_input": 7000},
    "cohere/command-a-03-2025": {"max_output": 8192},
    "cohere/command-r-plus-08-2024": {"max_output": 4096},
    "cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast": {"max_input": 24000},
    "cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct": {"max_input": 32768},
}

SAMPLE_MODELS = [
    "nvidia/minimaxai/minimax-m3.1-flash",
    "groq/openai/gpt-oss-120b",
    "groq/qwen/qwen3.8-27b",
    "cohere/command-a-03-2025",
    "cohere/command-r-plus-08-2024",
    "cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct",
]


class TestHexagonalBoundaries(unittest.TestCase):
    def test_domain_and_ports_have_zero_io_imports(self):
        core = ASSETS / "marble_core"
        for layer in ("domain", "ports"):
            files = sorted((core / layer).glob("*.py"))
            self.assertTrue(files, f"Expected files in marble_core/{layer}")
            for path in files:
                src = path.read_text(encoding="utf-8")
                self.assertNotIn("/run/secrets", src, f"{path} must not reference /run/secrets directly")
                tree = ast.parse(src, filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".")[0]
                            self.assertNotIn(top, FORBIDDEN_PURE_IMPORTS, f"{path} imports I/O module {top}")
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        top = node.module.split(".")[0]
                        self.assertNotIn(top, FORBIDDEN_PURE_IMPORTS, f"{path} imports I/O module {top}")


class TestTieredModelsDomain(unittest.TestCase):
    def test_fast_tier_prioritizes_groq_then_overflow(self):
        picked = eligible_models_for_tier("fast", SAMPLE_MODELS, SAMPLE_LIMITS)
        self.assertEqual(picked[:2], ["groq/openai/gpt-oss-120b", "groq/qwen/qwen3.8-27b"])
        self.assertIn("cohere/command-a-03-2025", picked)
        self.assertIn("nvidia/minimaxai/minimax-m3.1-flash", picked)

    def test_medium_tier_prioritizes_cohere_and_cloudflare_and_excludes_groq(self):
        picked = eligible_models_for_tier("medium", SAMPLE_MODELS, SAMPLE_LIMITS)
        self.assertEqual(
            picked[:4],
            [
                "cohere/command-a-03-2025",
                "cohere/command-r-plus-08-2024",
                "cloudflare-ai/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                "cloudflare-ai/@cf/qwen/qwen2.5-coder-32b-instruct",
            ],
        )
        self.assertNotIn("groq/openai/gpt-oss-120b", picked)
        self.assertNotIn("groq/qwen/qwen3.8-27b", picked)

    def test_full_tier_excludes_all_six_restricted_models(self):
        picked = eligible_models_for_tier("full", SAMPLE_MODELS, SAMPLE_LIMITS)
        self.assertEqual(picked, ["nvidia/minimaxai/minimax-m3.1-flash"])

    def test_auto_escalation_by_prompt_and_output_size(self):
        self.assertEqual(select_tier(1200, 512, "fast"), "fast")
        self.assertEqual(select_tier(9000, 512, "fast"), "medium")
        self.assertEqual(select_tier(30000, 512, "fast"), "full")
        self.assertEqual(select_tier(500, 3000, "fast"), "medium")
        self.assertEqual(select_tier(500, 16000, "medium"), "full")

    def test_clamp_max_tokens_respects_cohere_output_cap(self):
        self.assertEqual(clamp_max_tokens("medium", 8000, "cohere/command-r-plus-08-2024", SAMPLE_LIMITS), 4096)
        self.assertEqual(clamp_max_tokens("fast", 5000, "groq/openai/gpt-oss-120b", SAMPLE_LIMITS), 1536)


class TestOmniRouteTieredAdapter(unittest.TestCase):
    def test_routes_fast_to_groq_and_falls_back_on_error(self):
        seen = []

        def fake_post(url, headers, payload, timeout):
            seen.append((payload["model"], payload["max_tokens"]))
            if payload["model"] == "groq/openai/gpt-oss-120b":
                raise RuntimeError("429 rate limited")
            return {"model": payload["model"], "choices": [{"message": {"content": '{"intent":"status"}'}}]}

        adapter = OmniRouteInferenceAdapter(
            secrets=FakeSecretStore({"factory_omniroute_api_key": "test-key"}),
            candidate_models=SAMPLE_MODELS,
            limits=SAMPLE_LIMITS,
            transport=fake_post,
        )
        res = classify_intent(adapter, "how is mahakala?")
        self.assertEqual(res["intent"], "status")
        self.assertEqual(seen[0], ("groq/openai/gpt-oss-120b", 256))
        self.assertEqual(seen[1], ("groq/qwen/qwen3.8-27b", 256))
        self.assertEqual(res["_meta"]["tier"], "fast")

    def test_large_prompt_auto_escalates_fast_to_medium_cohere(self):
        seen = []

        def fake_post(url, headers, payload, timeout):
            seen.append((payload["model"], payload["max_tokens"]))
            return {"model": payload["model"], "choices": [{"message": {"content": "- bullet 1"}}]}

        adapter = OmniRouteInferenceAdapter(
            secrets=FakeSecretStore({"factory_omniroute_api_key": "test-key"}),
            candidate_models=SAMPLE_MODELS,
            limits=SAMPLE_LIMITS,
            transport=fake_post,
        )
        resp = summarize_release_notes(adapter, "x" * 24000)
        self.assertEqual(seen[0], ("cohere/command-a-03-2025", 2048))
        self.assertEqual(resp.tier_used, "medium")

    def test_exhausted_raises_clear_error(self):
        def always_fail(url, headers, payload, timeout):
            raise RuntimeError("boom")

        adapter = OmniRouteInferenceAdapter(
            secrets=FakeSecretStore(),
            candidate_models=["groq/openai/gpt-oss-120b"],
            limits=SAMPLE_LIMITS,
            transport=always_fail,
        )
        with self.assertRaises(InferenceExhaustedError):
            adapter.complete(CompletionRequest(prompt="hi", preferred_tier="fast"))


class TestFakesAndSecrets(unittest.TestCase):
    def test_fakes_work_for_ports(self):
        inf = FakeInference(reply='{"intent":"patrol","target":"mahakala"}')
        out = classify_intent(inf, "patrol mahakala")
        self.assertEqual(out["intent"], "patrol")
        peer = FakeRemotePeer()
        self.assertTrue(peer.run("mahakala", "hostname").ok)
        notif = FakeNotification()
        self.assertTrue(notif.send("<b>ok</b>").ok)
        self.assertEqual(FsSecretStore("/nonexistent").get("missing"), "")


if __name__ == "__main__":
    unittest.main()
