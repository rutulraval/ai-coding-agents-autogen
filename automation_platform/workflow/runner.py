"""End-to-end automation workflow orchestrator with checkpointing and recovery."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx

from automation_platform.browser.engine import DiscoveredLink, PlaywrightBrowserEngine
from automation_platform.config import AppSettings, JobConfig, NotificationFrequency
from automation_platform.db.repository import PlatformRepository
from automation_platform.downloader.pdf_downloader import DownloadCandidate, PDFDownloader
from automation_platform.llm.router import LLMRouter
from automation_platform.notifications.whatsapp import (
    WhatsAppNotifier,
    format_alert_message,
    format_match_notification,
)
from automation_platform.pdf.analyzer import PDFAnalyzer
from automation_platform.search.tavily_search import search_with_tavily

logger = logging.getLogger("automation_platform.workflow.runner")


@dataclass
class RunResult:
    execution_id: str
    job_id: str
    status: str  # completed | paused_captcha | attention_required | failed | skipped_overlap | stopped
    pages_visited: int = 0
    search_results_count: int = 0
    pdfs_discovered: int = 0
    pdfs_downloaded: int = 0
    pdfs_skipped_duplicate: int = 0
    matching_documents: int = 0
    notifications_sent: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    llm_cost_usd: float = 0.0
    findings: list[dict[str, Any]] = field(default_factory=list)
    error_summary: Optional[str] = None


class WorkflowRunner:
    """Runs a configured job deterministically with persistent checkpoints."""

    def __init__(
        self,
        repo: PlatformRepository,
        settings: AppSettings,
        *,
        llm_router: Optional[LLMRouter] = None,
        notifier: Optional[WhatsAppNotifier] = None,
        download_transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.repo = repo
        self.settings = settings
        self.settings.ensure_dirs()
        self.llm_router = llm_router or LLMRouter(repo=repo, settings=settings)
        self.notifier = notifier or WhatsAppNotifier(repo=repo, settings=settings)
        self.download_transport = download_transport
        self._stop_flags: dict[str, bool] = {}

        session_dir = settings.data_dir / "sessions"
        temp_dl_dir = settings.data_dir / "tmp_downloads"
        extracted_dir = settings.data_dir / "extracted_text"

        self.browser = PlaywrightBrowserEngine(
            repo=repo,
            session_dir=session_dir,
            download_temp_dir=temp_dl_dir,
        )
        self.downloader = PDFDownloader(repo=repo, download_root=settings.download_root)
        self.analyzer = PDFAnalyzer(
            repo=repo, extracted_text_dir=extracted_dir, llm_router=self.llm_router
        )

    def request_stop(self, job_id: str) -> None:
        self._stop_flags[job_id] = True

    def clear_stop(self, job_id: str) -> None:
        self._stop_flags.pop(job_id, None)

    async def run_job(
        self,
        job_id: str,
        *,
        trigger_type: str = "manual",
        resume_execution_id: Optional[str] = None,
        manual_captcha_hook: Optional[Callable[[str], Awaitable[None]]] = None,
        force_dry_run_notifications: bool = False,
    ) -> RunResult:
        job_row = self.repo.get_job(job_id)
        if not job_row:
            raise KeyError(f"Job not found: {job_id}")
        job_config: JobConfig = job_row["config"]

        # Check execution count cap
        if (
            job_config.schedule.max_executions is not None
            and not resume_execution_id
            and job_row["total_executions"] >= job_config.schedule.max_executions
        ):
            return RunResult(
                execution_id="",
                job_id=job_id,
                status="stopped",
                error_summary="Maximum executions limit reached",
            )

        # Overlap prevention
        if (
            not resume_execution_id
            and not job_config.schedule.allow_overlap
            and self.repo.has_running_execution(job_id)
        ):
            return RunResult(
                execution_id="",
                job_id=job_id,
                status="skipped_overlap",
                error_summary="Previous execution is still running",
            )

        self.clear_stop(job_id)

        checkpoint: dict[str, Any] = {}
        if resume_execution_id:
            execution_id = resume_execution_id
            checkpoint = self.repo.load_checkpoint(execution_id) or {}
            self.repo.update_execution(execution_id, status="running", error_summary=None)
        else:
            execution_id = self.repo.create_execution(job_id, trigger_type=trigger_type)

        # Wire CAPTCHA notification callback for this run
        async def _captcha_notify(info: dict[str, Any]) -> None:
            msg = format_alert_message(
                alert_type="CAPTCHA Required",
                job_name=job_config.website.job_name,
                details=(
                    f"Indicator: {info['indicator_type']}\n"
                    f"URL: {info['page_url']}\n"
                    f"Please complete verification manually before {info['expires_at']}."
                ),
                timezone_name=job_config.notification.timezone,
            )
            await self.notifier.notify_job_event(
                job_id=job_id,
                job_config=job_config,
                execution_id=execution_id,
                notification_type="captcha",
                message_text=msg,
                event_fingerprint=info["session_id"],
                payload=info,
                force_dry_run=force_dry_run_notifications,
            )

        self.browser.captcha_handler.notify_callback = _captcha_notify

        usage_before = self.repo.get_llm_usage_summary(job_id)
        result = RunResult(execution_id=execution_id, job_id=job_id, status="completed")

        try:
            await asyncio.wait_for(
                self._execute_stages(
                    job_id=job_id,
                    execution_id=execution_id,
                    job_config=job_config,
                    checkpoint=checkpoint,
                    result=result,
                    manual_captcha_hook=manual_captcha_hook,
                    force_dry_run_notifications=force_dry_run_notifications,
                ),
                timeout=job_config.schedule.max_execution_duration_seconds,
            )
        except asyncio.TimeoutError:
            result.status = "failed"
            result.error_summary = (
                f"Execution exceeded max duration of {job_config.schedule.max_execution_duration_seconds}s"
            )
            self.repo.record_error(
                component="workflow",
                error_type="execution_timeout",
                message=result.error_summary,
                job_id=job_id,
                execution_id=execution_id,
            )
        except Exception as exc:
            result.status = "failed"
            result.error_summary = str(exc)
            logger.exception("Workflow execution %s failed: %s", execution_id, exc)
            self.repo.record_error(
                component="workflow",
                error_type=type(exc).__name__,
                message=str(exc),
                job_id=job_id,
                execution_id=execution_id,
            )

        usage_after = self.repo.get_llm_usage_summary(job_id)
        result.llm_calls = int(usage_after["calls"] - usage_before["calls"])
        result.llm_tokens = int(usage_after["tokens"] - usage_before["tokens"])
        result.llm_cost_usd = round(float(usage_after["cost_usd"] - usage_before["cost_usd"]), 6)

        if result.status == "failed" and job_config.notification.notify_on_failure:
            fail_msg = format_alert_message(
                alert_type="Execution Failed",
                job_name=job_config.website.job_name,
                details=result.error_summary or "Unknown error",
                timezone_name=job_config.notification.timezone,
            )
            await self.notifier.notify_job_event(
                job_id=job_id,
                job_config=job_config,
                execution_id=execution_id,
                notification_type="failure",
                message_text=fail_msg,
                event_fingerprint=f"fail_{execution_id}",
                force_dry_run=force_dry_run_notifications,
            )

        self.repo.update_execution(
            execution_id,
            status=result.status,
            finished_at=datetime.now(timezone.utc).isoformat(),
            pages_visited=result.pages_visited,
            search_results_count=result.search_results_count,
            pdfs_discovered=result.pdfs_discovered,
            pdfs_downloaded=result.pdfs_downloaded,
            pdfs_skipped_duplicate=result.pdfs_skipped_duplicate,
            matching_documents=result.matching_documents,
            notifications_queued=result.notifications_sent,
            llm_calls=result.llm_calls,
            llm_tokens=result.llm_tokens,
            llm_cost_usd=result.llm_cost_usd,
            error_summary=result.error_summary,
        )
        return result

    async def _execute_stages(
        self,
        *,
        job_id: str,
        execution_id: str,
        job_config: JobConfig,
        checkpoint: dict[str, Any],
        result: RunResult,
        manual_captcha_hook: Optional[Callable[[str], Awaitable[None]]],
        force_dry_run_notifications: bool,
    ) -> None:
        # Stage 1: Discovery
        discovered: list[DiscoveredLink] = []
        if checkpoint.get("stage_completed") in {"discovery", "download", "analysis"} and checkpoint.get("pdf_candidates"):
            for item in checkpoint["pdf_candidates"]:
                discovered.append(DiscoveredLink(**item))
            result.pages_visited = int(checkpoint.get("pages_visited", 0))
            result.search_results_count = int(checkpoint.get("search_results_count", len(discovered)))
        else:
            browse_outcome = await self.browser.run_discovery(
                job_id=job_id,
                execution_id=execution_id,
                job_config=job_config,
                manual_captcha_hook=manual_captcha_hook,
            )
            result.pages_visited = browse_outcome.pages_visited
            discovered.extend(browse_outcome.discovered_links)

            if browse_outcome.captcha_outcome and not browse_outcome.captcha_outcome.resolved:
                result.status = "attention_required"
                result.error_summary = f"CAPTCHA timed out ({browse_outcome.captcha_outcome.indicator_type})"
                self.repo.save_checkpoint(
                    execution_id,
                    {"stage_completed": "captcha_paused", "session_id": browse_outcome.captcha_outcome.session_id},
                )
                return

            if browse_outcome.errors and not discovered:
                raise RuntimeError("; ".join(browse_outcome.errors))

            # Optional Tavily discovery augmentation
            if job_config.website.use_tavily_discovery and job_config.website.search_keywords:
                query = " ".join(job_config.website.search_keywords + job_config.website.exact_phrases)
                tavily_hits = await search_with_tavily(
                    query,
                    max_results=job_config.website.search_result_limit,
                    allowed_domains=job_config.website.allowed_domains or None,
                )
                for hit in tavily_hits:
                    discovered.append(
                        DiscoveredLink(
                            url=hit["url"],
                            title=hit.get("title", ""),
                            snippet=hit.get("snippet", ""),
                            source_page="tavily",
                            is_pdf_candidate=bool(hit.get("is_pdf_candidate")),
                            discovery_method="tavily",
                        )
                    )

            search_records = [
                {
                    "url": d.url,
                    "title": d.title,
                    "snippet": d.snippet,
                    "is_pdf_candidate": d.is_pdf_candidate,
                }
                for d in discovered
            ]
            result.search_results_count = self.repo.record_search_results(
                execution_id, job_id, job_config.website.website_url, search_records
            )

            pdf_candidates = [d for d in discovered if d.is_pdf_candidate]
            checkpoint["stage_completed"] = "discovery"
            checkpoint["pages_visited"] = result.pages_visited
            checkpoint["search_results_count"] = result.search_results_count
            checkpoint["pdf_candidates"] = [
                {
                    "url": d.url,
                    "title": d.title,
                    "snippet": d.snippet,
                    "source_page": d.source_page,
                    "is_pdf_candidate": d.is_pdf_candidate,
                    "discovery_method": d.discovery_method,
                    "local_downloaded_path": d.local_downloaded_path,
                }
                for d in pdf_candidates
            ]
            self.repo.save_checkpoint(execution_id, checkpoint)
            discovered = pdf_candidates

        result.pdfs_discovered = len(discovered)

        if self._stop_flags.get(job_id):
            result.status = "stopped"
            return

        # Stage 2: Downloading
        candidates = [
            DownloadCandidate(
                url=d.url,
                source_url=d.source_page,
                title=d.title,
                local_downloaded_path=d.local_downloaded_path,
            )
            for d in discovered
        ]
        dl_results = await self.downloader.download_batch(
            job_id=job_id,
            execution_id=execution_id,
            job_config=job_config,
            candidates=candidates,
            transport=self.download_transport,
        )

        docs_to_analyze: list[dict[str, Any]] = []
        for dr in dl_results:
            if dr.status == "downloaded" and dr.file_path and dr.doc_id and dr.sha256_hash:
                result.pdfs_downloaded += 1
                docs_to_analyze.append(
                    {
                        "doc_id": dr.doc_id,
                        "file_path": str(dr.file_path),
                        "filename": dr.filename or dr.file_path.name,
                        "sha256_hash": dr.sha256_hash,
                        "url": dr.url,
                    }
                )
            elif dr.status in {"duplicate", "not_modified"}:
                result.pdfs_skipped_duplicate += 1

        checkpoint["stage_completed"] = "download"
        checkpoint["downloaded_docs"] = docs_to_analyze
        self.repo.save_checkpoint(execution_id, checkpoint)

        if self._stop_flags.get(job_id):
            result.status = "stopped"
            return

        # Stage 3: PDF extraction & analysis
        stop_after = job_config.search_behavior.stop_after_matches
        for doc_item in docs_to_analyze:
            if self._stop_flags.get(job_id):
                result.status = "stopped"
                break
            outcome = await self.analyzer.analyze_document(
                doc_id=doc_item["doc_id"],
                job_id=job_id,
                execution_id=execution_id,
                file_path=doc_item["file_path"],
                sha256_hash=doc_item["sha256_hash"],
                job_config=job_config,
            )
            if outcome.matched:
                result.matching_documents += 1
                summary = (
                    outcome.llm_findings.get("summary")
                    if outcome.llm_findings
                    else f"Matched keywords: {', '.join(outcome.deterministic_findings.get('matched_keywords', []) + outcome.deterministic_findings.get('matched_phrases', []))}"
                )
                result.findings.append(
                    {
                        "doc_id": doc_item["doc_id"],
                        "filename": doc_item["filename"],
                        "sha256_hash": doc_item["sha256_hash"],
                        "summary": summary or "Matching information found",
                        "pages": outcome.deterministic_findings.get("relevant_pages", []),
                        "used_ocr": outcome.used_ocr,
                        "used_llm": outcome.used_llm,
                        "needs_review": outcome.needs_review,
                        "extracted_fields": outcome.deterministic_findings.get("extracted_fields", {}),
                    }
                )
                if stop_after and result.matching_documents >= stop_after:
                    break

        checkpoint["stage_completed"] = "analysis"
        checkpoint["matching_count"] = result.matching_documents
        self.repo.save_checkpoint(execution_id, checkpoint)

        # Stage 4: Notification (respect notify_only_new_matches & frequency)
        notif_cfg = job_config.notification
        should_notify = notif_cfg.enabled and notif_cfg.frequency == NotificationFrequency.IMMEDIATE
        if should_notify and (result.matching_documents > 0 or not notif_cfg.notify_only_new_matches):
            fingerprint_src = ",".join(sorted(f["sha256_hash"] for f in result.findings)) or execution_id
            fingerprint = hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest()[:16]
            keywords = job_config.pdf_analysis.keywords_to_find + job_config.pdf_analysis.exact_phrases
            message_text = format_match_notification(
                job_name=job_config.website.job_name,
                website_url=job_config.website.website_url,
                new_pdfs_found=result.pdfs_downloaded,
                matching_pdfs=result.matching_documents,
                keywords=keywords,
                findings=result.findings,
                timezone_name=notif_cfg.timezone,
                language=notif_cfg.notification_language,
            )
            outcomes = await self.notifier.notify_job_event(
                job_id=job_id,
                job_config=job_config,
                execution_id=execution_id,
                notification_type="match",
                message_text=message_text,
                event_fingerprint=fingerprint,
                payload={"findings": result.findings},
                force_dry_run=force_dry_run_notifications,
            )
            result.notifications_sent = sum(
                1 for o in outcomes if o.status in {"dry_run", "accepted"}
            )

        checkpoint["stage_completed"] = "completed"
        self.repo.save_checkpoint(execution_id, checkpoint)

    # ------------------------------------------------------------ Test Helpers
    async def test_website_connection(self, job_config: JobConfig) -> dict[str, Any]:
        return await self.browser.test_connection(job_config)

    async def test_search(self, job_id: str) -> dict[str, Any]:
        job = self.repo.get_job(job_id)
        if not job:
            return {"ok": False, "error": "Job not found"}
        eid = f"test_{job_id}"
        outcome = await self.browser.run_discovery(job_id, eid, job["config"])
        return {
            "ok": not outcome.errors,
            "pages_visited": outcome.pages_visited,
            "discovered_count": len(outcome.discovered_links),
            "pdf_candidates": [d.url for d in outcome.discovered_links if d.is_pdf_candidate][:20],
            "errors": outcome.errors,
        }

    async def test_whatsapp_notification(self, job_id: str) -> list[dict[str, Any]]:
        job = self.repo.get_job(job_id)
        if not job:
            return [{"status": "failed", "error": "Job not found"}]
        cfg: JobConfig = job["config"]
        msg = format_alert_message(
            alert_type="TEST (Dry Run)",
            job_name=cfg.website.job_name,
            details="This is a safe test notification. No real WhatsApp message was sent.",
            timezone_name=cfg.notification.timezone,
        )
        outcomes = await self.notifier.notify_job_event(
            job_id=job_id,
            job_config=cfg,
            execution_id=None,
            notification_type="test",
            message_text=msg,
            event_fingerprint=datetime.now(timezone.utc).isoformat(),
            force_dry_run=True,  # Never send real WhatsApp messages during tests
        )
        return [o.__dict__ for o in outcomes]
