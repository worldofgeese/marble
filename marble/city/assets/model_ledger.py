"""Marble's model quota ledger and free-model choice, shared by three callers.

The pass's pick (steps/pick-model.py) probes the candidates in order; the stall
order (stall-watch.py) and the fault sweep (fault-intake.py) move a session
stuck on a long quota retry to the next free one without probing it. All three
read the same providers.json rows and the same day-long quota blocks on the
workflow beads (bead home-manager-832c.10.6), so they import this module
instead of loading each other's scripts by path (architecture review candidate
12). marble_core/domain/model_ledger.py holds the pure rules; this module
reads bd, OpenCode's lists, the evidence files and the model file.

It needs no step environment: nothing here reads MARBLE_PASS or a step's
deadline. A caller names the pass a block is recorded for, and every call goes
through subprocess.run, which a step (steps/_common.py) or an order
(workflows.deadline) has already bounded to its own time.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ASSETS = Path(__file__).resolve().parent
if str(ASSETS) not in sys.path:
    sys.path.append(str(ASSETS))
import model_providers  # noqa: E402
from marble_core.domain import model_ledger as rules  # noqa: E402
from marble_core.domain.model_ledger import (  # noqa: E402,F401
    GATEWAY, QUOTA_META_KEY, QUOTA_TTL_SECONDS, parse_stamp, quota_key, quota_parts, ref_of,
    utc_stamp,
)

# The allowlist is data, assets/providers.json (bead home-manager-832c.10.16):
# each provider's OpenCode id, its name for Tao, whether one limit covers all
# its free models, and the models it may use (None: every free model it lists),
# in the order the pick tries them.
# The rows are read on first use, not at import: the stall order's pane peek
# needs no provider list, so a broken providers.json fails a recovery, never
# the peek.
_ROWS = {}
MODEL_FILE = Path("/srv/marble/model")  # opencode.json: model
SMALL_MODEL_FILE = Path("/srv/marble/small-model")  # opencode.json: small_model (fast tier)
# The gateway's definitions file: it names the providers the gateway serves only
# through its combo (combo_only), which the pick cannot call directly.
DEFS = ASSETS / "omniroute-free.json"
BENCH_FILE = Path("/srv/marble/model-bench.json")
CITY = os.environ.get("GC_CITY") or str(ASSETS.parent)
QUOTA_EVENT_TYPE = "marble.model.quota"


def providers():
    """providers.json's rows: (OpenCode id, label, shared limit, allowed refs or None)."""
    if "rows" not in _ROWS:
        _ROWS["rows"] = model_providers.rows()
    return _ROWS["rows"]


def preferred():
    """The model the pick tries first (providers.json)."""
    if "preferred" not in _ROWS:
        _ROWS["preferred"] = model_providers.preferred()
    return _ROWS["preferred"]


def run(*args, timeout=60, cwd=CITY):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def bd_json(*args):
    if args and args[0] == "list":
        fields = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--metadata-field"]
        seen = {}
        meta_args = [a for f in fields for a in ("--metadata-field", f)]
        for st in ("open", "in_progress", "blocked", "closed"):
            out = run("gc", "ready", "--status", st, "--json", "--limit", "0", *meta_args).stdout.strip()
            for b in (json.loads(out) if out else []):
                seen[b["id"]] = b
        return list(seen.values())
    out = run("gc", "bd", *args, "--json").stdout.strip()
    return json.loads(out) if out else []


def opencode_provider(provider):
    """The OpenCode provider a providers() row is called through."""
    return rules.opencode_provider(provider, providers())


def route(provider, ref):
    """The OpenCode model id for one allowlist ref of a provider."""
    return rules.route(provider, ref, providers())


def blocked_providers(quotas):
    """Providers whose one free limit covers every model they list (issue #211)."""
    return rules.blocked_providers(quotas, providers())


def load_quotas(list_beads=None):
    """Merge unexpired blocks from every workflow bead; the newest one wins.

    list_beads (default: bd_json) is the caller's bd reader.
    """
    beads = (list_beads or bd_json)("list", "--all", "--metadata-field", "gc.kind=workflow",
                                    "--limit", "0")
    return rules.merge_quotas(beads, datetime.now(timezone.utc))


def record_quota(provider, model, detail, sid, pass_id, runner=None):
    """Remember a long limit seen in pass_id for a day and emit a best-effort audit event.

    pass_id is the workflow root the block is recorded on; runner (default: run)
    is the caller's command runner.
    """
    entry = rules.quota_entry(detail, sid, pass_id, datetime.now(timezone.utc))
    payload = {"provider": provider, "model": model, **entry}
    try:
        (runner or run)(
            "gc", "event", "emit", QUOTA_EVENT_TYPE,
            "--payload", json.dumps(payload, sort_keys=True, separators=(",", ":")),
            "--subject", pass_id, "--message", f"{model}: {entry['error_text']}", timeout=60)
    except Exception as e:  # noqa: BLE001 - the event is an audit only; it never fails the caller
        print(f"model_ledger: quota event not emitted: {type(e).__name__}: {str(e)[:200]}",
              file=sys.stderr)
    return entry


def free_models(provider):
    """One provider's list in OpenCode: {id: metadata}, free and active models only."""
    proc = run("opencode", "models", provider, "--verbose", timeout=90, cwd=tempfile.gettempdir())
    if proc.returncode != 0:
        raise RuntimeError(f"opencode models {provider} exited {proc.returncode}: "
                           f"{proc.stderr.strip()[-200:]}")
    models, current, lines = {}, None, []
    head = re.compile(re.escape(provider) + r"/\S*")
    for line in proc.stdout.splitlines() + [f"{provider}/"]:
        if head.fullmatch(line.strip()):
            if current:
                models[current] = json.loads("\n".join(lines))
            current, lines = line.strip(), []
        else:
            lines.append(line)
    return {mid: m for mid, m in models.items()
            if m.get("status", "active") == "active"
            and not any((m.get("cost") or {}).get(k) for k in ("input", "output"))}


def combo_only(path=None):
    """Providers the gateway serves through its combo, so a direct call cannot work.

    omniroute-free.json names them under `combo_only`: they are gateway
    connections with no OpenCode block (`opencode models <provider>` has nothing
    to read), and their models still reach the pass through `marble-free`. A
    provider listed here is skipped instead of spending a doomed call on it.
    """
    try:
        defs = json.loads(Path(path or DEFS).read_text())
    except (OSError, ValueError):
        return set()
    served = defs.get("combo_only") if isinstance(defs, dict) else None
    return set(served) if isinstance(served, dict) else set()


def session_unfit():
    """ref -> why that model cannot serve a session (assets/model-rank.json limits).

    A model whose cap is under the session OpenCode sends fails every request
    (beads home-manager-832c.10.22, .10.24), so no caller chooses it. A table
    the ranking cannot read rules nothing out here: the ranking's own check
    refuses it, and the pick's probe still stands between it and a model.
    """
    try:
        import model_rank
        return model_rank.session_unfit()
    except Exception:  # noqa: BLE001 - see the docstring
        return {}


def bench_scores(path=None, max_age_hours=48):
    """Read real-task benchmark results from /srv/marble/model-bench.json.

    Returns {model_id: {"json_ok": bool, "latency_s": float}} when fresh,
    otherwise {} so default ordering is preserved (bead home-manager-832c.15.3).
    """
    bench_path = Path(path) if path is not None else BENCH_FILE
    try:
        data = json.loads(bench_path.read_text(encoding="utf-8"))
        generated = parse_stamp(data.get("generated", ""))
        if generated is None:
            return {}
        if datetime.now(timezone.utc) - generated > timedelta(hours=max_age_hours):
            return {}
        out = {}
        for row in data.get("results", []):
            mid = row.get("model")
            if mid:
                out[mid] = {
                    "json_ok": bool(row.get("json_ok", False)),
                    "latency_s": float(row.get("latency_s", 999.0)),
                }
        return out
    except Exception:  # noqa: BLE001 - missing or unreadable benchmark is non-fatal
        return {}


def _load_outcomes():
    try:
        import model_outcomes
        return model_outcomes.outcome_scores()
    except Exception:  # noqa: BLE001 - outcome ledger is advisory
        return {}


def apply_bench_order(order, scores, preferred=None, outcomes=None):
    """Demote models that failed real-task JSON compliance or repeatedly reverted."""
    if outcomes is None:
        outcomes = _load_outcomes()
    return rules.bench_order(order, scores, preferred, outcomes)


def candidates(gone, tried, lister=None, unfit=None):
    """[(model, provider, metadata)] in order. Writes what it skips to tried.

    `model` is the OpenCode id the probe and the pass use; `gone` may name it
    or its plain id. Each OpenCode provider's list is read once, through
    lister (default: free_models); unfit defaults to session_unfit().
    """
    lister = lister or free_models
    unfit = session_unfit() if unfit is None else unfit
    out = []
    served = combo_only()
    scores = bench_scores()
    gone = {ref_of(g) for g in gone}
    lists = {}
    preferred_model = preferred()
    for provider, label, _, allowed in providers():
        if provider in served:
            tried.append(f"{label}: served through the gateway's combo")
            continue
        via = opencode_provider(provider)
        if via not in lists:
            try:
                lists[via] = lister(via)
            except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
                lists[via] = e
        models = lists[via]
        if isinstance(models, Exception):
            tried.append(f"{label}: cannot read its model list ({models})")
            continue
        if allowed is not None:
            routes = {route(provider, ref) for ref in allowed}
            models = {mid: m for mid, m in models.items() if mid in routes}
        for mid in sorted(mid for mid in models if ref_of(mid) in gone):
            tried.append(f"{mid}: treated as gone")
        models = {mid: m for mid, m in models.items() if ref_of(mid) not in gone}
        for mid in sorted(mid for mid in models if ref_of(mid) in unfit):
            tried.append(f"{mid}: cannot serve a session: {unfit[ref_of(mid)]}")
        models = {mid: m for mid, m in models.items() if ref_of(mid) not in unfit}
        if allowed is not None:
            order = [route(provider, ref) for ref in allowed
                     if route(provider, ref) in models]
        else:
            order = sorted(models, key=lambda mid: (models[mid].get("release_date") or "", mid),
                           reverse=True)
            if preferred_model in order:
                order.remove(preferred_model)
                order.insert(0, preferred_model)
        order = apply_bench_order(order, scores, preferred=preferred_model if provider == "opencode" else None)
        if provider == "opencode" and preferred_model not in order and preferred_model not in gone:
            tried.append(f"{preferred_model}: not in the no-key list")
        out += [(mid, provider, models[mid]) for mid in order]
    return out


def next_free_model(quotas, gone=(), lister=None):
    """The candidate the pick would try next, without probing it.

    The stall order and the fault sweep call this when a running session is
    stuck on a long quota retry: the answer is the model to restart that
    session on. A blocked id, a gone id, and every model of a provider whose
    one free limit is used up are never the answer. (None, None, tried) means
    every provider is exhausted: the pass ends `no-free-model`, and nothing is
    paid for (ADR-0003).
    """
    skip = blocked_providers(quotas)
    tried = []
    for model, provider, _meta in candidates(set(gone) | set(quotas), tried, lister):
        if provider not in skip:
            return model, provider, tried
    return None, None, tried


def pick_small_model(fallback: str, city_dir: Path | None = None) -> str:
    """Choose the best fast-tier OmniRoute model (e.g. Groq) for OpenCode's
    small_model slot (short title/summary prompts), falling back to fallback."""
    try:
        from marble_core.domain.models import eligible_models_for_tier
        cdir = city_dir or ASSETS.parent
        oc = json.loads((cdir / "opencode.json").read_text())
        wl = [m for m in (oc.get("provider", {}).get("omniroute", {}).get("whitelist") or []) if m != "marble-free"]
        rank_p = ASSETS / "model-rank.json"
        limits = (json.loads(rank_p.read_text()).get("limits") or {}).get("models") or {} if rank_p.exists() else {}
        fast = eligible_models_for_tier("fast", wl, limits)
        if fast:
            return f"omniroute/{fast[0]}"
    except Exception as e:  # noqa: BLE001 - the fallback model is always usable
        print(f"model_ledger: fast tier unreadable, using {fallback}: {type(e).__name__}: {str(e)[:200]}",
              file=sys.stderr)
    return fallback


def use(model):
    """Make the pass's model steps run on model: write the model file and close
    the maintainer's open sessions, which keep the model they started with."""
    MODEL_FILE.write_text(model + "\n")
    try:
        SMALL_MODEL_FILE.write_text(pick_small_model(model) + "\n")
    except OSError:
        pass
    listing = json.loads(run("gc", "session", "list", "--json", "--template", "maintainer").stdout)
    for s in listing.get("sessions") or []:
        if not s.get("closed"):
            run("gc", "session", "close", s["id"]).check_returncode()


def model_in_use():
    """The model the running sessions started with: the pick writes this file."""
    try:
        return MODEL_FILE.read_text().strip()
    except OSError:
        return ""


def peek_quota(session_id):
    """The line in a session's pane that names a long quota retry, or None."""
    try:
        proc = run("gc", "session", "peek", session_id, "--lines", "200")
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return rules.quota_retry_line(proc.stdout)
