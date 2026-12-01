#!/usr/bin/env python3
"""Write the ranking into the combo and prove the next pass has nothing to do
(bead home-manager-832c.10.11).

The combo's order is the ranking's, strongest first, and its membership is
still PROVIDERS in assets/steps/pick-model.py: `--ranking` reorders the
allowlist models and can leave out one the catalog retired, it can never add
one. `--apply` also re-pushes a stored connection key the gateway's own test
refuses, so a stale key is repaired here rather than waiting for a human.

Idempotence is the acceptance test of this step: after the apply, a plan-only
run must find nothing to create, nothing to update and an unchanged combo, and
`model_rank.py --check` must agree that the stored ranking is a fresh render.
The step's output carries status codes and model ids only, never a credential.

The pass holds no gateway admin credential (bead home-manager-832c.10.23): the
apply and the plan run in the `omniroute-admin@` oneshot on the host, which
mounts the dashboard password and the provider keys, and Marble starts it over
her own host shell (assets/omniroute_admin.py).  The model-rank check reads only
the work volume and runs here.
"""
import json
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import done  # noqa: E402

import model_rank  # noqa: E402
import omniroute_admin  # noqa: E402
from exitcodes import EX_TEMPFAIL  # noqa: E402

ASSETS = Path(__file__).resolve().parents[1]
RANKING = model_rank.RANKING_FILE


def admin(action, timeout):
    """Run one applier action in the omniroute-admin@ unit; (rc, json, stderr tail)."""
    code, payload, err = omniroute_admin.request(action, timeout=timeout)
    return code, payload, list(err)[-1:]


def run(args, timeout):
    """Run one of the ranker's own programs; return (rc, json or None, stderr tail)."""
    proc = subprocess.run([sys.executable, *args], capture_output=True, text=True,
                          timeout=timeout, cwd=str(ASSETS.parent))
    payload = None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        try:
            payload = json.loads(line)
            break
        except ValueError:
            continue
    return proc.returncode, payload, (proc.stderr or "").strip().splitlines()[-1:]


def main():
    if not RANKING.exists():
        done("fail", f"No ranking at {RANKING}: the rank step did not run.")
    code, applied, err = admin("apply", 180)
    if code != 0 or not isinstance(applied, dict):
        done("fail", f"The apply failed (exit {code}): {err[0] if err else 'no output'}",
             transient=code == EX_TEMPFAIL, reason=f"apply_exit_{code}")
    if applied.get("failed"):
        names = ", ".join(item.get("provider") or item.get("key") or "?"
                          for item in applied["failed"])
        done("fail", f"The gateway refused {names}; the combo keeps the rest.")
    code, plan, err = admin("plan", 120)
    if code != 0 or not isinstance(plan, dict):
        done("fail", f"The plan-only check failed (exit {code}): {err[0] if err else 'no output'}",
             transient=code == EX_TEMPFAIL, reason=f"plan_exit_{code}")
    left = plan.get("plan") or {}
    key = (left.get("key") or {}).get("action", "unchanged")
    if left.get("create") or left.get("update") or key != "unchanged" or \
            (left.get("combo") or {}).get("action") != "unchanged":
        done("fail", "The apply left work behind: "
                     f"{len(left.get('create') or [])} to create, "
                     f"{len(left.get('update') or [])} to update, combo "
                     f"{(left.get('combo') or {}).get('action')}, key {key}")
    code, checked, err = run([str(Path(model_rank.__file__)), "--check"], 120)
    if code != 0:
        done("fail", f"The ranking is not what the applier wrote (exit {code}): "
                     f"{(err or ['no output'])[0]}")
    combo = applied.get("comboModels") or []
    repaired = applied.get("repaired") or []
    summary = (f"Combo {applied.get('plan', {}).get('combo', {}).get('name', 'marble-free')} "
               f"now leads with {combo[0] if combo else 'nothing'} over {len(combo)} models")
    if repaired:
        summary += f"; re-pushed the stored key of {', '.join(repaired)}"
    if plan.get("droppedByRanking"):
        summary += f"; left out {', '.join(plan['droppedByRanking'])}"
    done("pass", summary + "; the next apply has nothing to change.",
         metadata={"marble.combo.head": combo[0] if combo else "",
                   "marble.combo.models": len(combo)})


if __name__ == "__main__":
    main()
