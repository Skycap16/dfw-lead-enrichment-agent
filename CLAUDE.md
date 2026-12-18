# CLAUDE.md — Project Constitution

DFW Lead Enrichment Agent: a standalone Python automation tool for Windows, published publicly at `Skycap16/dfw-lead-enrichment-agent`. These rules are binding for every change.

## 1. Architecture
- Config-driven Python lead-enrichment agent.
- All business logic (target vertical, prompts, fields, scoring criteria) lives in `vertical_config.json`, not in Python code.
- `vertical_config.json` contains an `activeVertical` key that selects which vertical's configuration is used. Switching verticals must require only a config change, never a code change.

## 2. AI SDK Rule
- Use the official `google-genai` SDK only: `from google import genai`.
- Target model: `gemini-3.5-flash` (default in `agent.py`; override with `GEMINI_MODEL` in `.env`). `gemini-2.5-flash` returns 404 "no longer available to new users" for new API keys.
- Always request Structured JSON output via `response_schema` (with `response_mime_type="application/json"`).
- **Never** use the deprecated `google-generativeai` package (`import google.generativeai`).

## 3. Windows UX
- Designed for non-terminal Windows users: entry points are double-click launchers, `run_agent.bat` (batch run) and `launch_ui.bat` (local dashboard).
- `ui.py` uses only the Python standard library, binds to 127.0.0.1, and must render scraped content as text (never innerHTML).
- The launcher must automatically:
  - create the virtual environment if missing,
  - check/install dependencies from `requirements.txt`,
  - print clear, plain-language console status messages at each stage (and pause on errors so the window doesn't vanish).

## 4. Security
- Never hardcode API keys or secrets. Load them from `.env` via `python-dotenv`.
- Never commit `.env` (only `.env.example` with placeholder values).
- Never commit real prospect data: `prospects.csv`, `output/*.csv`, and `output/*.json` stay local (enforced by `.gitignore`).

## 5. Step-by-Step Build
- Only build the files requested in the current step. Do not scaffold, stub, or create files for future steps ahead of time.
- Dependencies are limited to `requirements.txt`: `requests`, `beautifulsoup4`, `google-genai`, `python-dotenv`. Do not add packages without explicit approval.
