#!/usr/bin/env python3
"""Continuous Capability Scorecard & Proof-of-Life auditor for Marble.

Checks four live signals:
  1. Order SLAs (`gc order list` + `gc order history`)
  2. Tiered OmniRoute inference ledger (`/srv/marble/state/tiered-usage.jsonl`)
  3. State artifact freshness (`/srv/marble/state/*.json`)
  4. 7-day OpenCode MCP & tool telemetry (`/home/marble/.local/share/opencode/opencode.db`)

Writes `/srv/marble/state/capability-scorecard.json` and optionally posts a
silent Telegram summary via `telegram-relay.py`.
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 90

CITY_DIR = Path(os.environ.get("GC_CITY") or "/srv/marble/city")
STATE_DIR = Path("/srv/marble/state")
LEDGER_PATH = STATE_DIR / "tiered-usage.jsonl"
SCORECARD_OUT = STATE_DIR / "capability-scorecard.json"
OPENCODE_DB = Path("/home/marble/.local/share/opencode/opencode.db")

_DUR_RE = re.compile(r"^(\d+)([smhd])$")
_KEY_ARTIFACTS = [
    ("dominion-peers.json", 36),
    ("dominion-whisper.json", 36),
    ("dominion-profile.json", 36),
    ("free-tier-candidates.json", 192),
    # fire-drill.json left with the paused drill (#1110)
    ("omniroute/verify.json", 168),
    ("db-backups/restore-proof.json", 48),
]


def parse_duration_seconds(spec: str):
    """Parse Gas City cooldown strings like '30s', '5m', '24h', '168h'."""
    m = _DUR_RE.match((spec or "").strip())
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2)
    return val * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def _parse_iso(ts: str):
    s = (ts or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _run_gc(*args, city_dir: Path = CITY_DIR):
    env = dict(os.environ)
    env["GC_CITY"] = str(city_dir)
    proc = subprocess.run(
        ["gc", *args],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def parse_order_list(text: str):
    """Parse `gc order list` tabular output into dicts."""
    orders = []
    lines = [l for l in (text or "").splitlines() if l.strip()]
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        name, otype, trigger = parts[0], parts[1], parts[2]
        # Interval/sched can be multi-token for cron ("0 4 * * 3")
        sched = " ".join(parts[3:-1]) if len(parts) >= 5 else parts[3]
        orders.append({"name": name, "type": otype, "trigger": trigger, "schedule": sched})
    return orders


def parse_order_last_ts(text: str):
    """Extract the most recent ISO timestamp from `gc order history <name> --limit 1`."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line or line.startswith("ORDER") or line.startswith("No order history"):
            continue
        parts = line.split()
        if parts:
            dt = _parse_iso(parts[-1])
            if dt is not None:
                return dt
    return None


def check_orders(orders, history_fn, now=None):
    """Evaluate every order against its expected cadence SLA."""
    now = now or datetime.now(timezone.utc)
    results = []
    stale = []
    never_run = []
    for o in orders:
        name = o["name"]
        trigger = o["trigger"]
        sched = o["schedule"]
        last_dt = history_fn(name)
        age_s = int((now - last_dt).total_seconds()) if last_dt else None
        status = "ok"
        if trigger == "cooldown":
            iv = parse_duration_seconds(sched)
            max_age = max(600, iv * 2) if iv else None
            if last_dt is None:
                status = "never_run"
                never_run.append(name)
            elif max_age is not None and age_s is not None and age_s > max_age:
                status = "stale"
                stale.append(name)
        elif trigger == "cron":
            if last_dt is None:
                status = "pending_first_tick"
                never_run.append(name)
            elif age_s is not None and age_s > 9 * 86400:
                status = "stale"
                stale.append(name)
        else:
            status = "event_or_manual" if last_dt is None else "ok"
        results.append({
            "name": name,
            "trigger": trigger,
            "schedule": sched,
            "last_run": last_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if last_dt else None,
            "age_s": age_s,
            "status": status,
        })
    return {
        "total": len(results),
        "stale": stale,
        "never_run": never_run,
        "orders": results,
    }


def summarize_tiered_usage(ledger_path: Path = LEDGER_PATH, window_days: int = 7, now=None):
    """Aggregate tiered OmniRoute calls from tiered-usage.jsonl."""
    now = now or datetime.now(timezone.utc)
    cutoff = now.timestamp() - window_days * 86400
    by_tier = {}
    by_model = {}
    latencies = []
    ok_count = 0
    err_count = 0
    if ledger_path.is_file():
        for raw in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            dt = _parse_iso(row.get("ts", ""))
            if dt is not None and dt.timestamp() < cutoff:
                continue
            tier = str(row.get("tier_used") or row.get("tier_requested") or "unknown")
            by_tier[tier] = by_tier.get(tier, 0) + 1
            if row.get("ok"):
                ok_count += 1
                m = str(row.get("model") or "unknown")
                by_model[m] = by_model.get(m, 0) + 1
                if isinstance(row.get("latency_ms"), (int, float)):
                    latencies.append(int(row["latency_ms"]))
            else:
                err_count += 1
    return {
        "window_days": window_days,
        "total_calls": ok_count + err_count,
        "ok": ok_count,
        "errors": err_count,
        "median_latency_ms": int(statistics.median(latencies)) if latencies else None,
        "by_tier": by_tier,
        "by_model": by_model,
    }


def check_artifacts(state_dir: Path = STATE_DIR, specs=_KEY_ARTIFACTS, now=None):
    """Check freshness of key state JSON artifacts."""
    now = now or datetime.now(timezone.utc)
    items = []
    stale = []
    for rel, max_hours in specs:
        p = state_dir / rel
        if not p.is_file():
            items.append({"path": rel, "exists": False, "age_hours": None, "max_hours": max_hours, "status": "missing"})
            stale.append(rel)
            continue
        age_h = round((now.timestamp() - p.stat().st_mtime) / 3600.0, 1)
        st = "ok" if age_h <= max_hours else "stale"
        if st != "ok":
            stale.append(rel)
        items.append({"path": rel, "exists": True, "age_hours": age_h, "max_hours": max_hours, "status": st})
    return {"stale_or_missing": stale, "artifacts": items}


def summarize_opencode_tools(db_path: Path = OPENCODE_DB, window_days: int = 7, now=None):
    """Read-only 7-day tool & MCP invocation summary from opencode.db."""
    now = now or datetime.now(timezone.utc)
    if not db_path.is_file():
        return {"available": False, "sessions": 0, "tools": {}, "mcp": {}}
    since_ms = int((now.timestamp() - window_days * 86400) * 1000)
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            sessions = con.execute(
                "SELECT count(*) FROM session WHERE time_created >= ?", (since_ms,)
            ).fetchone()[0]
            rows = con.execute(
                "SELECT json_extract(data, '$.tool'), count(*) FROM part "
                "WHERE time_created >= ? AND json_extract(data, '$.type') = 'tool' "
                "GROUP BY 1 ORDER BY 2 DESC",
                (since_ms,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return {"available": False, "error": str(exc), "sessions": 0, "tools": {}, "mcp": {}}

    tools = {str(k): int(v) for k, v in rows if k}
    mcp = {}
    for prefix in ("agent-tincan", "ketch", "sharp-search", "cloudflare"):
        mcp[prefix] = sum(v for k, v in tools.items() if k.startswith(prefix))
    return {"available": True, "window_days": window_days, "sessions": int(sessions), "tools": tools, "mcp": mcp}


def find_stalled_wisps(open_beads, max_age_minutes: int = 30, now=None):
    """Detect open order-run molecules/workflows older than max_age_minutes."""
    now = now or datetime.now(timezone.utc)
    stalled = []
    for b in open_beads or []:
        if b.get("status") != "open":
            continue
        labels = b.get("labels") or []
        order_labels = [l for l in labels if isinstance(l, str) and l.startswith("order-run:")]
        if not order_labels:
            continue
        dt = _parse_iso(b.get("created_at", ""))
        age_m = int((now - dt).total_seconds() // 60) if dt else None
        if age_m is not None and age_m >= max_age_minutes:
            stalled.append({
                "id": b.get("id"),
                "order": order_labels[0].split(":", 1)[1],
                "age_minutes": age_m,
                "type": b.get("issue_type"),
            })
    return stalled


def _list_open_beads(city_dir: Path = CITY_DIR):
    try:
        proc = subprocess.run(
            ["bd", "list", "--status", "open", "--json"],
            cwd=str(city_dir),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            return data if isinstance(data, list) else []
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return []


def format_report(scorecard: dict) -> str:
    """Format a compact, scannable Telegram/CLI summary."""
    o = scorecard["orders"]
    t = scorecard["tiered_usage"]
    a = scorecard["artifacts"]
    m = scorecard["opencode"]

    lines = [f"Marble Capability Scorecard ({scorecard['generated_at'][:16]}Z)"]
    stalled = scorecard.get("stalled_wisps") or []
    parts = []
    if o["stale"]:
        parts.append(f"STALE: {', '.join(o['stale'])}")
    if stalled:
        parts.append("STALLED: " + ", ".join(f"{w['order']}({w['id']},{w['age_minutes']}m)" for w in stalled))
    order_status = "all SLAs met" if not parts else " | ".join(parts)
    lines.append(f"• Orders ({o['total']}): {order_status}" + (f" | pending: {', '.join(o['never_run'])}" if o["never_run"] else ""))

    if t["total_calls"]:
        tiers = ", ".join(f"{k}={v}" for k, v in sorted(t["by_tier"].items()))
        lat = f" median={t['median_latency_ms']}ms" if t["median_latency_ms"] is not None else ""
        lines.append(f"• Tiered LLM ({t['window_days']}d): {t['ok']}/{t['total_calls']} ok ({tiers}){lat}")
    else:
        lines.append(f"• Tiered LLM ({t['window_days']}d): 0 calls recorded yet")

    art_status = "all fresh" if not a["stale_or_missing"] else f"stale/missing: {', '.join(a['stale_or_missing'])}"
    lines.append(f"• State artifacts: {art_status}")

    if m.get("available"):
        mcp_str = ", ".join(f"{k}={v}" for k, v in m["mcp"].items())
        lines.append(f"• OpenCode ({m['window_days']}d): {m['sessions']} sessions | MCP: {mcp_str}")
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    try:
        relay_path = Path(__file__).resolve().parent / "telegram-relay.py"
        token_path = Path("/run/secrets/factory_telegram_bot_token")
        if not (relay_path.is_file() and token_path.is_file()):
            return False
        spec = importlib.util.spec_from_file_location("telegram_relay", relay_path)
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        token = token_path.read_text().strip()
        if token and hasattr(relay, "send"):
            relay.send(token, text, silent=True)
            return True
    except Exception as e:  # noqa: BLE001 - the scorecard is written either way
        print(f"capability-scorecard: Telegram note not sent: {type(e).__name__}: {str(e)[:200]}",
              file=sys.stderr)
    return False



def check_dag(city_dir: Path = CITY_DIR):
    """Detect orphan formulas not referenced by any order or asset script."""
    formulas_dir = city_dir / "formulas"
    orders_dir = city_dir / "orders"
    assets_dir = city_dir / "assets"
    if not formulas_dir.is_dir():
        return {"formula_count": 0, "orphan_formulas": []}
    corpus_parts = []
    for d in (orders_dir, assets_dir):
        if d.is_dir():
            for p in d.rglob("*"):
                if p.is_file() and p.suffix in (".toml", ".py", ".sh"):
                    try:
                        corpus_parts.append(p.read_text(errors="ignore"))
                    except OSError:
                        pass
    corpus = "\n".join(corpus_parts)
    formulas = sorted(p.stem for p in formulas_dir.glob("*.toml"))
    orphans = [name for name in formulas if name not in corpus]
    return {"formula_count": len(formulas), "orphan_formulas": orphans}


def build_scorecard(window_days: int = 7, city_dir: Path = CITY_DIR, state_dir: Path = STATE_DIR, opencode_db: Path = OPENCODE_DB):
    now = datetime.now(timezone.utc)
    rc, out, _ = _run_gc("order", "list", city_dir=city_dir)
    orders = parse_order_list(out) if rc == 0 else []

    def _hist(name):
        hrc, hout, _ = _run_gc("order", "history", name, "--limit", "1", city_dir=city_dir)
        return parse_order_last_ts(hout) if hrc == 0 else None

    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "orders": check_orders(orders, _hist, now=now),
        "stalled_wisps": find_stalled_wisps(_list_open_beads(city_dir=city_dir), now=now),
        "tiered_usage": summarize_tiered_usage(state_dir / "tiered-usage.jsonl", window_days=window_days, now=now),
        "artifacts": check_artifacts(state_dir=state_dir, now=now),
        "opencode": summarize_opencode_tools(db_path=opencode_db, window_days=window_days, now=now),
        "dag": check_dag(city_dir=city_dir),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Marble Capability Scorecard")
    ap.add_argument("--window-days", type=int, default=7)
    ap.add_argument("--no-notify", action="store_true", help="Skip silent Telegram digest")
    ap.add_argument("--json", action="store_true", help="Print full JSON instead of summary text")
    args = ap.parse_args(argv)

    sc = build_scorecard(window_days=args.window_days)
    try:
        SCORECARD_OUT.parent.mkdir(parents=True, exist_ok=True)
        SCORECARD_OUT.write_text(json.dumps(sc, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass

    text = format_report(sc)
    if not args.no_notify:
        send_telegram(text)
    if args.json:
        print(json.dumps(sc, indent=2))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    raise SystemExit(main())
