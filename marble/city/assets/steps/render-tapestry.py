#!/usr/bin/env python3
"""Generate the Sunday Night Living Tapestry SVG Homelab Weather Map (Phase 15)."""
import html
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
FLEET_PATH = Path(__file__).resolve().parents[1] / "tailnet-fleet.json"


def render_svg(peers, stats=None, generated_at=None):
    stats = stats or {}
    ts = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    width = 860
    cols = 3
    rows = max(1, (len(peers) + cols - 1) // cols)
    height = 160 + rows * 110

    cards = []
    for idx, p in enumerate(peers):
        r, c = divmod(idx, cols)
        x = 30 + c * 270
        y = 120 + r * 105
        host = html.escape(str(p.get("host") or p.get("name", "unknown")))
        os_name = html.escape(str(p.get("os", "?")))
        role = html.escape(str(p.get("role", "")))
        status = str(p.get("status", "ok")).lower()
        fill = "#123524" if status == "ok" else ("#4a3208" if status == "warn" else "#4a1219")
        stroke = "#34d399" if status == "ok" else ("#fbbf24" if status == "warn" else "#f87171")
        icon = "☀️" if status == "ok" else ("⛅" if status == "warn" else "⛈️")
        cards.append(
            f'<g transform="translate({x},{y})">'
            f'<rect width="248" height="86" rx="12" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
            f'<text x="16" y="30" fill="#f8fafc" font-family="monospace" font-size="16" font-weight="bold">{icon} {host}</text>'
            f'<text x="16" y="52" fill="#cbd5e1" font-family="sans-serif" font-size="12">{os_name} · {role}</text>'
            f'<text x="16" y="72" fill="{stroke}" font-family="monospace" font-size="11">status: {html.escape(status)}</text>'
            f'</g>'
        )

    passes = int(stats.get("passes", 0))
    fixes = int(stats.get("fixes", 0))
    drills = int(stats.get("drills", 0))
    subtitle = f"Generated {html.escape(ts)}  |  Passes: {passes}  ·  Fixes: {fixes}  ·  Drills: {drills}"

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<rect width="{width}" height="{height}" fill="#0f172a"/>'
        f'<text x="30" y="48" fill="#f8fafc" font-family="sans-serif" font-size="26" font-weight="bold">Marble Living Tapestry — Homelab Weather Map</text>'
        f'<text x="30" y="78" fill="#94a3b8" font-family="monospace" font-size="13">{subtitle}</text>'
        + "".join(cards)
        + "</svg>\n"
    )


if __name__ == "__main__":
    data = json.loads(FLEET_PATH.read_text())
    print(render_svg(data.get("peers") or []))
