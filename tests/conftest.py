"""Shared pytest fixtures: isolated DB/dirs, sample PDFs, and local HTTP fixture website."""

from __future__ import annotations

import functools
import http.server
import io
import socketserver
import threading
from pathlib import Path
from typing import Iterator

import pymupdf
import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from automation_platform.config import AppSettings
from automation_platform.db.repository import PlatformRepository


def make_text_pdf_bytes(pages: list[str]) -> bytes:
    """Create a valid PDF with deterministic extractable text using PyMuPDF."""
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 72), text, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


def make_unicode_pdf_bytes(text: str) -> bytes:
    """Create a PDF with Unicode text using ReportLab or PyMuPDF fallback."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.drawString(50, 720, text)
    c.save()
    return buf.getvalue()


def make_image_only_pdf_bytes() -> bytes:
    """Create a valid PDF containing only a drawn image (no embedded text layer)."""
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=200)
    rect = pymupdf.Rect(20, 20, 380, 180)
    page.draw_rect(rect, color=(0, 0, 0), fill=(0.95, 0.95, 0.95))
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture
def tmp_env(tmp_path: Path) -> tuple[AppSettings, PlatformRepository]:
    settings = AppSettings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "test.db",
        download_root=tmp_path / "data" / "downloads",
        allow_external_llm=False,
        whatsapp_live_send_enabled=False,
    )
    settings.ensure_dirs()
    repo = PlatformRepository(settings.db_path)
    return settings, repo


@pytest.fixture
def local_test_site(tmp_path: Path) -> Iterator[dict[str, object]]:
    """Spin up a local HTTP server hosting HTML search/pagination pages, PDFs, and CAPTCHA page."""
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    pdf_dir = site_dir / "files"
    pdf_dir.mkdir()

    recruitment_pdf = make_text_pdf_bytes(
        [
            "Official Recruitment Notification\n"
            "Registration No: REG-2026-4455\n"
            "Application Deadline: 31 Jan 2027\n"
            "Category: Examination & Recruitment\n"
            "Fee: Rs. 500",
            "Page 2 Appendix: Additional instructions for candidates.",
        ]
    )
    unrelated_pdf = make_text_pdf_bytes(
        ["Annual Park Maintenance Report\nNothing relevant to hiring here."]
    )
    (pdf_dir / "recruitment_2026.pdf").write_bytes(recruitment_pdf)
    (pdf_dir / "park_report.pdf").write_bytes(unrelated_pdf)
    (pdf_dir / "button_notice.pdf").write_bytes(recruitment_pdf)

    # Index page with search form pointing to /results_page1.html
    (site_dir / "index.html").write_text(
        """<!doctype html>
<html>
<head><title>Local Gov Portal</title></head>
<body>
  <h1>Document Portal</h1>
  <form action="/results_page1.html" method="get">
    <input type="search" name="q" placeholder="Search documents..." />
    <button type="submit">Search</button>
  </form>
</body>
</html>""",
        encoding="utf-8",
    )

    (site_dir / "results_page1.html").write_text(
        """<!doctype html>
<html>
<head><title>Search Results - Page 1</title></head>
<body>
  <main>
    <table>
      <tr>
        <td><a href="/files/recruitment_2026.pdf">Recruitment Notification 2026 PDF</a></td>
      </tr>
      <tr>
        <td><button data-download-url="/files/button_notice.pdf">Download Notice</button></td>
      </tr>
    </table>
    <a rel="next" href="/results_page2.html">Next</a>
  </main>
</body>
</html>""",
        encoding="utf-8",
    )

    (site_dir / "results_page2.html").write_text(
        """<!doctype html>
<html>
<head><title>Search Results - Page 2</title></head>
<body>
  <main>
    <table>
      <tr>
        <td><a href="/files/park_report.pdf">Park Maintenance Report PDF</a></td>
      </tr>
    </table>
  </main>
</body>
</html>""",
        encoding="utf-8",
    )

    (site_dir / "captcha.html").write_text(
        """<!doctype html>
<html>
<head><title>Security Check</title></head>
<body>
  <h1>Verify you are human</h1>
  <div class="g-recaptcha" data-sitekey="fake-test-key"></div>
</body>
</html>""",
        encoding="utf-8",
    )

    handler = functools.partial(
        _QuietHandler, directory=str(site_dir)
    )
    httpd = _ReusableTCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "base_url": f"http://127.0.0.1:{port}",
            "site_dir": site_dir,
            "recruitment_pdf": recruitment_pdf,
            "unrelated_pdf": unrelated_pdf,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        pass


class _ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
