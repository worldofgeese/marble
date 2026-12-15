"""Generation-specific retry and verified rollout decisions."""
import re

TIERS = (1, 5, 10, 25)


def digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def generation(value):
    return isinstance(value, dict) and set(value) == {
        "device", "inode", "bytes", "mtime_ns", "ctime_ns", "sha256"} and all(
        type(value[k]) is int and value[k] >= 0
        for k in ("device", "inode", "bytes", "mtime_ns", "ctime_ns")) and digest(value["sha256"])


def request(state, path, fingerprint, policy, at):
    """Record a single retry intent without changing the prior outcome."""
    if not generation(fingerprint) or not digest(policy):
        raise ValueError("a complete source fingerprint and policy hash are required")
    previous = state["files"].get(path)
    if not previous or previous.get("status") not in ("error", "needs-attention", "size-mismatch"):
        raise ValueError("only a held or failed item can be retried")
    requests = state.setdefault("retry_requests", {})
    old = requests.get(path)
    if old and old["fingerprint"] == fingerprint and old["policy"] == policy:
        return False
    if old and old.get("status") in ("requested", "submitted"):
        raise ValueError("an earlier retry is unresolved")
    history = state.setdefault("retry_history", {}).setdefault(path, [])
    if any(r.get("fingerprint") == fingerprint and r.get("policy") == policy for r in history):
        return False
    if old:
        history.append(dict(old))
    requests[path] = {"fingerprint": fingerprint, "policy": policy, "at": at,
                      "previous": dict(previous), "status": "requested"}
    return True


def eligible(request, fingerprint, policy):
    return bool(request and request.get("status") == "requested"
                and generation(fingerprint) and request.get("fingerprint") == fingerprint
                and digest(policy) and request.get("policy") == policy)


def limit(state):
    tier = state.get("rollout", {}).get("tier", 1)
    if tier not in TIERS:
        raise ValueError("invalid rollout tier")
    return tier


def record_clean_batch(state, outcomes, device_verified=False):
    """Advance only on a complete, independently accepted batch."""
    tier = limit(state)
    if len(outcomes) != tier or not all(o == "verified" for o in outcomes):
        return False
    if tier == 1 and not device_verified:
        return False
    rollout = state.setdefault("rollout", {"tier": 1})
    rollout.setdefault("clean_tiers", []).append(tier)
    rollout["tier"] = TIERS[min(TIERS.index(tier) + 1, len(TIERS) - 1)]
    return True
