"""Git: the one way Marble runs git (architecture review candidate 6).

Seven steps and checks each had their own git() helper, each with its own
timeout and its own error. They now share this one. A failed git raises
GitError, a RuntimeError, so code that caught the old helpers' errors still
catches it. A timeout raises subprocess.TimeoutExpired and a missing git
binary raises OSError, as before: callers that turn those into "no answer"
do so where they call.

subprocess.run is looked up on each call, not when Git is made: a step's
deadline (steps/_common.py patches subprocess.run with its budget) and a
test's patch of subprocess.run both reach git.
"""
from __future__ import annotations

import os
import subprocess
from typing import Callable, Optional

# How much of git's stderr an error keeps: its end is the news.
TAIL = 300


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value or ""


class GitError(RuntimeError):
    """git exited non-zero. args: git's arguments; rc: its exit code;
    stderr_tail: the end of its stderr; stdout_tail: the end of its stdout."""

    def __init__(self, args, rc: int, stderr_tail: str, stdout_tail: str = ""):
        self.message = f"git {' '.join(args[:2])} failed: {stderr_tail}"
        super().__init__(self.message)
        self.args = tuple(args)
        self.rc = rc
        self.stderr_tail = stderr_tail
        self.stdout_tail = stdout_tail

    def __str__(self):
        return self.message


class Git:
    """git in one repository. repo None runs git with no -C (ls-remote of a URL)."""

    def __init__(self, repo: Optional[str | os.PathLike], timeout: Optional[float] = 120,
                 runner: Optional[Callable] = None):
        self.repo = repo
        self.timeout = timeout
        self._runner = runner

    def command(self, *args) -> list[str]:
        where = [] if self.repo is None else ["-C", str(self.repo)]
        return ["git", *where, *args]

    def call(self, *args, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
        """The finished git process, whatever its exit code."""
        run = self._runner or subprocess.run
        return run(self.command(*args), capture_output=True, text=True,
                   timeout=self.timeout if timeout is None else timeout)

    def output(self, *args, check: bool = True, timeout: Optional[float] = None) -> str:
        """git's whole stdout. With check, a non-zero exit raises GitError."""
        proc = self.call(*args, timeout=timeout)
        out = _text(proc.stdout)
        if check and proc.returncode != 0:
            raise GitError(args, proc.returncode, _text(proc.stderr).strip()[-TAIL:],
                           out.strip()[-TAIL:])
        return out

    def run(self, *args, check: bool = True, timeout: Optional[float] = None) -> str:
        """git's stdout without its trailing newline."""
        return self.output(*args, check=check, timeout=timeout).rstrip("\n")
