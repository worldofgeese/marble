#!/usr/bin/env python3
"""Generate the Sunday Night Living Tapestry SVG + PNG Homelab Weather Map (Phase 15)."""
import argparse
import html
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
FLEET_PATH = Path(__file__).resolve().parents[1] / "tailnet-fleet.json"
DEFAULT_SVG = Path("/srv/marble/state/homelab-weather-map.svg")
DEFAULT_PNG = Path("/srv/marble/state/homelab-weather-map.png")


def canvas_size(peer_count: int) -> tuple[int, int]:
    width = 860
    cols = 3
    rows = max(1, (peer_count + cols - 1) // cols)
    height = 160 + rows * 110
    return width, height


def render_svg(peers, stats=None, generated_at=None):
    stats = stats or {}
    ts = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    width, height = canvas_size(len(peers))
    cols = 3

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


def render_png(svg_path: Path, png_path: Path, width: int = 860, height: int = 490) -> bool:
    """Rasterize SVG to a crisp PNG via rsvg-convert, magick, or headless chromium."""
    svg_path = Path(svg_path).resolve()
    png_path = Path(png_path).resolve()
    png_path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("rsvg-convert"):
        r = subprocess.run(["rsvg-convert", "-z", "2", "-o", str(png_path), str(svg_path)], capture_output=True, timeout=30)
        if r.returncode == 0 and png_path.exists():
            return True
    if shutil.which("magick"):
        r = subprocess.run(["magick", "-density", "192", str(svg_path), str(png_path)], capture_output=True, timeout=30)
        if r.returncode == 0 and png_path.exists():
            return True
    chromium = shutil.which("chromium") or shutil.which("google-chrome")
    if chromium:
        r = subprocess.run(
            [
                chromium,
                "--headless",
                "--no-sandbox",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=2",
                f"--window-size={width},{height}",
                f"--screenshot={png_path}",
                svg_path.as_uri(),
            ],
            capture_output=True,
            timeout=45,
        )
        if r.returncode == 0 and png_path.exists() and png_path.stat().st_size > 0:
            return True
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render Marble Homelab Weather Map SVG and PNG.")
    ap.add_argument("--peers-json", type=Path, default=None, help="JSON file with peers list (or {peers: [...]})")
    ap.add_argument("--passes", type=int, default=0)
    ap.add_argument("--fixes", type=int, default=0)
    ap.add_argument("--drills", type=int, default=0)
    ap.add_argument("--write", action="store_true", help="Write SVG and PNG to default /srv/marble/state paths")
    ap.add_argument("--out-svg", type=Path, default=None)
    ap.add_argument("--out-png", type=Path, default=None)
    args = ap.parse_args(argv)

    if args.peers_json and args.peers_json.exists():
        raw = json.loads(args.peers_json.read_text())
        peers = raw if isinstance(raw, list) else (raw.get("peers") or [])
    else:
        data = json.loads(FLEET_PATH.read_text())
        peers = data.get("peers") or []

    svg = render_svg(peers, stats={"passes": args.passes, "fixes": args.fixes, "drills": args.drills})
    out_svg = args.out_svg or (DEFAULT_SVG if args.write else None)
    out_png = args.out_png or (DEFAULT_PNG if args.write else None)
    if out_svg:
        out_svg.parent.mkdir(parents=True, exist_ok=True)
        out_svg.write_text(svg, encoding="utf-8")
        w, h = canvas_size(len(peers))
        png_ok = render_png(out_svg, out_png, width=w, height=h) if out_png else False
        print(json.dumps({"svg": str(out_svg), "png": str(out_png) if png_ok else None, "peers": len(peers)}))
    else:
        print(svg, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
