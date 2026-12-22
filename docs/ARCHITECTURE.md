# Architecture Overview

## Phase 1 Repository Investigation Summary

| Existing File | Classification | Role in Platform |
|---------------|----------------|------------------|
| `aiMCP_Demo.py` | Reusable pattern | Playwright MCP descriptor (`build_optional_mcp_server_params`) reserved for optional one-time selector discovery; routine browser ops use deterministic Python Playwright. |
| `aiMCP_filesystem_demo.py` | Concept reused | Sandboxed directory access translated into `security.resolve_safe_path()`. |
| `tavillyWebSearchDemo.py` | Reused with modification | Wrapped in `asyncio.to_thread()` inside `automation_platform/search/tavily_search.py`. |
| `tavilywithAgent.py` | Reused with modification | Same async-safe Tavily wrapper; avoids unnecessary agent call for routine search. |
| `userproxydemo.py` | Concept reused | Human-in-the-loop pattern upgraded to `CaptchaWorkflowHandler` pause → notify → manual clear → resume. |
| `state_preserve_demo.py` | Upgraded | Replaced single-file JSON memory with SQLite tables + versioned migrations + recoverable stage checkpoints. |
| `main.py` | Remains demo | Preserved untouched as an AutoGen streaming introduction. |
| `multiagentdemo.py` | Remains demo | Preserved untouched (note: replace placeholder API key with `.env` before running). |
| `multimodaldemo.py` | Remains demo | Preserved untouched (note: replace placeholder API key with `.env` before running). |

## Platform Flow

```text
Streamlit Dashboard (12 screens) / CLI (autoplatform)
            │
            ▼
   SQLite State & Migrations (automation_platform/db)
            │
            ▼
   APScheduler Service (persisted triggers, overlap lock, missed-run policy)
            │
            ▼
   WorkflowRunner (checkpointed stages + limits + recovery)
     ├── 1. PlaywrightBrowserEngine (adapters, selector cache, search, pagination, CAPTCHA pause/resume)
     ├── 2. Optional Tavily Search Adapter (async-safe)
     ├── 3. PDFDownloader (concurrent queue, MIME & %PDF-, SHA-256 dedup, ETag/304, atomic writes)
     ├── 4. PDFAnalyzer (PyMuPDF -> OCR fallback -> Unicode normalize -> deterministic match -> gated LLM)
     ├── 5. LLMRouter (OpenRouter models array / openrouter/free -> Gemini REST -> custom OpenAI-compat)
     └── 6. WhatsAppNotifier (Official Meta Cloud API, E.164, templates, idempotency, webhook status)
```

## Design Principles
- **Deterministic first**: Routine navigation, form submission, pagination, downloading, PDF extraction, keyword matching, and regex field extraction execute in pure Python with **0 LLM tokens**.
- **Minimal token spend**: Only relevant excerpts from matched PDFs are sent to an LLM when explicitly enabled; results are cached by `(sha256_hash, config_hash)`.
- **Security by default**: Strict URL/SSRF checks, path traversal containment, filename sanitization, automatic secret redaction in logs/DB, untrusted-content boundary delimiters for LLM prompts, and safety switches (`ALLOW_EXTERNAL_LLM=false`, `WHATSAPP_LIVE_SEND_ENABLED=false`).
- **No external infrastructure**: Uses Python standard library + SQLite + APScheduler + Playwright + Streamlit. No Docker, Redis, Celery, or Kubernetes required.
