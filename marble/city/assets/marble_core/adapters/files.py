"""Atomic file writes: the one way Marble replaces a state or record file.

A reader sees the old file or the new one, never half of one, and a write that
fails leaves no temporary file behind. Eight modules each had their own copy,
and most left `<name>.tmp` in place when the write failed (papercut review
2026-12-23).
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def write_text(path: str | os.PathLike, text: str | bytes, mode: int | None = None) -> None:
    """Replace path with text. mode: the new file's permissions; by default
    the old file's, else 0o644 less the umask (what open() would give)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode() if isinstance(text, str) else text)
        if mode is None:
            try:
                mode = path.stat().st_mode & 0o7777
            except FileNotFoundError:
                umask = os.umask(0)
                os.umask(umask)
                mode = 0o666 & ~umask
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_json(path: str | os.PathLike, data: object, indent: int = 1, mode: int | None = None) -> None:
    """Replace path with data as sorted JSON and a final newline."""
    write_text(path, json.dumps(data, indent=indent, sort_keys=True) + "\n", mode)
