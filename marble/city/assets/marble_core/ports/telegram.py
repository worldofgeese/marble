"""Outbound port for Telegram Bot API calls (ADR-0011)."""
from __future__ import annotations

from typing import Any, Protocol


class TelegramTransientError(RuntimeError):
    """Raised when a Telegram API call fails due to a transient network/TLS reset."""


class TelegramGateway(Protocol):
    def call(self, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a Telegram Bot API JSON method."""
        ...

    def send_photo(
        self,
        chat_id: str,
        photo_path: str,
        caption: str = "",
        silent: bool = False,
    ) -> bool:
        """Upload a local image file to Telegram via sendPhoto."""
        ...
