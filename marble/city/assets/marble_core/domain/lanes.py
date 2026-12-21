"""The two lanes of a change (ADR-0015 step 5).

Marble's own code and the homelab's desired state are two repositories after
the split. A change is cut along one rule:

- a path under `marble/` is the Marble lane: Marble's own code, pushed to
  Marble's repository and applied to the city;
- every other path is the state lane: openclaw.quadlets, systemd/user, host/,
  configs and docs, pushed to the state repo and installed on the host through
  today's gates.

There are no exceptions. A change that touches both lanes lands as two
commits, the Marble side first: the Marble side is written to work with the old
state, so it may land alone if the state side is refused. An undo goes the
other way, state side first.

Pure: no I/O imports (test_hex_boundaries.py).
"""
from __future__ import annotations

MARBLE = "marble"
STATE = "state"
# The order a change lands in, and the reverse order an undo takes.
PUSH_ORDER = (MARBLE, STATE)
UNDO_ORDER = (STATE, MARBLE)
ROOT = "marble"


def lane(path: str) -> str:
    """The lane a repository path belongs to: MARBLE for `marble/...`, else STATE."""
    path = path.strip()
    if path.startswith("./"):
        path = path[2:]
    return MARBLE if path == ROOT or path.startswith(ROOT + "/") else STATE


def split(paths) -> dict:
    """The paths grouped by lane, Marble first, keeping their order.

    Only a lane that has a path appears, so a one-lane change gives one key.
    Empty and repeated paths are dropped.
    """
    lanes: dict = {}
    seen = set()
    for path in paths:
        path = path.strip()
        if not path or path in seen:
            continue
        seen.add(path)
        lanes.setdefault(lane(path), []).append(path)
    return {name: lanes[name] for name in PUSH_ORDER if name in lanes}


def outside(paths, name: str) -> list:
    """The paths that do not belong to lane `name`, in order."""
    return [p for p in paths if p.strip() and lane(p) != name]


def lane_of(paths) -> str | None:
    """The one lane every path is in, or None when they span both (or none)."""
    lanes = split(paths)
    return next(iter(lanes)) if len(lanes) == 1 else None
