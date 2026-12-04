#!/usr/bin/env python3
"""Cross-OS 30s live performance & CPU papercut profiler with rolling baselines."""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
BASELINES_FILE = Path("/srv/marble/state/perf-baselines.json")
CPU_ALERT_FLOOR = 50.0
BASELINE_MULTIPLIER = 2.0


def parse_linux_ps(output):
    procs = []
    for line in (output or "").splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            procs.append({"pid": int(parts[0]), "cpu": float(parts[1]), "mem": float(parts[2]), "name": parts[3].strip()})
        except ValueError:
            continue
    return procs


def parse_windows_procs(raw_json):
    data = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    if isinstance(data, dict):
        data = [data]
    procs = []
    for row in data or []:
        procs.append({
            "name": str(row.get("Name") or "unknown"),
            "cpu": float(row.get("CPU") or 0.0),
            "mem_mb": round(float(row.get("WorkingSet64") or 0.0) / (1024 * 1024), 1),
        })
    return procs


def detect_anomalies(host, procs, baselines):
    host_base = baselines.get(host, {})
    anomalies = []
    new_base = dict(host_base)
    for p in procs:
        name = p["name"]
        cpu = float(p.get("cpu", 0.0))
        prev = float(host_base.get(name, 0.0))
        if cpu >= CPU_ALERT_FLOOR and (prev == 0.0 or cpu >= prev * BASELINE_MULTIPLIER):
            anomalies.append({
                "host": host, "process": name, "cpu": cpu,
                "baseline_cpu": prev, "reason": f"{name} at {cpu:.1f}% CPU (baseline {prev:.1f}%)",
            })
        # Exponential moving average update
        new_base[name] = round((prev * 0.7 + cpu * 0.3) if prev else cpu, 2)
    return anomalies, new_base


def load_baselines(path=BASELINES_FILE):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def save_baselines(data, path=BASELINES_FILE):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2) + "\n")
