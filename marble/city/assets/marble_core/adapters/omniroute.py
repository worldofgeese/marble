from __future__ import annotations

from pathlib import Path
"""OmniRoute tiered inference adapter — uses Groq, Cohere, and Cloudflare within their caps."""
import json
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, Optional, Sequence
from marble_core.domain.models import (
    clamp_max_tokens,
    eligible_models_for_tier,
    escalation_chain,
    estimate_tokens,
    select_tier,
)
from marble_core.ports.inference import CompletionRequest, CompletionResponse
from marble_core.ports.secrets import SecretStorePort


class InferenceExhaustedError(RuntimeError):
    """Raised when every candidate across the tier escalation chain failed."""


def _default_http_post(url: str, headers: Dict[str, str], payload: Dict, timeout: int) -> Dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class OmniRouteInferenceAdapter:
    def __init__(
        self,
        *,
        secrets: SecretStorePort,
        candidate_models: Sequence[str],
        limits: Dict[str, Dict],
        base_url: str = "http://omniroute:20129/v1",
        secret_name: str = "factory_omniroute_api_key",
        timeout: int = 45,
        transport: Optional[Callable[[str, Dict[str, str], Dict, int], Dict]] = None,
    ):
        self._secrets = secrets
        self._models = list(candidate_models)
        self._limits = limits
        self._base_url = base_url.rstrip("/")
        self._secret_name = secret_name
        self._timeout = timeout
        self._post = transport or _default_http_post

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        prompt_tokens = estimate_tokens(request.system) + estimate_tokens(request.prompt)
        desired_out = request.max_output_tokens or 1024
        effective_tier = select_tier(prompt_tokens, desired_out, request.preferred_tier)
        escalated = effective_tier != request.preferred_tier

        api_key = self._secrets.get(self._secret_name, env_var="OMNIROUTE_API_KEY")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.prompt})

        errors = []
        tried_models = set()
        for tier in escalation_chain(effective_tier):
            candidates = eligible_models_for_tier(tier, self._models, self._limits)
            for model_id in candidates:
                if model_id in tried_models:
                    continue
                tried_models.add(model_id)
                gateway_model = model_id[len("omniroute/"):] if model_id.startswith("omniroute/") else model_id
                max_tokens = clamp_max_tokens(tier, request.max_output_tokens, model_id, self._limits)
                payload = {
                    "model": gateway_model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": request.temperature,
                }
                if request.json_mode:
                    payload["response_format"] = {"type": "json_object"}
                t0 = time.monotonic()
                try:
                    data = self._post(f"{self._base_url}/chat/completions", headers, payload, self._timeout)
                    choices = data.get("choices") or []
                    if not choices:
                        errors.append(f"{gateway_model}: empty choices")
                        continue
                    text = ((choices[0].get("message") or {}).get("content") or "").strip()
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    return CompletionResponse(
                        text=text,
                        tier_used=tier,
                        model_served=data.get("model") or gateway_model,
                        latency_ms=latency_ms,
                        escalated=escalated or (tier != effective_tier),
                    )
                except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, RuntimeError) as exc:
                    errors.append(f"{gateway_model}: {exc}")
                    continue

        raise InferenceExhaustedError("; ".join(errors) or "no eligible free models available")

    @classmethod
    def from_city_config(
        cls,
        city_dir: str | Path = "/srv/marble/city",
        *,
        secrets: SecretStorePort | None = None,
        base_url: str | None = None,
        timeout_s: float = 30.0,
    ) -> "OmniRouteInferenceAdapter | None":
        """Construct an adapter from Marble's opencode.json + model-rank.json."""
        from .secrets_fs import FsSecretStore
        cdir = Path(city_dir)
        oc_path = cdir / "opencode.json"
        rank_path = cdir / "assets" / "model-rank.json"
        if not oc_path.exists():
            return None
        try:
            oc = json.loads(oc_path.read_text())
            whitelist = (
                oc.get("provider", {}).get("omniroute", {}).get("whitelist") or []
            )
            models = [m for m in whitelist if m != "marble-free"]
            limits: dict[str, dict] = {}
            if rank_path.exists():
                rank = json.loads(rank_path.read_text())
                limits = (rank.get("limits") or {}).get("models") or {}
            store = secrets or FsSecretStore()
            if not store.get("factory_omniroute_api_key", env_var="OMNIROUTE_API_KEY"):
                return None
            resolved_url = (
                base_url
                or oc.get("provider", {}).get("omniroute", {}).get("options", {}).get("baseURL")
                or "http://omniroute:20129/v1"
            )
            return cls(
                secrets=store,
                candidate_models=models,
                limits=limits,
                base_url=resolved_url,
                timeout=timeout_s,
            )
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            return None
