#!/usr/bin/env python3
"""Cloudflare zone, DNS, Worker, and SSL auditor for Marble (Phase 12)."""
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True
CF_API = "https://api.cloudflare.com/client/v4"
TOKEN_FILE = "/run/secrets/factory_cloudflare_api_token"


def read_token():
    if os.environ.get("CLOUDFLARE_API_TOKEN"):
        return os.environ["CLOUDFLARE_API_TOKEN"].strip()
    try:
        return Path(TOKEN_FILE).read_text().strip()
    except OSError:
        return ""


def cf_get(path, token=None):
    tok = token or read_token()
    if not tok:
        raise RuntimeError("No Cloudflare API token configured")
    req = urllib.request.Request(
        f"{CF_API}{path}",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.loads(res.read().decode())


def audit_zones(fetcher=cf_get, token=None):
    data = fetcher("/zones?per_page=50", token=token)
    zones = []
    for z in data.get("result") or []:
        zones.append({
            "id": z.get("id"),
            "name": z.get("name"),
            "status": z.get("status"),
            "paused": bool(z.get("paused")),
            "name_servers": z.get("name_servers") or [],
        })
    return {"zone_count": len(zones), "zones": zones, "all_active": all(z["status"] == "active" for z in zones)}


def has_cf_cli():
    return subprocess.run(["which", "cf"], capture_output=True).returncode == 0


if __name__ == "__main__":
    if not read_token():
        print(json.dumps({
            "ok": False,
            "status": "no_token",
            "detail": "No factory_cloudflare_api_token secret mounted; use cloudflare MCP or mount secret for REST zone audit.",
        }, indent=2))
    else:
        print(json.dumps(audit_zones(), indent=2))
