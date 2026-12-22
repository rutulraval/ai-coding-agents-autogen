"""Versioned SQLite schema migrations for the automation platform."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "initial_schema",
        [
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                website_url TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                status TEXT NOT NULL DEFAULT 'active',
                config_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_run_at TEXT,
                next_run_at TEXT,
                total_executions INTEGER NOT NULL DEFAULT 0
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS executions (
                execution_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                status TEXT NOT NULL,
                trigger_type TEXT NOT NULL DEFAULT 'manual',
                started_at TEXT NOT NULL,
                finished_at TEXT,
                pages_visited INTEGER NOT NULL DEFAULT 0,
                search_results_count INTEGER NOT NULL DEFAULT 0,
                pdfs_discovered INTEGER NOT NULL DEFAULT 0,
                pdfs_downloaded INTEGER NOT NULL DEFAULT 0,
                pdfs_skipped_duplicate INTEGER NOT NULL DEFAULT 0,
                matching_documents INTEGER NOT NULL DEFAULT 0,
                notifications_queued INTEGER NOT NULL DEFAULT 0,
                llm_calls INTEGER NOT NULL DEFAULT 0,
                llm_tokens INTEGER NOT NULL DEFAULT 0,
                llm_cost_usd REAL NOT NULL DEFAULT 0.0,
                checkpoint_json TEXT,
                error_summary TEXT,
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS search_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                execution_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                source_url TEXT NOT NULL,
                title TEXT,
                snippet TEXT,
                result_url TEXT NOT NULL,
                is_pdf_candidate INTEGER NOT NULL DEFAULT 0,
                discovered_at TEXT NOT NULL,
                UNIQUE(execution_id, result_url),
                FOREIGN KEY (execution_id) REFERENCES executions(execution_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS downloaded_documents (
                doc_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                execution_id TEXT,
                source_website TEXT NOT NULL,
                source_url TEXT NOT NULL,
                document_url TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                sha256_hash TEXT NOT NULL,
                mime_type TEXT NOT NULL DEFAULT 'application/pdf',
                etag TEXT,
                last_modified TEXT,
                processing_status TEXT NOT NULL DEFAULT 'downloaded',
                downloaded_at TEXT NOT NULL,
                UNIQUE(job_id, sha256_hash),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS pdf_analyses (
                analysis_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                execution_id TEXT,
                sha256_hash TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                matched INTEGER NOT NULL DEFAULT 0,
                used_ocr INTEGER NOT NULL DEFAULT 0,
                used_llm INTEGER NOT NULL DEFAULT 0,
                llm_provider TEXT,
                llm_model TEXT,
                extracted_text_path TEXT,
                deterministic_findings_json TEXT NOT NULL,
                llm_findings_json TEXT,
                page_citations_json TEXT NOT NULL,
                confidence TEXT NOT NULL DEFAULT 'deterministic',
                needs_review INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(sha256_hash, config_hash),
                FOREIGN KEY (doc_id) REFERENCES downloaded_documents(doc_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                execution_id TEXT,
                job_id TEXT,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                error_code TEXT,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS provider_health (
                provider TEXT PRIMARY KEY,
                healthy INTEGER NOT NULL DEFAULT 1,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                cooldown_until TEXT,
                last_error TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS notifications (
                notification_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                job_id TEXT NOT NULL,
                execution_id TEXT,
                notification_type TEXT NOT NULL,
                recipient TEXT NOT NULL,
                language TEXT NOT NULL DEFAULT 'English',
                template_name TEXT,
                payload_json TEXT NOT NULL,
                message_text TEXT NOT NULL,
                status TEXT NOT NULL,
                provider_message_id TEXT,
                dry_run INTEGER NOT NULL DEFAULT 1,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS error_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT,
                execution_id TEXT,
                component TEXT NOT NULL,
                error_type TEXT NOT NULL,
                message TEXT NOT NULL,
                details_json TEXT,
                recoverable INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS retry_states (
                retry_key TEXT PRIMARY KEY,
                job_id TEXT,
                component TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                next_retry_at TEXT,
                last_error TEXT,
                state TEXT NOT NULL DEFAULT 'pending',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS selector_cache (
                domain TEXT NOT NULL,
                adapter_key TEXT NOT NULL,
                selectors_json TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'generic',
                validated_at TEXT NOT NULL,
                PRIMARY KEY (domain, adapter_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS captcha_sessions (
                session_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                execution_id TEXT NOT NULL,
                page_url TEXT NOT NULL,
                indicator_type TEXT NOT NULL,
                storage_state_path TEXT,
                status TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                resolved_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_executions_job_started ON executions(job_id, started_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_docs_job_date ON downloaded_documents(job_id, downloaded_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_docs_url ON downloaded_documents(document_url)",
            "CREATE INDEX IF NOT EXISTS idx_notifications_job ON notifications(job_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_errors_job ON error_logs(job_id, created_at DESC)",
        ],
    ),
]


def apply_migrations(conn: sqlite3.Connection) -> list[int]:
    """Apply all pending migrations idempotently and return applied version numbers."""
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    existing = {
        row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    applied: list[int] = []
    now = datetime.now(timezone.utc).isoformat()
    for version, name, statements in MIGRATIONS:
        if version in existing:
            continue
        with conn:
            for sql in statements:
                conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, now),
            )
        applied.append(version)
    return applied
