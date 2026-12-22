"""Provider-independent LLM router with fallback, cooldowns, budgets, and privacy gating."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from automation_platform.config import (
    AppSettings,
    JobConfig,
    LLMProviderSpec,
    LLMProvidersCatalog,
    load_llm_providers_catalog,
)
from automation_platform.db.repository import PlatformRepository
from automation_platform.llm.providers import (
    BaseLLMAdapter,
    LLMProviderError,
    LLMRequest,
    LLMResponse,
    create_adapter,
)

logger = logging.getLogger("automation_platform.llm.router")


def _estimate_cost_usd(spec: LLMProviderSpec, model_id: str, prompt_tokens: int, completion_tokens: int) -> float:
    for model in spec.models:
        if model.id == model_id:
            return (
                (prompt_tokens / 1_000_000.0) * model.input_cost_per_1m
                + (completion_tokens / 1_000_000.0) * model.output_cost_per_1m
            )
    return 0.0


def _is_in_cooldown(health: Optional[dict[str, Any]]) -> bool:
    if not health or not health.get("cooldown_until"):
        return False
    try:
        until = datetime.fromisoformat(health["cooldown_until"])
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return until > datetime.now(timezone.utc)
    except ValueError:
        return False


class LLMRouter:
    """Routes LLM requests across configured providers with safe automatic fallback."""

    def __init__(
        self,
        repo: PlatformRepository,
        settings: AppSettings,
        catalog: Optional[LLMProvidersCatalog] = None,
        transports: Optional[dict[str, httpx.AsyncBaseTransport]] = None,
    ):
        self.repo = repo
        self.settings = settings
        self.catalog = catalog or load_llm_providers_catalog(settings.providers_config_path)
        self.adapters: dict[str, BaseLLMAdapter] = {}
        for name, spec in self.catalog.providers.items():
            transport = transports.get(name) if transports else None
            self.adapters[name] = create_adapter(name, spec, transport=transport)

    def _ordered_providers(self, job_config: Optional[JobConfig]) -> list[str]:
        order: list[str] = []
        if job_config and job_config.llm.primary_provider:
            order.append(job_config.llm.primary_provider)
        else:
            order.append(self.catalog.default_primary_provider)
        if job_config and job_config.llm.fallback_providers:
            order.extend(job_config.llm.fallback_providers)
        order.extend(self.catalog.fallback_order)
        order.extend(self.catalog.providers.keys())
        seen: set[str] = set()
        result: list[str] = []
        for name in order:
            if name in self.catalog.providers and name not in seen:
                seen.add(name)
                result.append(name)
        return result

    def _eligible_models(
        self,
        provider_name: str,
        spec: LLMProviderSpec,
        job_config: Optional[JobConfig],
    ) -> list[str]:
        free_only = spec.free_only or (job_config.llm.free_only if job_config else True)
        require_struct = job_config.llm.require_structured_output if job_config else True
        sensitive = job_config.pdf_analysis.document_is_sensitive if job_config else False
        allow_free_sensitive = (
            (job_config.pdf_analysis.allow_free_tier_for_sensitive if job_config else False)
            or self.settings.allow_free_tier_for_sensitive
        )

        # Build lookup for configured capabilities
        spec_by_id = {m.id: m for m in spec.models}
        preferred = (job_config.llm.preferred_models.get(provider_name) if job_config else None) or []
        candidate_ids = preferred if preferred else [m.id for m in spec.models]

        eligible: list[str] = []
        for model_id in candidate_ids:
            model_meta = spec_by_id.get(model_id)
            is_free = model_meta.free_tier if model_meta else model_id.endswith(":free") or model_id == "openrouter/free"
            if free_only and not is_free:
                continue
            if sensitive and is_free and not allow_free_sensitive:
                continue
            if require_struct and model_meta and not model_meta.supports_structured_output:
                continue
            eligible.append(model_id)
        return eligible

    async def complete_json(
        self,
        *,
        prompt: str,
        system_prompt: str = "",
        job_config: Optional[JobConfig] = None,
        job_id: Optional[str] = None,
        execution_id: Optional[str] = None,
        max_tokens: int = 1024,
        ignore_external_gate: bool = False,
    ) -> LLMResponse:
        """Execute a structured JSON completion with budget, privacy, retry, and fallback guards."""
        if not ignore_external_gate and not self.settings.allow_external_llm:
            return LLMResponse(
                ok=False,
                error="External LLM calls disabled (set ALLOW_EXTERNAL_LLM=true to enable).",
            )

        # Enforce per-job call & cost budgets
        if job_id and job_config:
            usage = self.repo.get_llm_usage_summary(job_id)
            if usage["calls"] >= job_config.pdf_analysis.max_llm_calls_per_job:
                return LLMResponse(
                    ok=False,
                    error=f"Job LLM call budget exhausted ({usage['calls']}/{job_config.pdf_analysis.max_llm_calls_per_job})",
                )
            if usage["cost_usd"] >= job_config.pdf_analysis.max_llm_cost_usd_per_job:
                return LLMResponse(
                    ok=False,
                    error=f"Job LLM cost budget exhausted (${usage['cost_usd']:.4f})",
                )

        attempts: list[dict[str, Any]] = []
        current_prompt = prompt

        for provider_name in self._ordered_providers(job_config):
            spec = self.catalog.providers[provider_name]
            adapter = self.adapters[provider_name]

            if not spec.enabled:
                attempts.append({"provider": provider_name, "skipped": "disabled"})
                continue
            if not adapter.is_configured():
                attempts.append({"provider": provider_name, "skipped": "not_configured"})
                continue
            health = self.repo.get_provider_health(provider_name)
            if _is_in_cooldown(health):
                attempts.append({"provider": provider_name, "skipped": "cooldown"})
                continue

            models = self._eligible_models(provider_name, spec, job_config)
            if not models:
                attempts.append({"provider": provider_name, "skipped": "no_eligible_models"})
                continue

            req = LLMRequest(
                prompt=current_prompt,
                system_prompt=system_prompt,
                models=models,
                expect_json=True,
                max_tokens=max_tokens,
            )

            # Retry loop for transient 5xx / timeout / context-limit
            context_reduced = False
            for retry_idx in range(spec.max_retries + 1):
                try:
                    resp = await adapter.complete(req)
                    resp.cost_usd = _estimate_cost_usd(
                        spec, resp.model, resp.prompt_tokens, resp.completion_tokens
                    )
                    resp.attempts = attempts
                    self.repo.set_provider_health(provider_name, healthy=True, consecutive_failures=0)
                    self.repo.record_llm_usage(
                        provider=provider_name,
                        model=resp.model,
                        prompt_tokens=resp.prompt_tokens,
                        completion_tokens=resp.completion_tokens,
                        cost_usd=resp.cost_usd,
                        status="ok",
                        latency_ms=resp.latency_ms,
                        job_id=job_id,
                        execution_id=execution_id,
                    )
                    return resp
                except LLMProviderError as exc:
                    attempts.append(
                        {
                            "provider": provider_name,
                            "attempt": retry_idx + 1,
                            "category": exc.category,
                            "status_code": exc.status_code,
                            "error": str(exc),
                        }
                    )
                    self.repo.record_llm_usage(
                        provider=provider_name,
                        model=models[0],
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        status="error",
                        error_code=exc.category,
                        job_id=job_id,
                        execution_id=execution_id,
                    )

                    prev_failures = int(health["consecutive_failures"]) if health else 0
                    if exc.category == "auth_error":
                        self.repo.set_provider_health(
                            provider_name,
                            healthy=False,
                            consecutive_failures=prev_failures + 1,
                            cooldown_seconds=max(spec.cooldown_seconds, 300.0),
                            last_error=str(exc),
                        )
                        break  # Configuration error: skip immediately to next provider
                    if exc.category == "rate_limit":
                        cooldown = exc.retry_after_seconds if exc.retry_after_seconds is not None else spec.cooldown_seconds
                        self.repo.set_provider_health(
                            provider_name,
                            healthy=False,
                            consecutive_failures=prev_failures + 1,
                            cooldown_seconds=cooldown,
                            last_error=str(exc),
                        )
                        break  # Respect Retry-After via cooldown and fail over to next provider
                    if exc.category == "insufficient_credits":
                        self.repo.set_provider_health(
                            provider_name,
                            healthy=False,
                            consecutive_failures=prev_failures + 1,
                            cooldown_seconds=max(spec.cooldown_seconds, 600.0),
                            last_error=str(exc),
                        )
                        break  # Switch to another authorized provider
                    if exc.category == "context_limit" and not context_reduced:
                        context_reduced = True
                        current_prompt = current_prompt[: max(500, len(current_prompt) // 2)]
                        req.prompt = current_prompt
                        continue
                    if exc.category in ("server_error", "timeout") and retry_idx < spec.max_retries:
                        await asyncio.sleep(min(0.25 * (2**retry_idx), 4.0))
                        continue

                    self.repo.set_provider_health(
                        provider_name,
                        healthy=False,
                        consecutive_failures=prev_failures + 1,
                        cooldown_seconds=spec.cooldown_seconds,
                        last_error=str(exc),
                    )
                    break

        return LLMResponse(
            ok=False,
            error="All configured LLM providers are unavailable or skipped (recoverable failure).",
            attempts=attempts,
        )

    async def test_provider(self, provider_name: str) -> dict[str, Any]:
        """Run a lightweight connectivity check without sending real charges unless enabled."""
        if provider_name not in self.catalog.providers:
            return {"ok": False, "error": f"Unknown provider: {provider_name}"}
        spec = self.catalog.providers[provider_name]
        adapter = self.adapters[provider_name]
        if not adapter.is_configured():
            return {"ok": False, "error": f"API key env var {spec.api_key_env} is not set"}
        if not self.settings.allow_external_llm:
            return {
                "ok": False,
                "error": "ALLOW_EXTERNAL_LLM is false; live test skipped (credentials are configured).",
                "configured": True,
            }
        try:
            resp = await adapter.complete(
                LLMRequest(
                    prompt='Respond with JSON: {"status": "ok"}',
                    system_prompt="Return only valid JSON.",
                    models=[m.id for m in spec.models[:1]],
                    expect_json=True,
                    max_tokens=32,
                )
            )
            return {"ok": resp.ok, "provider": provider_name, "model": resp.model, "latency_ms": resp.latency_ms}
        except LLMProviderError as exc:
            return {"ok": False, "provider": provider_name, "error": str(exc), "category": exc.category}


async def fetch_openrouter_free_models(
    base_url: str = "https://openrouter.ai/api/v1",
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> list[dict[str, Any]]:
    """Query OpenRouter's public models endpoint for currently free models."""
    async with httpx.AsyncClient(timeout=20.0, transport=transport) as client:
        resp = await client.get(f"{base_url.rstrip('/')}/models")
        resp.raise_for_status()
        data = resp.json().get("data", [])
    free_models: list[dict[str, Any]] = []
    for item in data:
        pricing = item.get("pricing") or {}
        if str(pricing.get("prompt", "1")) in ("0", "0.0") and str(pricing.get("completion", "1")) in ("0", "0.0"):
            free_models.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "context_length": item.get("context_length"),
                }
            )
    return free_models
