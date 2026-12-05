#!/usr/bin/env python3
"""Keep Dolt proxy.log / server.log bounded and remove stale proxy pid files."""
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 30
DOLT_DIR = Path("/srv/marble/city/.beads/dolt")
MAX_LOG_BYTES = 50 * 1024 * 1024  # 50 MiB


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
    print(json.dumps(trim_dolt_logs()))
