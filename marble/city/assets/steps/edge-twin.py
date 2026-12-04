#!/usr/bin/env python3
"""Immortal Edge Twin outage classifier for kypris-deadman / marble-edge (Phase 12)."""
import sys

sys.dont_write_bytecode = True


def classify_outage(loving_kypris_ok, mother_ok, paphos_ok, wan_ok=True):
    """Classify home outage from multi-peer reachability before waking Tao."""
    if loving_kypris_ok and mother_ok and paphos_ok:
        return {"verdict": "healthy", "severity": "ok", "summary": "All core home nodes are reachable."}
    if not wan_ok or (not loving_kypris_ok and not mother_ok and not paphos_ok):
        return {
            "verdict": "isp_or_power_outage",
            "severity": "critical",
            "summary": "loving-kypris, mother, and paphos are all unreachable — likely home ISP drop or power outage.",
        }
    if not loving_kypris_ok and (mother_ok or paphos_ok):
        return {
            "verdict": "host_panic",
            "severity": "critical",
            "summary": "loving-kypris is dark while mother/paphos are still up — likely loving-kypris host panic or Marble crash.",
        }
    down = [n for n, ok in (("mother", mother_ok), ("paphos", paphos_ok)) if not ok]
    return {
        "verdict": "peer_degraded",
        "severity": "warn",
        "summary": f"loving-kypris is up, but {', '.join(down)} is unreachable.",
    }
