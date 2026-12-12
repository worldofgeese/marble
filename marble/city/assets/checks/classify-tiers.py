#!/usr/bin/env python3
"""Refuse a tier answer that could promote or leak a model (bead
home-manager-832c.10.11).

This is the native `[steps.check]` of the model-rank formula's classify step.
Gas City runs it after the model closes each iteration: exit 0 closes the step,
any other nonzero exit is a "not yet" verdict that runs another iteration while
`max_attempts` lasts. The check gets no step identity and its output does not
reach the next iteration, so the reasons go into a feedback file the prompt
tells the model to read first:

    <pass>/models/classify-feedback.md      what to fix, for the model
    <pass>/models/classify-check.json       the verdict, for the record

The model runs the same rules itself before it closes the step, with
`--self-check` (or MARBLE_SELF_CHECK=1): that run prints the verdict and writes
only the feedback file, never classify-check.json, which is the native run's.

Exit codes: 0 pass, 1 refused (a verdict, costs an attempt), 75 the pass
directory does not answer (no verdict, no attempt), 78 the check cannot run
here: no pass directory or no candidate list. Gas City 1.5.1 re-runs only a 75
without spending an attempt (internal/convergence/gate_infra.go
ClassifyInfraBlind); it reads 78 like 1, so a 78 spends an attempt and, repeated,
fails the step when `max_attempts` runs out (assets/exitcodes.py;
home-manager-af4k).

The rules are the ones record-tiers.py enforces as the last line of defence, so
a bad answer is refused before the pass spends a tier:

- the answer is an object with a `models` object naming exactly this pass's
  candidates, no more and no fewer;
- every tier is a string "1" to "5", the scale assets/model-rank.json defines;
- every reason is one line of at least eight characters, so a pass cannot
  promote a model it says nothing about;
- no reason carries a credential: a tier is evidence, never a secret.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:  # assets/exitcodes.py
    sys.path.append(str(Path(__file__).resolve().parents[1]))
from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402

sys.dont_write_bytecode = True

TIERS = ("1", "2", "3", "4", "5")
REASON_FLOOR = 8
SECRET_SHAPES = (
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"nvapi-[0-9A-Za-z_-]{10,}"),
    re.compile(r"gsk_[0-9A-Za-z]{10,}"),
    re.compile(r"sk-[0-9A-Za-z_-]{16,}"),
    re.compile(r"Bearer\s+\S+", re.IGNORECASE),
    re.compile(r"/run/secrets/"),
)


CITY = Path(__file__).resolve().parents[2]
PASSES = Path(os.environ.get("MARBLE_PASSES_DIR") or "/srv/marble/passes")


class _Unreachable(Exception):
    """bd did not answer: no verdict, exit 75."""


class _Missing(Exception):
    """Missing pass dir or bd binary: exit 78."""


def pass_dir():
    """Where this pass's model files live: MARBLE_PASS_DIR, else GC_BEAD_ID -> bd show."""
    found = os.environ.get("MARBLE_PASS_DIR")
    if found:
        return Path(found)
    bead = os.environ.get("GC_BEAD_ID") or os.environ.get("GC_SCRIPT_BEAD_ID")
    if not bead:
        raise _Missing("no MARBLE_PASS_DIR and no GC_BEAD_ID: cannot find the pass directory")
    try:
        proc = subprocess.run(["gc", "bd", "show", bead, "--json"], cwd=str(CITY),
                              capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise _Missing("bd is not on the PATH the check runs with")
    except (OSError, subprocess.SubprocessError) as e:
        raise _Unreachable(f"bd could not run: {e}")
    if proc.returncode != 0:
        raise _Unreachable(f"bd show {bead} failed: {(proc.stderr or proc.stdout).strip()}")
    try:
        data = json.loads(proc.stdout or "{}")
        data = data[0] if isinstance(data, list) and data else data
        root = (data.get("metadata") or {}).get("gc.root_bead_id") or bead
    except (ValueError, AttributeError) as e:
        raise _Unreachable(f"bd show {bead} is not JSON: {e}")
    return PASSES / str(root)


def read(path, what):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"{what} {path} is not readable JSON: {e}") from e


def verdict(models, model_path, problems):
    try:
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_text(json.dumps({"ok": not problems, "problems": problems},
                                         indent=1) + "\n")
    except OSError:
        pass


def self_check(argv):
    """Whether this is the model's own run: it never writes the verdict."""
    return "--self-check" in (argv or ()) or os.environ.get("MARBLE_SELF_CHECK") == "1"


def main(argv=()):
    mine = self_check(argv)
    try:
        where = pass_dir()
    except _Unreachable as e:
        sys.stderr.write(f"{e}\n")
        return EX_TEMPFAIL
    except _Missing as e:
        sys.stderr.write(f"{e}\n")
        return EX_CONFIG
    model_dir = where / "models"
    candidates_path = model_dir / "candidates.json"
    try:
        candidates = read(candidates_path, "the candidate list")
    except ValueError as e:
        sys.stderr.write(f"{e}\n")
        return EX_CONFIG
    offered_ids = [ref for ref in (candidates.get("candidates") or [])
                   if isinstance(ref, str)]
    classified_path = model_dir / "classified.json"
    feedback_path = model_dir / "classify-feedback.md"
    check_path = model_dir / "classify-check.json"
    if not offered_ids:
        if not mine:
            verdict({}, check_path, [])
        return EX_OK
    problems = []
    try:
        answered = read(classified_path, "the tier answer")
    except ValueError as e:
        answered, problems = {}, [f"{e}. Write models/classified.json."]
    models = answered.get("models") if isinstance(answered, dict) else None
    if problems:
        pass
    elif not isinstance(models, dict) or not models:
        problems.append("classified.json needs a `models` object naming each candidate.")
    else:
        missing = [ref for ref in offered_ids if ref not in models]
        extra = [ref for ref in models if ref not in offered_ids]
        if missing:
            problems.append("No tier for: " + ", ".join(missing) + ".")
        if extra:
            problems.append("Not a candidate of this pass: " + ", ".join(extra) + ".")
        for ref, entry in models.items():
            if not isinstance(entry, dict):
                problems.append(f"{ref}: write an object with `tier` and `reason`.")
                continue
            tier = entry.get("tier")
            if str(tier) not in TIERS:
                problems.append(f"{ref}: tier {tier!r} is not one of \"1\"-\"5\".")
            reason = " ".join(str(entry.get("reason") or "").split())
            if len(reason) < REASON_FLOOR:
                problems.append(f"{ref}: give a one-line reason of at least "
                                f"{REASON_FLOOR} characters naming the evidence.")
            for shape in SECRET_SHAPES:
                if shape.search(reason):
                    problems.append(f"{ref}: the reason carries what looks like a "
                                    "credential. Name the source, never its value.")
                    break
    if not mine:
        verdict(models or {}, check_path, problems)
    for problem in problems:
        print(problem)
    if problems:
        try:
            feedback_path.write_text(
                "# The tier answer was refused\n\n"
                + "\n".join(f"- {problem}" for problem in problems)
                + f"\n\nFix these in `{classified_path}` and close this bead again.\n"
                  "The tier scale is `tiers.scale` in marble/city/assets/model-rank.json;\n"
                  "a model you cannot place goes in tier 5 with a reason that says so.\n")
        except OSError as e:
            sys.stderr.write(f"cannot write {feedback_path}: {e}\n")
            return EX_TEMPFAIL
        return EX_REFUSED
    if feedback_path.exists():
        try:
            feedback_path.unlink()
        except OSError:
            pass
    return EX_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
