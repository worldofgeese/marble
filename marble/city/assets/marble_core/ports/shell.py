"""RemotePeerPort & CommandResult — unified execution contract for SSH, Windows, and ADB peers."""
from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class CommandResult:
    rc: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


class RemotePeerPort(Protocol):
    def run(self, target: str, command: str, *, timeout: int = 30, user: Optional[str] = None, port: Optional[int] = None) -> CommandResult:
        """Run a command on a local host, SSH peer, or ADB device."""
        ...
