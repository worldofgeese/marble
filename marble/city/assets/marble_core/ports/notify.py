"""Outbound port for telling Tao something (ADR-0011, ADR-0014).

A Notice is one message to the owner. Sending never raises: a notice that
cannot go out now is kept and sent later, so the loudest alarms (an undo
that failed, a change that landed half) are the last ones to be lost.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

Receipt = Literal["sent", "queued", "dry-run", "recorded"]


@dataclass(frozen=True)
class Notice:
    subject: str  # without the "Marble: " or "[silent] " prefix
    body: str
    loud: bool = True
    dedup: str = ""  # same key, same message: a resend after a queue is harmless

    # Default to owner delivery. Only positively identified routine events stay local.
    kind: str = "exception"

    def wire_subject(self) -> str:
        return ("" if self.loud else "[silent] ") + f"Marble: {self.subject}"


class Notifier(Protocol):
    def send(self, notice: Notice) -> Receipt:
        """Send the notice now, or keep it for the next flush. Never raises."""
        ...

    def flush(self) -> tuple[int, int]:
        """Resend kept notices. Returns (sent, still kept)."""
        ...
