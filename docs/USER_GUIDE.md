# User Configuration Guide

## Quick Workflow Setup (No Coding Required)

1. Start the dashboard:
   ```bash
   autoplatform dashboard
   ```
2. Open **Create Job** in the left sidebar and enter:
   - **Job Name**: e.g., `State Recruitment Monitor`
   - **Website URL**: e.g., `https://example.gov/notifications`
   - **Search Keywords**: e.g., `Recruitment, Examination`
   - **Exact Phrases**: e.g., `Recruitment Notification`
   - **Excluded Keywords**: e.g., `Archived, Cancelled`
   - **Preferred Language**: `English`, `Gujarati`, `Hindi`, or another language
   - **Schedule Type**: `manual`, `interval_minutes`, `interval_hours`, `daily`, `weekly`, or `cron`
3. Fine-tune settings per screen:
   - **Website Configuration**: login env var names (never raw passwords), allowed domains, pagination limit, adapter (`generic` or `gov_portal`), selector overrides.
   - **Search Configuration**: download caps per run/day, stop-after-matches, filename template, max PDF size, storage quota, retention days, CAPTCHA timeout.
   - **PDF Analysis Rules**: deterministic AND/ANY matching, required/excluded terms, OCR fallback languages (`eng+guj+hin`), custom regex extractors, output structure JSON, sensitive-data privacy guard, LLM call/cost budgets.
   - **Notification Configuration**: E.164 recipient numbers, opt-in allowlist, Meta template name & language code, immediate vs digest mode, timezone (default `Asia/Kolkata`).
   - **LLM Provider Settings**: read-only masked credential status, configurable model catalog (`config/llm_providers.json`), provider health/cooldowns, and recent token usage.
   - **Scheduling**: cron expression, timezone, max executions, max duration, overlap policy, missed-run policy (`skip` or `run_once`).

## CLI Commands

```bash
# Initialize database
autoplatform init-db

# Create a job via CLI flags
autoplatform create-job \
  --name "Gov Recruitment" \
  --url "https://example.gov/notices" \
  --keywords "Recruitment,Examination" \
  --exact-phrases "Recruitment Notification" \
  --language "English" \
  --schedule "daily"

# List all jobs
autoplatform list-jobs

# Run a job immediately
autoplatform run-job <job_id_or_name>

# Resume an interrupted execution from its last checkpoint
autoplatform run-job <job_id_or_name> --resume <execution_id>

# Start the persistent scheduler
autoplatform run-scheduler
```

## Enabling Live External Services (Explicit Opt-In)
- **LLM APIs**: Set `OPENROUTER_API_KEY` and/or `GEMINI_API_KEY` in `.env`, then set `ALLOW_EXTERNAL_LLM="true"`. Edit `config/llm_providers.json` to adjust model IDs or fallback order.
- **Meta WhatsApp Cloud API**: Set `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, and ensure recipients opted in and templates are approved by Meta. Set `WHATSAPP_LIVE_SEND_ENABLED="true"` only when ready to transmit live messages.
- Note: **Dashboard "Test WhatsApp Notification" always runs in dry-run mode** and never sends a real message.

## Security Reminder
- Never paste API keys into job JSON files — `JobConfig.to_safe_dict()` actively rejects embedded secrets.
- Mark sensitive documents with **Document Contains Sensitive Data** so free-tier LLM providers are blocked unless explicitly authorized.
