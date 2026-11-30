#!/usr/bin/env python3
"""Record the tiers the pass's model step vouched for, then re-rank
(bead home-manager-832c.10.11).

The model step writes `<pass>/models/classified.json`; this step is the only
writer of `/srv/marble/state/models/tiers.json`. It accepts an entry only when
the id is one of the pass's own candidates, the tier is 1-5 and the reason is
not blank, so a model can never be promoted by a pass that made it up, and it
re-renders the ranking so this pass's ranking already carries the new vouchers.
"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _common import PASS_DIR, done  # noqa: E402

import model_rank  # noqa: E402

CLASSIFIED = PASS_DIR / "models" / "classified.json"
CANDIDATES = PASS_DIR / "models" / "candidates.json"


def read(path, what):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"{what} {path}: {e}") from e


def main():
    if not CLASSIFIED.exists():
        done("skipped", "No new model needed a tier this pass, so the tier file is unchanged.")
    try:
        answered = read(CLASSIFIED, "the model step's tier file")
        candidates = set(read(CANDIDATES, "the candidate list").get("candidates") or [])
        offered = answered.get("models") if isinstance(answered, dict) else None
        if not isinstance(offered, dict) or not offered:
            raise ValueError("classified.json names no model")
        stored = model_rank.read_optional(model_rank.TIERS_FILE, "tier file", {})
        models = dict(stored.get("models") or {})
        today = date.today()
        recorded = []
        for ref, entry in offered.items():
            if ref not in candidates:
                raise ValueError(f"{ref} is not one of this pass's candidates")
            if not isinstance(entry, dict):
                raise ValueError(f"{ref} is not an object")
            tier = str(entry.get("tier"))
            if tier not in {"1", "2", "3", "4", "5"}:
                raise ValueError(f"{ref} has tier {tier!r}, not one of 1-5")
            reason = " ".join(str(entry.get("reason") or "").split())
            if len(reason) < 8:
                raise ValueError(f"{ref} gives no reason for its tier")
            models[ref] = {"status": "classified", "tier": tier, "reason": reason,
                           "at": today.isoformat(),
                           "expires": (today + timedelta(days=model_rank.TTL_DAYS)).isoformat()}
            recorded.append(ref)
        document = {"schema": 1, "models": models}
        model_rank.TIERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        model_rank.TIERS_FILE.write_text(json.dumps(document, indent=1, sort_keys=False) + "\n")
    except (ValueError, OSError, model_rank.Bad) as e:
        done("fail", f"The tier file was not recorded: {e}")
    try:
        ranking = model_rank.render()
        model_rank.write(ranking)
    except (model_rank.Bad, OSError) as e:
        done("fail", f"The tiers were recorded but the ranking did not re-render: {e}")
    done("pass", f"Recorded a tier for {', '.join(recorded)}; "
                 f"{ranking['counts']['ranked']} ranked now, head {ranking['head']}.",
         metadata={"marble.tiers": len(recorded)})


if __name__ == "__main__":
    main()
