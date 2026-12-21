"""Where the state checks find the state checkout (ADR-0015 step 4).

The checks in this directory test Marble's code and Marble's rules against the
real homelab state: the Quadlet bundle, the systemd user units and the docs.
That state lives in the state repo (kypris/openclaw-config), not in Marble.

The checkout is, in this order:
- the directory that MARBLE_STATE_CHECKOUT names;
- the monorepo root, three levels above this directory, when it holds
  openclaw.quadlets: true only in kypris/openclaw-config before ADR-0015
  step 6 lands `git rm -r marble/` there. In kypris/marble the root holds no
  bundle, so MARBLE_STATE_CHECKOUT must name a checkout of the state repo.

When neither holds openclaw.quadlets, importing this module fails with
NoStateCheckout. Every check then errors with the same clear message. A check
never skips quietly because the state is missing.
"""
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
CITY = HERE.parent  # marble/city: Marble's own code
MARBLE = CITY.parent  # marble/
BUNDLE = "openclaw.quadlets"
SETTING = "MARBLE_STATE_CHECKOUT"


class NoStateCheckout(RuntimeError):
    """No state checkout to check against."""


def locate(env=None, monorepo=HERE.parents[2]):
    """The state checkout's root, or NoStateCheckout."""
    env = os.environ if env is None else env
    named = env.get(SETTING, "").strip()
    if named:
        root = Path(named).expanduser().resolve()
        if (root / BUNDLE).is_file():
            return root
        raise NoStateCheckout(
            f"no state checkout: {SETTING}={named} holds no {BUNDLE}. "
            f"Point {SETTING} at a checkout of kypris/openclaw-config.")
    if (monorepo / BUNDLE).is_file():
        return monorepo
    raise NoStateCheckout(
        f"no state checkout: {monorepo} holds no {BUNDLE} and {SETTING} is not set. "
        f"Set {SETTING} to a checkout of kypris/openclaw-config to run the state checks.")


STATE = locate()
