#!/usr/bin/env python3
"""Discover online personal Tailnet peers (Linux, Windows, NAS, Android; excludes m-02877)."""
import json
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
_ASSETS_DIR = str(Path(__file__).resolve().parents[1])
if _ASSETS_DIR not in sys.path:
    sys.path.insert(0, _ASSETS_DIR)
from marble_core.domain.fleet import (
    filter_discoverable_peers,
    parse_tailscale_status,
)
from marble_core.adapters.ssh_peer import AdbPeerAdapter
FLEET_FILE = Path(__file__).resolve().parents[1] / "tailnet-fleet.json"


def load_fleet(path=FLEET_FILE):
    return json.loads(Path(path).read_text())


def discover_peers(fleet=None, ts_status=None, ssh_probe=None):
    fleet = fleet or load_fleet()
    ts_map = parse_tailscale_status(ts_status) if ts_status is not None else {}
    eligible, excluded = filter_discoverable_peers(fleet, ts_map)
    results = []
    for entry in eligible:
        entry = dict(entry, reachable=False)
        if entry["online"] and ssh_probe is not None:
            entry["reachable"] = bool(ssh_probe(entry))
        elif entry["online"]:
            entry["reachable"] = True
        results.append(entry)
    return {"peers": results, "excluded": excluded}


def default_ssh_probe(peer):
    if peer.get('transport') == 'adb' or peer.get('os') == 'android':
        serial = peer.get('adb_serial') or peer['host']
        return AdbPeerAdapter().run(serial, 'getprop ro.product.model', timeout_s=8.0).ok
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
