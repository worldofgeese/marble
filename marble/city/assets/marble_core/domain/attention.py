"""Routing is decided from producer evidence, not free-form message text."""
from __future__ import annotations


ROUTINE = frozenset({"pass-report", "pass-status", "self-request", "model", "quota",
                     "capability-digest", "tdarr-summary", "tdarr-recovery", "tdarr-delay",
                     "tdarr-review", "tdarr-baseline", "factory-result"})
# Failures of these planning steps do not establish an outage. The host alert,
# watchdog, suspension and data integrity routes remain independent.
INTERNAL = frozenset({"prepare", "apply", "classify", "plan", "survey", "freshness",
                      "context", "factory-build", "factory-upgrade", "pick-model", "request", "count"})


def routine(kind: str) -> bool:
    return kind in ROUTINE


# The policy plugin holds these inputs for review before producing output.
# Match the entire producer code, never words in a filename or rendered mail.
METADATA_REVIEW = ("Reviewed media policy: Tdarr_Plugin_local_Policy_Production v1.0.0: "
                   "[DP2:CONTENT:METADATA_AMBIGUOUS] review required")


def tdarr_errors(kind: str, increase: int, rows: list[dict], guarded: bool) -> str:
    if (guarded and kind == "transcode" and increase == len(rows) > 0
            and all(r.get("transcodeErrorReason") == METADATA_REVIEW
                    and not r.get("healthCheckErrorReason") and not r.get("errorMessage") for r in rows)):
        return "tdarr-review"
    return "exception"


# An unsafe acceptance setting or an unapproved write path cannot wait for
# a second quarter-hour sample. A repeated observation is still one episode.
TDARR_URGENT = frozenset({"acceptance-setting", "stage-limit", "runtime-policy_approved",
                          "runtime-hashes_match", "runtime-route-held", "runtime-budget"})


def tdarr_episode(fid: str, age_seconds: float) -> str:
    # Queue and progress observations are best effort, not a permanent mute.
    if 0 <= age_seconds < 24 * 3600 and (fid == "queue-stalled" or fid.startswith("worker-stuck-")):
        return "tdarr-delay"
    return "exception"


def pass_exception(root: dict, steps: list[dict], broken: set[str]) -> str:
    """Keep explicit risks and unclassified failures visible, even in quiet passes.

    Broken undo and partial deployment have dedicated notices. Don't multiply
    them with a generic failed-pass page. Never infer safety from a pass title.
    """
    metadata = [s.get('metadata') or {} for s in steps]
    for m in [root, *metadata]:
        for key in ('data_integrity', 'owner_only', 'monitoring_lost', 'incident', 'broke'):
            if m.get('marble.' + key) not in (None, '', False, 'no', 'false', '0'):
                return key
    reverted = {m.get('marble.change') for m in metadata
                if m.get('marble.step') == 'undo' and m.get('gc.outcome') == 'pass'
                and m.get('marble.change') and m.get('marble.undo') == 'undone'}
    for m in metadata:
        step, cid = m.get('marble.step'), m.get('marble.change')
        if cid in broken and step in ('settle', 'undo', 'deploy'):
            continue
        # Gas City's plan fanout inherits its child failure. Only fold this
        # specific wrapper. Other failed steps and explicit risks still page.
        if (broken and not step and m.get('gc.kind') == 'fanout'
                and str(m.get('gc.step_id', '')).endswith('.plan-fanout')):
            continue
        if 'undo-failed' in (m.get('marble.result'), m.get('marble.undo')):
            return 'undo-failed'
        if m.get('gc.outcome') != 'fail' or step in INTERNAL:
            continue
        if step == 'settle' and cid in reverted:
            continue
        return step or 'unclassified failure'
    return ''
