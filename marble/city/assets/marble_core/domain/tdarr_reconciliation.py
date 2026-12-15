"""Pure validation of independently collected Tdarr batch attribution."""
from . import tdarr_backlog as rules

MAX_AGE_MS = 15 * 60 * 1000


def plan(state, batch, census, rows, stats, evidence, proof_ms, now_ms):
    """Return historical outcomes to record, or reject the entire proof.

    The collector verifies manager bindings, intervening history and job
    identity. The adapter rechecks the current Tdarr rows and NAS identities.
    Historical success never constitutes output acceptance.
    """
    if state.get("version") != 2 or not state.get("paused") or not batch or batch.get("closed"):
        raise ValueError("a paused version-2 state with an open batch is required")
    if not 0 <= now_ms - proof_ms <= MAX_AGE_MS:
        raise ValueError("attribution evidence is stale or in the future")
    if evidence.get("batch") != batch["n"] or evidence.get("submitted_ms") != batch["submitted_ms"]:
        raise ValueError("attribution identifies a different submission")
    paths = batch["files"]
    results = evidence.get("results")
    if not isinstance(results, dict) or len(set(paths)) != len(paths) or set(results) != set(paths):
        raise ValueError("attribution does not cover the exact batch")
    updates = {}
    for path in paths:
        r, row, stat = results[path], rows.get(path), stats.get(path)
        if not isinstance(r, dict) or not row or not stat or path not in census:
            raise ValueError("missing current evidence")
        if not all(r.get(k) is True for k in ("scan_matches", "manager_matches", "job_matches")) \
                or r.get("later_manager_events") != 0:
            raise ValueError("independent attribution is incomplete")
        s = r.get("stat") or {}
        if (s.get("bytes"), s.get("mtime_ns", -1) // 1_000_000_000, s.get("inode")) != tuple(stat):
            raise ValueError("NAS generation changed since attribution")
        try:
            scan_matches = int(row["statSync"]["mtimeMs"] / 1000) == stat[1] \
                and abs(float(row["file_size"]) * 1048576 - stat[0]) < 2
        except (KeyError, TypeError, ValueError, OverflowError):
            scan_matches = False
        decision, row_ms = row.get("TranscodeDecisionMaker"), rules.ms(row.get("lastTranscodeDate"))
        jobs = r.get("jobs")
        if not scan_matches or decision != r.get("row_decision") or row_ms != r.get("row_ms") \
                or row_ms < batch["submitted_ms"] or not isinstance(jobs, list) or len(jobs) != 1:
            raise ValueError("Tdarr generation or job changed")
        job = jobs[0]
        if not job.get("_id") or job.get("status") != decision \
                or not batch["submitted_ms"] <= job.get("start", -1) <= job.get("end", -1) <= proof_ms:
            raise ValueError("invalid job evidence")
        recorded = path in batch["outcomes"]
        if r.get("recorded") is not recorded:
            raise ValueError("batch outcomes changed since attribution")
        if recorded:
            if (batch["outcomes"][path], decision) not in (
                    ("ok", "Transcode success"), ("error", "Transcode error"),
                    ("plugin-error", "Transcode error")):
                raise ValueError("recorded outcome conflicts with the job")
            continue
        if decision != "Transcode success" or not r.get("changed_inode") \
                or stat[2] == census[path]["inode"]:
            raise ValueError("unrecorded outcome requires separate review")
        updates[path] = {"size": stat[0], "row_ms": row_ms, "job_id": job["_id"]}
    return updates
