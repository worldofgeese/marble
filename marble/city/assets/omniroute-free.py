#!/usr/bin/env python3
"""The marble-free OmniRoute combo, derived from the marble model allowlist.

`PROVIDERS` in `providers.json` is the only model allowlist in this tree
(ADR-0003: only models whose provider catalog reports no non-zero input/output
cost, no payment method, no sign-up).  This helper derives the gateway's
`marble-free` routing combo from that allowlist at run time, so the combo
cannot drift from the allowlist by hand and there is no second model list to
maintain, and it keeps the provider connections that serve those models:

    omniroute-free.py [--ranking FILE | --no-ranking]
                                  plan the gateway changes; write nothing
    omniroute-free.py --apply [--ranking FILE | --no-ranking]
                                  create missing connections, re-push a stored
                                  key the gateway's own test refuses, upsert
                                  the combo and the restricted key's models
    omniroute-free.py --verify    read the state back, prove the guard and that
                                  the live combo holds the ranked order
    omniroute-free.py --check-free-only [--catalog FILE]
                                  reject any connection or combo model that is
                                  off the allowlist or reports a non-zero cost
    omniroute-free.py --check-opencode
                                  the config's provider whitelists against the
                                  same allowlist (bead 832c.10.8)
    omniroute-free.py --health    the gateway's own count of each combo member's
                                  requests and successes over 24 h (read only)

`--ranking FILE` (bead home-manager-832c.10.11) takes the combo's order from
the model ranking the city renders (`/srv/marble/state/models/model-ranking.json`):
the ranking decides which allowlist model comes first, and PROVIDERS still
decides which models may be in the combo at all.  A ranking that names no
allowlist model is refused rather than silently falling back to provider order.
The ranking is the single source of ORDER (bead home-manager-832c.10.12): with
no flag the applier reads that file when it exists, so a plain `--apply` keeps
the ranked order; `--no-ranking` opts out, and with no ranking on disk the order
is PROVIDERS' and the report's `order.note` says so.  `--verify` fails when the
live combo's order differs from the one this run derived.

A PROVIDERS entry with an explicit model list becomes combo models verbatim;
those ids already carry their `provider/model` prefix.  An entry with no model
list (OpenCode Zen) cannot be expressed as gateway models, so the definitions
file must name it under `direct_only` and not connect it: growing PROVIDERS
fails this helper until the provider is either connected or declared
direct-only.  That is the drift guard, and it is why the test suite can assert
the combo follows the allowlist without pinning a copy of it.

Every connection, NVIDIA and Groq alike, is created from the Podman secret the
definitions name: the applier reads the value from /run/secrets, hands it to the
gateway once, and prints only the connection's public fields and test status.
A connection the gateway refuses is reported under `failed` and left out of the
combo, so the combo keeps serving the providers the gateway does hold instead
of routing to a connection that is not there (bead home-manager-832c.10.4).

Before planning, every ranked combo member is checked against its provider's
catalog (bead home-manager-q1kv): a member the gateway's model map lists stays;
otherwise the provider's own models endpoint is asked (model_catalog.UPSTREAM,
with the connection's secret), and a member that listing does not name leaves
the combo, reported under `droppedByCatalog` with its reason.  The gateway's
map alone never drops a member, because it omits ids the gateway routes; a
provider whose listing cannot be read keeps its member under
`unverifiedInCatalog`.  The restricted key's models stay the whole allowlist.

The one exception is the entry that reaches the gateway itself, named by
`gateway_provider` in the definitions: its ids are the gateway's own routes
(`omniroute/marble-free`), not upstream models, so they cannot join the combo
the gateway serves.  It is skipped here and must never be a connection.

`--health` reads `GET /api/usage/combo-health?range=24h` and prints, per
combo member, the requests the gateway sent it and the share that succeeded.
From 2026-12-19 to 12-23 the combo head answered none of 1401 requests and
every combo request waited 20-40 s for it, while nothing in Marble noticed:
assets/combo-health.py stores this report, and model_rank.py leaves out a
member that answers nothing.  The report holds the gateway's numbers only.

`marble/city/opencode.json` is the other consumer of the allowlist.  OpenCode
needs a static file at startup, so the whitelists there are not generated at
run time; `--check-opencode` (and the test suite) derive them from PROVIDERS
and refuse the file when the two disagree (bead 832c.10.8).

Some providers hold a credential the gateway cannot use yet.  The definitions
name those under `deferred`, one line of reason each: they are checked for
shape, printed in the plan, and never connected, so a validated secret that the
gateway has no working route for stays out of the combo instead of becoming a
dead upstream.  A deferred provider is not a PROVIDERS entry, so it can never
reach the combo or the free-only check.

`combo_only` is the third shape (bead home-manager-dt9w): a connected provider
the pass reaches only through the combo, never by its own model ids.  No
provider needs it since bead home-manager-832c.10.23 (Cloudflare Workers AI is
addressable through the gateway like the rest), but the shape stays: a
combo_only provider's models join the combo and stay off the restricted key's
`allowedModels`.  It must be a connection, must have a reason, and may be
neither direct_only, deferred, nor the gateway itself.

The pass reaches every provider through the gateway (bead
home-manager-832c.10.23): the marble container mounts only the restricted
inference key, and `opencode.json` holds one provider block, `omniroute`.  The
key named by `key` in the definitions is restricted to the combo
(`allowedCombos`) plus every allowlist model (`allowedModels`), so pick-model.py
can still try one provider at a time as `omniroute/<provider>/<model>`; the
applier keeps that list equal to the allowlist, the same way it keeps the
combo.  The dashboard password and the provider secrets mount only into the
`omniroute-admin@` unit this applier runs in (assets/omniroute_admin.py).

A connection names the Podman secret that holds its key, never the value.  The
value is read from /run/secrets, passed to the gateway once, and never printed,
logged, or written to the tree; the gateway stores it encrypted under
API_KEY_SECRET.  A connection may name one more secret, `account_secret`, for a
executor that needs an account id besides the key (Cloudflare Workers AI): that
value travels in `providerSpecificData`, never in the definitions, and a gateway
message that quotes it back is redacted before it is reported.  The marble
container's restricted key is what keeps the pass on the allowlist
(`allowedModels` the allowlist, `allowedCombos` this combo, nothing else),
`OMNIROUTE_EMERGENCY_FALLBACK` stays false, and `--check-free-only` is the
check that refuses a paid model.

Exit codes (assets/exitcodes.py): 0 planned/applied/verified/clean, 1 rejected
(drift, cost, guard, a connection the gateway refused), 78 usage or an
unreadable catalog, 75 no credential or gateway unreachable (a retry can work;
it was 3 before bead home-manager-832c.11.16, usage 2).
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# assets/exitcodes.py: the one exit-code contract (bead home-manager-832c.11.16).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402

ASSETS = Path(__file__).resolve().parent
sys.path.insert(0, str(ASSETS))
import model_providers  # noqa: E402
import model_catalog  # noqa: E402
# The dashboard client and the definitions reader model_catalog.py shares
# (architecture review candidate 12).
from marble_core.adapters.omniroute_dashboard import (  # noqa: E402,F401
    PASSWORD_SECRET, SECRETS, SHORT_TIMEOUT, Api, Rejected, Unreachable,
    read_secret, request)
from marble_core.adapters.omniroute_definitions import (  # noqa: E402,F401
    ACCOUNT_KEY, CONNECTION_KEYS, DEFS_FILE, Drift, read_defs, read_providers)

PROVIDERS_FILE = model_providers.FILE  # the allowlist (bead home-manager-832c.10.16)
OPENCODE_CONFIG = ASSETS.parent / "opencode.json"
INFERENCE_SECRET = "factory_omniroute_api_key"
FORBIDDEN_MODEL = "gpt-4o"  # off-allowlist probe for the restricted key
PROBE_PROMPT = "Reply with the single word ok."
# A route probe's budget: gemini-3-flash-preview thinks first, and at 8 tokens it
# answered finish_reason length with no content (bead home-manager-q1kv.1). It
# used 29 tokens to say ok; 256 leaves a thinking model room on every route.
ROUTE_PROBE_MAX_TOKENS = 256
# A route answering one of these did not serve the model: 401/403 refuse the
# key, 400 refuses the request. A quota (429) is the provider's own answer.
ROUTE_REFUSALS = (400, 401, 403)
PENDING_EXIT = 4
# The ranking the model-rank formula renders: the single source of the combo's
# ORDER (PROVIDERS stays the source of its MEMBERSHIP).  Read by default when it
# exists, so a plain `--apply` cannot revert the ranked order (bead 832c.10.12).
RANKING_FILE = Path(os.environ.get("MARBLE_MODEL_STATE") or "/srv/marble/state/models") \
    / "model-ranking.json"
# The combo-health window: the gateway takes 1h, 24h, 7d or 30d only, and
# model_rank.py judges a member on one day of traffic.
HEALTH_RANGE = "24h"
HEALTH_PATH = "/api/usage/combo-health?range=" + HEALTH_RANGE
# A connection test answering 200 can still refuse the key: the gateway reports
# `{"valid": false, "diagnosis": {"type": "upstream_auth_error", ...}}`.
AUTH_FAILURES = {"upstream_auth_error", "auth_failed", "invalid_api_key"}
COST_KEYS = ("input", "output", "prompt", "completion")
# The body field the definitions' second secret (ACCOUNT_KEY) fills.
ACCOUNT_FIELD = "accountId"
REDACTED = "<redacted-account-id>"
# The gateway answers with a masked apiKey; nothing secret is ever printed.
PUBLIC_KEY = ("id", "name", "isActive", "modelAccessMode", "allowedModels",
              "allowedCombos")
PUBLIC_CONNECTION = ("id", "provider", "name", "url", "isActive", "testStatus",
                     "priority", "lastTested", "createdAt")


def combo_only_providers(defs):
    """Providers whose models reach the pass only through the gateway combo.

    Their models stay off the restricted key's `allowedModels`, so the pass
    cannot address them one at a time (none since bead home-manager-832c.10.23).
    """
    return set((defs or {}).get("combo_only") or {})


def combo_models(entries, defs):
    """Derive the combo's model references from the allowlist, or raise Drift."""
    connections = {conn["provider"]: conn for conn in defs["connections"]}
    direct_only = defs.get("direct_only") or {}
    gateway = defs.get("gateway_provider")
    allowed = {provider for provider, _models in entries}
    if gateway is not None and gateway not in allowed:
        raise Drift(f"gateway_provider {gateway!r} is not in PROVIDERS")
    if gateway in connections:
        raise Drift(f"gateway_provider {gateway!r} cannot be a connection to itself")
    undeclared = sorted(set(connections) - allowed)
    if undeclared:
        raise Drift(f"connections PROVIDERS does not allow: {', '.join(undeclared)}")
    models = []
    for provider, listing in entries:
        if provider == gateway:
            if listing is None:
                raise Drift(f"gateway provider {provider!r} needs an explicit model list")
            for model in listing:
                if not model.startswith(provider + "/"):
                    raise Drift(f"{model!r} is not a {provider}/... model reference")
            continue
        if listing is None:
            if provider not in direct_only:
                raise Drift(f"PROVIDERS entry {provider!r} has no model list and is not "
                            "declared under direct_only; connect it or say why it is direct")
            if provider in connections:
                raise Drift(f"{provider!r} is declared direct_only and connected")
            continue
        if provider not in connections:
            raise Drift(f"PROVIDERS models for {provider!r} have no connection definition")
        for model in listing:
            if not model.startswith(provider + "/"):
                raise Drift(f"{model!r} is not a {provider}/... model reference")
            if model not in models:
                models.append(model)
    if not models:
        raise Drift("the allowlist yields no gateway models")
    return models


def served_models(models, failed):
    """The combo models whose provider connection the gateway holds.

    A connection the gateway refused is not in the combo: the combo routes to
    the providers that answered, never to a route that does not exist.
    """
    missing = {item.get("provider") for item in failed or []}
    return [ref for ref in models if ref.partition("/")[0] not in missing]


def key_models(allow, defs):
    """The models the restricted key may name one at a time.

    Every allowlist model except a combo_only provider's, plus any free
    non-chat `key.auxiliary_models` (e.g. Groq Whisper STT) whose provider is
    an active free connection in `connections`.
    """
    served = combo_only_providers(defs)
    out = [ref for ref in allow if ref.partition("/")[0] not in served]
    connections = {conn["provider"] for conn in (defs or {}).get("connections") or []}
    for ref in (defs or {}).get("key", {}).get("auxiliary_models") or []:
        provider = ref.partition("/")[0]
        if connections and provider not in connections:
            raise Drift(f"auxiliary_models names {ref!r}, whose provider {provider!r} is not a free connection")
        if ref not in out:
            out.append(ref)
    return out


def opencode_whitelists(entries, defs=None):
    """provider -> the ids OpenCode should list, derived from the allowlist.

    The pass holds one provider block, the gateway's (bead
    home-manager-832c.10.23): its whitelist is the gateway's own routes
    (`marble-free`) followed by every model the restricted key may name, as
    `<provider>/<model>`.  OpenCode Zen (no model list) is built into OpenCode
    and needs no block.
    """
    defs = defs or {}
    gateway = defs.get("gateway_provider") or "omniroute"
    served = combo_only_providers(defs)
    ids = []
    for provider, listing in entries:
        if listing is None or provider in served:
            continue
        for model in listing:
            if not model.startswith(provider + "/"):
                raise Drift(f"{model!r} is not a {provider}/... model reference")
            ids.append(model[len(gateway) + 1:] if provider == gateway else model)
    return {gateway: ids}


def check_opencode(entries, config, defs=None):
    """Violations between opencode.json's whitelists and the allowlist."""
    blocks = (config or {}).get("provider")
    if not isinstance(blocks, dict):
        return ["the OpenCode config has no provider object"]
    violations = []
    expected = opencode_whitelists(entries, defs)
    inference = "{file:%s}" % (SECRETS / INFERENCE_SECRET)
    for provider, ids in sorted(expected.items()):
        block = blocks.get(provider)
        if not isinstance(block, dict):
            violations.append(f"the OpenCode config has no provider block for {provider!r}")
            continue
        if block.get("options", {}).get("apiKey") != inference:
            violations.append(f"the OpenCode config's {provider!r} block must read "
                              f"its key from {inference}, the one key the pass mounts")
        allowed = block.get("whitelist")
        if allowed == ["*"]:
            violations.append(f"the OpenCode config lets the pass use any {provider!r} model")
        elif allowed != ids:
            violations.append(f"the OpenCode config's {provider!r} whitelist {allowed!r} "
                              f"does not match the allowlist's {ids!r}")
        declared = block.get("models")
        if isinstance(declared, dict):
            for model_id in ids:
                if model_id not in declared:
                    violations.append(f"the OpenCode config does not define {provider!r} "
                                      f"model {model_id!r}")
    for provider in sorted(set(blocks) - set(expected)):
        violations.append(f"the OpenCode config has a provider block for {provider!r}; "
                          "the pass reaches every provider through the gateway and "
                          "mounts no other key")
    return violations


def combo_model_refs(combo):
    """Normalize a stored combo's models to plain provider/model references."""
    refs = []
    for model in combo.get("models") or []:
        if isinstance(model, str):
            refs.append(model)
        elif isinstance(model, dict):
            ref = model.get("model") or model.get("id")
            if isinstance(ref, str):
                refs.append(ref)
    return refs


def _requests(value):
    """A target's request count; anything but a count of zero or more is none."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


def _rate(value):
    """A target's success rate, a percentage 0-100, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        return None
    return value


def combo_health(payload, name):
    """ref -> {requests, successRate, lastStatus, lastUsedAt} for one combo.

    The gateway keys its stats by the member's position, so a ref the combo
    holds twice has two targets: their requests add up and the success rate is
    weighted by them. Only these four gateway fields are kept.
    """
    combos = payload.get("combos") if isinstance(payload, dict) else None
    if not isinstance(combos, list):
        raise Drift("combo-health answered no combos list")
    combo = next((item for item in combos
                  if isinstance(item, dict) and item.get("comboName") == name), None)
    if combo is None:
        raise Drift(f"combo-health lists no combo {name}")
    merged = {}
    for target in combo.get("targetHealth") or []:
        if not isinstance(target, dict):
            continue
        ref = target.get("model")
        if not isinstance(ref, str) or not ref:
            continue
        count, rate = _requests(target.get("requests")), _rate(target.get("successRate"))
        used = target.get("lastUsedAt") if isinstance(target.get("lastUsedAt"), str) else None
        status = target.get("lastStatus") if isinstance(target.get("lastStatus"), str) else None
        row = merged.setdefault(ref, {"requests": 0, "weighted": 0.0, "counted": 0,
                                      "rates": [], "lastStatus": None, "lastUsedAt": None})
        row["requests"] += count
        if rate is not None:
            row["rates"].append(rate)
            row["weighted"] += rate * count
            row["counted"] += count
        # The gateway's stamps share one zone, so they sort as text: the newest
        # use names the status.
        if used is not None and (row["lastUsedAt"] is None or used > row["lastUsedAt"]):
            row["lastUsedAt"], row["lastStatus"] = used, status
        elif row["lastUsedAt"] is None and row["lastStatus"] is None:
            row["lastStatus"] = status
    members = {}
    for ref, row in merged.items():
        if len(row["rates"]) > 1 and row["counted"]:
            rate = round(row["weighted"] / row["counted"], 2)
        else:
            rate = row["rates"][0] if row["rates"] else None
        members[ref] = {"requests": row["requests"], "successRate": rate,
                        "lastStatus": row["lastStatus"], "lastUsedAt": row["lastUsedAt"]}
    return members


def health_report(api, defs, now=None):
    """The --health report: the gateway's numbers per member, nothing else."""
    payload = api.call("GET", HEALTH_PATH)
    name = defs["combo"]["name"]
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"ok": True, "checkedAt": stamp, "range": HEALTH_RANGE, "combo": name,
            "members": combo_health(payload, name)}


def ranking_models(path, allow):
    """The combo order the ranking chose, kept to the allowlist membership.

    `allow` is what `combo_models` derived from PROVIDERS: the ranking decides
    the order and may leave out a model it has retired, but it can never add a
    model the allowlist does not hold (bead home-manager-832c.10.11).
    """
    try:
        document = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Drift(f"cannot read the ranking {path}: {e}") from e
    order = [ref for ref in (document.get("combo") or []) if isinstance(ref, str)]
    known = set(allow)
    chosen = [ref for ref in order if ref in known]
    if not chosen:
        raise Drift(f"the ranking {path} names no allowlist model")
    return chosen


def test_ok(status, payload):
    """Whether one connection test proves the stored key works.

    The gateway answers its test with HTTP 200 either way and puts the verdict
    in the body: older builds send `success`, current ones `valid` plus a
    `diagnosis` (bead home-manager-832c.10.21).  Any of them saying no is a
    refusal; a 200 with neither field is taken at its status.
    """
    if status != 200:
        return False
    body = payload if isinstance(payload, dict) else {}
    if body.get("success") is False or body.get("valid") is False:
        return False
    diagnosis = body.get("diagnosis")
    if isinstance(diagnosis, dict) and (
            {diagnosis.get("type"), diagnosis.get("code")} & AUTH_FAILURES):
        return False
    return True


def combo_order(allow, ranking=None, default=RANKING_FILE):
    """(models, order): the combo's order and where it came from.

    The ranking is the one source of ORDER (bead home-manager-832c.10.12): an
    explicit `--ranking FILE` must be readable, and with no flag the ranking the
    city renders is read when it exists, so a plain `--apply` keeps the ranked
    order instead of reverting to PROVIDERS order.  `default=None` (the
    `--no-ranking` flag) opts out.  With no ranking the order is PROVIDERS'
    and the report says so.
    """
    if ranking is not None:
        return ranking_models(ranking, allow), {"source": "ranking", "ranking": str(ranking)}
    if default is not None and Path(default).exists():
        return ranking_models(default, allow), {"source": "ranking", "ranking": str(default)}
    note = ("--no-ranking: PROVIDERS order" if default is None else
            f"no ranking at {default}: PROVIDERS order until the model-rank formula renders one")
    return list(allow), {"source": "providers", "ranking": None, "note": note}


def catalog_members(models, gateway, upstream):
    """(kept, dropped, unverified): the combo members their provider's catalog lists.

    `gateway` is provider -> ids from the gateway's own model map (None when no
    route answered); `upstream(provider)` is (ids, reason) from the provider's
    own models endpoint (model_catalog.fetch_upstream).  A member the gateway
    lists is kept without asking further.  The gateway's map is not the
    provider's catalog: it omits ids the gateway routes (NVIDIA's
    minimaxai/minimax-m3.1-flash answered 200 through the gateway while absent
    from /api/pricing/models, bead home-manager-q1kv), so only the provider's
    own listing answering without the id drops a member, with the reason
    recorded.  A provider whose listing cannot be read (no endpoint, no
    credential mounted, an outage) keeps its member under `unverified`: an
    unproven absence never empties the combo.
    """
    kept, dropped, unverified, asked = [], [], [], {}
    for ref in models:
        provider, _, model = ref.partition("/")
        if model in ((gateway or {}).get(provider) or ()):
            kept.append(ref)
            continue
        if provider not in asked:
            asked[provider] = upstream(provider)
        ids, reason = asked[provider]
        if ids is None:
            kept.append(ref)
            unverified.append({"model": ref, "reason": "the gateway's catalog does not "
                               f"list it and the provider's could not be read: {reason}"})
        elif model in ids:
            kept.append(ref)
        else:
            dropped.append({"model": ref, "reason": f"{provider}'s own catalog "
                            f"({len(ids)} ids) does not list {model!r}"})
    if not kept:
        raise Drift("no combo member is in its provider's catalog: "
                    + "; ".join(item["reason"] for item in dropped))
    return kept, dropped, unverified


def live_catalogs(api, defs):
    """(gateway map or None, upstream fetcher) read live, credentials unprinted."""
    found = model_catalog.fetch_gateway(api)
    secrets = {conn["provider"]: conn.get("secret") for conn in defs["connections"]}

    def upstream(provider):
        return model_catalog.fetch_upstream(provider, secrets.get(provider))
    return (found[1] if found else None), upstream


def probe_connections(api, state, defs, send=None):
    """Test each stored connection's own credential; (broken, tests).

    The gateway's connection test is the only witness to a stored key: the
    secret the deployment mounts can be right while the connection holds an
    older one, and `call_logs` then shows 401 until someone re-pushes it. A
    provider whose test answers anything but 401, 403 or a refusing 200 is left
    alone, so a healthy gateway still reports nothing to change.  `test_ok`
    reads the verdict from the body, so a 200 that says `valid: false` is a
    refusal too.
    """
    send = send or (lambda ident: request(
        f"{api.base}/api/providers/{ident}/test", "POST", {},
        timeout=SHORT_TIMEOUT, opener=api.opener))
    declared = {conn["provider"] for conn in defs["connections"]}
    broken, tests = {}, {}
    for conn in state.get("connections") or []:
        provider = conn.get("provider")
        if provider not in declared:
            continue
        ident = conn.get("id") or provider
        try:
            status, payload = send(ident)
        except Unreachable:
            tests[provider] = {"status": None, "ok": False}
            continue
        ok = test_ok(status, payload)
        tests[provider] = {"status": status, "ok": ok}
        if status in (401, 403) or (status == 200 and not ok):
            broken[provider] = status
    return broken, tests


def key_change(defs, allowed, state):
    """The restricted key's diff: the combo plus every allowlist model, nothing else.

    `missing` means the gateway holds no key by that name; the applier does not
    mint one, because the key value lives in a Podman secret it cannot write.
    """
    name = (defs.get("key") or {}).get("name")
    combo = f"combo/{defs['combo']['name']}"
    want = {"allowedModels": list(allowed), "allowedCombos": [combo],
            "modelAccessMode": "restricted"}
    have = state.get("key")
    if have is None:
        return dict(want, action="missing", name=name)
    drift = [field for field in ("allowedModels", "allowedCombos")
             if sorted(have.get(field) or []) != sorted(want[field])]
    if have.get("modelAccessMode") != "restricted":
        drift.append("modelAccessMode")
    return dict(want, action="update" if drift else "unchanged", name=name,
                id=have.get("id"), drift=drift)


def plan_changes(defs, models, state, broken=(), allowed=None):
    """Diff the definitions against the live gateway state; write nothing.

    A connection the gateway tested as broken is updated with its credential
    re-pushed even when its name and url match, so `--apply` repairs a stale
    stored key instead of reporting it unchanged.  `allowed` is what the
    restricted key may name (`key_models`); with it and a `key` in the
    definitions the plan carries the key's diff too.
    """
    live = {conn.get("provider"): conn for conn in state.get("connections") or []}
    create, update, unchanged = [], [], []
    for conn in defs["connections"]:
        want = {"provider": conn["provider"],
                "name": conn.get("name") or conn["provider"],
                "url": conn["url"]}
        have = live.get(conn["provider"])
        if have is None:
            create.append(want)
            continue
        drift = []
        stored_url = str(have.get("url") or "").rstrip("/")
        if stored_url and stored_url != want["url"].rstrip("/"):
            drift.append("url")
        if (have.get("name") or "") not in ("", want["name"]):
            drift.append("name")
        rekey = conn["provider"] in broken
        if rekey:
            drift.append("credential")
        if drift:
            update.append(dict(want, id=have.get("id") or conn["provider"],
                               drift=drift, rekey=rekey))
        else:
            unchanged.append(conn["provider"])
    declared = {conn["provider"] for conn in defs["connections"]}
    extra = sorted(provider for provider in live if provider not in declared)
    name = defs["combo"]["name"]
    strategy = defs["combo"].get("strategy") or "priority"
    config = dict(defs["combo"].get("config") or {})
    combo = state.get("combo")
    if combo is None:
        combo_change = {"action": "create", "name": name, "models": list(models),
                        "strategy": strategy}
    else:
        live_config = combo.get("config") or {}
        config_drift = any(live_config.get(k) != v for k, v in config.items())
        if (combo_model_refs(combo) != list(models)
                or (combo.get("strategy") or "priority") != strategy
                or config_drift):
            combo_change = {"action": "update", "id": combo.get("id") or name, "name": name,
                            "models": list(models), "strategy": strategy}
        else:
            combo_change = {"action": "unchanged", "id": combo.get("id") or name,
                            "name": name, "models": list(models), "strategy": strategy}
    if config:
        combo_change["config"] = config
    plan = {"create": create, "update": update, "unchanged": unchanged,
            "extra": extra, "combo": combo_change,
            "deferred": defs.get("deferred") or {}}
    if allowed is not None and defs.get("key"):
        plan["key"] = key_change(defs, allowed, state)
    return plan


def provider_specific(conn, secret=read_secret):
    """The body field an executor reads besides name, url and key.

    Cloudflare's executor ignores the connection's chat path, builds
    `<url>/<account>/ai/...`, and takes the account from
    `providerSpecificData.accountId`.  The definitions name that secret and the
    value is read here, so the id stays out of the tree and out of the plan.
    """
    name = (conn or {}).get(ACCOUNT_KEY)
    if not name:
        return None
    return {ACCOUNT_FIELD: secret(name)}


def redact(text, values):
    """Remove every literal credential from a message before it is reported."""
    for value in values:
        if value:
            text = text.replace(value, REDACTED)
    return text


def apply_changes(plan, defs, call, secret=read_secret):
    """Create the missing connections and upsert the combo; return what happened.

    Returns `changes` (the writes that landed), `failed` (the connection the
    gateway refused, with no secret in it) and `models` (the combo models that
    are actually in place). A refused connection never aborts the run: the
    combo is written over the providers the gateway holds.
    """
    connections = {conn["provider"]: conn for conn in defs["connections"]}
    secrets = {provider: conn.get("secret") for provider, conn in connections.items()}
    private = []  # the account ids read here: never printed, never reported

    def body_for(want, base, with_key):
        """The POST/PATCH body for one connection, credentials included."""
        body = dict(base)
        conn = connections.get(want["provider"]) or {}
        if with_key:
            body["apiKey"] = secret(conn["secret"])
        specific = provider_specific(conn, secret)
        if specific:
            private.extend(specific.values())
            body["providerSpecificData"] = specific
        return body

    changes, failed = [], []
    for want in plan["create"]:
        body = body_for(want, want, bool(secrets.get(want["provider"])))
        try:
            call("POST", "/api/providers", body)
        except Rejected as e:
            failed.append({"provider": want["provider"], "error": str(e)})
            continue
        changes.append({"action": "created", "provider": want["provider"]})
    for want in plan["update"]:
        name = secrets.get(want["provider"])
        if want.get("rekey") and not name:
            failed.append({"provider": want["provider"],
                           "error": "no credential in the definitions"})
            continue
        body = body_for(want, {"name": want["name"], "url": want["url"]},
                        bool(want.get("rekey")))
        try:
            call("PATCH", f"/api/providers/{want['id']}", body)
        except Rejected as e:
            failed.append({"provider": want["provider"], "error": str(e)})
            continue
        changes.append({"action": "rekeyed" if want.get("rekey") else "updated",
                        "provider": want["provider"]})
    # A gateway message can quote the request back. Redact every account id the
    # run read before anything is reported, then clip: a clipped id still leaks.
    for item in failed:
        item["error"] = redact(item["error"], private)[:200]
    combo = plan["combo"]
    models = served_models(combo["models"], failed)
    if not models:
        changes.append({"action": "skipped", "combo": combo["name"],
                        "reason": "no connection the gateway holds"})
        return {"changes": changes, "failed": failed, "models": models}
    body = {"models": models, "strategy": combo["strategy"]}
    if combo.get("config"):
        body["config"] = combo["config"]
    if combo["action"] == "create":
        call("POST", "/api/combos", dict(body, name=combo["name"]))
        changes.append({"action": "created", "combo": combo["name"]})
    elif combo["action"] == "update" or models != list(combo["models"]):
        call("PUT", f"/api/combos/{combo['id']}", body)
        changes.append({"action": "updated", "combo": combo["name"]})
    key = plan.get("key") or {}
    if key.get("action") == "missing":
        failed.append({"key": key.get("name"),
                       "error": "the gateway holds no key by this name"})
    elif key.get("action") == "update":
        # The key's model list follows what the gateway holds, as the combo does.
        fields = {field: key[field] for field in
                  ("allowedModels", "allowedCombos", "modelAccessMode")}
        fields["allowedModels"] = served_models(fields["allowedModels"], failed)
        call("PATCH", f"/api/keys/{key['id']}", fields)
        changes.append({"action": "updated", "key": key["name"],
                        "drift": key.get("drift") or []})
    return {"changes": changes, "failed": failed, "models": models}


def read_state(api, defs):
    """Fetch the connections and the target combo."""
    connections = api.call("GET", "/api/providers").get("connections") or []
    combos = api.call("GET", "/api/combos").get("combos") or []
    name = defs["combo"]["name"]
    combo = next((item for item in combos
                  if isinstance(item, dict) and item.get("name") == name), None)
    live = {"connections": [{field: conn[field] for field in PUBLIC_CONNECTION
                             if field in conn}
                            for conn in connections if isinstance(conn, dict)],
            "combo": None}
    if combo is not None:
        live["combo"] = {"id": combo.get("id"), "name": combo.get("name"),
                         "strategy": combo.get("strategy"),
                         "models": combo_model_refs(combo),
                         "config": combo.get("config") or {}}
    name = (defs.get("key") or {}).get("name")
    if name:
        listing = api.call("GET", "/api/keys")
        keys = listing.get("keys") if isinstance(listing, dict) else listing
        key = next((item for item in keys or []
                    if isinstance(item, dict) and item.get("name") == name), None)
        # Public fields only: the listing may carry the key itself.
        live["key"] = None if key is None else {
            field: key.get(field) for field in PUBLIC_KEY}
    return live


def cost_index(catalog):
    """Index (provider, model) -> cost mapping from a catalog or pricing payload."""
    index = {}
    if not isinstance(catalog, dict):
        return index
    for provider, entry in catalog.items():
        if provider.startswith("_") or not isinstance(entry, dict):
            continue
        for model in entry.get("models") or []:
            if not isinstance(model, dict) or not isinstance(model.get("id"), str):
                continue
            cost = model.get("cost") or model.get("pricing")
            if isinstance(cost, dict):
                index[(provider, model["id"])] = cost
    return index


def _positive(value):
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def check_free_only(entries, defs, catalog, state=None):
    """Return (violations, notes): off-allowlist or non-zero-cost members."""
    violations, notes = [], []
    allowed = {provider for provider, _models in entries}
    declared = set()
    for conn in defs["connections"]:
        declared.add(conn["provider"])
        if conn["provider"] not in allowed:
            violations.append(f"connection {conn['provider']!r} is not in PROVIDERS")
    for live in (state or {}).get("connections") or []:
        provider = live.get("provider")
        if provider not in declared:
            violations.append(f"live connection {provider!r} is not in "
                              f"{DEFS_FILE.name}")
    try:
        models = combo_models(entries, defs)
    except Drift as e:
        return violations + [str(e)], notes
    index = cost_index(catalog)
    for ref in models:
        provider, _, model = ref.partition("/")
        cost = index.get((provider, model))
        if cost is None:
            notes.append(f"{ref}: no cost metadata from the gateway; allowed only "
                         "because PROVIDERS lists it")
            continue
        paid = {key: cost[key] for key in COST_KEYS if _positive(cost.get(key))}
        if paid:
            violations.append(f"{ref}: non-zero cost {paid}")
    return violations, notes


def route_probes(models):
    """provider -> the first model the key may name for it: one probe per provider."""
    routes = {}
    for ref in models:
        routes.setdefault(ref.partition("/")[0], ref)
    return routes


def error_text(payload, key):
    """The gateway's error message, short and with the key cut out."""
    error = payload.get("error", payload) if isinstance(payload, dict) else payload
    if isinstance(error, dict):
        error = error.get("message") or error
    text = error if isinstance(error, str) else json.dumps(error, sort_keys=True)
    return text.replace(key, "<key>")[:300] if key else text[:300]


def guard_proof(inference, key, combo, models, routes=None):
    """Prove the restricted key reaches only the allowlist; return statuses, not keys.

    `models` is what the key may name besides the combo.  The listing may show a
    model under the gateway's short alias (`cf/...` for `cloudflare-ai/...`), so
    a listed id also passes when its model part matches an allowed model's.
    `routes` (provider -> model) adds one completion per provider through the
    key: a route answers when the gateway does not refuse the key or the request
    (ROUTE_REFUSALS); a provider out of quota still shows its own status, and a
    route that did not answer 200 keeps the gateway's error message.
    """
    base = inference.rstrip("/")
    # The listing route reads a bearer token, chat reads x-api-key; send both so the
    # proof does not depend on which route accepts which header.
    auth = {"x-api-key": key, "authorization": f"Bearer {key}"}
    proof = {"combo": combo}
    status, listing = request(f"{base}/v1/models", headers=auth, timeout=SHORT_TIMEOUT)
    proof["modelsStatus"] = status
    data = (listing or {}).get("data") if isinstance(listing, dict) else None
    listed = [row.get("id") for row in data or []
              if isinstance(row, dict) and isinstance(row.get("id"), str)]
    proof["models"] = listed
    reachable = {combo, f"combo/{combo}"} | set(models)
    tails = {ref.partition("/")[2] for ref in models}
    proof["onlyAllowlisted"] = bool(listed) and all(
        ref in reachable or ref.partition("/")[2] in tails for ref in listed)
    status, payload = request(f"{base}/v1/models", timeout=SHORT_TIMEOUT)
    proof["unauthenticatedStatus"] = status
    message = {"model": FORBIDDEN_MODEL, "max_tokens": 4,
               "messages": [{"role": "user", "content": "ping"}]}
    status, _ = request(f"{base}/v1/chat/completions", "POST", message, auth,
                        SHORT_TIMEOUT)
    proof["forbiddenStatus"] = status
    completion = {"model": f"combo/{combo}", "max_tokens": 8,
                  "messages": [{"role": "user", "content": PROBE_PROMPT}]}
    status, payload = request(f"{base}/v1/chat/completions", "POST", completion, auth)
    proof["completionStatus"] = status
    served = payload.get("model") if isinstance(payload, dict) else None
    proof["completionModel"] = served if isinstance(served, str) else None
    proof["routes"] = {}
    for provider, ref in sorted((routes or {}).items()):
        status, payload = request(f"{base}/v1/chat/completions", "POST",
                                  dict(completion, model=ref,
                                       max_tokens=ROUTE_PROBE_MAX_TOKENS), auth)
        served = payload.get("model") if isinstance(payload, dict) else None
        proof["routes"][provider] = {"model": ref, "status": status,
                                     "served": served if isinstance(served, str) else None,
                                     "ok": status not in ROUTE_REFUSALS}
        if status != 200:
            proof["routes"][provider]["error"] = error_text(payload, key)
    proof["ok"] = (proof["modelsStatus"] == 200 and proof["onlyAllowlisted"]
                   and proof["unauthenticatedStatus"] == 401
                   and proof["forbiddenStatus"] == 403
                   and proof["completionStatus"] == 200
                   and all(item["ok"] for item in proof["routes"].values()))
    return proof


def main():
    args = sys.argv[1:]
    defs_path, catalog_path, ranking_path, default_ranking = DEFS_FILE, None, None, RANKING_FILE
    apply, verify, check, check_config, gateway = False, False, False, False, None
    health = False
    while args:
        arg = args.pop(0)
        if arg == "--apply":
            apply = True
        elif arg == "--verify":
            verify = True
        elif arg == "--check-free-only":
            check = True
        elif arg == "--check-opencode":
            check_config = True
        elif arg == "--health":
            health = True
        elif arg == "--file" and args:
            defs_path = Path(args.pop(0))
        elif arg == "--catalog" and args:
            catalog_path = Path(args.pop(0))
        elif arg == "--ranking" and args:
            ranking_path = Path(args.pop(0))
        elif arg == "--no-ranking":
            default_ranking = None
        elif arg == "--gateway" and args:
            gateway = args.pop(0)
        else:
            print(__doc__.strip(), file=sys.stderr)
            return EX_CONFIG
    if sum((apply, check, check_config, health)) > 1 or (health and verify):
        print("omniroute-free: --apply, --check-free-only, --check-opencode and --health "
              "do not combine", file=sys.stderr)
        return EX_CONFIG
    if check_config:
        try:
            config = json.loads(OPENCODE_CONFIG.read_text())
            violations = check_opencode(read_providers(PROVIDERS_FILE), config,
                                        read_defs(defs_path))
        except (Drift, OSError, ValueError) as e:
            print(f"omniroute-free: {e}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": not violations, "config": str(OPENCODE_CONFIG),
                          "violations": violations}, sort_keys=True))
        return EX_OK if not violations else EX_REFUSED
    if health:
        # Read only: no allowlist, no plan, no connection test.
        try:
            defs = read_defs(defs_path)
            api = Api(gateway or defs["gateway"], read_secret(PASSWORD_SECRET))
            api.login()
            print(json.dumps(health_report(api, defs), sort_keys=True))
            return EX_OK
        except Unreachable as e:
            print(f"omniroute-free: {e}", file=sys.stderr)
            return EX_TEMPFAIL
        except (Rejected, Drift, OSError, ValueError) as e:
            print(f"omniroute-free: {e}", file=sys.stderr)
            return EX_REFUSED
    try:
        defs = read_defs(defs_path)
        entries = read_providers(PROVIDERS_FILE)
        allowlist = combo_models(entries, defs)
        models, order = combo_order(allowlist, ranking_path, default_ranking)
        allowed = key_models(allowlist, defs)
    except (Drift, OSError, ValueError) as e:
        print(f"omniroute-free: {e}", file=sys.stderr)
        return 1
    if catalog_path is not None:
        try:
            catalog = json.loads(Path(catalog_path).read_text())
        except (OSError, ValueError) as e:
            print(f"omniroute-free: cannot read {catalog_path}: {e}", file=sys.stderr)
            return EX_CONFIG
        violations, notes = check_free_only(entries, defs, catalog)
        report = {"ok": not violations, "violations": violations, "notes": notes,
                  "catalog": str(catalog_path)}
        print(json.dumps(report, sort_keys=True))
        return EX_OK if not violations else EX_REFUSED
    try:
        password = read_secret(PASSWORD_SECRET)
        api = Api(gateway or defs["gateway"], password)
        api.login()
        state = read_state(api, defs)
        broken, tests = probe_connections(api, state, defs)
        ranked = models
        if not check:
            # Bead home-manager-q1kv: a member its provider no longer lists
            # leaves the combo with its reason instead of becoming a dead
            # fallback; the restricted key keeps the allowlist unchanged.
            models, dropped, unverified = catalog_members(
                ranked, *live_catalogs(api, defs))
        plan = plan_changes(defs, models, state, broken, allowed)
        result = {"applied": False, "models": models, "plan": plan, "order": order,
                  "connectionTests": tests,
                  "droppedByRanking": sorted(set(allowlist) - set(ranked))}
        if not check:
            result["droppedByCatalog"] = dropped
            result["unverifiedInCatalog"] = unverified
        if check:
            violations, notes = check_free_only(
                entries, defs, api.call("GET", "/api/pricing/models", timeout=SHORT_TIMEOUT),
                state=state)
            result = {"ok": not violations, "violations": violations, "notes": notes,
                      "plan": plan}
            print(json.dumps(result, sort_keys=True))
            return EX_OK if not violations else EX_REFUSED
        if apply:
            report = apply_changes(plan, defs, api.call, read_secret)
            result["changes"] = report["changes"]
            result["failed"] = report["failed"]
            result["comboModels"] = report["models"]
            result["applied"] = True
            remaining = plan_changes(defs, models, read_state(api, defs), (), allowed)
            result["remaining"] = {"create": remaining["create"],
                                   "update": remaining["update"],
                                   "combo": remaining["combo"]["action"],
                                   "key": (remaining.get("key") or {}).get("action")}
            result["repaired"] = [want["provider"] for want in plan["update"]
                                  if want.get("rekey")]
        if verify:
            state = read_state(api, defs)
            result["state"] = state
            tests = {}
            for conn in state["connections"]:
                provider = conn.get("provider")
                ident = conn.get("id") or provider
                status, payload = request(
                    f"{api.base}/api/providers/{ident}/test", "POST", {},
                    timeout=SHORT_TIMEOUT, opener=api.opener)
                tests[provider] = {"status": status, "ok": test_ok(status, payload)}
            result["connectionsTested"] = tests
            # The live combo must hold the order this run derived (the ranking's
            # when there is one): a combo another applier reverted fails here.
            live = combo_model_refs(state.get("combo") or {})
            result["comboOrder"] = {"ok": live == list(models), "source": order["source"],
                                    "live": live, "want": list(models)}
            # The key must still name every allowlist model: pick-model.py's
            # per-provider routes go through it.
            have = sorted((state.get("key") or {}).get("allowedModels") or [])
            result["keyModels"] = {"ok": have == sorted(allowed),
                                   "missing": sorted(set(allowed) - set(have)),
                                   "extra": sorted(set(have) - set(allowed))}
            if Path(SECRETS, INFERENCE_SECRET).exists():
                result["guard"] = guard_proof(defs["inference"],
                                              read_secret(INFERENCE_SECRET),
                                              defs["combo"]["name"], allowed,
                                              route_probes(allowed))
            else:
                result["guard"] = {"ok": False,
                                   "reason": f"no {INFERENCE_SECRET} in {SECRETS}"}
        print(json.dumps(result, sort_keys=True))
        if verify:
            return 0 if result.get("guard", {}).get("ok") and \
                not result.get("failed") and result["comboOrder"]["ok"] and \
                result["keyModels"]["ok"] and \
                all(item["ok"] for item in result["connectionsTested"].values()) else 1
        if result.get("failed"):
            print(f"omniroute-free: {len(result['failed'])} connection(s) failed; the combo "
                  "holds only the connections the gateway has", file=sys.stderr)
            return 1
        return 0
    except Unreachable as e:
        print(f"omniroute-free: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    except (Rejected, Drift) as e:
        print(f"omniroute-free: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
