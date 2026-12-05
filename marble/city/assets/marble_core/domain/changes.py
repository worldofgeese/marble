"""Pure change-classification helpers extracted from checks/classify.py.

Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations

import hashlib
import re


def clip(text: object, limit: int = 200) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[:limit].rpartition(" ")[0] + " ..."


def plan_digest(raw: bytes) -> str:
    """The SHA-256 digest of classify.json bytes that a verdict is for."""
    return hashlib.sha256(raw).hexdigest()


def clean_path(path: object) -> str | None:
    """Normalize a repo-relative path without leading ./; None if outside repo."""
    s = str(path).strip()
    while s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/") or ".." in s.replace("\\", "/").split("/"):
        return None
    return s


def image_base(image: object) -> str:
    """An image reference without its tag or digest."""
    return str(image or "").split("@")[0].rsplit(":", 1)[0]


def image_tag(image: object) -> str:
    s = str(image or "").split("@")[0]
    return s.rsplit(":", 1)[1] if ":" in s.rsplit("/", 1)[-1] else ""


def unit_of(name: str, units: dict) -> str | None:
    """The unit a named image reference belongs to, or None."""
    for unit, facts in units.items():
        base = image_base((facts or {}).get("image"))
        if not base:
            continue
        base = base.lower()
        if name == base or name == base.rsplit("/", 1)[-1] or base.endswith("/" + name):
            return unit
    return None


def is_database(facts: dict | None, databases: tuple[str, ...] | frozenset[str]) -> bool:
    image = str((facts or {}).get("image") or "").lower()
    return any(name in image for name in databases)


def floating(tag: object, floating_tags: set[str] | frozenset[str] | tuple[str, ...]) -> bool:
    """True for named floating tags (latest, stable, ...) or single-integer major tags."""
    t = str(tag or "")
    return t in floating_tags or "{" in t or "$" in t or bool(re.fullmatch(r"\d+", t))


def text_of(change: dict) -> str:
    return "\n".join(str(change.get(k) or "") for k in ("title", "plan", "check"))
