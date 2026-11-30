#!/usr/bin/env python3
"""Refresh the model catalog the ranking reads (bead home-manager-832c.10.11).

assets/model_catalog.py holds the logic: it asks the gateway for its model map,
re-reads only the providers whose block is older than the TTL or unanswered,
and keeps a failed provider's models so an outage never empties the ranking.
This step writes the catalog and reports which providers answered. A gateway
that does not answer fails the step with its status in the summary, so the
formula's retry runs it again; no secret value reaches the bead or the log.
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import PASS_DIR, done  # noqa: E402

import model_catalog  # noqa: E402


def main():
    try:
        document = model_catalog.refresh()
    except model_catalog.Unusable as e:
        done("fail", f"The definitions or the stored catalog are unusable: {e}")
    except OSError as e:
        done("fail", f"The gateway did not answer: {e}. The catalog was left as it was.")
    try:
        target = model_catalog.write(document)
    except OSError as e:
        done("fail", f"The catalog could not be written: {e}")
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
