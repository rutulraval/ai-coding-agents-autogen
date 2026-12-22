"""Deterministic keyword, phrase, and structured field matching for extracted PDFs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from automation_platform.config import MatchLogic, PDFAnalysisConfig
from automation_platform.pdf.extractor import ExtractedDocument
from automation_platform.security import safe_regex_search

_DATE_RE = re.compile(
    r"\b(?:\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{4}[-/]\d{1,2}[-/]\d{1,2}|"
    r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{2,4})\b",
    re.IGNORECASE,
)
_DEADLINE_LINE_RE = re.compile(
    r"(?:deadline|last\s+date|closing\s+date|due\s+date|submission\s+date|અંતિમ\s+તારીખ|अंतिम\s+तिथि)[^\n]{0,120}",
    re.IGNORECASE | re.UNICODE,
)
_REG_NO_RE = re.compile(
    r"(?:reg(?:istration)?\.?\s*(?:no|number|#)|advt\.?\s*(?:no|#)|ref(?:erence)?\.?\s*(?:no|#)|circular\s*(?:no|#))"
    r"[\s:.-]*([A-Z0-9][A-Z0-9/\-_.]{2,40})",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(r"(?:Rs\.?|INR|USD|\$|£|₹)\s*[\d,]+(?:\.\d{1,2})?", re.IGNORECASE)


@dataclass
class PageCitation:
    page_number: int
    matched_terms: list[str]
    excerpt: str


@dataclass
class DeterministicMatchResult:
    matched: bool
    matched_keywords: list[str] = field(default_factory=list)
    matched_phrases: list[str] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)
    excluded_hits: list[str] = field(default_factory=list)
    relevant_pages: list[int] = field(default_factory=list)
    page_citations: list[PageCitation] = field(default_factory=list)
    extracted_fields: dict[str, list[str] | str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "matched": self.matched,
            "matched_keywords": self.matched_keywords,
            "matched_phrases": self.matched_phrases,
            "missing_required": self.missing_required,
            "excluded_hits": self.excluded_hits,
            "relevant_pages": self.relevant_pages,
            "page_citations": [
                {
                    "page_number": c.page_number,
                    "matched_terms": c.matched_terms,
                    "excerpt": c.excerpt,
                }
                for c in self.page_citations
            ],
            "extracted_fields": self.extracted_fields,
        }


def _excerpt_around(text: str, term: str, radius: int = 120) -> str:
    idx = text.casefold().find(term.casefold())
    if idx < 0:
        return text[: radius * 2].strip()
    start = max(0, idx - radius)
    end = min(len(text), idx + len(term) + radius)
    return text[start:end].replace("\n", " ").strip()


def run_deterministic_match(doc: ExtractedDocument, rules: PDFAnalysisConfig) -> DeterministicMatchResult:
    """Match configured rules and extract structured fields without calling an LLM."""
    full_text = doc.full_normalized_text
    full_cf = full_text.casefold()

    matched_keywords = [kw for kw in rules.keywords_to_find if kw.casefold() in full_cf]
    matched_phrases = [ph for ph in rules.exact_phrases if ph.casefold() in full_cf]
    missing_required = [req for req in rules.required_information if req.casefold() not in full_cf]
    excluded_hits = [exc for exc in rules.excluded_information if exc.casefold() in full_cf]

    has_positive_rules = bool(rules.keywords_to_find or rules.exact_phrases)
    if excluded_hits:
        matched = False
    elif not has_positive_rules:
        matched = not missing_required
    elif rules.match_logic == MatchLogic.ALL:
        matched = (
            len(matched_keywords) == len(rules.keywords_to_find)
            and len(matched_phrases) == len(rules.exact_phrases)
            and not missing_required
        )
    else:  # ANY (or default expression fallback)
        matched = bool(matched_keywords or matched_phrases) and not missing_required

    # Identify relevant pages and excerpts
    search_terms = list(dict.fromkeys(rules.exact_phrases + rules.keywords_to_find))
    relevant_pages: list[int] = []
    citations: list[PageCitation] = []
    for page in doc.pages:
        page_cf = page.normalized_text.casefold()
        hits = [term for term in search_terms if term.casefold() in page_cf]
        if hits:
            relevant_pages.append(page.page_number)
            citations.append(
                PageCitation(
                    page_number=page.page_number,
                    matched_terms=hits,
                    excerpt=_excerpt_around(page.normalized_text, hits[0]),
                )
            )

    # Deterministic structured field extraction
    dates = list(dict.fromkeys(_DATE_RE.findall(full_text)))[:20]
    deadline_lines = [m.group(0).strip() for m in _DEADLINE_LINE_RE.finditer(full_text)][:10]
    reg_nos = list(dict.fromkeys(_REG_NO_RE.findall(full_text)))[:20]
    amounts = list(dict.fromkeys(_AMOUNT_RE.findall(full_text)))[:20]

    fields: dict[str, list[str] | str] = {
        "dates": dates if dates else "Not found",
        "deadlines": deadline_lines if deadline_lines else "Not found",
        "registration_numbers": reg_nos if reg_nos else "Not found",
        "amounts": amounts if amounts else "Not found",
    }

    for field_name, pattern in rules.regex_extractors.items():
        try:
            hits = safe_regex_search(pattern, full_text)
            fields[field_name] = list(dict.fromkeys(hits)) if hits else "Not found"
        except Exception:
            fields[field_name] = "Not found"

    return DeterministicMatchResult(
        matched=matched,
        matched_keywords=matched_keywords,
        matched_phrases=matched_phrases,
        missing_required=missing_required,
        excluded_hits=excluded_hits,
        relevant_pages=relevant_pages,
        page_citations=citations,
        extracted_fields=fields,
    )
