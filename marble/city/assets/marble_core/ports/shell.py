"""RemotePeerPort & CommandResult — unified execution contract for SSH, Windows, and ADB peers."""
from dataclasses import dataclass
from typing import Optional, Protocol, Union

# What became of a remote command (CommandResult.kind).
OK = "ok"                    # exit 0
FAILED = "failed"            # the command ran and exited non-zero
TIMED_OUT = "timed_out"      # exit 124: timeout(1) on the host, or ssh outlived its wait
UNREACHABLE = "unreachable"  # exit 255: ssh could not reach the peer, or could not start


def kind_of(rc: int) -> str:
    """The kind an exit status alone tells."""
    if rc == 0:
        return OK
    if rc == 124:
        return TIMED_OUT
    if rc == 255:
        return UNREACHABLE
    return FAILED


@dataclass(frozen=True)
class CommandResult:
    """stdout and stderr are str, or bytes when the call asked for text=False.
    kind is read from rc unless the adapter sets it (a local timeout or a
    missing ssh has no remote exit status)."""
    rc: int
    stdout: Union[str, bytes]
    stderr: Union[str, bytes]
    kind: str = ""

    def __post_init__(self):
        if not self.kind:
            object.__setattr__(self, "kind", kind_of(self.rc))

    @property
    def ok(self) -> bool:
        return self.rc == 0


class RemotePeerPort(Protocol):
    def run(self, target: str, command: str, *, timeout: Optional[float] = 30, user: Optional[str] = None,
            port: Optional[int] = None, slack: float = 0, text: bool = True,
            input: Union[str, bytes, None] = None, host_timeout: bool = True) -> CommandResult:
        """Run a command on a local host, SSH peer, or ADB device."""
        ...
