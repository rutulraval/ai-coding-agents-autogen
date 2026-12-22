"""Repository layer wrapping SQLite operations with safe parameterization."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from automation_platform.config import JobConfig
from automation_platform.db.migrations import apply_migrations
from automation_platform.security import redact_secrets


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PlatformRepository:
    """Thread-safe SQLite repository for all automation jobs and execution state."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            apply_migrations(conn)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------ Jobs
    def create_job(self, config: JobConfig, job_id: Optional[str] = None) -> dict[str, Any]:
        safe_dict = config.to_safe_dict()
        jid = job_id or f"job_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        status = "active" if config.enabled else "paused"
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (job_id, name, website_url, category, status, config_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    jid,
                    config.website.job_name,
                    config.website.website_url,
                    config.website.website_category,
                    status,
                    json.dumps(safe_dict, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_job(jid)  # type: ignore[return-value]

    def update_job(self, job_id: str, config: JobConfig) -> dict[str, Any]:
        safe_dict = config.to_safe_dict()
        now = _utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET name = ?, website_url = ?, category = ?, config_json = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (
                    config.website.job_name,
                    config.website.website_url,
                    config.website.website_category,
                    json.dumps(safe_dict, ensure_ascii=False),
                    now,
                    job_id,
                ),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Job not found: {job_id}")
        return self.get_job(job_id)  # type: ignore[return-value]

    def set_job_status(self, job_id: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                (status, _utc_now(), job_id),
            )

    def set_job_next_run(self, job_id: str, next_run_at: Optional[str]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET next_run_at = ?, updated_at = ? WHERE job_id = ?",
                (next_run_at, _utc_now(), job_id),
            )

    def delete_job(self, job_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            return cur.rowcount > 0

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def get_job_by_name(self, name: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE name = ?", (name,)).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
            return [self._row_to_job(r) for r in rows]

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["config"] = JobConfig.model_validate(json.loads(item["config_json"]))
        return item

    # ------------------------------------------------------------ Executions
    def create_execution(self, job_id: str, trigger_type: str = "manual", execution_id: Optional[str] = None) -> str:
        eid = execution_id or f"exec_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO executions (execution_id, job_id, status, trigger_type, started_at)
                VALUES (?, ?, 'running', ?, ?)
                """,
                (eid, job_id, trigger_type, now),
            )
            conn.execute(
                "UPDATE jobs SET last_run_at = ?, total_executions = total_executions + 1, updated_at = ? WHERE job_id = ?",
                (now, now, job_id),
            )
        return eid

    def update_execution(self, execution_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "finished_at",
            "pages_visited",
            "search_results_count",
            "pdfs_discovered",
            "pdfs_downloaded",
            "pdfs_skipped_duplicate",
            "matching_documents",
            "notifications_queued",
            "llm_calls",
            "llm_tokens",
            "llm_cost_usd",
            "checkpoint_json",
            "error_summary",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if "error_summary" in updates and updates["error_summary"] is not None:
            updates["error_summary"] = redact_secrets(str(updates["error_summary"]))
        if not updates:
            return
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [execution_id]
        with self.connect() as conn:
            conn.execute(f"UPDATE executions SET {cols} WHERE execution_id = ?", params)

    def save_checkpoint(self, execution_id: str, checkpoint: dict[str, Any]) -> None:
        self.update_execution(execution_id, checkpoint_json=json.dumps(checkpoint, ensure_ascii=False))

    def load_checkpoint(self, execution_id: str) -> Optional[dict[str, Any]]:
        row = self.get_execution(execution_id)
        if not row or not row.get("checkpoint_json"):
            return None
        return json.loads(row["checkpoint_json"])

    def get_execution(self, execution_id: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM executions WHERE execution_id = ?", (execution_id,)).fetchone()
            return dict(row) if row else None

    def list_executions(self, job_id: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM executions WHERE job_id = ? ORDER BY started_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM executions ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def has_running_execution(self, job_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM executions WHERE job_id = ? AND status = 'running' LIMIT 1",
                (job_id,),
            ).fetchone()
            return row is not None

    def list_interrupted_executions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM executions WHERE status IN ('running', 'paused_captcha') ORDER BY started_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    # -------------------------------------------------------- Search results
    def record_search_results(
        self, execution_id: str, job_id: str, source_url: str, results: list[dict[str, Any]]
    ) -> int:
        now = _utc_now()
        inserted = 0
        with self.connect() as conn:
            for item in results:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO search_results
                        (execution_id, job_id, source_url, title, snippet, result_url, is_pdf_candidate, discovered_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        execution_id,
                        job_id,
                        source_url,
                        item.get("title", ""),
                        item.get("snippet", ""),
                        item["url"],
                        1 if item.get("is_pdf_candidate") else 0,
                        now,
                    ),
                )
                inserted += cur.rowcount
        return inserted

    def list_search_results(self, execution_id: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if execution_id:
                rows = conn.execute(
                    "SELECT * FROM search_results WHERE execution_id = ? ORDER BY id DESC LIMIT ?",
                    (execution_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM search_results ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------- Documents
    def find_document_by_hash(self, job_id: str, sha256_hash: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM downloaded_documents WHERE job_id = ? AND sha256_hash = ?",
                (job_id, sha256_hash),
            ).fetchone()
            return dict(row) if row else None

    def find_document_by_url(self, job_id: str, document_url: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM downloaded_documents
                WHERE job_id = ? AND document_url = ?
                ORDER BY downloaded_at DESC LIMIT 1
                """,
                (job_id, document_url),
            ).fetchone()
            return dict(row) if row else None

    def count_downloads_today(self, job_id: str) -> int:
        start_of_day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM downloaded_documents WHERE job_id = ? AND downloaded_at >= ?",
                (job_id, start_of_day),
            ).fetchone()
            return int(row[0]) if row else 0

    def record_document(self, meta: dict[str, Any]) -> str:
        doc_id = meta.get("doc_id") or f"doc_{uuid.uuid4().hex[:12]}"
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO downloaded_documents (
                    doc_id, job_id, execution_id, source_website, source_url, document_url,
                    filename, file_path, file_size, sha256_hash, mime_type, etag, last_modified,
                    processing_status, downloaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    meta["job_id"],
                    meta.get("execution_id"),
                    meta["source_website"],
                    meta["source_url"],
                    meta["document_url"],
                    meta["filename"],
                    str(meta["file_path"]),
                    int(meta["file_size"]),
                    meta["sha256_hash"],
                    meta.get("mime_type", "application/pdf"),
                    meta.get("etag"),
                    meta.get("last_modified"),
                    meta.get("processing_status", "downloaded"),
                    meta.get("downloaded_at", _utc_now()),
                ),
            )
        return doc_id

    def update_document_status(self, doc_id: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE downloaded_documents SET processing_status = ? WHERE doc_id = ?",
                (status, doc_id),
            )

    def list_documents(self, job_id: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM downloaded_documents WHERE job_id = ? ORDER BY downloaded_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM downloaded_documents ORDER BY downloaded_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # ---------------------------------------------------------- PDF Analyses
    def get_cached_analysis(self, sha256_hash: str, config_hash: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM pdf_analyses WHERE sha256_hash = ? AND config_hash = ?",
                (sha256_hash, config_hash),
            ).fetchone()
            return self._row_to_analysis(row) if row else None

    def save_analysis(self, record: dict[str, Any]) -> str:
        analysis_id = record.get("analysis_id") or f"an_{uuid.uuid4().hex[:12]}"
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO pdf_analyses (
                    analysis_id, doc_id, job_id, execution_id, sha256_hash, config_hash,
                    matched, used_ocr, used_llm, llm_provider, llm_model, extracted_text_path,
                    deterministic_findings_json, llm_findings_json, page_citations_json,
                    confidence, needs_review, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    analysis_id,
                    record["doc_id"],
                    record["job_id"],
                    record.get("execution_id"),
                    record["sha256_hash"],
                    record["config_hash"],
                    1 if record.get("matched") else 0,
                    1 if record.get("used_ocr") else 0,
                    1 if record.get("used_llm") else 0,
                    record.get("llm_provider"),
                    record.get("llm_model"),
                    record.get("extracted_text_path"),
                    json.dumps(record.get("deterministic_findings", {}), ensure_ascii=False),
                    json.dumps(record["llm_findings"], ensure_ascii=False)
                    if record.get("llm_findings") is not None
                    else None,
                    json.dumps(record.get("page_citations", []), ensure_ascii=False),
                    record.get("confidence", "deterministic"),
                    1 if record.get("needs_review") else 0,
                    record.get("created_at", _utc_now()),
                ),
            )
        return analysis_id

    def list_analyses(self, job_id: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM pdf_analyses WHERE job_id = ? ORDER BY created_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pdf_analyses ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_analysis(r) for r in rows]

    @staticmethod
    def _row_to_analysis(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["matched"] = bool(item["matched"])
        item["used_ocr"] = bool(item["used_ocr"])
        item["used_llm"] = bool(item["used_llm"])
        item["needs_review"] = bool(item["needs_review"])
        item["deterministic_findings"] = json.loads(item["deterministic_findings_json"])
        item["llm_findings"] = json.loads(item["llm_findings_json"]) if item["llm_findings_json"] else None
        item["page_citations"] = json.loads(item["page_citations_json"])
        return item

    # ------------------------------------------------------- LLM Usage/Health
    def record_llm_usage(
        self,
        *,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        status: str,
        latency_ms: int = 0,
        error_code: Optional[str] = None,
        job_id: Optional[str] = None,
        execution_id: Optional[str] = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO llm_usage (
                    execution_id, job_id, provider, model, prompt_tokens, completion_tokens,
                    total_tokens, cost_usd, status, error_code, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    execution_id,
                    job_id,
                    provider,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    prompt_tokens + completion_tokens,
                    cost_usd,
                    status,
                    error_code,
                    latency_ms,
                    _utc_now(),
                ),
            )

    def get_llm_usage_summary(self, job_id: Optional[str] = None) -> dict[str, Any]:
        with self.connect() as conn:
            if job_id:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS calls,
                           COALESCE(SUM(total_tokens), 0) AS tokens,
                           COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                    FROM llm_usage WHERE job_id = ?
                    """,
                    (job_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS calls,
                           COALESCE(SUM(total_tokens), 0) AS tokens,
                           COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                    FROM llm_usage
                    """
                ).fetchone()
            return dict(row) if row else {"calls": 0, "tokens": 0, "cost_usd": 0.0}

    def list_llm_usage(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM llm_usage ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def set_provider_health(
        self,
        provider: str,
        *,
        healthy: bool,
        consecutive_failures: int = 0,
        cooldown_seconds: float = 0.0,
        last_error: Optional[str] = None,
    ) -> None:
        cooldown_until = None
        if cooldown_seconds > 0:
            cooldown_until = (datetime.now(timezone.utc) + timedelta(seconds=cooldown_seconds)).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO provider_health
                    (provider, healthy, consecutive_failures, cooldown_until, last_error, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    provider,
                    1 if healthy else 0,
                    consecutive_failures,
                    cooldown_until,
                    redact_secrets(last_error) if last_error else None,
                    _utc_now(),
                ),
            )

    def get_provider_health(self, provider: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM provider_health WHERE provider = ?", (provider,)
            ).fetchone()
            return dict(row) if row else None

    def list_provider_health(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM provider_health ORDER BY provider").fetchall()
            return [dict(r) for r in rows]

    # --------------------------------------------------------- Notifications
    def find_notification_by_idempotency(self, idempotency_key: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM notifications WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return dict(row) if row else None

    def record_notification(self, record: dict[str, Any]) -> str:
        nid = record.get("notification_id") or f"ntf_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications (
                    notification_id, idempotency_key, job_id, execution_id, notification_type,
                    recipient, language, template_name, payload_json, message_text,
                    status, provider_message_id, dry_run, error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nid,
                    record["idempotency_key"],
                    record["job_id"],
                    record.get("execution_id"),
                    record["notification_type"],
                    record["recipient"],
                    record.get("language", "English"),
                    record.get("template_name"),
                    json.dumps(record.get("payload", {}), ensure_ascii=False),
                    record["message_text"],
                    record["status"],
                    record.get("provider_message_id"),
                    1 if record.get("dry_run", True) else 0,
                    redact_secrets(record["error_message"]) if record.get("error_message") else None,
                    now,
                    now,
                ),
            )
        return nid

    def update_notification_status(
        self,
        *,
        status: str,
        notification_id: Optional[str] = None,
        provider_message_id: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        now = _utc_now()
        delivered_at = now if status == "delivered" else None
        with self.connect() as conn:
            if notification_id:
                conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, error_message = ?, delivered_at = COALESCE(?, delivered_at), updated_at = ?
                    WHERE notification_id = ?
                    """,
                    (status, redact_secrets(error_message) if error_message else None, delivered_at, now, notification_id),
                )
            elif provider_message_id:
                conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, error_message = ?, delivered_at = COALESCE(?, delivered_at), updated_at = ?
                    WHERE provider_message_id = ?
                    """,
                    (
                        status,
                        redact_secrets(error_message) if error_message else None,
                        delivered_at,
                        now,
                        provider_message_id,
                    ),
                )

    def list_notifications(self, job_id: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM notifications WHERE job_id = ? ORDER BY created_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM notifications ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------- Errors & Retries
    def record_error(
        self,
        *,
        component: str,
        error_type: str,
        message: str,
        job_id: Optional[str] = None,
        execution_id: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
        recoverable: bool = True,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO error_logs
                    (job_id, execution_id, component, error_type, message, details_json, recoverable, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    execution_id,
                    component,
                    error_type,
                    redact_secrets(message),
                    json.dumps(details, ensure_ascii=False) if details else None,
                    1 if recoverable else 0,
                    _utc_now(),
                ),
            )

    def list_errors(self, job_id: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM error_logs WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM error_logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def upsert_retry_state(
        self,
        retry_key: str,
        *,
        component: str,
        attempts: int,
        max_attempts: int,
        state: str,
        job_id: Optional[str] = None,
        next_retry_at: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO retry_states
                    (retry_key, job_id, component, attempts, max_attempts, next_retry_at, last_error, state, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    retry_key,
                    job_id,
                    component,
                    attempts,
                    max_attempts,
                    next_retry_at,
                    redact_secrets(last_error) if last_error else None,
                    state,
                    _utc_now(),
                ),
            )

    # -------------------------------------------------------- Selector Cache
    def get_cached_selectors(self, domain: str, adapter_key: str = "generic") -> Optional[dict[str, str]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT selectors_json FROM selector_cache WHERE domain = ? AND adapter_key = ?",
                (domain.lower(), adapter_key),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def save_cached_selectors(
        self, domain: str, selectors: dict[str, str], adapter_key: str = "generic", source: str = "generic"
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO selector_cache (domain, adapter_key, selectors_json, source, validated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (domain.lower(), adapter_key, json.dumps(selectors), source, _utc_now()),
            )

    # ------------------------------------------------------ CAPTCHA Sessions
    def record_captcha_session(
        self,
        *,
        session_id: str,
        job_id: str,
        execution_id: str,
        page_url: str,
        indicator_type: str,
        storage_state_path: Optional[str],
        expires_at: str,
        status: str = "awaiting_human",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO captcha_sessions
                    (session_id, job_id, execution_id, page_url, indicator_type, storage_state_path, status, detected_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    job_id,
                    execution_id,
                    page_url,
                    indicator_type,
                    storage_state_path,
                    status,
                    _utc_now(),
                    expires_at,
                ),
            )

    def resolve_captcha_session(self, session_id: str, status: str = "resolved") -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE captcha_sessions SET status = ?, resolved_at = ? WHERE session_id = ?",
                (status, _utc_now(), session_id),
            )

    def list_captcha_sessions(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM captcha_sessions WHERE status = ? ORDER BY detected_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM captcha_sessions ORDER BY detected_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    # ----------------------------------------------------- Dashboard Metrics
    def get_dashboard_metrics(self) -> dict[str, Any]:
        with self.connect() as conn:
            active_jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'active'").fetchone()[0]
            paused_jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('paused', 'attention_required')").fetchone()[0]
            pdfs_downloaded = conn.execute("SELECT COUNT(*) FROM downloaded_documents").fetchone()[0]
            matching_docs = conn.execute("SELECT COUNT(*) FROM pdf_analyses WHERE matched = 1").fetchone()[0]
            notifications_sent = conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE status IN ('accepted', 'delivered', 'dry_run')"
            ).fetchone()[0]
            failed_executions = conn.execute(
                "SELECT COUNT(*) FROM executions WHERE status = 'failed'"
            ).fetchone()[0]
            last_exec_row = conn.execute(
                "SELECT started_at FROM executions ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            next_run_row = conn.execute(
                "SELECT next_run_at FROM jobs WHERE next_run_at IS NOT NULL ORDER BY next_run_at ASC LIMIT 1"
            ).fetchone()
            llm = self.get_llm_usage_summary()
            return {
                "active_jobs": active_jobs,
                "paused_jobs": paused_jobs,
                "last_execution": last_exec_row[0] if last_exec_row else None,
                "next_scheduled_execution": next_run_row[0] if next_run_row else None,
                "pdfs_downloaded": pdfs_downloaded,
                "matching_documents": matching_docs,
                "notifications_sent": notifications_sent,
                "failed_executions": failed_executions,
                "llm_calls": llm["calls"],
                "llm_tokens": llm["tokens"],
                "llm_cost_usd": round(float(llm["cost_usd"]), 6),
            }
