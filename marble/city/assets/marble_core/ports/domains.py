"""Domain, registrar, search, and notification port contracts."""
from dataclasses import dataclass
from typing import Any, Dict, List, Protocol


class RegistrarPort(Protocol):
    def call(self, endpoint: str, payload: Dict[str, Any], *, dry_run: bool = True, owner_confirmed: bool = False, estimated_usd: float = 0.0) -> Dict[str, Any]:
        ...


class SearchPort(Protocol):
    def search(self, query: str, *, limit: int = 10) -> List[Dict[str, Any]]:
        ...


@dataclass(frozen=True)
class MessageReceipt:
    ok: bool
    message_id: str = ""
    error: str = ""


class NotificationPort(Protocol):
    def send(self, text: str, *, parse_mode: str = "HTML") -> MessageReceipt:
        ...
