#!/usr/bin/env python3
"""Keep the city's tmux server up between passes (bead home-manager-qrnn).

Marble's sessions run on Gas City's tmux transport (city.toml: supports_acp =
false). gc starts that server on the city socket with the first session and
sets exit-empty off on it (internal/runtime/tmux ConfigureServer), so it should
outlive its sessions, but a city stop or supervisor restart tears it down
(cmd/gc/cmd_stop.go teardownServerForStop) and nothing starts it again until
the next session. Until then gc doctor's orphan-sessions check cannot list the
sessions and warns "listing sessions partially failed: tmux server unreachable:
no tmux server running" (internal/runtime/tmux/adapter.go ListRunning). A
server that is up and holds no sessions answers with an empty list, which the
check reports as "no orphaned sessions".

The tmux-server-keepalive order runs this every 5 minutes, with no model. When
the city socket answers, it does nothing. When tmux says no server is there, it
starts one the way gc would: same socket (city.toml [session] socket, else the
city name), exit-empty off, and the supervisor's own environment and working
directory, not this order's, so a session gc later creates on it inherits what
it would have inherited from a server gc started. Any other tmux reply is left
alone and reported.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
import tomllib

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import CITY, deadline, run  # noqa: E402
from exitcodes import EX_OK, EX_REFUSED  # noqa: E402

ORDER_TIMEOUT = 60  # orders/tmux-server-keepalive.toml timeout
TMUX_TIMEOUT = 10
# internal/runtime/tmux/tmux.go wrapError: the replies that mean no server.
NO_SERVER = ("no server running", "error connecting to", "server exited unexpectedly")


def city_status():
    return json.loads(run("gc", "status", "--json", timeout=30))


def socket_name(status):
    """city.toml [session] socket, else the city name (cmd/gc/providers.go)."""
    session = tomllib.loads((CITY / "city.toml").read_text()).get("session", {})
    name = session.get("socket") or status.get("city_name")
    if not isinstance(name, str) or not name:
        raise ValueError("no city name in gc status --json")
    return name


def supervisor_env(pid):
    """The environment and working directory of the process that owns the city."""
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    env = dict(item.split("=", 1) for item in raw.decode().split("\0") if "=" in item)
    return env, os.readlink(f"/proc/{pid}/cwd")


def tmux(socket, *args, env=None, cwd=None):
    return subprocess.run(["tmux", "-u", "-L", socket, *args], capture_output=True,
                          text=True, timeout=TMUX_TIMEOUT, env=env, cwd=cwd)


def server_up(socket):
    """True when the socket answers, False when tmux says there is no server."""
    probe = tmux(socket, "list-sessions", "-F", "#{session_name}")
    if probe.returncode == 0 or "no current target" in probe.stderr:
        return True
    if any(text in probe.stderr for text in NO_SERVER):
        return False
    raise RuntimeError(f"tmux list-sessions: {probe.stderr.strip() or probe.returncode}")


def main():
    try:
        status = city_status()
        socket = socket_name(status)
        if server_up(socket):
            print(f"tmux-server-keepalive: server on socket {socket} is up")
            return EX_OK
        pid = status.get("controller", {}).get("pid")
        if not isinstance(pid, int) or pid <= 0:
            raise ValueError("no controller pid in gc status --json")
        env, cwd = supervisor_env(pid)
        started = tmux(socket, "start-server", ";", "set-option", "-g", "exit-empty", "off",
                       env=env, cwd=cwd)
        if started.returncode != 0 or not server_up(socket):
            raise RuntimeError(f"tmux start-server: {started.stderr.strip() or started.returncode}")
    except Exception as exc:  # noqa: BLE001 — report, never retry blindly
        print(f"tmux-server-keepalive: left alone: {exc}", file=sys.stderr)
        return EX_REFUSED
    print(f"tmux-server-keepalive: started the tmux server on socket {socket} "
          "(exit-empty off)")
    return EX_OK


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    sys.exit(main())
