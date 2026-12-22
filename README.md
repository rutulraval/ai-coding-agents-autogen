# AI Coding Agents & Document Automation Platform (AutoGen + Playwright + PyMuPDF + LLM Router + WhatsApp)

> **Transforms the original Microsoft AutoGen learning demos into a reusable, configurable, deterministic-first document monitoring and PDF analysis platform — while preserving all 9 original demo scripts untouched.**

## Key Capabilities

1. **Multi-Job Local Web Dashboard (Streamlit)** — 12 screens to configure and monitor independent workflows without editing Python code.
2. **Deterministic Browser Automation (Playwright)** — Navigation, search form detection/submission, pagination, direct PDF links, button/JS downloads, session persistence, site adapters, and SQLite selector cache.
3. **CAPTCHA Detection & Human-in-the-Loop** — Detects reCAPTCHA, hCaptcha, Cloudflare, and image challenges; pauses execution, preserves session state, notifies the user, and resumes after manual verification (never bypasses CAPTCHAs).
4. **Safe PDF Downloader** — Bounded concurrency, MIME & `%PDF-` signature validation, SHA-256 duplicate detection, conditional HTTP (`ETag`/`Last-Modified`/`304`), atomic writes, storage quotas, and retention cleanup.
5. **PDF Extraction & Analysis Pipeline** — PyMuPDF text extraction, Tesseract OCR fallback (`eng+guj+hin`), Unicode normalization, deterministic keyword/phrase/regex matching, page citations, cached analysis results, and gated LLM semantic extraction.
6. **Provider-Independent LLM Router** — Config-driven catalog (`config/llm_providers.json`) supporting OpenRouter (`models` fallback array & `openrouter/free`), Google Gemini REST API, and optional OpenAI-compatible endpoints with HTTP 429/401/402/5xx handling, `Retry-After` cooldowns, privacy gating, and cost/call budgets.
7. **Official Meta WhatsApp Cloud API** — E.164 validation, opt-in checks, approved templates, immediate alerts & digests, idempotency deduplication, webhook delivery-status tracking (`accepted` != `delivered`), and safe dry-run mode.
8. **Persistent Scheduling & Recovery** — APScheduler synced to SQLite with interval/daily/weekly/cron triggers, default timezone `Asia/Kolkata`, overlap prevention, missed-run policies, checkpoint recovery, and graceful shutdown.
9. **Security Controls** — SSRF/URL validation, path traversal containment, filename sanitization, secret redaction in logs/DB, prompt-injection boundary delimiters, and zero secrets stored in job JSON configs.

---

## Exact Commands

### 1. Installation
```bash
python3 -m venv .venv
source .venv/bin/activate          # macOS / Linux (Windows: .venv\Scripts\activate)
pip install --upgrade pip
pip install -r requirements.txt
pip install --no-deps --no-build-isolation -e .
playwright install chromium
```
*(Optional for scanned PDF OCR on macOS: `brew install tesseract tesseract-lang`; Ubuntu/Debian: `sudo apt-get install tesseract-ocr tesseract-ocr-guj tesseract-ocr-hin`.)*

### 2. Configuration
```bash
cp .env.example .env
# Edit .env as needed. External LLM calls and live WhatsApp sends stay OFF by default.
autoplatform init-db
```

### 3. Starting the Application (Dashboard / Scheduler)
```bash
# Local Streamlit dashboard (all 12 screens)
autoplatform dashboard

# Persistent background scheduler
autoplatform run-scheduler
```

### 4. Creating a Job
```bash
autoplatform create-job \
  --name "Government Document Monitor" \
  --url "https://example.gov/notifications" \
  --keywords "Recruitment,Examination" \
  --exact-phrases "Recruitment Notification" \
  --language "English" \
  --schedule "daily"
```
*(Or use the **Create Job** screen in the Streamlit dashboard.)*

### 5. Running a Job
```bash
autoplatform list-jobs
autoplatform run-job <job_id_or_name>
# Resume an interrupted run from its checkpoint:
autoplatform run-job <job_id_or_name> --resume <execution_id>
```

### 6. Running Tests
```bash
pytest -v
```
All automated tests use local HTML fixtures, generated sample PDFs, and mocked external APIs (zero paid LLM calls or real WhatsApp messages).

---

## Project Structure

```text
ai-coding-agents-autogen/
├── automation_platform/          # Production automation platform
│   ├── config.py                 # Pydantic models (Sections A-G) & secret masking
│   ├── security.py               # SSRF/URL checks, safe paths, redaction, delimiters
│   ├── logging_utils.py          # Structured logging with secret redaction
│   ├── cli.py                    # `autoplatform` CLI entry point
│   ├── db/                       # SQLite migrations & repository
│   ├── browser/                  # Playwright engine, adapters, selector cache, CAPTCHA
│   ├── search/                   # Optional async-safe Tavily adapter
│   ├── downloader/               # Concurrent, deduplicated PDF downloader
│   ├── pdf/                      # PyMuPDF extractor, OCR fallback, matcher, analyzer
│   ├── llm/                      # OpenRouter, Gemini, OpenAI-compat adapters & router
│   ├── notifications/            # Official Meta WhatsApp Cloud API client
│   ├── scheduler/                # APScheduler service synced with SQLite
│   └── workflow/                 # Checkpointed end-to-end WorkflowRunner
├── dashboard/app.py              # 12-screen Streamlit configuration dashboard
├── config/llm_providers.json     # Configurable provider endpoints, models & pricing
├── tests/                        # Pytest suite + local HTML & PDF fixtures
├── docs/
│   ├── ARCHITECTURE.md           # Phase 1 investigation & system design
│   ├── MACOS_INSTALL.md          # macOS installation instructions
│   ├── USER_GUIDE.md             # Non-technical configuration & CLI guide
│   └── TROUBLESHOOTING.md        # Common issues and fixes
├── DEVELOPMENT_PROGRESS.md       # Progress checkpoint tracker
├── pyproject.toml
├── requirements.txt
├── .env.example
└── <9 original AutoGen demo scripts preserved untouched>
```

---

## Original AutoGen Demonstration Scripts (Preserved)

| Demo File | Concept | Key Classes |
|-----------|---------|-------------|
| `main.py` | Single agent + streaming | `AssistantAgent`, `Console` |
| `aiMCP_Demo.py` | MCP + Playwright browser control | `McpWorkbench`, `StdioServerParams` |
| `aiMCP_filesystem_demo.py` | MCP + sandboxed filesystem | `McpWorkbench`, `StdioServerParams` |
| `multiagentdemo.py` | Multi-agent round robin | `RoundRobinGroupChat`, `MaxMessageTermination` |
| `multimodaldemo.py` | Multimodal (image) input | `MultiModalMessage`, `Image` |
| `state_preserve_demo.py` | State save / load / transfer | `save_state()`, `load_state()` |
| `tavillyWebSearchDemo.py` | Real-time web search | `TavilyClient` |
| `tavilywithAgent.py` | Tool-augmented agent | `tools=[]`, `TavilyClient` |
| `userproxydemo.py` | Human-in-the-loop | `UserProxyAgent`, `TextMentionTermination` |

> **Security Note:** `multiagentdemo.py`, `state_preserve_demo.py`, `multimodaldemo.py`, and `userproxydemo.py` contain placeholder strings (`YOUR_GEMINI_API_KEY`). Replace with environment variables loaded from `.env` before executing those demos directly.

---

## Documentation Links
- [Architecture & Repository Investigation](docs/ARCHITECTURE.md)
- [macOS Installation Guide](docs/MACOS_INSTALL.md)
- [User Configuration Guide](docs/USER_GUIDE.md)
- [Troubleshooting Guide](docs/TROUBLESHOOTING.md)
- [Development Progress Checkpoints](DEVELOPMENT_PROGRESS.md)

## Author & License
**Rutul Raval** · [github.com/rutulraval](https://github.com/rutulraval) · MIT License
