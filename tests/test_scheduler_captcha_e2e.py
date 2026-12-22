"""Tests for scheduling, CAPTCHA pause/resume, and full end-to-end Playwright workflow."""

from __future__ import annotations

import json

import httpx
import pytest

from automation_platform.browser.captcha import CaptchaWorkflowHandler, detect_captcha_in_html
from automation_platform.config import (
    JobConfig,
    MissedRunPolicy,
    NotificationConfig,
    PDFAnalysisConfig,
    ScheduleConfig,
    ScheduleType,
    SearchBehaviorConfig,
    WebsiteConfig,
)
from automation_platform.llm.router import LLMRouter
from automation_platform.notifications.whatsapp import WhatsAppNotifier
from automation_platform.scheduler.service import SchedulerService, build_trigger
from automation_platform.workflow.runner import WorkflowRunner


@pytest.mark.asyncio
async def test_scheduler_triggers_pause_resume_and_missed_runs(tmp_env):
    _, repo = tmp_env
    cfg_interval = JobConfig(
        website=WebsiteConfig(job_name="Interval Job", website_url="https://example.gov"),
        schedule=ScheduleConfig(schedule_type=ScheduleType.INTERVAL_MINUTES, interval_value=15),
    )
    cfg_cron = JobConfig(
        website=WebsiteConfig(job_name="Cron Job", website_url="https://example.gov"),
        schedule=ScheduleConfig(
            schedule_type=ScheduleType.CRON,
            cron_expression="0 9 * * 1-5",
            missed_run_policy=MissedRunPolicy.RUN_ONCE,
        ),
    )
    assert build_trigger(cfg_interval) is not None
    assert build_trigger(cfg_cron) is not None

    j1 = repo.create_job(cfg_interval)
    j2 = repo.create_job(cfg_cron)

    async def noop(job_id: str) -> None:
        pass

    svc = SchedulerService(repo=repo, run_job_callback=noop)
    svc.start()
    try:
        assert svc.sync_jobs_from_db() == 2
        assert repo.get_job(j1["job_id"])["next_run_at"] is not None

        svc.pause_job(j1["job_id"])
        assert repo.get_job(j1["job_id"])["status"] == "paused"
        assert repo.get_job(j1["job_id"])["next_run_at"] is None

        svc.resume_job(j1["job_id"])
        assert repo.get_job(j1["job_id"])["status"] == "active"

        repo.set_job_next_run(j2["job_id"], "2020-01-01T00:00:00+00:00")
        assert j2["job_id"] in svc.check_missed_runs()
    finally:
        svc.shutdown(wait=False)


def test_captcha_indicator_detection():
    assert detect_captcha_in_html('<div class="g-recaptcha"></div>').indicator_type == "recaptcha"
    assert detect_captcha_in_html('<div class="h-captcha"></div>').indicator_type == "hcaptcha"
    assert detect_captcha_in_html("Checking your browser before accessing cf_chl_opt").indicator_type == "cloudflare"
    assert detect_captcha_in_html('<img src="/captcha_img.png">').indicator_type == "image_captcha"
    assert detect_captcha_in_html("<html><body>Normal page</body></html>").detected is False


@pytest.mark.asyncio
async def test_captcha_pause_and_resume_workflow(tmp_env, local_test_site):
    settings, repo = tmp_env
    cfg = JobConfig(
        website=WebsiteConfig(
            job_name="CAPTCHA Test",
            website_url=f"{local_test_site['base_url']}/captcha.html",
            allow_local_urls=True,
        ),
        search_behavior=SearchBehaviorConfig(captcha_timeout_seconds=5),
    )
    job = repo.create_job(cfg)
    eid = repo.create_execution(job["job_id"])
    notified: list[dict] = []

    async def notify_cb(info: dict) -> None:
        notified.append(info)

    handler = CaptchaWorkflowHandler(repo=repo, session_dir=settings.data_dir / "sessions", notify_callback=notify_cb)

    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()
        await page.goto(f"{local_test_site['base_url']}/captcha.html")

        async def clear_captcha_manually(session_id: str) -> None:
            # Simulate human completing verification and navigating to clean page
            await page.goto(f"{local_test_site['base_url']}/index.html")

        outcome = await handler.handle_if_detected(
            page=page,
            context=context,
            job_id=job["job_id"],
            execution_id=eid,
            timeout_seconds=5,
            poll_interval_seconds=0.1,
            manual_wait_hook=clear_captcha_manually,
        )
        assert outcome is not None and outcome.resolved is True and outcome.status == "resolved"
        assert len(notified) == 1
        assert notified[0]["indicator_type"] == "recaptcha"

        # Now test timeout -> attention_required (no manual clear)
        await page.goto(f"{local_test_site['base_url']}/captcha.html")
        outcome_timeout = await handler.handle_if_detected(
            page=page,
            context=context,
            job_id=job["job_id"],
            execution_id=eid,
            timeout_seconds=0.3,
            poll_interval_seconds=0.1,
        )
        assert outcome_timeout is not None and outcome_timeout.resolved is False and outcome_timeout.status == "timeout"
        assert repo.get_job(job["job_id"])["status"] == "attention_required"
        await context.close()
        await browser.close()


@pytest.mark.asyncio
async def test_full_end_to_end_workflow(tmp_env, local_test_site, monkeypatch):
    """End-to-end: Local website -> Search -> Pagination -> Download PDF -> Extract -> Analyze -> Mock WhatsApp API."""
    settings, repo = tmp_env
    settings.allow_external_llm = True
    settings.whatsapp_live_send_enabled = True
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-123")
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAATestToken1234567890")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1234567890")

    wa_requests: list[dict] = []

    def mock_wa(request: httpx.Request) -> httpx.Response:
        wa_requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.E2E1"}]})

    def mock_llm(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "openrouter/free",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "Recruitment notification open until 31 Jan 2027 (REG-2026-4455).",
                                    "deadlines": "31 Jan 2027",
                                    "registration_numbers": "REG-2026-4455",
                                    "key_findings": ["Fee Rs. 500", "Page 1 match"],
                                    "uncertainty": "low",
                                    "source_citations": [1],
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 90, "completion_tokens": 40},
            },
        )

    router = LLMRouter(repo=repo, settings=settings, transports={"openrouter": httpx.MockTransport(mock_llm)})
    notifier = WhatsAppNotifier(repo=repo, settings=settings, transport=httpx.MockTransport(mock_wa))
    runner = WorkflowRunner(repo=repo, settings=settings, llm_router=router, notifier=notifier)

    cfg = JobConfig(
        website=WebsiteConfig(
            job_name="E2E Local Gov Job",
            website_url=f"{local_test_site['base_url']}/index.html",
            search_keywords=["Recruitment"],
            pagination_limit=3,
            allow_local_urls=True,
        ),
        pdf_analysis=PDFAnalysisConfig(
            keywords_to_find=["Recruitment"],
            exact_phrases=["Recruitment Notification"],
            enable_llm_analysis=True,
            enable_ocr=False,
        ),
        notification=NotificationConfig(
            enabled=True,
            recipients=["+919876543210"],
            notification_language="English",
        ),
    )
    job = repo.create_job(cfg)

    res = await runner.run_job(job["job_id"], trigger_type="manual")
    assert res.status == "completed", res.error_summary
    assert res.pages_visited >= 3  # index -> results_page1 -> results_page2
    assert res.pdfs_discovered >= 3  # recruitment_2026.pdf + button_notice.pdf + park_report.pdf
    assert res.pdfs_downloaded == 2  # button_notice.pdf is SHA-256 duplicate of recruitment_2026.pdf!
    assert res.pdfs_skipped_duplicate == 1
    assert res.matching_documents == 1
    assert res.notifications_sent == 1
    assert res.llm_calls == 1
    assert len(wa_requests) == 1

    # Verify DB persistence across tables
    docs = repo.list_documents(job_id=job["job_id"])
    assert len(docs) == 2
    analyses = repo.list_analyses(job_id=job["job_id"])
    assert any(a["matched"] and a["used_llm"] for a in analyses)
    notifications = repo.list_notifications(job_id=job["job_id"])
    assert len(notifications) == 1 and notifications[0]["status"] == "accepted"
    assert "Recruitment Notification" in notifications[0]["message_text"] or "REG-2026-4455" in notifications[0]["message_text"]
    assert repo.get_dashboard_metrics()["matching_documents"] == 1
