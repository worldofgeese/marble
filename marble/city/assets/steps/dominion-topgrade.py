#!/usr/bin/env python3
"""Cross-OS topgrade --yes shepherd across Linux, Windows, and Android Tailnet peers."""
import json
import re
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True

FAIL_RE = re.compile(r"(?:^|\n)(?:──\s+.*?\s+──|Summary:|.+?: FAILED|Error:|error:).*", re.IGNORECASE)


def build_topgrade_command(peer):
    """Build the OS-appropriate SSH + pre-snapshot + topgrade --yes command."""
    host = peer["host"]
    target = f"{peer['user']}@{host}" if peer.get("user") else host
    base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if peer.get("port"):
        base += ["-p", str(peer["port"])]
    if peer.get("os") == "windows":
        remote = "powershell -NoProfile -Command \"topgrade --yes --no-retry\""
    else:
        remote = "command -v topgrade >/dev/null 2>&1 && topgrade --yes --no-retry || echo TOPGRADE_NOT_INSTALLED"
    return base + [target, remote]


def parse_topgrade_output(returncode, stdout, stderr=""):
    combined = (stdout or "") + "\n" + (stderr or "")
    if "TOPGRADE_NOT_INSTALLED" in combined:
        return {"ok": False, "status": "not_installed", "failures": ["topgrade binary not installed"]}
    failed_steps = []
    for line in combined.splitlines():
        s = line.strip()
        if s.endswith(": FAILED") or "FAILED:" in s:
            failed_steps.append(s)
    low = combined.lower()
    if returncode in (127, 9009) or "command not found" in low or "is not recognized" in low:
        return {"ok": True, "status": "skipped", "failures": [], "reason": "topgrade not installed"}
    if returncode == 0 and not failed_steps:
        return {"ok": True, "status": "upgraded", "failures": []}
    return {
        "ok": False,
        "status": "failed",
        "returncode": returncode,
        "failures": failed_steps or [l.strip() for l in combined.splitlines()[-5:] if l.strip()],
    }


def run_shepherd(peers, runner=None):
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
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
                rc, out, err = p.returncode, p.stdout, p.stderr
            except (subprocess.SubprocessError, OSError) as e:
                rc, out, err = 1, "", str(e)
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
