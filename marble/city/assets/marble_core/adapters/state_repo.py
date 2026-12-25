"""The state repo's location, read from the settings (ADR-0015 step 2).

This is the only module that names the state repo. Steps, checks and sensors
use LOCATION (or locate() in tests):

- MARBLE_STATE_REPO: Marble's clone in the container. MARBLE_REPO, the older
  name checks/classify.py read, still works.
- MARBLE_STATE_HOST_CHECKOUT: the live checkout on loving-kypris.
- MARBLE_ISSUES_REPO: the Forgejo repository that holds the homelab's issues.
- MARBLE_SRC_REPO: Marble's own clone, where marble/Containerfile, marble/city
  and the rest of Marble live. Unset, it is the state repo clone, because
  today one repository holds both.
- MARBLE_SRC_SLUG: the Forgejo owner/name of Marble's own repository, for
  commit links. Unset, it is the state repo's (MARBLE_ISSUES_REPO).

An empty setting counts as unset. A bad one fails at import, so a step never
runs against a repository it did not mean.

A setting missing from this process's environment is read from the
container's own (PID 1's, /proc/1/environ): Gas City runs a formula's
[steps.check] script with only PATH, HOME, BEADS_* and GC_* from the
environment, so classify never saw the unit's MARBLE_SRC_REPO, took the state
clone for Marble's clone, and refused every marble/ path (ma-0yxc860c,
2026-12-25). This process's own setting still wins.
"""
import os
from typing import Mapping, Optional

from marble_core.ports.state_repo import _SLUG, StateRepoLocation

CLONE = "/srv/marble/openclaw-config"
HOST_CHECKOUT = "~/openclaw-config"
ISSUES = "kypris/openclaw-config"


CONTAINER_ENV = "/proc/1/environ"
def _container_env(path: Optional[str] = None) -> dict:
    """The container's MARBLE_* settings, or {} where they cannot be read
    (outside the container PID 1's environment is not ours to read)."""
    try:
        with open(path or CONTAINER_ENV, "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    out = {}
    for item in raw.split(b"\0"):
        name, sep, value = item.decode("utf-8", "replace").partition("=")
        if sep and name.startswith("MARBLE_"):
            out[name] = value
    return out
def _environment() -> Mapping[str, str]:
    """This process's settings, with the container's for any it lacks."""
    return {**_container_env(), **{k: v for k, v in os.environ.items() if v.strip()}}
def _setting(env: Mapping[str, str], *names: str) -> Optional[str]:
    for name in names:
        value = env.get(name, "").strip()
        if value:
            return value
    return None


def locate(env: Optional[Mapping[str, str]] = None) -> StateRepoLocation:
    env = _environment() if env is None else env
    return StateRepoLocation(
        clone=_setting(env, "MARBLE_STATE_REPO", "MARBLE_REPO") or CLONE,
        host_checkout=_setting(env, "MARBLE_STATE_HOST_CHECKOUT") or HOST_CHECKOUT,
        issues=_setting(env, "MARBLE_ISSUES_REPO") or ISSUES,
    )


def marble_source(env: Optional[Mapping[str, str]] = None) -> str:
    env = _environment() if env is None else env
    src = _setting(env, "MARBLE_SRC_REPO") or locate(env).clone
    if not src.startswith("/"):
        raise ValueError(f"Marble's clone must be an absolute path, not {src!r}")
    return src


def marble_slug(env: Optional[Mapping[str, str]] = None) -> str:
    """The Forgejo owner/name of Marble's own repository, for commit links."""
    env = _environment() if env is None else env
    slug = _setting(env, "MARBLE_SRC_SLUG") or locate(env).issues
    if not _SLUG.match(slug):
        raise ValueError(f"Marble's repository must be owner/name, not {slug!r}")
    return slug


def same_clone(a: str, b: str) -> bool:
    """True when two clone paths name one directory (ADR-0015: until step 6
    Marble's clone is the state clone)."""
    return os.path.realpath(str(a)) == os.path.realpath(str(b))


def lanes_split(state: Optional[str] = None, marble: Optional[str] = None) -> bool:
    """True when Marble's clone is a different directory from the state clone
    (after ADR-0015 step 6). The one test every step uses: only then do the two
    lanes of step 5 run. While both are one clone, each step behaves exactly
    as it did before the lanes: one worktree, one commit, one push, the host
    script and its gates."""
    return not same_clone(state or LOCATION.clone, marble or MARBLE_SRC)


def lane_clones(state: Optional[str] = None, marble: Optional[str] = None):
    """[(lanes, clone)] for each distinct clone a change can land in, the state
    clone first. Until the split both lanes share one clone: one pair, holding
    ("state", "marble")."""
    state = state or LOCATION.clone
    marble = marble or MARBLE_SRC
    if same_clone(state, marble):
        return [(("state", "marble"), state)]
    return [(("state",), state), (("marble",), marble)]


LOCATION = locate()
MARBLE_SRC = marble_source()
MARBLE_SLUG = marble_slug()
