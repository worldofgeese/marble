#!/usr/bin/env python3
"""Render Marble's free-model ranking from the checked-in evidence floor
(bead home-manager-832c.10.11).

The combo `marble-free` used to be written in provider groups, strongest
provider first, so its order was an accident of how the definitions file was
laid out. This script derives the one thing the combo needs — the order — from
evidence:

    human_pin   a person overrode the model's place (tiers.json)
    cited       a measured number in assets/model-rank.json, newest source first
    classified  a pass put the model on a tier with a recorded reason
    unranked    nothing vouches for it: last, in catalog order, never promoted

A model the table's `limits` section rules out (a prompt or output cap under
the session OpenCode sends) keeps its place in the order but stays out of the
combo, with the reason under `unfit` (beads home-manager-832c.10.22, .10.24).

`assets/model_catalog.py` writes the catalog this reads; when it is absent the
checked-in evidence and the pass's own tier file still produce a ranking.
`assets/combo-health.py` writes the gateway's own count of each combo member's
answers (gateway-health.json); a member that answered none of its last 10 or
more requests stays out of the combo the same way, under `unfit`. That file is
the gateway's view, not evidence: when it is missing, old or broken the ranking
is rendered without it.

    model_rank.py                 render, write model-ranking.json and *.prev.json
    model_rank.py --check         compare the stored ranking with a fresh render
    model_rank.py --status        the condition order's check: exit 0 = a pass is due
                                  (never within MIN_INTERVAL of the last run, nor
                                  while a pass or request is open or due)
    model_rank.py --needs-classify  the model step's gate: the ids no rule covers

Exit codes, shared with the condition order and the pass steps:

    0   rendered / current in --check / a pass is due in --status
    1   the ranking changed in --check / current in --status / nothing to classify
    75  the state directory is not writable: nothing was written
    78  the evidence table, the catalog or the tier file is unusable

The renderer reads no credential and writes none: every file it touches holds
model ids, dates and numbers (docs/adr/0003).
"""
import json
import os
import sys
import importlib.util
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# assets/exitcodes.py: the one exit-code contract (bead home-manager-832c.11.16).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
from exitcodes import EX_CONFIG, EX_TEMPFAIL, enable_events, report_broken  # noqa: E402

sys.dont_write_bytecode = True  # no __pycache__ in the city

ASSETS = Path(__file__).resolve().parent
sys.path.insert(0, str(ASSETS))
import model_providers  # noqa: E402

EVIDENCE_FILE = ASSETS / "model-rank.json"
STATE = Path(os.environ.get("MARBLE_MODEL_STATE") or "/srv/marble/state/models")
RANKING_FILE = STATE / "model-ranking.json"
PREV_FILE = STATE / "ranking.prev.json"
CATALOG_FILE = STATE / "catalog.json"
TIERS_FILE = STATE / "tiers.json"
# The gateway's per-member answers, written by assets/combo-health.py
# (orders/combo-health.toml, every 2 h).
HEALTH_FILE = STATE / "gateway-health.json"
# 2026-12-19 to 12-23 the combo head answered none of 1401 requests; each one
# waited 20 s for headers, then 504, and every combo request paid that before
# it fell through. A member is "not answering" when the gateway sent it at least
# DEAD_MIN_REQUESTS in the report's window and none succeeded. Ten keeps one
# unlucky timeout from dropping a model; it is still far fewer than 1401.
DEAD_MIN_REQUESTS = 10
# A report older than this is history, not the gateway's view: three missed
# 2 h runs and the ranking goes on without it.
HEALTH_MAX_AGE = timedelta(hours=6)

TTL_DAYS = 90
# The order's real minimum interval (bead home-manager-832c.10.15): Gas City
# 1.5.1 reads no cooldown on a condition order, so --status holds a due ranking
# back until this long after the last run's catalog step started.
MIN_INTERVAL = timedelta(hours=1)
# orders/model-rank.toml check_timeout: --status runs under it (workflows.deadline).
CHECK_TIMEOUT = 60
SCHEMA = 1


class Bad(Exception):
    """An input the renderer refuses to guess about (exit 78)."""


# --- inputs ---------------------------------------------------------------

def read_json(path, what):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Bad(f"{what} {path}: {e}") from e


def read_optional(path, what, default):
    """A file a pass may not have written yet; a corrupt one is still refused."""
    if not Path(path).exists():
        return default
    return read_json(path, what)


def as_day(value, what):
    try:
        return date.fromisoformat(str(value))
    except ValueError as e:
        raise Bad(f"{what}: {value!r} is not an ISO day") from e


def normalize(raw, rule, sources):
    """Map a source's own number onto the shared 0-100 scale."""
    kind = rule.get("kind")
    if kind == "linear":
        lo, hi = rule["from"]
        to_lo, to_hi = rule["to"]
        position = (float(raw) - float(lo)) / (float(hi) - float(lo))
    elif kind == "aa-to-elo":
        elo = float(rule["intercept"]) + float(rule["slope"]) * float(raw)
        target = rule.get("then")
        if target not in sources:
            raise Bad(f"source {target!r} is missing from the table")
        return normalize(elo, sources[target]["normalize"], sources)
    else:
        raise Bad(f"unknown normalization {kind!r}")
    # No ceiling: a source may publish above the band it is normalized on, and a
    # linear map keeps the order either way. Nothing goes below the floor.
    return round(max(to_lo, to_lo + position * (to_hi - to_lo)), 2)


def evidence(table, today):
    """Validate the checked-in floor and return ref -> entry with its score."""
    sources = table.get("sources")
    models = table.get("models")
    if not isinstance(sources, dict) or not sources:
        raise Bad("model-rank.json: no sources")
    if not isinstance(models, dict) or not models:
        raise Bad("model-rank.json: no models")
    out = {}
    for ref, entry in models.items():
        if not isinstance(entry, dict):
            raise Bad(f"{ref}: not an object")
        source = entry.get("source")
        if source not in sources:
            raise Bad(f"{ref}: source {source!r} is not in sources")
        note = str(entry.get("note") or "").strip()
        if not note:
            raise Bad(f"{ref}: the note is blank, so the row cannot be audited")
        observed = as_day(entry.get("observed"), f"{ref}: observed")
        expires = observed + timedelta(days=TTL_DAYS)
        if entry.get("expires") != expires.isoformat():
            raise Bad(f"{ref}: expires {entry.get('expires')!r} is not "
                      f"{expires.isoformat()} (observed + {TTL_DAYS} days)")
        score = normalize(entry.get("raw"), sources[source]["normalize"], sources)
        declared = entry.get("score")
        if not isinstance(declared, (int, float)) or abs(declared - score) > 0.01:
            raise Bad(f"{ref}: score {declared!r} is not {score} for raw "
                      f"{entry.get('raw')!r} from {source}")
        out[ref] = {"score": score, "source": source, "observed": observed.isoformat(),
                    "fresh": expires >= today, "note": note}
    return out


def positive_int(value, what):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise Bad(f"{what}: {value!r} is not a positive whole number of tokens")
    return value


def request_limits(table):
    """(session, limits): what a combo member must serve, and each model's caps.

    beads home-manager-832c.10.22, .10.17 and .10.24: a model whose provider
    caps the prompt (`max_input`: a provider's free tokens-per-minute budget or the
    context window) under the session's `prompt_tokens`, or the output
    (`max_output`) under the `max_tokens` OpenCode sends, answers 413 or 400 to
    every real request. An absent section rules nothing out.
    """
    section = (table or {}).get("limits")
    if section is None:
        return None, {}
    if not isinstance(section, dict):
        raise Bad("model-rank.json: limits is not an object")
    session = section.get("session")
    if not isinstance(session, dict):
        raise Bad("model-rank.json: limits has no session")
    session = {"prompt_tokens": positive_int(session.get("prompt_tokens"), "limits.session.prompt_tokens"),
               "max_tokens": positive_int(session.get("max_tokens"), "limits.session.max_tokens")}
    out = {}
    for ref, entry in (section.get("models") or {}).items():
        if not isinstance(entry, dict):
            raise Bad(f"limits: {ref} is not an object")
        if not str(entry.get("note") or "").strip():
            raise Bad(f"limits: {ref}: the note is blank, so the limit cannot be audited")
        as_day(entry.get("observed"), f"limits: {ref}: observed")
        caps = {key: positive_int(entry[key], f"limits: {ref}: {key}")
                for key in ("max_input", "max_output") if key in entry}
        if not caps:
            raise Bad(f"limits: {ref} names neither max_input nor max_output")
        out[ref] = caps
    return session, out


def unfit(session, limits):
    """ref -> why that model cannot serve a session-sized request."""
    if not session:
        return {}
    out = {}
    for ref, caps in limits.items():
        reasons = []
        if caps.get("max_input", session["prompt_tokens"]) < session["prompt_tokens"]:
            reasons.append(f"takes at most {caps['max_input']} prompt tokens a request, "
                           f"under a {session['prompt_tokens']}-token session prompt")
        if caps.get("max_output", session["max_tokens"]) < session["max_tokens"]:
            reasons.append(f"caps output at {caps['max_output']} tokens, under the "
                           f"{session['max_tokens']} max_tokens OpenCode sends")
        if reasons:
            out[ref] = "; ".join(reasons)
    return out


def health_members(report):
    """The members of a combo-health report, or Bad when it is not one."""
    if not isinstance(report, dict) or report.get("ok") is not True:
        raise Bad("not an ok combo-health report")
    if not isinstance(report.get("checkedAt"), str):
        raise Bad("no checkedAt stamp")
    members = report.get("members")
    if not isinstance(members, dict):
        raise Bad("no members object")
    for ref, row in members.items():
        if not isinstance(row, dict):
            raise Bad(f"member {ref} is not an object")
        count, rate = row.get("requests"), row.get("successRate")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise Bad(f"member {ref}: requests {count!r} is not a count")
        if rate is not None and (isinstance(rate, bool) or not isinstance(rate, (int, float))):
            raise Bad(f"member {ref}: successRate {rate!r} is not a number")
    return members


def checked_at(report):
    """The report's stamp as an aware datetime, or Bad."""
    text = str(report.get("checkedAt") or "")
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise Bad(f"checkedAt {text!r} is not a time") from e
    if moment.tzinfo is None:
        raise Bad(f"checkedAt {text!r} has no zone")
    return moment


def read_health(state=STATE, now=None):
    """The gateway's combo-health report, or None when there is none to trust.

    The gateway's view must never break the ranking: a missing or unreadable
    file, or one older than HEALTH_MAX_AGE, is ignored without a word; a broken
    one is ignored with a note on stderr, never exit 78.
    """
    path = Path(state) / HEALTH_FILE.name
    try:
        text = path.read_text()
    except OSError:
        return None
    try:
        report = json.loads(text)
        health_members(report)
        moment = checked_at(report)
    except (ValueError, Bad) as e:
        print(f"model-rank: ignoring {path}: {e}", file=sys.stderr)
        return None
    if (now or datetime.now(timezone.utc)) - moment > HEALTH_MAX_AGE:
        return None
    return report


def not_answering(health):
    """ref -> why the gateway says that member answered nothing.

    Pure: the rule is DEAD_MIN_REQUESTS or more requests and a success rate of
    exactly 0 in the report's window. The recovery loop needs nothing more:
    once out of the combo the member gets no traffic and the next report has no
    requests for it (the gateway counts by combo position, and a reorder starts
    the counts again), so it is fit again and rejoins on the next ranking. If it
    is still dead it fails its next 10 requests and leaves again: about one
    probe of 10 slow requests per 2 h run, instead of every request waiting.
    """
    if not health:
        return {}
    window = str(health.get("range") or "24h")
    if window[:-1].isdigit():
        window = f"{window[:-1]} {window[-1]}"
    out = {}
    for ref, row in (health.get("members") or {}).items():
        count, rate = row.get("requests"), row.get("successRate")
        if isinstance(count, int) and count >= DEAD_MIN_REQUESTS and rate == 0 \
                and not isinstance(rate, bool):
            # No count and no stamp in the reason: they change with every
            # report, and a changed reason changes the render, so the
            # model-rank order would re-rank every 2 h while nothing moved.
            out[ref] = (f"the gateway answered none of {DEAD_MIN_REQUESTS} or more "
                        f"requests in {window}")
    return out


def session_unfit(evidence_file=EVIDENCE_FILE):
    """The models no session can run on, from the checked-in table (pick-model)."""
    return unfit(*request_limits(read_json(evidence_file, "evidence table")))


def catalog_refs(catalog):
    """The catalog's refs in catalog order, and the ids it saw disappear."""
    order = []
    providers = (catalog or {}).get("providers") or {}
    for name, block in providers.items():
        if not isinstance(block, dict):
            raise Bad(f"catalog: provider {name!r} is not an object")
        for model in block.get("models") or []:
            if not isinstance(model, str):
                raise Bad(f"catalog: provider {name!r} lists a non-string model")
            ref = f"{name}/{model}"
            if ref not in order:
                order.append(ref)
    retired = {ref: stamp for ref, stamp in ((catalog or {}).get("retired") or {}).items()}
    return order, retired


def tier_rules(table, sources, today):
    """The pass's own vouchers: human pins and classified tiers, if fresh."""
    models = (table or {}).get("models") or {}
    scale = ((sources.get("tiers") or {}).get("scale")
             or ((table or {}).get("scale") or {}))
    out = {}
    for ref, entry in models.items():
        if not isinstance(entry, dict):
            raise Bad(f"tiers: {ref} is not an object")
        status = entry.get("status")
        if status == "human_pin":
            out[ref] = {"group": 0, "position": int(entry.get("rank") or 999),
                        "score": None, "reason": entry.get("reason") or ""}
        elif status == "classified":
            tier = str(entry.get("tier"))
            at = as_day(entry.get("at"), f"tiers: {ref} at")
            if at + timedelta(days=TTL_DAYS) < today:
                continue
            if tier not in scale:
                raise Bad(f"tiers: {ref} has tier {tier!r}, not one of {sorted(scale)}")
            out[ref] = {"group": 2, "position": -float(scale[tier]),
                        "score": float(scale[tier]), "tier": tier,
                        "reason": entry.get("reason") or ""}
        elif status in (None, "unranked", "retired"):
            continue
        else:
            raise Bad(f"tiers: {ref} has status {status!r}")
    return out


def allowlist(path=None, defs=ASSETS / "omniroute-free.json"):
    """The model ids providers.json allows, in its order — the combo's membership.

    Mirrors `combo_models` in assets/omniroute-free.py: the gateway's own combo
    entry is skipped, because a combo cannot hold itself.
    """
    try:
        gateway = json.loads(Path(defs).read_text()).get("gateway_provider") or "omniroute"
    except (OSError, ValueError):
        gateway = "omniroute"
    try:
        rows = model_providers.rows(path or model_providers.FILE)
    except model_providers.Bad as e:
        raise Bad(str(e)) from e
    return [ref for provider, _label, _shared, models in rows if provider != gateway
            for ref in (models or [])]


# --- the ranking ----------------------------------------------------------

def build(evidence_table, catalog, tiers_table, today, allowed=None, health=None):
    """The ranking document. Deterministic: the same inputs give the same bytes.

    `health` is the gateway's combo-health report (read_health), or None.
    """
    sources = evidence_table
    cited = evidence(sources, today)
    unserving = unfit(*request_limits(sources))
    order, retired = catalog_refs(catalog)
    allowed = allowlist() if allowed is None else list(allowed)
    rules = tier_rules(tiers_table, sources, today)

    listed = set(order)
    # The ranking exists to order the combo, so it lists the allowlist's models
    # plus every model the evidence table or a pass vouches for: ranking the
    # gateway's whole catalog (500-odd ids on this deployment) would make the
    # pass pay for tiers it can never route to. A retired model leaves the
    # ranking even when the allowlist still names it, and a model nobody
    # vouches for is placed last, in catalog order, instead of being sorted away.
    wanted = set(allowed) | set(cited) | set(rules)
    refs = [ref for ref in order if ref not in retired and ref in wanted]
    for pool in (allowed, cited, rules):
        for ref in pool:
            if ref not in refs and ref not in retired:
                refs.append(ref)
    position = {ref: i for i, ref in enumerate(refs)}
    # Membership is providers.json's, never the ranking's (bead
    # home-manager-832c.10.18, decision (b)): a model the evidence ranks but the
    # table does not admit stays in `models` for the record, is marked
    # `admitted: false`, is listed under `not_admitted` with its reason, and is
    # never the head nor in the combo.
    admitted = set(allowed)

    rows = []
    for ref in refs:
        rule = rules.get(ref)
        cited_entry = cited.get(ref)
        if rule and rule["group"] == 0:
            row = {"ref": ref, "status": "human_pin", "score": cited_entry["score"]
                   if cited_entry else rule["score"], "source": "human_pin",
                   "reason": rule["reason"]}
            key = (0, rule["position"], position[ref])
        elif cited_entry:
            row = {"ref": ref, "status": "ranked", "score": cited_entry["score"],
                   "source": cited_entry["source"], "observed": cited_entry["observed"],
                   "fresh": cited_entry["fresh"], "note": cited_entry["note"]}
            key = (1, -cited_entry["score"], position[ref])
        elif rule and rule["group"] == 2:
            row = {"ref": ref, "status": "classified", "score": rule["score"],
                   "source": "tier", "tier": rule["tier"], "reason": rule["reason"]}
            key = (2, -rule["score"], position[ref])
        else:
            row = {"ref": ref, "status": "unranked", "score": None, "source": None,
                   "reason": "no entry in model-rank.json and no tier from a pass"}
            key = (3, 0, position[ref])
        row["catalog"] = ref in listed
        row["admitted"] = ref in admitted
        if ref in unserving:
            row["unfit"] = unserving[ref]
        rows.append((key, row))

    rows.sort(key=lambda pair: pair[0])
    models = [row for _key, row in rows]
    ranked = [row["ref"] for row in models if row["status"] != "unranked"]
    unranked = [row["ref"] for row in models if row["status"] == "unranked"]
    known = set(allowed)
    # A model that fails every session-sized request is ranked but never routed
    # to: it would only add a failover (and, on Groq, cool the account down).
    combo = [ref for ref in ranked + unranked if ref in known and ref not in unserving]
    # A member the gateway says answers nothing leaves the combo too: every
    # request would wait on it before falling through (see DEAD_MIN_REQUESTS).
    # Never the last one: a combo with no member is no route at all, and when
    # every member fails the fault is likely the gateway's, not the models'.
    silent = {ref: why for ref, why in not_answering(health).items() if ref in combo}
    kept = []
    if silent and len(silent) == len(combo):
        kept, silent = sorted(silent), {}
    if silent:
        combo = [ref for ref in combo if ref not in silent]
        for row in models:
            if row["ref"] in silent:
                row["unfit"] = silent[row["ref"]]
    providers = {ref.split("/", 1)[0] for ref in known}
    not_admitted = [
        {"ref": row["ref"], "status": row["status"],
         "reason": ("providers.json admits its provider but not this model"
                    if row["ref"].split("/", 1)[0] in providers
                    else "providers.json does not admit its provider")}
        for row in models if row["ref"] not in known]
    document = {
        "schema": SCHEMA,
        "ranked_at": today.isoformat(),
        "basis": {"evidence": EVIDENCE_FILE.name, "ttl_days": TTL_DAYS,
                  "tiers": TIERS_FILE.name, "catalog": CATALOG_FILE.name},
        "head": combo[0] if combo else None,
        "models": models,
        "order": [row["ref"] for row in models],
        "combo": combo,
        "unranked": unranked,
        "counts": {"models": len(models), "ranked": len(ranked),
                   "unranked": len(unranked), "combo": len(combo),
                   "not_admitted": len(not_admitted)},
        "dropped": sorted(known - set(combo)),
        "unfit": {ref: why for ref, why in sorted({**unserving, **silent}.items())
                  if ref in known},
        "not_admitted": not_admitted,
    }
    # Only when the gateway's view changed something, so a quiet report leaves
    # the stored ranking (and the order's check) as it was.
    if silent:
        document["not_answering"] = sorted(silent)
    if kept:
        document["not_answering_kept"] = {
            "refs": kept,
            "note": "every combo member answered none of its requests; "
                    "the combo is kept whole, since a combo with no member routes nowhere"}
    return document


def core(document):
    """The part --check compares: everything but the day it was rendered."""
    return {key: value for key, value in document.items() if key != "ranked_at"}


def differences(old, new):
    """The first few lines that say why a stored ranking is out of date."""
    lines = []
    if old.get("head") != new.get("head"):
        lines.append(f"head {old.get('head')} -> {new.get('head')}")
    old_order, new_order = old.get("order") or [], new.get("order") or []
    if old_order != new_order:
        moved = [ref for ref in new_order if ref in old_order and
                 old_order.index(ref) != new_order.index(ref)]
        lines.append(f"order changed ({len(moved)} moved, "
                     f"{len(new_order) - len(old_order)} added)")
    if (old.get("unranked") or []) != (new.get("unranked") or []):
        lines.append(f"unranked {len(old.get('unranked') or [])} -> "
                     f"{len(new.get('unranked') or [])}")
    for key in ("counts", "dropped", "not_answering"):
        if old.get(key) != new.get(key):
            lines.append(f"{key} {old.get(key)} -> {new.get(key)}")
    return lines or ["the stored ranking does not match a fresh render"]


# --- commands -------------------------------------------------------------

def inputs(state=STATE, evidence_file=EVIDENCE_FILE):
    table = read_json(evidence_file, "evidence table")
    catalog = read_optional(Path(state) / "catalog.json", "catalog", {})
    tiers = read_optional(Path(state) / "tiers.json", "tier file", {})
    return table, catalog, tiers


def render(today=None, state=STATE, evidence_file=EVIDENCE_FILE, allowed=None, now=None):
    table, catalog, tiers = inputs(state, evidence_file)
    return build(table, catalog, tiers, today or date.today(), allowed,
                 read_health(state, now))


def candidates(document, table, tiers):
    """The catalog ids no rule covers: what only a model step can vouch for."""
    cited = set((table.get("models") or {}))
    vouched = set((tiers or {}).get("models") or {})
    return [row["ref"] for row in document["models"]
            if row["status"] == "unranked" and row["catalog"]
            and row["ref"] not in cited and row["ref"] not in vouched]


def movement(previous, document):
    """How this ranking differs from the one before it, for the report line."""
    before = [row["ref"] for row in (previous or {}).get("models") or []]
    after = document["order"]
    common = [ref for ref in after if ref in before]
    moved = [ref for ref in common if before.index(ref) != after.index(ref)]
    previous_head = (previous or {}).get("head") or None
    return {"moved": len(moved), "previousHead": previous_head,
            "headChanged": bool(previous_head and previous_head != document["head"]),
            "added": [ref for ref in after if ref not in before],
            "gone": [ref for ref in before if ref not in after],
            "changed": (not previous) or core(previous) != core(document)}


def write(document, state=STATE):
    state = Path(state)
    try:
        state.mkdir(parents=True, exist_ok=True)
        target = state / "model-ranking.json"
        if target.exists():
            previous = read_optional(target, "stored ranking", {})
            (state / "ranking.prev.json").write_text(
                json.dumps(previous, indent=1, sort_keys=False) + "\n")
        target.write_text(json.dumps(document, indent=1, sort_keys=False) + "\n")
    except (OSError, Bad) as e:
        raise OSError(f"{state} is not writable: {e}") from e
    return target


def stale_reasons(document, catalog, table, tiers, state=STATE):
    """Why the ranking needs a pass. Empty means the stored ranking is right."""
    reasons = []
    stored_path = Path(state) / "model-ranking.json"
    if not stored_path.exists():
        reasons.append("no stored ranking yet")
    else:
        stored = read_json(stored_path, "stored ranking")
        if core(stored) != core(document):
            reasons.extend(differences(stored, document))
    if not catalog:
        reasons.append("no catalog yet")
    else:
        if catalog.get("stale"):
            reasons.append("catalog stale: " + ", ".join(catalog.get("stale_reasons") or ["unknown"]))
        for name, block in (catalog.get("providers") or {}).items():
            if isinstance(block, dict) and not block.get("ok", True):
                reasons.append(f"provider {name} did not answer")
    pending = candidates(document, table, tiers)
    if pending:
        reasons.append(f"{len(pending)} allowlist model(s) unvouched: {', '.join(pending[:3])}"
                       + (" ..." if len(pending) > 3 else ""))
    expired = [row["ref"] for row in document["models"]
               if row.get("status") == "ranked" and row.get("fresh") is False]
    if expired:
        reasons.append(f"{len(expired)} cited model(s) past their 90-day expiry: "
                       + ", ".join(expired[:3]) + (" ..." if len(expired) > 3 else ""))
    return reasons


def pass_gate():
    """Why model-rank must yield to a pass or request now, or None.

    assets/order-check.py owns the one-workflow-at-a-time rule; an error reads
    as "wait", as every order check does (bead home-manager-832c.11.17)."""
    try:
        name = "order_check"
        module = sys.modules.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(name, ASSETS / "order-check.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[name] = module
        return module.background_waits()
    except Exception as e:  # noqa: BLE001 - any failure holds the order back
        return f"the pass gate could not be read ({type(e).__name__})"


def hold(catalog, now=None):
    """Why a due ranking still waits: the minimum interval, then the passes."""
    now = now or datetime.now(timezone.utc)
    try:
        last = datetime.strptime((catalog or {}).get("updated") or "",
                                 "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        last = None
    if last and now - last < MIN_INTERVAL:
        after = (last + MIN_INTERVAL).strftime("%H:%M:%SZ")
        return f"the last run started {last.strftime('%H:%M:%SZ')}; the next not before {after}"
    waits = pass_gate()
    return f"waits: {waits}" if waits else None


def summary(document):
    counts = document["counts"]
    head = document["head"] or "none"
    line = (f"{counts['ranked']} ranked, {counts['unranked']} unranked, "
            f"{counts['combo']} in the combo; head {head}")
    if counts.get("not_admitted"):
        line += f"; {counts['not_admitted']} not admitted by providers.json"
    if document.get("not_answering"):
        line += f"; {len(document['not_answering'])} not answering at the gateway"
    if document.get("not_answering_kept"):
        line += "; every member is not answering, the combo is kept whole"
    return line


def broken(mode, error):
    """Exit 78 for unusable inputs. Under --status it is also a gc event: Gas
    City reads every nonzero check as "not due", so a broken ranking pipeline
    would otherwise never fire its order and nobody would hear of it (bead
    home-manager-832c.11.16)."""
    print(f"model-rank: {error}", file=sys.stderr)
    if mode == "status":
        report_broken("model-rank", f"model_rank.py --status exits {EX_CONFIG}: {error}")
    return EX_CONFIG


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode, state, evidence_file, today, quiet = "render", STATE, EVIDENCE_FILE, None, False
    while argv:
        arg = argv.pop(0)
        if arg in ("--check", "--status", "--needs-classify", "--render"):
            mode = arg.lstrip("-")
        elif arg == "--state-dir" and argv:
            state = Path(argv.pop(0))
        elif arg == "--evidence" and argv:
            evidence_file = Path(argv.pop(0))
        elif arg == "--today" and argv:
            today = as_day(argv.pop(0), "--today")
        elif arg == "--quiet":
            quiet = True
        else:
            print(__doc__.strip(), file=sys.stderr)
            return EX_CONFIG
    try:
        document = render(today, state, evidence_file)
        table, catalog, tiers = inputs(state, evidence_file)
    except Bad as e:
        return broken(mode, e)
    try:
        if mode == "check":
            stored_path = Path(state) / "model-ranking.json"
            if not stored_path.exists():
                print("model-rank: no stored ranking to check", file=sys.stderr)
                return 1
            stored = read_json(stored_path, "stored ranking")
            if core(stored) == core(document):
                print("model-rank: ranking is current: " + summary(document))
                return 0
            for line in differences(stored, document):
                print(f"model-rank: {line}")
            return 1
        if mode == "status":
            reasons = stale_reasons(document, catalog, table, tiers, state)
            if reasons:
                for line in reasons:
                    print(f"model-rank: {line}")
                held = hold(catalog)
                if held:
                    print(f"model-rank: due, but {held}")
                    return 1
                return 0
            print("model-rank: ranking is current: " + summary(document))
            return 1
        if mode == "needs-classify":
            pending = candidates(document, table, tiers)
            print(json.dumps({"candidates": pending}, sort_keys=True))
            return 0 if pending else 1
        target = write(document, state)
    except Bad as e:
        return broken(mode, e)
    except OSError as e:
        print(f"model-rank: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    if not quiet:
        print(f"model-rank: wrote {target}: " + summary(document))
    print(json.dumps({"head": document["head"], "counts": document["counts"],
                      "unranked": document["unranked"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    if "--status" in sys.argv[1:]:  # the condition order's check, never a test or a step
        from workflows import deadline
        deadline(CHECK_TIMEOUT)
        enable_events()
    sys.exit(main())
