"""Decide whether to commission work, not whether it has succeeded (ADR-0016)."""
import re
from datetime import datetime

# An observation is for one activity and scope only. No inference from a name,
# an open issue, a model's report or an arbitrary proposed shell command.
MEASURES = {
    "gateway-forwarding": ("socat-proxy.service", "host 127.0.0.1:18790/readyz returns ready=true"),
}


def age(stamp: object, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return -1


def sustained(first: dict, last: dict, now: datetime) -> bool:
    """Two independent failures after native recovery ran out, no intervening start."""
    return (all(isinstance(s, dict) and s.get("outcome") == "impaired" and s.get("exhausted") is True
                for s in (first, last)) and isinstance(first.get("epoch"), str) and bool(first["epoch"])
            and first["epoch"] == last.get("epoch") and 0 <= age(last.get("at"), now) <= 30
            and 60 <= age(first.get("at"), now) - age(last.get("at"), now) <= 3600)


def rows(data: dict, key: str, unit: str) -> list[dict]:
    items = data.get(key)
    return [r for r in items if isinstance(r, dict) and r.get("unit") == unit] if isinstance(items, list) else []


def prevention(reason: dict, unit: str, image: str, fresh: dict, now: datetime) -> bool:
    if not 0 <= age(fresh.get("at"), now) <= 3600:
        return False
    if reason["measure"] == "lift":
        held = rows(fresh, "holds", unit)
        return len(held) == 1 and held[0].get("condition") == "met"
    found = rows(fresh, "floating", unit)
    if len(found) != 1:
        return False
    row = found[0]
    quote = reason.get("quote")
    return (row.get("image") == image and bool(image) and row.get("notes") == "ok"
            and all(isinstance(row.get(k), str) and row[k].strip().lower() not in ("", "unknown")
                    for k in ("source", "candidate", "running"))
            and row["candidate"] != row["running"] and 0 <= age(row.get("checked"), now) <= 3600
            and isinstance(row.get("notes_urls"), list) and bool(row["notes_urls"])
            and isinstance(quote, str) and len(quote.strip()) >= 16
            and isinstance(row.get("breaking_lines"), list) and quote in row["breaking_lines"])


def coverage(change: dict, facts: dict, context: dict, now: datetime) -> dict:
    """An observed gap in monitoring, not evidence that the application is down."""
    unit = change["units"][0]
    name = unit.removesuffix(".service")
    gaps = context.get("adoption_gaps")
    if (change["class"] != "config" or facts.get("health_cmd") is not False
            or not isinstance(context.get("failed_units"), list)
            or not isinstance(context.get("unhealthy_containers"), list)
            or facts.get("section") != "Container" or not isinstance(gaps, list)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
            or not 0 <= age(context.get("fleet_at"), now) <= 3600
            or unit in context["failed_units"] or name in context["unhealthy_containers"]
            or change["check"] != f"podman healthcheck run {name}"):
        return {}
    hits = [g for g in gaps if isinstance(g, dict) and g.get("host") == "loving-kypris"
            and g.get("container") == name and g.get("gap") == "missing-healthcheck"]
    probe = hits[0].get("probe") if len(hits) == 1 else None
    if (not isinstance(probe, str) or not probe.strip() or len(probe.splitlines()) != 1
            or f"HealthCmd={probe}" not in change["plan"]):
        return {}
    return {"measure": "monitoring", "unit": unit, "baseline": context["fleet_at"],
            "probe": probe, "target": change["check"], "outcome": "unverified"}


def assess(change: dict, units: dict, first: dict, last: dict, fresh: dict,
           now: datetime, *, lifting: bool, context: dict) -> tuple[dict, str]:
    reason = change.get("justification")
    if not isinstance(reason, dict) or not all(
            isinstance(reason.get(k), str) and reason[k].strip().lower() not in ("", "unknown", "n/a", "none")
            for k in ("measure", "activity", "why_recovery_insufficient", "expected")):
        return {}, "supply the activity, recovery gap and measured improvement in justification"
    key = reason["measure"]
    targets = change["units"]
    if len(targets) != 1 or not isinstance(units.get(targets[0]), dict) or change["files"] != ["openclaw.quadlets"]:
        return {}, "no independent measure covers this exact scope"
    unit = targets[0]
    if key == "monitoring":
        proof = coverage(change, units[unit], context, now)
        return proof, "" if proof else "no matching fresh monitoring gap and checked probe"
    if change["class"] == "hold":
        if key != ("lift" if lifting else "break") or not prevention(
                reason, unit, units[unit].get("image"), fresh, now):
            return {}, "no matching release break or satisfied lift condition in this pass"
        return {"measure": key, "unit": unit, "baseline": fresh["at"], "outcome": "unverified"}, ""
    if (change["class"] not in ("config", "restart") or key not in MEASURES
            or MEASURES[key][0] != unit):
        return {}, "no registered consumer observation for this change and target"
    if not sustained(first.get(key), last.get(key), now):
        return {}, "no persistent impairment after exhausted recovery (working, unknown or interrupted evidence)"
    return {"measure": key, "unit": unit, "first": first[key], "last": last[key],
            "target": MEASURES[key][1], "outcome": "unverified"}, ""
