"""Pure domain rules for 3-tier free-model routing and token-budget escalation.

Unlocks restricted free-tier models (Groq 7-8k TPM, Cohere 4-8k output,
Cloudflare Workers AI 24-32k context) by matching each request's actual
prompt/output budget to the narrowest tier that can serve it safely.
"""
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class TierSpec:
    name: str
    max_prompt_tokens: int
    max_output_tokens: int
    min_input_floor: int
    min_output_floor: int
    preferred_prefixes: Tuple[str, ...] = ()


TIERS: Dict[str, TierSpec] = {
    "fast": TierSpec(
        name="fast",
        max_prompt_tokens=6000,
        max_output_tokens=1536,
        min_input_floor=7000,
        min_output_floor=1536,
        preferred_prefixes=("groq/",),
    ),
    "medium": TierSpec(
        name="medium",
        max_prompt_tokens=22000,
        max_output_tokens=4096,
        min_input_floor=24000,
        min_output_floor=4096,
        preferred_prefixes=("cohere/", "cloudflare-ai/"),
    ),
    "full": TierSpec(
        name="full",
        max_prompt_tokens=64000,
        max_output_tokens=32000,
        min_input_floor=64000,
        min_output_floor=32000,
        preferred_prefixes=(),
    ),
}

TIER_ORDER: Tuple[str, ...] = ("fast", "medium", "full")


def estimate_tokens(text: str) -> int:
    """Conservative upper-bound token estimate (~3 chars/token) for pre-flight gating."""
    if not text:
        return 1
    return max(1, (len(text) + 2) // 3)


def select_tier(
    prompt_tokens: int,
    desired_output_tokens: int = 1024,
    preferred_tier: str = "fast",
) -> str:
    """Pick the narrowest tier >= preferred_tier that fits prompt + desired output."""
    if preferred_tier not in TIERS:
        raise ValueError(f"unknown tier: {preferred_tier}")
    start = TIER_ORDER.index(preferred_tier)
    for tier_name in TIER_ORDER[start:]:
        spec = TIERS[tier_name]
        if prompt_tokens <= spec.max_prompt_tokens and desired_output_tokens <= spec.max_output_tokens:
            return tier_name
    return "full"


def model_fits_tier(model_id: str, tier: str, limits: Dict[str, Dict]) -> Tuple[bool, Optional[str]]:
    """Return (fits, reason_if_excluded) for a plain '<provider>/<model>' id."""
    spec = TIERS[tier]
    plain = model_id[len("omniroute/"):] if model_id.startswith("omniroute/") else model_id
    lim = limits.get(plain) or {}
    max_in = lim.get("max_input")
    max_out = lim.get("max_output")
    if isinstance(max_in, int) and max_in < spec.min_input_floor:
        return False, f"max_input {max_in} < {spec.min_input_floor}"
    if isinstance(max_out, int) and max_out < spec.min_output_floor:
        return False, f"max_output {max_out} < {spec.min_output_floor}"
    return True, None


def eligible_models_for_tier(
    tier: str,
    candidate_models: Sequence[str],
    limits: Dict[str, Dict],
    *,
    include_overflow: bool = True,
) -> List[str]:
    """Return ordered model IDs that fit `tier`, prioritizing tier specialists first."""
    spec = TIERS[tier]
    specialists: List[str] = []
    overflow: List[str] = []
    seen = set()

    for raw in candidate_models:
        if raw in seen:
            continue
        seen.add(raw)
        fits, _ = model_fits_tier(raw, tier, limits)
        if not fits:
            continue
        plain = raw[len("omniroute/"):] if raw.startswith("omniroute/") else raw
        if spec.preferred_prefixes and any(plain.startswith(p) for p in spec.preferred_prefixes):
            specialists.append(raw)
        elif include_overflow or not spec.preferred_prefixes:
            overflow.append(raw)

    return specialists + overflow


def escalation_chain(start_tier: str) -> Tuple[str, ...]:
    """Return tiers from start_tier upward to 'full'."""
    if start_tier not in TIERS:
        raise ValueError(f"unknown tier: {start_tier}")
    return TIER_ORDER[TIER_ORDER.index(start_tier):]


def clamp_max_tokens(tier: str, requested_output_tokens: Optional[int], model_id: str, limits: Dict[str, Dict]) -> int:
    """Clamp max_tokens so provider-specific output caps (e.g. Cohere 4096/8192) are never violated."""
    spec = TIERS[tier]
    cap = spec.max_output_tokens
    if requested_output_tokens is not None and requested_output_tokens > 0:
        cap = min(cap, requested_output_tokens)
    plain = model_id[len("omniroute/"):] if model_id.startswith("omniroute/") else model_id
    lim = limits.get(plain) or {}
    max_out = lim.get("max_output")
    if isinstance(max_out, int) and max_out > 0:
        cap = min(cap, max_out)
    return max(1, cap)
