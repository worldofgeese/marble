---
status: accepted
---

# Tiered Free-Model Inference Routing

Six free-tier models already on Marble's OmniRoute allowlist (Groq `gpt-oss-120b` and `qwen3.8-27b`, Cohere `command-a-03-2025` and `command-r-plus-08-2024`, Cloudflare Workers AI `llama-3.3-70b-instruct-fp8-fast` and `qwen2.5-coder-32b-instruct`) were skipped by the full-pass **Model probe** (ADR-0003) because of provider-specific ceilings: Groq caps requests at 7–8k tokens/min, Cohere caps output at 4–8k tokens (while OpenCode defaults to `max_tokens: 32000`), and Cloudflare Workers AI caps input at 24–32k tokens. Rather than leaving them idle or weakening the full-pass qualification bar, we introduced three **Inference tiers** (`fast`, `medium`, `full`) with explicit per-tier `max_tokens` clamping and automatic upward escalation.

## Considered Options

- **Lower the full-pass Model probe bar**: would route 60k-token agentic coding passes into Groq/Cohere/Cloudflare and fail mid-pass on context or output caps.
- **Keep restricted models unused**: wastes sub-second Groq inference and generous Cohere/Cloudflare quotas while burning scarce full-context free quota on trivial prompts.
- **3-tier routing with clamping and escalation (chosen)**:
  - `fast` (≤4k input, ≤1.5k output → Groq): Telegram inbound intent classification and OpenCode's **Small model** (`/srv/marble/small-model`).
  - `medium` (≤20k input, ≤4k output → Cohere + Cloudflare Workers AI): large release-note digests (`freshness/release-notes-digest.md`), structured extraction, and report summarization.
  - `full` (unrestricted → `marble-free` / primary model): full agentic coding, planning, and multi-file reviews.

## Consequences

- Prompts that exceed a tier's input budget or hit a transient provider error escalate automatically (`fast → medium → full`), so restricted models never break a workflow.
- `opencode.json` points `small_model` at `{file:/srv/marble/small-model}` (seeded by `city-apply.sh` and refreshed by `pick-model.py`), offloading OpenCode's short title/summary calls onto Groq while keeping main passes on the full-context **Free-only combo**.
- `OmniRouteInferenceAdapter` always sends explicit clamped `max_tokens` per tier, preventing Cohere 400 rejections from oversized default output requests.
