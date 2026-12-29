#!/usr/bin/env python3
"""Take the oldest open request (spec: Forgejo issue #27, "Requests"; built in
issue #35).

The first step of the marble-request formula. Orders carry no variables, so
the request finds its request itself: the oldest of the open issues labelled
`marble` that kypris opened (OpenClaw files them as kypris) and the open beads
labelled `marble-self` that Marble filed against the factory (ADR-0006 §3, one
intake: assets/intake.py). It writes the request to request.json in the pass's
files, where classify reads it as the focus, notes it on the pass's root
(marble.request: the issue number or the bead id), and says on the issue or
the bead that the pass took it. The report step comments the outcome, closes
the issue or the bead and sends the Report.

A request that a restart cut off, or whose answer never reached it, stays
open and runs again. After MAX_TRIES runs the factory gives up: it comments,
closes the issue or the bead and tells Tao. With no open request, or when Forgejo can't
be read, the pass ends here (marble.failure): its other steps, but the count,
don't run, so a request never turns into a pass of its own choosing.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import DRY_RUN, FORGEJO_WEB, PASS, PASS_DIR, REPO, done, forgejo, forgejo_all  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import intake  # noqa: E402

CITY = str(Path(__file__).resolve().parents[2])
RUN_PAGE = f"https://marble.hound-celsius.ts.net/city/marble/runs/{PASS}"
REQUESTER = intake.REQUESTER
MAX_TRIES = 3
GAVE_UP = "request-gave-up"
MAX_BODY = 6000


def earlier_runs(number):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import workflows
    return [b["id"] for b in workflows.list_beads(f"marble.request={number}", statuses=workflows.ALL_STATUSES, timeout=60)
            if b.get("id") != PASS and (b.get("metadata") or {}).get("gc.kind") == "workflow"]


def bd(*args):
    return subprocess.run(["gc", "bd", *args], cwd=CITY, capture_output=True, text=True, timeout=60,
                          check=True).stdout.strip()


def self_filed():
    """The open `marble-self` beads: Marble's own requests (ADR-0006 §3)."""
    out = bd(*intake.SELF_QUERY, "--json")
    return json.loads(out) if out else []


def note(key, text):
    """Say something on the request: a comment on its issue or its bead."""
    if intake.is_bead(key):
        bd("comments", "add", str(key), text)
    else:
        forgejo("POST", f"/repos/{REPO}/issues/{key}/comments", {"body": text})


def close(key, reason):
    if intake.is_bead(key):
        bd("close", str(key), "--reason", reason)
    else:
        forgejo("PATCH", f"/repos/{REPO}/issues/{key}", {"state": "closed"})


def url_of(key):
    return RUN_PAGE if intake.is_bead(key) else f"{FORGEJO_WEB}/{REPO}/issues/{key}"


def main():
    waiting = intake.requests(forgejo_all(f"/repos/{REPO}/issues{intake.ISSUE_QUERY}"), self_filed())
    if not waiting:
        done("skipped", "No open request: nothing to do.", root_metadata={"marble.failure": "no-request"})
    key, _, item = waiting[0]
    named, url = intake.name(key), url_of(key)
    tries = earlier_runs(key)
    root = {"marble.request": key}
    if len(tries) >= MAX_TRIES:
        text = (f"Marble stopped work on this request. Passes {', '.join(tries)} took it, and none of "
                "them finished. To try again, open a new request.")
        if not DRY_RUN:
            note(key, text)
            close(key, f"gave up after {len(tries)} runs: {', '.join(tries)}")
            if intake.is_bead(key):
                text = (f"{str(item.get('title') or '')[:180]}\nFailed attempts: {', '.join(tries)}. "
                        "Do not refile without new evidence.")
            _common.notify(f"request {named} stopped", f"{text} {url}", True,
                           f"marble-request-{key}-gave-up",
                           "self-request" if intake.is_bead(key) else "owner-reply")
        # Skipped, not failed: the Notice above is the whole outcome. As a failure
        # the pass also sent a Report and "passes are failing" saying it again
        # (ma-4q7xvkm5, ma-0yxc860c, ma-1elljbu5 on 2026-12-25: three messages each).
        done("skipped", f"Marble stopped request {named} after {len(tries)} runs: {', '.join(tries)}.",
             root_metadata={**root, "marble.failure": GAVE_UP})
    body = (item.get("description" if intake.is_bead(key) else "body") or "").strip()
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n[cut]"
    request = {"bead": key} if intake.is_bead(key) else {"number": key}
    request.update({"url": url, "title": item["title"], "body": body})
    raw = (json.dumps(request, indent=1) + "\n").encode()
    (PASS_DIR / "request.json").write_bytes(raw)
    intake.files.write_json(PASS_DIR / "request-origin.json", {
        "pass": PASS_DIR.name, "origin": intake.origin(key, item),
        "digest": hashlib.sha256(raw).hexdigest()})
    if not DRY_RUN:
        note(key, f"Marble took this request as pass [{PASS}]({RUN_PAGE})"
             + (f" (run {len(tries) + 1} of {MAX_TRIES})." if tries else "."))
    done("pass", f"Request {named}: {item['title']}" + (f" (earlier runs: {', '.join(tries)})" if tries else ""),
         {"marble.request": key}, root)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # without its request, the pass must not run as a free pass
        done("fail", f"Cannot read the request: {e}"[:300],
             root_metadata={"marble.failure": "request-unreadable"})
