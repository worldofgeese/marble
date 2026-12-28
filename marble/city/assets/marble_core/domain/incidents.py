"""Capability evidence. No clocks, I/O or decisions based on bead status.

Fault IDs name observations; a producer may explicitly correlate an incident.
Only a documented cause links histories across incidents. Replay the history
on diagnosis so evidence recorded before identification still counts.
"""
from datetime import datetime, timezone

JOSHU = "joshu-tincan"


def text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def earliest(now: datetime, *values: object) -> str:
    times = [now]
    for value in values:
        try:
            at = datetime.fromisoformat(text(value))
        except ValueError:
            continue
        if at.tzinfo is not None:
            times.append(at)
    return min(times).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def observe(book: dict, event: dict, fault: str, target: str, now: datetime) -> dict:
    body = event.get("payload") or {}
    unit = target.partition("/")[2]
    capability = text(body.get("capability"))
    if unit in ("joshu", "joshu-tincan-mcp") or capability.casefold() in ("joshu", JOSHU):
        capability = JOSHU
    record = book.setdefault(fault, {
        "fault": fault, "target": target, "capability": capability,
        "incident_id": text(body.get("incident_id")) or fault,
        "observations": [], "attempts": [], "reports": [],
    })
    if not any(e["seq"] == event["seq"] for e in record["observations"]):
        record["observations"].append(event)
    record["first_impact"] = earliest(now, record.get("first_impact"), body.get("first_impact"),
                                      event.get("ts"), event.get("timestamp"))
    remember_impact(book, record, now)
    return record


def remember_impact(book: dict, record: dict, now: datetime) -> None:
    group = [r for r in book.values() if r["incident_id"] == record["incident_id"]]
    first = earliest(now, *(r["first_impact"] for r in group))
    for related in group:
        related["first_impact"] = first


def consumer(capability: str, evidence: dict) -> str:
    """One fresh observation; never combine partial successes across attempts."""
    if capability.casefold() in ("", "unknown", "unclassified") or not text(evidence.get("source")):
        return "unknown"
    if evidence.get("level") not in ("consumer", "equivalent"):
        return "unknown"
    if evidence.get("outcome") == "impaired":
        return "impaired"
    if capability.casefold() in ("joshu", JOSHU):
        if evidence.get("workspace") is False:
            return "impaired"
        if not (text(evidence.get("request_id")) and evidence.get("reply_to") == evidence["request_id"]
                and evidence.get("responder") == "joshu" and evidence.get("workspace") is True):
            return "unknown"
    return "working" if evidence.get("outcome") == "working" else "unknown"


def report(book: dict, record: dict, evidence: dict, now: datetime) -> None:
    if not isinstance(evidence, dict) or not text(evidence.get("note")):
        raise ValueError("supply a JSON object with a note")
    capability = text(evidence.get("capability")) or record["capability"]
    if record["capability"] and capability != record["capability"]:
        raise ValueError("capability does not match the fault")
    cause = text(evidence.get("cause_id"))
    if cause:
        if not text(evidence.get("cause_evidence")) or record.get("cause_id", cause) != cause:
            raise ValueError("need evidence for the same confirmed cause")
        record["cause_id"] = cause
    record["capability"] = capability
    record["first_impact"] = earliest(now, record["first_impact"], evidence.get("first_impact"))
    remember_impact(book, record, now)
    record["reports"].append({
        "at": now.isoformat(timespec="microseconds"), "evidence": evidence,
        "seq": record["observations"][-1]["seq"], "cause_id": record.get("cause_id"),
        "consumer": consumer(capability, evidence),
    })


def problem_id(record: dict) -> str:
    if "cause_id" in record:
        return "cause:" + record["cause_id"]
    return "incident:" + record["incident_id"]


def history(book: dict, record: dict) -> list[dict]:
    return [r for r in book.values() if problem_id(r) == problem_id(record)]


def pending(record: dict) -> dict:
    """Routing and retries never reuse a previous verdict as fresh proof."""
    return {"fault": record["fault"], "incident_id": record["incident_id"],
            "first_impact": record["first_impact"], "capability": record["capability"],
            "problem_id": problem_id(record), "consumer": "unknown",
            "consumer_verified": False, "restored": False, "resolved": False}


def outcome(book: dict, record: dict) -> dict:
    """A recurrence needs a confirmed cause AND a new impairment after proof.

    Process failures alone do not prove impact. Keep older restoration as a
    historical fact, but require fresh proof for each outgoing success.
    """
    related = history(book, record)
    reports = [(r, item) for r in related for item in r["reports"]]
    impaired = set()
    episodes = 0
    resolved = False
    restored_observations = set()
    latest = record["reports"][-1] if record["reports"] else None
    if latest and latest["seq"] != record["observations"][-1]["seq"]:
        latest = None  # new observation, no fresh consumer evidence yet
    for r, item in sorted(reports, key=lambda pair: pair[1]["at"]):
        proof = item["evidence"]
        capability = r["capability"]
        observation = (r["fault"], item["seq"])
        if item["consumer"] == "impaired":
            if not impaired:
                episodes += 1
            impaired.add(capability)
            resolved = False
        elif item["consumer"] == "working":
            if capability in impaired:
                restored_observations.add(observation)
            impaired.discard(capability)
            if (not impaired and observation in restored_observations and item["cause_id"]
                    and text(proof.get("fix_evidence")) and text(proof.get("durability_evidence"))):
                resolved = True
        if proof.get("delivery") == "rollback":
            resolved = False
    result = latest["consumer"] if latest else "unknown"
    evidence = latest["evidence"] if latest else {}
    current = (record["fault"], record["observations"][-1]["seq"])
    return {**pending(record), "consumer": result, "consumer_verified": result == "working",
            "level": text(evidence.get("level")) or "unknown",
            "delivery": text(evidence.get("delivery")) or "unknown",
            "adoption": text(evidence.get("adoption")) or "unknown",
            "restored": result == "working" and current in restored_observations,
            "resolved": resolved and result == "working", "episodes": episodes,
            "recurrences": max(0, episodes - 1) if "cause_id" in record else 0}
