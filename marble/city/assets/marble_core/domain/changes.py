"""Pure change-classification helpers extracted from checks/classify.py.

Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations

import hashlib
import re

from .quadlet import ImageRef

# Files every change may touch, whatever its plan names (home-manager-832c.6.7.1).
ALWAYS_ALLOWED = frozenset({"AGENTS.md", "GLOSSARY.md", "docs/ARCHITECTURE.md"})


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
    """An image reference without its tag or digest (quadlet.ImageRef)."""
    return ImageRef.parse(image).base


def image_tag(image: object) -> str:
    return ImageRef.parse(image).tag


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



# Words that join a title or name a unit's kind, not what a change does: "Add
# health check to seekarr container" and "... seekarr service" are one change
# (bead home-manager-832c.17: a reworded title slipped past a tombstone).
TITLE_FILLER = frozenset({"a", "an", "the", "to", "for", "of", "in", "on", "and", "with",
                          "its", "container", "service", "unit", "quadlet", "quadlets"})
# Spellings of one idea: "HealthCmd" is a health check, and "enable" a health
# check adds one. "remove" stays its own word: removing is another change.
TITLE_SYNONYMS = {"healthcmd": ("health", "check"), "healthcheck": ("health", "check"),
                  "enable": ("add",), "configure": ("add",), "introduce": ("add",),
                  "create": ("add",)}


def title_terms(title: object, skip: frozenset[str] = frozenset()) -> frozenset[str]:
    """The words of a title that say what a change does: lower case, a plural
    or third-person "s" dropped, fillers and the words in skip left out."""
    out: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", str(title or "").lower()):
        if word in skip:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word in TITLE_FILLER or word in skip:
            continue
        out.update(TITLE_SYNONYMS.get(word, (word,)))
    return frozenset(out)


def name_set(items: object, unit: bool = False) -> frozenset[str]:
    """Paths, or unit names without ".service", from a list or a comma-separated
    string, lower case. Anything else (a number, a dict) names nothing."""
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, (list, tuple, set, frozenset)):
        return frozenset()
    out: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        for part in item.split(","):
            part = part.strip().lower()
            part = part.removeprefix("./")
            if unit:
                part = part.removesuffix(".service")
            if part:
                out.add(part)
    return frozenset(out)


def repeats_change(title: object, files: object, units: object, earlier: dict) -> bool:
    """Whether a change repeats an earlier one (a tombstone's title, files and
    units). Where both name units, one must be common, and so for files. The
    unit names are taken out of the titles, since nearly every change names its
    unit there; what is left must share three in five words, or four in five
    when neither units nor files could be compared."""
    if not isinstance(earlier, dict):
        return False
    now_files, old_files = name_set(files), name_set(earlier.get("files"))
    now_units, old_units = name_set(units, unit=True), name_set(earlier.get("units"), unit=True)
    if now_units and old_units and not now_units & old_units:
        return False
    if now_files and old_files and not now_files & old_files:
        return False
    skip = frozenset(w for u in now_units | old_units for w in re.findall(r"[a-z0-9]+", u))
    a, b = title_terms(title, skip), title_terms(earlier.get("title"), skip)
    if not a or not b:
        return False
    # A distinctive compound identifier plus an identical, specific set of
    # paths survives a rewrite of the surrounding prose (e.g. error_counts).
    # Never join by filename alone or a generic unit in a shared bundle.
    if now_files and now_files == old_files:
        def identifiers(value: object) -> set[str]:
            return set(re.findall(r"\b[a-z][a-z0-9]+(?:_[a-z0-9]+)+\b", str(value).lower()))
        common = identifiers(title) & identifiers(earlier.get("title"))
        if any(len(word) >= 10 and word not in {"health_check", "auto_update"} for word in common):
            return True
    compared = (now_units and old_units) or (now_files and old_files)
    return len(a & b) / len(a | b) >= (0.6 if compared else 0.8)
