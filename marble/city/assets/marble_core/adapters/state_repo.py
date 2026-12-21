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

An empty setting counts as unset. A bad one fails at import, so a step never
runs against a repository it did not mean.
"""
import os
from typing import Mapping, Optional

from marble_core.ports.state_repo import StateRepoLocation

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


LOCATION = locate()
MARBLE_SRC = marble_source()
