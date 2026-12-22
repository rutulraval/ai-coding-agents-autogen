"""Tests for PDF downloading, validation, deduplication, conditional HTTP, extraction, OCR, and matching."""

from __future__ import annotations

import httpx
import pytest

from automation_platform.config import (
    DownloadConfig,
    JobConfig,
    MatchLogic,
    PDFAnalysisConfig,
    WebsiteConfig,
)
from automation_platform.downloader.pdf_downloader import DownloadCandidate, PDFDownloader, validate_pdf_bytes
from automation_platform.pdf.analyzer import PDFAnalyzer
from automation_platform.pdf.extractor import PDFExtractionError, extract_pdf_text, normalize_unicode_text
from automation_platform.pdf.matcher import run_deterministic_match
from tests.conftest import make_image_only_pdf_bytes, make_text_pdf_bytes


def test_validate_pdf_bytes():
    pdf = make_text_pdf_bytes(["Hello PDF"])
    assert validate_pdf_bytes(pdf, "application/pdf")[0] is True
    assert validate_pdf_bytes(b"<html>not a pdf</html>", "text/html")[0] is False
    assert validate_pdf_bytes(pdf, "application/pdf", max_bytes=10)[0] is False


@pytest.mark.asyncio
async def test_downloader_dedup_conditional_http_and_failures(tmp_env):
    settings, repo = tmp_env
    cfg = JobConfig(
        website=WebsiteConfig(job_name="DL Job", website_url="https://example.gov", allow_local_urls=True),
        download=DownloadConfig(duplicate_detection=True, download_retries=1),
    )
    job = repo.create_job(cfg)
    jid = job["job_id"]
    eid = repo.create_execution(jid)
    pdf_bytes = make_text_pdf_bytes(["Recruitment Notification"])

    seen_if_none_match: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/doc1.pdf":
            inm = request.headers.get("if-none-match")
            seen_if_none_match.append(inm)
            if inm == '"etag-1"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf", "ETag": '"etag-1"'},
            )
        if request.url.path == "/dup.pdf":
            return httpx.Response(200, content=pdf_bytes, headers={"Content-Type": "application/pdf"})
        if request.url.path == "/corrupt.pdf":
            return httpx.Response(200, content=b"NOT_A_PDF", headers={"Content-Type": "application/pdf"})
        return httpx.Response(404)

    downloader = PDFDownloader(repo=repo, download_root=settings.download_root)
    transport = httpx.MockTransport(handler)
    results = await downloader.download_batch(
        jid,
        eid,
        cfg,
        [
            DownloadCandidate(url="https://example.gov/doc1.pdf", source_url="https://example.gov"),
            DownloadCandidate(url="https://example.gov/dup.pdf", source_url="https://example.gov"),
            DownloadCandidate(url="https://example.gov/corrupt.pdf", source_url="https://example.gov"),
            DownloadCandidate(url="https://example.gov/missing.pdf", source_url="https://example.gov"),
        ],
        transport=transport,
    )
    statuses = {r.url.rsplit("/", 1)[-1]: r.status for r in results}
    assert statuses["doc1.pdf"] == "downloaded"
    assert statuses["dup.pdf"] in {"downloaded", "duplicate"}
    # Run again to verify conditional HTTP 304 and SHA-256 dedup
    results2 = await downloader.download_batch(
        jid,
        eid,
        cfg,
        [DownloadCandidate(url="https://example.gov/doc1.pdf", source_url="https://example.gov")],
        transport=transport,
    )
    assert results2[0].status == "not_modified"
    assert seen_if_none_match[-1] == '"etag-1"'
    assert statuses["corrupt.pdf"] == "rejected"
    assert statuses["missing.pdf"] == "failed"


def test_corrupted_pdf_and_unicode_normalization(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4\nGARBAGE_CORRUPT")
    with pytest.raises(PDFExtractionError):
        extract_pdf_text(bad)

    guj = "ભરતી જાહેરનામું  અંતિમ તારીખ   31/01/2027"
    hin = "भर्ती अधिसूचना   अंतिम तिथि 31/01/2027"
    assert "ભરતી જાહેરનામું" in normalize_unicode_text(guj)
    assert "भर्ती अधिसूचना" in normalize_unicode_text(hin)


def test_ocr_fallback_triggered_for_image_pdf(tmp_path, monkeypatch):
    img_pdf = tmp_path / "scanned.pdf"
    img_pdf.write_bytes(make_image_only_pdf_bytes())

    monkeypatch.setattr("automation_platform.pdf.extractor.is_tesseract_available", lambda: True)
    monkeypatch.setattr(
        "automation_platform.pdf.extractor._run_ocr_on_page",
        lambda page, languages="eng+guj+hin": "Recruitment Notification Registration No: OCR-9988 Deadline: 15 Feb 2027",
    )
    doc = extract_pdf_text(img_pdf, enable_ocr=True, ocr_min_chars_per_page=40)
    assert doc.used_ocr is True
    assert "OCR-9988" in doc.full_normalized_text


def test_deterministic_matching_and_structured_extraction(tmp_path):
    pdf_file = tmp_path / "notice.pdf"
    pdf_file.write_bytes(
        make_text_pdf_bytes(
            [
                "Recruitment Notification 2026\n"
                "Registration No: GJ-2026-778\n"
                "Last Date: 28 Feb 2027\n"
                "Fees: INR 250",
                "Syllabus details for Examination.",
            ]
        )
    )
    doc = extract_pdf_text(pdf_file, enable_ocr=False)
    rules_all = PDFAnalysisConfig(
        keywords_to_find=["Recruitment", "Examination"],
        exact_phrases=["Recruitment Notification"],
        match_logic=MatchLogic.ALL,
        regex_extractors={"custom_code": r"GJ-\d{4}-\d+"},
    )
    res = run_deterministic_match(doc, rules_all)
    assert res.matched is True
    assert res.relevant_pages == [1, 2]
    assert "GJ-2026-778" in res.extracted_fields["custom_code"]
    assert "GJ-2026-778" in res.extracted_fields["registration_numbers"]
    assert res.extracted_fields["deadlines"] != "Not found"

    rules_excluded = PDFAnalysisConfig(keywords_to_find=["Recruitment"], excluded_information=["Syllabus"])
    assert run_deterministic_match(doc, rules_excluded).matched is False


@pytest.mark.asyncio
async def test_analyzer_caching_and_no_llm_when_disabled(tmp_env, tmp_path):
    settings, repo = tmp_env
    cfg = JobConfig(
        website=WebsiteConfig(job_name="Cache Job", website_url="https://example.gov"),
        pdf_analysis=PDFAnalysisConfig(keywords_to_find=["Recruitment"], enable_llm_analysis=False),
    )
    job = repo.create_job(cfg)
    pdf_file = tmp_path / "sample.pdf"
    pdf_bytes = make_text_pdf_bytes(["Recruitment notice page 1"])
    pdf_file.write_bytes(pdf_bytes)
    doc_id = repo.record_document(
        {
            "job_id": job["job_id"],
            "source_website": "example.gov",
            "source_url": "https://example.gov",
            "document_url": "https://example.gov/sample.pdf",
            "filename": "sample.pdf",
            "file_path": str(pdf_file),
            "file_size": len(pdf_bytes),
            "sha256_hash": "a" * 64,
        }
    )
    analyzer = PDFAnalyzer(repo=repo, extracted_text_dir=settings.data_dir / "text")
    first = await analyzer.analyze_document(
        doc_id=doc_id, job_id=job["job_id"], execution_id="e1", file_path=pdf_file, sha256_hash="a" * 64, job_config=cfg
    )
    second = await analyzer.analyze_document(
        doc_id=doc_id, job_id=job["job_id"], execution_id="e2", file_path=pdf_file, sha256_hash="a" * 64, job_config=cfg
    )
    assert first.matched is True and first.from_cache is False and first.used_llm is False
    assert second.from_cache is True
