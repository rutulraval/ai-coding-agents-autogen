"""Tests for LLM provider fallback, rate limiting, credit exhaustion, privacy gate, and WhatsApp Cloud API."""

from __future__ import annotations

import json

import httpx
import pytest

from automation_platform.config import (
    AppSettings,
    JobConfig,
    JobLLMConfig,
    NotificationConfig,
    PDFAnalysisConfig,
    WebsiteConfig,
    load_llm_providers_catalog,
)
from automation_platform.llm.router import LLMRouter
from automation_platform.notifications.whatsapp import WhatsAppNotifier, normalize_e164
from automation_platform.pdf.analyzer import validate_structured_llm_output


@pytest.mark.asyncio
async def test_llm_fallback_on_429_and_402_and_usage_tracking(tmp_env, monkeypatch):
    settings, repo = tmp_env
    settings.allow_external_llm = True
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestGeminiKey12345")

    calls: list[str] = []

    def openrouter_429(request: httpx.Request) -> httpx.Response:
        calls.append("openrouter")
        payload = json.loads(request.content.decode("utf-8"))
        # Verify models array fallback is used when multiple free models configured
        assert "models" in payload
        return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": "rate limited"})

    def gemini_ok(request: httpx.Request) -> httpx.Response:
        calls.append("gemini")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"summary": "Deadline is 31 Jan 2027", "uncertainty": "low"})}
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30},
            },
        )

    router = LLMRouter(
        repo=repo,
        settings=settings,
        catalog=load_llm_providers_catalog(),
        transports={
            "openrouter": httpx.MockTransport(openrouter_429),
            "gemini": httpx.MockTransport(gemini_ok),
        },
    )
    cfg = JobConfig(
        website=WebsiteConfig(job_name="LLM Test", website_url="https://example.gov"),
        pdf_analysis=PDFAnalysisConfig(enable_llm_analysis=True, max_llm_calls_per_job=5),
        llm=JobLLMConfig(primary_provider="openrouter", fallback_providers=["gemini"]),
    )
    job = repo.create_job(cfg)

    resp = await router.complete_json(prompt="Analyze PDF", job_config=cfg, job_id=job["job_id"])
    assert resp.ok is True
    assert resp.provider == "gemini"
    assert resp.parsed_json["summary"] == "Deadline is 31 Jan 2027"
    assert calls == ["openrouter", "gemini"]

    # OpenRouter should now be in cooldown so next call skips straight to Gemini
    health = repo.get_provider_health("openrouter")
    assert health is not None and health["healthy"] == 0 and health["cooldown_until"] is not None

    usage = repo.get_llm_usage_summary(job["job_id"])
    assert usage["tokens"] == 150


@pytest.mark.asyncio
async def test_llm_credit_exhaustion_and_all_unavailable(tmp_env, monkeypatch):
    settings, repo = tmp_env
    settings.allow_external_llm = True
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestGeminiKey12345")

    router = LLMRouter(
        repo=repo,
        settings=settings,
        transports={
            "openrouter": httpx.MockTransport(lambda req: httpx.Response(402, json={"error": "insufficient credits"})),
            "gemini": httpx.MockTransport(lambda req: httpx.Response(401, json={"error": "invalid api key"})),
        },
    )
    resp = await router.complete_json(prompt="Test")
    assert resp.ok is False
    assert "recoverable failure" in (resp.error or "")
    assert any(a.get("category") == "insufficient_credits" for a in resp.attempts)
    assert any(a.get("category") == "auth_error" for a in resp.attempts)


@pytest.mark.asyncio
async def test_llm_privacy_blocks_free_tier_for_sensitive_docs(tmp_env, monkeypatch):
    settings, repo = tmp_env
    settings.allow_external_llm = True
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestGeminiKey12345")

    router = LLMRouter(repo=repo, settings=settings)
    cfg = JobConfig(
        website=WebsiteConfig(job_name="Sensitive", website_url="https://example.gov"),
        pdf_analysis=PDFAnalysisConfig(
            enable_llm_analysis=True,
            document_is_sensitive=True,
            allow_free_tier_for_sensitive=False,
        ),
    )
    resp = await router.complete_json(prompt="Sensitive data", job_config=cfg)
    assert resp.ok is False
    by_provider = {a["provider"]: a.get("skipped") for a in resp.attempts if "provider" in a}
    assert by_provider["openrouter"] == "no_eligible_models"
    assert by_provider["gemini"] == "no_eligible_models"


def test_structured_output_validation_defaults_not_found():
    out, needs_review = validate_structured_llm_output({"summary": "Found", "uncertainty": "high"}, ["summary", "deadlines"])
    assert out["deadlines"] == "Not found"
    assert needs_review is True


@pytest.mark.asyncio
async def test_whatsapp_e164_dedup_opt_in_and_webhook_status(tmp_env, monkeypatch):
    settings, repo = tmp_env
    settings.whatsapp_live_send_enabled = True
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAATestToken1234567890")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1234567890")

    sent_payloads: list[dict] = []

    def mock_meta(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.TEST123"}]})

    notifier = WhatsAppNotifier(repo=repo, settings=settings, transport=httpx.MockTransport(mock_meta))
    cfg = JobConfig(
        website=WebsiteConfig(job_name="WA Job", website_url="https://example.gov"),
        notification=NotificationConfig(
            enabled=True,
            recipients=["9876543210", "+14155552671"],
            opted_in_recipients=["+919876543210"],
            default_country_code="+91",
        ),
    )
    job = repo.create_job(cfg)

    outcomes1 = await notifier.notify_job_event(
        job_id=job["job_id"],
        job_config=cfg,
        execution_id="exec1",
        notification_type="match",
        message_text="Found matching PDF",
        event_fingerprint="fp-abc",
    )
    statuses1 = {o.recipient: o.status for o in outcomes1}
    # Accepted != delivered until webhook arrives; non-opted-in skipped
    assert statuses1["+919876543210"] == "accepted"
    assert statuses1["+14155552671"] == "skipped_opt_in"
    assert sent_payloads[0]["type"] == "template"

    # Second send with same fingerprint must be deduplicated
    outcomes2 = await notifier.notify_job_event(
        job_id=job["job_id"],
        job_config=cfg,
        execution_id="exec1",
        notification_type="match",
        message_text="Found matching PDF",
        event_fingerprint="fp-abc",
    )
    assert outcomes2[0].status == "duplicate_skipped"

    # Simulate Meta delivery status webhook
    updated = notifier.process_webhook_status_update(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [{"id": "wamid.TEST123", "status": "delivered"}]
                            }
                        }
                    ]
                }
            ]
        }
    )
    assert updated == 1
    row = repo.list_notifications(job_id=job["job_id"])[0]
    assert row["status"] == "delivered"
    assert row["delivered_at"] is not None
    assert normalize_e164("9876543210", "+91") == "+919876543210"
