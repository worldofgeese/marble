#!/usr/bin/env python3
"""Phase 3 release-notes-driven floating-tag update helpers (home-manager-832c.7.2 & 7.3).

- Pre-update decisions (.7.2): validate one decision per pending floating update
  (let-update, prepare, hold, migration) with reason and release-notes URL,
  map migration -> hold until Phase 4 migration is enabled, and render Report lines.
- Post-update verification (.7.3): save/diff pre-update image digest snapshots
  and podman-auto-update.service journal output, plan health.py fan-out, log
  auto-rollbacks, and route unhealthy units to classify remediation.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

VALID_DECISIONS = frozenset({"let-update", "prepare", "hold", "migration"})
ROLLBACK_RE = re.compile(r"(?i)rolled back\s+(?:unit\s+)?([\w@.-]+\.service)")
UPDATED_RE = re.compile(r"(?i)updated\s+(?:unit\s+)?([\w@.-]+\.service)")


def validate_updates(plan: dict, floating_items: list[dict]) -> list[str]:
    """Validate classify.json updates[] against freshness floating[] items (.7.2.1)."""
    expected_units = [str(item.get("unit") or "").strip() for item in (floating_items or []) if item.get("unit")]
    if not expected_units:
        return []
    updates = plan.get("updates")
    if not isinstance(updates, list):
        return [f"pre-update pass has {len(expected_units)} pending floating update(s) "
                f"({', '.join(expected_units)}) but classify.json has no updates[] list"]
    problems: list[str] = []
    seen: dict[str, dict] = {}
    for idx, entry in enumerate(updates, 1):
        if not isinstance(entry, dict):
            problems.append(f"updates[{idx}] must be an object")
            continue
        unit = str(entry.get("unit") or "").strip()
        if not unit:
            problems.append(f"updates[{idx}] is missing unit")
            continue
        if unit in seen:
            problems.append(f"duplicate update decision for {unit}")
            continue
        seen[unit] = entry
        action = str(entry.get("action") or "").strip()
        if action not in VALID_DECISIONS:
            problems.append(
                f"updates decision for {unit} has invalid action {action!r}; "
                f"expected one of {sorted(VALID_DECISIONS)}"
            )
        if not str(entry.get("reason") or "").strip():
            problems.append(f"updates decision for {unit} is missing a reason")
        notes = str(entry.get("notes_url") or "").strip()
        if not (notes.startswith("http://") or notes.startswith("https://")):
            problems.append(f"updates decision for {unit} needs a release-notes URL (notes_url)")
    for unit in expected_units:
        if unit not in seen:
            problems.append(f"missing pre-update decision in updates[] for floating unit {unit}")
    return problems


def resolve_decision(entry: dict, *, migration_enabled: bool = False) -> dict:
    """Resolve a pre-update decision into an executable routing action (.7.2.2)."""
    action = str(entry.get("action") or "").strip()
    unit = str(entry.get("unit") or "").strip()
    reason = str(entry.get("reason") or "").strip()
    notes_url = str(entry.get("notes_url") or "").strip()
    if action == "migration" and not migration_enabled:
        return {
            "unit": unit,
            "requested": "migration",
            "effective": "hold",
            "route": "hold",
            "reason": f"Migration held until marble-migration is active: {reason}",
            "notes_url": notes_url,
        }
    route_map = {
        "let-update": "auto-update",
        "prepare": "marble-change",
        "hold": "hold",
        "migration": "marble-migration",
    }
    return {
        "unit": unit,
        "requested": action,
        "effective": action,
        "route": route_map.get(action, "hold"),
        "reason": reason,
        "notes_url": notes_url,
    }


def format_updates_lines(pass_dir: Path) -> list[str]:
    """Format pre-update decisions from classify.json for Report (.7.2.3)."""
    classify_path = Path(pass_dir) / "classify.json"
    if not classify_path.exists():
        return []
    try:
        data = json.loads(classify_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    updates = data.get("updates")
    if not isinstance(updates, list) or not updates:
        return []
    lines = ["Pre-update decisions:"]
    for entry in updates:
        if not isinstance(entry, dict):
            continue
        unit = entry.get("unit", "?")
        action = entry.get("action", "?")
        reason = " ".join(str(entry.get("reason") or "").split())
        notes = str(entry.get("notes_url") or "").strip()
        suffix = f" ({notes})" if notes else ""
        lines.append(f"- {unit}: {action} — {reason}{suffix}")
    return lines if len(lines) > 1 else []


def save_digest_snapshot(containers: list[dict], path: Path) -> dict[str, dict]:
    """Persist unit -> {image, digest} snapshot before overnight auto-update (.7.3.1)."""
    snap: dict[str, dict] = {}
    for c in containers or []:
        labels = c.get("Labels") or {}
        unit = labels.get("PODMAN_SYSTEMD_UNIT") or c.get("unit")
        if not unit:
            continue
        snap[str(unit)] = {
            "image": str(c.get("Image") or c.get("image") or ""),
            "digest": str(c.get("ImageID") or c.get("digest") or ""),
        }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return snap


def diff_overnight_updates(prev_snapshot: dict[str, dict], cur_containers: list[dict],
                           journal_text: str = "") -> dict:
    """Identify units updated or auto-rolled-back overnight (.7.3.1)."""
    cur: dict[str, dict] = {}
    for c in cur_containers or []:
        labels = c.get("Labels") or {}
        unit = labels.get("PODMAN_SYSTEMD_UNIT") or c.get("unit")
        if unit:
            cur[str(unit)] = {
                "image": str(c.get("Image") or c.get("image") or ""),
                "digest": str(c.get("ImageID") or c.get("digest") or ""),
            }
    updated: dict[str, dict] = {}
    for unit, info in cur.items():
        old = prev_snapshot.get(unit)
        if old and old.get("digest") and info.get("digest") and old["digest"] != info["digest"]:
            updated[unit] = {
                "unit": unit,
                "image": info["image"],
                "previous_digest": old["digest"],
                "current_digest": info["digest"],
            }
    for m in UPDATED_RE.finditer(journal_text or ""):
        u = m.group(1)
        if u not in updated:
            updated[u] = {
                "unit": u,
                "image": cur.get(u, {}).get("image", ""),
                "previous_digest": prev_snapshot.get(u, {}).get("digest", ""),
                "current_digest": cur.get(u, {}).get("digest", ""),
            }
    rolled_back = sorted({m.group(1) for m in ROLLBACK_RE.finditer(journal_text or "")})
    return {
        "updated": [updated[u] for u in sorted(updated)],
        "auto_rolled_back": rolled_back,
    }


def build_post_update_plan(diff_result: dict, health_results: dict[str, dict]) -> dict:
    """Build post-update verification & remediation routing (.7.3.2 & .7.3.3)."""
    rolled_back = set(diff_result.get("auto_rolled_back") or [])
    healthy: list[str] = []
    recorded_rollbacks: list[str] = sorted(rolled_back)
    remediations: list[dict] = []
    for item in diff_result.get("updated") or []:
        unit = item["unit"]
        if unit in rolled_back:
            continue
        hr = health_results.get(unit) or {"ok": False, "error": "no health check result"}
        if hr.get("ok"):
            healthy.append(unit)
        else:
            remediations.append({
                "unit": unit,
                "previous_digest": item.get("previous_digest", ""),
                "error": str(hr.get("error") or "unhealthy after overnight update"),
                "suggested_actions": ["marble-change", "hold-and-pin-previous-digest"],
            })
    return {
        "healthy": sorted(healthy),
        "auto_rolled_back": recorded_rollbacks,
        "remediations": remediations,
    }
