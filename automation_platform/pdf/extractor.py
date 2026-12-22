"""PDF text extraction using PyMuPDF with Tesseract OCR fallback and Unicode support."""

from __future__ import annotations

import logging
import re
import shutil
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("automation_platform.pdf.extractor")

_WHITESPACE_RE = re.compile(r"[ \t\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


class PDFExtractionError(RuntimeError):
    """Raised when a PDF is invalid, corrupted, or exceeds processing timeout."""


@dataclass
class PageText:
    page_number: int  # 1-indexed
    raw_text: str
    normalized_text: str
    used_ocr: bool = False


@dataclass
class ExtractedDocument:
    file_path: str
    page_count: int
    pages: list[PageText] = field(default_factory=list)
    used_ocr: bool = False
    ocr_unavailable: bool = False
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def full_raw_text(self) -> str:
        return "\n\n".join(f"--- Page {p.page_number} ---\n{p.raw_text}" for p in self.pages)

    @property
    def full_normalized_text(self) -> str:
        return "\n\n".join(p.normalized_text for p in self.pages if p.normalized_text)


def normalize_unicode_text(text: str) -> str:
    """Normalize Unicode (preserving Gujarati/Hindi/Indic scripts) and collapse noise."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFC", text)
    norm = norm.replace("\r\n", "\n").replace("\r", "\n")
    norm = _WHITESPACE_RE.sub(" ", norm)
    lines = [line.strip() for line in norm.split("\n")]
    joined = "\n".join(lines)
    return _BLANK_LINES_RE.sub("\n\n", joined).strip()


def is_tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def _run_ocr_on_page(page: object, languages: str = "eng+guj+hin") -> str:
    """Render a PyMuPDF page to an image and run Tesseract OCR."""
    import io

    import pytesseract
    from PIL import Image

    pix = page.get_pixmap(dpi=200)  # type: ignore[attr-defined]
    img = Image.open(io.BytesIO(pix.tobytes("png")))
    try:
        return pytesseract.image_to_string(img, lang=languages)
    except pytesseract.TesseractError:
        # Fall back to English if requested language packs are absent
        return pytesseract.image_to_string(img, lang="eng")


def extract_pdf_text(
    pdf_path: Path | str,
    *,
    enable_ocr: bool = True,
    ocr_languages: str = "eng+guj+hin",
    ocr_min_chars_per_page: int = 40,
    timeout_seconds: int = 60,
) -> ExtractedDocument:
    """Validate and extract text from a PDF file using PyMuPDF + optional OCR fallback."""
    path = Path(pdf_path)
    if not path.exists() or not path.is_file():
        raise PDFExtractionError(f"PDF file not found: {path}")

    with path.open("rb") as handle:
        head = handle.read(1024)
    if b"%PDF-" not in head:
        raise PDFExtractionError("File does not have a valid %PDF- header")

    import pymupdf

    start = time.monotonic()
    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:
        raise PDFExtractionError(f"Corrupted or unreadable PDF: {exc}") from exc

    extracted = ExtractedDocument(
        file_path=str(path),
        page_count=len(doc),
        metadata={k: str(v) for k, v in (doc.metadata or {}).items() if v is not None},
    )
    tesseract_ok: Optional[bool] = None

    try:
        for idx, page in enumerate(doc):
            if time.monotonic() - start > timeout_seconds:
                raise PDFExtractionError(f"PDF extraction exceeded timeout of {timeout_seconds}s")
            raw = page.get_text("text") or ""
            used_ocr = False

            if enable_ocr and len(raw.strip()) < ocr_min_chars_per_page:
                if tesseract_ok is None:
                    tesseract_ok = is_tesseract_available()
                if tesseract_ok:
                    try:
                        ocr_text = _run_ocr_on_page(page, languages=ocr_languages)
                        if len(ocr_text.strip()) > len(raw.strip()):
                            raw = ocr_text
                            used_ocr = True
                            extracted.used_ocr = True
                    except Exception as exc:
                        logger.warning("OCR failed on page %s of %s: %s", idx + 1, path.name, exc)
                else:
                    extracted.ocr_unavailable = True

            extracted.pages.append(
                PageText(
                    page_number=idx + 1,
                    raw_text=raw,
                    normalized_text=normalize_unicode_text(raw),
                    used_ocr=used_ocr,
                )
            )
    finally:
        doc.close()

    return extracted
