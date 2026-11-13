#!/usr/bin/env python3
"""Pick the pass's model (spec: Forgejo issue #27, "Models"; built in issue #31).

Passes run on Zen's free models through OpenCode with no key: without a key,
OpenCode lists only free models and can't reach a paid one. The pick reads
that list (`opencode models opencode --verbose`) and sends the candidate one
probe request (`opencode run`):

- DeepSeek V4.1 Flash Free is first. When it has left the list, or Zen
  rejects it with a client error other than 429, the pass takes the newest
  model in the list by release date, which must pass the same probe.
- A temporary failure (a 429, a 5xx, a timeout or an unknown error) ends the
  pass with nothing changed and no message: the next pass is the retry.
- An empty list ends the pass with nothing changed, and one Notice says that
  no free model is left. Passes resume by themselves when one appears.

The pick goes to the root bead as marble.model, for the pass's model steps.
When it differs from the previous pass's model, one silent Notice tells Tao
(also when passes go back to DeepSeek). The formula var `gone` names models
to treat as gone, comma-separated, for rehearsals. A pass that ends here
records marble.failure on its root bead, and run-step.py then skips its
other steps except the request count.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, done  # noqa: E402

PREFERRED = "opencode/deepseek-v4.1-flash-free"
CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])
PROBE_TIMEOUT = 100
PROBE_TITLE = "marble-probe"  # count.py: a titled session costs no title request


def run(*args, timeout=60, cwd=CITY):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def bd_json(*args):
    out = run("bd", *args, "--json").stdout.strip()
    return json.loads(out) if out else []


def free_models():
    """OpenCode's no-key list: {id: metadata}, free and active models only."""
    proc = run("opencode", "models", "opencode", "--verbose", timeout=90, cwd=tempfile.gettempdir())
    if proc.returncode != 0:
        raise RuntimeError(f"opencode models exited {proc.returncode}: {proc.stderr.strip()[-200:]}")
    models, current, lines = {}, None, []
    for line in proc.stdout.splitlines() + ["opencode/"]:
        if re.fullmatch(r"opencode/\S*", line.strip()):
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
    than 429) or 'temporary', with a detail."""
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
        detail = f"{err.get('name')} {code or ''}: {str(data.get('message', ''))[:160]}".strip()
        if (err.get("name") == "APIError" and isinstance(code, int) and 400 <= code < 500
                and code != 429 and not data.get("isRetryable")):
            return "rejected", detail
        return "temporary", detail
    if proc.returncode != 0 or not any(e.get("type") == "step_finish" for e in events):
        return "temporary", f"opencode run exited {proc.returncode}: {proc.stderr.strip()[-160:]}"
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


def name_of(models, mid):
    return (models.get(mid) or {}).get("name") or mid


def main():
    gone = {g.strip() for g in os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_GONE", "").split(",")
            if g.strip()}
    try:
        models = {mid: m for mid, m in free_models().items() if mid not in gone}
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
        done("fail", f"Cannot read the model list of OpenCode: {e}. The pass ends and changes "
                     "nothing. The next pass tries again.",
             root_metadata={"marble.failure": "model-temporary"})
    before = previous_model()

    if not models:
        if before != "none":
            notice("no free model is left",
                   f"The no-key model list of OpenCode is empty, so pass {PASS} ended and changed "
                   "nothing. When a free model appears, passes start again by themselves.")
        done("fail", "No free model is left in the no-key list of OpenCode. The pass ends and "
                     "changes nothing.",
             root_metadata={"marble.model": "none", "marble.failure": "no-free-model"})

    tried = []
    candidates = [PREFERRED] if PREFERRED in models else []
    if not candidates:
        tried.append(f"{PREFERRED}: not in the no-key list"
                     + (" (treated as gone)" if PREFERRED in gone else ""))
    newest = max(models, key=lambda mid: (models[mid].get("release_date") or "", mid))
    if newest not in candidates:
        candidates.append(newest)
    for model in candidates:
        result, detail = probe(model)
        if result == "ok":
            break
        tried.append(f"{model}: {detail}")
        if result == "temporary":
            done("fail", f"The model failed for a temporary reason ({'; '.join(tried)}). The pass "
                         "ends and changes nothing. The next pass tries again.",
                 root_metadata={"marble.failure": "model-temporary"})
    else:
        done("fail", "Zen rejected every candidate: " + "; ".join(tried) + ".",
             root_metadata={"marble.failure": "model-rejected"})

    summary = f"Picked {model} ({name_of(models, model)})" + (
        ", the production model." if model == PREFERRED else
        f", the newest free model (released {models[model].get('release_date')}), because "
        + "; ".join(tried) + ".")
    if before is not None and before != model:
        if model == PREFERRED:
            subject, body = (f"passes are back on {name_of(models, model)}",
                             f"{PREFERRED} is usable again, so pass {PASS} runs on it.")
        else:
            subject, body = (f"passes moved to {name_of(models, model)}",
                             f"Pass {PASS} runs on {model}, the newest free Zen model, because "
                             + "; ".join(tried) + ". When DeepSeek returns, passes go back to it.")
        notice(subject, body)
        summary += f" Passes moved from {before}. Tao got a silent Notice."
    done("pass", summary, {"marble.model": model},
         root_metadata={"marble.model": model})


if __name__ == "__main__":
    main()
