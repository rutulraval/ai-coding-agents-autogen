"""Security utilities: URL/SSRF validation, safe paths, filename sanitization, secret redaction."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlparse

_ALLOWED_SCHEMES = {"http", "https"}
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE),
    re.compile(r"(sk-[A-Za-z0-9\-_]{10,})"),
    re.compile(r"(tvly-[A-Za-z0-9\-_]{8,})"),
    re.compile(r"(AIza[A-Za-z0-9\-_]{20,})"),
    re.compile(r"(EAA[A-Za-z0-9]{15,})"),
    re.compile(r"((?:api[_-]?key|access[_-]?token|secret|password)\s*[=:]\s*)([^\s\"',;&]+)", re.IGNORECASE),
]

_UNTRUSTED_START = "<<<UNTRUSTED_DOCUMENT_CONTENT_START>>>"
_UNTRUSTED_END = "<<<UNTRUSTED_DOCUMENT_CONTENT_END>>>"


class SecurityError(ValueError):
    """Raised when input violates security policy (SSRF, traversal, unsafe scheme)."""


def validate_url(
    url: str,
    *,
    allowed_domains: Optional[Iterable[str]] = None,
    allow_local: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate URL scheme, host, SSRF boundaries, and optional domain allowlist."""
    if not url or not isinstance(url, str):
        raise SecurityError("URL must be a non-empty string")
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        raise SecurityError(f"Disallowed URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise SecurityError("URL must contain a valid hostname")
    if parsed.username or parsed.password:
        raise SecurityError("Credentials embedded in URL are not permitted")

    host = parsed.hostname.lower().strip(".")
    if host in {"metadata.google.internal", "metadata.goog"}:
        raise SecurityError("Access to cloud metadata endpoints is forbidden")

    if not allow_local:
        if host in {"localhost"} or host.endswith(".local") or host.endswith(".internal"):
            raise SecurityError(f"Local/internal host {host!r} is blocked by SSRF policy")
        _check_ip_literal(host)
        if resolve_dns:
            _check_resolved_ips(host)

    if allowed_domains:
        normalized = [d.lower().strip().lstrip(".").strip(".") for d in allowed_domains if d.strip()]
        if normalized and not any(host == d or host.endswith(f".{d}") for d in normalized):
            raise SecurityError(f"Domain {host!r} is not in allowed_domains: {normalized}")

    return cleaned


def _check_ip_literal(host: str) -> None:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    _assert_public_ip(ip, host)


def _check_resolved_ips(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        _assert_public_ip(ip, host)


def _assert_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> None:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise SecurityError(f"Non-public IP {ip} for host {host!r} is blocked by SSRF policy")


def sanitize_filename(name: str, *, default_ext: str = ".pdf", max_length: int = 120) -> str:
    """Convert an untrusted filename into a safe single-component filename."""
    base = Path(name or "document").name
    base = base.replace("\x00", "").replace("..", "_")
    stem, ext = os.path.splitext(base)
    stem = _FILENAME_SAFE_RE.sub("_", stem).strip("._-") or "document"
    ext = _FILENAME_SAFE_RE.sub("", ext).lower()
    if not ext or ext not in {".pdf", ".txt", ".json", ".png", ".jpg", ".jpeg"}:
        ext = default_ext
    allowed_stem = max(1, max_length - len(ext))
    return f"{stem[:allowed_stem]}{ext}"


def resolve_safe_path(root_dir: Path | str, relative_or_target: Path | str) -> Path:
    """Ensure target path stays strictly inside root_dir (prevents path traversal)."""
    root = Path(root_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    raw = Path(relative_or_target)
    candidate = raw.expanduser().resolve() if raw.is_absolute() else (root / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise SecurityError(f"Path {candidate} escapes allowed directory {root}") from exc
    return candidate


def redact_secrets(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Redact API keys, tokens, bearer headers, and known secret values from text."""
    if not text:
        return text
    result = str(text)
    if extra_secrets:
        for secret in extra_secrets:
            if secret and len(secret) >= 6:
                result = result.replace(secret, "[REDACTED]")
    for env_key in (
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "TAVILY_API_KEY",
        "CUSTOM_LLM_API_KEY",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_WEBHOOK_VERIFY_TOKEN",
    ):
        val = os.getenv(env_key, "").strip()
        if val and len(val) >= 6:
            result = result.replace(val, "[REDACTED]")
    result = _SECRET_PATTERNS[0].sub(r"\1[REDACTED]", result)
    result = _SECRET_PATTERNS[1].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[2].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[3].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[4].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[5].sub(r"\1[REDACTED]", result)
    return result


def wrap_untrusted_content(text: str) -> str:
    """Wrap website/PDF text in explicit boundary delimiters before LLM calls."""
    cleaned = text.replace(_UNTRUSTED_START, "[STRIPPED_MARKER]").replace(_UNTRUSTED_END, "[STRIPPED_MARKER]")
    return f"{_UNTRUSTED_START}\n{cleaned}\n{_UNTRUSTED_END}"


def safe_regex_search(pattern: str, text: str, max_pattern_length: int = 200) -> list[str]:
    """Validate and apply a user-supplied regex safely."""
    if not pattern or len(pattern) > max_pattern_length:
        raise ValueError(f"Regex pattern must be between 1 and {max_pattern_length} characters")
    compiled = re.compile(pattern, re.IGNORECASE | re.UNICODE)
    matches = compiled.findall(text)
    flat: list[str] = []
    for item in matches[:50]:
        if isinstance(item, tuple):
            flat.append(" ".join(str(part) for part in item if part).strip())
        else:
            flat.append(str(item).strip())
    return [m for m in flat if m]
