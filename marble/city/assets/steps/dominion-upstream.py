#!/usr/bin/env python3
"""Deduplicated upstream bug filer & chat-gated PR stager for verified fleet anomalies."""
import json
import subprocess
import sys

sys.dont_write_bytecode = True


def format_issue(anomaly, repro_cmd="", version=""):
    title = f"[marble-patrol] {anomaly['process']} high CPU ({anomaly['cpu']:.1f}%) on {anomaly['host']}"
    body = (
        f"## Observed Anomaly\n"
        f"- **Host:** `{anomaly['host']}`\n"
        f"- **Process:** `{anomaly['process']}`\n"
        f"- **Measured CPU:** `{anomaly['cpu']:.1f}%` (rolling baseline `{anomaly.get('baseline_cpu', 0.0):.1f}%`)\n"
    )
    if version:
        body += f"- **Version:** `{version}`\n"
    if repro_cmd:
        body += f"\n## Verification Command\n```bash\n{repro_cmd}\n```\n"
    body += "\n_Filed autonomously by Marble's Tailnet Praetorian patrol._\n"
    return title, body


def file_upstream_issue(repo, anomaly, existing_titles=(), apply=False, runner=None):
    title, body = format_issue(anomaly)
    if any(anomaly["process"].lower() in t.lower() for t in existing_titles):
        return {"status": "duplicate", "title": title}
    if not apply:
        return {"status": "staged", "repo": repo, "title": title, "body": body}
    cmd = ["gh", "issue", "create", "--repo", repo, "--title", title, "--body", body]
    if runner is not None:
        url = runner(cmd)
    else:
        url = subprocess.check_output(cmd, text=True, timeout=30).strip()
    return {"status": "filed", "repo": repo, "title": title, "url": url}
