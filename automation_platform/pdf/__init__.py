"""PDF extraction, deterministic matching, and analysis pipeline."""

from automation_platform.pdf.analyzer import (
    AnalysisOutcome,
    PDFAnalyzer,
    compute_analysis_config_hash,
    validate_structured_llm_output,
)
from automation_platform.pdf.extractor import (
    ExtractedDocument,
    PDFExtractionError,
    PageText,
    extract_pdf_text,
    normalize_unicode_text,
)
from automation_platform.pdf.matcher import DeterministicMatchResult, run_deterministic_match

__all__ = [
    "AnalysisOutcome",
    "DeterministicMatchResult",
    "ExtractedDocument",
    "PDFAnalyzer",
    "PDFExtractionError",
    "PageText",
    "compute_analysis_config_hash",
    "extract_pdf_text",
    "normalize_unicode_text",
    "run_deterministic_match",
    "validate_structured_llm_output",
]
