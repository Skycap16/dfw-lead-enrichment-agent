# DFW Lead-Enrichment & Demo-Prep Agent

A config-driven Python + Google Gemini 3.5 Flash pipeline that scrapes local B2B contractor websites, filters out prospects that already use a competitor's tool, extracts brand CSS hex colors and contact details, scores ideal-customer-profile (ICP) fit from 1 to 10, drafts personalized cold outreach under 85 words, and exports multi-tenant JSON configs ready to power branded product demos.

It's built for a real go-to-market workflow. You give it a list of Dallas-Fort Worth roofing or foundation contractors, and it returns a ranked lead sheet plus calculator demo configs for every qualified prospect, each with that company's colors, call to action and contact details. One double-click runs it on Windows.

---

## System Architecture

```
  ┌──────────────────────┐     ┌──────────────────────────────┐
  │   prospects.csv      │     │   vertical_config.json       │
  │ company,city,url     │     │ activeVertical → ICP, pitch, │
  │ (local, git-ignored) │     │ keywords, disqualifiers,     │
  └──────────┬───────────┘     │ email limit, demo template   │
             │                 └──────────────┬───────────────┘
             └───────────────┬────────────────┘
                             ▼
  ┌──────────────────────────────────────────────────────────┐
  │ scraper.py  -  Deterministic pre-screen (no LLM tokens)  │
  │  • requests + BeautifulSoup, browser UA, 10s timeout     │
  │  • title / meta description / visible text (≤3,500 ch)   │
  │  • emails (mailto + regex, junk-filtered)                │
  │  • US phones normalized to (XXX) XXX-XXXX                │
  │  • brand hex colors: theme-color > CSS vars > inline     │
  │  • whole-word regex disqualifier matching                │
  │  • unreachable / 403 / 500 / timeout → graceful skip     │
  └──────────────────────────┬───────────────────────────────┘
                             ▼
  ┌──────────────────────────────────────────────────────────┐
  │ agent.py  -  gemini-3.5-flash via google-genai SDK       │
  │  • Structured output: Pydantic response_schema → JSON    │
  │  • qualified, fit_score 1-10, reason, brand colors,      │
  │    cold email subject + body                             │
  │  • post-validation: score clamp, #RRGGBB fallback        │
  │  • 429/500/503 retry with backoff, 3s pacing             │
  │  • GEMINI_MODEL env override                             │
  └──────────────┬──────────────────────────┬────────────────┘
                 ▼                          ▼
  ┌─────────────────────────────┐ ┌─────────────────────────────┐
  │ output/enriched_leads.csv   │ │ output/new_clients_batch.json│
  │ all leads, sorted by score  │ │ qualified leads only, keyed  │
  │ + personalized cold emails  │ │ by slug → multi-tenant demo  │
  └─────────────────────────────┘ └─────────────────────────────┘
```

---

## Key Engineering Highlights

### Config-Driven Multi-Vertical Engine (`vertical_config.json`)
All business logic lives in one JSON file: the ICP, pitch angle, service keywords, competitor disqualifiers, email word limit and demo template defaults. To retarget the whole pipeline, change `"activeVertical"` (`dfw_roofing`, `dfw_foundation`, or a new profile you add). No Python changes are needed.

### Deterministic Pre-Screening + Whole-Word Boundary Matching
`scraper.py` pulls everything it can without AI before any tokens are spent: emails, phone numbers, CSS brand hex colors, and competitor-tool disqualifiers. Disqualifiers only match as whole words, so `roofr` matches `app.roofr.com` but not `roofrepair`. Multi-word phrases match across any whitespace. Only reachable sites reach the LLM, and their page text is trimmed to 3,500 characters to keep calls fast and cheap.

### Strict Structured Outputs & Resilience
Built on the official `google-genai` SDK (`from google import genai`) with `gemini-3.5-flash`. A Pydantic `BaseModel` serves as the `response_schema`, so every response is typed JSON rather than free text that needs parsing. On top of that:
- The code re-checks each answer: it clamps the fit score to 1–10, validates every color as `#RRGGBB`, and warns when an email goes over the word limit.
- It retries once on 429, 500 and 503 errors and paces calls 3 seconds apart to stay inside free-tier limits.
- You can switch models with `GEMINI_MODEL` in `.env` and no code changes.
- A failed lead is logged with a one-line reason and never stops the batch.

### Zero-Friction Windows Launcher (`run_agent.bat`)
Designed for users who never open a terminal. On double-click it:
1. Finds Python (or the `py` launcher).
2. Creates `.venv` on the first run.
3. Checks the installed packages and repairs any that are missing.
4. Runs the batch, printing a status banner at each stage.
5. Pauses at the end so results stay on screen.

The file's CRLF line endings are locked in by `.gitattributes`.

### Secret & Lead Data Hygiene
`.gitignore` keeps out `.env`, `prospects.csv`, and the generated `output/*.csv` and `output/*.json` files. The repo ships `.env.example` and `prospects.example.csv` instead, so it can be cloned and run without exposing real keys or private prospect lists.

---

## Quickstart

### Windows (double-click)
1. Install [Python 3](https://www.python.org/downloads/) and tick **"Add python.exe to PATH"** during setup.
2. Clone or download this repo.
3. Copy `.env.example` to `.env`, open it in Notepad, and paste in your free [Google AI Studio API key](https://aistudio.google.com/apikey):
   ```
   GEMINI_API_KEY=your_real_key_here
   ```
4. Copy `prospects.example.csv` to `prospects.csv` and edit it to hold your own leads (columns: `company_name,city,website_url`).
5. Double-click **`run_agent.bat`**. The first run sets up the environment automatically.
6. Open the `output/` folder for `enriched_leads.csv` and `new_clients_batch.json`.

### CLI (any OS)
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # then add your GEMINI_API_KEY
cp prospects.example.csv prospects.csv
python agent.py
```

Optional `.env` settings:
```
GEMINI_MODEL=gemini-3.5-flash-lite   # override the default gemini-3.5-flash
```

To test the scraper on its own (no API key needed):
```bash
python scraper.py
```

---

## Sample Output

### `output/new_clients_batch.json` (sanitized example)
Qualified leads only, keyed by a URL-safe slug and ready to drop into a multi-tenant calculator config:

```json
{
  "lone-star-roofing-co": {
    "companyName": "Lone Star Roofing Co",
    "city": "Frisco",
    "primaryColor": "#B91C1C",
    "accentColor": "#F59E0B",
    "ratePerSqFt": 5.25,
    "ctaText": "Get Your Instant Roof Estimate",
    "contactEmail": "info@example.com",
    "contactPhone": "(214) 555-0142"
  },
  "prairie-peak-roofing": {
    "companyName": "Prairie Peak Roofing",
    "city": "Plano",
    "primaryColor": "#1E3A8A",
    "accentColor": "#F59E0B",
    "ratePerSqFt": 5.25,
    "ctaText": "Get Your Instant Roof Estimate",
    "contactEmail": "",
    "contactPhone": "(972) 555-0188"
  }
}
```

### `output/enriched_leads.csv` columns
`company_name, city, website_url, qualified, fit_score, emails, phones, primary_hex, accent_hex, qualification_reason, cold_email_subject, cold_email_body`

All leads appear, sorted by `fit_score` from highest to lowest. Unreachable sites get a score of 0 and the error in `qualification_reason`.

### Sample run
On the four DFW roofing contractors in `prospects.example.csv`, three qualified with fit scores of 9–10. The fourth was correctly disqualified (score 3) because it already advertises an instant online estimate.

---

## Project Structure

```
├── agent.py                 # Gemini structured-output enrichment + exports
├── scraper.py               # Deterministic HTML/CSS/regex pre-screen
├── vertical_config.json     # Multi-vertical business logic (activeVertical switch)
├── run_agent.bat            # Windows double-click launcher
├── requirements.txt         # requests, beautifulsoup4, google-genai, python-dotenv
├── prospects.example.csv    # Sample input (real prospects.csv is git-ignored)
├── .env.example             # API key template (real .env is git-ignored)
├── .gitattributes           # Enforces CRLF for .bat files
└── output/                  # Generated results (git-ignored except .gitkeep)
```

## Tech Stack
Python 3 · Google Gemini 3.5 Flash (`google-genai` SDK) · Pydantic structured outputs · requests · BeautifulSoup4 · python-dotenv · Windows Batch
