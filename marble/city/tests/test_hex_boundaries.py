"""Architectural fitness tests for marble_core Hexagonal Architecture & tiered model routing."""
import ast
import re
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
from marble_core.ports.inference import CompletionRequest, CompletionResponse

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

SUBPROCESS_RUNS = {"run", "Popen", "call", "check_call", "check_output"}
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


# Files that still run ssh without SshPeerAdapter. The adapter itself, then
# call sites still to convert: tdarr-* and the files marked * belong to other
# work in progress; the rest are small follow-ups.
RAW_SSH = {
    "marble_core/adapters/ssh_peer.py",
    "backup_gate.py",  # *
    "steps/factory-build.py",  # *
    "checks/health.py",  # already wraps in host_command; takes a runner
    "deadman-ping.py",
    "fault-intake.py",
    "omniroute_admin.py",
    "tdarr-backlog.py",
    "tdarr-import-commission.py",
    "tdarr-intake-evidence.py",
    "tdarr-original-language.py",
    "tdarr-playback-sample.py",
    "tdarr-recovery-inventory.py",
    "tdarr-recovery-search.py",
    "tdarr-runtime-probe.py",
    "tdarr-watch.py",
}


def raw_ssh_lines(tree):
    """Lines that build an ssh command: a list or tuple starting with "ssh",
    or a call such as run("ssh", ...)."""
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            first = node.elts[0] if node.elts else None
        elif isinstance(node, ast.Call):
            first = node.args[0] if node.args else None
        else:
            continue
        if isinstance(first, ast.Constant) and first.value == "ssh":
            lines.append(node.lineno)
    return lines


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

    def test_ssh_goes_through_the_remote_peer_adapter(self):
        """A new ssh call goes through SshPeerAdapter (RemotePeerPort): BatchMode,
        ConnectTimeout, timeout(1) on the host, the step deadline. RAW_SSH lists
        the files that still build an ssh command line themselves."""
        found = {}
        for path in sorted(ASSETS.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            lines = raw_ssh_lines(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
            if lines:
                found[path.relative_to(ASSETS).as_posix()] = lines
        new = sorted(set(found) - RAW_SSH)
        self.assertEqual(new, [], f"raw ssh outside the adapter (use SshPeerAdapter): "
                                  f"{ {name: found[name] for name in new} }")
        self.assertEqual(sorted(RAW_SSH - set(found)), [], "converted: drop these from RAW_SSH")



    def test_git_runs_through_the_one_adapter(self):
        """A git(), _git(), git_at() or marble_git() helper calls
        marble_core.adapters.git.Git; it never runs git itself with its own
        timeout and error (architecture review candidate 6). Tdarr scripts
        are another agent's and are not checked here."""
        name = re.compile(r"^_?(marble_)?git(_at)?$")
        own = ASSETS / "marble_core" / "adapters" / "git.py"
        for path in sorted(ASSETS.rglob("*.py")):
            if path == own or path.name.startswith("tdarr-"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not name.match(fn.name):
                    continue
                for node in ast.walk(fn):
                    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                            and node.value.id == "subprocess" and node.attr in SUBPROCESS_RUNS):
                        self.fail(f"{path.relative_to(ASSETS)}:{node.lineno} {fn.name}() runs "
                                  f"subprocess.{node.attr}; use marble_core.adapters.git.Git")

# Scripts that still load another script by its path (architecture review
# candidate 12). A script's top level is not an interface: move the part they
# share into marble_core and import it. The list only shrinks.
SCRIPT_LOADERS = frozenset({
    "capability-scorecard.py", "fault-intake.py", "model_catalog.py", "model_rank.py",
    "stall-watch.py", "start-pass.py", "steps/dominion-whisper.py", "steps/pick-model.py",
    "steps/plan.py",
})


class TestNoNewScriptLoaders(unittest.TestCase):
    def test_no_new_script_loads_another_by_path(self):
        found = set()
        for path in ASSETS.rglob("*.py"):
            rel = path.relative_to(ASSETS).as_posix()
            if "__pycache__" in rel or path.name.startswith("tdarr-"):
                continue
            if "spec_from_file_location" in path.read_text(errors="replace"):
                found.add(rel)
        self.assertEqual(sorted(found - SCRIPT_LOADERS), [], "import from marble_core instead")
        self.assertEqual(sorted(SCRIPT_LOADERS - found), [], "a loader went: drop it from SCRIPT_LOADERS")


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



    def test_phase1_pick_small_model_selects_groq(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "pick_model_mod",
            ASSETS / "steps" / "pick-model.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        picked = mod.pick_small_model("opencode/deepseek-v3.2", city_dir=ASSETS.parent)
        self.assertTrue(picked.startswith("omniroute/groq/"), f"Expected Groq fast-tier small_model, got {picked}")

    def test_phase1_freshness_digest_uses_medium_tier(self):
        import importlib.util, tempfile
        spec = importlib.util.spec_from_file_location(
            "freshness_mod",
            ASSETS / "steps" / "freshness.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fake = FakeInference(reply="- Security fix CVE-2026-1234")
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            big_notes = "## repo v2.0\n" + ("breaking change note\n" * 300)
            digest = mod.maybe_digest_release_notes(big_notes, out_dir, adapter=fake)
            self.assertIsNotNone(digest)
            self.assertTrue(digest.exists())
            self.assertIn("CVE-2026-1234", digest.read_text())
            self.assertEqual(fake.requests[0].preferred_tier, "medium")

    def test_phase1_telegram_inbox_attaches_fast_intent(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "tg_inbox_mod",
            ASSETS / "telegram-inbox.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        upd = {"message": {"chat": {"id": int(mod.CHAT_ID)}, "message_id": 99, "text": "check oracle"}}
        out = mod.process_update(
            upd,
            token="t",
            filer=lambda text, source, message_id: "mb-99",
            replier=lambda token, text, reply_to_message_id=None: None,
            classifier=lambda text: {"intent": "status", "target": "oracle", "summary": text},
        )
        self.assertEqual(out["status"], "filed")
        self.assertEqual(out["intent"]["intent"], "status")
        self.assertEqual(out["intent"]["target"], "oracle")



    def test_phase2_porkbun_adapter_enforces_guardrails(self):
        from marble_core.adapters.porkbun import PorkbunAdapter
        from marble_core.domain.domains import GuardrailBlocked, domains_expiring_within
        from datetime import datetime, timezone

        secrets = FakeSecretStore({
            "factory_porkbun_api_key": "pk_test",
            "factory_porkbun_secret_api_key": "sk_test",
        })
        seen = []
        adapter = PorkbunAdapter(
            secrets,
            transport=lambda url, body: (seen.append((url, body)) or {"status": "SUCCESS", "domains": []}),
        )
        with self.assertRaises(GuardrailBlocked):
            adapter.call("domain/create", dry_run=False, owner_confirmed=False)
        res = adapter.call("domain/create", dry_run=True)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertTrue(seen[-1][1]["dryRun"])
        self.assertEqual(seen[-1][1]["apikey"], "pk_test")

        exp = domains_expiring_within(
            [
                {"domain": "soon.dev", "expireDate": "2026-05-01 00:00:00"},
                {"domain": "later.dev", "expireDate": "2027-05-01 00:00:00"},
            ],
            warn_days=30,
            now=datetime(2026, 4, 20, tzinfo=timezone.utc),
        )
        self.assertEqual([d["domain"] for d in exp], ["soon.dev"])

    def test_phase2_fleet_discovery_excludes_m02877(self):
        from marble_core.domain.fleet import filter_discoverable_peers, parse_tailscale_status
        ts = parse_tailscale_status({
            "Self": {"HostName": "loving-kypris", "OS": "linux"},
            "Peer": {
                "1": {"HostName": "mahakala", "Online": True, "OS": "linux"},
                "2": {"HostName": "m-02877", "Online": True, "OS": "darwin"},
                "3": {"HostName": "pixel-fold", "Online": True, "OS": "android"},
            },
        })
        eligible, excluded = filter_discoverable_peers(
            {
                "exclude_hosts": ["m-02877"],
                "peers": [
                    {"host": "mahakala", "os": "linux"},
                    {"host": "m-02877", "os": "darwin"},
                    {"host": "pixel-fold", "os": "android", "transport": "adb"},
                ],
            },
            ts,
        )
        self.assertEqual([p["host"] for p in eligible], ["mahakala", "pixel-fold"])
        self.assertEqual(excluded, ["m-02877"])



    def test_phase3_domain_extractions_pure(self):
        from marble_core.domain.changes import clean_path, floating, image_base, image_tag
        from marble_core.domain.backup import age_text, restore_problem_for
        from marble_core.domain.reports import cause_key, failing_notice_due

        self.assertEqual(clean_path("./marble/foo.py"), "marble/foo.py")
        self.assertIsNone(clean_path("../escape"))
        self.assertEqual(image_base("ghcr.io/foo/bar:1.2@sha256:abc"), "ghcr.io/foo/bar")
        self.assertEqual(image_tag("ghcr.io/foo/bar:1.2@sha256:abc"), "1.2")
        # a registry port is not a tag
        self.assertEqual(image_base("registry:5000/app"), "registry:5000/app")
        self.assertEqual(image_base("registry:5000/app:1.2"), "registry:5000/app")
        self.assertEqual(image_tag("registry:5000/app"), "")
        self.assertTrue(floating("16", {"latest"}))

        self.assertEqual(age_text(7200), "2 h")
        self.assertIsNone(
            restore_problem_for(
                "immich",
                {"receipt_databases": ["immich"]},
                {"found": True, "created": 1700000000, "age": 60, "databases": ["immich"], "failed": ["other"]},
            )
        )

        self.assertEqual(
            cause_key("Step ma-abc12 failed on commit deadbeef1234 at 42s"),
            cause_key("Step ma-zzz99 failed on commit 0123456789ab at 99s"),
        )
        self.assertTrue(failing_notice_due(["boom"], False, None))
        self.assertFalse(failing_notice_due(["boom 1"], True, [cause_key("boom 2")]))


if __name__ == "__main__":
    unittest.main()
