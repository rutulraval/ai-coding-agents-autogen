"""Reusable website adapter registry and selector caching.

Prefers deterministic selectors and site-specific adapters over LLM calls.
Validated selectors are persisted in SQLite (`selector_cache`) so sites are
not repeatedly rediscovered.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

from automation_platform.db.repository import PlatformRepository


@dataclass
class SiteSelectors:
    search_input: list[str] = field(
        default_factory=lambda: [
            "input[type='search']",
            "input[name*='search' i]",
            "input[name*='query' i]",
            "input[name='q']",
            "input[id*='search' i]",
            "input[placeholder*='search' i]",
        ]
    )
    search_submit: list[str] = field(
        default_factory=lambda: [
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('Search')",
            "button:has-text('Find')",
            "button:has-text('Go')",
        ]
    )
    result_links: list[str] = field(
        default_factory=lambda: [
            "main a[href]",
            "article a[href]",
            "table a[href]",
            ".results a[href]",
            ".search-results a[href]",
            "a[href]",
        ]
    )
    next_page: list[str] = field(
        default_factory=lambda: [
            "a[rel='next']",
            "a.next",
            "button.next",
            "a:has-text('Next')",
            "button:has-text('Next')",
            "a[aria-label*='Next' i]",
            "button[aria-label*='Next' i]",
        ]
    )
    download_buttons: list[str] = field(
        default_factory=lambda: [
            "button[data-download-url]",
            "button:has-text('Download PDF')",
            "button:has-text('Download')",
            "a[download]",
            "a[href*='.pdf' i]",
        ]
    )
    login_username: list[str] = field(
        default_factory=lambda: [
            "input[type='email']",
            "input[name*='user' i]",
            "input[name*='email' i]",
            "input[id*='user' i]",
        ]
    )
    login_password: list[str] = field(
        default_factory=lambda: ["input[type='password']"]
    )
    login_submit: list[str] = field(
        default_factory=lambda: [
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('Sign in')",
            "button:has-text('Login')",
        ]
    )


class SiteAdapter:
    """Base adapter describing deterministic selector strategy for a site."""

    name: str = "generic"

    def get_selectors(self, overrides: Optional[dict[str, str]] = None) -> SiteSelectors:
        selectors = SiteSelectors()
        if overrides:
            for key, value in overrides.items():
                if value and hasattr(selectors, key):
                    current = list(getattr(selectors, key))
                    setattr(selectors, key, [value] + [c for c in current if c != value])
        return selectors


class GovPortalAdapter(SiteAdapter):
    """Common pattern for government circular/tender/recruitment portals."""

    name: str = "gov_portal"

    def get_selectors(self, overrides: Optional[dict[str, str]] = None) -> SiteSelectors:
        selectors = super().get_selectors()
        selectors.result_links = [
            "table.notifications a[href]",
            ".circular-list a[href]",
            ".document-list a[href]",
            "table a[href]",
            "main a[href]",
            "a[href]",
        ]
        selectors.download_buttons = [
            "a[href*='download' i]",
            "a[href*='.pdf' i]",
            "button:has-text('Download')",
            "button[data-download-url]",
            "a[download]",
        ]
        return super().get_selectors(overrides) if overrides else selectors


class AdapterRegistry:
    """Registry resolving site adapters and persisting validated selector cache."""

    def __init__(self, repo: Optional[PlatformRepository] = None):
        self.repo = repo
        self._adapters: dict[str, SiteAdapter] = {
            "generic": SiteAdapter(),
            "gov_portal": GovPortalAdapter(),
        }

    def register(self, adapter: SiteAdapter) -> None:
        self._adapters[adapter.name] = adapter

    def resolve(
        self,
        url: str,
        adapter_name: str = "generic",
        job_overrides: Optional[dict[str, str]] = None,
    ) -> tuple[SiteAdapter, SiteSelectors]:
        adapter = self._adapters.get(adapter_name, self._adapters["generic"])
        merged: dict[str, str] = {}
        domain = (urlparse(url).hostname or "").lower()
        if self.repo and domain:
            cached = self.repo.get_cached_selectors(domain, adapter.name)
            if cached:
                merged.update(cached)
        if job_overrides:
            merged.update({k: v for k, v in job_overrides.items() if v})
        return adapter, adapter.get_selectors(merged)

    def cache_validated(
        self, url: str, selectors: dict[str, str], adapter_name: str = "generic", source: str = "generic"
    ) -> None:
        if not self.repo or not selectors:
            return
        domain = (urlparse(url).hostname or "").lower()
        if domain:
            self.repo.save_cached_selectors(domain, selectors, adapter_key=adapter_name, source=source)
