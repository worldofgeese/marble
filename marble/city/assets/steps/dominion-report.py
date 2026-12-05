#!/usr/bin/env python3
"""Summarize a Tailnet Dominion Patrol run and notify Telegram on notable events."""
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True

STATE_DIR = Path("/srv/marble/state")


def _load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def build_summary(state_dir=STATE_DIR):
    d = Path(state_dir)
    peers = (_load(d / "dominion-peers.json").get("peers") or [])
    whisper = _load(d / "dominion-whisper.json")
    topgrade = _load(d / "dominion-topgrade.json")
    profile = _load(d / "dominion-profile.json")

    reachable = [p["host"] for p in peers if p.get("reachable")]
    disk_w = whisper.get("disk_warnings") or []
    renewals = whisper.get("renewal_alerts") or []
    tg_results = topgrade.get("results") or []
    upgraded = [r["host"] for r in tg_results if r.get("status") == "upgraded"]
    failed = [r["host"] for r in tg_results if r.get("status") == "failed"]
    anomalies = profile.get("anomalies") or []

    lines = [
        f"Dominion patrol checked {len(reachable)} reachable peer(s): {', '.join(reachable) or 'none'}.",
    ]
    if upgraded:
        lines.append(f"Upgraded via topgrade: {', '.join(upgraded)}.")
    if failed:
        lines.append(f"Topgrade failures: {', '.join(failed)}.")
    if disk_w:
        lines.append("Disk warnings: " + ", ".join(f"{w['host']} {w['used_pct']}%" for w in disk_w) + ".")
    if renewals:
        lines.append("Domain renewals soon: " + ", ".join(f"{r['domain']} ({r['days_left']}d)" for r in renewals) + ".")
    if anomalies:
        lines.append("CPU anomalies: " + ", ".join(a.get("reason", a.get("process", "?")) for a in anomalies[:5]) + ".")
    notable = bool(upgraded or failed or disk_w or renewals or anomalies)
    return " ".join(lines), notable


def run_step(state_dir=STATE_DIR):
    text, notable = build_summary(state_dir=state_dir)
    sent = False
    if notable or os.environ.get("MARBLE_FORCE_REPORT") == "1":
        try:
            assets_dir = str(Path(__file__).resolve().parents[1])
            if assets_dir not in sys.path:
                sys.path.insert(0, assets_dir)
            import telegram_send  # type: ignore
            if hasattr(telegram_send, "send"):
                telegram_send.send(text)
                sent = True
        except Exception:
            pass
    return {
        "outcome": "pass",
        "summary": text,
        "metadata": {"marble.dominion_reported": "true" if sent else "false"},
        "root_metadata": {},
    }


if __name__ == "__main__":
    print(json.dumps(run_step()))
