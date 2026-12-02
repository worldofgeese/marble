"""Turn liftable Report gaps into deduplicated `marble-self` beads (ADR-0006, ADR-0007).

When a pass's Report would otherwise merely complain about a limit Marble can
lift herself — unsurveyed mother containers, unreadable mother journals,
refused shim commands, ranked free models not admitted by `providers.json`,
holds with no recorded reason, or uncompared city limits — this module files a
`marble-self` bead so the `marble-request` order picks it up and Marble expands
her own reach or configuration.

Deduplication is by `[gap:<key>]` marker in open/in_progress `marble-self`
beads: an already-open bead is never duplicated, while a gap that persists
after a bead is closed is filed again on the next pass.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (str(_HERE), str(_HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import limits  # noqa: E402
import model_rank  # noqa: E402

SELF_LABEL = "marble-self"
GAP_RE = re.compile(r"\[gap:([a-z0-9._-]+)\]")


def _read_json(path):
    p = Path(path)
    if not p.is_file():
        return None
    try:
        with p.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _latest_ranking(pass_dir, state=None):
    doc = _read_json(Path(pass_dir) / "models" / "ranking.json")
    if doc is not None:
        return doc
    state = Path(state or model_rank.STATE)
    return _read_json(state / "model-ranking.json")


def detect_gaps(pass_dir, city=None, state=None):
    """Return a list of (key, title, detail) tuples for liftable gaps in pass_dir."""
    pass_dir = Path(pass_dir)
    gaps = []

    # 1. mother survey gaps (containers, journal, refused commands)
    mother_data = _read_json(pass_dir / "survey" / "mother.json")
    if mother_data and mother_data.get("reached"):
        containers = mother_data.get("containers")
        if not isinstance(containers, list):
            gaps.append((
                "mother-containers",
                "Expand mother survey to inspect Docker containers and compose files",
                f"survey/mother.json reported containers as {containers!r}. "
                "Under ADR-0007 Marble has full shell, sudo and docker access on mother "
                "via `ssh mother`. Inspect docker and compose files on mother and update "
                "marble/city/assets/steps/mother.py (and marble/city/assets/host-shell.sh "
                "if needed) so containers and compose projects are surveyed.",
            ))
        journal = mother_data.get("journal") or {}
        unreadable = sorted(u for u, s in journal.items() if s == "unreadable")
        if unreadable:
            gaps.append((
                "mother-journal",
                "Restore mother journal access in survey step",
                f"survey/mother.json reported unreadable journals for: {', '.join(unreadable)}. "
                "Under ADR-0007 Marble has passwordless sudo on mother. Inspect journald on "
                "mother via `ssh mother` and update marble/city/assets/steps/mother.py or "
                "marble/city/assets/host-shell.sh so unit journals are readable.",
            ))
        refused = mother_data.get("refused") or 0
        if isinstance(refused, int) and refused > 0:
            gaps.append((
                "mother-refused",
                "Remove command refusal on mother login shim",
                f"survey/mother.json recorded {refused} refused command(s). "
                "ADR-0007 requires marble-host-shell.sh to log and run commands unchanged "
                "without filtering. Check ~taohansen/.local/bin/marble-host-shell.sh on mother.",
            ))

    # 2. Ranked free models not admitted by providers.json
    ranking = _latest_ranking(pass_dir, state=state)
    if ranking:
        outside = [
            entry["ref"]
            for entry in (ranking.get("not_admitted") or [])
            if isinstance(entry, dict)
            and entry.get("status") != "unranked"
            and isinstance(entry.get("ref"), str)
        ]
        if outside:
            shown = ", ".join(outside[:6])
            more = f" (+{len(outside) - 6} more)" if len(outside) > 6 else ""
            gaps.append((
                "unadmitted-models",
                "Probe and admit ranked free models missing from providers.json",
                f"{len(outside)} ranked model(s) are not admitted by "
                f"marble/city/assets/providers.json: {shown}{more}. "
                "Probe each free model through OmniRoute; add working free models to "
                "providers.json or record measured limits in marble/city/assets/model-rank.json.",
            ))

    # 3. Holds with no recorded reason
    fresh = _read_json(pass_dir / "freshness" / "freshness.json")
    if fresh:
        held = [h for h in (fresh.get("holds") or []) if isinstance(h, dict)]
        no_reason = sorted(
            str(h.get("unit") or h.get("image") or h.get("name") or "unknown")
            for h in held
            if not str(h.get("reason") or "").strip()
        )
        if no_reason:
            gaps.append((
                "undocumented-holds",
                "Record reason or lift undocumented holds",
                f"freshness/freshness.json lists hold(s) with no reason recorded: "
                f"{', '.join(no_reason)}. Investigate each hold, add a reason, lift "
                "condition and issue URL, or lift the hold if it is no longer needed.",
            ))

    # 4. Uncompared city limits (no declared default in limits.py)
    recorded = _read_json(pass_dir / "limits.json")
    values = None
    if recorded is not None and "error" not in recorded:
        values = recorded
    elif city is not None:
        try:
            values = limits.snapshot(city)
        except (OSError, ValueError, AttributeError, TypeError):
            values = None
    if values:
        _, uncompared = limits.widened(values)
        if uncompared:
            gaps.append((
                "uncompared-limits",
                "Declare defaults for uncompared city limits in limits.py",
                f"limits.py could not compare: {limits.describe(uncompared)} "
                f"({len(uncompared)} knob(s): {', '.join(uncompared[:6])}"
                + (f", +{len(uncompared) - 6} more" if len(uncompared) > 6 else "")
                + "). Record their declared defaults in marble/city/assets/steps/limits.py "
                "so the Report can track widenings instead of skipping them.",
            ))

    return gaps


def _default_bd_json(*args):
    proc = subprocess.run(["bd", *args, "--json"], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-200:] or f"bd exited {proc.returncode}")
    return json.loads(proc.stdout)


def _open_gap_keys(lister):
    beads = lister("list", "--status", "open,in_progress", "--label", SELF_LABEL, "--limit", "0")
    keys = set()
    for bead in beads or ():
        if not isinstance(bead, dict):
            continue
        desc = bead.get("description") or ""
        for match in GAP_RE.finditer(desc):
            keys.add(match.group(1))
    return keys


def file_gaps(pass_id, pass_dir, city=None, state=None, lister=None, creator=None):
    """File deduplicated `marble-self` beads for liftable gaps found in pass_dir.

    Returns the list of newly created bead ids. Never raises on bd errors so the
    Report step always finishes.
    """
    gaps = detect_gaps(pass_dir, city=city, state=state)
    if not gaps:
        return []
    lister = lister or _default_bd_json
    creator = creator or _default_bd_json
    try:
        already_open = _open_gap_keys(lister)
    except (subprocess.SubprocessError, OSError, ValueError, RuntimeError) as e:
        print(f"self_expand: could not list open {SELF_LABEL} beads: {e}", file=sys.stderr)
        return []

    created = []
    for key, title, detail in gaps:
        if key in already_open:
            continue
        body = (
            f"Pass: {pass_id}\n"
            f"[gap:{key}]\n\n"
            f"{detail}\n\n"
            "Filed automatically by report.py under ADR-0006 and ADR-0007 so Marble "
            "expands past this limit instead of only reporting it."
        )
        try:
            res = creator(
                "create", title,
                "--label", SELF_LABEL,
                "--type", "task",
                "--priority", "2",
                "--description", body,
            )
            bead_id = res.get("id") if isinstance(res, dict) else None
            if bead_id:
                created.append(bead_id)
                already_open.add(key)
        except (subprocess.SubprocessError, OSError, ValueError, RuntimeError) as e:
            print(f"self_expand: could not file {key}: {e}", file=sys.stderr)
    return created
