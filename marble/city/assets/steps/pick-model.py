#!/usr/bin/env python3
"""Pick the pass's model (spec: Forgejo issue #27, "Models"; built in issues
#31, #159 and #211).

Passes run only on free models, through OpenCode. The candidates, in order:

1. OpenCode Zen with no key: DeepSeek V4.1 Flash Free, then the other free Zen
   models, newest first. Without a key, OpenCode lists only free Zen models.
2. The NVIDIA API catalog (key nvidia_api_key): the models in FALLBACKS, in
   order. Each one did a whole classify in a probe before it went on the list.
   The catalog's trial endpoints have rate limits and send no bill.

The pick reads each provider's list (`opencode models <provider> --verbose`:
its free, active models) and sends a candidate one probe request (`opencode
run`). A candidate that fails the probe moves the pick to the next one. A
quota, rate or timeout failure on Zen skips the other Zen models too, because
one free limit covers all of them. When every candidate fails, the pass ends
with nothing changed and no message: the next pass is the retry. When no
provider lists a free model, one Notice says that no free model is left.

The pick goes to /srv/marble/model, which OpenCode reads as `model` and
`small_model` (marble/city/opencode.json), so the pass's model steps run on
it. The city sets no `option_defaults` model, so Gas City passes no --model.
The pick closes the maintainer's open sessions first: a session started for
an earlier pass keeps the model it started with. The pick also goes to the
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, clip, done, sentences  # noqa: E402

PREFERRED = "opencode/deepseek-v4.1-flash-free"
# Each provider: its OpenCode id, its name for Tao, whether one limit covers
# all its free models, and the models it may use (None: every free model it
# lists). A provider that can send a bill never goes here (issue #211).
PROVIDERS = [
    ("opencode", "OpenCode Zen", True, None),
    ("nvidia", "the NVIDIA API catalog", False,
     ["nvidia/nvidia/nemotron-3-ultra-550b-a55b", "nvidia/minimaxai/minimax-m3.1-flash"]),
]
MODEL_FILE = Path("/srv/marble/model")  # opencode.json: model and small_model
CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])
PROBE_TIMEOUT = 60
# run-step.py stops a step after 270 s: start no probe that can end after this.
DEADLINE = 230
PROBE_TITLE = "marble-probe"  # count.py: a titled session costs no title request
QUOTA = re.compile(r"usage limit|usage exceeded|rate limit|quota", re.I)
START = time.monotonic()


def run(*args, timeout=60, cwd=CITY):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def bd_json(*args):
    out = run("bd", *args, "--json").stdout.strip()
    return json.loads(out) if out else []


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
    """One request through OpenCode: 'ok', 'rejected' (a client error other
    than 429) or 'temporary' (a quota or rate error, a 5xx, a timeout, an
    unknown error), with a detail."""
    with tempfile.TemporaryDirectory(prefix="marble-probe-") as tmp:
        try:
            proc = run("opencode", "run", "-m", model, "--format", "json", "--title", PROBE_TITLE,
                       "Reply with the single word OK.", timeout=PROBE_TIMEOUT, cwd=tmp)
        except subprocess.TimeoutExpired:
            return "temporary", f"no answer within {PROBE_TIMEOUT}s"
    events = []
    for line in proc.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    errors = [e.get("error") or {} for e in events if e.get("type") == "error"]
    if errors:
        err = errors[0]
        data = err.get("data") or {}
        code = data.get("statusCode")
        message = str(data.get("message", ""))
        detail = f"{err.get('name')} {code or ''}: {clip(message, 160)}".strip()
        if (err.get("name") == "APIError" and isinstance(code, int) and 400 <= code < 500
                and code != 429 and not data.get("isRetryable") and not QUOTA.search(message)):
            return "rejected", detail
        return "temporary", detail
    if proc.returncode != 0 or not any(e.get("type") == "step_finish" for e in events):
        return "temporary", f"opencode run exited {proc.returncode}: {clip(proc.stderr, 160, tail=True)}"
    return "ok", "answered the probe"


def previous_model():
    passes = [b for b in bd_json("list", "--all", "--metadata-field", "gc.kind=workflow",
                                 "--limit", "0")
              if b.get("id") != PASS and (b.get("metadata") or {}).get("marble.model")]
    if not passes:
        return None
    return max(passes, key=lambda b: b.get("created_at") or "")["metadata"]["marble.model"]


def notice(subject, body):
    run("gc", "mail", "send", "human", "-s", f"[silent] Marble: {subject}", "-m", body,
        "--dedup", f"marble-model-{PASS}", timeout=60).check_returncode()


def candidates(gone, tried):
    """[(model, provider, metadata)] in order. Writes what it skips to tried."""
    out = []
    for provider, label, _, allowed in PROVIDERS:
        try:
            models = free_models(provider)
        except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
            tried.append(f"{label}: cannot read its model list ({e})")
            continue
        for mid in gone & set(models):
            tried.append(f"{mid}: treated as gone")
        models = {mid: m for mid, m in models.items() if mid not in gone}
        if allowed is not None:
            order = [mid for mid in allowed if mid in models]
        else:
            order = sorted(models, key=lambda mid: (models[mid].get("release_date") or "", mid),
                           reverse=True)
            if PREFERRED in order:
                order.remove(PREFERRED)
                order.insert(0, PREFERRED)
        if provider == "opencode" and PREFERRED not in order and PREFERRED not in gone:
            tried.append(f"{PREFERRED}: not in the no-key list")
        out += [(mid, provider, models[mid]) for mid in order]
    return out


def use(model):
    """Make the pass's model steps run on model: write the model file and close
    the maintainer's open sessions, which keep the model they started with."""
    MODEL_FILE.write_text(model + "\n")
    listing = json.loads(run("gc", "session", "list", "--json", "--template", "maintainer").stdout)
    for s in listing.get("sessions") or []:
        if not s.get("closed"):
            run("gc", "session", "close", s["id"]).check_returncode()


def main():
    gone = {g.strip() for g in os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_GONE", "").split(",")
            if g.strip()}
    # OpenCode can't read its config while the model file is missing.
    if not MODEL_FILE.exists():
        MODEL_FILE.write_text(PREFERRED + "\n")
    tried = []
    found = candidates(gone, tried)
    before = previous_model()
    labels = {p: label for p, label, _, _ in PROVIDERS}

    if not found:
        if before != "none":
            notice("no free model is left",
                   f"No provider lists a free model that the factory may use, so pass {PASS} "
                   "ended and changed nothing. When a free model appears, passes start again "
                   "by themselves. What the pick found: " + sentences(tried))
        done("fail", "No free model is left. " + sentences(tried or ["Every list is empty"])
                     + " The pass ends and changes nothing.",
             root_metadata={"marble.model": "none", "marble.failure": "no-free-model"})

    picked, temporary, skip = None, False, set()
    for model, provider, meta in found:
        if provider in skip:
            continue
        if time.monotonic() - START + PROBE_TIMEOUT > DEADLINE:
            tried.append(f"{model}: not probed, the step has no time left")
            temporary = True
            break
        result, detail = probe(model)
        if result == "ok":
            picked = (model, provider, meta)
            break
        tried.append(f"{model}: {detail}")
        temporary = temporary or result == "temporary"
        if result == "temporary" and next(p[2] for p in PROVIDERS if p[0] == provider):
            skip.add(provider)
            tried.append(f"One limit covers every free model of {labels[provider]}, "
                         "so the pick skips the others")
    if picked is None:
        if temporary:
            done("fail", "Every candidate failed. " + sentences(tried) + " The pass ends and "
                         "changes nothing. The next pass tries again.",
                 root_metadata={"marble.failure": "model-temporary"})
        done("fail", "Every candidate rejected the probe. " + sentences(tried),
             root_metadata={"marble.failure": "model-rejected"})

    model, provider, meta = picked
    name = meta.get("name") or model
    try:
        use(model)
    except (subprocess.SubprocessError, ValueError, OSError, KeyError) as e:
        done("fail", f"Cannot put the model steps on {model}: {e}. The pass ends and changes "
                     "nothing. The next pass tries again.",
             root_metadata={"marble.failure": "model-temporary"})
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
    done("pass", summary, {"marble.model": model},
         root_metadata={"marble.model": model})


if __name__ == "__main__":
    main()
