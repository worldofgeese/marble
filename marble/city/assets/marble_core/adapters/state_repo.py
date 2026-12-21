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
"""
import os
from typing import Mapping, Optional

from marble_core.ports.state_repo import _SLUG, StateRepoLocation

CLONE = "/srv/marble/openclaw-config"
HOST_CHECKOUT = "~/openclaw-config"
ISSUES = "kypris/openclaw-config"


def _setting(env: Mapping[str, str], *names: str) -> Optional[str]:
    for name in names:
        value = env.get(name, "").strip()
        if value:
            return value
    return None


def locate(env: Optional[Mapping[str, str]] = None) -> StateRepoLocation:
    env = os.environ if env is None else env
    return StateRepoLocation(
        clone=_setting(env, "MARBLE_STATE_REPO", "MARBLE_REPO") or CLONE,
        host_checkout=_setting(env, "MARBLE_STATE_HOST_CHECKOUT") or HOST_CHECKOUT,
        issues=_setting(env, "MARBLE_ISSUES_REPO") or ISSUES,
    )


def marble_source(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    src = _setting(env, "MARBLE_SRC_REPO") or locate(env).clone
    if not src.startswith("/"):
        raise ValueError(f"Marble's clone must be an absolute path, not {src!r}")
    return src


def marble_slug(env: Optional[Mapping[str, str]] = None) -> str:
    """The Forgejo owner/name of Marble's own repository, for commit links."""
    env = os.environ if env is None else env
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
