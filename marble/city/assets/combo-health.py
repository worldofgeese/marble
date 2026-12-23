#!/usr/bin/env python3
"""Store the gateway's view of each marble-free member (orders/combo-health.toml).

From 2026-12-19 to 12-23 the combo head answered none of 1401 requests, and
every combo request waited 20-40 s for it before it fell through. OmniRoute
counts each member's requests and successes, but only behind the dashboard
login, so this asks the omniroute-admin@ unit for them (`health`, which runs
`omniroute-free.py --health`) and writes the report to
/srv/marble/state/models/gateway-health.json. model_rank.py reads that file and
leaves out a member that answers nothing; the model-rank order then re-applies
the combo.

The file is replaced whole (a temporary file, then rename), so model_rank.py
never reads half of it. When the unit or the gateway does not answer, the old
file stays: model_rank.py ignores it once it is 6 h old. Exit 0 written, 75 no
answer or nothing written (assets/exitcodes.py). The report holds request
counts, rates, statuses and stamps, never a credential.
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parent))

import model_rank  # noqa: E402
import omniroute_admin  # noqa: E402
from exitcodes import EX_OK, EX_TEMPFAIL  # noqa: E402
from workflows import deadline  # noqa: E402

# orders/combo-health.toml timeout: the admin unit's wait (240 s + 30 s) fits.
ORDER_TIMEOUT = 300


def write(report, target):
    """Replace target with the report in one rename."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".tmp")
    partial.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
    partial.replace(target)
    return target


def main(request=omniroute_admin.request, target=None):
    target = Path(target or model_rank.HEALTH_FILE)
    code, report, err = request("health")
    for line in err or []:
        print(f"combo-health: {line}", file=sys.stderr)
    if code != 0:
        print(f"combo-health: the health action exited {code}; {target} is unchanged",
              file=sys.stderr)
        return EX_TEMPFAIL
    try:
        # The same check model_rank.py makes, so a report it would ignore never
        # replaces one it can use.
        model_rank.health_members(report)
    except model_rank.Bad as e:
        print(f"combo-health: unusable report ({e}); {target} is unchanged", file=sys.stderr)
        return EX_TEMPFAIL
    try:
        write(report, target)
    except OSError as e:
        print(f"combo-health: cannot write {target}: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    silent = model_rank.not_answering(report)
    print(json.dumps({"wrote": str(target), "checkedAt": report["checkedAt"],
                      "members": len(report["members"]), "notAnswering": sorted(silent)},
                     sort_keys=True))
    return EX_OK


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
