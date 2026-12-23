#!/usr/bin/env python3
"""Discover online personal Tailnet peers (Linux, NAS, Android; excludes m-02877 and retired hosts)."""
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
from marble_core.adapters.ssh_peer import AdbPeerAdapter, SshPeerAdapter
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import budget  # noqa: E402
# The probe goes without a host timeout: fleet machines run systems Marble
# does not control, some maybe without timeout(1) or bash.
PEER = SshPeerAdapter(connect_timeout=5, budget=budget)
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
        return AdbPeerAdapter().run(serial, 'getprop ro.product.model', timeout=8.0).ok
    return PEER.run(peer["host"], "echo ok", user=peer.get("user"), port=peer.get("port"),
                    timeout=10, host_timeout=False).ok


def fetch_tailscale_status(peer=None):
    """tailscale status --json here, else on loving-kypris; "{}" when neither answers."""
    try:
        out = subprocess.check_output(["tailscale", "status", "--json"], text=True, timeout=15)
        if out.strip().startswith("{"):
            return out
    except (subprocess.SubprocessError, OSError):
        pass
    res = (peer or PEER).run("host", "tailscale status --json", timeout=15)
    return res.stdout if res.ok and res.stdout.strip().startswith("{") else "{}"


STATE_FILE = Path("/srv/marble/state/dominion-peers.json")


def run_step(ts_status=None, ssh_probe=default_ssh_probe, state_file=STATE_FILE):
    ts_out = fetch_tailscale_status() if ts_status is None else ts_status
    data = discover_peers(ts_status=ts_out, ssh_probe=ssh_probe)
    try:
        Path(state_file).parent.mkdir(parents=True, exist_ok=True)
        Path(state_file).write_text(json.dumps(data, indent=2) + "\n")
    except OSError:
        pass
    peers = data.get("peers") or []
    online = [p["host"] for p in peers if p.get("online")]
    reachable = [p["host"] for p in peers if p.get("reachable")]
    summary = (
        f"Discovered {len(peers)} personal peers ({len(online)} online, "
        f"{len(reachable)} reachable: {', '.join(reachable) or 'none'})."
    )
    return {
        "outcome": "pass",
        "summary": summary,
        "metadata": {
            "marble.dominion_online": str(len(online)),
            "marble.dominion_reachable": ",".join(reachable),
        },
        "root_metadata": {},
    }


if __name__ == "__main__":
    print(json.dumps(run_step()))
