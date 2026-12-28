"""Shared offline inputs to fleet-map and the hourly shepherd. Never run an observer."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from marble_core.domain.fleet_stewardship import exclusions, reconcile

INVENTORY = Path(__file__).with_name("tailnet-fleet.json")


def read(path: Path) -> dict:
    # files.read_json moves bad files aside. These records belong to other writers.
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def snapshot(state: Path, passes: Path, fleet: dict, now: datetime) -> dict:
    peers = state / "dominion-peers.json"
    at = mtime(peers)
    latest = max(passes.glob("*/freshness/freshness.json"), key=mtime, default=None)
    return reconcile(read(INVENTORY), read(peers), datetime.fromtimestamp(at, timezone.utc) if at else None,
                     fleet, read(latest) if latest else {}, now)


def scorecard_input(card: str, state: Path) -> str:
    """The historical card can still name retired peers. Leave its records alone."""
    omitted = exclusions(read(INVENTORY), read(state / "dominion-peers.json"))
    if not omitted:
        return card
    lines = []
    for line in card.splitlines():
        if line.lstrip().startswith(("Atuin (", "2. topgrade:")) and any(
                re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", line.lower()) for name in omitted):
            title = "Atuin" if line.lstrip().startswith("Atuin") else "2. topgrade"
            line = f"{title}: historical rollup includes excluded hosts; see fleet above."
        lines.append(line)
    return "\n".join(lines)


def label(value: object) -> str:
    return re.sub(r"[^a-zA-Z0-9_./:+@-]", "_", str(value or "unknown"))[:64]


def summary(view: dict) -> str:
    """Keep overdue work ahead of the long tail. Full detail stays in fleet-map.json."""
    groups = {}
    for name, row in view["resources"].items():
        if not name.startswith("fly-tuwunel/"):
            groups.setdefault(row["coverage"], []).append(label(name))
    work = view["maintenance"]
    late = [w for w in work if "overdue" in w["status"]]
    holds = sum("hold" in w for w in work)
    counts = f"{len(work)} known, {len(late)} overdue, {holds} holds; rest unknown" if work else "unknown"
    lines = [f"- Fleet {view['inventory']}; health unknown. Fly.io Matrix (Tuwunel, machine, volume, DNS, cert): unknown.",
             f"- Maintenance: {counts}. Freshness: {label(view['freshness_at'])}."]
    if any("peer relay" in str(row["role"]) for row in view["resources"].values()):
        lines.append("- Oracle peer relay: path unknown; reachability isn't relay proof.")
    if view["undeclared_count"]:
        lines.append(f"- {view['undeclared_count']} undeclared patrol entries: inventory review only.")
    for item in (late or work)[:2]:
        due = item["assess_at"] if item["status"] == "assessment overdue" else item["due_at"]
        detail = f" by {label(due)}" if due else ""
        if any(item.get(k) for k in ("upstream", "available", "effective")):
            versions = "/".join(label(item.get(k))[:20] for k in ("upstream", "available", "effective"))
            detail += f"; upstream/available/effective {versions}"
        lines.append(f"- {label(item.get('resource'))}: {item['status']} {label(item.get('class'))}{detail}")
    for state in ("expected-sleep", "unreachable", "stale", "unknown", "reachable"):
        if state in groups:
            lines.append(f"- {state}: {' '.join(groups[state])}")
    return "\n".join(lines)
