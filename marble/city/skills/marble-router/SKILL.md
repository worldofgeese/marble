---
name: marble-router
description: Diagnose and actively manage the homelab Synology Router (SRM at 192.168.99.1) via its WebAPI using assets/steps/router.py. Load whenever investigating WAN/DNS/WiFi/NTP/DFS issues or tuning router configuration.
---

# Marble Synology Router (SRM) Management Skill

You have sovereign reach over the homelab Synology Router (`http://192.168.99.1:8000`, SRM WebAPI) per ADR-0007 and ADR-0009.

## Credentials (never hardcode or log)
- Loaded automatically by `assets/steps/router.py` from `/srv/marble/state/router.env` (`SRM_URL`, `SRM_ACCOUNT`, `SRM_PASSWORD`) or `/run/secrets/marble_router_srm_*`.
- Never print `SRM_PASSWORD` or `_sid` into commits, issues, or Telegram Reports.

## Commands (run inside the Marble city)
```bash
# Unauthenticated reachability check:
python3 /srv/marble/city/assets/steps/router.py probe

# Full authenticated diagnostics (system, WAN/double-NAT, ConnectionStatus, gateway/public ping, WiFi, DFS radios):
python3 /srv/marble/city/assets/steps/router.py diag

# Re-enable WiFi if disabled:
python3 /srv/marble/city/assets/steps/router.py set-wifi --enable

# Call any SRM WebAPI method directly (auto-resolves obfuscated entry.cgi path & passes _sid):
python3 /srv/marble/city/assets/steps/router.py api SYNO.Core.Network.SmartWAN.General get
```

## Critical SRM WebAPI Quirks (handled automatically by `router.py`)
1. Login MUST be `POST /webapi/auth.cgi` with `api=SYNO.API.Auth`, `version=3`, `session=SRM`, `format=cookie`, `enable_syno_token=yes`.
2. Every subsequent request MUST pass `&_sid=<sid>` (omitting it returns error `119`).
3. Entry paths are obfuscated (`______..._entry.cgi`); always resolve via `SYNO.API.Info?query=all`.
4. `SYNO.Core.Network.Tool` `ping_start` requires `target` as a JSON string (`"8.8.8.8"`); error `4360` means unreachable.
5. Always log out when finished (`SrmClient` context manager handles this in `finally`).

## Diagnostic & Tuning Playbook (RT2600ac / SRM)
- **WiFi up + gateway pingable + public DNS (`1.1.1.1`/`8.8.8.8`) unreachable**: upstream ISP / ONT issue. If WAN IP is private (`10.x`, `172.16-31.x`, `192.168.x`), ONT is double-NATting — flag for bridge mode.
- **Clock skew > 120s**: usually a symptom of lost WAN/NTP; verify `pool.ntp.org` once WAN recovers.
- **5 GHz on DFS channel (52–144)**: radar detection causes silent drops — pin non-DFS **36/40/44/48** or **149/153/157/161** at **80 MHz**.
- **2.4 GHz**: pin channel **1, 6, or 11** at **20 MHz** only.
- **SmartWAN failover**: disable if there is no second WAN so health checks do not flap.
