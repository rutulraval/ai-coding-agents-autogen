"""Browser automation engine, adapters, and CAPTCHA pause/resume."""

from automation_platform.browser.adapters import AdapterRegistry, SiteAdapter, SiteSelectors
from automation_platform.browser.captcha import (
    CaptchaDetectionResult,
    CaptchaPauseOutcome,
    CaptchaWorkflowHandler,
    detect_captcha_in_html,
    detect_captcha_on_page,
)
from automation_platform.browser.engine import (
    BrowseOutcome,
    DiscoveredLink,
    PlaywrightBrowserEngine,
    is_pdf_url_hint,
    matches_query_filters,
)

__all__ = [
    "AdapterRegistry",
    "BrowseOutcome",
    "CaptchaDetectionResult",
    "CaptchaPauseOutcome",
    "CaptchaWorkflowHandler",
    "DiscoveredLink",
    "PlaywrightBrowserEngine",
    "SiteAdapter",
    "SiteSelectors",
    "detect_captcha_in_html",
    "detect_captcha_on_page",
    "is_pdf_url_hint",
    "matches_query_filters",
]
