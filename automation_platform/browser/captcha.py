"""CAPTCHA detection and human-in-the-loop pause/resume workflow.

IMPORTANT:
This module ONLY detects verification challenges and pauses execution so an
authorized human can complete verification manually. It does NOT implement
CAPTCHA bypassing, automated solving, or access-control evasion.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from automation_platform.db.repository import PlatformRepository

logger = logging.getLogger("automation_platform.browser.captcha")


@dataclass
class CaptchaDetectionResult:
    detected: bool
    indicator_type: str = "none"
    evidence: str = ""


_CAPTCHA_HTML_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("recaptcha", re.compile(r"g-recaptcha|recaptcha/api\.js|www\.google\.com/recaptcha", re.IGNORECASE)),
    ("hcaptcha", re.compile(r"h-captcha|hcaptcha\.com/1/api\.js|data-hcaptcha-response", re.IGNORECASE)),
    (
        "cloudflare",
        re.compile(
            r"cf-browser-verification|challenges\.cloudflare\.com|cf_chl_opt|checking your browser before accessing",
            re.IGNORECASE,
        ),
    ),
    (
        "image_captcha",
        re.compile(r"captcha[_-]?(?:image|img|code|input)|enter the (?:characters|code) (?:shown|above)", re.IGNORECASE),
    ),
    (
        "verification_challenge",
        re.compile(r"verify you are human|are you a robot|human verification|security challenge", re.IGNORECASE),
    ),
]


def detect_captcha_in_html(html: str, title: str = "", url: str = "") -> CaptchaDetectionResult:
    """Inspect page HTML/title/URL for common CAPTCHA and challenge indicators."""
    combined = f"{title}\n{url}\n{html}"
    for indicator, pattern in _CAPTCHA_HTML_PATTERNS:
        match = pattern.search(combined)
        if match:
            return CaptchaDetectionResult(
                detected=True,
                indicator_type=indicator,
                evidence=match.group(0)[:120],
            )
    return CaptchaDetectionResult(detected=False)


async def detect_captcha_on_page(page: Any) -> CaptchaDetectionResult:
    """Run deterministic CAPTCHA detection against a live Playwright Page."""
    title = await page.title()
    url = page.url or ""
    html = await page.content()
    result = detect_captcha_in_html(html, title=title, url=url)
    if result.detected:
        return result

    # Check common challenge iframes directly
    for indicator, selector in (
        ("recaptcha", "iframe[src*='recaptcha']"),
        ("hcaptcha", "iframe[src*='hcaptcha']"),
        ("cloudflare", "iframe[src*='challenges.cloudflare.com']"),
        ("image_captcha", "img[src*='captcha' i], img[alt*='captcha' i]"),
    ):
        try:
            count = await page.locator(selector).count()
            if count > 0:
                return CaptchaDetectionResult(
                    detected=True,
                    indicator_type=indicator,
                    evidence=f"selector:{selector}",
                )
        except Exception:
            continue
    return CaptchaDetectionResult(detected=False)


@dataclass
class CaptchaPauseOutcome:
    resolved: bool
    session_id: str
    indicator_type: str
    storage_state_path: Optional[str]
    status: str  # "resolved" | "timeout"


class CaptchaWorkflowHandler:
    """Coordinates CAPTCHA pause, session persistence, notification, and resume."""

    def __init__(
        self,
        repo: PlatformRepository,
        session_dir: Path,
        notify_callback: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ):
        self.repo = repo
        self.session_dir = Path(session_dir)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.notify_callback = notify_callback

    async def handle_if_detected(
        self,
        *,
        page: Any,
        context: Any,
        job_id: str,
        execution_id: str,
        timeout_seconds: int = 300,
        poll_interval_seconds: float = 2.0,
        manual_wait_hook: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[CaptchaPauseOutcome]:
        """Detect a CAPTCHA on `page`; if present, pause until manually cleared or timed out."""
        detection = await detect_captcha_on_page(page)
        if not detection.detected:
            return None

        session_id = f"cap_{uuid.uuid4().hex[:10]}"
        state_path = self.session_dir / f"{job_id}_{session_id}_state.json"
        saved_path: Optional[str] = None
        try:
            await context.storage_state(path=str(state_path))
            saved_path = str(state_path)
        except Exception as exc:
            logger.warning("Could not persist browser storage_state for %s: %s", session_id, exc)

        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)).isoformat()
        self.repo.record_captcha_session(
            session_id=session_id,
            job_id=job_id,
            execution_id=execution_id,
            page_url=page.url or "",
            indicator_type=detection.indicator_type,
            storage_state_path=saved_path,
            expires_at=expires_at,
            status="awaiting_human",
        )
        self.repo.update_execution(execution_id, status="paused_captcha")
        self.repo.set_job_status(job_id, "attention_required")
        logger.warning(
            "CAPTCHA detected (%s) on %s for job %s; paused awaiting manual verification (timeout=%ss)",
            detection.indicator_type,
            page.url,
            job_id,
            timeout_seconds,
        )

        if self.notify_callback:
            try:
                await self.notify_callback(
                    {
                        "session_id": session_id,
                        "job_id": job_id,
                        "execution_id": execution_id,
                        "page_url": page.url or "",
                        "indicator_type": detection.indicator_type,
                        "expires_at": expires_at,
                    }
                )
            except Exception as exc:
                logger.warning("CAPTCHA notification callback failed: %s", exc)

        if manual_wait_hook:
            await manual_wait_hook(session_id)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while loop.time() < deadline:
            await asyncio.sleep(min(poll_interval_seconds, max(0.05, deadline - loop.time())))
            recheck = await detect_captcha_on_page(page)
            if not recheck.detected:
                try:
                    await context.storage_state(path=str(state_path))
                except Exception:
                    pass
                self.repo.resolve_captcha_session(session_id, status="resolved")
                self.repo.update_execution(execution_id, status="running")
                self.repo.set_job_status(job_id, "active")
                logger.info("CAPTCHA session %s resolved; resuming workflow", session_id)
                return CaptchaPauseOutcome(
                    resolved=True,
                    session_id=session_id,
                    indicator_type=detection.indicator_type,
                    storage_state_path=saved_path,
                    status="resolved",
                )

        self.repo.resolve_captcha_session(session_id, status="timeout")
        self.repo.update_execution(
            execution_id,
            status="attention_required",
            error_summary=f"CAPTCHA ({detection.indicator_type}) verification timed out after {timeout_seconds}s",
        )
        self.repo.set_job_status(job_id, "attention_required")
        logger.warning("CAPTCHA session %s timed out; job %s marked attention_required", session_id, job_id)
        return CaptchaPauseOutcome(
            resolved=False,
            session_id=session_id,
            indicator_type=detection.indicator_type,
            storage_state_path=saved_path,
            status="timeout",
        )
