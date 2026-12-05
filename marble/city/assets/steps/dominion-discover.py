#!/usr/bin/env python3
"""Discover online personal Tailnet peers (Linux, Windows, NAS, Android; excludes m-02877)."""
import json
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
FLEET_FILE = Path(__file__).resolve().parents[1] / "tailnet-fleet.json"


def load_fleet(path=FLEET_FILE):
    return json.loads(Path(path).read_text())


def parse_tailscale_status(raw_json):
    data = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    online = {}
    self_node = data.get("Self") or {}
    if self_node.get("HostName"):
        online[self_node["HostName"].lower()] = {
            "online": True, "os": self_node.get("OS", "linux"), "self": True,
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


def discover_peers(fleet=None, ts_status=None, ssh_probe=None):
    fleet = fleet or load_fleet()
    excluded = {h.lower() for h in (fleet.get("exclude_hosts") or [])}
    ts_map = parse_tailscale_status(ts_status) if ts_status is not None else {}

    results = []
    for peer in fleet.get("peers") or []:
        host = peer["host"]
        if host.lower() in excluded:
            continue
        ts_info = ts_map.get(host.lower(), {})
        is_online = ts_info.get("online", True) if ts_map else True
        entry = dict(peer, online=is_online, reachable=False)
        if is_online and ssh_probe is not None:
            entry["reachable"] = bool(ssh_probe(peer))
        elif is_online:
            entry["reachable"] = True
        results.append(entry)
    return {"peers": results, "excluded": sorted(excluded)}


def default_ssh_probe(peer):
    target = f"{peer['user']}@{peer['host']}" if peer.get("user") else peer["host"]
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if peer.get("port"):
        cmd += ["-p", str(peer["port"])]
    cmd += [target, "echo ok"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return res.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def fetch_tailscale_status():
    for cmd in (
        ["tailscale", "status", "--json"],
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "host", "tailscale status --json"],
    ):
        try:
            out = subprocess.check_output(cmd, text=True, timeout=15)
            if out.strip().startswith("{"):
                return out
        except (subprocess.SubprocessError, OSError):
            continue
    return "{}"


if __name__ == "__main__":
    ts_out = fetch_tailscale_status()
    print(json.dumps(discover_peers(ts_status=ts_out, ssh_probe=default_ssh_probe), indent=2))
