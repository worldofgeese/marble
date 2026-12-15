"""Persistent retry timing for read-only Tdarr observations."""
import hashlib

DELAYS_SECONDS = (120, 600, 1800)


def due(record, now_seconds):
    return not record or now_seconds >= record["eligible_at"]


def failed(record, now_seconds, incident):
    """Return a new record. After three retries, keep probing every 30 minutes."""
    attempt = int((record or {}).get("attempt", 0)) + 1
    delay = DELAYS_SECONDS[min(attempt - 1, len(DELAYS_SECONDS) - 1)]
    seed = hashlib.sha256(f"{incident}:{attempt}".encode()).digest()
    # Stable 90-110% jitter survives process restarts.
    jitter = .9 + int.from_bytes(seed[:4], "big") / (2**32 - 1) * .2
    return {"attempt": attempt, "eligible_at": now_seconds + round(delay * jitter),
            "incident": incident, "first_at": (record or {}).get("first_at", now_seconds)}


def exhausted(record):
    return bool(record and record.get("attempt", 0) > len(DELAYS_SECONDS))
