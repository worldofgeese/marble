"""Shared text helpers for Marble city scripts (home-manager-832c.11.22)."""


def clip(text, limit=200, tail=False):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return f"…{text[-(limit - 1):]}" if tail else f"{text[:limit - 1]}…"
