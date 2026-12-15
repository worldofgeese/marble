"""Validate a legacy cursor against a closed batch and its retained attribution."""
from . import tdarr_backlog as rules


def plan(state, errors, receipt, receipt_hash, rows, stats, clip_reason):
    """Return boundary dispositions, or refuse the entire migration."""
    cursor = state.get("errors_seen_ms")
    if state.get("version") != 2 or not state.get("paused") or cursor is None \
            or "errors_seen_ids" in state or state.get("error_dispositions"):
        raise ValueError("a paused legacy cursor without tie evidence is required")
    if rules.open_batch(state) or not errors:
        raise ValueError("closed batch and complete nonempty error history required")
    batches = [b for b in state["batches"]
               if (b.get("reconciliation") or {}).get("sha256") == receipt_hash]
    if len(batches) != 1:
        raise ValueError("attribution does not identify one closed batch")
    batch = batches[0]
    if not batch.get("closed") or receipt.get("batch") != batch["n"] \
            or receipt.get("submitted_ms") != batch["submitted_ms"] \
            or set(receipt.get("results", {})) != set(batch["files"]) \
            or set(batch["outcomes"]) != set(batch["files"]):
        raise ValueError("closed batch attribution is incomplete")
    dispositions = {}
    for error in errors:
        ident = error.get("_id")
        # A migration may only certify the exact boundary. Older or newer
        # rows require their own history review before moving any cursor.
        if not isinstance(ident, str) or ident in dispositions \
                or rules.ms(error.get("lastTranscodeDate")) != cursor:
            raise ValueError("duplicate or unexamined error history")
        matches = [p for p in batch["files"] if rules.tdarr_id(p) == ident]
        if len(matches) != 1 or error.get("file") != ident:
            raise ValueError("error is not attributed to the closed batch")
        path = matches[0]
        record, proof = state["files"].get(path), receipt["results"][path]
        row, actual = rows.get(path), stats.get(path)
        if not record or record.get("batch") != batch["n"] \
                or record.get("status") != "error" or batch["outcomes"][path] != "error" \
                or record.get("row_ms") != cursor or not row or not actual \
                or row.get("_id") != ident or row.get("file") != ident \
                or row.get("TranscodeDecisionMaker") != "Transcode error" \
                or rules.ms(row.get("lastTranscodeDate")) != cursor:
            raise ValueError("recorded failure or current row differs")
        reason = error.get("transcodeErrorReason")
        if not isinstance(reason, str) or not reason \
                or row.get("transcodeErrorReason") != reason \
                or record.get("reason") != clip_reason(reason):
            raise ValueError("failure reason differs")
        saved = proof.get("stat") or {}
        jobs = proof.get("jobs")
        if not all(proof.get(k) is True for k in
                   ("recorded", "scan_matches", "manager_matches", "job_matches")) \
                or proof.get("later_manager_events") != 0 \
                or proof.get("row_ms") != cursor or proof.get("row_decision") != "Transcode error" \
                or (saved.get("bytes"), saved.get("mtime_ns", -1) // 1_000_000_000,
                    saved.get("inode")) != tuple(actual) \
                or not isinstance(jobs, list) or len(jobs) != 1:
            raise ValueError("failure attribution or source generation differs")
        job = jobs[0]
        if not job.get("_id") or job.get("status") != "Transcode error" \
                or not batch["submitted_ms"] <= job.get("start", -1) <= cursor <= job.get("end", -1):
            raise ValueError("failure job attribution differs")
        try:
            scan_ok = int(row["statSync"]["mtimeMs"] / 1000) == actual[1] \
                and abs(float(row["file_size"]) * 1048576 - actual[0]) < 2
        except (KeyError, TypeError, ValueError, OverflowError):
            scan_ok = False
        if not scan_ok:
            raise ValueError("Tdarr scan differs from the protected source")
        dispositions[ident] = {"row_ms": cursor, "category": "historical",
                               "code": "RECORDED_BATCH_ERROR", "batch": batch["n"],
                               "job_id": job["_id"], "attribution_sha256": receipt_hash}
    return dispositions
