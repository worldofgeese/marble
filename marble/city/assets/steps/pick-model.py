#!/usr/bin/env python3
"""Pick the pass's model (spec: Forgejo issue #27, "Models"; built in issues
#31, #159 and #211).

Passes run only on free models, through OpenCode. The candidates are the rows of
assets/providers.json, in its order (each row says why it is there):

1. OpenCode Zen with no key: DeepSeek V4.1 Flash Free, then the other free Zen
   models, newest first. Without a key, OpenCode lists only free Zen models.
2. The OmniRoute gateway's combo, `omniroute/marble-free`: the combo routes
   only free upstream models (omniroute-free.json, omniroute-free.py).
3. The NVIDIA API catalog: the models its row lists, in order. Each one did a
   whole classify in a probe before it went on the list. The catalog's trial
   endpoints have rate limits and send no bill.
4. The Groq free tier: gpt-oss-120b first, then Qwen3.8 27B. Groq caps each
   model per day and each minute, so one cap never covers the other id (bead
   home-manager-832c.10.4).
5. Google AI Studio: Flash 3 Preview, then Flash Lite 3.1. AI Studio caps
   each free model on its own counters.
6. The Cohere trial tier: Command A, then Command R Plus. One monthly token
   pool covers both ids.
7. The Kilo Gateway free tier: Kilo's free router, then Nemotron 3.5
   Lightning, each on its own bucket.
8. Cloudflare Workers AI's free allocation: Llama 3.3 70B, then Qwen 2.5
   Coder. One account-wide neuron pool covers both.

A model whose request limits in assets/model-rank.json (`limits`) cannot take
the session OpenCode sends is skipped with its reason: today the Groq ids
(7-8k tokens a minute against a 15k-token minimum prompt), the Cohere ids
(output capped under OpenCode's max_tokens 32000) and the Workers AI ids
(24-32k context). Beads home-manager-832c.10.22 and .10.24.

Every provider after Zen is reached through the gateway (bead
home-manager-832c.10.23): the pass mounts one inference key,
factory_omniroute_api_key, and opencode.json holds one provider block,
`omniroute`. The key may name the combo and each allowlist model, so the pick
still tries one provider at a time, as `omniroute/<provider>/<model>` (for
example `omniroute/groq/openai/gpt-oss-120b`); the provider keys live in the
gateway, never in the pass. Quota blocks and `gone` keep the plain
`<provider>/<model>` id, so a block recorded before the move still applies.

A gateway with nothing free left answers with its own error shape; that is a
short outage of the combo, not a long limit, so the pick falls through to the
next provider and the next pass retries the gateway. When the gateway serves
the pass, the pick asks it which upstream answered and records that `model`
field in the pass dir (model-proof.json) and as marble.model.served, so the
Report shows what actually ran.

The pick reads the lists (`opencode models <provider> --verbose`: free, active
models; once for Zen, once for the gateway) and sends a candidate one probe
request (`opencode run`). A provider the definitions name `combo_only` in
omniroute-free.json reaches the pass only through the combo, so it is skipped
with a line of reason (none is, since bead home-manager-832c.10.23). A
candidate that fails the probe moves the pick to the next one. A
quota, rate or timeout failure on Zen skips the other Zen models too, because
one free limit covers all of them. When every candidate fails, the pass ends
with nothing changed and no message: the next pass is the retry. When no
provider lists a free model, one Notice says that no free model is left.

The pick goes to /srv/marble/model, which OpenCode reads as `model` and
`small_model` (marble/city/opencode.json), so the pass's model steps run on
it. The city sets no `option_defaults` model, so Gas City passes no --model.
The pick closes the maintainer's open sessions first: a session started for
an earlier pass keeps the model it started with. The stall order asks this
module for `next_free_model()` when a running session is stuck on a long quota
retry, so the order and the pick choose from the same providers.json rows and the
same quota blocks (bead home-manager-832c.10.6). The pick also goes to the
root bead as marble.model. When it differs from the previous pass's model,
one silent Notice tells Tao the model and the provider. The formula var `gone`
names models to treat as gone, comma-separated, for rehearsals. A pass that
ends here records marble.failure on its root bead, and run-step.py then skips
its other steps except the request count.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import PASS, PASS_DIR, budget, clip, done, sentences  # noqa: E402

sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
import model_providers  # noqa: E402

# The allowlist is data, assets/providers.json (bead home-manager-832c.10.16):
# each provider's OpenCode id, its name for Tao, whether one limit covers all
# its free models, and the models it may use (None: every free model it lists),
# in the order the pick tries them. A provider that can send a bill never goes
# there (issue #211); the rows say why each provider and model is on it.
PREFERRED = model_providers.preferred()
PROVIDERS = model_providers.rows()
MODEL_FILE = Path("/srv/marble/model")  # opencode.json: model
SMALL_MODEL_FILE = Path("/srv/marble/small-model")  # opencode.json: small_model (fast tier)
# The OpenCode provider that reaches every listed provider (bead
# home-manager-832c.10.23). A provider with no model list (Zen) is OpenCode's
# own and needs no key; every other provider is a gateway route.
GATEWAY = "omniroute"
# The gateway's definitions file: it names the providers the gateway serves only
# through its combo (combo_only), which the pick cannot call directly.
DEFS = Path(__file__).resolve().parents[1] / "omniroute-free.json"
# The ranking's evidence table also holds each model's request limits; a model
# whose cap is under the session OpenCode sends fails every request (beads
# home-manager-832c.10.22, .10.24), so the pick never chooses it.
MODEL_RANK = Path(__file__).resolve().parents[1] / "model_rank.py"
CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])
PROBE_TIMEOUT = 60
# run-step.py stops a step after 270 s: start no probe that can end after this.
DEADLINE = 230
PROBE_TITLE = "marble-probe"  # count.py: a titled session costs no title request
QUOTA = re.compile(r"usage limit|usage exceeded|rate limit|quota", re.I)
# A long limit, not an ordinary short rate limit: OpenCode Zen's free limit, and the
# OpenAI-compatible shapes the gateway and the NVIDIA catalog use.
QUOTA_LONG = re.compile(r"\bfree usage (?:limit reached|exceeded)\b|\binsufficient_quota\b"
                        r"|\bexceeded your current quota\b", re.I)
# A provider that names the hour it will retry is telling us the limit is long,
# not that the request hit a short rate limit. The stall order matches the same
# shape in a session's peek output.
LONG_RETRY = re.compile(r"\bretry(?:ing)? in (?:an? )?\d+\s*(?:h|hrs?|hours?)\b", re.I)
# A gateway with nothing free left answers with its own shape. That is a short
# outage of the combo, never a long block: the next pass retries the gateway.
GATEWAY_DRY = re.compile(
    r"no (?:free|available) (?:model|models|provider|providers|account|accounts|upstream|upstreams)"
    r"|all (?:upstreams?|providers?|accounts?) (?:failed|exhausted|unavailable)"
    r"|free tier\b[^.]{0,60}\bexhaust", re.I)
QUOTA_META_KEY = "marble.model_quota"
GATEWAY_META_KEY = "marble.model.served"
PROOF_FILE = "model-proof.json"
# A pass step stops after 270 s: leave room for the proof call after the probe.
GATEWAY_PROOF_RESERVE = 40
QUOTA_EVENT_TYPE = "marble.model.quota"
QUOTA_TTL_SECONDS = 24 * 60 * 60
START = time.monotonic()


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


def _utc_stamp(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def ref_of(model):
    """The plain `<provider>/<model>` id of an OpenCode model id.

    A gateway route (`omniroute/groq/openai/gpt-oss-120b`) names the provider
    behind the gateway; its plain id is the PROVIDERS entry. The combo
    (`omniroute/marble-free`) and Zen ids are their own plain ids.
    """
    head, _, rest = model.partition("/")
    return rest if head == GATEWAY and "/" in rest else model


def opencode_provider(provider):
    """The OpenCode provider a PROVIDERS entry is called through."""
    listing = next((p[3] for p in PROVIDERS if p[0] == provider), None)
    return provider if provider == GATEWAY or listing is None else GATEWAY


def route(provider, ref):
    """The OpenCode model id for one allowlist ref of a provider."""
    via = opencode_provider(provider)
    return ref if via == provider else f"{via}/{ref}"


def quota_key(provider, model):
    """One key per provider/model, the plain id (a gateway route's is its upstream's)."""
    ref = ref_of(model)
    if ref != model:
        return ref
    return model if model.startswith(provider + "/") else f"{provider}/{model}"


def quota_parts(detail):
    """Recover the error name and clipped text from probe's detail line."""
    head, _, text = detail.partition(":")
    match = re.search(r"[A-Za-z_][A-Za-z0-9_]*", head)
    return (match.group(0) if match else "unknown", clip(text or detail, 160))


def session_id(event):
    """A non-empty session id from the error event itself, never a guess."""
    for holder in (event, event.get("properties") or {}):
        if not isinstance(holder, dict):
            continue
        for name in ("sessionID", "sessionId"):
            value = holder.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def load_quotas():
    """Merge unexpired blocks from every workflow bead; the newest one wins."""
    now = datetime.now(timezone.utc)
    best = {}
    beads = bd_json("list", "--all", "--metadata-field", "gc.kind=workflow",
                    "--limit", "0")
    for bead in beads:
        raw = (bead.get("metadata") or {}).get(QUOTA_META_KEY)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            entries = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entries, dict):
            continue
        for key, item in entries.items():
            if not isinstance(key, str) or not isinstance(item, dict):
                continue
            until = _parse_stamp(item.get("until"))
            if until is None or until <= now:
                continue
            rank = (until, str(bead.get("created_at") or ""))
            if key in best and rank <= best[key][0]:
                continue
            source = item.get("source_session")
            best[key] = (rank, {
                "until": _utc_stamp(until),
                "error_class": str(item.get("error_class") or "unknown"),
                "error_text": clip(item.get("error_text") or "", 160),
                "source_session": source if isinstance(source, str) and source.strip() else None,
                "pass": str(item.get("pass") or ""),
            })
    return {key: value for key, (_, value) in best.items()}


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


def probe(model):
    """One request through OpenCode. Returns (kind, detail, session_id).

    'quota' is the long free-tier limit. 'rejected' is a client error other
    than 429. 'temporary' is a short rate limit, a 5xx, a timeout or an
    unknown error. The session id comes from the same error event.
    """
    with tempfile.TemporaryDirectory(prefix="marble-probe-") as tmp:
        try:
            proc = run("opencode", "run", "-m", model, "--format", "json", "--title", PROBE_TITLE,
                       "Reply with the single word OK.", timeout=PROBE_TIMEOUT, cwd=tmp)
        except subprocess.TimeoutExpired:
            return "temporary", f"no answer within {PROBE_TIMEOUT}s", None
    events = []
    for line in proc.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    errors = [e for e in events if isinstance(e, dict) and e.get("type") == "error"]
    if errors:
        event = errors[0]
        err = event.get("error") or {}
        data = err.get("data") or {}
        code = data.get("statusCode")
        message = str(data.get("message", ""))
        detail = f"{err.get('name')} {code or ''}: {clip(message, 160)}".strip()
        sid = session_id(event)
        if QUOTA_LONG.search(message) or LONG_RETRY.search(message):
            return "quota", detail, sid
        if GATEWAY_DRY.search(message):
            return "temporary", detail, sid
        if (err.get("name") == "APIError" and isinstance(code, int) and 400 <= code < 500
                and code != 429 and not data.get("isRetryable") and not QUOTA.search(message)):
            return "rejected", detail, sid
        return "temporary", detail, sid
    if proc.returncode != 0 or not any(e.get("type") == "step_finish" for e in events):
        return "temporary", f"opencode run exited {proc.returncode}: {clip(proc.stderr, 160, tail=True)}", None
    return "ok", "answered the probe", None


def previous_model():
    passes = [b for b in bd_json("list", "--all", "--metadata-field", "gc.kind=workflow",
                                 "--limit", "0")
              if b.get("id") != PASS and (b.get("metadata") or {}).get("marble.model")]
    if not passes:
        return None
    return max(passes, key=lambda b: b.get("created_at") or "")["metadata"]["marble.model"]


def notice(subject, body):
    return _common.notify(subject, body, False, f"marble-model-{PASS}")


def record_quota(provider, model, detail, sid):
    """Remember a long limit for a day and emit a best-effort audit event."""
    error_class, error_text = quota_parts(detail)
    until = _utc_stamp(datetime.now(timezone.utc) + timedelta(seconds=QUOTA_TTL_SECONDS))
    entry = {
        "until": until,
        "error_class": error_class,
        "error_text": error_text,
        "source_session": sid if isinstance(sid, str) and sid.strip() else None,
        "pass": PASS,
    }
    payload = {"provider": provider, "model": model, **entry}
    try:
        run("gc", "event", "emit", QUOTA_EVENT_TYPE,
            "--payload", json.dumps(payload, sort_keys=True, separators=(",", ":")),
            "--subject", PASS, "--message", f"{model}: {error_text}", timeout=60)
    except Exception as e:  # noqa: BLE001 - the event is an audit only; it never fails the pick
        print(f"pick-model: quota event not emitted: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    return entry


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


def session_unfit(path=None):
    """ref -> why that model cannot serve a session (assets/model-rank.json limits).

    A table the ranking cannot read rules nothing out here: the ranking's own
    check refuses it, and the probe still stands between the pick and a model.
    """
    try:
        spec = importlib.util.spec_from_file_location("marble_model_rank", path or MODEL_RANK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.session_unfit()
    except Exception:  # noqa: BLE001 - see the docstring
        return {}


def bench_scores(path=None, max_age_hours=48):
    """Read real-task benchmark results from /srv/marble/model-bench.json.

    Returns {model_id: {"json_ok": bool, "latency_s": float}} when fresh,
    otherwise {} so default ordering is preserved (bead home-manager-832c.15.3).
    """
    bench_path = Path(path) if path is not None else Path("/srv/marble/model-bench.json")
    try:
        data = json.loads(bench_path.read_text(encoding="utf-8"))
        generated = _parse_stamp(data.get("generated", ""))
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
        assets_dir = str(Path(__file__).resolve().parents[1])
        if assets_dir not in sys.path:
            sys.path.append(assets_dir)
        import model_outcomes
        return model_outcomes.outcome_scores()
    except Exception:  # noqa: BLE001 - outcome ledger is advisory
        return {}


def apply_bench_order(order, scores, preferred=None, outcomes=None):
    """Demote models that failed real-task JSON compliance or repeatedly reverted."""
    if outcomes is None:
        outcomes = _load_outcomes()
    if not scores and not outcomes:
        return list(order)

    def sort_key(item):
        idx, mid = item
        out = (outcomes or {}).get(mid)
        # Model Darwinism: demote models with >=2 live runs and a negative rolling score.
        darwin_penalty = 1 if (out and out.get("runs", 0) >= 2 and out.get("score", 0.0) < 0.0) else 0
        rec = (scores or {}).get(mid)
        if rec is None:
            return (darwin_penalty, 1, 0.0, idx)
        if rec["json_ok"]:
            is_pref = 0 if (preferred and mid == preferred) else 1
            return (darwin_penalty, 0, is_pref, rec["latency_s"], idx)
        return (darwin_penalty, 2, rec["latency_s"], idx)

    return [mid for _, mid in sorted(enumerate(order), key=sort_key)]


def candidates(gone, tried):
    """[(model, provider, metadata)] in order. Writes what it skips to tried.

    `model` is the OpenCode id the probe and the pass use; `gone` may name it
    or its plain id. Each OpenCode provider's list is read once.
    """
    out = []
    served = combo_only()
    unfit = session_unfit()
    scores = bench_scores()
    gone = {ref_of(g) for g in gone}
    lists = {}
    for provider, label, _, allowed in PROVIDERS:
        if provider in served:
            tried.append(f"{label}: served through the gateway's combo")
            continue
        via = opencode_provider(provider)
        if via not in lists:
            try:
                lists[via] = free_models(via)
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
            if PREFERRED in order:
                order.remove(PREFERRED)
                order.insert(0, PREFERRED)
        order = apply_bench_order(order, scores, preferred=PREFERRED if provider == "opencode" else None)
        if provider == "opencode" and PREFERRED not in order and PREFERRED not in gone:
            tried.append(f"{PREFERRED}: not in the no-key list")
        out += [(mid, provider, models[mid]) for mid in order]
    return out


def blocked_providers(quotas):
    """Providers whose one free limit covers every model they list.

    One quota block on such a provider blocks the rest of its ids too, so both
    the pick and the stall order skip it (issue #211).
    """
    return {p for p, _, shared, _ in PROVIDERS
            if shared and any(k.startswith(p + "/") for k in quotas)}


def next_free_model(quotas, gone=()):
    """The candidate the pick would try next, without probing it.

    The stall order calls this when a running session is stuck on a long quota
    retry: the answer is the model to restart that session on. A blocked id, a
    gone id, and every model of a provider whose one free limit is used up are
    never the answer. (None, None, tried) means every provider is exhausted:
    the pass ends `no-free-model`, and nothing is paid for (ADR-0003).
    """
    skip = blocked_providers(quotas)
    tried = []
    for model, provider, _meta in candidates(set(gone) | set(quotas), tried):
        if provider not in skip:
            return model, provider, tried
    return None, None, tried


def gateway_base(provider):
    """The base URL OpenCode uses for a provider, read from the config it reads.

    A built-in provider (Zen) has no block and needs no proof call: the one
    request the probe already made is the whole path. Every other provider is
    reached through the gateway's block.
    """
    provider = opencode_provider(provider)
    try:
        config = json.loads((Path(CITY) / "opencode.json").read_text())
    except (OSError, ValueError):
        return None
    options = (((config.get("provider") or {}).get(provider) or {}).get("options")) or {}
    base = options.get("baseURL")
    return base.rstrip("/") if isinstance(base, str) and base else None


def served_upstream(base, model):
    """The upstream the gateway names in its response's `model` field.

    The key is read from /run/secrets, sent once, and never printed or written.
    Any failure returns None: the probe above decided the pick, and the proof is
    evidence for the Report, not a second gate.
    """
    try:
        key = Path("/run/secrets/factory_omniroute_api_key").read_text().strip()
    except OSError:
        return None
    if not key:
        return None
    body = json.dumps({"model": model, "max_tokens": 8,
                       "messages": [{"role": "user",
                                     "content": "Reply with the single word OK."}]}).encode()
    request = urllib.request.Request(
        base + "/chat/completions", data=body, method="POST",
        headers={"content-type": "application/json", "x-api-key": key,
                 "authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=budget(PROBE_TIMEOUT)) as response:
            payload = json.loads(response.read())
    except (OSError, ValueError):
        return None
    served = payload.get("model") if isinstance(payload, dict) else None
    return served if isinstance(served, str) and served.strip() else None


def write_proof(model, served):
    """Record which upstream served this pass's model, for the Report."""
    proof = {"requested": model, "served": served,
             "at": _utc_stamp(datetime.now(timezone.utc))}
    try:
        PASS_DIR.mkdir(parents=True, exist_ok=True)
        (PASS_DIR / PROOF_FILE).write_text(json.dumps(proof, sort_keys=True) + "\n")
    except OSError:
        pass  # evidence only; a pass dir that cannot take it changes nothing



def pick_small_model(fallback: str, city_dir: Path | None = None) -> str:
    """Choose the best fast-tier OmniRoute model (e.g. Groq) for OpenCode's
    small_model slot (short title/summary prompts), falling back to fallback."""
    try:
        assets_dir = Path(__file__).resolve().parent.parent
        if str(assets_dir) not in sys.path:
            sys.path.insert(0, str(assets_dir))
        from marble_core.domain.models import eligible_models_for_tier
        cdir = city_dir or assets_dir.parent
        oc = json.loads((cdir / "opencode.json").read_text())
        wl = [m for m in (oc.get("provider", {}).get("omniroute", {}).get("whitelist") or []) if m != "marble-free"]
        rank_p = assets_dir / "model-rank.json"
        limits = (json.loads(rank_p.read_text()).get("limits") or {}).get("models") or {} if rank_p.exists() else {}
        fast = eligible_models_for_tier("fast", wl, limits)
        if fast:
            return f"omniroute/{fast[0]}"
    except Exception as e:  # noqa: BLE001 - the fallback model is always usable
        print(f"pick-model: fast tier unreadable, using {fallback}: {type(e).__name__}: {str(e)[:200]}",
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


def main():
    gone = {g.strip() for g in os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_GONE", "").split(",")
            if g.strip()}
    quotas = load_quotas()
    gone |= set(quotas)
    skip = blocked_providers(quotas)
    # OpenCode can't read its config while the model file is missing.
    if not MODEL_FILE.exists():
        MODEL_FILE.write_text(PREFERRED + "\n")
    tried = []
    found = candidates(gone, tried)
    before = previous_model()
    labels = {p: label for p, label, _, _ in PROVIDERS}

    def finish(outcome, summary, metadata=None, extra=None):
        # The pass's root bead carries the model and any failure: run-step.py
        # gates the rest of the pass on marble.failure there, and report.py and
        # the watchdog read marble.model and marble.failure there too.
        root = {k: v for k, v in (metadata or {}).items()
                if k in ("marble.model", "marble.failure")}
        root.update(extra or {})
        root[QUOTA_META_KEY] = json.dumps(quotas, sort_keys=True, separators=(",", ":"))
        done(outcome, summary, metadata, root_metadata=root)

    def no_free_model(tried_lines):
        if before != "none":
            notice("no free model is left",
                   f"No provider lists a free model that the factory may use, so pass {PASS} "
                   "ended and changed nothing. When a free model appears, passes start again "
                   "by themselves. What the pick found: " + sentences(tried_lines))
        finish("fail", "No free model is left. " + sentences(tried_lines or ["Every list is empty"])
                       + " The pass ends and changes nothing.",
               {"marble.model": "none", "marble.failure": "no-free-model"})

    if not found:
        no_free_model(tried)

    for provider in skip:
        tried.append(f"{labels[provider]} has a model blocked for a day, "
                     "so the pick skips the rest of it")
    picked, temporary, probed = None, False, False
    for model, provider, meta in found:
        if provider in skip:
            continue
        if time.monotonic() - START + PROBE_TIMEOUT > DEADLINE:
            tried.append(f"{model}: not probed, the step has no time left")
            temporary = True
            break
        probed = True
        result, detail, sid = probe(model)
        if result == "ok":
            picked = (model, provider, meta)
            break
        tried.append(f"{model}: {detail}")
        temporary = temporary or result in ("temporary", "quota")
        if result == "quota":
            quotas[quota_key(provider, model)] = record_quota(provider, model, detail, sid)
        if result in ("temporary", "quota") and next(p[2] for p in PROVIDERS if p[0] == provider):
            skip.add(provider)
            tried.append(f"One limit covers every free model of {labels[provider]}, "
                         "so the pick skips the others")
    if picked is None:
        if temporary:
            finish("fail", "Every candidate failed. " + sentences(tried) + " The pass ends and "
                           "changes nothing. The next pass tries again.",
                   {"marble.failure": "model-temporary"})
        if not probed:  # every listed model is blocked: no free model, no paid one
            no_free_model(tried)
        finish("fail", "Every candidate rejected the probe. " + sentences(tried),
               {"marble.failure": "model-rejected"})

    model, provider, meta = picked
    name = meta.get("name") or model
    base = gateway_base(provider)
    try:
        use(model)
    except (subprocess.SubprocessError, ValueError, OSError, KeyError) as e:
        finish("fail", f"Cannot put the model steps on {model}: {e}. The pass ends and changes "
                       "nothing. The next pass tries again.",
               {"marble.failure": "model-temporary"})
    served = None
    if base and time.monotonic() - START + GATEWAY_PROOF_RESERVE < DEADLINE:
        served = served_upstream(base, model[len(opencode_provider(provider)) + 1:])
        if served:
            write_proof(model, served)
    quotas.pop(quota_key(provider, model), None)
    summary = f"Picked {model} ({name}, on {labels[provider]})" + (
        ", the production model." if model == PREFERRED else ". " + sentences(tried))
    if before is not None and before != model:
        if model == PREFERRED:
            subject, body = (f"passes are back on {name}",
                             f"{PREFERRED} on OpenCode Zen answers again, so pass {PASS} runs on it.")
        else:
            subject, body = (f"passes moved to {name} on {labels[provider]}",
                             f"Pass {PASS} runs on {model}, a free model on {labels[provider]}. "
                             "What the pick found: " + sentences(tried) + " When DeepSeek on OpenCode Zen "
                             "answers again, passes go back to it.")
        notice(subject, body)
        summary += f" Passes moved from {before}. Tao got a silent Notice."
    if served:
        summary += f" Served by {served}."
    extra = {"marble.model": model}
    if served:
        extra[GATEWAY_META_KEY] = served
    finish("pass", summary, {"marble.model": model}, extra)


if __name__ == "__main__":
    main()
