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
an earlier pass keeps the model it started with. The stall order asks the
model ledger (assets/model_ledger.py) for `next_free_model()` when a running
session is stuck on a long quota retry; the pick reads its candidates and quota
blocks from the same ledger, so both choose from the same providers.json rows and
the same quota blocks (bead home-manager-832c.10.6). The pick also goes to the
root bead as marble.model. When it differs from the previous pass's model,
one silent Notice tells Tao the model and the provider. The formula var `gone`
names models to treat as gone, comma-separated, for rehearsals. A pass that
ends here records marble.failure on its root bead, and run-step.py then skips
its other steps except the request count.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import PASS, PASS_DIR, budget, clip, done, sentences  # noqa: E402

sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
# The quota ledger and the free-model order the stall order and the fault sweep
# share with the pick (assets/model_ledger.py). Its names stay importable here.
import model_ledger  # noqa: E402
from model_ledger import (  # noqa: E402,F401
    apply_bench_order, bd_json, bench_scores, blocked_providers, combo_only, free_models,
    opencode_provider, pick_small_model, quota_key, ref_of, route, run, session_unfit, use,
    utc_stamp,
)

# The allowlist is data, assets/providers.json (bead home-manager-832c.10.16):
# each provider's OpenCode id, its name for Tao, whether one limit covers all
# its free models, and the models it may use (None: every free model it lists),
# in the order the pick tries them. A provider that can send a bill never goes
# there (issue #211); the rows say why each provider and model is on it.
PREFERRED = model_ledger.preferred()
PROVIDERS = model_ledger.providers()
MODEL_FILE = model_ledger.MODEL_FILE  # opencode.json: model
GATEWAY = model_ledger.GATEWAY
CITY = model_ledger.CITY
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
QUOTA_META_KEY = model_ledger.QUOTA_META_KEY
GATEWAY_META_KEY = "marble.model.served"
PROOF_FILE = "model-proof.json"
# A pass step stops after 270 s: leave room for the proof call after the probe.
GATEWAY_PROOF_RESERVE = 40
QUOTA_EVENT_TYPE = model_ledger.QUOTA_EVENT_TYPE
QUOTA_TTL_SECONDS = model_ledger.QUOTA_TTL_SECONDS
START = time.monotonic()


def candidates(gone, tried):
    """The ledger's candidates, read through this step's free_models and session_unfit."""
    return model_ledger.candidates(gone, tried, free_models, session_unfit())


def record_quota(provider, model, detail, sid):
    """Remember a long limit on this pass, through this step's run."""
    return model_ledger.record_quota(provider, model, detail, sid, PASS, run)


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
    return _common.notify(subject, body, False, f"marble-model-{PASS}", "model")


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
             "at": utc_stamp(datetime.now(timezone.utc))}
    try:
        PASS_DIR.mkdir(parents=True, exist_ok=True)
        (PASS_DIR / PROOF_FILE).write_text(json.dumps(proof, sort_keys=True) + "\n")
    except OSError:
        pass  # evidence only; a pass dir that cannot take it changes nothing



def main():
    gone = {g.strip() for g in os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_GONE", "").split(",")
            if g.strip()}
    quotas = model_ledger.load_quotas(bd_json)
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
