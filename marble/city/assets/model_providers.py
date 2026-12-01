"""The marble model allowlist, read from assets/providers.json.

One table (ADR-0003) and one reader: pick-model.py, omniroute-free.py,
model_catalog.py and model_rank.py all call `rows()` instead of parsing a
Python literal out of another module's source (bead home-manager-832c.10.16).
"""
import json
from pathlib import Path

FILE = Path(__file__).resolve().parent / "providers.json"
ROW_KEYS = {"id", "label", "shared", "models", "why"}


class Bad(ValueError):
    """providers.json is missing or not the shape the readers need."""


def load(path=FILE):
    """The whole document, shape-checked."""
    try:
        document = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Bad(f"cannot read {path}: {e}") from e
    if not isinstance(document, dict):
        raise Bad(f"{path} is not an object")
    rows_ = document.get("providers")
    if not isinstance(rows_, list) or not rows_:
        raise Bad(f"{path}: providers is not a non-empty list")
    seen = set()
    for row in rows_:
        if not isinstance(row, dict) or set(row) - ROW_KEYS:
            raise Bad(f"{path}: provider row has unknown keys: {row!r}")
        provider = row.get("id")
        if not isinstance(provider, str) or not provider:
            raise Bad(f"{path}: provider row has no id: {row!r}")
        if provider in seen:
            raise Bad(f"{path}: provider {provider} is listed twice")
        seen.add(provider)
        if not isinstance(row.get("label"), str) or not row["label"]:
            raise Bad(f"{path}: provider {provider} has no label")
        if not isinstance(row.get("shared"), bool):
            raise Bad(f"{path}: provider {provider} has no boolean shared")
        models = row.get("models")
        if models is not None and not (isinstance(models, list) and models and
                                       all(isinstance(m, str) and m for m in models)):
            raise Bad(f"{path}: provider {provider} has no model list")
    preferred = document.get("preferred")
    if not isinstance(preferred, str) or not preferred:
        raise Bad(f"{path}: no preferred model")
    return document


def rows(path=FILE):
    """[(id, label, shared, models or None)], in the order the pick tries them."""
    return [(row["id"], row["label"], row["shared"],
             list(row["models"]) if row.get("models") is not None else None)
            for row in load(path)["providers"]]


def preferred(path=FILE):
    """The model the pick tries first."""
    return load(path)["preferred"]
