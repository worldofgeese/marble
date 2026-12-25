"""The StateTree adapters (marble_core.ports.state_tree).

GitRefTree reads one git ref, origin/main by default: what the deploy step
rebases onto, not whatever a step last checked out. DirTree reads a folder on
disk, a test's checkout. Both answer the same three questions the same way.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from marble_core.adapters.git import Git, GitError
from marble_core.domain import lanes


def _clean(prefix: str) -> str:
    return prefix.strip("/")


class GitRefTree:
    """The files of one git ref. has() answers are kept for the tree's life:
    make a new tree after a fetch."""

    def __init__(self, git: Git, ref: str = "origin/main"):
        self.git = git
        self.ref = ref
        self._seen: dict[str, bool] = {}

    @property
    def root(self) -> Path:
        """The clone's folder on disk."""
        return Path(self.git.repo)

    def has(self, path: str) -> bool:
        if path not in self._seen:
            try:
                self.git.output("cat-file", "-e", f"{self.ref}:{path}")
                self._seen[path] = True
            except GitError:
                self._seen[path] = False
        return self._seen[path]

    def read(self, path: str) -> Optional[str]:
        try:
            return self.git.output("cat-file", "blob", f"{self.ref}:{path}")
        except GitError:
            return None

    def list(self, prefix: str = "") -> list[str]:
        prefix = _clean(prefix)
        out = self.git.output("ls-tree", "-r", "-z", "--name-only", self.ref,
                              *(["--", prefix] if prefix else []))
        return sorted(p for p in out.split("\0") if p)


class DirTree:
    """The files of a folder on disk. A .git folder in it is not part of the tree."""

    def __init__(self, root: str | os.PathLike):
        self.root = Path(root)

    def has(self, path: str) -> bool:
        return (self.root / path).exists()

    def read(self, path: str) -> Optional[str]:
        try:
            return (self.root / path).read_text(errors="replace")
        except OSError:
            return None

    def list(self, prefix: str = "") -> list[str]:
        prefix = _clean(prefix)
        top = self.root / prefix if prefix else self.root
        if top.is_file():
            return [prefix]
        found = []
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for name in filenames:
                found.append((Path(dirpath) / name).relative_to(self.root).as_posix())
        return sorted(found)


class LaneTree:
    """The two lanes' trees read as one (ADR-0015): a `marble/` path from
    Marble's repository, every other path from the state repo. After the split
    the state repo has no marble/ tree, so a plan that names Marble's own files
    was refused as "not a file" by a check that read only the state repo
    (ma-0yxc860c, 2026-12-25). root is the state tree's: holds and the host
    checkout belong to the state lane."""

    def __init__(self, state, marble):
        self.state = state
        self.marble = marble

    @property
    def root(self) -> Path:
        return self.state.root

    def tree(self, path: str):
        return self.marble if lanes.lane(path) == lanes.MARBLE else self.state

    def has(self, path: str) -> bool:
        return self.tree(path).has(path)

    def read(self, path: str) -> Optional[str]:
        return self.tree(path).read(path)

    def list(self, prefix: str = "") -> list[str]:
        if _clean(prefix):
            return self.tree(_clean(prefix)).list(prefix)
        return sorted(set(self.state.list()) | set(self.marble.list(lanes.ROOT)))

