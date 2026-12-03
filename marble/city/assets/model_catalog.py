#!/usr/bin/env python3
"""Discover the models each free connection serves, with a per-provider TTL
(bead home-manager-832c.10.11).

The ranking order needs to know which models exist, not which cost something:
the free-only check reads the cost metadata at pick time (docs/adr/0003). This
script asks the gateway's dashboard for its model map and keeps the answer in
/srv/marble/state/models/catalog.json, one block per provider. A provider is
re-read only when its block is older than TTL_HOURS, unanswered, or was last
asked more than RETRY_MINUTES ago; a provider that fails keeps the models the
previous block held, so an outage never empties the ranking or the combo.

Only when the gateway's block for a provider is stale (or absent) does this
script ask that provider's own models endpoint; its answer can fill the block,
never retire a model. Retirement needs the gateway to answer: a model missing
from a provider the gateway listed is moved to `retired` with the day it went,
and a model that comes back is un-retired. A provider with no such endpoint
(cloudflare-ai) has nothing to ask: its block records the check with source
`allowlist`, so a fixed list never keeps the catalog stale.

    model_catalog.py               refresh the catalog
    model_catalog.py --check       fetch, then diff against the stored catalog
    model_catalog.py --status      report the stored catalog's freshness

Exit codes:

    0   every provider answered / the catalog is current
    1   a provider did not answer (a retry is due)
    75  the gateway, the dashboard login or the state directory failed: nothing
    78  the definitions, the allowlist or the stored catalog is unusable

No credential is ever printed or written: a credential only becomes the value
of one request header or one query parameter, and an error carries the status
code alone (docs/adr/0003).
"""
import importlib.util
import json
import os
import sys
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# assets/exitcodes.py: the one exit-code contract (bead home-manager-832c.11.16).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
from exitcodes import EX_CONFIG, EX_TEMPFAIL  # noqa: E402

sys.dont_write_bytecode = True  # no __pycache__ in the city

ASSETS = Path(__file__).resolve().parent
DEFS_FILE = ASSETS / "omniroute-free.json"
STATE = Path(os.environ.get("MARBLE_MODEL_STATE") or "/srv/marble/state/models")
CATALOG_FILE = STATE / "catalog.json"
SECRETS = Path("/run/secrets")
TTL_HOURS = 72
RETRY_MINUTES = 15
SCHEMA = 1
# The dashboard route that carries cost metadata first; the older route answers
# on this build too, so a 404 on the first is not a failure.
GATEWAY_ROUTES = ("/api/pricing/models", "/api/free-models")
GATEWAY_ALIASES = {"kg": "kilo-gateway", "cf": "cloudflare-ai"}
# A provider's own listing, for when the gateway's block is stale. `auth` says
# where the credential goes; `strip` removes the upstream's own prefix.
UPSTREAM = {
    "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/models",
               "auth": "query", "strip": "models/"},
    "groq": {"url": "https://api.groq.com/openai/v1/models", "auth": "bearer"},
    "nvidia": {"url": "https://integrate.api.nvidia.com/v1/models", "auth": "bearer"},
    "cohere": {"url": "https://api.cohere.com/v1/models", "auth": "bearer"},
    "kilo-gateway": {"url": "https://api.kilo.ai/api/gateway/models", "auth": "bearer"},
}
# The source of a provider block nothing can list: neither the gateway's model
# map nor an UPSTREAM endpoint names its models, so its allowlist entry is the
# whole, fixed list and a check can only record that it was looked at.
UNLISTED = "allowlist"


class Unusable(Exception):
    """An input this script refuses to guess about (exit 78)."""


def applier():
    """omniroute-free.py holds the one dashboard client; reuse it, don't copy it."""
    if "omniroute_free" in sys.modules:
        return sys.modules["omniroute_free"]
    spec = importlib.util.spec_from_file_location("omniroute_free",
                                                 ASSETS / "omniroute-free.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["omniroute_free"] = module
    return module


def now_utc():
    return datetime.now(timezone.utc)


def stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, what):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Unusable(f"{what} {path}: {e}") from e


def read_optional(path, what):
    path = Path(path)
    return read_json(path, what) if path.exists() else {}


def _ids(block):
    """Model ids from a `{models: [...]}` block, a bare list, or a wrapper."""
    models = block.get("models") if isinstance(block, dict) else block
    out = []
    for item in models or []:
        if isinstance(item, str):
            out.append(item[len("models/"):] if item.startswith("models/") else item)
        elif isinstance(item, dict):
            name = item.get("id") or item.get("name") or item.get("model")
            if isinstance(name, str):
                out.append(name[len("models/"):] if name.startswith("models/") else name)
    return out


def parse_gateway(payload):
    """provider -> model ids from either dashboard route; None when unreadable."""
    if not isinstance(payload, dict):
        return None
    found = {}
    for key in ("providers", "data"):
        inner = payload.get(key)
        if isinstance(inner, dict):
            found = {name: _ids(block) for name, block in inner.items()
                     if not name.startswith("_")}
            break
        if isinstance(inner, list):
            grouped = {}
            for item in inner:
                if isinstance(item, dict) and isinstance(item.get("provider"), str):
                    grouped.setdefault(item["provider"], []).extend(_ids(item))
            if grouped:
                found = grouped
                break
    if not found:
        found = {name: _ids(block) for name, block in payload.items()
                 if not name.startswith("_") and isinstance(block, (dict, list))}
    if not found:
        return None
    normalized = {}
    for name, models in found.items():
        canon = GATEWAY_ALIASES.get(name, name)
        bucket = normalized.setdefault(canon, [])
        for m in models:
            if m not in bucket:
                bucket.append(m)
    return normalized or None


def has_cost(payload):
    """True when the route reported cost metadata, so a free-only check can read it."""
    for block in (payload or {}).values():
        if not isinstance(block, dict):
            continue
        for model in block.get("models") or []:
            if isinstance(model, dict) and (model.get("cost") or model.get("pricing")):
                return True
    return False


def fetch_gateway(api, of):
    """(route, provider map, cost metadata present) or None when no route answers."""
    for route in GATEWAY_ROUTES:
        status, payload = of.request(f"{api.base}{route}", timeout=of.SHORT_TIMEOUT,
                                     opener=api.opener)
        if status != 200:
            continue
        parsed = parse_gateway(payload)
        if parsed is not None:
            return route, parsed, has_cost(payload)
    return None


def fetch_upstream(provider, secret_name, of, secrets=SECRETS):
    """A provider's own model list; ('upstream', ids) or (None, reason)."""
    spec = UPSTREAM.get(provider)
    if spec is None:
        return None, "no upstream endpoint known"
    if not secret_name:
        return None, "no credential for the upstream"
    try:
        key = of.read_secret(secret_name, secrets)
    except OSError:
        return None, "no credential mounted"
    url, headers = spec["url"], {"Accept": "application/json"}
    if spec["auth"] == "query":
        url += "?" + urllib.parse.urlencode({"key": key})
    else:
        headers["Authorization"] = f"Bearer {key}"
    try:
        status, payload = of.request(url, headers=headers, timeout=of.SHORT_TIMEOUT)
    except of.Unreachable:
        return None, "upstream unreachable"
    if status != 200:
        return None, f"upstream answered {status}"
    if isinstance(payload, dict) and isinstance(payload.get("data"), (list, dict)):
        payload = payload["data"]
    ids = _ids(payload)
    if not ids:
        return None, "upstream listed nothing"
    strip = spec.get("strip")
    if strip:
        ids = [i[len(strip):] if i.startswith(strip) else i for i in ids]
    return ids, None


def advance(checked, moment, hours):
    try:
        then = datetime.strptime(checked, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return True
    return moment - then > timedelta(hours=hours)


def merge(previous, gateway, route, moment, retry_after=RETRY_MINUTES,
          ttl_hours=TTL_HOURS):
    """Fold a gateway answer into the stored catalog; never empty a provider.

    A provider the gateway listed is authoritative: the models it stops listing
    move to `retired`, and a model that comes back is un-retired. A provider the
    gateway did not list keeps what it held, with ok=false, until its retry
    window opens.
    """
    providers = dict((previous or {}).get("providers") or {})
    retired = dict((previous or {}).get("retired") or {})
    for name, block in providers.items():
        if not isinstance(block, dict):
            raise Unusable(f"catalog: provider {name!r} is not an object")
    for name, ids in (gateway or {}).items():
        before = providers.get(name) or {}
        same_route = before.get("source") == route
        if same_route and before.get("ok", True) and \
                not advance(before.get("checked"), moment, retry_after / 60):
            continue  # asked inside the retry window already
        held = list(before.get("models") or [])
        gone = [model for model in held if model not in ids]
        for model in gone:
            retired[f"{name}/{model}"] = moment.date().isoformat()
        for model in ids:
            retired.pop(f"{name}/{model}", None)
        providers[name] = {"ok": True, "checked": stamp(moment), "source": route,
                           "models": list(ids), "retired": gone, "error": None}
    retry, old = [], []
    for name, block in providers.items():
        if not block.get("ok", True):
            if advance(block.get("checked"), moment, retry_after / 60):
                retry.append(name)
            continue
        if advance(block.get("checked"), moment, ttl_hours):
            old.append(name)
    reasons = [f"{name}: no answer" for name in retry] + \
              [f"{name}: older than {ttl_hours}h" for name in old]
    return {
        "schema": SCHEMA,
        "gateway": route,
        "updated": stamp(moment),
        "ttl_hours": ttl_hours,
        "providers": providers,
        "retired": retired,
        "stale": bool(retry or old),
        "stale_reasons": reasons,
        "retry": retry,
    }


def due(block, moment, hours=TTL_HOURS, retry_after=RETRY_MINUTES):
    """True when this provider block must be asked again."""
    if not isinstance(block, dict):
        return True
    if not block.get("ok", True):
        return advance(block.get("checked"), moment, retry_after / 60)
    return advance(block.get("checked"), moment, hours)


def refresh(state=STATE, gateway=None, secrets=SECRETS, moment=None):
    """Fetch what is due and return the catalog document (no write)."""
    of = applier()
    moment = moment or now_utc()
    try:
        defs = of.read_defs(DEFS_FILE)
        entries = of.read_providers()
    except (of.Drift, OSError, ValueError) as e:
        raise Unusable(str(e)) from e
    stored = read_optional(Path(state) / "catalog.json", "catalog")
    try:
        password = of.read_secret(of.PASSWORD_SECRET, secrets)
        api = of.Api(gateway or defs["gateway"], password)
        api.login()
    except (of.Rejected, OSError) as e:
        raise OSError(f"dashboard login failed: {e}") from e
    except of.Unreachable as e:
        raise OSError(f"gateway unreachable: {e}") from e
    try:
        answer = fetch_gateway(api, of)
    except of.Unreachable as e:
        raise OSError(f"gateway unreachable: {e}") from e
    declared = {conn["provider"] for conn in defs["connections"]}
    secrets_of = {conn["provider"]: conn.get("secret") for conn in defs["connections"]}
    route = (answer[0] if answer else None) or (stored or {}).get("gateway") or GATEWAY_ROUTES[0]
    document = merge(stored, (answer[1] if answer else {}), route, moment)
    providers = document["providers"]
    for name in [name for name in providers if name not in declared]:
        del providers[name]  # a connection the definitions dropped leaves the catalog
    gateway_provider = defs.get("gateway_provider")
    for provider, models in entries:
        if not models or provider == gateway_provider:
            continue  # the gateway's own routes are not an upstream to ask
        if answer and provider in answer[1]:
            continue
        block = providers.get(provider) or {}
        if not due(block, moment):
            continue
        if provider not in UPSTREAM:
            # Nothing lists this provider's models (cloudflare-ai, bead
            # home-manager-832c.10.15): the allowlist is its fixed list. Record
            # that it was checked, so the catalog can be fresh and the ranking
            # order is not due forever.
            providers[provider] = {"ok": True, "checked": stamp(moment),
                                   "source": UNLISTED,
                                   "models": list(block.get("models") or []),
                                   "retired": block.get("retired") or [], "error": None}
            continue
        ids, why = fetch_upstream(provider, secrets_of.get(provider), of, secrets)
        if ids:
            held = sorted(set(block.get("models") or []) | set(ids))
            providers[provider] = {"ok": True, "checked": stamp(moment),
                                   "source": "upstream", "models": held,
                                   "retired": [], "error": None}
        else:
            providers[provider] = {"ok": False, "checked": stamp(moment),
                                   "source": block.get("source") or "none",
                                   "models": list(block.get("models") or []),
                                   "retired": block.get("retired") or [], "error": why}
    retry = sorted(name for name, block in providers.items()
                   if isinstance(block, dict) and not block.get("ok", True))
    old = sorted(name for name, block in providers.items()
                 if isinstance(block, dict) and block.get("ok", True)
                 and advance(block.get("checked"), moment, TTL_HOURS))
    document["retry"] = retry
    document["stale"] = bool(retry or old)
    document["stale_reasons"] = ([f"{name}: no answer" for name in retry] +
                                 [f"{name}: older than {TTL_HOURS}h" for name in old])
    return document


def write(document, state=STATE):
    state = Path(state)
    try:
        state.mkdir(parents=True, exist_ok=True)
        target = state / "catalog.json"
        target.write_text(json.dumps(document, indent=1, sort_keys=False) + "\n")
    except OSError as e:
        raise OSError(f"{state} is not writable: {e}") from e
    return target


def describe(catalog):
    providers = (catalog or {}).get("providers") or {}
    models = sum(len(block.get("models") or []) for block in providers.values()
                 if isinstance(block, dict))
    failed = sorted(name for name, block in providers.items()
                    if isinstance(block, dict) and not block.get("ok", True))
    return {"providers": len(providers), "models": models, "failed": failed,
            "retired": len((catalog or {}).get("retired") or {}),
            "updated": (catalog or {}).get("updated")}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode, state, gateway, secrets = "refresh", STATE, None, SECRETS
    while argv:
        arg = argv.pop(0)
        if arg in ("--check", "--status", "--apply"):
            mode = "refresh" if arg == "--apply" else arg.lstrip("-")
        elif arg == "--state-dir" and argv:
            state = Path(argv.pop(0))
        elif arg == "--gateway" and argv:
            gateway = argv.pop(0)
        elif arg == "--secrets-dir" and argv:
            secrets = Path(argv.pop(0))
        else:
            print(__doc__.strip(), file=sys.stderr)
            return EX_CONFIG
    if mode == "status":
        try:
            stored = read_optional(Path(state) / "catalog.json", "catalog")
            if not stored:
                print("model-catalog: no catalog yet")
                return 1
        except Unusable as e:
            print(f"model-catalog: {e}", file=sys.stderr)
            return EX_CONFIG
        report = describe(stored)
        print(json.dumps(dict(report, stale=bool(stored.get("stale")),
                              reasons=stored.get("stale_reasons") or []),
                         sort_keys=True))
        return 0 if not stored.get("stale") else 1
    try:
        document = refresh(state, gateway, secrets)
    except Unusable as e:
        print(f"model-catalog: {e}", file=sys.stderr)
        return EX_CONFIG
    except OSError as e:
        print(f"model-catalog: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    if mode == "check":
        try:
            stored = read_optional(Path(state) / "catalog.json", "catalog")
        except Unusable as e:
            print(f"model-catalog: {e}", file=sys.stderr)
            return EX_CONFIG
        before = {name: list((block or {}).get("models") or [])
                  for name, block in (stored.get("providers") or {}).items()}
        after = {name: list((block or {}).get("models") or [])
                 for name, block in document["providers"].items()}
        if before == after and sorted(stored.get("retired") or {}) == sorted(document["retired"]):
            print("model-catalog: catalog is current: "
                  + json.dumps(describe(document), sort_keys=True))
            return 0
        for name in sorted(set(before) | set(after)):
            if before.get(name) != after.get(name):
                print(f"model-catalog: {name} "
                      f"{len(before.get(name) or [])} -> {len(after.get(name) or [])} models")
        return 1
    try:
        target = write(document, state)
    except OSError as e:
        print(f"model-catalog: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    report = describe(document)
    print(json.dumps(dict(report, catalog=str(target)), sort_keys=True))
    return 0 if not report["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())
