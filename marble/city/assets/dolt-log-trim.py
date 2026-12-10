#!/usr/bin/env python3
"""Keep Dolt proxy.log / server.log bounded, clean stale pids, and compact old commits."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from workflows import deadline  # noqa: E402
from marble_core.app.dolt_maintenance import run_dolt_compaction  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402

ORDER_TIMEOUT = 120
CITY_DIR = Path("/srv/marble/city")
DOLT_DIR = CITY_DIR / ".beads" / "dolt"
MAX_LOG_BYTES = 10 * 1024 * 1024  # 10 MiB


class _LocalPeer:
    def run(self, target, command, *, timeout=60, user=None, port=None):
        try:
            p = subprocess.run(["bash", "-lc", command], capture_output=True, text=True, timeout=timeout)
            return CommandResult(rc=p.returncode, stdout=p.stdout, stderr=p.stderr)
        except subprocess.TimeoutExpired:
            return CommandResult(rc=124, stdout="", stderr=f"timed out after {timeout}s")


def trim_dolt_logs(dolt_dir=DOLT_DIR, max_bytes=MAX_LOG_BYTES):
    d = Path(dolt_dir)
    truncated = []
    removed_stale = 0
    if not d.exists():
        return {"truncated": truncated, "removed_stale": removed_stale}
    for name in ("proxy.log", "server.log"):
        f = d / name
        try:
            if f.is_file() and f.stat().st_size > max_bytes:
                os.truncate(f, 0)
                truncated.append(name)
        except OSError:
            continue
    for stale in d.glob("proxy-child.pid.stale-*"):
        try:
            stale.unlink()
            removed_stale += 1
        except OSError:
            continue
    return {"truncated": truncated, "removed_stale": removed_stale}


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    out = trim_dolt_logs()
    comp = run_dolt_compaction(_LocalPeer(), city_dir=str(CITY_DIR))
    out["compaction"] = {
        "compacted": comp.compacted,
        "total_commits": comp.total_commits,
        "old_commits": comp.old_commits,
        "detail": comp.detail,
    }
    print(json.dumps(out))
