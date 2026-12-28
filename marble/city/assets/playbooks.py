"""Read-only triage for the maintenance pass. No procedure here grants authority.

These are candidates, not a ledger of successful recoveries. Context has negative
history and current observations, not independent consumer outcomes. Neither
classify's check command nor a passed plan can promote a candidate.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tombstones import attempts_of

MAX_EXAMPLES = 3
MAX_EVIDENCE_BYTES = 2_000_000
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]{0,127}")


def candidates(context: dict, units: dict) -> list[dict]:
    """Match only observed situations. Keep the full baselines in context.json."""
    result = []
    claims = context["claims"]
    busy = {unit.rsplit(".", 1)[0] for unit in claims["units"]}
    claimed_files = set(claims["files"])
    reverted = set()
    repeats = []
    for index, row in enumerate(context["tombstones"]):
        names = row.get("units")
        if isinstance(names, list):
            reverted.update(u for u in names if isinstance(u, str))
        if attempts_of(row) >= 2:
            repeats.append(index)
    if repeats:
        result.append({
            "id": "repeated-revert", "tombstone_indexes": repeats[-MAX_EXAMPLES:],
            "when": "Same approach reverted at least twice; see indexed tombstones for evidence.",
            "action": "Stop retrying. Compare failure and revert with changed inputs before proposing prevention.",
            "stop": "No renamed retry; a different approach still needs all normal checks.",
            "consumer_evidence": "Independently replay the affected activity under the original failure conditions.",
        })

    failed = []
    for unit in sorted(set(context["failed_units"])):
        if not NAME.fullmatch(unit):
            continue
        facts = units.get(unit)
        stop = None
        if not facts or not unit.endswith(".service"):
            stop = "not a mapped service"
        elif unit.removesuffix(".service") in busy or claimed_files.intersection(facts.get("files", [])):
            stop = "claimed"
        elif facts.get("timer") or facts.get("type") == "oneshot":
            stop = "scheduled or oneshot"
        elif unit in reverted:
            stop = "review prior revert"
        failed.append({"unit": unit, "stop_reason": stop})
        if len(failed) == MAX_EXAMPLES:
            break
    if failed:
        result.append({
            "id": "failed-service", "matches": failed,
            "when": "Still failed, mapped, unclaimed, safe to interrupt and recover; all required guards available.",
            "action": "Check cause and active use first. At most one restart proposal through normal deploy.",
            "stop": "Any stop_reason, uncertain prerequisites, failed check or recurrence: investigate, never loop.",
            "consumer_evidence": "Independent client gets expected response and data (Joshu: reply and workspace access).",
        })

    sick = sorted({name for name in context["unhealthy_containers"] if NAME.fullmatch(name)})
    if sick:
        result.append({
            "id": "unhealthy-container", "containers": sick[:MAX_EXAMPLES],
            "when": "Podman reports unhealthy; consumer impact is unknown.",
            "action": "Compare the probe, dependencies and last change with a safe client observation once.",
            "stop": "No inferred unit or automatic restart. If signals conflict or are missing, investigate.",
            "consumer_evidence": "Check the actual client transaction on the affected route, not container status.",
        })
    return result


def _read(path: Path) -> dict:
    """Optional evidence must never change the native check's verdict."""
    try:
        with path.open("rb") as stream:
            payload = stream.read(MAX_EVIDENCE_BYTES + 1)
        if len(payload) > MAX_EVIDENCE_BYTES:
            return {}
        data = json.loads(payload)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def plan_evidence(pass_dir: Path, changes: list[dict]) -> list[dict]:
    """Index observations alongside checked proposals, never in the fan-out.

    A link says only that the proposal names the same unit. Don't copy model
    fields, free text, commands or release notes into a reusable procedure.
    """
    restarts = [change for change in changes if change["class"] == "restart"]
    if not restarts:
        return []
    context = _read(pass_dir / "context.json")
    cards = context.get("playbook_candidates")
    failed = {}
    if not isinstance(cards, list):
        return []
    for card in cards:
        if not isinstance(card, dict) or card.get("id") != "failed-service":
            continue
        matches = card.get("matches")
        if isinstance(matches, list):
            for i, match in enumerate(matches[:MAX_EXAMPLES]):
                if (isinstance(match, dict) and match.get("stop_reason", "missing") is None
                        and isinstance(match.get("unit"), str) and NAME.fullmatch(match["unit"])):
                    failed[match["unit"]] = i
    evidence = []
    for change in restarts:
        for unit in change["units"].split(","):
            if unit in failed:
                index = failed.pop(unit)  # repeated proposals aren't independent examples
                evidence.append({"id": "failed-service", "change_id": change["change_id"],
                                 "unit": unit, "match_index": index, "consumer_outcome": "unknown"})
                if len(evidence) == MAX_EXAMPLES:
                    return evidence
    return evidence


def _notes_available(path: Path) -> bool:
    """Reject missing, empty and placeholder files. Not proof for any given release."""
    try:
        with path.open("rb") as stream:
            return stream.read(256).lstrip().startswith(b"## ")
    except OSError:
        return False


def release_evidence(pass_dir: Path, changes: list[dict]) -> list[dict]:
    """Point hold reviewers at this pass's floating lookup, not a model's claim.

    A source and a reported feed hit still don't establish coverage or a break.
    Other sources (e.g. exact tags) require separate review in freshness.json.
    """
    targets = {}
    for change in changes:
        if change["class"] == "hold":
            for unit in change["units"].split(","):
                if NAME.fullmatch(unit) and len(targets) < MAX_EXAMPLES:
                    targets.setdefault(unit, change["change_id"])
    if not targets:
        return []
    directory = pass_dir / "freshness"
    fresh = _read(directory / "freshness.json")
    rows = fresh.get("floating")
    if not isinstance(rows, list) or fresh.get("pass") != pass_dir.name:
        rows = []
    notes = _notes_available(directory / "release-notes.md")
    evidence = []
    for unit, change_id in targets.items():
        indexes = [i for i, row in enumerate(rows) if isinstance(row, dict) and row.get("unit") == unit]
        entry = {"unit": unit, "change_id": change_id, "break_evidence": "unknown"}
        if len(indexes) == 1:
            index = indexes[0]
            row = rows[index]
            entry["floating_index"] = index
            missing = [key for key in ("source", "running", "candidate")
                       if not isinstance(row.get(key), str) or row[key].strip().lower() in ("", "unknown")]
            if row.get("notes") not in ("ok", "changelog") or not notes:
                missing.append("notes")
            entry["review"] = "missing " + ", ".join(missing) if missing else "inspect upstream notes"
        else:
            entry["review"] = "no unique floating lookup; check other sources"
        evidence.append(entry)
    return evidence
