"""Local Streamlit dashboard for configuring and monitoring automation jobs.

Implements all 12 required screens:
1. Dashboard
2. Create Job
3. Edit Job
4. Website Configuration
5. Search Configuration
6. PDF Analysis Rules
7. Notification Configuration
8. LLM Provider Settings
9. Scheduling
10. Execution History
11. Downloaded Documents
12. Error Logs

Security:
- Raw API keys are NEVER displayed or written into job JSON configs.
- Test WhatsApp notifications ALWAYS execute in dry-run mode.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

# Ensure repo root is importable when launched via `streamlit run dashboard/app.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import streamlit as st

from automation_platform.config import (
    DEFAULT_TIMEZONE,
    AppSettings,
    AuthMethod,
    DownloadConfig,
    JobConfig,
    JobLLMConfig,
    MatchLogic,
    MissedRunPolicy,
    NotificationConfig,
    NotificationFrequency,
    PDFAnalysisConfig,
    ScheduleConfig,
    ScheduleType,
    SearchBehaviorConfig,
    SearchMode,
    WebsiteConfig,
    load_llm_providers_catalog,
)
from automation_platform.db.repository import PlatformRepository
from automation_platform.llm.router import LLMRouter
from automation_platform.notifications.whatsapp import normalize_e164
from automation_platform.pdf.analyzer import PDFAnalyzer
from automation_platform.workflow.runner import WorkflowRunner

SCREENS = [
    "Dashboard",
    "Create Job",
    "Edit Job",
    "Website Configuration",
    "Search Configuration",
    "PDF Analysis Rules",
    "Notification Configuration",
    "LLM Provider Settings",
    "Scheduling",
    "Execution History",
    "Downloaded Documents",
    "Error Logs",
]


@st.cache_resource
def _init_services() -> tuple[AppSettings, PlatformRepository, WorkflowRunner]:
    settings = AppSettings()
    settings.ensure_dirs()
    repo = PlatformRepository(settings.db_path)
    runner = WorkflowRunner(repo=repo, settings=settings)
    return settings, repo, runner


def _run_async(coro):
    return asyncio.run(coro)


def _select_job(repo: PlatformRepository, label: str = "Select Job") -> dict | None:
    jobs = repo.list_jobs()
    if not jobs:
        st.info("No jobs configured yet. Go to **Create Job** to add your first workflow.")
        return None
    options = {f"{j['name']} ({j['job_id']}) — [{j['status']}]": j for j in jobs}
    chosen = st.selectbox(label, list(options.keys()))
    return options[chosen]


def _render_dashboard(repo: PlatformRepository, runner: WorkflowRunner) -> None:
    st.header("Automation Dashboard")
    metrics = repo.get_dashboard_metrics()

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Active Jobs", metrics["active_jobs"])
    c2.metric("Paused / Attention", metrics["paused_jobs"])
    c3.metric("PDFs Downloaded", metrics["pdfs_downloaded"])
    c4.metric("Matching Documents", metrics["matching_documents"])

    c5, c6, c7, c8 = st.columns(4)
    c5.metric("Notifications Sent/Queued", metrics["notifications_sent"])
    c6.metric("Failed Executions", metrics["failed_executions"])
    c7.metric("LLM Calls", metrics["llm_calls"])
    c8.metric("LLM Tokens / Cost", f"{metrics['llm_tokens']} / ${metrics['llm_cost_usd']:.4f}")

    st.caption(
        f"Last execution: **{metrics['last_execution'] or 'Never'}**  |  "
        f"Next scheduled: **{metrics['next_scheduled_execution'] or 'None'}**"
    )

    st.divider()
    st.subheader("Job Controls & Safe Diagnostics")
    job = _select_job(repo, "Target Job")
    if not job:
        return
    jid = job["job_id"]
    cfg: JobConfig = job["config"]

    b1, b2, b3, b4 = st.columns(4)
    if b1.button("Run Now", type="primary", width="stretch"):
        with st.spinner("Running job workflow..."):
            res = _run_async(runner.run_job(jid, trigger_type="manual"))
        if res.status == "completed":
            st.success(
                f"Completed: {res.pdfs_downloaded} downloaded, "
                f"{res.matching_documents} matched, {res.notifications_sent} notified."
            )
        else:
            st.warning(f"Status: {res.status} — {res.error_summary or ''}")
        st.json(res.__dict__)

    if b2.button("Pause", width="stretch"):
        repo.set_job_status(jid, "paused")
        st.success("Job paused.")
        st.rerun()

    if b3.button("Resume", width="stretch"):
        repo.set_job_status(jid, "active")
        st.success("Job resumed.")
        st.rerun()

    if b4.button("Stop", width="stretch"):
        runner.request_stop(jid)
        st.info("Stop signal sent to active run.")

    st.markdown("**Diagnostic Test Actions** *(WhatsApp tests are always dry-run)*")
    t1, t2, t3, t4, t5, t6 = st.columns(6)
    if t1.button("Test Website Connection", width="stretch"):
        try:
            out = _run_async(runner.test_website_connection(cfg))
            st.success(f"Connected: HTTP {out['status']} — {out['title']}")
        except Exception as exc:
            st.error(f"Connection failed: {exc}")

    if t2.button("Test Search", width="stretch"):
        out = _run_async(runner.test_search(jid))
        st.json(out)

    if t3.button("Test PDF Download", width="stretch"):
        docs = repo.list_documents(job_id=jid, limit=5)
        st.write(f"Recorded PDFs for this job: **{len(docs)}**")
        if docs:
            st.dataframe(docs, width="stretch")

    if t4.button("Test PDF Analysis", width="stretch"):
        docs = repo.list_documents(job_id=jid, limit=1)
        if not docs:
            st.warning("No downloaded PDFs yet for this job.")
        else:
            d = docs[0]
            out = _run_async(
                runner.analyzer.analyze_document(
                    doc_id=d["doc_id"],
                    job_id=jid,
                    execution_id="manual_test",
                    file_path=d["file_path"],
                    sha256_hash=d["sha256_hash"],
                    job_config=cfg,
                )
            )
            st.json(out.__dict__)

    if t5.button("Test WhatsApp Notification", width="stretch"):
        out = _run_async(runner.test_whatsapp_notification(jid))
        st.success("Dry-run test notification recorded (no real message sent).")
        st.json(out)

    if t6.button("Test LLM Provider", width="stretch"):
        primary = cfg.llm.primary_provider or runner.llm_router.catalog.default_primary_provider
        out = _run_async(runner.llm_router.test_provider(primary))
        st.json(out)

    captcha_sessions = repo.list_captcha_sessions(status="awaiting_human")
    if captcha_sessions:
        st.warning("Active CAPTCHA Sessions Requiring Manual Verification")
        st.dataframe(captcha_sessions, width="stretch")

    st.divider()
    st.subheader("All Jobs")
    st.dataframe(
        [
            {
                "job_id": j["job_id"],
                "name": j["name"],
                "category": j["category"],
                "status": j["status"],
                "website_url": j["website_url"],
                "last_run_at": j["last_run_at"],
                "next_run_at": j["next_run_at"],
                "total_executions": j["total_executions"],
            }
            for j in repo.list_jobs()
        ],
        width="stretch",
    )


def _render_create_job(repo: PlatformRepository) -> None:
    st.header("Create Job")
    st.write("Configure a new independent automation workflow once and run it manually or on schedule.")
    with st.form("create_job_form"):
        name = st.text_input("Job Name *", placeholder="Government Recruitment Monitor")
        url = st.text_input("Website URL *", placeholder="https://example.gov/notifications")
        category = st.text_input("Category", value="government")
        search_keywords = st.text_input("Search Keywords (comma-separated)", placeholder="Recruitment, Examination")
        exact_phrases = st.text_input("Exact Phrases (comma-separated)", placeholder="Recruitment Notification")
        excluded = st.text_input("Excluded Keywords (comma-separated)", placeholder="Archived, Cancelled")
        language = st.selectbox("Preferred Language", ["English", "Gujarati", "Hindi", "Other"])
        schedule_type = st.selectbox("Schedule Type", [s.value for s in ScheduleType], index=0)
        recipients = st.text_input("WhatsApp Recipients (comma-separated, E.164)", placeholder="+919876543210")
        enable_notif = st.checkbox("Enable WhatsApp Notifications (dry-run until live send enabled)", value=False)
        enable_llm = st.checkbox("Enable Optional LLM Analysis (deterministic rules always run first)", value=False)
        allow_local = st.checkbox("Allow localhost/private URLs (local testing only)", value=False)
        submitted = st.form_submit_button("Create Job", type="primary")

    if submitted:
        try:
            cfg = JobConfig(
                website=WebsiteConfig(
                    job_name=name.strip(),
                    website_url=url.strip(),
                    website_category=category.strip() or "general",
                    search_keywords=search_keywords,
                    exact_phrases=exact_phrases,
                    excluded_keywords=excluded,
                    allow_local_urls=allow_local,
                ),
                pdf_analysis=PDFAnalysisConfig(
                    keywords_to_find=search_keywords,
                    exact_phrases=exact_phrases,
                    excluded_information=excluded,
                    analysis_language=language,
                    enable_llm_analysis=enable_llm,
                ),
                notification=NotificationConfig(
                    enabled=enable_notif,
                    recipients=recipients,
                    notification_language=language,
                    timezone=DEFAULT_TIMEZONE,
                ),
                schedule=ScheduleConfig(schedule_type=ScheduleType(schedule_type), timezone=DEFAULT_TIMEZONE),
            )
            created = repo.create_job(cfg)
            st.success(f"Created job **{created['name']}** (`{created['job_id']}`).")
        except Exception as exc:
            st.error(f"Validation error: {exc}")


def _render_edit_job(repo: PlatformRepository) -> None:
    st.header("Edit Job")
    job = _select_job(repo)
    if not job:
        return
    cfg: JobConfig = job["config"]
    st.caption("API credentials are never stored in job JSON — only environment variable names.")
    raw = st.text_area(
        "Job Configuration JSON",
        value=json.dumps(cfg.to_safe_dict(), indent=2, ensure_ascii=False),
        height=420,
    )
    c1, c2 = st.columns(2)
    if c1.button("Save Changes", type="primary"):
        try:
            updated_cfg = JobConfig.model_validate(json.loads(raw))
            repo.update_job(job["job_id"], updated_cfg)
            st.success("Job configuration updated.")
        except Exception as exc:
            st.error(f"Invalid configuration: {exc}")
    if c2.button("Delete Job"):
        repo.delete_job(job["job_id"])
        st.warning(f"Deleted job {job['name']}.")
        st.rerun()


def _render_website_config(repo: PlatformRepository) -> None:
    st.header("Website Configuration")
    job = _select_job(repo)
    if not job:
        return
    cfg: JobConfig = job["config"]
    w = cfg.website
    with st.form("website_cfg_form"):
        w_name = st.text_input("Job Name", value=w.job_name)
        w_url = st.text_input("Website URL", value=w.website_url)
        w_search_url = st.text_input("Search Page URL (if different)", value=w.search_page_url or "")
        w_cat = st.text_input("Website Category", value=w.website_category)
        w_adapter = st.selectbox("Site Adapter", ["generic", "gov_portal"], index=0 if w.adapter_name == "generic" else 1)
        w_login = st.checkbox("Login Required", value=w.login_required)
        w_auth = st.selectbox("Authentication Method", [a.value for a in AuthMethod], index=list(AuthMethod).index(w.auth_method))
        w_user_env = st.text_input("Username Env Var Name (never raw value)", value=w.login_username_env or "")
        w_pass_env = st.text_input("Password Env Var Name (never raw value)", value=w.login_password_env or "")
        w_domains = st.text_input("Allowed Domains (comma-separated)", value=", ".join(w.allowed_domains))
        w_pages = st.number_input("Maximum Pages to Visit", 1, 500, w.max_pages_to_visit)
        w_pag = st.number_input("Pagination Limit", 1, 100, w.pagination_limit)
        w_limit = st.number_input("Search Result Limit", 1, 1000, w.search_result_limit)
        w_tavily = st.checkbox("Augment Discovery with Tavily Search", value=w.use_tavily_discovery)
        w_local = st.checkbox("Allow localhost/private URLs (testing only)", value=w.allow_local_urls)
        selectors_json = st.text_area("Custom Selector Overrides (JSON)", value=json.dumps(w.selectors, indent=2))
        if st.form_submit_button("Save Website Configuration", type="primary"):
            try:
                cfg.website = WebsiteConfig(
                    job_name=w_name,
                    website_url=w_url,
                    search_page_url=w_search_url or None,
                    website_category=w_cat,
                    adapter_name=w_adapter,
                    login_required=w_login,
                    auth_method=AuthMethod(w_auth),
                    login_username_env=w_user_env or None,
                    login_password_env=w_pass_env or None,
                    allowed_domains=w_domains,
                    max_pages_to_visit=int(w_pages),
                    pagination_limit=int(w_pag),
                    search_result_limit=int(w_limit),
                    search_keywords=w.search_keywords,
                    exact_phrases=w.exact_phrases,
                    excluded_keywords=w.excluded_keywords,
                    use_tavily_discovery=w_tavily,
                    allow_local_urls=w_local,
                    selectors=json.loads(selectors_json or "{}"),
                )
                repo.update_job(job["job_id"], cfg)
                st.success("Website configuration saved.")
            except Exception as exc:
                st.error(f"Error: {exc}")


def _render_search_config(repo: PlatformRepository) -> None:
    st.header("Search Configuration")
    job = _select_job(repo)
    if not job:
        return
    cfg: JobConfig = job["config"]
    w, b, d = cfg.website, cfg.search_behavior, cfg.download
    with st.form("search_cfg_form"):
        st.subheader("Search Criteria")
        kw = st.text_input("Search Keywords", value=", ".join(w.search_keywords))
        ph = st.text_input("Exact Phrases", value=", ".join(w.exact_phrases))
        exc = st.text_input("Excluded Keywords", value=", ".join(w.excluded_keywords))

        st.subheader("Search Behavior & Limits")
        mode = st.selectbox("Search Mode", [m.value for m in SearchMode], index=list(SearchMode).index(b.mode))
        max_attempts = st.number_input("Max Search Attempts per Execution", 1, 50, b.max_search_attempts_per_execution)
        max_dl_exec = st.number_input("Max Downloads per Execution", 1, 500, b.max_downloads_per_execution)
        max_dl_day = st.number_input("Max Downloads per Day", 1, 2000, b.max_downloads_per_day)
        stop_matches = st.number_input("Stop After N Matches (0 = unlimited)", 0, 500, b.stop_after_matches or 0)
        skip_prev = st.checkbox("Skip Previously Processed Documents", value=b.skip_previously_processed)
        cap_timeout = st.number_input("CAPTCHA Timeout (seconds)", 5, 3600, b.captcha_timeout_seconds)
        headless = st.checkbox("Run Headless Browser", value=b.headless_browser)

        st.subheader("Download Configuration")
        dest_folder = st.text_input("Destination Subfolder (inside download root)", value=d.destination_folder)
        fname_tpl = st.text_input("Filename Template", value=d.filename_template)
        max_pdf_mb = st.number_input("Max PDF Size (MB)", 0.5, 500.0, float(d.max_pdf_size_mb))
        max_store_mb = st.number_input("Max Total Storage (MB)", 1.0, 50000.0, float(d.max_total_storage_mb))
        dup_det = st.checkbox("SHA-256 Duplicate Detection", value=d.duplicate_detection)
        overwrite = st.checkbox("Overwrite Existing Files", value=d.overwrite_existing)
        retention = st.number_input("Retention Duration (days)", 1, 3650, d.retention_days)

        if st.form_submit_button("Save Search & Download Settings", type="primary"):
            try:
                cfg.website.search_keywords = [x.strip() for x in kw.split(",") if x.strip()]
                cfg.website.exact_phrases = [x.strip() for x in ph.split(",") if x.strip()]
                cfg.website.excluded_keywords = [x.strip() for x in exc.split(",") if x.strip()]
                cfg.search_behavior = SearchBehaviorConfig(
                    mode=SearchMode(mode),
                    max_search_attempts_per_execution=int(max_attempts),
                    max_downloads_per_execution=int(max_dl_exec),
                    max_downloads_per_day=int(max_dl_day),
                    stop_after_matches=int(stop_matches) if stop_matches > 0 else None,
                    skip_previously_processed=skip_prev,
                    captcha_timeout_seconds=int(cap_timeout),
                    headless_browser=headless,
                )
                cfg.download = DownloadConfig(
                    destination_folder=dest_folder.strip() or "default",
                    filename_template=fname_tpl.strip(),
                    max_pdf_size_mb=float(max_pdf_mb),
                    max_total_storage_mb=float(max_store_mb),
                    duplicate_detection=dup_det,
                    overwrite_existing=overwrite,
                    retention_days=int(retention),
                )
                repo.update_job(job["job_id"], cfg)
                st.success("Search and download settings saved.")
            except Exception as exc_err:
                st.error(f"Error: {exc_err}")


def _render_pdf_rules(repo: PlatformRepository) -> None:
    st.header("PDF Analysis Rules")
    job = _select_job(repo)
    if not job:
        return
    cfg: JobConfig = job["config"]
    a = cfg.pdf_analysis
    with st.form("pdf_rules_form"):
        kw = st.text_input("Keywords to Find", value=", ".join(a.keywords_to_find))
        ph = st.text_input("Exact Phrases", value=", ".join(a.exact_phrases))
        req = st.text_input("Required Information", value=", ".join(a.required_information))
        exc = st.text_input("Excluded Information", value=", ".join(a.excluded_information))
        logic = st.selectbox("Matching Rule", [m.value for m in MatchLogic], index=list(MatchLogic).index(a.match_logic))
        lang = st.text_input("Preferred Analysis Language", value=a.analysis_language)
        instr = st.text_area("Extraction Instructions", value=a.extraction_instructions)
        det_first = st.checkbox("Deterministic Matching Before LLM", value=a.use_deterministic_first)
        enable_ocr = st.checkbox("Enable Tesseract OCR Fallback", value=a.enable_ocr)
        ocr_langs = st.text_input("OCR Languages", value=a.ocr_languages)
        enable_llm = st.checkbox("Enable LLM Semantic Analysis", value=a.enable_llm_analysis)
        sensitive = st.checkbox("Document Contains Sensitive Data (blocks free-tier LLMs unless authorized)", value=a.document_is_sensitive)
        allow_free_sens = st.checkbox("Explicitly Allow Free-Tier LLM for Sensitive Docs", value=a.allow_free_tier_for_sensitive)
        max_calls = st.number_input("Max LLM Calls per Job", 0, 200, a.max_llm_calls_per_job)
        max_cost = st.number_input("Max LLM Cost per Job (USD)", 0.0, 100.0, float(a.max_llm_cost_usd_per_job))
        regex_json = st.text_area("Custom Regex Extractors (JSON map field->pattern)", value=json.dumps(a.regex_extractors, indent=2))
        struct_json = st.text_area("Desired Output Structure (JSON)", value=json.dumps(a.output_structure, indent=2, ensure_ascii=False))

        if st.form_submit_button("Save PDF Analysis Rules", type="primary"):
            try:
                cfg.pdf_analysis = PDFAnalysisConfig(
                    keywords_to_find=kw,
                    exact_phrases=ph,
                    required_information=req,
                    excluded_information=exc,
                    match_logic=MatchLogic(logic),
                    analysis_language=lang,
                    extraction_instructions=instr,
                    use_deterministic_first=det_first,
                    enable_ocr=enable_ocr,
                    ocr_languages=ocr_langs,
                    enable_llm_analysis=enable_llm,
                    document_is_sensitive=sensitive,
                    allow_free_tier_for_sensitive=allow_free_sens,
                    max_llm_calls_per_job=int(max_calls),
                    max_llm_cost_usd_per_job=float(max_cost),
                    regex_extractors=json.loads(regex_json or "{}"),
                    output_structure=json.loads(struct_json or "{}"),
                )
                repo.update_job(job["job_id"], cfg)
                st.success("PDF analysis rules saved.")
            except Exception as exc_err:
                st.error(f"Error: {exc_err}")


def _render_notification_config(repo: PlatformRepository, settings: AppSettings) -> None:
    st.header("Notification Configuration (Meta WhatsApp Cloud API)")
    st.info(
        f"Live WhatsApp send enabled: **{settings.whatsapp_live_send_enabled}** "
        "(controlled via `WHATSAPP_LIVE_SEND_ENABLED` env var; credentials are never stored in job JSON)."
    )
    job = _select_job(repo)
    if not job:
        return
    cfg: JobConfig = job["config"]
    n = cfg.notification
    with st.form("notif_cfg_form"):
        enabled = st.checkbox("Enable Notifications for This Job", value=n.enabled)
        recipients = st.text_input("Recipient Numbers (comma-separated)", value=", ".join(n.recipients))
        opted_in = st.text_input("Opted-In Recipients Allowlist (optional)", value=", ".join(n.opted_in_recipients))
        cc = st.text_input("Default Country Code", value=n.default_country_code)
        lang = st.text_input("Notification Language", value=n.notification_language)
        freq = st.selectbox("Notification Frequency", [f.value for f in NotificationFrequency], index=list(NotificationFrequency).index(n.frequency))
        dtime = st.text_input("Digest Time (HH:MM)", value=n.digest_time)
        tz = st.text_input("Time Zone", value=n.timezone)
        tpl = st.text_input("Approved Meta Template Name", value=n.template_name)
        tpl_lang = st.text_input("Template Language Code", value=n.template_language_code)
        only_new = st.checkbox("Notify Only When New Matches Found", value=n.notify_only_new_matches)
        on_fail = st.checkbox("Notify When Execution Fails", value=n.notify_on_failure)
        on_cap = st.checkbox("Notify When CAPTCHA Requires Intervention", value=n.notify_on_captcha)
        window = st.checkbox("Within 24h Customer Service Window (free-form text)", value=n.within_service_window)

        if st.form_submit_button("Save Notification Settings", type="primary"):
            try:
                parsed_nums = [x.strip() for x in recipients.split(",") if x.strip()]
                validated = [normalize_e164(num, cc) for num in parsed_nums]
                cfg.notification = NotificationConfig(
                    enabled=enabled,
                    recipients=validated,
                    opted_in_recipients=opted_in,
                    default_country_code=cc,
                    notification_language=lang,
                    frequency=NotificationFrequency(freq),
                    digest_time=dtime,
                    timezone=tz,
                    template_name=tpl,
                    template_language_code=tpl_lang,
                    notify_only_new_matches=only_new,
                    notify_on_failure=on_fail,
                    notify_on_captcha=on_cap,
                    within_service_window=window,
                )
                repo.update_job(job["job_id"], cfg)
                st.success(f"Saved. Validated recipients: {', '.join(validated) or 'none'}")
            except Exception as exc_err:
                st.error(f"Validation error: {exc_err}")

    st.subheader("Notification History")
    st.dataframe(repo.list_notifications(job_id=job["job_id"]), width="stretch")


def _render_llm_settings(repo: PlatformRepository, settings: AppSettings, router: LLMRouter) -> None:
    st.header("LLM Provider Settings")
    st.info(
        f"External LLM Calls Allowed: **{settings.allow_external_llm}**  |  "
        f"Allow Free-Tier for Sensitive Docs: **{settings.allow_free_tier_for_sensitive}**"
    )
    st.subheader("Masked Credential Status (from Environment / `.env`)")
    cred_status = settings.masked_credential_status()
    st.dataframe(
        [{"env_var": k, "configured": v["configured"], "masked_value": v["masked"]} for k, v in cred_status.items()],
        width="stretch",
    )

    st.subheader("Configured Providers & Models (`config/llm_providers.json`)")
    catalog = load_llm_providers_catalog(settings.providers_config_path)
    st.write(f"Default primary provider: **{catalog.default_primary_provider}** | Fallback order: `{catalog.fallback_order}`")
    for pname, spec in catalog.providers.items():
        with st.expander(f"{pname} (enabled={spec.enabled}, type={spec.type}, free_only={spec.free_only})", expanded=True):
            st.caption(f"Endpoint: `{spec.base_url}` | API Key Env: `{spec.api_key_env}`")
            st.dataframe([m.model_dump() for m in spec.models], width="stretch")
            if st.button(f"Test {pname}", key=f"test_llm_{pname}"):
                st.json(_run_async(router.test_provider(pname)))

    st.subheader("Provider Health & Cooldowns")
    st.dataframe(repo.list_provider_health(), width="stretch")

    st.subheader("Recent LLM Usage")
    st.dataframe(repo.list_llm_usage(limit=50), width="stretch")


def _render_scheduling(repo: PlatformRepository) -> None:
    st.header("Scheduling")
    job = _select_job(repo)
    if not job:
        return
    cfg: JobConfig = job["config"]
    s = cfg.schedule
    with st.form("schedule_cfg_form"):
        stype = st.selectbox("Schedule Type", [t.value for t in ScheduleType], index=list(ScheduleType).index(s.schedule_type))
        interval = st.number_input("Interval Value (minutes or hours)", 1, 10080, s.interval_value)
        run_time = st.text_input("Run Time for Daily/Weekly (HH:MM)", value=s.run_time)
        dow = st.selectbox("Day of Week (weekly)", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], index=["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(s.day_of_week))
        cron_expr = st.text_input("Custom Cron Expression (5 fields)", value=s.cron_expression or "0 9 * * 1-5")
        tz = st.text_input("Timezone", value=s.timezone)
        max_execs = st.number_input("Max Executions (0 = unlimited)", 0, 100000, s.max_executions or 0)
        max_dur = st.number_input("Max Execution Duration (seconds)", 10, 86400, s.max_execution_duration_seconds)
        overlap = st.checkbox("Allow Overlapping Executions", value=s.allow_overlap)
        missed = st.selectbox("Missed Run Policy", [m.value for m in MissedRunPolicy], index=list(MissedRunPolicy).index(s.missed_run_policy))

        if st.form_submit_button("Save Schedule", type="primary"):
            try:
                cfg.schedule = ScheduleConfig(
                    schedule_type=ScheduleType(stype),
                    interval_value=int(interval),
                    run_time=run_time,
                    day_of_week=dow,
                    cron_expression=cron_expr if stype == ScheduleType.CRON.value else None,
                    timezone=tz,
                    max_executions=int(max_execs) if max_execs > 0 else None,
                    max_execution_duration_seconds=int(max_dur),
                    allow_overlap=overlap,
                    missed_run_policy=MissedRunPolicy(missed),
                )
                repo.update_job(job["job_id"], cfg)
                st.success("Schedule saved. Restart or let `autoplatform run-scheduler` pick up the update.")
            except Exception as exc_err:
                st.error(f"Error: {exc_err}")


def _render_execution_history(repo: PlatformRepository) -> None:
    st.header("Execution History")
    jobs = repo.list_jobs()
    filter_choice = st.selectbox("Filter by Job", ["All"] + [j["job_id"] for j in jobs])
    rows = repo.list_executions(job_id=None if filter_choice == "All" else filter_choice, limit=200)
    st.dataframe(rows, width="stretch")


def _render_downloaded_docs(repo: PlatformRepository) -> None:
    st.header("Downloaded Documents")
    jobs = repo.list_jobs()
    filter_choice = st.selectbox("Filter by Job", ["All"] + [j["job_id"] for j in jobs])
    docs = repo.list_documents(job_id=None if filter_choice == "All" else filter_choice, limit=200)
    st.dataframe(docs, width="stretch")

    st.subheader("Analysis Results")
    analyses = repo.list_analyses(job_id=None if filter_choice == "All" else filter_choice, limit=200)
    if analyses:
        st.dataframe(
            [
                {
                    "analysis_id": a["analysis_id"],
                    "doc_id": a["doc_id"],
                    "matched": a["matched"],
                    "used_ocr": a["used_ocr"],
                    "used_llm": a["used_llm"],
                    "confidence": a["confidence"],
                    "needs_review": a["needs_review"],
                    "created_at": a["created_at"],
                }
                for a in analyses
            ],
            width="stretch",
        )


def _render_error_logs(repo: PlatformRepository) -> None:
    st.header("Error Logs")
    jobs = repo.list_jobs()
    filter_choice = st.selectbox("Filter by Job", ["All"] + [j["job_id"] for j in jobs])
    errors = repo.list_errors(job_id=None if filter_choice == "All" else filter_choice, limit=200)
    st.dataframe(errors, width="stretch")


def main() -> None:
    st.set_page_config(page_title="Automation Platform", page_icon="📄", layout="wide")
    settings, repo, runner = _init_services()

    st.sidebar.title("Automation Platform")
    screen = st.sidebar.radio("Navigation", SCREENS)
    st.sidebar.divider()
    st.sidebar.caption(f"DB: `{settings.db_path}`")
    st.sidebar.caption(f"TZ: `{settings.timezone}`")

    if screen == "Dashboard":
        _render_dashboard(repo, runner)
    elif screen == "Create Job":
        _render_create_job(repo)
    elif screen == "Edit Job":
        _render_edit_job(repo)
    elif screen == "Website Configuration":
        _render_website_config(repo)
    elif screen == "Search Configuration":
        _render_search_config(repo)
    elif screen == "PDF Analysis Rules":
        _render_pdf_rules(repo)
    elif screen == "Notification Configuration":
        _render_notification_config(repo, settings)
    elif screen == "LLM Provider Settings":
        _render_llm_settings(repo, settings, runner.llm_router)
    elif screen == "Scheduling":
        _render_scheduling(repo)
    elif screen == "Execution History":
        _render_execution_history(repo)
    elif screen == "Downloaded Documents":
        _render_downloaded_docs(repo)
    elif screen == "Error Logs":
        _render_error_logs(repo)


if __name__ == "__main__":
    main()
