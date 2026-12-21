#!/usr/bin/env python3
"""Send one dead-man heartbeat to kypris-deadman (bead home-manager-832c.12.6).

The checker is a Cloudflare Worker off loving-kypris (`deadman/`, AGENTS.md
"Dead-man heartbeat"). It alerts Tao on Telegram when a sender stops pinging.
This is Marble's sender: the `deadman-heartbeat` exec order in the city
(`--id marble`, the default), so the ping stops when the container or Gas
City's order scheduler stops. The host has its own sender, host/deadman-ping.py
in the state repo (`--id loving-kypris`, ADR-0015), so a broken Marble commit
cannot silence the host. Both derive the key from the same MESSAGE.

The request carries `Authorization: Bearer <hex HMAC-SHA256(bot token,
"deadman-heartbeat")>`. The bot token is @mother6000bot's, which both senders
already hold: the container reads /run/secrets/factory_telegram_bot_token, the
host reads the Podman secret of the same name. Only the HMAC leaves the host,
never the token. A script and not a bare curl because the key must be derived
and must stay out of argv.

The city's sender is also a probe (ticket #1105). When its ping fails after a
good one, it emits one homelab.fault, so an agent looks at why while the
checker counts down its 30 minutes; that alert is Tao's. RED_FILE marks the
failing streak, so a streak wakes Marble once; the next good ping clears it.
The host's sender needs no such mark: its unit fails, and the drop-in for all
services (systemd/user/service.d/10-fleet-alert.conf) wakes Marble.
"""
import argparse
import hashlib
import hmac
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
import faults  # noqa: E402
from workflows import budget, deadline, run  # noqa: E402

URL = "https://kypris-deadman.crimson-thunder-f4a5.workers.dev"
SECRET = "factory_telegram_bot_token"
TOKEN_FILE = f"/run/secrets/{SECRET}"
MESSAGE = b"deadman-heartbeat"
ORDER_TIMEOUT = 60  # orders/deadman-heartbeat.toml timeout (and the host unit's TimeoutStartSec)
PODMAN_TIMEOUT = 20  # one podman secret inspect, host only
SEND_TIMEOUT = 30  # one request to the checker
# Outside the city tree, on the openclaw_marble_work volume (suspension-watch.py STATE).
RED_FILE = Path(os.environ.get("MARBLE_DEADMAN_RED") or "/srv/marble/state/deadman-red")


def bot_token():
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as handle:
            return handle.read().strip()
    out = subprocess.run(
        ["podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}", SECRET],
        check=True, capture_output=True, text=True, timeout=budget(PODMAN_TIMEOUT),
    ).stdout
    return out.strip()


def ping_key(token):
    return hmac.new(token.encode(), MESSAGE, hashlib.sha256).hexdigest()


def request(method, path, key, query=None):
    url = f"{URL}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, method=method, headers={
        "Authorization": f"Bearer {key}",
        # workers.dev answers Python-urllib's default User-Agent with 403.
        "User-Agent": "kypris-deadman-ping/1",
    })
    with urllib.request.urlopen(req, timeout=budget(SEND_TIMEOUT)) as resp:
        return resp.status, resp.read().decode()


def ping_paphos_lan():
    """Best-effort LAN/Tailscale off-box heartbeat to paphos (bead home-manager-832c.15.6).

    Never fails the Cloudflare deadman ping; provides an internet-independent
    heartbeat once paphos has marble's forced-command key deployed.
    """
    try:
        subprocess.run(
            [
                "ssh",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                "fleet-heartbeat@paphos.hound-celsius.ts.net",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def note_red(failed):
    """Wake Marble once per failing streak of the city's ping; clear it on a good one."""
    if not failed:
        try:
            RED_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        return
    if RED_FILE.exists():
        return
    try:
        RED_FILE.parent.mkdir(parents=True, exist_ok=True)
        RED_FILE.write_text("")
    except OSError:
        return
    fault = f"marble-deadman-{int(RED_FILE.stat().st_mtime)}"
    if not faults.emit(run, "loving-kypris/marble:deadman-heartbeat", "Marble's dead-man ping failed",
                       faults.payload(fault, "deadman-ping-failed", "loving-kypris",
                                      "marble:deadman-heartbeat",
                                      "kypris-deadman after 30 minutes without a ping")):
        try:
            RED_FILE.unlink(missing_ok=True)  # the next failing ping tries again
        except OSError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--id", default="marble", help="sender id (default: marble)")
    parser.add_argument("--max", type=int, help="minutes without a ping before an alert")
    parser.add_argument("--note", default="", help="short status shown in the alert")
    parser.add_argument("--status", action="store_true", help="print the checker's state instead")
    parser.add_argument("--forget", action="store_true", help="delete this sender (retire a test id)")
    args = parser.parse_args(argv)
    pinging = not args.status and not args.forget
    if pinging and args.id == "marble":
        ping_paphos_lan()
    code = ping(args)
    if pinging and args.id == "marble":
        note_red(code != 0)
    return code


def ping(args):
    try:
        key = ping_key(bot_token())
        if args.status:
            status, body = request("GET", "/status", key)
        elif args.forget:
            status, body = request("DELETE", f"/sender/{args.id}", key)
        else:
            query = {"note": args.note} if args.note else {}
            if args.max:
                query["max"] = str(args.max)
            status, body = request("POST", f"/ping/{args.id}", key, query)
    except urllib.error.HTTPError as error:
        print(f"deadman: HTTP {error.code}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as error:
        # Podman stalls while a large image layer commits (bead home-manager-832c.19).
        # A stalled Podman is not a host that is down: skip this ping, and
        # kypris-deadman alerts when no ping arrives for 30 minutes.
        print(f"deadman: skipped this ping: {error}", file=sys.stderr)
        return 1 if args.status or args.forget else 0
    except (urllib.error.URLError, OSError, subprocess.SubprocessError) as error:
        print(f"deadman: {error}", file=sys.stderr)
        return 1
    print(body)
    return 0 if status == 200 else 1


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
