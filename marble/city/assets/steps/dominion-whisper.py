#!/usr/bin/env python3
"""Predictive Failure Whisperer: SMART/NVMe wear, disk linear regression, TLS expiry (Phase 14)."""
import json
import sys
from pathlib import Path
from datetime import datetime, timezone

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import budget  # noqa: E402
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402

# Fleet machines run systems Marble does not control, some maybe without
# timeout(1) or bash, so their commands go without a host timeout.
PEER = SshPeerAdapter(connect_timeout=5, budget=budget)


def days_until_full(samples, threshold_pct=95.0):
    """Ordinary least squares linear regression on [(day_offset, used_pct), ...].

    Returns estimated days from the latest sample until threshold_pct is reached,
    or None when usage is flat/decreasing or fewer than 2 points exist.
    """
    if not samples or len(samples) < 2:
        return None
    xs = [float(x) for x, _ in samples]
    ys = [float(y) for _, y in samples]
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    if slope <= 0.001:
        return None
    last_x, last_y = xs[-1], ys[-1]
    if last_y >= threshold_pct:
        return 0.0
    intercept = my - slope * mx
    target_x = (threshold_pct - intercept) / slope
    return max(0.0, round(target_x - last_x, 1))


def analyze_smart(smart_json):
    """Extract predictive hardware failure signals from smartctl --json output."""
    findings = []
    if not smart_json:
        return findings
    status = smart_json.get("smart_status", {})
    if status and status.get("passed") is False:
        findings.append({"severity": "critical", "signal": "smart_failed", "detail": "SMART overall-health failed"})
    nvme = smart_json.get("nvme_smart_health_information_log") or {}
    pct_used = nvme.get("percentage_used", 0)
    if pct_used >= 80:
        findings.append({"severity": "warn" if pct_used < 95 else "critical", "signal": "nvme_wear", "detail": f"NVMe percentage_used={pct_used}%"})
    if (nvme.get("media_errors") or 0) > 0:
        findings.append({"severity": "critical", "signal": "nvme_media_errors", "detail": f"NVMe media_errors={nvme['media_errors']}"})
    if (nvme.get("available_spare") is not None) and nvme["available_spare"] <= (nvme.get("available_spare_threshold") or 10):
        findings.append({"severity": "critical", "signal": "nvme_spare_low", "detail": f"NVMe available_spare={nvme['available_spare']}%"})
    return findings


def check_tls_expiries(certs, now=None, warn_days=21):
    """Flag TLS certificates expiring within warn_days."""
    now = now or datetime.now(timezone.utc)
    alerts = []
    for c in certs or []:
        exp = c.get("not_after")
        if not exp:
            continue
        dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        days = (dt - now).days
        if days <= warn_days:
            alerts.append({"host": c.get("host"), "days_left": days, "not_after": exp})
    return alerts


PSEUDO_FS = {"overlay", "composefs", "squashfs", "tmpfs", "devtmpfs"}


def parse_df_warning(host, df_output, threshold=85):
    """Parse `df -PT / /var` output, preferring writable /var over read-only ostree/composefs /."""
    candidates = []
    for line in (df_output or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 7:
            continue
        fs_type = parts[1].lower()
        if fs_type in PSEUDO_FS:
            continue
        try:
            pct = int(parts[5].rstrip("%"))
        except ValueError:
            continue
        mount = parts[6]
        candidates.append((mount, pct))
    if not candidates:
        return None
    # Prefer /var if present (ostree/Silverblue/Bazzite), else highest usage mount
    mount, pct = max(candidates, key=lambda item: (item[0] == "/var", item[1]))
    if pct >= threshold:
        return {"host": host, "mount": mount, "used_pct": pct}
    return None


DF = "df -PT / /var 2>/dev/null || df -PT /"
STATE_PEERS = Path("/srv/marble/state/dominion-peers.json")
STATE_OUT = Path("/srv/marble/state/dominion-whisper.json")


def run_step(peers_file=STATE_PEERS, out_file=STATE_OUT, peer=None):
    import importlib.util

    peers = []
    try:
        peers = (json.loads(Path(peers_file).read_text()).get("peers") or [])
    except (OSError, ValueError):
        pass
    disk_warnings = []
    for p in peers:
        if not p.get("reachable") or p.get("os") not in ("linux", "synology-dsm"):
            continue
        res = (peer or PEER).run(p["host"], DF, user=p.get("user"), port=p.get("port"),
                                 timeout=15, host_timeout=False)
        try:
            warning = parse_df_warning(p["host"], res.stdout) if res.ok else None
        except ValueError:
            continue
        if warning:
            disk_warnings.append(warning)

    renewal_alerts = []
    try:
        pb_path = Path(__file__).resolve().parent / "porkbun.py"
        spec = importlib.util.spec_from_file_location("porkbun", pb_path)
        pb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pb)
        res = pb.call_api("domain/listAll", dry_run=False)
        if res.get("status") == "SUCCESS":
            renewal_alerts = pb.check_renewals(res.get("domains") or [])
        else:
            print(f"dominion-whisper: Porkbun answered {res.get('status')!r}; no renewal check",
                  file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - the report goes out without renewals
        print(f"dominion-whisper: no renewal check: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)

    report = {
        "disk_warnings": disk_warnings,
        "renewal_alerts": renewal_alerts,
    }
    try:
        Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        Path(out_file).write_text(json.dumps(report, indent=2) + "\n")
    except OSError:
        pass
    summary = (
        f"Predictive whisper: {len(disk_warnings)} disk warning(s), "
        f"{len(renewal_alerts)} domain renewal alert(s)."
    )
    return {
        "outcome": "pass",
        "summary": summary,
        "metadata": {
            "marble.whisper_disk_warnings": str(len(disk_warnings)),
            "marble.whisper_renewal_alerts": str(len(renewal_alerts)),
        },
        "root_metadata": {},
    }


if __name__ == "__main__":
    print(json.dumps(run_step()))
