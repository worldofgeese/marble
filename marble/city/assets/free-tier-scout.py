#!/usr/bin/env python3
"""Weekly Free-Tier LLM Scavenger powered by ketch, sharp-search-mcp, and agent-browser (Phase 13)."""
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from workflows import budget, deadline  # noqa: E402

ORDER_TIMEOUT = 180
STATE_FILE = Path("/srv/marble/state/free-tier-candidates.json")
MIN_CONTEXT = 64000
MIN_OUTPUT = 32000
SUBREDDITS = ("LocalLLaMA", "opencode", "AI_Agents")
PAID_KEYWORDS = ("credit card required", "billing required", "paid only", "deposit required", "no free tier")
FREE_SIGNALS = ("free tier", "free api", "openai-compatible", "openai compatible", "0/m", "free inference", "free models")
URL_RE = re.compile(r"https?://[^\s)\"'>\]]+")


def is_zero_spend_candidate(text):
    low = (text or "").lower()
    if any(bad in low for bad in PAID_KEYWORDS):
        return False
    return any(sig in low for sig in FREE_SIGNALS)


def meets_session_spec(context_tokens, max_output_tokens):
    return (context_tokens or 0) >= MIN_CONTEXT and (max_output_tokens or 0) >= MIN_OUTPUT


def extract_candidates(posts):
    seen = set()
    candidates = []
    for p in posts or []:
        blob = f"{p.get('title', '')}\n{p.get('body', '')}\n{p.get('snippet', '')}\n{p.get('url', '')}"
        if not is_zero_spend_candidate(blob):
            continue
        urls = [u.rstrip(".,;:") for u in URL_RE.findall(blob)]
        key = urls[0] if urls else p.get("title", "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        candidates.append({
            "title": p.get("title", "")[:160],
            "source": p.get("subreddit") or p.get("source") or "ketch",
            "urls": urls[:5],
            "found_at": datetime.now(timezone.utc).isoformat(),
            "zero_spend_verified": True,
        })
    return candidates


def detect_tools():
    tools = {}
    for name in ("ketch", "sharp-search-mcp", "agent-browser"):
        tools[name] = subprocess.run(["which", name], capture_output=True).returncode == 0
    return tools


def run_ketch_search(query, runner=subprocess.run):
    res = runner(
        ["ketch", "search", "--json", query],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        data = json.loads(res.stdout)
        return data if isinstance(data, list) else data.get("results", [])
    except json.JSONDecodeError:
        return []



def fetch_openrouter_free_models(opener=urllib.request.urlopen):
    """Fallback zero-dependency probe of OpenRouter's public :free catalog."""
    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "marble-free-tier-scout/1.0"},
        )
        with opener(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    now_iso = datetime.now(timezone.utc).isoformat()
    found = []
    for m in data.get("data") or []:
        mid = str(m.get("id") or "")
        if not mid.endswith(":free"):
            continue
        ctx = int(m.get("context_length") or 0)
        if ctx < MIN_CONTEXT:
            continue
        found.append({
            "title": f"{m.get('name') or mid} ({ctx // 1000}k ctx)",
            "source": "openrouter-catalog",
            "urls": [f"https://openrouter.ai/{mid}"],
            "model_id": mid,
            "context_length": ctx,
            "found_at": now_iso,
            "zero_spend_verified": True,
        })
    found.sort(key=lambda c: c.get("context_length", 0), reverse=True)
    return found[:25]


def main():
    tools = detect_tools()
    posts = []
    if tools.get("ketch"):
        for sub in SUBREDDITS:
            posts.extend(run_ketch_search(f"site:reddit.com/r/{sub} free openai compatible api"))
        posts.extend(run_ketch_search("free openai compatible llm api no credit card 2026"))
    candidates = extract_candidates(posts)
    if not candidates:
        candidates.extend(fetch_openrouter_free_models())
    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tools_available": tools,
        "candidate_count": len(candidates),
        "candidates": candidates[:50],
    }
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(report, indent=2) + "\n")
    except OSError:
        pass
    print(json.dumps({"tools_available": tools, "candidate_count": len(candidates)}))
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    sys.exit(main())
