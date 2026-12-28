#!/usr/bin/env python3
"""Generate a living cross-host topology map (fleet-map.json and FLEET.md).

ADR-0008 / home-manager-832c.15.5: keeps one machine-generated ground truth
across loving-kypris, mother, paphos, Forgejo repos, and Gas City rigs.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True  # no __pycache__ in the city
import fleet_stewardship  # noqa: E402
from workflows import budget, deadline  # noqa: E402
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402

ORDER_TIMEOUT = 180  # orders/fleet-map.toml timeout: every call below shares it

OUT_DIR = Path(os.environ.get("MARBLE_STATE_DIR", "/srv/marble"))
CITY = Path(os.environ.get("MARBLE_CITY", "/srv/marble/city"))
FORGEJO_BASE = os.environ.get("MARBLE_FORGEJO_BASE", "https://paphos.hound-celsius.ts.net/api/v1")
FORGEJO_TOKEN_PATH = Path(os.environ.get("MARBLE_FORGEJO_TOKEN_PATH", "/run/secrets/marble_forgejo_token"))
# health-probe.py runs on each host that has adoption gaps (bead home-manager-832c.20).
PROBE_SCRIPT = Path(__file__).resolve().parent / "health-probe.py"
PROBE_HOSTS = {"loving-kypris": ("host", "podman"), "mother": ("mother", "docker")}
PROBE_SECONDS = 40  # per host; the order's deadline still bounds the whole run


def run_cmd(cmd: list[str], timeout: int = 25, input_text: str | None = None) -> tuple[int, str, str]:
    stdin = {"stdin": subprocess.DEVNULL} if input_text is None else {"input": input_text}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **stdin)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as e:
        return 124, "", str(e)


# The probes reach the hosts through this: the order's deadline, timeout(1) on the host.
PEER = SshPeerAdapter(connect_timeout=10, budget=lambda timeout: budget(timeout))


def ssh(alias: str, command: str, timeout: int = 25, input_text: str | None = None) -> tuple[int, str, str]:
    """run_cmd's (exit status, stdout, stderr) for command on alias, through PEER."""
    res = PEER.run(alias, command, timeout=timeout, input=input_text)
    return res.rc, res.stdout.strip(), res.stderr.strip()


def probe_loving_kypris() -> dict:
    rc, out, err = ssh("host", "podman ps --format '{{.Names}}\t{{.Status}}' </dev/null")
    containers = []
    if rc == 0 and out:
        for line in out.splitlines():
            parts = line.split("\t", 1)
            containers.append({"name": parts[0], "status": parts[1] if len(parts) > 1 else ""})
    return {"reachable": rc == 0, "containers": containers, "error": err if rc != 0 else ""}


def probe_mother() -> dict:
    rc, out, err = ssh("mother", "docker ps --format '{{.Names}}\t{{.Status}}' && echo '---COMPOSE---' && "
                                 "docker compose ls --format json")
    containers, compose = [], []
    if rc == 0 and out:
        ps_part, _, compose_part = out.partition("---COMPOSE---")
        for line in ps_part.strip().splitlines():
            parts = line.split("\t", 1)
            containers.append({"name": parts[0], "status": parts[1] if len(parts) > 1 else ""})
        if compose_part.strip():
            try:
                raw = json.loads(compose_part.strip())
                if isinstance(raw, list):
                    compose = [
                        {"name": c.get("Name", ""), "status": c.get("Status", ""), "config_files": c.get("ConfigFiles", "")}
                        for c in raw if isinstance(c, dict)
                    ]
            except json.JSONDecodeError:
                pass
    return {"reachable": rc == 0, "containers": containers, "compose": compose, "error": err if rc != 0 else ""}


def probe_paphos() -> dict:
    rc, out, err = ssh("paphos", "hostname && systemctl list-units --type=service --state=failed "
                                 "--no-legend --no-pager")
    lines = out.splitlines() if rc == 0 and out else []
    hostname = lines[0].strip() if lines else "paphos"
    failed = [l.split()[0] for l in lines[1:] if l.strip()]
    return {"reachable": rc == 0, "hostname": hostname, "failed_units": failed, "error": err if rc != 0 else ""}


def probe_forgejo_repos() -> list[dict]:
    if not FORGEJO_TOKEN_PATH.exists():
        return []
    tok = FORGEJO_TOKEN_PATH.read_text().strip()
    req = urllib.request.Request(
        f"{FORGEJO_BASE}/users/kypris/repos?limit=50",
        headers={"Authorization": f"token {tok}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        return [
            {
                "full_name": r.get("full_name", ""),
                "private": bool(r.get("private", False)),
                "default_branch": r.get("default_branch", "main"),
                "updated_at": r.get("updated_at", ""),
            }
            for r in data if isinstance(r, dict)
        ]
    except Exception:
        return []


def probe_rigs() -> list[str]:
    rc, out, _ = run_cmd(["gc", "--city", str(CITY), "rig", "list"])
    if rc != 0:
        return []
    rigs = []
    for line in out.splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            rigs.append(line.strip().rstrip(":"))
    return rigs


def render_markdown(fleet: dict) -> str:
    lines = [
        "# Marble Living Fleet Topology Map",
        "",
        f"Generated: `{fleet['generated_at']}`",
        "",
        "## Gas City Rigs",
    ]
    for rig in fleet.get("rigs") or ["(none discovered)"]:
        lines.append(f"- `{rig}`")

    lk = fleet["hosts"]["loving-kypris"]
    lines += ["", f"## loving-kypris (reachable: `{lk['reachable']}`, containers: {len(lk['containers'])})"]
    for c in lk["containers"][:40]:
        lines.append(f"- `{c['name']}` — {c['status']}")

    mo = fleet["hosts"]["mother"]
    lines += ["", f"## mother (reachable: `{mo['reachable']}`, containers: {len(mo['containers'])}, compose stacks: {len(mo['compose'])})"]
    for s in mo["compose"]:
        lines.append(f"- Compose `{s['name']}` ({s['status']}): `{s['config_files']}`")
    for c in mo["containers"][:30]:
        lines.append(f"- `{c['name']}` — {c['status']}")

    pa = fleet["hosts"]["paphos"]
    lines += ["", f"## paphos (reachable: `{pa['reachable']}`, failed units: {len(pa['failed_units'])})"]
    if pa["failed_units"]:
        for u in pa["failed_units"]:
            lines.append(f"- FAILED: `{u}`")
    else:
        lines.append("- No failed services listed." if pa["reachable"] else "- Service state unknown.")

    rt = (fleet.get("hosts") or {}).get("router") or {}
    if rt:
        rstate = "reachable" if rt.get("reached") else "unreachable"
        rcfg = "configured" if rt.get("configured") else "awaiting credentials"
        lines += ["", f"## router ({rt.get('url', 'http://192.168.99.1:8000')}: `{rstate}`, `{rcfg}`)"]
        if rt.get("note"):
            lines.append(f"- {rt['note']}")

    gaps = fleet.get("adoption_gaps") or []
    lines += ["", f"## Sovereign Auto-Adoption Gaps ({len(gaps)})"]
    if gaps:
        for g in gaps[:30]:
            line = f"- `{g['host']}/{g['container']}` — {g['gap']}"
            if g.get("probe"):
                line += f"; probe that passed: `{g['probe']}`"
            elif "probe" in g:
                line += f"; no working probe: {g.get('note') or 'none found'}"
            lines.append(line)
    else:
        lines.append("- None observed; missing observations are not evidence of coverage.")
    if view := fleet.get("stewardship"):
        lines += ["", "## Fleet stewardship (observations only)", fleet_stewardship.summary(view)]
        for name, row in view["resources"].items():
            lines.append(f"- {name}: {row['role']}; channel {row['channel']}; "
                         f"effective {row['effective']}; observed {row['observed_at'] or 'unknown'}")

    repos = fleet.get("forgejo_repos") or []
    lines += ["", f"## Forgejo Repositories (`kypris/*`, {len(repos)})"]
    for r in repos:
        vis = "private" if r["private"] else "public"
        lines.append(f"- `{r['full_name']}` ({vis}, default `{r['default_branch']}`)")
    lines.append("")
    return "\n".join(lines)


def probe_router() -> dict:
    try:
        steps_dir = str(Path(__file__).resolve().parent / "steps")
        if steps_dir not in sys.path:
            sys.path.append(steps_dir)
        import router as router_mod
        return router_mod.collect()
    except Exception as exc:
        return {"host": "router", "configured": False, "reached": False, "error": str(exc)}


def compute_adoption_gaps(hosts: dict) -> list[dict]:
    """Flag running workloads missing a container healthcheck so Marble can adopt them."""
    gaps = []
    for host_name in ("loving-kypris", "mother"):
        host_data = hosts.get(host_name) or {}
        for c in host_data.get("containers") or []:
            name = c.get("name", "")
            status = (c.get("status") or "").lower()
            if not name or not status.startswith("up"):
                continue
            if "(healthy)" not in status and "(unhealthy)" not in status and "(starting)" not in status:
                gaps.append({"host": host_name, "container": name, "gap": "missing-healthcheck"})
    return gaps


def probe_gaps(gaps: list[dict]) -> list[dict]:
    """Add to each health-check gap what its container offers a check: the programs
    its image has, the ports it listens on, and a probe command that exited 0 in it
    (bead home-manager-832c.20). A plan then starts from a check known to work;
    a guessed curl check failed in an image without curl (bead home-manager-832c.17)."""
    script = PROBE_SCRIPT.read_text()
    for host_name, (alias, engine) in PROBE_HOSTS.items():
        mine = [g for g in gaps if g["host"] == host_name and g["gap"] == "missing-healthcheck"]
        if not mine:
            continue
        remote = shlex.join(["python3", "-", engine, str(PROBE_SECONDS), *(g["container"] for g in mine)])
        rc, out, err = ssh(alias, remote, timeout=PROBE_SECONDS + 20, input_text=script)
        try:
            found = json.loads(out) if rc == 0 else {}
        except json.JSONDecodeError:
            found = {}
        missing = {"programs": [], "ports": [], "probe": None,
                   "note": f"not probed: {(err or out or 'no answer')[:160]}"}
        for g in mine:
            g.update(found.get(g["container"]) or missing)
    return gaps


def build_fleet_map() -> dict:
    hosts = {
        "loving-kypris": probe_loving_kypris(),
        "mother": probe_mother(),
        "paphos": probe_paphos(),
        "router": probe_router(),
    }
    now = datetime.now(timezone.utc)
    fleet = {
        "generated_at": now.isoformat(timespec="seconds"),
        "rigs": probe_rigs(),
        "hosts": hosts,
        "adoption_gaps": probe_gaps(compute_adoption_gaps(hosts)),
        "forgejo_repos": probe_forgejo_repos(),
    }
    fleet["stewardship"] = fleet_stewardship.snapshot(OUT_DIR / "state", OUT_DIR / "passes", fleet, now)
    return fleet


def main() -> int:
    fleet = build_fleet_map()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "fleet-map.json").write_text(json.dumps(fleet, indent=2) + "\n")
    (OUT_DIR / "FLEET.md").write_text(render_markdown(fleet))
    print(f"fleet-map: wrote {OUT_DIR / 'fleet-map.json'} and {OUT_DIR / 'FLEET.md'} "
          f"(rigs={len(fleet['rigs'])}, repos={len(fleet['forgejo_repos'])})")
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    raise SystemExit(main())
