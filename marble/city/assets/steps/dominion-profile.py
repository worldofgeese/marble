#!/usr/bin/env python3
"""Cross-OS 30s live performance & CPU papercut profiler with rolling baselines."""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import budget  # noqa: E402
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402

# Fleet machines run systems Marble does not control, some maybe without
# timeout(1) or bash, so their commands go without a host timeout.
PEER = SshPeerAdapter(connect_timeout=5, budget=budget)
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


STATE_PEERS = Path("/srv/marble/state/dominion-peers.json")
STATE_OUT = Path("/srv/marble/state/dominion-profile.json")


def run_step(peers_file=STATE_PEERS, out_file=STATE_OUT, baselines_path=BASELINES_FILE, peer=None):
    peers = []
    try:
        peers = json.loads(Path(peers_file).read_text()).get("peers") or []
    except (OSError, ValueError):
        pass
    baselines = load_baselines(baselines_path)
    all_anomalies = []
    sampled = []
    for p in peers:
        if not p.get("reachable"):
            continue
        os_kind = p.get("os", "linux")
        if os_kind not in ("linux", "synology-dsm", "windows"):
            continue
        if os_kind == "windows":
            command = "powershell -NoProfile -EncodedCommand JABjAD0AKABHAGUAdAAtAEMAaQBtAEkAbgBzAHQAYQBuAGMAZQAgAFcAaQBuADMAMgBfAEMAbwBtAHAAdQB0AGUAcgBTAHkAcwB0AGUAbQApAC4ATgB1AG0AYgBlAHIATwBmAEwAbwBnAGkAYwBhAGwAUAByAG8AYwBlAHMAcwBvAHIAcwA7ACAARwBlAHQALQBDAGkAbQBJAG4AcwB0AGEAbgBjAGUAIABXAGkAbgAzADIAXwBQAGUAcgBmAEYAbwByAG0AYQB0AHQAZQBkAEQAYQB0AGEAXwBQAGUAcgBmAFAAcgBvAGMAXwBQAHIAbwBjAGUAcwBzACAAfAAgAFcAaABlAHIAZQAtAE8AYgBqAGUAYwB0ACAAewAkAF8ALgBOAGEAbQBlACAALQBuAG8AdABpAG4AIABAACgAJwBfAFQAbwB0AGEAbAAnACwAJwBJAGQAbABlACcAKQB9ACAAfAAgAFMAbwByAHQALQBPAGIAagBlAGMAdAAgAFAAZQByAGMAZQBuAHQAUAByAG8AYwBlAHMAcwBvAHIAVABpAG0AZQAgAC0ARABlAHMAYwBlAG4AZABpAG4AZwAgAHwAIABTAGUAbABlAGMAdAAtAE8AYgBqAGUAYwB0ACAALQBGAGkAcgBzAHQAIAAxADAAIABAAHsATgA9ACcATgBhAG0AZQAnADsARQA9AHsAJABfAC4ATgBhAG0AZQB9AH0ALABAAHsATgA9ACcAQwBQAFUAJwA7AEUAPQB7AFsAbQBhAHQAaABdADoAOgBSAG8AdQBuAGQAKAAkAF8ALgBQAGUAcgBjAGUAbgB0AFAAcgBvAGMAZQBzAHMAbwByAFQAaQBtAGUALwAkAGMALAAxACkAfQB9ACwAQAB7AE4APQAnAFcAbwByAGsAaQBuAGcAUwBlAHQANgA0ACcAOwBFAD0AewAkAF8ALgBXAG8AcgBrAGkAbgBnAFMAZQB0AFAAcgBpAHYAYQB0AGUAfQB9ACAAfAAgAEMAbwBuAHYAZQByAHQAVABvAC0ASgBzAG8AbgA="
        else:
            command = "ps -eo comm,%cpu,%mem --sort=-%cpu | head -n 11"
        res = (peer or PEER).run(p["host"], command, user=p.get("user"), port=p.get("port"),
                                 timeout=20, host_timeout=False)
        if not res.ok:
            continue
        procs = parse_windows_procs(res.stdout) if os_kind == "windows" else parse_linux_ps(res.stdout)
        anomalies, new_base = detect_anomalies(p["host"], procs, baselines)
        baselines[p["host"]] = new_base
        all_anomalies.extend(anomalies)
        sampled.append(p["host"])
    try:
        save_baselines(baselines, baselines_path)
        Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        Path(out_file).write_text(json.dumps({"sampled": sampled, "anomalies": all_anomalies}, indent=2) + "\n")
    except OSError:
        pass
    summary = f"Profiled {len(sampled)} peer(s) ({', '.join(sampled) or 'none'}); {len(all_anomalies)} CPU anomalies."
    return {
        "outcome": "pass",
        "summary": summary,
        "metadata": {
            "marble.profile_sampled": ",".join(sampled),
            "marble.profile_anomalies": str(len(all_anomalies)),
        },
        "root_metadata": {},
    }


if __name__ == "__main__":
    print(json.dumps(run_step()))
