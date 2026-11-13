#!/usr/bin/env python3
"""Write the pass's Report and its Notices (spec: Forgejo issue #27, "Messages";
built in issue #33).

A Report goes to Tao when the pass applied or undid a change, the factory
upgrade (factory-upgrade) included; a pass that
changed nothing sends nothing. A request (marble.request on the root, issue
#35) always sends one: first this step comments the answer and the changes on
the request's issue and closes it. It lists one line per change (class, what
changed, commit link, check result), each undo with the check that failed,
the files and units it left alone as another agent's claim, the Forgejo issues
opened for new log patterns, and every limit the factory widened, and it links
the pass's run page. Reports are silent.

A failing pass is loud, once when failures start; the first pass that works
again says so, silently. A pass that ended on a temporary model error, or for
lack of a free model, counts as neither: its pick step handled the message.
A pass whose model stopped answering (marble.stalled, set by stall-watch.py,
issue #228) counts as neither too. Its request stays open and runs again, and
its Report, if it sends one, says where the model stopped.
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import DRY_RUN, FORGEJO_WEB, PASS, PASS_DIR, REPO, clip, done, forgejo, sentences  # noqa: E402

RUN_PAGE = f"https://marble.hound-celsius.ts.net/city/marble/runs/{PASS}"
CITY = str(Path(__file__).resolve().parents[2])
QUIET_FAILURES = {"model-temporary", "no-free-model"}


def bd_json(*args):
    out = subprocess.run(["bd", *args, "--json"], cwd=CITY, capture_output=True, text=True,
                         timeout=60, check=True).stdout.strip()
    data = json.loads(out) if out else []
    return data if isinstance(data, list) else [data]


def mail(subject, body, loud):
    subprocess.run(["gc", "mail", "send", "human", "-s", ("" if loud else "[silent] ") + f"Marble: {subject}",
                    "-m", body, "--dedup", f"marble-report-{PASS}-{'loud' if loud else 'silent'}"],
                   cwd=CITY, capture_output=True, timeout=60, check=True)


def failing(root_meta, steps):
    if root_meta.get("marble.failure") in QUIET_FAILURES:
        return []
    # Every failed bead of the pass counts: steps by their marble.step, the
    # rest (a model step, the fan-out's control bead) by their title.
    out = []
    for s in steps:
        m = s.get("metadata") or {}
        if m.get("gc.outcome") != "fail" or m.get("marble.step") in ("report", "count"):
            continue
        name = m.get("marble.step") or (s.get("title") or s.get("id") or "a bead").strip()
        reason = clip(s.get("close_reason") or "", 160)
        out.append(f"{name}: {reason}" if reason else name)
    return out


def previous_failed():
    roots = [b for b in bd_json("list", "--all", "--metadata-field", "gc.kind=workflow", "--limit", "0")
             if b.get("id") != PASS and (b.get("metadata") or {}).get("gc.outcome")
             and (b.get("metadata") or {}).get("marble.model")
             and (b.get("metadata") or {}).get("marble.failure") not in QUIET_FAILURES]
    if not roots:
        return False
    last = max(roots, key=lambda b: b.get("created_at") or "")["metadata"]
    # A pass's root can close as pass while one of its steps failed (ma-dgh), so
    # the report step records its own verdict in marble.failing.
    if "marble.failing" in last:
        return last["marble.failing"] == "yes"
    return last.get("gc.outcome") == "fail" and last.get("marble.failure") not in QUIET_FAILURES


def answer_request(number, lines, fails):
    """Comment the request's outcome on its issue and close it. Returns an error or None."""
    try:
        answer = json.loads((PASS_DIR / "classify.json").read_text()).get("answer") or ""
    except (OSError, ValueError):
        answer = ""
    body = [f"Marble carried out this request in pass [{PASS}]({RUN_PAGE}).", ""]
    body += [answer.strip() or "Marble wrote no answer to this request.", "", "Changes:"] + (lines or ["- none"])
    if fails:
        body += ["", "Failed: " + sentences(fails)]
    if DRY_RUN:
        return None
    try:
        forgejo("POST", f"/repos/{REPO}/issues/{number}/comments", {"body": "\n".join(body)})
        forgejo("PATCH", f"/repos/{REPO}/issues/{number}", {"state": "closed"})
    except Exception as e:  # the request stays open and runs again
        return f"cannot answer request #{number}: {e}"[:200]
    return None


def main():
    root = bd_json("show", PASS)[0]
    root_meta = root.get("metadata") or {}
    steps = bd_json("list", "--all", "--metadata-field", f"gc.root_bead_id={PASS}", "--limit", "0")
    deploys = sorted((s for s in steps if (s.get("metadata") or {}).get("marble.step") in ("deploy", "factory-upgrade")),
                     key=lambda s: (s.get("metadata") or {}).get("marble.change", ""))
    lines, changed = [], False
    for s in deploys:
        m = s.get("metadata") or {}
        res = m.get("marble.result")
        if res in ("applied", "undone", "undo-failed"):
            changed = True
            lines.append(f"- {(s.get('notes') or s.get('close_reason') or '').strip().splitlines()[0]}")
        elif res == "skipped":
            lines.append(f"- Not deployed: {(s.get('notes') or '').strip().splitlines()[0] if s.get('notes') else m.get('marble.title')}")
    try:
        claims = json.loads((PASS_DIR / "context.json").read_text())["claims"]
    except (OSError, ValueError, KeyError):
        claims = {"files": [], "units": []}
    try:
        opened = json.loads((PASS_DIR / "survey" / "opened.json").read_text())
    except (OSError, ValueError):
        opened = []
    fails = failing(root_meta, steps)
    request = root_meta.get("marble.request")
    stalled = root_meta.get("marble.stalled")
    if request and stalled:  # no answer: the request runs again
        unanswered = f"the model stopped answering in {stalled}"
    else:
        unanswered = answer_request(request, lines, fails) if request else None

    sent = []
    if changed or request:
        body = [f"Pass {PASS} on {root_meta.get('marble.model', 'no model')}: {RUN_PAGE}", ""]
        if request:
            title = json.loads((PASS_DIR / "request.json").read_text()).get("title", "")
            body += [f"Request #{request}, {title}: {FORGEJO_WEB}/{REPO}/issues/{request}"
                     + (f" ({unanswered}; it runs again)." if unanswered else ", answered and closed."), ""]
        body += ["Changes:"] + (lines or ["- none"])
        if stalled:
            body += ["", f"The model stopped answering in {stalled}. The pass did no more model work."]
        if claims["files"] or claims["units"]:
            body += ["", "Left alone as another agent's claim: "
                     + " and ".join(filter(None, [("files " if claims["files"] else "") + ", ".join(claims["files"]),
                                                  ("units " if claims["units"] else "") + ", ".join(claims["units"])]))
                     + "."]
        if opened:
            body += ["", "New log patterns: " + ", ".join(f"{FORGEJO_WEB}/{REPO}/issues/{n}" for n in opened) + "."]
        body += ["", "Upstream issues and PRs: none. Limits widened: none."]
        mail(f"Report for request #{request}, pass {PASS}" if request else f"Report for pass {PASS}",
             "\n".join(body), loud=False)
        sent.append("Report")
    was_failing = previous_failed()
    if fails and not was_failing:
        mail("passes are failing", f"Pass {PASS} failed. " + sentences(fails) + f" {RUN_PAGE}", loud=True)
        sent.append("failing Notice")
    elif not fails and was_failing:
        mail("passes work again", f"Pass {PASS} ran cleanly after failed passes. {RUN_PAGE}", loud=False)
        sent.append("works-again Notice")
    summary = (f"{len([l for l in lines if not l.startswith('- Not deployed')])} changes reported, "
               f"{len(claims['files'])} claimed files and {len(claims['units'])} claimed units left alone. "
               + (f"Sent: {', '.join(sent)}." if sent else "Nothing to send."))
    if request:
        summary = (f"Request #{request}: " + (unanswered or "answered and closed") + ". ") + summary
    done("fail" if unanswered and not stalled else "pass", summary, {"marble.sent": ", ".join(sent) or "none"},
         {"marble.failing": "yes" if fails else "no"})


if __name__ == "__main__":
    main()
