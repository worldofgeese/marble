"""Atomic file writes: the one way Marble replaces a state or record file.

A reader sees the old file or the new one, never half of one, and a write that
fails leaves no temporary file behind. read_json is the one way a state file is
read back: a corrupt file is kept as <name>.bad and named, never read as empty
in silence. Eight modules each had their own copy,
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
            handle.flush()
            os.fsync(handle.fileno())  # a power cut leaves the old file or the whole new one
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


def read_json(path: str | os.PathLike, default: object = None) -> tuple[object, str | None]:
    """(data, problem). A missing file gives (default, None). A file that is
    not JSON is moved to <name>.bad, so the next save cannot overwrite the
    evidence, and gives (default, a line saying so) for the caller to report."""
    path = Path(path)
    fallback = {} if default is None else default
    try:
        text = path.read_text()
    except FileNotFoundError:
        return fallback, None
    except OSError as e:
        return fallback, f"cannot read {path}: {e}"
    try:
        return json.loads(text), None
    except ValueError as e:
        bad = path.with_name(path.name + ".bad")
        try:
            os.replace(path, bad)
            kept = f"kept as {bad.name}"
        except OSError as move:
            kept = f"not moved aside: {move}"
        return fallback, f"{path} is not JSON ({e}); {kept}, starting from empty"
