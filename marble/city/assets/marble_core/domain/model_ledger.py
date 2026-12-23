"""Pure rules of Marble's model quota ledger and free-model order.

The pass's pick (steps/pick-model.py), the stall order (stall-watch.py) and the
fault sweep (fault-intake.py) share one ledger of quota blocks and one order of
free candidates; assets/model_ledger.py does their I/O and these functions
decide (architecture review candidate 12). Zero I/O: enforced by
test_hex_boundaries.py.
"""
import json
import re
from datetime import datetime, timedelta, timezone

from .text import clip

# The OpenCode provider that reaches every listed provider (bead
# home-manager-832c.10.23). A provider with no model list (Zen) is OpenCode's
# own and needs no key; every other provider is a gateway route.
GATEWAY = "omniroute"
QUOTA_META_KEY = "marble.model_quota"
QUOTA_TTL_SECONDS = 24 * 60 * 60
# A long quota retry as a running session's pane shows it. The provider names
# hours, so a short rate limit (seconds) still belongs to the stall order's nudge.
QUOTA_RETRY = re.compile(
    r"free usage (?:limit reached|exceeded)"
    r"|\binsufficient_quota\b|\bexceeded your current quota\b"
    r"|\bretry(?:ing)? in (?:an? )?\d+\s*(?:h|hrs?|hours?)\b", re.I)


def utc_stamp(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def ref_of(model):
    """The plain `<provider>/<model>` id of an OpenCode model id.

    A gateway route (`omniroute/groq/openai/gpt-oss-120b`) names the provider
    behind the gateway; its plain id is the providers.json entry. The combo
    (`omniroute/marble-free`) and Zen ids are their own plain ids.
    """
    head, _, rest = model.partition("/")
    return rest if head == GATEWAY and "/" in rest else model


def opencode_provider(provider, providers):
    """The OpenCode provider a providers.json row is called through."""
    listing = next((p[3] for p in providers if p[0] == provider), None)
    return provider if provider == GATEWAY or listing is None else GATEWAY


def route(provider, ref, providers):
    """The OpenCode model id for one allowlist ref of a provider."""
    via = opencode_provider(provider, providers)
    return ref if via == provider else f"{via}/{ref}"


def quota_key(provider, model):
    """One key per provider/model, the plain id (a gateway route's is its upstream's)."""
    ref = ref_of(model)
    if ref != model:
        return ref
    return model if model.startswith(provider + "/") else f"{provider}/{model}"


def quota_parts(detail):
    """Recover the error name and clipped text from probe's detail line."""
    head, _, text = detail.partition(":")
    match = re.search(r"[A-Za-z_][A-Za-z0-9_]*", head)
    return (match.group(0) if match else "unknown", clip(text or detail, 160))


def quota_entry(detail, sid, pass_id, now):
    """The day-long block a long limit seen in pass_id (a workflow root) earns."""
    error_class, error_text = quota_parts(detail)
    return {
        "until": utc_stamp(now + timedelta(seconds=QUOTA_TTL_SECONDS)),
        "error_class": error_class,
        "error_text": error_text,
        "source_session": sid if isinstance(sid, str) and sid.strip() else None,
        "pass": pass_id,
    }


def merge_quotas(beads, now):
    """Merge unexpired blocks from workflow beads' metadata; the newest one wins."""
    best = {}
    for bead in beads:
        raw = (bead.get("metadata") or {}).get(QUOTA_META_KEY)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            entries = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entries, dict):
            continue
        for key, item in entries.items():
            if not isinstance(key, str) or not isinstance(item, dict):
                continue
            until = parse_stamp(item.get("until"))
            if until is None or until <= now:
                continue
            rank = (until, str(bead.get("created_at") or ""))
            if key in best and rank <= best[key][0]:
                continue
            source = item.get("source_session")
            best[key] = (rank, {
                "until": utc_stamp(until),
                "error_class": str(item.get("error_class") or "unknown"),
                "error_text": clip(item.get("error_text") or "", 160),
                "source_session": source if isinstance(source, str) and source.strip() else None,
                "pass": str(item.get("pass") or ""),
            })
    return {key: value for key, (_, value) in best.items()}


def blocked_providers(quotas, providers):
    """Providers whose one free limit covers every model they list.

    One quota block on such a provider blocks the rest of its ids too, so both
    the pick and the stall order skip it (issue #211).
    """
    return {p for p, _, shared, _ in providers
            if shared and any(k.startswith(p + "/") for k in quotas)}


def bench_order(order, scores, preferred=None, outcomes=None):
    """Demote models that failed real-task JSON compliance or repeatedly reverted."""
    if not scores and not outcomes:
        return list(order)

    def sort_key(item):
        idx, mid = item
        out = (outcomes or {}).get(mid)
        # Model Darwinism: demote models with >=2 live runs and a negative rolling score.
        darwin_penalty = 1 if (out and out.get("runs", 0) >= 2 and out.get("score", 0.0) < 0.0) else 0
        rec = (scores or {}).get(mid)
        if rec is None:
            return (darwin_penalty, 1, 0.0, idx)
        if rec["json_ok"]:
            is_pref = 0 if (preferred and mid == preferred) else 1
            return (darwin_penalty, 0, is_pref, rec["latency_s"], idx)
        return (darwin_penalty, 2, rec["latency_s"], idx)

    return [mid for _, mid in sorted(enumerate(order), key=sort_key)]


def quota_retry_line(text):
    """The first line of a session's pane that names a long quota retry, or None."""
    for line in str(text or "").splitlines():
        if QUOTA_RETRY.search(line):
            return " ".join(line.split())[:200]
    return None
