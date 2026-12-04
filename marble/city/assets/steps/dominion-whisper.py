#!/usr/bin/env python3
"""Predictive Failure Whisperer: SMART/NVMe wear, disk linear regression, TLS expiry (Phase 14)."""
import json
import sys
from datetime import datetime, timezone

sys.dont_write_bytecode = True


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
