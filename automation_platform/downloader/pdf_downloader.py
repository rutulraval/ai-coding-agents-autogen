"""Safe, concurrent PDF downloader with validation, deduplication, and conditional HTTP."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from automation_platform.config import DownloadConfig, JobConfig
from automation_platform.db.repository import PlatformRepository
from automation_platform.security import SecurityError, resolve_safe_path, sanitize_filename, validate_url

logger = logging.getLogger("automation_platform.downloader")

PDF_MAGIC = b"%PDF-"
_ACCEPTED_MIME_PREFIXES = (
    "application/pdf",
    "application/x-pdf",
    "application/octet-stream",
    "binary/octet-stream",
)


@dataclass
class DownloadCandidate:
    url: str
    source_url: str
    title: str = ""
    local_downloaded_path: Optional[str] = None


@dataclass
class DownloadResult:
    url: str
    status: str  # downloaded | duplicate | not_modified | skipped_limit | failed | rejected
    doc_id: Optional[str] = None
    file_path: Optional[Path] = None
    filename: Optional[str] = None
    file_size: int = 0
    sha256_hash: Optional[str] = None
    mime_type: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    error: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)


def validate_pdf_bytes(data: bytes, content_type: str = "", max_bytes: Optional[int] = None) -> tuple[bool, str]:
    """Validate MIME header, size cap, and %PDF- signature."""
    if not data:
        return False, "Empty file content"
    if max_bytes is not None and len(data) > max_bytes:
        return False, f"File size {len(data)} exceeds limit {max_bytes}"
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime and not any(mime.startswith(prefix) for prefix in _ACCEPTED_MIME_PREFIXES):
        return False, f"Unexpected MIME type: {mime!r}"
    header = data[:1024]
    if PDF_MAGIC not in header:
        return False, "Missing %PDF- signature"
    return True, "ok"


def sha256_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PDFDownloader:
    """Downloads, validates, deduplicates, and stores PDFs safely."""

    def __init__(self, repo: PlatformRepository, download_root: Path):
        self.repo = repo
        self.download_root = Path(download_root).resolve()
        self.download_root.mkdir(parents=True, exist_ok=True)

    def resolve_job_dir(self, job_id: str, download_cfg: DownloadConfig) -> Path:
        folder = download_cfg.destination_folder.strip()
        target = job_id if (not folder or folder == "default") else folder
        job_dir = resolve_safe_path(self.download_root, target)
        job_dir.mkdir(parents=True, exist_ok=True)
        return job_dir

    def enforce_retention(self, job_dir: Path, retention_days: int) -> int:
        """Delete files older than retention_days inside job_dir."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        removed = 0
        for path in job_dir.glob("*.pdf"):
            if not path.is_file():
                continue
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed

    def current_storage_bytes(self, job_dir: Path) -> int:
        return sum(p.stat().st_size for p in job_dir.glob("*.pdf") if p.is_file())

    async def download_batch(
        self,
        job_id: str,
        execution_id: str,
        job_config: JobConfig,
        candidates: list[DownloadCandidate],
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> list[DownloadResult]:
        dl_cfg = job_config.download
        beh = job_config.search_behavior
        job_dir = self.resolve_job_dir(job_id, dl_cfg)
        self.enforce_retention(job_dir, dl_cfg.retention_days)

        already_today = self.repo.count_downloads_today(job_id)
        remaining_today = max(0, beh.max_downloads_per_day - already_today)
        budget = min(beh.max_downloads_per_execution, remaining_today)
        if budget <= 0:
            return [
                DownloadResult(url=c.url, status="skipped_limit", error="Daily or execution download limit reached")
                for c in candidates
            ]

        sem = asyncio.Semaphore(dl_cfg.max_concurrent_downloads)
        results: list[DownloadResult] = []
        accepted_count = 0
        lock = asyncio.Lock()

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=dl_cfg.request_timeout_seconds,
            transport=transport,
            headers={"User-Agent": "AutoGenDocumentPlatform/1.0 (+deterministic-fetcher)"},
        ) as client:

            async def _worker(candidate: DownloadCandidate) -> DownloadResult:
                nonlocal accepted_count
                async with sem:
                    async with lock:
                        if accepted_count >= budget:
                            return DownloadResult(
                                url=candidate.url,
                                status="skipped_limit",
                                error="Execution/daily download limit reached",
                            )
                        accepted_count += 1
                    res = await self._download_one(
                        client=client,
                        job_id=job_id,
                        execution_id=execution_id,
                        job_config=job_config,
                        job_dir=job_dir,
                        candidate=candidate,
                    )
                    if res.status in {"duplicate", "not_modified", "failed", "rejected"}:
                        async with lock:
                            accepted_count = max(0, accepted_count - 1)
                    return res

            tasks = [asyncio.create_task(_worker(c)) for c in candidates]
            results = list(await asyncio.gather(*tasks))

        return results

    async def _download_one(
        self,
        *,
        client: httpx.AsyncClient,
        job_id: str,
        execution_id: str,
        job_config: JobConfig,
        job_dir: Path,
        candidate: DownloadCandidate,
    ) -> DownloadResult:
        dl_cfg = job_config.download
        web = job_config.website
        max_bytes = int(dl_cfg.max_pdf_size_mb * 1024 * 1024)
        max_storage = int(dl_cfg.max_total_storage_mb * 1024 * 1024)

        # Ingest pre-downloaded file captured via Playwright JS download event
        if candidate.local_downloaded_path and Path(candidate.local_downloaded_path).exists():
            src = Path(candidate.local_downloaded_path)
            data = src.read_bytes()
            return self._store_validated_bytes(
                data=data,
                content_type="application/pdf",
                etag=None,
                last_modified=None,
                job_id=job_id,
                execution_id=execution_id,
                job_config=job_config,
                job_dir=job_dir,
                candidate=candidate,
                max_bytes=max_bytes,
                max_storage=max_storage,
            )

        try:
            url = validate_url(
                candidate.url,
                allowed_domains=web.allowed_domains or None,
                allow_local=web.allow_local_urls,
            )
        except SecurityError as exc:
            return DownloadResult(url=candidate.url, status="rejected", error=str(exc))

        # Check existing metadata for conditional HTTP request
        existing_url_doc = self.repo.find_document_by_url(job_id, url)
        headers: dict[str, str] = {}
        if existing_url_doc and job_config.search_behavior.skip_previously_processed:
            if existing_url_doc.get("etag"):
                headers["If-None-Match"] = existing_url_doc["etag"]
            if existing_url_doc.get("last_modified"):
                headers["If-Modified-Since"] = existing_url_doc["last_modified"]

        last_error = ""
        for attempt in range(dl_cfg.download_retries + 1):
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 304 and existing_url_doc:
                    return DownloadResult(
                        url=url,
                        status="not_modified",
                        doc_id=existing_url_doc["doc_id"],
                        file_path=Path(existing_url_doc["file_path"]),
                        filename=existing_url_doc["filename"],
                        file_size=existing_url_doc["file_size"],
                        sha256_hash=existing_url_doc["sha256_hash"],
                    )
                if resp.status_code >= 500 or resp.status_code == 429:
                    last_error = f"HTTP {resp.status_code}"
                    if attempt < dl_cfg.download_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue
                    return DownloadResult(url=url, status="failed", error=last_error)
                if resp.status_code >= 400:
                    return DownloadResult(url=url, status="failed", error=f"HTTP {resp.status_code}")

                content_type = resp.headers.get("content-type", "")
                content_length = resp.headers.get("content-length")
                if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                    return DownloadResult(url=url, status="rejected", error="Content-Length exceeds max_pdf_size_mb")

                return self._store_validated_bytes(
                    data=resp.content,
                    content_type=content_type,
                    etag=resp.headers.get("etag"),
                    last_modified=resp.headers.get("last-modified"),
                    job_id=job_id,
                    execution_id=execution_id,
                    job_config=job_config,
                    job_dir=job_dir,
                    candidate=DownloadCandidate(url=str(resp.url), source_url=candidate.source_url, title=candidate.title),
                    max_bytes=max_bytes,
                    max_storage=max_storage,
                )
            except (httpx.HTTPError, OSError) as exc:
                last_error = str(exc)
                if attempt < dl_cfg.download_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue

        self.repo.record_error(
            component="downloader",
            error_type="download_failed",
            message=f"Failed to download {url}: {last_error}",
            job_id=job_id,
            execution_id=execution_id,
        )
        return DownloadResult(url=url, status="failed", error=last_error)

    def _store_validated_bytes(
        self,
        *,
        data: bytes,
        content_type: str,
        etag: Optional[str],
        last_modified: Optional[str],
        job_id: str,
        execution_id: str,
        job_config: JobConfig,
        job_dir: Path,
        candidate: DownloadCandidate,
        max_bytes: int,
        max_storage: int,
    ) -> DownloadResult:
        dl_cfg = job_config.download
        ok, reason = validate_pdf_bytes(data, content_type=content_type, max_bytes=max_bytes)
        if not ok:
            return DownloadResult(url=candidate.url, status="rejected", error=reason)

        digest = sha256_digest(data)
        if dl_cfg.duplicate_detection:
            dup = self.repo.find_document_by_hash(job_id, digest)
            if dup and not dl_cfg.overwrite_existing:
                return DownloadResult(
                    url=candidate.url,
                    status="duplicate",
                    doc_id=dup["doc_id"],
                    file_path=Path(dup["file_path"]),
                    filename=dup["filename"],
                    file_size=dup["file_size"],
                    sha256_hash=digest,
                )

        if self.current_storage_bytes(job_dir) + len(data) > max_storage:
            return DownloadResult(url=candidate.url, status="rejected", error="Job storage quota exceeded")

        raw_name = Path(urlparse(candidate.url).path).name or candidate.title or "document.pdf"
        stem = sanitize_filename(raw_name, default_ext=".pdf").removesuffix(".pdf")
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        formatted = dl_cfg.filename_template.format(
            date=today,
            sha8=digest[:8],
            stem=stem,
            job_id=job_id,
        )
        filename = sanitize_filename(formatted, default_ext=".pdf")
        target = resolve_safe_path(job_dir, filename)

        if target.exists() and not dl_cfg.overwrite_existing:
            filename = sanitize_filename(f"{stem}_{digest[:8]}_{uuid.uuid4().hex[:4]}.pdf")
            target = resolve_safe_path(job_dir, filename)

        # Atomic write in destination directory
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".pdf", dir=str(job_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        # Clean up temporary Playwright file if ingested
        if candidate.local_downloaded_path:
            try:
                tmp_path = Path(candidate.local_downloaded_path)
                if tmp_path.exists() and tmp_path.resolve() != target.resolve():
                    shutil.move(str(tmp_path), str(tmp_path)) if False else tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

        now = datetime.now(timezone.utc).isoformat()
        source_website = urlparse(candidate.source_url or candidate.url).hostname or "unknown"
        meta = {
            "job_id": job_id,
            "execution_id": execution_id,
            "source_website": source_website,
            "source_url": candidate.source_url,
            "document_url": candidate.url,
            "filename": filename,
            "file_path": str(target),
            "file_size": len(data),
            "sha256_hash": digest,
            "mime_type": (content_type.split(";")[0].strip().lower() if content_type else "application/pdf"),
            "etag": etag,
            "last_modified": last_modified,
            "processing_status": "downloaded",
            "downloaded_at": now,
        }
        doc_id = self.repo.record_document(meta)
        return DownloadResult(
            url=candidate.url,
            status="downloaded",
            doc_id=doc_id,
            file_path=target,
            filename=filename,
            file_size=len(data),
            sha256_hash=digest,
            mime_type=meta["mime_type"],
            etag=etag,
            last_modified=last_modified,
            meta=meta,
        )
