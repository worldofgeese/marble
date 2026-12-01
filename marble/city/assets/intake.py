"""One request intake for Marble: the owner's Forgejo issues and Marble's own
`marble-self` beads (ADR-0006 §3, amendment 2026-12-01; bead
home-manager-832c.13.3).

A request is either
  - an open Forgejo issue labelled `marble` that kypris opened (OpenClaw files
    the owner's requests as kypris; Marble writes as its own user `marble`), or
  - an open bead in the city store labelled `marble-self`: a request Marble
    filed against the factory.

Both feed the one condition order marble-request (assets/order-check.py) and
the one formula (assets/steps/request.py takes the oldest, report.py answers
it). They share MAX_TRIES, the plan/guard/deploy/settle/undo lane and the
Report; nothing is mirrored or migrated between trackers. A request's key is
its issue number (an int) or its bead id (a string such as `ma-gikj4`); the
key is what the pass root carries as marble.request.
"""
from datetime import datetime, timezone

REQUESTER = "kypris"
SELF_LABEL = "marble-self"
ISSUE_QUERY = f"?state=open&type=issues&labels=marble&created_by={REQUESTER}"
# bd list arguments for the self-filed requests, before --json.
SELF_QUERY = ("list", "--status", "open", "--label", SELF_LABEL, "--limit", "0")


def is_bead(key):
    """Whether a request key (marble.request) names a bead rather than an issue."""
    return not str(key).strip().isdigit()


def requests(issues, beads):
    """The waiting requests, oldest first, as (key, created, item).

    Issues must be the owner's (not a pull request, opened by REQUESTER); beads
    must be open, labelled SELF_LABEL and not a workflow root, so a pass root is
    never taken for a request."""
    found = []
    for i in issues or []:
        if i.get("pull_request") or (i.get("user") or {}).get("login") != REQUESTER:
            continue
        found.append((i["number"], _when(i.get("created_at")), i))
    for b in beads or []:
        if (b.get("status") != "open" or SELF_LABEL not in (b.get("labels") or [])
                or (b.get("metadata") or {}).get("gc.kind") == "workflow"):
            continue
        found.append((b["id"], _when(b.get("created_at")), b))
    return sorted(found, key=lambda r: (r[1], str(r[0])))


def name(key):
    """How a Report or a summary names a request: `#664` or `ma-gikj4`."""
    return str(key) if is_bead(key) else f"#{key}"


def _when(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return datetime.max.replace(tzinfo=timezone.utc)
