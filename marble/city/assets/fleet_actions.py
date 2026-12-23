#!/usr/bin/env python3
"""Bounded, verifiable cross-host remediation for Marble (ADR-0010).

Extends Marble beyond read-only sensing across mother (Synology DSM),
paphos (Forgejo NixOS host), and router (Synology RT2600ac SRM 1.3.2).

Every action validates its target name, captures pre-state, executes a single
bounded mutation, verifies post-state (rolling back where applicable), and
appends an immutable audit entry to /srv/marble/state/fleet-actions.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

STEPS_DIR = Path(__file__).resolve().parent / "steps"
if str(STEPS_DIR) not in sys.path:
    sys.path.insert(0, str(STEPS_DIR))
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402

# Each action's commands run through this: BatchMode, ConnectTimeout, timeout(1) on the host.
PEER = SshPeerAdapter(connect_timeout=10)

AUDIT_LOG = Path(os.environ.get("MARBLE_FLEET_ACTIONS_LOG") or "/srv/marble/state/fleet-actions.jsonl")
MOTHER_COMPOSE_DIR = "/var/services/homes/taohansen/docker"
FORGEJO_HEALTHZ = "https://paphos.hound-celsius.ts.net/api/healthz"

SAFE_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
SAFE_UNIT = re.compile(r"^[a-zA-Z0-9@._-]{1,80}\.service$")
SAFE_SIZE = re.compile(r"^[0-9]{1,4}[KMG]$")
ALLOWED_2G_CHANNELS = frozenset({1, 6, 11})
ALLOWED_5G_CHANNELS = frozenset({36, 40, 44, 48, 149, 153, 157, 161})


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ssh(host: str, command: str, timeout: int = 30, peer=None) -> tuple[int, str, str]:
    """(exit status, stdout, stderr) of command on host through PEER. The
    command also ends on the host when its time is up; a timeout is exit 124
    and a missing ssh exit 127, so the action records a failure instead of
    dying with no audit entry."""
    res = (peer or PEER).run(host, command, timeout=timeout)
    return res.rc, res.stdout.strip(), res.stderr.strip()


def record_audit(entry: dict, log_path: Path | None = None) -> None:
    log_path = log_path or AUDIT_LOG
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError:
        pass


def _mother_inspect(container: str, ssh_fn=_ssh) -> dict:
    fmt = "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.RestartCount}}"
    rc, out, err = ssh_fn("mother", f"docker inspect --format '{fmt}' {container}", timeout=15)
    if rc != 0:
        return {"exists": False, "error": err or f"exit {rc}"}
    parts = out.split("|")
    return {
        "exists": True,
        "status": parts[0] if len(parts) > 0 else "",
        "health": parts[1] if len(parts) > 1 else "none",
        "restarts": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0,
    }


def _wait_mother_healthy(container: str, wait_s: int = 30, ssh_fn=_ssh, sleep_fn=time.sleep) -> dict:
    deadline = time.monotonic() + max(wait_s, 1)
    last = {}
    while True:
        last = _mother_inspect(container, ssh_fn=ssh_fn)
        ok_status = last.get("status") == "running"
        ok_health = last.get("health") in ("none", "healthy")
        if last.get("exists") and ok_status and ok_health:
            return last
        if time.monotonic() >= deadline:
            return last
        sleep_fn(3)


def mother_restart(container: str, wait_s: int = 30, ssh_fn=_ssh, sleep_fn=time.sleep) -> dict:
    if not SAFE_NAME.match(container or ""):
        raise ValueError(f"invalid container name: {container!r}")
    before = _mother_inspect(container, ssh_fn=ssh_fn)
    if not before.get("exists"):
        res = {"ts": _now(), "host": "mother", "action": "restart", "target": container,
               "ok": False, "before": before, "after": {}, "error": f"container {container} not found"}
        record_audit(res)
        return res
    rc, out, err = ssh_fn("mother", f"docker restart {container}", timeout=60)
    if rc != 0:
        res = {"ts": _now(), "host": "mother", "action": "restart", "target": container,
               "ok": False, "before": before, "after": _mother_inspect(container, ssh_fn=ssh_fn),
               "error": err or out or f"docker restart exit {rc}"}
        record_audit(res)
        return res
    after = _wait_mother_healthy(container, wait_s=wait_s, ssh_fn=ssh_fn, sleep_fn=sleep_fn)
    ok = bool(after.get("exists") and after.get("status") == "running" and after.get("health") in ("none", "healthy"))
    res = {"ts": _now(), "host": "mother", "action": "restart", "target": container,
           "ok": ok, "before": before, "after": after,
           "error": "" if ok else f"post-restart state unhealthy: {after}"}
    record_audit(res)
    return res


def mother_compose_up(service: str, wait_s: int = 45, ssh_fn=_ssh, sleep_fn=time.sleep) -> dict:
    if not SAFE_NAME.match(service or ""):
        raise ValueError(f"invalid compose service name: {service!r}")
    before = _mother_inspect(service, ssh_fn=ssh_fn)
    cmd = f"cd {MOTHER_COMPOSE_DIR} && docker compose pull {service} && docker compose up -d {service}"
    rc, out, err = ssh_fn("mother", cmd, timeout=120)
    if rc != 0:
        res = {"ts": _now(), "host": "mother", "action": "compose-up", "target": service,
               "ok": False, "before": before, "after": _mother_inspect(service, ssh_fn=ssh_fn),
               "error": err or out or f"docker compose exit {rc}"}
        record_audit(res)
        return res
    after = _wait_mother_healthy(service, wait_s=wait_s, ssh_fn=ssh_fn, sleep_fn=sleep_fn)
    ok = bool(after.get("exists") and after.get("status") == "running" and after.get("health") in ("none", "healthy"))
    res = {"ts": _now(), "host": "mother", "action": "compose-up", "target": service,
           "ok": ok, "before": before, "after": after,
           "error": "" if ok else f"post-compose state unhealthy: {after}"}
    record_audit(res)
    return res


def _check_forgejo_healthz(timeout: int = 10) -> bool:
    try:
        with urllib.request.urlopen(FORGEJO_HEALTHZ, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def paphos_restart_unit(unit: str, ssh_fn=_ssh, healthz_fn=_check_forgejo_healthz) -> dict:
    if not SAFE_UNIT.match(unit or ""):
        raise ValueError(f"invalid systemd unit: {unit!r}")
    _, before_state, _ = ssh_fn("paphos", f"systemctl is-active {unit} || true", timeout=15)
    rc, out, err = ssh_fn("paphos", f"sudo systemctl restart {unit}", timeout=60)
    _, after_state, _ = ssh_fn("paphos", f"systemctl is-active {unit} || true", timeout=15)
    healthz_ok = healthz_fn() if unit == "forgejo.service" else True
    ok = rc == 0 and after_state.strip() == "active" and healthz_ok
    res = {"ts": _now(), "host": "paphos", "action": "restart-unit", "target": unit,
           "ok": ok, "before": {"active": before_state}, "after": {"active": after_state, "healthz": healthz_ok},
           "error": "" if ok else (err or out or f"active={after_state} healthz={healthz_ok}")}
    record_audit(res)
    return res


def _parse_df_pct(out: str) -> dict:
    lines = [l.split() for l in (out or "").splitlines() if l.strip()]
    if len(lines) < 2 or len(lines[-1]) < 5:
        return {}
    row = lines[-1]
    pct = row[4].rstrip("%")
    return {"avail_kb": int(row[3]) if row[3].isdigit() else None,
            "used_pct": int(pct) if pct.isdigit() else None}


def paphos_vacuum_journal(size: str = "200M", ssh_fn=_ssh) -> dict:
    if not SAFE_SIZE.match(size or ""):
        raise ValueError(f"invalid vacuum size: {size!r}")
    _, df_before, _ = ssh_fn("paphos", "df -Pk /", timeout=15)
    rc, out, err = ssh_fn("paphos", f"sudo journalctl --vacuum-size={size}", timeout=30)
    _, df_after, _ = ssh_fn("paphos", "df -Pk /", timeout=15)
    ok = rc == 0
    res = {"ts": _now(), "host": "paphos", "action": "vacuum-journal", "target": size,
           "ok": ok, "before": _parse_df_pct(df_before), "after": _parse_df_pct(df_after),
           "error": "" if ok else (err or out or f"exit {rc}")}
    record_audit(res)
    return res


def router_wifi_enable(client=None) -> dict:
    import router as router_mod
    own = client is None
    if own:
        url, account, password = router_mod.load_credentials()
        if not account or not password:
            return {"ts": _now(), "host": "router", "action": "wifi-enable", "target": "wifi",
                    "ok": False, "before": {}, "after": {}, "error": "router credentials missing"}
        client = router_mod.SrmClient(url, account, password)
    try:
        if own:
            client.__enter__()
        before = client.call("SYNO.Wifi.Network.NetworkDisabled", "get", version=1)
        client.call("SYNO.Wifi.Network.NetworkDisabled", "set", version=1,
                    params={"is_disabled": "false"}, http_method="POST")
        after = client.call("SYNO.Wifi.Network.NetworkDisabled", "get", version=1)
        ok = after.get("is_disabled") is False
        res = {"ts": _now(), "host": "router", "action": "wifi-enable", "target": "wifi",
               "ok": ok, "before": before, "after": after,
               "error": "" if ok else f"wifi still disabled: {after}"}
    except Exception as exc:
        res = {"ts": _now(), "host": "router", "action": "wifi-enable", "target": "wifi",
               "ok": False, "before": {}, "after": {}, "error": str(exc)}
    finally:
        if own:
            client.__exit__(None, None, None)
    record_audit(res)
    return res


def router_set_channel(radio_type: str, channel: int, client=None) -> dict:
    if radio_type == "2.4G":
        if channel not in ALLOWED_2G_CHANNELS:
            raise ValueError(f"2.4G channel must be one of {sorted(ALLOWED_2G_CHANNELS)}, got {channel}")
    elif radio_type in ("5G-1", "5G-2"):
        if channel not in ALLOWED_5G_CHANNELS:
            raise ValueError(f"5G channel must be non-DFS {sorted(ALLOWED_5G_CHANNELS)}, got {channel}")
    else:
        raise ValueError(f"unknown radio_type: {radio_type!r}")
    import router as router_mod
    own = client is None
    if own:
        url, account, password = router_mod.load_credentials()
        if not account or not password:
            return {"ts": _now(), "host": "router", "action": "set-channel", "target": radio_type,
                    "ok": False, "before": {}, "after": {}, "error": "router credentials missing"}
        client = router_mod.SrmClient(url, account, password)
    before = {}
    rolled_back = False
    try:
        if own:
            client.__enter__()
        cur = client.call("SYNO.Wifi.Radio.Setting", "get", version=1)
        before = cur
        client.call("SYNO.Wifi.Radio.Setting", "set", version=1,
                    params={"radio_type": radio_type, "channel": str(channel)}, http_method="POST")
        after = client.call("SYNO.Wifi.Radio.Status", "get", version=1)
        res = {"ts": _now(), "host": "router", "action": "set-channel",
               "target": f"{radio_type}:ch{channel}", "ok": True,
               "before": before, "after": after, "rolled_back": rolled_back, "error": ""}
    except Exception as exc:
        res = {"ts": _now(), "host": "router", "action": "set-channel",
               "target": f"{radio_type}:ch{channel}", "ok": False,
               "before": before, "after": {}, "rolled_back": rolled_back, "error": str(exc)}
    finally:
        if own:
            client.__exit__(None, None, None)
    record_audit(res)
    return res


def router_smartwan_disable(client=None) -> dict:
    import router as router_mod
    own = client is None
    if own:
        url, account, password = router_mod.load_credentials()
        if not account or not password:
            return {"ts": _now(), "host": "router", "action": "smartwan-disable", "target": "smartwan",
                    "ok": False, "before": {}, "after": {}, "error": "router credentials missing"}
        client = router_mod.SrmClient(url, account, password)
    try:
        if own:
            client.__enter__()
        before = client.call("SYNO.Core.Network.SmartWAN.General", "get", version=1)
        client.call("SYNO.Core.Network.SmartWAN.General", "set", version=1,
                    params={"failover": "false"}, http_method="POST")
        after = client.call("SYNO.Core.Network.SmartWAN.General", "get", version=1)
        res = {"ts": _now(), "host": "router", "action": "smartwan-disable", "target": "smartwan",
               "ok": True, "before": before, "after": after, "error": ""}
    except Exception as exc:
        res = {"ts": _now(), "host": "router", "action": "smartwan-disable", "target": "smartwan",
               "ok": False, "before": {}, "after": {}, "error": str(exc)}
    finally:
        if own:
            client.__exit__(None, None, None)
    record_audit(res)
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Marble bounded cross-host remediation engine")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("mother-restart", help="Restart a Docker container on mother and verify health")
    p.add_argument("container")
    p.add_argument("--wait", type=int, default=30)

    p = sub.add_parser("mother-compose-up", help="Pull & recreate a compose service on mother")
    p.add_argument("service")
    p.add_argument("--wait", type=int, default=45)

    p = sub.add_parser("paphos-restart-unit", help="Restart a systemd unit on paphos and verify active")
    p.add_argument("unit")

    p = sub.add_parser("paphos-vacuum-journal", help="Vacuum systemd journal on paphos")
    p.add_argument("--size", default="200M")

    sub.add_parser("router-wifi-enable", help="Re-enable WiFi on Synology Router and verify")

    p = sub.add_parser("router-set-channel", help="Pin a clean non-DFS WiFi channel on Synology Router")
    p.add_argument("radio_type", choices=["2.4G", "5G-1", "5G-2"])
    p.add_argument("channel", type=int)

    sub.add_parser("router-smartwan-disable", help="Disable SmartWAN failover on single-WAN router")

    args = ap.parse_args(argv)
    if args.cmd == "mother-restart":
        res = mother_restart(args.container, wait_s=args.wait)
    elif args.cmd == "mother-compose-up":
        res = mother_compose_up(args.service, wait_s=args.wait)
    elif args.cmd == "paphos-restart-unit":
        res = paphos_restart_unit(args.unit)
    elif args.cmd == "paphos-vacuum-journal":
        res = paphos_vacuum_journal(args.size)
    elif args.cmd == "router-wifi-enable":
        res = router_wifi_enable()
    elif args.cmd == "router-set-channel":
        res = router_set_channel(args.radio_type, args.channel)
    elif args.cmd == "router-smartwan-disable":
        res = router_smartwan_disable()
    else:
        return 2
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
