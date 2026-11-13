#!/usr/bin/env python3
"""Take the oldest open request (spec: Forgejo issue #27, "Requests"; built in
issue #35).

The first step of the marble-request formula. Orders carry no variables, so
the request finds its issue itself: the oldest open issue labelled `marble`
that kypris opened (OpenClaw files them as kypris). It writes the issue to
request.json in the pass's files, where classify reads it as the focus, notes
the issue on the pass's root (marble.request), and says on the issue that the
pass took it. The report step comments the outcome, closes the issue and
sends the Report.

A request that a restart cut off, or whose answer never reached the issue,
stays open and runs again. After MAX_TRIES runs the factory gives up: it
comments, closes the issue and tells Tao. With no open request, or when Forgejo can't
be read, the pass ends here (marble.failure): its other steps, but the count,
don't run, so a request never turns into a pass of its own choosing.
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import DRY_RUN, FORGEJO_WEB, PASS, PASS_DIR, REPO, done, forgejo, forgejo_all  # noqa: E402

CITY = str(Path(__file__).resolve().parents[2])
RUN_PAGE = f"https://marble.hound-celsius.ts.net/city/marble/runs/{PASS}"
REQUESTER = "kypris"
MAX_TRIES = 3
MAX_BODY = 6000


def earlier_runs(number):
    out = subprocess.run(["bd", "list", "--all", "--json", "--limit", "0", "--metadata-field",
                          f"marble.request={number}"], cwd=CITY, capture_output=True, text=True,
                         timeout=60, check=True).stdout.strip()
    return [b["id"] for b in (json.loads(out) if out else [])
            if b.get("id") != PASS and (b.get("metadata") or {}).get("gc.kind") == "workflow"]


def main():
    issues = [i for i in forgejo_all(f"/repos/{REPO}/issues?state=open&type=issues&labels=marble"
                                     f"&created_by={REQUESTER}")
              if not i.get("pull_request") and (i.get("user") or {}).get("login") == REQUESTER]
    if not issues:
        done("skipped", "No open request: nothing to do.", root_metadata={"marble.failure": "no-request"})
    issue = min(issues, key=lambda i: i["number"])
    number, url = issue["number"], f"{FORGEJO_WEB}/{REPO}/issues/{issue['number']}"
    tries = earlier_runs(number)
    root = {"marble.request": number}
    if len(tries) >= MAX_TRIES:
        note = (f"Marble stopped work on this request. Passes {', '.join(tries)} took it, and none of "
                "them finished. To try again, open a new request.")
        if not DRY_RUN:
            forgejo("POST", f"/repos/{REPO}/issues/{number}/comments", {"body": note})
            forgejo("PATCH", f"/repos/{REPO}/issues/{number}", {"state": "closed"})
            subprocess.run(["gc", "mail", "send", "human", "-s", f"Marble: request #{number} stopped",
                            "-m", f"{note} {url}", "--dedup", f"marble-request-{number}-gave-up"],
                           cwd=CITY, capture_output=True, timeout=60, check=True)
        done("fail", f"Marble stopped request #{number} after {len(tries)} runs: {', '.join(tries)}.",
             root_metadata={**root, "marble.failure": "request-gave-up"})
    body = (issue.get("body") or "").strip()
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n[cut]"
    (PASS_DIR / "request.json").write_text(json.dumps(
        {"number": number, "url": url, "title": issue["title"], "body": body}, indent=1) + "\n")
    if not DRY_RUN:
        forgejo("POST", f"/repos/{REPO}/issues/{number}/comments", {"body":
                f"Marble took this request as pass [{PASS}]({RUN_PAGE})"
                + (f" (run {len(tries) + 1} of {MAX_TRIES})." if tries else ".")})
    done("pass", f"Request #{number}: {issue['title']}" + (f" (earlier runs: {', '.join(tries)})" if tries else ""),
         {"marble.request": number}, root)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # without its request, the pass must not run as a free pass
        done("fail", f"Cannot read the request: {e}"[:300],
             root_metadata={"marble.failure": "request-unreadable"})
