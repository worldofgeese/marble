"""Pure domain logic for Tailnet fleet discovery and peer classification.

Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations

import json


def parse_tailscale_status(raw_json: str | dict) -> dict[str, dict]:
    """Parse `tailscale status --json` into a lowercased hostname -> status map."""
    data = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    online: dict[str, dict] = {}
    self_node = data.get("Self") or {}
    if self_node.get("HostName"):
        online[self_node["HostName"].lower()] = {
            "online": True,
            "os": self_node.get("OS", "linux"),
            "self": True,
        }
    for peer in (data.get("Peer") or {}).values():
        name = (peer.get("HostName") or "").lower()
        if name:
            online[name] = {
                "online": bool(peer.get("Online")),
                "os": peer.get("OS", "linux"),
                "dns": peer.get("DNSName", ""),
            }
    return online


def filter_discoverable_peers(
    fleet: dict,
    ts_map: dict[str, dict] | None = None,
) -> tuple[list[dict], list[str]]:
    """Return (eligible_peers_with_online_flag, sorted_excluded_hosts)."""
    excluded = {
        (h if isinstance(h, str) else h.get("host", "")).lower()
        for h in (fleet.get("exclude_hosts") or [])
    }
    excluded.discard("")
    ts = ts_map or {}
    eligible: list[dict] = []
    for peer in fleet.get("peers") or []:
        host = peer["host"]
        if host.lower() in excluded:
            continue
        ts_info = ts.get(host.lower(), {})
        is_online = ts_info.get("online", True) if ts else True
        eligible.append(dict(peer, online=is_online))
    return eligible, sorted(excluded)
