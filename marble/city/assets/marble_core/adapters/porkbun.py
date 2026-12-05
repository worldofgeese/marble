"""Porkbun API v3 adapter backed by SecretStorePort + pure domain guardrails."""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Callable, Dict

from ..domain.domains import (
    BILLABLE_OR_DESTRUCTIVE,
    DEFAULT_SPEND_CAP_USD,
    enforce_porkbun_guardrail,
)
from ..ports.domains import RegistrarPort
from ..ports.secrets import SecretStorePort

API_BASE = "https://api.porkbun.com/api/json/v3"


class PorkbunAdapter(RegistrarPort):
    def __init__(
        self,
        secrets: SecretStorePort,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        transport: Callable[[str, dict], dict] | None = None,
        spend_cap_usd: float = DEFAULT_SPEND_CAP_USD,
    ) -> None:
        self._secrets = secrets
        self._api_key = api_key
        self._secret_key = secret_key
        self._transport = transport
        self._spend_cap_usd = spend_cap_usd

    def call(
        self,
        endpoint: str,
        payload: Dict[str, Any] | None = None,
        *,
        dry_run: bool = True,
        owner_confirmed: bool = False,
        estimated_usd: float = 0.0,
    ) -> Dict[str, Any]:
        ep = enforce_porkbun_guardrail(
            endpoint,
            dry_run=dry_run,
            owner_confirmed=owner_confirmed,
            estimated_usd=estimated_usd,
            spend_cap_usd=self._spend_cap_usd,
        )
        body = dict(payload or {})
        body["apikey"] = self._api_key or (
            self._secrets.get("factory_porkbun_api_key", env_var="PORKBUN_API_KEY") or ""
        )
        body["secretapikey"] = self._secret_key or (
            self._secrets.get("factory_porkbun_secret_api_key", env_var="PORKBUN_SECRET_API_KEY") or ""
        )
        if ep in BILLABLE_OR_DESTRUCTIVE and dry_run:
            body["dryRun"] = True

        url = f"{API_BASE}/{ep}"
        if self._transport is not None:
            return self._transport(url, body)

        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=25) as res:
            return json.loads(res.read().decode())
