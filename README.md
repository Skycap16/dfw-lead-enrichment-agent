# DFW Lead-Enrichment & Demo-Prep Agent

A config-driven Python + Google Gemini 3.5 Flash pipeline that scrapes local B2B contractor websites, filters out prospects that already use a competitor's tool, extracts brand CSS hex colors and contact details, scores ideal-customer-profile (ICP) fit from 1 to 10, drafts personalized cold outreach under 85 words, verifies contact emails (free DNS MX check or an optional paid API), and exports multi-tenant JSON configs ready to power branded product demos.

It's built for a real go-to-market workflow. You give it a list of Dallas-Fort Worth roofing or foundation contractors, and it returns a ranked lead sheet plus calculator demo configs for every qualified prospect, each with that company's colors, call to action and contact details. Anti-fluff guardrails make sure every drafted email cites something real from the prospect's own website. You can run everything from a double-click Windows launcher or from a local web dashboard.

---

## System Architecture

```
  ┌──────────────────────┐     ┌──────────────────────────────┐
  │   prospects.csv      │     │   vertical_config.json       │
  │ company,city,url     │     │ activeVertical → ICP, pitch, │
  │ (local, git-ignored) │     │ keywords, disqualifiers,     │
  └──────────┬───────────┘     │ email limit, demo template,  │
             │                 │ enableQaJudge, verifyEmails  │
             │                 └──────────────┬───────────────┘
             └───────────────┬────────────────┘
                             ▼
  ┌──────────────────────────────────────────────────────────┐
  │ scraper.py  -  Deterministic pre-screen (no LLM tokens)  │
  │  • requests + BeautifulSoup, browser UA, 10s timeout     │
  │  • title / meta description / visible text (≤3,500 ch)   │
  │  • emails (mailto + regex, junk-filtered)                │
  │  • US phones normalized to (XXX) XXX-XXXX                │
  │  • brand hex colors from page + site CSS, platform       │
  │    defaults (WordPress/Wix/Elementor) filtered out       │
  │  • whole-word regex disqualifier matching                │
  │  • thin / parked / CAPTCHA / "coming soon" → skip        │
  │  • unreachable / 403 / 500 / timeout → graceful skip     │
  └──────────────────────────┬───────────────────────────────┘
                             ▼
  ┌──────────────────────────────────────────────────────────┐
  │ agent.py  -  gemini-3.5-flash via google-genai SDK       │
  │  • Structured output: Pydantic response_schema → JSON    │
  │  • qualified, fit_score 1-10, reason, brand colors,      │
  │    cold email + the page detail it cites                 │
  │  • Anti-fluff gate: banned-phrase scan, word limit,      │
  │    cited detail must exist on the page and in the email  │
  │  • Optional QA judge (2nd Gemini pass) → PASS / REVIEW   │
  │  • 429/500/503 retry with backoff, 3s pacing             │
  │  • Email check: free DNS MX (all) / paid API (qualified) │
  └──────────────┬──────────────────────────┬────────────────┘
                 ▼                          ▼
  ┌─────────────────────────────┐ ┌──────────────────────────────┐
  │ output/enriched_leads.csv   │ │ output/new_clients_batch.json│
  │ all leads, sorted by score  │ │ qualified leads only, keyed  │
  │ + emails + QA status        │ │ by slug → multi-tenant demo  │
  └──────────────┬──────────────┘ └───────────────┬──────────────┘
                 └───────────────┬────────────────┘
                                 ▼
  ┌──────────────────────────────────────────────────────────┐
  │ ui.py  -  local dashboard (Python standard library only) │
  │  http://localhost:8080 · switch vertical · QA toggle ·   │
  │  edit prospects · run with live progress · lead cards    │
  └──────────────────────────────────────────────────────────┘
```

---

## Key Engineering Highlights

### Config-Driven Multi-Vertical Engine (`vertical_config.json`)
All business logic lives in one JSON file: the ICP, pitch angle, service keywords, competitor disqualifiers, email word limit and demo template defaults. To retarget the whole pipeline, change `"activeVertical"` (`dfw_roofing`, `dfw_foundation`, or a new profile you add), either in the file or from the dashboard's dropdown. No Python changes are needed.

### Deterministic Pre-Screening + Whole-Word Boundary Matching
`scraper.py` pulls everything it can without AI before any tokens are spent: emails, phone numbers, CSS brand hex colors, and competitor-tool disqualifiers.
- **Disqualifiers** only match as whole words, so `roofr` matches `app.roofr.com` but not `roofrepair`.
- **Brand colors** come from the page and up to 3 of the site's own stylesheets. Default palettes injected by WordPress, Wix, Elementor, Oxygen and Bootstrap are ignored, so a Wix site's UI blue isn't mistaken for the company's color.
- **Token budget:** only reachable sites with real content reach the LLM, and their page text is trimmed to 3,500 characters.

### Anti-Fluff Quality Guardrails
Generic AI outreach gets ignored, so the pipeline enforces specificity at three layers:
1. **Thin-page filter (`scraper.py`).** Pages with under 150 characters of visible text get `status: "thin_content"`. So do domain-parking pages, CAPTCHA or bot-check walls, and short "under construction" or "coming soon" pages. These leads are recorded with `fit_score: 0` and `"Thin or parked webpage content"`, and no Gemini call is made.
2. **Grounded prompt + local checks (`agent.py`).** The email must reference a concrete detail from the prospect's page, such as a city, a specific service, a certification or a material. Gemini returns that detail verbatim in a `grounding_detail` field. Code then checks four things:
   - the detail really appears in the scraped text;
   - the email actually uses it;
   - the email is under the word limit;
   - it contains none of the ~30 banned filler phrases ("innovative solutions", "impressed by your website", "next level", "leverage"…).

   Any failure marks the lead `qa_status: REVIEW` with the exact reason.
3. **Optional QA judge (`"enableQaJudge": true`).** A second, temperature-0 structured Gemini call audits each qualified lead's email against the scraped source. It checks that every claim about the prospect is supported and that there's no flattery or filler, and outputs `qa_status` (`PASS` / `REVIEW`) and `qa_note`. It's off by default to save free-tier quota.

### Two-Tier Email Verification (no extra packages)
Each lead's primary email gets an `email_status` before you send anything:
- **Tier 1, free (default).** `scraper.check_email_mx()` asks Google's public DNS-over-HTTPS API (`dns.google/resolve`, 5s timeout, via `requests`) whether the email's domain has mail servers. The result is `valid_mx`, `invalid_mx` (no MX records, a "null MX", or the domain doesn't exist) or `unverified` (timeout). Each domain is looked up only once per run.
- **Tier 2, optional paid API.** Set `"verifyEmails": true` (or flip **Verify emails (API)** in the dashboard) and add `EMAIL_VERIFY_API_KEY` to `.env`. Qualified leads' emails are then checked mailbox-by-mailbox with **MillionVerifier** (default) or **ZeroBounce** (`EMAIL_VERIFY_PROVIDER=zerobounce`). Results map to `valid`, `catch-all`, `invalid` or `unknown`. Domains with no MX records skip the paid call to save credits.
- `email_verified` is `True` only for an API-confirmed `valid` mailbox. **Catch-all leads are never dropped.** They stay in the output, flagged `catch-all`, so you decide.
- Without a key, the toggle falls back to the free MX check, and the dashboard says so next to the switch.

### Strict Structured Outputs & Resilience
Built on the official `google-genai` SDK (`from google import genai`) with `gemini-3.5-flash`. Pydantic `BaseModel` classes serve as the `response_schema` for both the enrichment call and the QA judge, so responses are typed JSON rather than free text that needs parsing. On top of that:
- The code re-checks each answer: it clamps the fit score to 1–10 and validates every color as `#RRGGBB`.
- A shared pacer keeps Gemini calls 3 seconds apart, and the code retries once on 429, 500 and 503 errors.
- You can switch models with `GEMINI_MODEL` in `.env` and no code changes.
- A failed lead is logged with a one-line reason and never stops the batch.

### Local Web Dashboard (`ui.py` + `launch_ui.bat`)
A responsive single-page dashboard built only on Python's standard library (`http.server`, `json`, `csv`, `threading`, `webbrowser`), so it adds no packages:
- **Control bar:** switch the active vertical, toggle the QA judge and API email verification (with a note showing whether an API key is configured or it's in free MX-only mode), and see a summary of the active rules.
- **Prospects editor:** edit `prospects.csv` in the browser. Saves are validated, then **Run Enrichment Agent** starts a run with a live progress bar and log.
- **Results:** summary tiles (Total / Qualified / Disqualified / Thin & unreachable / Emails to review) and a **Download CSV** button.
- **Lead cards:** fit-score badge, qualified status, QA badge, live brand-color swatches, contacts with a color-coded email badge (`VALID`, `VALID MX`, `CATCH-ALL`, `INVALID`), the qualification reason, and the drafted email, with **Copy Email** and **Copy Calculator JSON** buttons. Cards are multi-column on desktop and single-column on mobile.
- **Security:** binds to `127.0.0.1` only and rejects non-localhost `Host`/`Origin` headers to block DNS rebinding. Write actions need a custom header, so other websites can't trigger them. Scraped text is always inserted as plain text, never HTML, so a webpage can't inject code into the dashboard.

### Zero-Friction Windows Launchers (`run_agent.bat`, `launch_ui.bat`)
Designed for users who never open a terminal. On double-click, each launcher:
1. Finds Python (or the `py` launcher).
2. Creates `.venv` on the first run.
3. Checks the installed packages and repairs any that are missing.
4. Runs the batch (`run_agent.bat`) or opens the dashboard in your browser (`launch_ui.bat`).

CRLF line endings are locked in by `.gitattributes`.

### Secret & Lead Data Hygiene
`.gitignore` keeps out `.env`, `prospects.csv`, and the generated `output/*.csv` and `output/*.json` files. The repo ships `.env.example` and `prospects.example.csv` instead, so it can be cloned and run without exposing real keys or private prospect lists. The dashboard only ever reads and writes these local files.

---

## Quickstart

### Windows (double-click)
1. Install [Python 3](https://www.python.org/downloads/) and tick **"Add python.exe to PATH"** during setup.
2. Clone or download this repo.
3. Copy `.env.example` to `.env`, open it in Notepad, and paste in your free [Google AI Studio API key](https://aistudio.google.com/apikey):
   ```
   GEMINI_API_KEY=your_real_key_here
   ```
4. Then use either:
   - **Dashboard:** double-click **`launch_ui.bat`**. Your browser opens at `http://localhost:8080`. Edit your prospects, pick a vertical, optionally turn on the QA judge, and click **Run Enrichment Agent**. Keep the console window open while you use it.
   - **Batch only:** copy `prospects.example.csv` to `prospects.csv`, edit your leads (columns: `company_name,city,website_url`), and double-click **`run_agent.bat`**. Results land in the `output/` folder.

The first launch of either one sets up the environment automatically.

### CLI (any OS)
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # then add your GEMINI_API_KEY
cp prospects.example.csv prospects.csv
python agent.py                   # batch run
python ui.py                      # or: dashboard on http://localhost:8080
```

`ui.py` options: `--port 8090` (it falls back to the next free port if 8080 is busy) and `--no-browser`.

Optional settings:
```
# .env
GEMINI_MODEL=gemini-3.5-flash-lite   # override the default gemini-3.5-flash
EMAIL_VERIFY_API_KEY=your_key        # optional paid email verification
EMAIL_VERIFY_PROVIDER=millionverifier  # or zerobounce

# vertical_config.json (or the dashboard toggle)
"enableQaJudge": true                # 2nd-pass grounding audit for qualified leads
"verifyEmails": true                 # use the email API (needs EMAIL_VERIFY_API_KEY)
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
`company_name, city, website_url, qualified, fit_score, emails, phones, primary_hex, accent_hex, qualification_reason, cold_email_subject, cold_email_body, qa_status, qa_note, lead_status, email_status, email_verified`

All leads appear, sorted by `fit_score` from highest to lowest.
- **`lead_status`** is one of `qualified`, `disqualified`, `thin_content`, `unreachable` or `error`.
- **`qa_status`** is `PASS` or `REVIEW`, or empty when the QA judge is off and the local checks passed.
- **`qa_note`** names the cited detail, or the exact problem to fix.
- **`email_status`** is `valid_mx`, `invalid_mx` or `unverified` (free MX mode), or `valid`, `catch-all`, `invalid` or `unknown` (API mode). It's empty when no email was found. **`email_verified`** is `True` only for API-confirmed `valid`.

### Sample run
On the four DFW roofing contractors in `prospects.example.csv`, three qualified with fit scores of 9–10. The fourth was correctly disqualified (score 3) because it already advertises an instant online estimate. With the QA judge on, each qualified email cited a verifiable page detail, such as a local press award or years in business, and passed the grounding audit.

---

## Project Structure

```
├── agent.py                 # Gemini structured-output enrichment, anti-fluff gate, QA judge, exports
├── scraper.py               # Deterministic HTML/CSS/regex pre-screen + thin-page filter
├── ui.py                    # Local web dashboard (standard library only)
├── vertical_config.json     # Multi-vertical business logic (activeVertical, enableQaJudge, verifyEmails)
├── run_agent.bat            # Windows double-click batch launcher
├── launch_ui.bat            # Windows double-click dashboard launcher
├── requirements.txt         # requests, beautifulsoup4, google-genai, python-dotenv
├── prospects.example.csv    # Sample input (real prospects.csv is git-ignored)
├── .env.example             # API key templates (real .env is git-ignored)
├── .gitattributes           # Enforces CRLF for .bat files
└── output/                  # Generated results (git-ignored except .gitkeep)
```

## Tech Stack
Python 3 · Google Gemini 3.5 Flash (`google-genai` SDK) · Pydantic structured outputs · requests · BeautifulSoup4 · python-dotenv · Python `http.server` · vanilla HTML/CSS/JS · Windows Batch
