#!/usr/bin/env python3
"""Synology Router (SRM) WebAPI client, survey probe, and management CLI
(ADR-0009, bead home-manager-832c.16.6).

Implements all SRM WebAPI quirks documented in synology-router-diag:
- Login MUST be POST to /webapi/auth.cgi with enable_syno_token=yes,
  api=SYNO.API.Auth, version=3, session=SRM, format=cookie.
- Pass _sid=<sid> on every subsequent call (omitting it -> error 119).
- Resolve each API's entry path dynamically from SYNO.API.Info?query=all
  (most SRM APIs route through an obfuscated ______..._entry.cgi).
- ping_start takes target as a JSON string ("8.8.8.8"); success = route exists,
  error 4360 = unreachable.
- Always logs out in finally so SRM sessions never leak.

Credentials (never committed):
- Environment: SRM_URL (default http://192.168.99.1:8000), SRM_ACCOUNT, SRM_PASSWORD
- Or /srv/marble/state/router.env (KEY=VALUE lines, mode 0600)
- Or /run/secrets/marble_router_srm_{url,account,password}
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, available_timezones
from pathlib import Path

HOST = "router"
DEFAULT_URL = "http://192.168.99.1:8000"
DEFAULT_ENV_FILE = Path("/srv/marble/state/router.env")
SECRETS_DIR = Path("/run/secrets")
DFS_CHANNELS = set(range(52, 145))
CLOCK_SKEW_LIMIT_S = 120


class SrmError(RuntimeError):
    """SRM WebAPI call failed."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def load_credentials(env_file=None, secrets_dir=None) -> tuple[str, str, str]:
    """Return (url, account, password) from env, router.env, or Podman secrets."""
    url = os.environ.get("SRM_URL", "").strip()
    account = os.environ.get("SRM_ACCOUNT", "").strip()
    password = os.environ.get("SRM_PASSWORD", "").strip()

    ef = Path(env_file) if env_file is not None else Path(os.environ.get("MARBLE_ROUTER_ENV") or DEFAULT_ENV_FILE)
    if ef.is_file():
        try:
            for raw in ef.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k == "SRM_URL" and not url:
                    url = v
                elif k == "SRM_ACCOUNT" and not account:
                    account = v
                elif k == "SRM_PASSWORD" and not password:
                    password = v
        except OSError:
            pass

    sdir = Path(secrets_dir) if secrets_dir is not None else SECRETS_DIR
    for name, current in (("marble_router_srm_url", "url"),
                          ("marble_router_srm_account", "account"),
                          ("marble_router_srm_password", "password")):
        p = sdir / name
        if p.is_file():
            try:
                val = p.read_text(encoding="utf-8").strip()
            except OSError:
                val = ""
            if current == "url" and not url:
                url = val
            elif current == "account" and not account:
                account = val
            elif current == "password" and not password:
                password = val

    return (url or DEFAULT_URL).rstrip("/"), account, password


def is_private_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address((addr or "").strip())
        return ip.is_private
    except ValueError:
        return False


def _ssl_context(url: str):
    if url.lower().startswith("https://"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


class SrmClient:
    """Minimal stdlib Synology SRM WebAPI client."""

    def __init__(self, url: str, account: str, password: str, timeout: int = 12, opener=None):
        self.url = url.rstrip("/")
        self.account = account
        self.password = password
        self.timeout = timeout
        self._opener = opener
        self._ssl = _ssl_context(self.url)
        self.sid: str | None = None
        self.syno_token: str | None = None
        self.api_info: dict[str, dict] = {}

    def _http(self, path: str, params: dict | None = None, method: str = "GET") -> dict:
        params = dict(params or {})
        if self.sid and "_sid" not in params:
            params["_sid"] = self.sid
        headers = {}
        if self.syno_token:
            headers["X-SYNO-TOKEN"] = self.syno_token
        encoded = urllib.parse.urlencode(params)
        full = f"{self.url}/webapi/{path.lstrip('/')}"
        if method.upper() == "POST":
            req = urllib.request.Request(full, data=encoded.encode("utf-8"), headers=headers, method="POST")
        else:
            req = urllib.request.Request(f"{full}?{encoded}" if encoded else full, headers=headers, method="GET")
        try:
            if self._opener is not None:
                raw = self._opener(req, self.timeout)
            else:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SrmError(f"HTTP error calling {path}: {exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise SrmError(f"Invalid JSON from {path}: {raw[:120]}") from exc
        if not isinstance(data, dict):
            raise SrmError(f"Unexpected non-object response from {path}")
        if not data.get("success"):
            code = (data.get("error") or {}).get("code")
            raise SrmError(f"SRM API error {code} on {params.get('api', path)}", code=code)
        return data.get("data") or {}

    def discover(self) -> dict[str, dict]:
        self.api_info = self._http("query.cgi", {
            "api": "SYNO.API.Info", "version": 1, "method": "query", "query": "all",
        })
        return self.api_info

    def login(self) -> str:
        data = self._http("auth.cgi", {
            "api": "SYNO.API.Auth",
            "version": 3,
            "method": "login",
            "account": self.account,
            "passwd": self.password,
            "session": "SRM",
            "format": "cookie",
            "enable_syno_token": "yes",
        }, method="POST")
        self.sid = str(data.get("sid") or "")
        self.syno_token = str(data.get("synotoken") or "") or None
        if not self.sid:
            raise SrmError("Login succeeded without returning sid")
        return self.sid

    def logout(self) -> None:
        if not self.sid:
            return
        try:
            self._http("auth.cgi", {
                "api": "SYNO.API.Auth", "version": 3, "method": "logout", "session": "SRM",
            })
        except SrmError:
            pass
        finally:
            self.sid = None
            self.syno_token = None

    def call(self, api: str, method: str, version: int | None = None,
             params: dict | None = None, http_method: str = "GET") -> dict:
        if not self.api_info:
            self.discover()
        info = self.api_info.get(api)
        if not info:
            raise SrmError(f"API {api} not advertised by SRM")
        path = info.get("path") or "entry.cgi"
        ver = version if version is not None else int(info.get("maxVersion") or 1)
        payload = {"api": api, "version": ver, "method": method}
        if params:
            payload.update(params)
        return self._http(path, payload, method=http_method)

    def __enter__(self) -> "SrmClient":
        self.discover()
        self.login()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.logout()


def probe_unauthenticated(url: str = DEFAULT_URL, timeout: int = 5, opener=None) -> dict:
    """Check if the router SRM WebAPI responds even without credentials."""
    cli = SrmClient(url, "", "", timeout=timeout, opener=opener)
    try:
        info = cli._http("query.cgi", {
            "api": "SYNO.API.Info", "version": 1, "method": "query", "query": "SYNO.API.Auth",
        })
        return {"reachable": True, "url": cli.url, "auth_api": info.get("SYNO.API.Auth") or {}}
    except SrmError as exc:
        return {"reachable": False, "url": cli.url, "error": str(exc)}


def collect(client_factory=None, env_file=None, secrets_dir=None, now: datetime | None = None) -> dict:
    """Collect a structured health & configuration snapshot from the Synology Router."""
    now = now or datetime.now(timezone.utc)
    url, account, password = load_credentials(env_file=env_file, secrets_dir=secrets_dir)
    if not account or not password:
        probe = probe_unauthenticated(url)
        return {
            "host": HOST,
            "url": url,
            "configured": False,
            "reached": bool(probe.get("reachable")),
            "error": "" if probe.get("reachable") else probe.get("error", ""),
            "note": "SRM credentials not provisioned yet (/srv/marble/state/router.env)",
        }

    factory = client_factory or (lambda u, a, p: SrmClient(u, a, p))
    result: dict = {
        "host": HOST,
        "url": url,
        "configured": True,
        "reached": False,
        "system": {},
        "network": {},
        "connection": {},
        "ping": {},
        "wifi": {},
        "radios": [],
        "syslog": [],
        "errors": [],
    }
    try:
        with factory(url, account, password) as cli:
            result["reached"] = True
            for key, fn in (
                ("system", lambda: cli.call("SYNO.Core.System", "info", version=1)),
                ("network", lambda: cli.call("SYNO.Core.Network", "get", version=1)),
                ("connection", lambda: cli.call("SYNO.Core.Network.Router.ConnectionStatus", "get", version=1)),
                ("wifi", lambda: cli.call("SYNO.Wifi.Network.NetworkDisabled", "get", version=1)),
                ("radios_raw", lambda: cli.call("SYNO.Wifi.Radio.Status", "get", version=1)),
            ):
                try:
                    data = fn()
                    if key == "radios_raw":
                        radios = data.get("status_list") or data.get("radios") or data.get("radio_list") or data.get("list") or (data if isinstance(data, list) else [])
                        result["radios"] = radios if isinstance(radios, list) else []
                    else:
                        result[key] = data
                except SrmError as exc:
                    result["errors"].append(f"{key}: {exc}")

            # Clock skew check if router returns time/ntp info (respecting system.time_zone)
            rtime = result["system"].get("time") or result["system"].get("system_time")
            tz_name = str(result["system"].get("time_zone") or "").strip()
            tzinfo = timezone.utc
            if tz_name:
                try:
                    tzinfo = ZoneInfo(tz_name)
                except Exception:
                    suffix = f"/{tz_name.replace(' ', '_')}"
                    matches = sorted(z for z in available_timezones() if z.endswith(suffix))
                    if matches:
                        try:
                            tzinfo = ZoneInfo(matches[0])
                        except Exception:  # noqa: BLE001 - UTC stays
                            print(f"router: time zone {tz_name!r} unknown; reading the clock as UTC",
                                  file=sys.stderr)
            if isinstance(rtime, str) and rtime:
                try:
                    dt = datetime.fromisoformat(rtime.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tzinfo)
                    result["clock_skew_s"] = round(abs((now - dt.astimezone(timezone.utc)).total_seconds()), 1)
                except ValueError:
                    pass

            # WAN private-IP / double-NAT check
            wan_ip = str(result["network"].get("wan_ip") or result["network"].get("ip") or (result["network"].get("gateway_info") or {}).get("ip") or (result["connection"].get("ipv4") or {}).get("ip") or "")
            if wan_ip:
                result["double_nat"] = is_private_ip(wan_ip)

            # Gateway vs public ping check
            gw = str(result["network"].get("gateway") or "")
            targets = [t for t in (gw, "1.1.1.1", "8.8.8.8") if t]
            for tgt in targets:
                try:
                    cli.call("SYNO.Core.Network.Tool", "ping_start", version=1,
                             params={"target": json.dumps(tgt), "count": 1})
                    result["ping"][tgt] = True
                except SrmError as exc:
                    result["ping"][tgt] = False if exc.code == 4360 else None
    except SrmError as exc:
        result["error"] = str(exc)
    return result


def findings(data: dict) -> list[str]:
    """Derive actionable findings from a router survey record."""
    if not data or not data.get("configured"):
        return []
    out: list[str] = []
    if not data.get("reached"):
        out.append(f"Synology router at {data.get('url', DEFAULT_URL)} unreachable: {data.get('error', 'unknown')}")
        return out
    conn = data.get("connection") or {}
    ipv4_obj = conn.get("ipv4") if isinstance(conn.get("ipv4"), dict) else {}
    ipv4 = str(conn.get("ipv4_status") or ipv4_obj.get("conn_status") or conn.get("conn_status") or "").lower()
    if ipv4 and ipv4 not in ("connected", "normal", "ok", "up", "online"):
        out.append(f"Router WAN IPv4 status is {ipv4!r}")
    if (data.get("wifi") or {}).get("is_disabled") is True:
        out.append("Router WiFi is disabled (is_disabled=true)")
    skew = data.get("clock_skew_s")
    if isinstance(skew, (int, float)) and skew > CLOCK_SKEW_LIMIT_S:
        out.append(f"Router clock skew is {int(skew)}s (NTP may be unsynced)")
    for radio in data.get("radios") or []:
        if not isinstance(radio, dict):
            continue
        ch = radio.get("channel")
        band = str(radio.get("radio_type") or radio.get("band") or radio.get("name") or "5GHz")
        if isinstance(ch, int) and ch in DFS_CHANNELS:
            out.append(f"Router radio {band} is parked on DFS channel {ch} (pin non-DFS 36-48 or 149-161)")
    ping = data.get("ping") or {}
    gw = str((data.get("network") or {}).get("gateway") or "")
    if gw and ping.get(gw) is False:
        out.append(f"Router cannot ping upstream gateway {gw}")
    elif ping.get("1.1.1.1") is False and ping.get("8.8.8.8") is False:
        out.append("Router cannot ping public DNS (1.1.1.1 and 8.8.8.8 both failed)")
    return out


def lines(data: dict | None, issue_url=None) -> list[str]:
    """Human-readable summary lines for survey output and Report."""
    if not data:
        return ["router: not surveyed this pass."]
    if not data.get("configured"):
        status = "reachable (awaiting credentials in /srv/marble/state/router.env)" if data.get("reached") else "unreachable"
        return [f"router ({data.get('url', DEFAULT_URL)}): {status}."]
    if not data.get("reached"):
        return [f"router ({data.get('url', DEFAULT_URL)}): unreachable ({data.get('error', 'error')})."]
    sysinfo = data.get("system") or {}
    model = sysinfo.get("model") or "Synology SRM"
    ver = sysinfo.get("version_string") or sysinfo.get("firmware_ver") or "unknown"
    out = [f"router ({model}, SRM {ver}): reachable at {data.get('url')}."]
    for f in data.get("findings") or []:
        text = f.get("text") if isinstance(f, dict) else str(f)
        issue = f.get("issue") if isinstance(f, dict) else None
        suffix = f" ({issue_url(issue)})" if (issue and issue_url) else ""
        out.append(f"  - {text}{suffix}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Synology Router (SRM) diagnostics and management CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="Unauthenticated WebAPI reachability probe")
    sub.add_parser("diag", help="Full authenticated diagnostics and findings (JSON)")
    p_wifi = sub.add_parser("set-wifi", help="Enable or disable router WiFi")
    p_wifi.add_argument("--enable", action="store_true", help="Enable WiFi (is_disabled=false)")
    p_wifi.add_argument("--disable", action="store_true", help="Disable WiFi (is_disabled=true)")
    p_api = sub.add_parser("api", help="Invoke an arbitrary SRM WebAPI method (ADR-0007)")
    p_api.add_argument("api_name", help="e.g. SYNO.Core.System")
    p_api.add_argument("method", help="e.g. info, get, set")
    p_api.add_argument("--version", type=int, default=None)
    p_api.add_argument("--post", action="store_true")
    p_api.add_argument("--param", action="append", default=[], help="key=value")
    args = ap.parse_args(argv)

    if args.cmd == "probe":
        url, _, _ = load_credentials()
        print(json.dumps(probe_unauthenticated(url), indent=2))
        return 0
    if args.cmd == "diag":
        data = collect()
        data["findings"] = findings(data)
        print(json.dumps(data, indent=2))
        return 0 if data.get("reached") or not data.get("configured") else 1

    url, account, password = load_credentials()
    if not account or not password:
        print("router: credentials not configured in /srv/marble/state/router.env", file=sys.stderr)
        return 2
    with SrmClient(url, account, password) as cli:
        if args.cmd == "set-wifi":
            if args.enable == args.disable:
                print("Specify exactly one of --enable or --disable", file=sys.stderr)
                return 2
            res = cli.call("SYNO.Wifi.Network.NetworkDisabled", "set", version=1,
                           params={"is_disabled": "false" if args.enable else "true"},
                           http_method="POST")
            print(json.dumps(res, indent=2))
            return 0
        if args.cmd == "api":
            params = {}
            for item in args.param:
                k, _, v = item.partition("=")
                params[k] = v
            res = cli.call(args.api_name, args.method, version=args.version,
                           params=params, http_method="POST" if args.post else "GET")
            print(json.dumps(res, indent=2))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
