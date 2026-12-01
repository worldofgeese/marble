#!/usr/bin/env python3
"""Rank the free models and hand the new ids to the pass's one model step
(bead home-manager-832c.10.11).

assets/model_rank.py holds the merge rules: a human pin first, then a model
with a cited measurement, then a model a pass classified, and last — in catalog
order, never sorted into the middle — every model nothing vouches for. This
step writes the ranking, keeps the previous one, and writes the candidate list
the classify step reads.

When the catalog holds no model the ranking cannot vouch for, this step closes
the pass's model step as skipped and says why: a classification pass with
nothing to classify costs a model call for no evidence.
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import PASS, PASS_DIR, done  # noqa: E402

import model_rank  # noqa: E402


def main():
    try:
        document = model_rank.render()
        table, catalog, tiers = model_rank.inputs()
    except model_rank.Bad as e:
        done("fail", f"The ranking inputs are unusable: {e}", transient=False,
             reason="ranking_inputs_unusable")
    pending = model_rank.candidates(document, table, tiers)
    try:
        target = model_rank.write(document)
    except OSError as e:
        done("fail", f"The ranking could not be written: {e}", transient=True,
             reason="ranking_not_written")
    models = PASS_DIR / "models"
    models.mkdir(parents=True, exist_ok=True)
    previous = model_rank.read_optional(model_rank.PREV_FILE, "previous ranking", {})
    artifact = dict(document, movement=model_rank.movement(previous, document))
    (models / "ranking.json").write_text(json.dumps(artifact, indent=1) + "\n")
    (models / "candidates.json").write_text(json.dumps(
        {"candidates": pending, "head": document["head"],
         "counts": document["counts"]}, indent=1) + "\n")
    summary = (f"Ranked {document['counts']['ranked']} models, "
               f"{document['counts']['unranked']} unranked; head is "
               f"{document['head']}")
    outside = [entry["ref"] for entry in document.get("not_admitted") or []
               if entry.get("status") != "unranked"]
    if outside:
        summary += (f"; {len(outside)} ranked model(s) not admitted by providers.json: "
                    f"{', '.join(outside[:3])}" + (" ..." if len(outside) > 3 else ""))
    if pending:
        summary += f"; {len(pending)} new model(s) need a tier: {', '.join(pending[:3])}"
    else:
        from workflows import skip_model_steps
        skip_model_steps(PASS, "the catalog holds no model the ranking cannot vouch for")
    done("pass", summary + ".",
         metadata={"marble.head": document["head"] or "",
                   "marble.ranked": document["counts"]["ranked"],
                   "marble.unranked": document["counts"]["unranked"],
                   "marble.classify": len(pending)})


if __name__ == "__main__":
    main()
