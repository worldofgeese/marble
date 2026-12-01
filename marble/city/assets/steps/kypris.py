"""loving-kypris's own health lines in the survey (bead home-manager-832c.11.21.1).

quadlet-drift.py sees only containers that carry PODMAN_SYSTEMD_UNIT, the label
Quadlet (and `podman generate systemd`) puts on every container it runs. A
`podman run` by hand or by a one-off job has no such label, so 15 exited
one-offs and a hung `podman run --rm` piled up unseen for two weeks (bead
home-manager-832c.11.21). The survey's capture already lists every container
(`podman ps -a --format json`); unmanaged() picks the ones without the label
that are older than UNMANAGED_DAYS, running or not.

/boot on Fedora CoreOS holds one kernel and initramfs per deployment, about
130 MiB each, on a 350 MiB partition: two fit, a third does not, so an update
fails once /boot is BOOT_WARN full. The capture adds `df -P -k /boot`.

Report only: nothing here removes a container or a deployment. lines() renders
the Report's loving-kypris section from survey/host.json.
"""
import json
import time

import mother

HOST = "loving-kypris"
UNIT_LABEL = "PODMAN_SYSTEMD_UNIT"
UNMANAGED_DAYS = 2  # a one-off from today's pass is not yet litter
BOOT_WARN = 0.75  # of /boot used
BOOT_DF = "boot.df"
LIST_MAX = 10


def unmanaged(containers, now=None, days=UNMANAGED_DAYS):
    """Containers without Quadlet's label, created more than days ago, oldest first."""
    now = time.time() if now is None else now
    out = []
    for c in containers:
        labels = c.get("Labels") or {}
        if labels.get(UNIT_LABEL):
            continue
        created = c.get("Created")
        if not isinstance(created, (int, float)) or now - created < days * 86400:
            continue
        names = c.get("Names") or ["?"]
        out.append({"name": names[0] if isinstance(names, list) else names,
                    "state": c.get("State", ""), "image": c.get("Image", ""),
                    "age_days": round((now - created) / 86400, 1)})
    return sorted(out, key=lambda c: -c["age_days"])


def survey_host(logs_dir, containers, now=None):
    """survey/host.json's record: unmanaged containers and /boot usage."""
    try:
        boot = mother.parse_df((logs_dir / BOOT_DF).read_text())
    except OSError:
        boot = None
    return {"host": HOST, "unmanaged_days": UNMANAGED_DAYS,
            "unmanaged": unmanaged(containers, now), "boot": boot}


def warnings(data):
    """Conditions the Report and the step summary call out."""
    out = []
    if not isinstance(data, dict):
        return out
    if data.get("unmanaged"):
        out.append(f"{len(data['unmanaged'])} container(s) outside Quadlet older than "
                   f"{data.get('unmanaged_days', UNMANAGED_DAYS)} days")
    boot = data.get("boot")
    if boot and boot["used_pct"] >= BOOT_WARN * 100:
        out.append(f"/boot at or above {BOOT_WARN:.0%} used, so a third deployment may not fit")
    return out


def lines(data):
    if not isinstance(data, dict):
        return [f"{HOST}: not surveyed this pass."]
    out = [f"{HOST}, read only:"]
    found = data.get("unmanaged") or []
    days = data.get("unmanaged_days", UNMANAGED_DAYS)
    line = (f"- Containers outside Quadlet (no {UNIT_LABEL} label) older than {days} days: "
            f"{len(found)}")
    if found:
        running = sum(1 for c in found if c["state"] == "running")
        shown = "; ".join(f"{c['name']} {c['state']} {c['age_days']:g} days" for c in found[:LIST_MAX])
        more = f"; and {len(found) - LIST_MAX} more" if len(found) > LIST_MAX else ""
        line += f" ({running} running): {shown}{more}. Report only; nothing was removed"
    out.append(line + ".")
    boot = data.get("boot")
    if boot:
        line = f"- /boot: {boot['used_pct']}% used ({mother.size(boot['avail_kb'])} free)"
        if boot["used_pct"] >= BOOT_WARN * 100:
            line += (f", at or above {BOOT_WARN:.0%}: two deployments of about 130 MiB fill it, "
                     "so the next update may not fit")
        out.append(line + ".")
    else:
        out.append("- /boot: not read this pass.")
    return out


def dumps(data):
    return json.dumps(data, indent=1) + "\n"
