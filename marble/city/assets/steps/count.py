#!/usr/bin/env python3
"""Count a maintenance pass's model requests (spec: Forgejo issue #27,
"Models"; built in issues #30 and #31).

OpenCode keeps every assistant message in its database. A message costs
one model call per step-start part in it, and at least one: a call that was
cut off writes no part. Each new top-level session costs one more call for
its title, except the pick's probe session, which is titled (`opencode run
--title`). Retries inside a call are not recorded, so the count is a floor.
Only the test model, openrouter/free, has limits: Zen's free models have
none that the factory knows of, and the budget has no cap on requests. The
count runs from the creation of the pass's root bead until now; the day is
counted from 00:00 UTC, when OpenRouter's daily limit resets.
"""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, done  # noqa: E402

DB = Path.home() / ".local/share/opencode/opencode.db"
PROBE_TITLE = "marble-probe"  # pick-model.py
CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])
# openrouter/free for an account that has bought credits (the key is not free tier).
LIMITS = {"openrouter/": (20, 1000)}


def pass_start():
    """The pass's creation time and its model (marble.model, set by the pick)."""
    out = subprocess.run(["bd", "show", PASS, "--json"], cwd=CITY, capture_output=True,
                         text=True, timeout=60, check=True).stdout
    data = json.loads(out)
    bead = data[0] if isinstance(data, list) else data
    model = (bead.get("metadata") or {}).get("marble.model") or ""
    return datetime.fromisoformat(bead["created_at"].replace("Z", "+00:00")), model


def requests_since(db, since_ms):
    """Model requests since a time in milliseconds: (total, busiest minute)."""
    calls = [(t, max(1, steps)) for t, steps in db.execute(
        "SELECT m.time_created, (SELECT count(*) FROM part p WHERE p.message_id = m.id "
        "AND json_extract(p.data, '$.type') = 'step-start') FROM message m "
        "WHERE m.time_created >= ? AND json_extract(m.data, '$.role') = 'assistant'",
        (since_ms,))]
    calls += [(t, 1) for (t,) in db.execute(
        "SELECT time_created FROM session WHERE time_created >= ? AND parent_id IS NULL "
        "AND title IS NOT ?", (since_ms, PROBE_TITLE))]
    minutes = {}
    for t, n in calls:
        minutes[t // 60000] = minutes.get(t // 60000, 0) + n
    return sum(n for _, n in calls), max(minutes.values(), default=0)


def main():
    try:
        start, model = pass_start()
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError) as e:
        done("fail", f"Could not read the pass's start from bead {PASS}: {e}")
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if not DB.exists():
        total = peak = today = 0
    else:
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            total, peak = requests_since(db, int(start.timestamp() * 1000))
            today, _ = requests_since(db, int(midnight.timestamp() * 1000))
        finally:
            db.close()
    limits = next((v for k, v in LIMITS.items() if model.startswith(k)), None)
    summary = (f"{total} model requests in this pass on {model or 'no model'} (busiest minute: "
               f"{peak}), {today} since 00:00 UTC.")
    if limits:
        summary += f" Limits: {limits[0]} a minute, {limits[1]} a day."
        if peak > limits[0] or today > limits[1]:
            summary += " That is over a limit, so the model will have refused some requests."
    metrics = {"marble.model_requests": total, "marble.model_requests_peak_minute": peak,
               "marble.model_requests_today": today}
    done("pass", summary, metrics, root_metadata=metrics)


if __name__ == "__main__":
    main()
