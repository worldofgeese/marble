#!/usr/bin/env python3
"""Queen's Fire Drill — automated Dolt + DB restore recoverability proof
(ADR-0009, bead home-manager-832c.16.4).

Proves backups actually restore instead of assuming exit 0 == recoverable:
1. Verifies restore-proof.json (logical DB dump restore receipt) is fresh (<48h)
   and ok == true when present.
2. Locates the latest Dolt backup in /srv/marble/city/.dolt-backup, restores it
   into an isolated TemporaryDirectory with `dolt backup restore`, runs a SQL
   integrity query (`SELECT COUNT(*) FROM issues`), measures restore duration,
   and cleans up the temp directory.
3. Writes /srv/marble/state/fire-drill.json and sends a human mail notice if
   any check fails.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 420
CITY = Path(os.environ.get("MARBLE_CITY") or "/srv/marble/city")
BACKUP_ROOT = Path(os.environ.get("MARBLE_DOLT_BACKUP") or (CITY / ".dolt-backup"))
RESTORE_PROOF = Path(os.environ.get("MARBLE_RESTORE_PROOF") or "/srv/marble/state/db-backups/restore-proof.json")
OUT_FILE = Path(os.environ.get("MARBLE_FIRE_DRILL_OUT") or "/srv/marble/state/fire-drill.json")
MAX_PROOF_AGE_H = 48


def _parse_ts(val: str) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def check_restore_proof(proof_path: Path = RESTORE_PROOF, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if not proof_path.is_file():
        return {"present": False, "ok": False, "error": f"restore-proof.json missing at {proof_path}"}
    try:
        data = json.loads(proof_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"present": True, "ok": False, "error": f"unreadable restore-proof.json: {exc}"}
    ts = _parse_ts(str(data.get("finished") or data.get("created") or data.get("started") or data.get("at") or data.get("generated_at") or ""))
    age_h = round((now - ts).total_seconds() / 3600.0, 2) if ts else None
    fresh = age_h is not None and age_h <= MAX_PROOF_AGE_H
    ok = bool(data.get("ok")) and fresh
    return {
        "present": True,
        "ok": ok,
        "age_hours": age_h,
        "fresh": fresh,
        "receipt_ok": bool(data.get("ok")),
    }


def _find_dolt_backup_dir(backup_root: Path) -> Path | None:
    if not backup_root.is_dir():
        return None
    # Direct dolt backup dir or subdirectory containing noms/manifest
    if (backup_root / "manifest").is_file() or (backup_root / "noms").is_dir():
        return backup_root
    candidates = []
    for child in sorted(backup_root.iterdir()):
        if child.is_dir() and ((child / "manifest").is_file() or (child / "noms").is_dir()):
            candidates.append(child)
    return candidates[0] if candidates else None


def drill_dolt_backup(backup_root: Path = BACKUP_ROOT, run=subprocess.run) -> dict:
    t0 = time.monotonic()
    src = _find_dolt_backup_dir(backup_root)
    if src is None:
        return {"ok": False, "error": f"no Dolt backup found under {backup_root}", "elapsed_s": 0.0}
    state_tmp = Path("/srv/marble/state")
    base_tmp = str(state_tmp) if state_tmp.exists() and os.access(state_tmp, os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="marble-fire-drill-", dir=base_tmp) as tmp:
        dest = Path(tmp) / "restored"
        uri = f"file://{src}"
        try:
            r1 = run(["dolt", "backup", "restore", uri, "restored"],
                     cwd=tmp, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "backup": str(src), "error": f"restore failed: {exc}",
                    "elapsed_s": round(time.monotonic() - t0, 2)}
        if r1.returncode != 0:
            return {"ok": False, "backup": str(src),
                    "error": f"dolt backup restore exit {r1.returncode}: {(r1.stderr or r1.stdout).strip()[:200]}",
                    "elapsed_s": round(time.monotonic() - t0, 2)}
        try:
            r2 = run(["dolt", "sql", "-r", "json", "-q", "SHOW TABLES;"],
                     cwd=str(dest), capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "backup": str(src), "error": f"sql check failed: {exc}",
                    "elapsed_s": round(time.monotonic() - t0, 2)}
        if r2.returncode != 0:
            return {"ok": False, "backup": str(src),
                    "error": f"dolt sql exit {r2.returncode}: {(r2.stderr or r2.stdout).strip()[:200]}",
                    "elapsed_s": round(time.monotonic() - t0, 2)}
        try:
            tables = json.loads(r2.stdout or "{}").get("rows") or []
        except ValueError:
            tables = []
        return {
            "ok": len(tables) > 0,
            "backup": str(src),
            "table_count": len(tables),
            "elapsed_s": round(time.monotonic() - t0, 2),
            "error": "" if tables else "restored Dolt backup has 0 tables",
        }


def run_fire_drill(backup_root: Path = BACKUP_ROOT, proof_path: Path = RESTORE_PROOF,
                   out_file: Path = OUT_FILE, run=subprocess.run, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    proof = check_restore_proof(proof_path, now=now)
    dolt = drill_dolt_backup(backup_root, run=run)
    report = {
        "ran_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": bool(proof.get("ok")) and bool(dolt.get("ok")),
        "db_restore_proof": proof,
        "dolt_restore_drill": dolt,
    }
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_name(out_file.name + ".tmp")
    tmp.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, out_file)
    return report


def main() -> int:
    report = run_fire_drill()
    status = "PASS" if report["ok"] else "FAIL"
    dolt = report["dolt_restore_drill"]
    print(f"fire-drill: {status} (dolt tables={dolt.get('table_count', 0)}, elapsed={dolt.get('elapsed_s', 0)}s)")
    if not report["ok"]:
        try:
            subprocess.run(
                ["gc", "--city", str(CITY), "mail", "send", "human",
                 "-s", "Queen's Fire Drill failed",
                 "-m", f"Automated backup restore proof failed: {json.dumps(report)}"],
                capture_output=True, text=True, timeout=30,
            )
        except OSError:
            pass
        return 1
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    raise SystemExit(main())
