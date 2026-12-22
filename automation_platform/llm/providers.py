"""Provider-independent LLM adapter interfaces for OpenRouter, Gemini, and OpenAI-compat APIs."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from automation_platform.config import LLMProviderSpec


class LLMProviderError(RuntimeError):
    """Categorized error raised by an LLM provider adapter."""

    def __init__(
        self,
        message: str,
        *,
        category: str,  # rate_limit | auth_error | server_error | insufficient_credits | context_limit | bad_response | timeout | not_configured
        status_code: Optional[int] = None,
        retry_after_seconds: Optional[float] = None,
    ):
        super().__init__(message)
        self.category = category
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


@dataclass
class LLMRequest:
    prompt: str
    system_prompt: str = ""
    models: list[str] = field(default_factory=list)
    expect_json: bool = True
    max_tokens: int = 1024
    temperature: float = 0.1


@dataclass
class LLMResponse:
    ok: bool
    provider: str = ""
    model: str = ""
    text: str = ""
    parsed_json: Optional[dict[str, Any]] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    error: Optional[str] = None
    attempts: list[dict[str, Any]] = field(default_factory=list)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def extract_json_object(text: str) -> Optional[dict[str, Any]]:
    """Parse a JSON object cleanly from raw text or fenced markdown."""
    if not text:
        return None
    cleaned = text.strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    match = _JSON_FENCE_RE.search(cleaned)
    if match:
        try:
            parsed = json.loads(match.group(1))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
    return None


def classify_http_error(resp: httpx.Response, provider_name: str) -> LLMProviderError:
    status = resp.status_code
    body_text = (resp.text or "")[:400]
    body_lower = body_text.lower()
    retry_after = _parse_retry_after(resp.headers.get("retry-after"))

    if status in (401, 403):
        return LLMProviderError(
            f"{provider_name} authentication/authorization error (HTTP {status})",
            category="auth_error",
            status_code=status,
        )
    if status == 402 or "insufficient credit" in body_lower or "insufficient balance" in body_lower or "quota exceeded" in body_lower and "billing" in body_lower:
        return LLMProviderError(
            f"{provider_name} insufficient credits (HTTP {status})",
            category="insufficient_credits",
            status_code=status,
        )
    if status == 429:
        return LLMProviderError(
            f"{provider_name} rate limited (HTTP 429)",
            category="rate_limit",
            status_code=status,
            retry_after_seconds=retry_after,
        )
    if status == 400 and any(
        hint in body_lower for hint in ("context length", "maximum context", "token limit", "too many tokens")
    ):
        return LLMProviderError(
            f"{provider_name} context limit exceeded (HTTP 400)",
            category="context_limit",
            status_code=status,
        )
    if status >= 500:
        return LLMProviderError(
            f"{provider_name} server error (HTTP {status})",
            category="server_error",
            status_code=status,
            retry_after_seconds=retry_after,
        )
    return LLMProviderError(
        f"{provider_name} HTTP {status}: {body_text[:180]}",
        category="bad_response",
        status_code=status,
    )


def _parse_retry_after(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    raw = raw.strip()
    try:
        return max(0.0, min(float(raw), 3600.0))
    except ValueError:
        return None


class BaseLLMAdapter:
    """Common base for HTTP-based LLM adapters."""

    def __init__(self, name: str, spec: LLMProviderSpec, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.name = name
        self.spec = spec
        self.transport = transport

    def get_api_key(self) -> str:
        return os.getenv(self.spec.api_key_env, "").strip()

    def get_base_url(self) -> str:
        if self.spec.base_url_env:
            override = os.getenv(self.spec.base_url_env, "").strip()
            if override:
                return override.rstrip("/")
        return self.spec.base_url.rstrip("/")

    def is_configured(self) -> bool:
        if self.spec.type == "openai_compat" and "localhost" in self.get_base_url():
            return True
        return bool(self.get_api_key())

    async def complete(self, request: LLMRequest) -> LLMResponse:
        raise NotImplementedError


class OpenRouterAdapter(BaseLLMAdapter):
    """OpenRouter adapter supporting ordered `models` fallback array & `openrouter/free`."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self.get_api_key()
        if not api_key:
            raise LLMProviderError(f"{self.name} API key env {self.spec.api_key_env} not configured", category="not_configured")

        models = list(request.models) or [m.id for m in self.spec.models]
        if not models:
            raise LLMProviderError(f"No models configured for {self.name}", category="not_configured")

        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.prompt})

        payload: dict[str, Any] = {
            "messages": messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        if len(models) > 1 and self.spec.supports_models_array_fallback:
            payload["model"] = models[0]
            payload["models"] = models
        else:
            payload["model"] = models[0]

        if request.expect_json:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": os.getenv("OPENROUTER_HTTP_REFERER", "http://localhost:8501"),
            "X-Title": os.getenv("OPENROUTER_APP_NAME", "AutoGenDocumentPlatform"),
        }
        url = f"{self.get_base_url()}/chat/completions"

        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.spec.timeout_seconds, transport=self.transport) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMProviderError(f"{self.name} timeout: {exc}", category="timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(f"{self.name} network error: {exc}", category="server_error") from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code >= 400:
            raise classify_http_error(resp, self.name)

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMProviderError(f"{self.name} returned empty choices", category="bad_response")
        text = ((choices[0].get("message") or {}).get("content") or "").strip()
        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        actual_model = str(data.get("model") or models[0])
        parsed = extract_json_object(text) if request.expect_json else None

        if request.expect_json and parsed is None:
            raise LLMProviderError(f"{self.name} did not return valid JSON", category="bad_response")

        return LLMResponse(
            ok=True,
            provider=self.name,
            model=actual_model,
            text=text,
            parsed_json=parsed,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )


class GeminiAdapter(BaseLLMAdapter):
    """Direct Google Gemini REST API adapter (generateContent)."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self.get_api_key()
        if not api_key:
            raise LLMProviderError(f"{self.name} API key env {self.spec.api_key_env} not configured", category="not_configured")

        models = list(request.models) or [m.id for m in self.spec.models]
        if not models:
            raise LLMProviderError(f"No models configured for {self.name}", category="not_configured")
        model_id = models[0]

        gen_cfg: dict[str, Any] = {
            "temperature": request.temperature,
            "maxOutputTokens": request.max_tokens,
        }
        if request.expect_json:
            gen_cfg["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": gen_cfg,
        }
        if request.system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": request.system_prompt}]}

        url = f"{self.get_base_url()}/models/{model_id}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }

        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.spec.timeout_seconds, transport=self.transport) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMProviderError(f"{self.name} timeout: {exc}", category="timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(f"{self.name} network error: {exc}", category="server_error") from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code >= 400:
            raise classify_http_error(resp, self.name)

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMProviderError(f"{self.name} returned no candidates", category="bad_response")
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text", "")) for p in parts).strip()
        usage = data.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        completion_tokens = int(usage.get("candidatesTokenCount") or 0)
        parsed = extract_json_object(text) if request.expect_json else None

        if request.expect_json and parsed is None:
            raise LLMProviderError(f"{self.name} did not return valid JSON", category="bad_response")

        return LLMResponse(
            ok=True,
            provider=self.name,
            model=model_id,
            text=text,
            parsed_json=parsed,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )


class OpenAICompatAdapter(BaseLLMAdapter):
    """Generic adapter for any OpenAI-compatible provider (Ollama, vLLM, LM Studio, etc.)."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        models = list(request.models) or [m.id for m in self.spec.models]
        if not models:
            raise LLMProviderError(f"No models configured for {self.name}", category="not_configured")

        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.prompt})

        payload: dict[str, Any] = {
            "model": models[0],
            "messages": messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        headers = {"Content-Type": "application/json"}
        api_key = self.get_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        url = f"{self.get_base_url()}/chat/completions"
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.spec.timeout_seconds, transport=self.transport) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMProviderError(f"{self.name} timeout: {exc}", category="timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(f"{self.name} network error: {exc}", category="server_error") from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code >= 400:
            raise classify_http_error(resp, self.name)

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMProviderError(f"{self.name} returned empty choices", category="bad_response")
        text = ((choices[0].get("message") or {}).get("content") or "").strip()
        usage = data.get("usage") or {}
        parsed = extract_json_object(text) if request.expect_json else None
        return LLMResponse(
            ok=True,
            provider=self.name,
            model=str(data.get("model") or models[0]),
            text=text,
            parsed_json=parsed,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=latency_ms,
        )


def create_adapter(
    name: str, spec: LLMProviderSpec, transport: Optional[httpx.AsyncBaseTransport] = None
) -> BaseLLMAdapter:
    if spec.type == "openrouter":
        return OpenRouterAdapter(name, spec, transport=transport)
    if spec.type == "gemini":
        return GeminiAdapter(name, spec, transport=transport)
    return OpenAICompatAdapter(name, spec, transport=transport)
