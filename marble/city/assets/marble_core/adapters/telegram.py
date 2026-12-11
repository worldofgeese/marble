"""Stdlib HTTP adapter implementing TelegramGateway with transient retry."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from marble_core.ports.telegram import TelegramTransientError


# Bot API methods that change nothing, so a retry cannot send anything twice.
READ_METHODS = frozenset({"getUpdates", "getFile", "getMe"})


class TelegramHttpAdapter:
    """Telegram Bot API adapter with bounded retry on transient socket/TLS resets."""

    def __init__(
        self,
        token: str,
        *,
        timeout_fn: Callable[[], float] = lambda: 15.0,
        max_attempts: int = 2,
        retry_delay_s: float = 1.0,
        opener: Callable[..., Any] = urllib.request.urlopen,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = token
        self._timeout_fn = timeout_fn
        self._max_attempts = max(1, int(max_attempts))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._opener = opener
        self._sleep = sleep_fn

    def call(self, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        last_err: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            req = urllib.request.Request(url, data=data, headers=headers)
            try:
                with self._opener(req, timeout=self._timeout_fn()) as res:
                    return json.loads(res.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                # A 5xx or a 429 is Telegram's own trouble and passes: a 502 on
                # 2026-12-11 failed the telegram-inbox order (bead
                # home-manager-832c.17). Any other HTTP error is this request's
                # fault (a bad token, a bad payload) and stays loud. Only a read
                # is sent again: a 502 can come after Telegram took a message.
                if exc.code < 500 and exc.code != 429:
                    raise
                exc.close()
                last_err = exc
                if method not in READ_METHODS:
                    break
            except (urllib.error.URLError, ConnectionResetError, TimeoutError, OSError) as exc:
                last_err = exc
            if attempt < self._max_attempts and self._retry_delay_s > 0:
                self._sleep(self._retry_delay_s)
        raise TelegramTransientError(
            f"Telegram {method} failed after {self._max_attempts} attempt(s): {last_err}"
        ) from last_err

    def send_photo(
        self,
        chat_id: str,
        photo_path: str,
        caption: str = "",
        silent: bool = False,
    ) -> bool:
        boundary = "----MarblePhotoBoundary7f9a2c"
        crlf = "\r\n"
        parts: list[bytes] = []
        fields = {"chat_id": chat_id, "disable_notification": "true" if silent else "false"}
        if caption:
            fields["caption"] = caption[:1024]
        for k, v in fields.items():
            parts.append(
                f'--{boundary}{crlf}Content-Disposition: form-data; name="{k}"{crlf}{crlf}{v}{crlf}'.encode("utf-8")
            )
        p = Path(photo_path)
        ctype = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
        parts.append(
            f'--{boundary}{crlf}Content-Disposition: form-data; name="photo"; filename="{p.name}"{crlf}'
            f"Content-Type: {ctype}{crlf}{crlf}".encode("utf-8")
            + p.read_bytes()
            + crlf.encode("utf-8")
        )
        parts.append(f"--{boundary}--{crlf}".encode("utf-8"))
        body = b"".join(parts)
        url = f"https://api.telegram.org/bot{self._token}/sendPhoto"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with self._opener(req, timeout=self._timeout_fn()) as res:
                return json.loads(res.read().decode("utf-8")).get("ok") is True
        except (urllib.error.URLError, ConnectionResetError, TimeoutError, OSError) as exc:
            raise TelegramTransientError(f"Telegram sendPhoto failed: {exc}") from exc
