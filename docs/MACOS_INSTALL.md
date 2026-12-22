# Installation Instructions for macOS

## 1. Prerequisites
Install Homebrew (if not already installed), Python 3.11+, and optionally Tesseract OCR (for scanned PDFs with English, Gujarati, and Hindi support):

```bash
brew install python@3.12 tesseract tesseract-lang
```

*(Optional — only needed for the original Node.js MCP demos)*:
```bash
brew install node
```

## 2. Clone and Create Virtual Environment
```bash
git clone https://github.com/rutulraval/ai-coding-agents-autogen.git
cd ai-coding-agents-autogen
python3.12 -m venv .venv
source .venv/bin/activate
```

## 3. Install Python Dependencies & Playwright Browser
```bash
pip install --upgrade pip
pip install -r requirements.txt
pip install --no-deps --no-build-isolation -e .
playwright install chromium
```

## 4. Configure Environment Variables
```bash
cp .env.example .env
# Edit .env with any optional API keys you authorize (never commit .env!)
```

By default, safety switches keep external paid/outbound calls **disabled**:
- `ALLOW_EXTERNAL_LLM="false"`
- `WHATSAPP_LIVE_SEND_ENABLED="false"`

## 5. Initialize Database & Run Tests
```bash
autoplatform init-db
pytest -v
```

## 6. Start the Local Dashboard
```bash
autoplatform dashboard
# Or directly:
streamlit run dashboard/app.py
```
Open the URL printed in your terminal (default `http://localhost:8501`).

## 7. Run the Scheduler (Optional Background Process)
```bash
autoplatform run-scheduler
```
Press `Ctrl+C` for graceful shutdown.
