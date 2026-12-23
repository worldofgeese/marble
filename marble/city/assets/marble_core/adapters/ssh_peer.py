"""SSH (Linux/macOS/Windows) and Wireless ADB (Android) peer adapters."""
import math
import shlex
import subprocess
from typing import Callable, Optional, Union
from marble_core.ports.shell import TIMED_OUT, UNREACHABLE, CommandResult


# After its budget, timeout(1) on the host sends TERM, then KILL this much later.
HOST_KILL_GRACE = 5


def host_command(script: str, timeout: Optional[float]) -> str:
    """script as the command ssh runs on a Linux host: under timeout(1) with
    timeout seconds, rounded up, or unchanged when timeout is None. Killing
    ssh does not stop the script on the host (home-manager-832c.5.8.2), so
    every remote script with a budget carries it to the host."""
    if timeout is None:
        return script
    return (f"timeout --kill-after={HOST_KILL_GRACE} {max(math.ceil(timeout), 1)} "
            f"bash -c {shlex.quote(script)}")


class SshPeerAdapter:
    """The one way Marble runs a command over ssh. Every call:

    - runs with BatchMode=yes and a ConnectTimeout, so it never waits on a prompt;
    - fits its wait inside budget(timeout), the step's or order's deadline
      (steps pass _common.budget; the default leaves timeout unchanged);
    - carries the same budget to the host under timeout(1) (host_command), so
      the command also dies there when ssh gives up;
    - tells exit 0, a failure, a timeout (124) and an unreachable peer (255)
      apart through CommandResult.kind.

    host_timeout=False sends the command as it is, for a peer that may have no
    timeout(1) or bash (a Windows peer, an unknown fleet machine)."""

    def __init__(self, *, ssh_config: Optional[str] = None, known_hosts: Optional[str] = None,
                 connect_timeout: int = 8, budget: Optional[Callable[[Optional[float]], Optional[float]]] = None):
        self._ssh_config = ssh_config
        self._known_hosts = known_hosts
        self._connect_timeout = connect_timeout
        self._budget = budget or (lambda timeout: timeout)

    def argv(self, target: str, command: str, *, user: Optional[str] = None, port: Optional[int] = None) -> list:
        """The ssh command line for command on target."""
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self._connect_timeout}"]
        if self._ssh_config:
            cmd += ["-F", self._ssh_config]
        if self._known_hosts:
            cmd += ["-o", f"UserKnownHostsFile={self._known_hosts}"]
        if port:
            cmd += ["-p", str(port)]
        dest = f"{user}@{target}" if user else target
        return cmd + [dest, command]

    def process(self, target: str, command: str, *, timeout: Optional[float] = 30, user: Optional[str] = None,
                port: Optional[int] = None, slack: float = 0, text: bool = True,
                input: Union[str, bytes, None] = None, host_timeout: bool = True) -> subprocess.CompletedProcess:
        """The completed ssh process; raises subprocess.TimeoutExpired when ssh
        outlives its wait and OSError when ssh cannot start. Exit 124 means the
        command ran out of time on the host.

        slack: seconds ssh waits past the host's timeout, so timeout(1) on the
        host ends the command first and its output comes back. Both stay
        within budget. timeout=None: bound only by the deadline, on both
        sides; with no deadline either, no bound at all."""
        wait = self._budget(None if timeout is None else timeout + slack)
        remote = None
        # Any wait, even one set only by the deadline, also bounds the host:
        # killing ssh at the deadline does not stop the command there.
        if wait is not None and host_timeout:
            cap = wait - slack
            remote = max(cap if timeout is None else min(timeout, cap), 0.1)
        stdin = {"stdin": subprocess.DEVNULL} if input is None else {"input": input}
        return subprocess.run(self.argv(target, host_command(command, remote), user=user, port=port),
                              capture_output=True, text=text, timeout=wait, **stdin)

    def run(self, target: str, command: str, *, timeout: Optional[float] = 30, user: Optional[str] = None,
            port: Optional[int] = None, slack: float = 0, text: bool = True,
            input: Union[str, bytes, None] = None, host_timeout: bool = True) -> CommandResult:
        """process() as a CommandResult; it never raises."""
        empty = "" if text else b""
        try:
            proc = self.process(target, command, timeout=timeout, user=user, port=port, slack=slack,
                                text=text, input=input, host_timeout=host_timeout)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or empty
            if text and isinstance(out, bytes):
                out = out.decode(errors="replace")
            note = f"timeout after {exc.timeout:g}s"
            return CommandResult(rc=124, stdout=out, stderr=note if text else note.encode(), kind=TIMED_OUT)
        except OSError as exc:
            return CommandResult(rc=127, stdout=empty, stderr=str(exc) if text else str(exc).encode(),
                                 kind=UNREACHABLE)
        return CommandResult(rc=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


class AdbPeerAdapter:
    """Android Wireless Debugging adapter over Tailscale (e.g. 100.73.45.32:5555)."""
    def __init__(self, adb_bin: str = "adb"):
        self._adb = adb_bin

    def run(self, target: str, command: str, *, timeout: int = 30, user: Optional[str] = None, port: Optional[int] = None) -> CommandResult:
        serial = f"{target}:{port}" if port and ":" not in target else target
        cmd = [self._adb, "-s", serial, "shell", command]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return CommandResult(rc=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
        except subprocess.TimeoutExpired as exc:
            return CommandResult(rc=124, stdout=exc.stdout or "", stderr=f"adb timeout after {timeout}s")
        except OSError as exc:
            return CommandResult(rc=127, stdout="", stderr=str(exc))
