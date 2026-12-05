"""SSH (Linux/macOS/Windows) and Wireless ADB (Android) peer adapters."""
import subprocess
from typing import Optional
from marble_core.ports.shell import CommandResult


class SshPeerAdapter:
    def __init__(self, *, ssh_config: Optional[str] = None, known_hosts: Optional[str] = None, connect_timeout: int = 8):
        self._ssh_config = ssh_config
        self._known_hosts = known_hosts
        self._connect_timeout = connect_timeout

    def run(self, target: str, command: str, *, timeout: int = 30, user: Optional[str] = None, port: Optional[int] = None) -> CommandResult:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self._connect_timeout}"]
        if self._ssh_config:
            cmd += ["-F", self._ssh_config]
        if self._known_hosts:
            cmd += ["-o", f"UserKnownHostsFile={self._known_hosts}"]
        if port:
            cmd += ["-p", str(port)]
        dest = f"{user}@{target}" if user else target
        cmd += [dest, command]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return CommandResult(rc=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
        except subprocess.TimeoutExpired as exc:
            return CommandResult(rc=124, stdout=exc.stdout or "", stderr=f"timeout after {timeout}s")
        except OSError as exc:
            return CommandResult(rc=127, stdout="", stderr=str(exc))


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
