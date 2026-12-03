#!/usr/bin/env python3
"""Phase 4 native database migration & deletion-guard primitives.

Implements:
- .8.4.2: rehearse() — restore backup into scratch volume, run migration with --network none,
  verify SQL/app query, clean up scratch volume, write rehearse receipt.
- .8.4.3: apply_and_verify() & rollback() — enforce rehearsal receipt + 23:15 UTC cutoff
  (exit 78 via time_budget.py), apply live, auto-rollback on verify failure.
- .8.4.4: plan_target_formula() — route migration class to marble-migration.
- .8.6.1: check_deletion_guard() — require verified backup + readback receipt before deletion.
"""
from __future__ import annotations

import json
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1]
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))
import time_budget  # noqa: E402


def _default_runner(cmd: list[str], timeout: int = 300) -> tuple[int, str, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def rehearse(database: str, backup_path: str, image: str, migration_cmd: list[str],
             verify_cmd: list[str], receipt_path: Path | None = None,
             *, runner=_default_runner) -> dict:
    """Rehearse a DB migration in an isolated --network none scratch volume (.8.4.2)."""
    scratch_vol = f"marble-rehearse-{database}-{uuid.uuid4().hex[:8]}"
    steps_log: list[dict] = []
    ok = False
    error = ""
    try:
        rc, out, err = runner(["podman", "volume", "create", scratch_vol])
        steps_log.append({"step": "volume_create", "rc": rc})
        if rc != 0:
            error = f"scratch volume create failed: {err.strip()}"
        else:
            # Run migration container isolated with --network none
            run_cmd = [
                "podman", "run", "--rm", "--network", "none",
                "-v", f"{scratch_vol}:/var/lib/postgresql/data:Z",
                "-v", f"{backup_path}:/backup:ro,Z",
                image,
            ] + list(migration_cmd)
            rc, out, err = runner(run_cmd)
            steps_log.append({"step": "migrate", "rc": rc, "network": "none"})
            if rc != 0:
                error = f"rehearsal migration failed (rc={rc}): {err.strip() or out.strip()}"
            else:
                v_cmd = [
                    "podman", "run", "--rm", "--network", "none",
                    "-v", f"{scratch_vol}:/var/lib/postgresql/data:Z",
                    image,
                ] + list(verify_cmd)
                rc, out, err = runner(v_cmd)
                steps_log.append({"step": "verify", "rc": rc})
                if rc != 0:
                    error = f"rehearsal verify failed (rc={rc}): {err.strip() or out.strip()}"
                else:
                    ok = True
    finally:
        rc_rm, _, _ = runner(["podman", "volume", "rm", "-f", scratch_vol])
        steps_log.append({"step": "volume_cleanup", "rc": rc_rm})

    receipt = {
        "database": database,
        "backup_path": str(backup_path),
        "scratch_volume": scratch_vol,
        "network_isolated": True,
        "ok": ok,
        "error": error,
        "ran_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "steps": steps_log,
    }
    if receipt_path is not None:
        receipt_path = Path(receipt_path)
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


def rollback(database: str, backup_path: str, restore_cmd: list[str],
             verify_cmd: list[str], *, runner=_default_runner) -> dict:
    """Restore verified backup after a failed migration verify step (.8.4.3)."""
    rc, out, err = runner(list(restore_cmd))
    if rc != 0:
        return {"ok": False, "database": database, "backup_path": str(backup_path),
                "stage": "restore", "error": err.strip() or out.strip()}
    rc_v, out_v, err_v = runner(list(verify_cmd))
    if rc_v != 0:
        return {"ok": False, "database": database, "backup_path": str(backup_path),
                "stage": "verify_after_rollback", "error": err_v.strip() or out_v.strip()}
    return {"ok": True, "database": database, "backup_path": str(backup_path), "stage": "restored"}


def apply_and_verify(database: str, rehearse_receipt: dict, apply_cmd: list[str],
                     verify_cmd: list[str], rollback_restore_cmd: list[str],
                     backup_path: str, *, now: datetime | None = None,
                     runner=_default_runner) -> dict:
    """Apply live migration only when rehearsal passed and before 23:15 UTC (.8.4.3)."""
    if not (rehearse_receipt or {}).get("ok"):
        return {"ok": False, "exit_code": 1, "stage": "precondition",
                "error": "rehearsal receipt is missing or failed; refusing live apply"}
    cutoff = time_budget.check_migration_cutoff(now=now)
    if not cutoff["ok"]:
        return {"ok": False, "exit_code": time_budget.EX_CUTOFF, "stage": "cutoff",
                "error": cutoff["reason"]}
    rc, out, err = runner(list(apply_cmd))
    if rc != 0:
        rb = rollback(database, backup_path, rollback_restore_cmd, verify_cmd, runner=runner)
        return {"ok": False, "exit_code": 1, "stage": "apply_failed_rolled_back",
                "error": err.strip() or out.strip(), "rollback": rb}
    rc_v, out_v, err_v = runner(list(verify_cmd))
    if rc_v != 0:
        rb = rollback(database, backup_path, rollback_restore_cmd, verify_cmd, runner=runner)
        return {"ok": False, "exit_code": 1, "stage": "verify_failed_rolled_back",
                "error": err_v.strip() or out_v.strip(), "rollback": rb}
    return {"ok": True, "exit_code": 0, "stage": "verified", "database": database}


def check_deletion_guard(target: str, backup_receipt: dict | None) -> list[str]:
    """Enforce backup + readback receipt before any deletion change (.8.6.1)."""
    problems: list[str] = []
    if not str(target or "").strip():
        problems.append("deletion change is missing target volume/data identifier")
    if not isinstance(backup_receipt, dict):
        return problems + [f"deletion of {target!r} requires a backup receipt before deleting"]
    if not backup_receipt.get("backup_ok"):
        problems.append(f"deletion of {target!r} has no verified backup (backup_ok != true)")
    if not backup_receipt.get("readback_ok"):
        problems.append(f"deletion of {target!r} has no verified readback proof (readback_ok != true)")
    if not str(backup_receipt.get("backup_path") or "").strip():
        problems.append(f"deletion of {target!r} backup receipt is missing backup_path")
    return problems


def plan_target_formula(change: dict) -> str:
    """Route migration class to marble-migration; everything else to marble-change (.8.4.4)."""
    if str((change or {}).get("class") or "").strip() == "migration":
        return "marble-migration"
    return "marble-change"
