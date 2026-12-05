#!/usr/bin/env python3
"""Porkbun AI Agent API v3 client with built-in dryRun and spend guardrails (Phase 12)."""
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
API_BASE = "https://api.porkbun.com/api/json/v3"
BILLABLE_OR_DESTRUCTIVE = frozenset({
    "domain/create",
    "domain/renew",
    "domain/transfer",
    "dns/delete",
    "dns/deleteByNameType",
})
DEFAULT_SPEND_CAP_USD = 100.0
RENEWAL_WARN_DAYS = 30


class GuardrailBlocked(RuntimeError):
    """Raised when a billable or destructive Porkbun call lacks dryRun or owner confirmation."""


def call_api(endpoint, payload=None, *, api_key=None, secret_key=None,
             dry_run=True, owner_confirmed=False, estimated_usd=0.0,
             spend_cap_usd=DEFAULT_SPEND_CAP_USD, transport=None):
    ep = endpoint.lstrip("/")
    if ep in BILLABLE_OR_DESTRUCTIVE:
        if estimated_usd > spend_cap_usd:
            raise GuardrailBlocked(f"{ep} estimated ${estimated_usd:.2f} exceeds cap ${spend_cap_usd:.2f}")
        if not dry_run and not owner_confirmed:
            raise GuardrailBlocked(f"{ep} is billable/destructive: run dryRun=True or obtain Tao's chat confirmation first")

    body = dict(payload or {})
    def _secret(env_name, path):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
        sp = Path(path)
        return sp.read_text(encoding="utf-8").strip() if sp.exists() else ""

    body["apikey"] = api_key or _secret("PORKBUN_API_KEY", "/run/secrets/factory_porkbun_api_key")
    body["secretapikey"] = secret_key or _secret("PORKBUN_SECRET_API_KEY", "/run/secrets/factory_porkbun_secret_api_key")
    if ep in BILLABLE_OR_DESTRUCTIVE and dry_run:
        body["dryRun"] = True

    if transport is not None:
        return transport(f"{API_BASE}/{ep}", body)

    req = urllib.request.Request(
        f"{API_BASE}/{ep}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25) as res:
        return json.loads(res.read().decode())


def check_renewals(domains, now=None, warn_days=RENEWAL_WARN_DAYS):
    """Flag Porkbun domains expiring within warn_days."""
    now = now or datetime.now(timezone.utc)
    alerts = []
    for d in domains or []:
        exp = d.get("expireDate")
        if not exp:
            continue
        try:
            dt = datetime.fromisoformat(exp.replace(" ", "T")).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        days_left = (dt - now).days
        if days_left <= warn_days:
            alerts.append({
                "domain": d.get("domain"),
                "expireDate": exp,
                "days_left": days_left,
                "autoRenew": str(d.get("autoRenew", "0")) == "1",
            })
    return alerts
