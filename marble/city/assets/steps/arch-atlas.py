#!/usr/bin/env python3
"""Zero-Drift Living Architecture Atlas generator (Phase 14)."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402

sys.dont_write_bytecode = True
FLEET_PATH = Path(__file__).resolve().parents[1] / "tailnet-fleet.json"


def render_atlas(fleet_data=None, generated_at=None):
    data = fleet_data or json.loads(FLEET_PATH.read_text())
    ts = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    peers = data.get("peers") or []
    excluded = data.get("exclude_hosts") or data.get("excluded_peers") or data.get("excluded") or []

    lines = [
        "# Living Homelab Architecture Atlas",
        "",
        f"_Auto-generated from live fleet manifest by Marble on {ts}._",
        "",
        "## Tailnet Topology",
        "",
        "```mermaid",
        "graph TD",
        "  edge[Cloudflare Edge: marble-edge / kypris-deadman] -->|heartbeat & outage probe| loving_kypris",
    ]
    for p in peers:
        nid = (p.get("host") or p.get("name", "unknown")).replace("-", "_")
        label = f"{p.get('host', p.get('name', 'unknown'))} ({p.get('os', '?')} / {p.get('role', '?')})"
        lines.append(f"  {nid}[\"{label}\"]")
        if (p.get("host") or p.get("name", "unknown")) != "loving-kypris":
            lines.append(f"  loving_kypris -->|Tailscale SSH / patrol| {nid}")
    lines.append("```")
    lines.append("")
    lines.append("## Peer & Access Matrix")
    lines.append("")
    lines.append("| Host | OS | Role | SSH User | Port | Topgrade |")
    lines.append("|---|---|---|---|---|---|")
    for p in peers:
        lines.append(
            f"| `{p.get('host', p.get('name', 'unknown'))}` | {p.get('os', '')} | {p.get('role', '')} | `{p.get('user', p.get('ssh_user', ''))}` | {p.get('port', p.get('ssh_port', 22))} | {'yes' if p.get('topgrade') else 'no'} |"
        )
    if excluded:
        lines.append("")
        lines.append("## Explicitly Excluded Peers")
        for ex in excluded:
            if isinstance(ex, str):
                lines.append(f"- `{ex}`: excluded by fleet policy")
            else:
                lines.append(f"- `{ex.get('host', ex.get('name', 'unknown'))}` ({ex.get('os', '')}): {ex.get('reason', 'excluded')}")
    lines.append("")
    lines.append("## 15-Minute Rebuild Pointers")
    lines.append(f"- **loving-kypris**: `worldofgeese/den` + `{STATE_REPO.issues}` (`./host/host-pin.sh HEAD` + `city-apply.sh`)")
    lines.append("- **paphos**: Forgejo backups + `kypris/marble-jsonl-archive`")
    lines.append("- **mother**: Synology DSM compose stack at `/var/services/homes/taohansen/docker/docker-compose.yml`")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(render_atlas())
