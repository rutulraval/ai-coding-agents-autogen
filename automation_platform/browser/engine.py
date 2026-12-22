"""Playwright-based deterministic browser automation engine.

Routine browser operations (navigation, search form detection/submission,
pagination, link & PDF discovery, button/tab/JS downloads, session persistence)
run strictly in Python without calling an LLM.

Reuses Playwright MCP (from `aiMCP_Demo.py`) only as an optional one-time
selector discovery helper when deterministic heuristics cannot match a site.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from automation_platform.browser.adapters import AdapterRegistry, SiteSelectors
from automation_platform.browser.captcha import CaptchaPauseOutcome, CaptchaWorkflowHandler
from automation_platform.config import AuthMethod, JobConfig
from automation_platform.db.repository import PlatformRepository
from automation_platform.security import SecurityError, sanitize_filename, validate_url

logger = logging.getLogger("automation_platform.browser.engine")

_PDF_HINT_RE = re.compile(r"\.pdf(?:$|\?|#)|/download|format=pdf|content=pdf", re.IGNORECASE)
_TEXT_PDF_HINT_RE = re.compile(r"\bpdf\b|\bdownload\b|notification|circular|brochure", re.IGNORECASE)


@dataclass
class DiscoveredLink:
    url: str
    title: str
    snippet: str
    source_page: str
    is_pdf_candidate: bool
    discovery_method: str = "link"  # link | button | js_download | new_tab | tavily
    local_downloaded_path: Optional[str] = None


@dataclass
class BrowseOutcome:
    pages_visited: int = 0
    discovered_links: list[DiscoveredLink] = field(default_factory=list)
    captcha_outcome: Optional[CaptchaPauseOutcome] = None
    authenticated: bool = False
    validated_selectors: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def is_pdf_url_hint(url: str, link_text: str = "") -> bool:
    """Heuristic check for direct PDF links or download endpoints."""
    if _PDF_HINT_RE.search(url or ""):
        return True
    parsed = urlparse(url or "")
    qs = parse_qs(parsed.query)
    if any("pdf" in str(v).lower() for vals in qs.values() for v in vals):
        return True
    if link_text and _TEXT_PDF_HINT_RE.search(link_text) and ("download" in (url or "").lower() or "doc" in (url or "").lower()):
        return True
    return False


def matches_query_filters(
    title: str,
    snippet: str,
    url: str,
    *,
    keywords: list[str],
    exact_phrases: list[str],
    excluded_keywords: list[str],
) -> bool:
    """Filter discovered links deterministically by configured keywords/exclusions."""
    haystack = f"{title} {snippet} {url}".lower()
    for exc in excluded_keywords:
        if exc.lower() in haystack:
            return False
    if exact_phrases and not any(phrase.lower() in haystack for phrase in exact_phrases):
        return False
    if keywords and not any(kw.lower() in haystack for kw in keywords):
        return False
    return True


class PlaywrightBrowserEngine:
    """Reusable Playwright engine with retries, timeouts, and CAPTCHA pause support."""

    def __init__(
        self,
        repo: PlatformRepository,
        session_dir: Path,
        download_temp_dir: Path,
        captcha_notify_callback: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ):
        self.repo = repo
        self.session_dir = Path(session_dir)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.download_temp_dir = Path(download_temp_dir)
        self.download_temp_dir.mkdir(parents=True, exist_ok=True)
        self.adapters = AdapterRegistry(repo=repo)
        self.captcha_handler = CaptchaWorkflowHandler(
            repo=repo,
            session_dir=self.session_dir,
            notify_callback=captcha_notify_callback,
        )

    async def test_connection(self, job_config: JobConfig) -> dict[str, Any]:
        """Validate URL and fetch initial page title/status deterministically."""
        url = validate_url(
            job_config.website.website_url,
            allowed_domains=job_config.website.allowed_domains or None,
            allow_local=job_config.website.allow_local_urls,
        )
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=job_config.search_behavior.headless_browser)
            context = await browser.new_context(accept_downloads=True)
            page = await context.new_page()
            try:
                resp = await page.goto(url, timeout=job_config.website.navigation_timeout_ms, wait_until="domcontentloaded")
                title = await page.title()
                status = resp.status if resp else None
                return {"ok": True, "url": page.url, "status": status, "title": title}
            finally:
                await context.close()
                await browser.close()

    async def run_discovery(
        self,
        job_id: str,
        execution_id: str,
        job_config: JobConfig,
        *,
        manual_captcha_hook: Optional[Callable[[str], Awaitable[None]]] = None,
        storage_state_path: Optional[Path] = None,
    ) -> BrowseOutcome:
        """Navigate, optionally login, run search, paginate, and discover PDF candidates."""
        outcome = BrowseOutcome()
        web = job_config.website
        behavior = job_config.search_behavior

        start_url = web.search_page_url or web.website_url
        validate_url(
            start_url,
            allowed_domains=web.allowed_domains or None,
            allow_local=web.allow_local_urls,
        )
        _, selectors = self.adapters.resolve(
            start_url, adapter_name=web.adapter_name, job_overrides=web.selectors
        )

        from playwright.async_api import async_playwright

        session_file = storage_state_path or (self.session_dir / f"{job_id}_session.json")
        context_kwargs: dict[str, Any] = {"accept_downloads": True}
        if session_file.exists():
            context_kwargs["storage_state"] = str(session_file)

        seen_urls: set[str] = set()
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=behavior.headless_browser)
            context = await browser.new_context(**context_kwargs)
            page = await context.new_page()
            page.set_default_timeout(web.navigation_timeout_ms)

            try:
                # 1. Navigate with bounded retries
                await self._goto_with_retry(page, start_url, timeout_ms=web.navigation_timeout_ms)
                outcome.pages_visited += 1

                # 2. Check for CAPTCHA before proceeding
                cap = await self.captcha_handler.handle_if_detected(
                    page=page,
                    context=context,
                    job_id=job_id,
                    execution_id=execution_id,
                    timeout_seconds=behavior.captcha_timeout_seconds,
                    manual_wait_hook=manual_captcha_hook,
                )
                if cap:
                    outcome.captcha_outcome = cap
                    if not cap.resolved:
                        return outcome

                # 3. Optional form login (credentials read strictly from env vars)
                if web.login_required and web.auth_method == AuthMethod.FORM:
                    outcome.authenticated = await self._perform_form_login(page, job_config, selectors)
                    if outcome.authenticated:
                        await context.storage_state(path=str(session_file))

                # 4. Search form detection & submission
                query = self._build_search_query(job_config)
                if query:
                    submitted_sel = await self._submit_search_form(page, query, selectors)
                    if submitted_sel:
                        outcome.validated_selectors.update(submitted_sel)
                        await self._wait_for_settle(page, web.navigation_timeout_ms)
                        outcome.pages_visited += 1
                        cap = await self.captcha_handler.handle_if_detected(
                            page=page,
                            context=context,
                            job_id=job_id,
                            execution_id=execution_id,
                            timeout_seconds=behavior.captcha_timeout_seconds,
                            manual_wait_hook=manual_captcha_hook,
                        )
                        if cap:
                            outcome.captcha_outcome = cap
                            if not cap.resolved:
                                return outcome

                # 5. Extract links & handle pagination
                for page_idx in range(web.pagination_limit):
                    if outcome.pages_visited > web.max_pages_to_visit:
                        break
                    if len(outcome.discovered_links) >= web.search_result_limit:
                        break

                    current_url = page.url
                    page_links = await self._extract_links(page, current_url, selectors, job_config)
                    for link in page_links:
                        if link.url in seen_urls:
                            continue
                        seen_urls.add(link.url)
                        outcome.discovered_links.append(link)
                        if len(outcome.discovered_links) >= web.search_result_limit:
                            break

                    # Capture button/JS-triggered downloads on current page
                    js_links = await self._discover_button_downloads(page, context, current_url, selectors, job_config)
                    for link in js_links:
                        if link.url in seen_urls:
                            continue
                        seen_urls.add(link.url)
                        outcome.discovered_links.append(link)
                        if len(outcome.discovered_links) >= web.search_result_limit:
                            break

                    if page_idx + 1 >= web.pagination_limit:
                        break

                    next_sel = await self._go_to_next_page(page, selectors, web.navigation_timeout_ms)
                    if not next_sel:
                        break
                    outcome.validated_selectors["next_page"] = next_sel
                    outcome.pages_visited += 1

                    if web.respect_robots_delay_seconds > 0:
                        await asyncio.sleep(web.respect_robots_delay_seconds)

                # Cache validated selectors for future runs (zero LLM spend)
                if outcome.validated_selectors:
                    self.adapters.cache_validated(
                        start_url, outcome.validated_selectors, adapter_name=web.adapter_name
                    )

                try:
                    await context.storage_state(path=str(session_file))
                except Exception:
                    pass
            except Exception as exc:
                outcome.errors.append(str(exc))
                logger.exception("Browser discovery error for job %s: %s", job_id, exc)
            finally:
                await context.close()
                await browser.close()

        return outcome

    @staticmethod
    def _build_search_query(job_config: JobConfig) -> str:
        parts: list[str] = []
        parts.extend(f'"{phrase}"' for phrase in job_config.website.exact_phrases if phrase.strip())
        parts.extend(kw for kw in job_config.website.search_keywords if kw.strip())
        return " ".join(parts).strip()

    async def _goto_with_retry(self, page: Any, url: str, timeout_ms: int, retries: int = 2) -> None:
        last_exc: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                return
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    @staticmethod
    async def _wait_for_settle(page: Any, timeout_ms: int) -> None:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 15000))
        except Exception:
            pass

    async def _perform_form_login(self, page: Any, job_config: JobConfig, selectors: SiteSelectors) -> bool:
        import os

        user_env = job_config.website.login_username_env
        pass_env = job_config.website.login_password_env
        username = os.getenv(user_env, "") if user_env else ""
        password = os.getenv(pass_env, "") if pass_env else ""
        if not username or not password:
            logger.warning("Form login requested but credentials env vars are not set")
            return False

        user_sel = await self._first_visible(page, selectors.login_username)
        pass_sel = await self._first_visible(page, selectors.login_password)
        submit_sel = await self._first_visible(page, selectors.login_submit)
        if not (user_sel and pass_sel and submit_sel):
            logger.warning("Could not detect login form selectors")
            return False

        await page.locator(user_sel).first.fill(username)
        await page.locator(pass_sel).first.fill(password)
        await page.locator(submit_sel).first.click()
        await self._wait_for_settle(page, job_config.website.navigation_timeout_ms)
        return True

    async def _submit_search_form(self, page: Any, query: str, selectors: SiteSelectors) -> dict[str, str]:
        input_sel = await self._first_visible(page, selectors.search_input)
        if not input_sel:
            return {}
        search_box = page.locator(input_sel).first
        await search_box.fill(query)

        submit_sel = await self._first_visible(page, selectors.search_submit)
        if submit_sel:
            try:
                async with page.expect_navigation(timeout=10000):
                    await page.locator(submit_sel).first.click()
            except Exception:
                await page.locator(submit_sel).first.click()
            return {"search_input": input_sel, "search_submit": submit_sel}

        await search_box.press("Enter")
        return {"search_input": input_sel}

    async def _extract_links(
        self, page: Any, current_url: str, selectors: SiteSelectors, job_config: JobConfig
    ) -> list[DiscoveredLink]:
        results: list[DiscoveredLink] = []
        web = job_config.website
        anchor_sel = await self._first_visible(page, selectors.result_links) or "a[href]"
        raw_items = await page.eval_on_selector_all(
            anchor_sel,
            """els => els.map(el => ({
                href: el.getAttribute('href') || '',
                text: (el.innerText || el.textContent || '').trim(),
                title: el.getAttribute('title') || '',
                download: el.hasAttribute('download'),
                target: el.getAttribute('target') || '',
                parentText: ((el.closest('tr, li, article, .result, .item') || {}).innerText || '').trim().slice(0, 300)
            }))""",
        )

        for item in raw_items:
            href = (item.get("href") or "").strip()
            if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            abs_url = urljoin(current_url, href)
            try:
                validate_url(
                    abs_url,
                    allowed_domains=web.allowed_domains or None,
                    allow_local=web.allow_local_urls,
                )
            except SecurityError:
                continue

            title = (item.get("text") or item.get("title") or abs_url.rsplit("/", 1)[-1]).strip()
            snippet = (item.get("parentText") or "").strip()
            pdf_hint = bool(item.get("download")) or is_pdf_url_hint(abs_url, title)

            if not pdf_hint and (web.search_keywords or web.exact_phrases or web.excluded_keywords):
                if not matches_query_filters(
                    title,
                    snippet,
                    abs_url,
                    keywords=web.search_keywords,
                    exact_phrases=web.exact_phrases,
                    excluded_keywords=web.excluded_keywords,
                ):
                    continue
            elif pdf_hint and web.excluded_keywords:
                if any(exc.lower() in f"{title} {snippet} {abs_url}".lower() for exc in web.excluded_keywords):
                    continue

            method = "new_tab" if item.get("target") == "_blank" and pdf_hint else "link"
            results.append(
                DiscoveredLink(
                    url=abs_url,
                    title=title[:240],
                    snippet=snippet[:400],
                    source_page=current_url,
                    is_pdf_candidate=pdf_hint,
                    discovery_method=method,
                )
            )
        return results

    async def _discover_button_downloads(
        self, page: Any, context: Any, current_url: str, selectors: SiteSelectors, job_config: JobConfig
    ) -> list[DiscoveredLink]:
        """Support button-triggered and JS-driven PDF downloads via data attributes or download events."""
        found: list[DiscoveredLink] = []
        web = job_config.website
        # 1. Inspect buttons with explicit data-download-url
        data_btns = await page.eval_on_selector_all(
            "button[data-download-url], [data-pdf-url]",
            """els => els.map(el => ({
                url: el.getAttribute('data-download-url') || el.getAttribute('data-pdf-url') || '',
                text: (el.innerText || el.textContent || 'Download PDF').trim()
            }))""",
        )
        for btn in data_btns:
            abs_url = urljoin(current_url, btn.get("url") or "")
            try:
                validate_url(
                    abs_url,
                    allowed_domains=web.allowed_domains or None,
                    allow_local=web.allow_local_urls,
                )
            except SecurityError:
                continue
            found.append(
                DiscoveredLink(
                    url=abs_url,
                    title=(btn.get("text") or "PDF Download")[:240],
                    snippet="Discovered via download button attribute",
                    source_page=current_url,
                    is_pdf_candidate=True,
                    discovery_method="button",
                )
            )

        # 2. Capture genuine JS-triggered downloads on buttons labeled Download PDF (max 3 per page)
        js_buttons = page.locator("button:has-text('Download PDF'):not([data-download-url])")
        try:
            count = min(await js_buttons.count(), 3)
            for idx in range(count):
                btn = js_buttons.nth(idx)
                try:
                    async with page.expect_download(timeout=5000) as dl_info:
                        await btn.click()
                    download = await dl_info.value
                    dl_url = download.url or f"{current_url}#js-download-{idx}"
                    safe_name = sanitize_filename(download.suggested_filename or f"js_{idx}.pdf")
                    dest = self.download_temp_dir / safe_name
                    await download.save_as(str(dest))
                    found.append(
                        DiscoveredLink(
                            url=dl_url,
                            title=safe_name,
                            snippet="Captured via Playwright JS download event",
                            source_page=current_url,
                            is_pdf_candidate=True,
                            discovery_method="js_download",
                            local_downloaded_path=str(dest),
                        )
                    )
                except Exception:
                    continue
        except Exception:
            pass
        return found

    async def _go_to_next_page(self, page: Any, selectors: SiteSelectors, timeout_ms: int) -> Optional[str]:
        next_sel = await self._first_visible(page, selectors.next_page)
        if not next_sel:
            return None
        loc = page.locator(next_sel).first
        try:
            disabled = await loc.get_attribute("aria-disabled")
            cls = (await loc.get_attribute("class") or "").lower()
            if disabled == "true" or "disabled" in cls:
                return None
            prev_url = page.url
            try:
                async with page.expect_navigation(timeout=min(timeout_ms, 8000)):
                    await loc.click()
            except Exception:
                await loc.click()
                await asyncio.sleep(0.5)
            if page.url == prev_url:
                # Could still be SPA pagination; allow caller to continue safely
                return next_sel
            return next_sel
        except Exception:
            return None

    @staticmethod
    async def _first_visible(page: Any, candidates: list[str]) -> Optional[str]:
        for sel in candidates:
            try:
                loc = page.locator(sel)
                if await loc.count() > 0 and await loc.first.is_visible():
                    return sel
            except Exception:
                continue
        return None


def build_optional_mcp_server_params(headless: bool = True) -> dict[str, Any]:
    """Return Playwright MCP StdioServerParams descriptor reused from aiMCP_Demo.py.

    This is strictly optional for one-time AI-assisted selector discovery when
    generic deterministic heuristics are insufficient.
    """
    args = ["@playwright/mcp@latest"]
    if headless:
        args.append("--headless")
    return {"command": "npx", "args": args}
