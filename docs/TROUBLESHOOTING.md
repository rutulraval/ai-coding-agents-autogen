# Troubleshooting Guide

## Playwright / Browser Issues
- **`Executable doesn't exist`**: Run `playwright install chromium`.
- **Navigation timeouts**: Increase `navigation_timeout_ms` in Website Configuration or inspect the site with **Test Website Connection**.
- **Search form not found**: Provide explicit CSS selectors in **Website Configuration → Custom Selector Overrides** (e.g., `{"search_input": "#keyword", "search_submit": "button.go"}`). Validated selectors are cached in SQLite automatically.
- **Localhost URL blocked**: By default SSRF protection blocks `127.0.0.1` / `localhost` / private IPs. Only enable `allow_local_urls` for local test fixtures.

## PDF Extraction & OCR Issues
- **Scanned PDF returns empty text**: Install Tesseract (`brew install tesseract tesseract-lang` on macOS, `sudo apt-get install tesseract-ocr tesseract-ocr-guj tesseract-ocr-hin` on Ubuntu/Debian) and enable **Tesseract OCR Fallback**.
- **Corrupted PDF errors**: Rejected PDFs are logged in **Error Logs** and marked `corrupted` without crashing the job.
- ** Gujarati / Hindi characters look garbled**: Ensure the PDF contains embedded Unicode text or install `tesseract-lang` for OCR.

## LLM Routing & Fallback Issues
- **`External LLM calls disabled`**: Set `ALLOW_EXTERNAL_LLM="true"` in `.env` when you intentionally want to make API calls.
- **HTTP 429 rate limit**: The router respects `Retry-After`, puts the provider into temporary cooldown (visible under **LLM Provider Settings → Provider Health & Cooldowns**), and falls back to the next eligible provider.
- **HTTP 401 / 403 auth error**: Verify `OPENROUTER_API_KEY` or `GEMINI_API_KEY` in `.env` (check the masked status in **LLM Provider Settings**).
- **HTTP 402 / Insufficient credits**: The router places that provider in cooldown and switches to another authorized provider if configured.
- **Sensitive doc skipped**: By design, free-tier models are blocked when `document_is_sensitive=True` unless `allow_free_tier_for_sensitive=True` is explicitly set.
- **Free model ID no longer available**: OpenRouter's `:free` roster rotates frequently. Update `config/llm_providers.json` or use `openrouter/free`.

## WhatsApp Cloud API Issues
- **Status shows `dry_run`**: Expected when `WHATSAPP_LIVE_SEND_ENABLED="false"` or when using dashboard test buttons.
- **Status stays `accepted` instead of `delivered`**: Intentional! Meta's API only confirms acceptance. Wire your webhook endpoint to `WhatsAppNotifier.process_webhook_status_update()` to record `sent`/`delivered`/`read`/`failed`.
- **Invalid recipient error**: Ensure numbers include country code in E.164 format (e.g., `+919876543210`).
- **Recipient `skipped_opt_in`**: Add the recipient to `opted_in_recipients` (or clear the list if managing opt-in externally).

## CAPTCHA Pauses & Recovery
- When a CAPTCHA is detected, the job transitions to `attention_required`, browser `storage_state` is saved under `data/sessions/`, and a notification is triggered.
- The platform **never** attempts to bypass CAPTCHAs. Complete verification manually, then click **Resume** on the Dashboard or re-run with `autoplatform run-job <job_id> --resume <execution_id>`.

## Resetting Tests or Database
```bash
pytest -v
rm -f data/platform.db* && autoplatform init-db
```
