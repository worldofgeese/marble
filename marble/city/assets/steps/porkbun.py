#!/usr/bin/env python3
"""Porkbun AI Agent API v3 client with built-in dryRun and spend guardrails (Phase 12)."""
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
_ASSETS_DIR = str(Path(__file__).resolve().parents[1])
if _ASSETS_DIR not in sys.path:
    sys.path.insert(0, _ASSETS_DIR)
from marble_core.domain.domains import (
    BILLABLE_OR_DESTRUCTIVE,
    DEFAULT_SPEND_CAP_USD,
    RENEWAL_WARN_DAYS,
    GuardrailBlocked,
)
from marble_core.adapters.porkbun import API_BASE, PorkbunAdapter
from marble_core.adapters.secrets_fs import FsSecretStore


def call_api(endpoint, payload=None, *, api_key=None, secret_key=None,
             dry_run=True, owner_confirmed=False, estimated_usd=0.0,
             spend_cap_usd=DEFAULT_SPEND_CAP_USD, transport=None):
    adapter = PorkbunAdapter(
        FsSecretStore(),
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
        spend_cap_usd=spend_cap_usd,
    )
    return adapter.call(
        endpoint,
        payload,
        dry_run=dry_run,
        owner_confirmed=owner_confirmed,
        estimated_usd=estimated_usd,
    )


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
