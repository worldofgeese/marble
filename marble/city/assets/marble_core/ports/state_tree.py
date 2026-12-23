"""StateTree: a read-only view of a repository's files (architecture review
candidate 6).

checks/classify.py checks plan paths against the state repo's origin/main in
the city and against a plain folder in tests. Both are a StateTree:
marble_core.adapters.state_tree has GitRefTree (one git ref) and DirTree (a
folder on disk). Paths are relative and use "/".
"""
from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable


@runtime_checkable
class StateTree(Protocol):
    def has(self, path: str) -> bool:
        """Whether path is a file or a folder in the tree."""
        ...

    def read(self, path: str) -> Optional[str]:
        """The file's text, or None when it is not a file in the tree."""
        ...

    def list(self, prefix: str = "") -> list[str]:
        """Every file at or under prefix ("" for all), sorted."""
        ...
