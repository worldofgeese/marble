"""Read-only reconciliation for #1326/#1327. A resource is not a consumer outcome."""
from __future__ import annotations

from datetime import datetime, timedelta


# Owner-declared resources, not discovery targets (capability inventory, a44ab1a).
# The provider's underlying infrastructure is outside the owner's responsibility.
MATRIX = ("application", "machine", "persistent-volume", "DNS", "certificate")
TARGET_DAYS = {"emergency-security": 1, "important-security": 3, "routine": 7,
               "major-migration": 30, "firmware": 14}


def rows(data: dict, key: str) -> list[dict]:
    values = data.get(key)
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def host(row: dict) -> str:
    name = row.get("host")
    return name.strip().lower() if isinstance(name, str) else ""


def timestamp(value: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else None


def maintenance(item: dict, now: datetime) -> dict:
    """Only date known pending work. Never start a clock from absence or a poll."""
    kind = str(item.get("class", "unknown"))
    since = timestamp(item.get("available_at"))
    due = timestamp(item.get("due_at"))
    assess = None
    if since and since <= now and kind in TARGET_DAYS:
        due = due or since + timedelta(days=TARGET_DAYS[kind])
        assessed = timestamp(item.get("assessed_at"))
        if kind in ("major-migration", "firmware") and not (assessed and since <= assessed <= now):
            assess = since + timedelta(days=7)
    if kind == "end-of-support" and (end := timestamp(item.get("support_end"))):
        due = end - timedelta(days=90)
    status = "pending" if due else "deadline unknown"
    if due and now > due:
        status = "overdue"
    elif assess and now > assess:
        status = "assessment overdue"
    fields = ("resource", "class", "upstream", "available", "effective", "hold", "lift",
              "reason", "pending_reboot", "review_at", "available_at", "support_end", "assessed_at")
    result = {key: item[key] for key in fields if key in item}
    result.update(status=status, due_at=due.isoformat() if due else None,
                  assess_at=assess.isoformat() if assess else None)
    return result


def pass_work(report: dict, now: datetime) -> list[dict]:
    """Use the existing freshness step's running labels, candidates and release history."""
    work = []
    observed = timestamp(report.get("at"))
    floating = rows(report, "floating")
    units = {str(row.get("unit")) for row in floating if row.get("unit")}
    for row in floating:
        work.append({"resource": row.get("unit"), "class": "image-update", "effective": row.get("running"),
                     "available": row.get("candidate"), "upstream": "unknown"})
    for row in rows(report, "pending_digests"):
        if str(row.get("Unit")) not in units:
            work.append({"resource": row.get("Unit") or row.get("ContainerName"), "class": "image-update"})
    for row in rows(report, "exact_tags") + rows(report, "marble_tools"):
        if not row.get("latest"):
            continue
        # A source pin is not a running version. The first skipped stable release,
        # not the latest one, is the earliest outstanding review opportunity.
        releases = [timestamp(r.get("published")) for r in rows(row, "skipped")]
        first = min((dt for dt in releases if dt and observed and dt <= observed <= now), default=None)
        work.append({"resource": row.get("tool") or row.get("image"),
                     "upstream": row["latest"] if row.get("tool") else "unknown",
                     "available": row["latest"] if row.get("image") else "unknown",
                     "effective": "unknown", "class": "release-review",
                     "due_at": (first + timedelta(days=7)).isoformat() if first else None})
    for row in rows(report, "holds"):
        work.append({"resource": row.get("unit"), "class": "hold", "hold": row.get("condition") or "unknown",
                     "lift": row.get("lift"), "reason": row.get("reason"),
                     "review_at": row.get("review_at")})
    return [maintenance(item, observed if observed and observed <= now else now) for item in work]


def exclusions(inventory: dict, patrol: dict) -> set[str]:
    names = set()
    for entries in (inventory.get("exclude_hosts"), patrol.get("excluded")):
        if isinstance(entries, list):
            names.update(host(entry if isinstance(entry, dict) else {"host": entry}) for entry in entries)
    return names - {""}


def reconcile(inventory: dict, patrol: dict, patrol_at: datetime | None, fleet: dict,
              report: dict, now: datetime) -> dict:
    """Join only declared names. Dominion may default online=True without evidence."""
    excluded = exclusions(inventory, patrol)
    declared = {host(p): p for p in rows(inventory, "peers") if host(p) and host(p) not in excluded}
    observed = {host(p): p for p in rows(patrol, "peers") if host(p) and host(p) not in excluded}
    topology = fleet.get("hosts") if isinstance(fleet.get("hosts"), dict) else {}
    resources = {}
    work = []
    # The existing map also declares the router, outside Dominion.
    if "router" not in excluded:
        declared.setdefault("router", {"role": "router"})
    for name, peer in declared.items():
        role = peer.get("role") or "unknown"
        relay = name == "oracle" or role == "oracle-peer-relay"
        portable = role in ("handheld", "laptop", "nix-on-droid") or peer.get("expected_sleep") is True
        always = relay or role in ("marble-home", "synology-dsm", "forgejo", "router")
        expectation = peer.get("availability") or ("expected-sleep" if portable else
                                                    "always-on" if always else "unknown")
        seen = observed.get(name, {})
        at = patrol_at if seen else None
        reach = seen.get("reachable")
        mapped = topology.get(name)
        mapped_at = timestamp(fleet.get("generated_at"))
        use_map = isinstance(mapped, dict) and mapped_at and (not at or mapped_at >= at)
        if use_map:
            at = mapped_at
            reach = mapped.get("reached" if name == "router" else "reachable")
        coverage = "unknown"
        if at and at <= now:
            # Six-hour map or daily patrol, with scheduling slack.
            if now - at > timedelta(hours=8 if use_map else 26):
                coverage = "stale"
            elif reach is True:
                coverage = "reachable"
            elif not use_map and seen.get("online") is False and expectation == "expected-sleep":
                coverage = "expected-sleep"
            elif reach is False or (not use_map and seen.get("online") is False):
                coverage = "unreachable"
        kind = "virtual-machine" if relay or role == "cloud-vm" else "physical" if (
            portable or peer.get("smart") or role == "router") else "host"
        resources[name] = {"kind": kind, "role": "Oracle Cloud VM / Tailscale peer relay" if relay else role,
                           "availability": expectation, "coverage": coverage,
                           "source": "fleet-map" if use_map else "dominion" if seen else "inventory",
                           "os": peer.get("os") or "unknown",
                           "observed_at": at.isoformat() if at else None, "health": "unknown",
                           "channel": "topgrade" if peer.get("topgrade") else "unknown",
                           "maintenance": "pending" if rows(seen, "maintenance") else "unknown",
                           "effective": seen.get("effective_version") or "unknown"}
        # Optional explicit pending facts in the stored observation; current
        # Dominion normally has no version/deadline, including on sleeping peers.
        for item in rows(seen, "maintenance"):
            work.append(maintenance({**item, "resource": name}, now))
    # No authorised Wi-Fi or ISP observer exists in these inputs. Never
    # infer either from host reachability or a successful update job.
    for name in ("home-wifi", "home-internet"):
        if name not in excluded:
            resources.setdefault(name, {"kind": "network", "role": name, "availability": "always-on",
                                        "coverage": "unknown", "health": "unknown", "observed_at": None,
                                        "maintenance": "unknown", "effective": "unknown", "channel": "unknown",
                                        "source": "owner inventory #1326"})
    for part in MATRIX:
        resources[f"fly-tuwunel/{part}"] = {
            "kind": "managed", "role": f"Fly.io Matrix {part}", "availability": "always-on",
            "coverage": "unknown", "maintenance": "unknown", "source": "owner inventory #1326",
            "health": "unknown", "observed_at": None, "effective": "unknown",
            "channel": "tuwunel-auto-update.sh" if part == "application" else "terraform/fly-tuwunel"}
    if "loving-kypris" in declared:
        # A dated report supports a finding as of that pass, not new claims
        # that an old update is still pending after a later deployment.
        updates = pass_work(report, now)
        if updates:
            resources["loving-kypris"]["maintenance"] = "see freshness report"
            work.extend(updates)
    return {"inventory": "declared" if rows(inventory, "peers") else "unknown",
            "resources": resources, "undeclared_count": len(observed.keys() - declared.keys()),
            "freshness_at": report.get("at"), "maintenance": work}
