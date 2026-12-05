"""Use-cases for tiered free-model inference (fast micro-prompts & medium synthesis)."""
import json
from typing import Any, Dict, Optional
from marble_core.ports.inference import CompletionRequest, CompletionResponse, InferencePort


def classify_intent(inference: InferencePort, message: str) -> Dict[str, Any]:
    """Sub-second intent classification on the 'fast' tier (Groq 7-8k TPM)."""
    resp = inference.complete(
        CompletionRequest(
            system=(
                "Classify the owner's message into JSON: "
                '{"intent": "status|patrol|update|question|other", "target": "<optional>", "summary": "<short>"}. '
                "Return ONLY valid JSON."
            ),
            prompt=message[:4000],
            preferred_tier="fast",
            max_output_tokens=256,
            temperature=0.0,
            json_mode=True,
        )
    )
    try:
        parsed = json.loads(resp.text)
    except ValueError:
        parsed = {"intent": "other", "target": "", "summary": resp.text[:160]}
    parsed["_meta"] = {"tier": resp.tier_used, "model": resp.model_served, "latency_ms": resp.latency_ms}
    return parsed


def summarize_release_notes(inference: InferencePort, raw_notes: str, *, max_chars: int = 48000) -> CompletionResponse:
    """Compress raw upstream release notes on the 'medium' tier (Cohere / Cloudflare Workers AI)
    before a full-session classify pass runs."""
    return inference.complete(
        CompletionRequest(
            system=(
                "Summarize these upstream release notes concisely for a NixOS/Podman fleet maintainer. "
                "Highlight breaking changes, CVEs/security fixes, and required config migrations in <= 40 bullet lines."
            ),
            prompt=raw_notes[:max_chars],
            preferred_tier="medium",
            max_output_tokens=2048,
            temperature=0.1,
        )
    )
