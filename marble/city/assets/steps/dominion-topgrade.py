#!/usr/bin/env python3
"""Cross-OS topgrade --yes shepherd across Linux, Windows, and Android Tailnet peers."""
import json
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _redact  # noqa: E402
from _common import budget  # noqa: E402
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402
from marble_core.ports.shell import TIMED_OUT, UNREACHABLE  # noqa: E402

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TAIL_LINES = 40  # the shepherd reads these and writes the diagnosis (#1110)
TOPGRADE_TIMEOUT = 240
# Fleet machines run systems Marble does not control (Windows among them), so
# topgrade goes without a host timeout.
PEER = SshPeerAdapter(connect_timeout=10, budget=budget)


def topgrade_remote(peer):
    """The OS-appropriate topgrade --yes command the peer runs."""
    if peer.get("os") == "windows":
        return "powershell -NoProfile -Command \"topgrade --yes --no-retry\""
    return "command -v topgrade >/dev/null 2>&1 && topgrade --yes --no-retry || echo TOPGRADE_NOT_INSTALLED"


def build_topgrade_command(peer):
    """The ssh command line PEER runs for peer (what a runner is given)."""
    return PEER.argv(peer["host"], topgrade_remote(peer), user=peer.get("user"), port=peer.get("port"))


def parse_topgrade_output(returncode, stdout, stderr=""):
    """Facts only: the exit code and the redacted last lines of the output. No regex
    decides what failed; the shepherd reads the tail in its digest (#1110)."""
    combined = (stdout or "") + "\n" + (stderr or "")
    low = combined.lower()
    if ("TOPGRADE_NOT_INSTALLED" in combined or returncode in (127, 9009)
            or "command not found" in low or "is not recognized" in low):
        return {"ok": True, "status": "skipped", "reason": "topgrade not installed", "tail": []}
    tail = [_redact.redact(ANSI.sub("", line))[0][:200] for line in combined.splitlines() if line.strip()][-TAIL_LINES:]
    return {"ok": returncode == 0, "status": "upgraded" if returncode == 0 else "failed",
            "returncode": returncode, "tail": tail}


def run_shepherd(peers, runner=None, ssh=None):
    """Run topgrade --yes on every eligible, online, reachable peer."""
    results = []
    for peer in peers:
        if not peer.get("topgrade") or not peer.get("online", True):
            results.append({"host": peer["host"], "status": "skipped", "ok": True})
            continue
        cmd = build_topgrade_command(peer)
        if runner is not None:
            rc, out, err = runner(cmd, peer)
        else:
            res = (ssh or PEER).run(peer["host"], topgrade_remote(peer), user=peer.get("user"),
                                    port=peer.get("port"), timeout=TOPGRADE_TIMEOUT, host_timeout=False)
            rc, out, err = res.rc, res.stdout, res.stderr
            if res.kind == TIMED_OUT or (res.kind == UNREACHABLE and rc != 255):
                rc = 1  # ssh gave up or did not start: a failure, never "not installed" (127)
        parsed = parse_topgrade_output(rc, out, err)
        results.append({"host": peer["host"], "os": peer.get("os", "linux"), **parsed})
    return {"results": results, "all_ok": all(r.get("ok") for r in results)}


STATE_PEERS = Path("/srv/marble/state/dominion-peers.json")
STATE_OUT = Path("/srv/marble/state/dominion-topgrade.json")


def run_step(peers_file=STATE_PEERS, out_file=STATE_OUT, runner=None):
    peers = []
    try:
        peers = json.loads(Path(peers_file).read_text()).get("peers") or []
    except (OSError, ValueError):
        fleet = json.loads((Path(__file__).resolve().parents[1] / "tailnet-fleet.json").read_text())
        peers = fleet.get("peers") or []
    # Only attempt topgrade on peers verified reachable during discover
    eligible = [p for p in peers if p.get("reachable", True)]
    res = run_shepherd(eligible, runner=runner)
    try:
        Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        Path(out_file).write_text(json.dumps(res, indent=2) + "\n")
    except OSError:
        pass
    upgraded = [r["host"] for r in res["results"] if r.get("status") == "upgraded"]
    failed = [r["host"] for r in res["results"] if r.get("status") == "failed"]
    summary = (
        f"Topgrade shepherd: {len(upgraded)} upgraded ({', '.join(upgraded) or 'none'}), "
        f"{len(failed)} failed ({', '.join(failed) or 'none'})."
    )
    return {
        "outcome": "pass" if res["all_ok"] else "fail",
        "summary": summary,
        "metadata": {
            "marble.topgrade_upgraded": ",".join(upgraded),
            "marble.topgrade_failed": ",".join(failed),
        },
        "root_metadata": {},
    }


if __name__ == "__main__":
    print(json.dumps(run_step()))
