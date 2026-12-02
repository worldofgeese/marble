#!/usr/bin/env python3
"""Rolling pass-outcome ledger for free-tier Model Darwinism (ADR-0009,
bead home-manager-832c.16.3).

Tracks real production outcomes (clean deploy, revert, fail, stall) per model
in /srv/marble/state/model-outcomes.json so pick-model.py demotes models that
repeatedly produce reverted or stalled passes below proven-clean models.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path("/srv/marble/state/model-outcomes.json")
MODEL_FILE = Path("/srv/marble/model")
MAX_EVENTS = 60
WEIGHTS = {
    "clean": 1.0,
    "fail": -1.0,
    "revert": -2.0,
    "stall": -2.0,
}


def outcomes_path(path=None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("MARBLE_MODEL_OUTCOMES")
    return Path(env) if env else DEFAULT_PATH


def current_model(model_file=None) -> str:
    p = Path(model_file) if model_file is not None else MODEL_FILE
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_events(path=None) -> list[dict]:
    p = outcomes_path(path)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def record_outcome(
    model: str,
    outcome: str,
    pass_id: str = "",
    change_id: str = "",
    path=None,
) -> dict | None:
    """Append one outcome event (clean/revert/fail/stall) for a model."""
    model = (model or "").strip()
    if not model or outcome not in WEIGHTS:
        return None
    events = load_events(path)
    ev = {
        "model": model,
        "outcome": outcome,
        "pass": pass_id,
        "change": change_id,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    events.append(ev)
    events = events[-MAX_EVENTS:]
    _atomic_write_json(outcomes_path(path), events)
    return ev


def outcome_scores(path=None, window: int = 30) -> dict[str, dict]:
    """Compute per-model rolling stats over the last `window` events."""
    events = load_events(path)[-window:]
    by_model: dict[str, dict] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        mid = str(ev.get("model") or "").strip()
        out = str(ev.get("outcome") or "").strip()
        if not mid or out not in WEIGHTS:
            continue
        rec = by_model.setdefault(mid, {"runs": 0, "clean": 0, "reverts": 0, "fails": 0, "stalls": 0, "_w": 0.0})
        rec["runs"] += 1
        if out == "clean":
            rec["clean"] += 1
        elif out == "revert":
            rec["reverts"] += 1
        elif out == "fail":
            rec["fails"] += 1
        elif out == "stall":
            rec["stalls"] += 1
        rec["_w"] += WEIGHTS[out]
    result = {}
    for mid, rec in by_model.items():
        runs = rec["runs"]
        avg = round(rec["_w"] / runs, 3) if runs else 0.0
        result[mid] = {
            "runs": runs,
            "clean": rec["clean"],
            "reverts": rec["reverts"],
            "fails": rec["fails"],
            "stalls": rec["stalls"],
            "score": avg,
        }
    return result
