#!/usr/bin/env python3
"""Real-task free-model self-benchmark for Marble (bead home-manager-832c.15.3).

Probes candidate free models on a tiny, deterministic Marble classification
micro-task (strict JSON output, zero prose wrapper) and writes latency +
compliance results to /srv/marble/model-bench.json. pick-model.py reads this
file (when <48h fresh) to prefer models with proven JSON compliance and lower
latency within each provider tier.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import deadline  # noqa: E402

ORDER_TIMEOUT = 180  # orders/model-bench.toml timeout: every call below shares it

OUT_FILE = Path("/srv/marble/model-bench.json")
MODEL_FILE = Path("/srv/marble/model")
CITY = Path("/srv/marble/city")
DEFAULT_MODELS = [
    "omniroute/marble-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/seaglass-alpha-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/nemotron-3.5-lightning-free",
]
MAX_BENCH_MODELS = 5

BENCH_PROMPT = (
    "Return ONLY a valid JSON object with no markdown fences and no extra text. "
    'Exact required keys and values: {"ok": true, "class": "log-noise", "units": ["example.service"]}'
)


def score_response(raw_text: str) -> tuple[bool, str]:
    """Verify strict JSON schema compliance on the micro-task output."""
    text = (raw_text or "").strip()
    if not text:
        return False, "empty response"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return False, f"invalid json: {exc.msg}"
    if not isinstance(parsed, dict):
        return False, "top-level value is not an object"
    if parsed.get("ok") is not True:
        return False, "ok != true"
    if parsed.get("class") != "log-noise":
        return False, "class != log-noise"
    if parsed.get("units") != ["example.service"]:
        return False, "units mismatch"
    return True, "ok"


def extract_opencode_text(stdout: str) -> str:
    """Extract concatenated assistant text parts from `opencode run --format json`."""
    parts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "text":
            part = ev.get("part") or {}
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        elif isinstance(ev.get("text"), str):
            parts.append(ev["text"])
    return "".join(parts).strip() if parts else stdout.strip()


def probe_model(model: str, timeout: int = 45) -> dict:
    """Run one real-task micro-probe against `model` via `opencode run`."""
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            ["opencode", "run", "--model", model, "--format", "json", BENCH_PROMPT],
            cwd=str(CITY) if CITY.exists() else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        elapsed = round(time.monotonic() - t0, 3)
        text = extract_opencode_text(proc.stdout)
        json_ok, reason = score_response(text) if proc.returncode == 0 else (False, f"exit {proc.returncode}")
        return {
            "model": model,
            "json_ok": json_ok,
            "latency_s": elapsed,
            "exit_code": proc.returncode,
            "reason": reason,
        }
    except subprocess.TimeoutExpired:
        return {
            "model": model,
            "json_ok": False,
            "latency_s": float(timeout),
            "exit_code": 124,
            "reason": f"timeout after {timeout}s",
        }
    except OSError as exc:
        return {
            "model": model,
            "json_ok": False,
            "latency_s": round(time.monotonic() - t0, 3),
            "exit_code": 127,
            "reason": str(exc),
        }


def discover_models(limit: int = MAX_BENCH_MODELS, runner=None) -> list[str]:
    """Discover live free models from `opencode models`, preferring DEFAULT_MODELS order."""
    try:
        if runner is not None:
            rc, out = runner()
        else:
            proc = subprocess.run(
                ["opencode", "models"],
                cwd=str(CITY) if CITY.exists() else None,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            rc, out = proc.returncode, proc.stdout
        if rc != 0:
            return list(DEFAULT_MODELS[:limit])
        available = [line.strip() for line in (out or "").splitlines() if line.strip()]
    except (subprocess.SubprocessError, OSError):
        return list(DEFAULT_MODELS[:limit])

    avail_set = set(available)
    chosen: list[str] = [m for m in DEFAULT_MODELS if m in avail_set]
    for m in available:
        if len(chosen) >= limit:
            break
        if m not in chosen and m.startswith("opencode/") and m.endswith("-free"):
            chosen.append(m)
    return chosen[:limit] if chosen else list(DEFAULT_MODELS[:limit])


def rank_results(results: list[dict]) -> list[dict]:
    """Sort passing models first (fastest first), then failing models."""
    return sorted(results, key=lambda r: (0 if r.get("json_ok") else 1, float(r.get("latency_s", 999.0))))


def rotate_pinned_model_if_failed(results: list[dict], model_file: Path = MODEL_FILE) -> str | None:
    """Switch /srv/marble/model to the fastest passing model if the pinned model failed its probe."""
    by_id = {r.get("model"): r for r in results if r.get("model")}
    best = next((r["model"] for r in rank_results(results) if r.get("json_ok")), None)
    if not best:
        return None
    try:
        current = model_file.read_text(encoding="utf-8").strip() if model_file.exists() else ""
    except OSError:
        return None
    cur_rec = by_id.get(current)
    if current and (cur_rec is None or cur_rec.get("json_ok")):
        return None
    if best == current:
        return None
    try:
        model_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = model_file.with_name(model_file.name + ".tmp")
        tmp.write_text(best + "\n", encoding="utf-8")
        tmp.replace(model_file)
        return best
    except OSError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", default="", help="Comma-separated OpenCode model IDs to probe")
    parser.add_argument("--out", default=str(OUT_FILE), help="Output JSON path")
    parser.add_argument("--timeout", type=int, default=30, help="Per-model probe timeout in seconds")
    args = parser.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()] or discover_models()
    results = rank_results([probe_model(m, timeout=args.timeout) for m in models])
    payload = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "results": results,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out_path)
    rotated = rotate_pinned_model_if_failed(results) if out_path == OUT_FILE else None
    passed = sum(1 for r in results if r["json_ok"])
    extra = f" (rotated {MODEL_FILE} -> {rotated})" if rotated else ""
    print(f"model-bench: {passed}/{len(results)} passed -> {out_path}{extra}")
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
