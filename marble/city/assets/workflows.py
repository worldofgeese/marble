"""The city's own workflows: maintenance passes and requests (issues #30, #35).

A workflow is the root bead (gc.kind=workflow) of a city formula
(formulas/*.toml). close-interrupted.py closes the open ones at every factory
start; order-check.py keeps them to one at a time.
"""
import json
import subprocess
from pathlib import Path

CITY = Path(__file__).resolve().parent.parent
OPEN = ("open", "in_progress", "blocked")


def run(*args, timeout=90):
    return subprocess.run(args, cwd=CITY, check=True, capture_output=True, text=True,
                          timeout=timeout).stdout


def workflows(include_closed=False):
    """Yield (bead, formula name) for every workflow of a city formula."""
    formulas = {p.stem for p in (CITY / "formulas").glob("*.toml")}
    status = ["--all"] if include_closed else ["--status", ",".join(OPEN)]
    out = run("bd", "list", "--json", *status, "--metadata-field", "gc.kind=workflow",
              "--limit", "0").strip()
    for bead in json.loads(out) if out else []:
        meta = bead.get("metadata") or {}
        name = meta.get("gc.formula_name") or meta.get("gc.formula")
        if meta.get("gc.kind") == "workflow" and name in formulas:
            yield bead, name
