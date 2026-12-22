"""Configuration models, defaults, and secret-safe loading utilities.

Covers Sections A-G of the platform configuration specification:
- A. Website details
- B. Search behavior
- C. Download configuration
- D. PDF analysis rules
- E. Notification configuration
- F. Execution schedule
- G. API configuration (environment-variable references only; secrets are NEVER
   serialized into job configuration JSON payloads)
"""

from __future__ import annotations

import json
import os
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

load_dotenv(override=False)

DEFAULT_TIMEZONE = "Asia/Kolkata"
DEFAULT_PROVIDERS_CONFIG = Path("config/llm_providers.json")


class AuthMethod(str, Enum):
    NONE = "none"
    FORM = "form"
    BASIC = "basic"
    COOKIE_SESSION = "cookie_session"
    MANUAL_LOGIN = "manual_login"


class SearchMode(str, Enum):
    ONCE = "once"
    REPEATEDLY = "repeatedly"
    SCHEDULED = "scheduled"


class MatchLogic(str, Enum):
    ALL = "all"
    ANY = "any"
    EXPRESSION = "expression"


class NotificationFrequency(str, Enum):
    IMMEDIATE = "immediate"
    DAILY_DIGEST = "daily_digest"
    WEEKLY_DIGEST = "weekly_digest"


class ScheduleType(str, Enum):
    MANUAL = "manual"
    INTERVAL_MINUTES = "interval_minutes"
    INTERVAL_HOURS = "interval_hours"
    DAILY = "daily"
    WEEKLY = "weekly"
    CRON = "cron"


class MissedRunPolicy(str, Enum):
    SKIP = "skip"
    RUN_ONCE = "run_once"


class WebsiteConfig(BaseModel):
    """Section A: Website details and search navigation config."""

    job_name: str = Field(..., min_length=1, max_length=120)
    website_url: str = Field(..., min_length=4)
    website_category: str = Field(default="general", max_length=60)
    login_required: bool = False
    auth_method: AuthMethod = AuthMethod.NONE
    login_username_env: Optional[str] = None
    login_password_env: Optional[str] = None
    search_page_url: Optional[str] = None
    search_keywords: list[str] = Field(default_factory=list)
    exact_phrases: list[str] = Field(default_factory=list)
    excluded_keywords: list[str] = Field(default_factory=list)
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    search_result_limit: int = Field(default=50, ge=1, le=1000)
    pagination_limit: int = Field(default=5, ge=1, le=100)
    max_pages_to_visit: int = Field(default=20, ge=1, le=500)
    allowed_domains: list[str] = Field(default_factory=list)
    adapter_name: str = Field(default="generic", max_length=60)
    selectors: dict[str, str] = Field(default_factory=dict)
    use_tavily_discovery: bool = False
    allow_local_urls: bool = Field(
        default=False,
        description="Explicit opt-in for localhost/private URLs during local testing.",
    )
    respect_robots_delay_seconds: float = Field(default=0.5, ge=0.0, le=30.0)
    navigation_timeout_ms: int = Field(default=30000, ge=1000, le=180000)

    @field_validator("search_keywords", "exact_phrases", "excluded_keywords", "allowed_domains", mode="before")
    @classmethod
    def _clean_string_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return [str(item).strip() for item in value if str(item).strip()]

    @model_validator(mode="after")
    def _check_dates(self) -> "WebsiteConfig":
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must be on or before date_to")
        if self.login_required and self.auth_method == AuthMethod.NONE:
            raise ValueError("auth_method must be set when login_required is True")
        return self


class SearchBehaviorConfig(BaseModel):
    """Section B: Search behavior and execution limits."""

    mode: SearchMode = SearchMode.SCHEDULED
    max_search_attempts_per_execution: int = Field(default=3, ge=1, le=50)
    max_downloads_per_execution: int = Field(default=20, ge=1, le=500)
    max_downloads_per_day: int = Field(default=100, ge=1, le=2000)
    stop_after_matches: Optional[int] = Field(default=None, ge=1, le=500)
    skip_previously_processed: bool = True
    captcha_timeout_seconds: int = Field(default=300, ge=5, le=3600)
    headless_browser: bool = True


class DownloadConfig(BaseModel):
    """Section C: Download storage, validation, and retention."""

    destination_folder: str = Field(default="default")
    filename_template: str = Field(default="{date}_{sha8}_{stem}.pdf", min_length=1, max_length=120)
    max_pdf_size_mb: float = Field(default=25.0, gt=0.1, le=500.0)
    max_total_storage_mb: float = Field(default=500.0, gt=1.0, le=50000.0)
    duplicate_detection: bool = True
    retention_days: int = Field(default=90, ge=1, le=3650)
    overwrite_existing: bool = False
    preserve_metadata: bool = True
    max_concurrent_downloads: int = Field(default=3, ge=1, le=10)
    download_retries: int = Field(default=3, ge=0, le=10)
    request_timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)


class PDFAnalysisConfig(BaseModel):
    """Section D: Deterministic matching and gated AI analysis rules."""

    keywords_to_find: list[str] = Field(default_factory=list)
    exact_phrases: list[str] = Field(default_factory=list)
    required_information: list[str] = Field(default_factory=list)
    excluded_information: list[str] = Field(default_factory=list)
    extraction_instructions: str = Field(default="")
    match_logic: MatchLogic = MatchLogic.ANY
    notification_condition: str = Field(default="on_match")
    analysis_language: str = Field(default="English", max_length=40)
    output_structure: dict[str, str] = Field(
        default_factory=lambda: {
            "summary": "Brief factual summary in configured language",
            "deadlines": "List of dates/deadlines found or 'Not found'",
            "registration_numbers": "Identifiers/reference numbers found or 'Not found'",
            "key_findings": "Bullet list of matching facts with page citations",
        }
    )
    use_deterministic_first: bool = True
    enable_ocr: bool = True
    ocr_languages: str = Field(default="eng+guj+hin")
    ocr_min_chars_per_page: int = Field(default=40, ge=0, le=5000)
    processing_timeout_seconds: int = Field(default=60, ge=5, le=600)
    enable_llm_analysis: bool = False
    document_is_sensitive: bool = False
    allow_free_tier_for_sensitive: bool = False
    max_llm_calls_per_job: int = Field(default=10, ge=0, le=200)
    max_llm_cost_usd_per_job: float = Field(default=0.50, ge=0.0, le=100.0)
    max_context_chars_for_llm: int = Field(default=12000, ge=500, le=200000)
    regex_extractors: dict[str, str] = Field(default_factory=dict)

    @field_validator("keywords_to_find", "exact_phrases", "required_information", "excluded_information", mode="before")
    @classmethod
    def _clean_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return [str(item).strip() for item in value if str(item).strip()]


class NotificationConfig(BaseModel):
    """Section E: WhatsApp notification configuration (no credentials stored)."""

    enabled: bool = False
    recipients: list[str] = Field(default_factory=list)
    default_country_code: str = Field(default="+91")
    notification_language: str = Field(default="English", max_length=40)
    frequency: NotificationFrequency = NotificationFrequency.IMMEDIATE
    digest_time: str = Field(default="09:00", pattern=r"^\d{2}:\d{2}$")
    timezone: str = Field(default=DEFAULT_TIMEZONE)
    notify_only_new_matches: bool = True
    notify_on_failure: bool = True
    notify_on_captcha: bool = True
    template_name: str = Field(default="document_match_alert", max_length=120)
    template_language_code: str = Field(default="en")
    opted_in_recipients: list[str] = Field(default_factory=list)
    within_service_window: bool = False

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("recipients", "opted_in_recipients", mode="before")
    @classmethod
    def _clean_recipients(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return [str(item).strip() for item in value if str(item).strip()]


class ScheduleConfig(BaseModel):
    """Section F: Job execution schedule and limits."""

    schedule_type: ScheduleType = ScheduleType.MANUAL
    interval_value: int = Field(default=60, ge=1, le=10080)
    run_time: str = Field(default="09:00", pattern=r"^\d{2}:\d{2}$")
    day_of_week: str = Field(default="mon", pattern=r"^(mon|tue|wed|thu|fri|sat|sun)$")
    cron_expression: Optional[str] = None
    timezone: str = Field(default=DEFAULT_TIMEZONE)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    max_executions: Optional[int] = Field(default=None, ge=1, le=100000)
    max_execution_duration_seconds: int = Field(default=600, ge=10, le=86400)
    allow_overlap: bool = False
    missed_run_policy: MissedRunPolicy = MissedRunPolicy.SKIP

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @model_validator(mode="after")
    def _check_schedule(self) -> "ScheduleConfig":
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        if self.schedule_type == ScheduleType.CRON:
            if not self.cron_expression or len(self.cron_expression.split()) != 5:
                raise ValueError("cron_expression must be a valid 5-field crontab string")
        return self


class JobLLMConfig(BaseModel):
    """Per-job LLM routing preferences (references provider names, NEVER keys)."""

    primary_provider: Optional[str] = None
    fallback_providers: list[str] = Field(default_factory=list)
    preferred_models: dict[str, list[str]] = Field(default_factory=dict)
    free_only: bool = True
    require_structured_output: bool = True


class JobConfig(BaseModel):
    """Complete independent configuration for one automation job."""

    schema_version: int = 1
    website: WebsiteConfig
    search_behavior: SearchBehaviorConfig = Field(default_factory=SearchBehaviorConfig)
    download: DownloadConfig = Field(default_factory=DownloadConfig)
    pdf_analysis: PDFAnalysisConfig = Field(default_factory=PDFAnalysisConfig)
    notification: NotificationConfig = Field(default_factory=NotificationConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    llm: JobLLMConfig = Field(default_factory=JobLLMConfig)
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)

    def to_safe_dict(self) -> dict[str, Any]:
        """Serialize job configuration while rejecting accidental secret keys."""
        data = self.model_dump(mode="json")
        _assert_no_embedded_secrets(data)
        return data


_FORBIDDEN_KEY_FRAGMENTS = (
    "api_key",
    "apikey",
    "access_token",
    "secret",
    "password",
    "bearer",
)


def _assert_no_embedded_secrets(obj: Any, path: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = k.lower()
            if not kl.endswith("_env") and any(frag in kl for frag in _FORBIDDEN_KEY_FRAGMENTS):
                if isinstance(v, str) and v.strip():
                    raise ValueError(f"Refusing to store secret value at config path '{path}.{k}'")
            _assert_no_embedded_secrets(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_embedded_secrets(item, f"{path}[{idx}]")


class LLMModelSpec(BaseModel):
    id: str
    free_tier: bool = False
    supports_structured_output: bool = True
    context_window: int = 32768
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    notes: str = ""


class LLMProviderSpec(BaseModel):
    enabled: bool = True
    type: str
    base_url: str
    base_url_env: Optional[str] = None
    api_key_env: str
    free_only: bool = True
    supports_models_array_fallback: bool = False
    timeout_seconds: float = 30.0
    max_retries: int = 2
    cooldown_seconds: float = 60.0
    models: list[LLMModelSpec] = Field(default_factory=list)


class LLMProvidersCatalog(BaseModel):
    schema_version: int = 1
    updated_at: str = ""
    notes: str = ""
    default_primary_provider: str = "openrouter"
    fallback_order: list[str] = Field(default_factory=lambda: ["openrouter", "gemini"])
    providers: dict[str, LLMProviderSpec] = Field(default_factory=dict)


def load_llm_providers_catalog(path: Path | str | None = None) -> LLMProvidersCatalog:
    """Load configurable LLM providers and models from JSON."""
    target = Path(path or DEFAULT_PROVIDERS_CONFIG)
    if not target.exists():
        return LLMProvidersCatalog()
    with target.open("r", encoding="utf-8") as handle:
        return LLMProvidersCatalog.model_validate(json.load(handle))


class AppSettings(BaseModel):
    """Runtime settings read from environment variables (never hardcoded secrets)."""

    data_dir: Path = Field(default_factory=lambda: Path(os.getenv("PLATFORM_DATA_DIR", "./data")))
    db_path: Path = Field(default_factory=lambda: Path(os.getenv("PLATFORM_DB_PATH", "./data/platform.db")))
    download_root: Path = Field(default_factory=lambda: Path(os.getenv("PLATFORM_DOWNLOAD_ROOT", "./data/downloads")))
    timezone: str = Field(default_factory=lambda: os.getenv("PLATFORM_TIMEZONE", DEFAULT_TIMEZONE))
    log_level: str = Field(default_factory=lambda: os.getenv("PLATFORM_LOG_LEVEL", "INFO"))
    allow_external_llm: bool = Field(
        default_factory=lambda: os.getenv("ALLOW_EXTERNAL_LLM", "false").lower() == "true"
    )
    allow_free_tier_for_sensitive: bool = Field(
        default_factory=lambda: os.getenv("ALLOW_FREE_TIER_FOR_SENSITIVE", "false").lower() == "true"
    )
    whatsapp_live_send_enabled: bool = Field(
        default_factory=lambda: os.getenv("WHATSAPP_LIVE_SEND_ENABLED", "false").lower() == "true"
    )
    whatsapp_api_version: str = Field(default_factory=lambda: os.getenv("WHATSAPP_API_VERSION", "v21.0"))
    whatsapp_default_country_code: str = Field(
        default_factory=lambda: os.getenv("WHATSAPP_DEFAULT_COUNTRY_CODE", "+91")
    )
    providers_config_path: Path = Field(
        default_factory=lambda: Path(os.getenv("LLM_PROVIDERS_CONFIG", str(DEFAULT_PROVIDERS_CONFIG)))
    )

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.download_root.mkdir(parents=True, exist_ok=True)

    def get_secret(self, env_name: str) -> str:
        return os.getenv(env_name, "").strip()

    def masked_credential_status(self) -> dict[str, dict[str, str | bool]]:
        """Return safe status metadata for UI display (never exposes raw values)."""
        keys = [
            "GEMINI_API_KEY",
            "OPENROUTER_API_KEY",
            "OPENAI_API_KEY",
            "TAVILY_API_KEY",
            "CUSTOM_LLM_API_KEY",
            "WHATSAPP_ACCESS_TOKEN",
            "WHATSAPP_PHONE_NUMBER_ID",
            "WHATSAPP_BUSINESS_ACCOUNT_ID",
            "WHATSAPP_WEBHOOK_VERIFY_TOKEN",
        ]
        status: dict[str, dict[str, str | bool]] = {}
        for key in keys:
            raw = os.getenv(key, "").strip()
            status[key] = {
                "configured": bool(raw),
                "masked": mask_secret(raw),
            }
        return status


def mask_secret(value: str | None) -> str:
    """Mask a secret string for safe UI or log display."""
    if not value:
        return "(not set)"
    value = value.strip()
    if len(value) <= 6:
        return "*" * len(value)
    return f"{value[:2]}{'*' * min(len(value) - 4, 12)}{value[-2:]}"
