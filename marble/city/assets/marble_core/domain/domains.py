"""Pure domain logic for DNS/domain registrar guardrails and renewal alerts.

Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations

from datetime import datetime, timezone

BILLABLE_OR_DESTRUCTIVE: frozenset[str] = frozenset({
    "domain/create",
    "domain/renew",
    "domain/transfer",
    "dns/delete",
    "dns/deleteByNameType",
})
DEFAULT_SPEND_CAP_USD: float = 100.0
RENEWAL_WARN_DAYS: int = 30


class GuardrailBlocked(RuntimeError):
    """Raised when a billable or destructive registrar call lacks dryRun or owner confirmation."""


def enforce_porkbun_guardrail(
    endpoint: str,
    *,
    dry_run: bool = True,
    owner_confirmed: bool = False,
    estimated_usd: float = 0.0,
    spend_cap_usd: float = DEFAULT_SPEND_CAP_USD,
) -> str:
    """Return normalized endpoint or raise GuardrailBlocked if policy forbids the call."""
    ep = endpoint.lstrip("/")
    if ep in BILLABLE_OR_DESTRUCTIVE:
        if estimated_usd > spend_cap_usd:
            raise GuardrailBlocked(
                f"{ep} estimated ${estimated_usd:.2f} exceeds cap ${spend_cap_usd:.2f}"
            )
        if not dry_run and not owner_confirmed:
            raise GuardrailBlocked(
                f"{ep} is billable/destructive: run dryRun=True or obtain Tao's chat confirmation first"
            )
    return ep


def domains_expiring_within(
    domains: list[dict],
    warn_days: int = RENEWAL_WARN_DAYS,
    now: datetime | None = None,
) -> list[dict]:
    """Filter domain dicts whose expireDate falls within warn_days of now."""
    ref = now or datetime.now(timezone.utc)
    expiring: list[dict] = []
    for d in domains:
        raw = str(d.get("expireDate") or "").strip()
        if not raw:
            continue
        try:
            exp = datetime.fromisoformat(raw.replace(" ", "T"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        days_left = (exp - ref).days
        if days_left <= warn_days:
            expiring.append(dict(d, days_left=days_left))
    return sorted(expiring, key=lambda x: x["days_left"])
