"""InferencePort — tiered LLM completion contract."""
from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class CompletionRequest:
    prompt: str
    system: str = ""
    preferred_tier: str = "fast"
    max_output_tokens: Optional[int] = None
    temperature: float = 0.2
    json_mode: bool = False


@dataclass(frozen=True)
class CompletionResponse:
    text: str
    tier_used: str
    model_served: str
    latency_ms: int
    escalated: bool = False


class InferencePort(Protocol):
    def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Execute a completion within the narrowest safe free-model tier."""
        ...
