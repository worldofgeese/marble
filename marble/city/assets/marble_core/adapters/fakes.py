"""In-memory test doubles for marble_core.ports (fast, deterministic unit tests)."""
from typing import Dict, List, Optional, Tuple
from marble_core.ports.domains import MessageReceipt
from marble_core.ports.inference import CompletionRequest, CompletionResponse
from marble_core.ports.notify import Notice
from marble_core.ports.shell import CommandResult


class FakeSecretStore:
    def __init__(self, values: Optional[Dict[str, str]] = None):
        self._values = dict(values or {})

    def get(self, name: str, *, env_var: str = "") -> str:
        return self._values.get(name, self._values.get(env_var, ""))


class FakeRemotePeer:
    def __init__(self, responses: Optional[Dict[Tuple[str, str], CommandResult]] = None, default: Optional[CommandResult] = None):
        self._responses = dict(responses or {})
        self._default = default or CommandResult(rc=0, stdout="", stderr="")
        self.calls: List[Tuple[str, str]] = []

    def run(self, target: str, command: str, *, timeout: int = 30, user: Optional[str] = None, port: Optional[int] = None) -> CommandResult:
        self.calls.append((target, command))
        return self._responses.get((target, command), self._default)


class FakeInference:
    def __init__(self, reply: str = "ok", model_served: str = "groq/openai/gpt-oss-120b"):
        self._reply = reply
        self._model = model_served
        self.requests: List[CompletionRequest] = []

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        return CompletionResponse(
            text=self._reply,
            tier_used=request.preferred_tier,
            model_served=self._model,
            latency_ms=12,
            escalated=False,
        )


class FakeNotification:
    def __init__(self):
        self.sent: List[Tuple[str, str]] = []

    def send(self, text: str, *, parse_mode: str = "HTML") -> MessageReceipt:
        self.sent.append((text, parse_mode))
        return MessageReceipt(ok=True, message_id=str(len(self.sent)))


class FakeTelegramGateway:
    """In-memory TelegramGateway fake for unit tests."""

    def __init__(self, responses=None, error=None):
        self.responses = dict(responses or {})
        self.error = error
        self.calls = []
        self.photos = []

    def call(self, method, payload=None):
        self.calls.append((method, payload))
        if self.error is not None:
            raise self.error
        return self.responses.get(method, {"ok": True, "result": []})

    def send_photo(self, chat_id, photo_path, caption="", silent=False):
        self.photos.append((chat_id, str(photo_path), caption, silent))
        if self.error is not None:
            raise self.error
        return True


class FakeNotifier:
    """Records notices; send() never fails unless told to queue."""
    def __init__(self, *, queue: bool = False):
        self.sent: List[Notice] = []
        self._queue = queue

    def send(self, notice: Notice) -> str:
        self.sent.append(notice)
        return "queued" if self._queue else "sent"

    def flush(self) -> Tuple[int, int]:
        return 0, 0
