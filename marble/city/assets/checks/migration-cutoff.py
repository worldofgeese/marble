#!/usr/bin/env python3
"""Exec check wrapper for marble-migration.toml: fail closed (exit 78) after 23:15 UTC."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import time_budget  # noqa: E402

if __name__ == "__main__":
    res = time_budget.check_migration_cutoff()
    print(res.get("reason", "ok"))
    sys.exit(0 if res.get("ok") else time_budget.EX_CUTOFF)
