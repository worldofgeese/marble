#!/usr/bin/env python3
"""Refresh the model catalog the ranking reads (bead home-manager-832c.10.11).

assets/model_catalog.py holds the logic: it asks the gateway for its model map,
re-reads only the providers whose block is older than the TTL or unanswered,
and keeps a failed provider's models so an outage never empties the ranking.
This step writes the catalog and reports which providers answered. A gateway
that does not answer fails the step with its status in the summary, so the
formula's retry runs it again; no secret value reaches the bead or the log.

The refresh logs into the dashboard and may ask an upstream with its own key,
so it runs in the `omniroute-admin@catalog` oneshot that mounts those
credentials (bead home-manager-832c.10.23); this step starts it over Marble's
host shell (assets/omniroute_admin.py) and reads the catalog it wrote to the
shared work volume.
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import PASS_DIR, done  # noqa: E402

import model_catalog  # noqa: E402
import omniroute_admin  # noqa: E402

UNUSABLE = 78  # model_catalog.main: the definitions or the catalog are unusable


def main():
    code, _report, err = omniroute_admin.request("catalog")
    why = (list(err) or ["no output"])[-1]
    if code == UNUSABLE:
        done("fail", f"The definitions or the stored catalog are unusable: {why}")
    if code not in (0, 1):  # 1: a provider failed, the catalog is still written
        done("fail", f"The gateway did not answer (exit {code}): {why}. "
                     "The catalog was left as it was.")
    target = model_catalog.CATALOG_FILE
    try:
        document = json.loads(target.read_text())
    except (OSError, ValueError) as e:
        done("fail", f"The catalog could not be read back: {e}")
    report = model_catalog.describe(document)
    dropped = [ref for ref, day in (document.get("retired") or {}).items()
               if day == (document.get("updated") or "")[:10]]
    summary = (f"Catalog at {target}: {report['models']} models over "
               f"{report['providers']} providers")
    if dropped:
        summary += f"; retired {', '.join(dropped[:3])}"
    if report["failed"]:
        summary += f"; no answer from {', '.join(report['failed'])} (kept their models)"
    (PASS_DIR / "models").mkdir(parents=True, exist_ok=True)
    (PASS_DIR / "models" / "catalog.json").write_text(
        json.dumps(document, indent=1) + "\n")
    done("pass", summary + ".",
         metadata={"marble.catalog.models": report["models"],
                   "marble.catalog.retired": len(dropped)})


if __name__ == "__main__":
    main()
