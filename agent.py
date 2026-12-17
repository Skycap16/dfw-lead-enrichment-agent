"""DFW Lead Enrichment Agent.

Reads prospects.csv, scrapes each website (scraper.py), asks Gemini 2.5 Flash
for a structured qualification + cold email, and writes:
  - output/enriched_leads.csv      (all leads, sorted by fit_score)
  - output/new_clients_batch.json  (qualified leads, calculator-ready config)

All business logic comes from the active vertical in vertical_config.json.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

from scraper import (
    EXAMPLE_PROSPECTS_PATH,
    PROSPECTS_PATH,
    get_active_vertical,
    load_config,
    load_prospects,
    scrape_prospect,
)

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
ENRICHED_CSV_PATH = OUTPUT_DIR / "enriched_leads.csv"
BATCH_JSON_PATH = OUTPUT_DIR / "new_clients_batch.json"

# gemini-2.5-flash returns 404 "no longer available to new users" for new API keys.
# Override without code changes by adding GEMINI_MODEL=<model> to .env.
DEFAULT_MODEL_NAME = "gemini-3.5-flash"
PLACEHOLDER_KEY = "your_google_ai_studio_api_key_here"
SECONDS_BETWEEN_GEMINI_CALLS = 3
RATE_LIMIT_BACKOFF_SECONDS = 30
RETRYABLE_STATUS_CODES = {429, 500, 503}  # rate limit / transient server overload

HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

CSV_COLUMNS = [
    "company_name", "city", "website_url", "qualified", "fit_score",
    "emails", "phones", "primary_hex", "accent_hex", "qualification_reason",
    "cold_email_subject", "cold_email_body",
]


class LeadAssessment(BaseModel):
    """Structured output schema Gemini must return."""

    qualified: bool = Field(description="True only if the company matches the ideal customer profile.")
    fit_score: int = Field(description="Fit score from 1 (poor fit) to 10 (perfect fit).")
    qualification_reason: str = Field(description="One or two plain sentences explaining the decision.")
    recommended_primary_hex: str = Field(description="Primary brand color as #RRGGBB.")
    recommended_accent_hex: str = Field(description="Accent color as #RRGGBB.")
    cold_email_subject: str = Field(description="Short, specific subject line. No clickbait.")
    cold_email_body: str = Field(description="Plain-text cold email body under the word limit.")


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def fail(message: str) -> None:
    """Print a friendly error and exit without a traceback."""
    print()
    print("[ERROR] " + message)
    print()
    sys.exit(1)


def load_api_key() -> str:
    load_dotenv(BASE_DIR / ".env")
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not key or key == PLACEHOLDER_KEY:
        fail(
            "GEMINI_API_KEY is missing or still set to the placeholder.\n"
            "        1. Get a free key at https://aistudio.google.com/apikey\n"
            "        2. Open the .env file in this folder with Notepad\n"
            "        3. Replace the placeholder so the line reads: GEMINI_API_KEY=your_real_key\n"
            "        4. Save the file and run the agent again."
        )
    return key


def load_vertical() -> tuple[str, dict]:
    try:
        config = load_config()
    except FileNotFoundError:
        fail("vertical_config.json was not found next to agent.py.")
    except json.JSONDecodeError as exc:
        fail(f"vertical_config.json is not valid JSON: {exc}")
    try:
        vertical = get_active_vertical(config)
    except KeyError as exc:
        fail(str(exc).strip("'\""))
    return config.get("activeVertical", ""), vertical


def load_prospect_rows() -> list[dict]:
    if PROSPECTS_PATH.exists():
        path = PROSPECTS_PATH
    elif EXAMPLE_PROSPECTS_PATH.exists():
        print("[WARN] prospects.csv not found - using prospects.example.csv sample data instead.")
        print("       Create prospects.csv (columns: company_name,city,website_url) for your own leads.")
        path = EXAMPLE_PROSPECTS_PATH
    else:
        fail("prospects.csv not found. Create it with columns: company_name,city,website_url")
    rows = load_prospects(path)
    if not rows:
        fail(f"{path.name} has no rows with a website_url.")
    return rows


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

def build_prompt(vertical: dict, scraped: dict) -> str:
    template = vertical.get("demoOutputTemplate", {})
    word_limit = vertical.get("emailWordLimit", 85)
    facts = {
        "company_name": scraped["company_name"],
        "city": scraped["city"],
        "website_url": scraped["final_url"] or scraped["website_url"],
        "page_title": scraped["page_title"],
        "meta_description": scraped["meta_description"],
        "brand_hex_colors_found": scraped["brand_hex_colors"],
        "disqualifier_keyword_matches": scraped["disqualifier_matches"],
    }
    return f"""You are a B2B lead qualification analyst for the "{vertical.get('displayName')}" vertical in {vertical.get('targetRegion')}.

IDEAL CUSTOMER PROFILE:
{vertical.get('idealCustomerProfile')}

SERVICE KEYWORDS (signals of a good fit): {', '.join(vertical.get('serviceKeywords', []))}
DISQUALIFIER KEYWORDS (signals they already have the product we sell): {', '.join(vertical.get('disqualifierKeywords', []))}

OUR OFFER / PITCH ANGLE:
{vertical.get('pitchAngle')}

SCRAPED FACTS (JSON):
{json.dumps(facts, indent=2)}

SCRAPED HOMEPAGE TEXT (truncated):
\"\"\"{scraped['clean_text_snippet']}\"\"\"

INSTRUCTIONS:
1. Decide "qualified": true only if this is a local contractor in the target region that matches the ideal customer profile.
   - Disqualifier matches are whole-word keyword hits in the page HTML/text. A hit can still be incidental
     (e.g. a blog post mentioning a competitor). Disqualify only if they really already offer an instant online estimate/quote tool.
   - Disqualify national franchises/lead-gen directories, out-of-region companies, or unrelated businesses.
2. "fit_score": integer 1-10 (10 = perfect fit). Unqualified leads should score 1-4.
3. "qualification_reason": 1-2 plain sentences citing specific evidence from the page.
4. Colors: pick "recommended_primary_hex" and "recommended_accent_hex" from brand_hex_colors_found when they look like real brand colors.
   Otherwise use the defaults: primary {template.get('primaryColor', '#1E3A8A')}, accent {template.get('accentColor', '#F59E0B')}.
   Both must be exactly #RRGGBB format.
5. Cold email (write it even if unqualified):
   - "cold_email_body" MUST be under {word_limit} words. Plain text, no markdown, no placeholders like [Name].
   - Reference 1-2 specific services, cities, or details from their page so it is clearly personalized.
   - Use the pitch angle. Plain, friendly, direct language. No buzzwords (no "leverage", "synergy", "game-changer", "revolutionize", "cutting-edge").
   - End with one low-pressure question as the call to action. Sign off simply, without a name.
   - "cold_email_subject": under 8 words, specific to the company.
"""


def get_model_name() -> str:
    return (os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_MODEL_NAME


def call_gemini(client: genai.Client, prompt: str) -> LeadAssessment:
    """Call Gemini with structured output; retry once on rate limits or overload."""
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=LeadAssessment,
        temperature=0.4,
    )
    for attempt in (1, 2):
        try:
            response = client.models.generate_content(model=get_model_name(), contents=prompt, config=config)
            if response.parsed is not None:
                return response.parsed
            return LeadAssessment.model_validate_json(response.text)
        except genai_errors.APIError as exc:
            if exc.code in RETRYABLE_STATUS_CODES and attempt == 1:
                print(f"         Gemini busy ({exc.code}) - waiting {RATE_LIMIT_BACKOFF_SECONDS}s and retrying...")
                time.sleep(RATE_LIMIT_BACKOFF_SECONDS)
                continue
            raise
    raise RuntimeError("Gemini call failed after retry")


def short_error(exc: Exception) -> str:
    """One-line, human-readable error reason (no raw JSON dumps)."""
    if isinstance(exc, genai_errors.APIError):
        message = (getattr(exc, "message", None) or str(exc)).strip()
        return f"{exc.code} {getattr(exc, 'status', '') or ''}: {message}".replace("  ", " ")
    return f"{type(exc).__name__}: {exc}"


def word_count(text: str) -> int:
    return len(text.split())


def safe_hex(value: str, fallback: str) -> str:
    value = (value or "").strip()
    return value.upper() if HEX_RE.match(value) else fallback.upper()


# ---------------------------------------------------------------------------
# Lead processing
# ---------------------------------------------------------------------------

def base_lead(scraped: dict, template: dict) -> dict:
    return {
        "company_name": scraped["company_name"],
        "city": scraped["city"],
        "website_url": scraped["website_url"],
        "qualified": False,
        "fit_score": 0,
        "emails": scraped["emails"],
        "phones": scraped["phones"],
        "primary_hex": template.get("primaryColor", "#1E3A8A"),
        "accent_hex": template.get("accentColor", "#F59E0B"),
        "qualification_reason": "",
        "cold_email_subject": "",
        "cold_email_body": "",
        "outcome": "disqualified",
    }


def enrich_with_gemini(client: genai.Client, vertical: dict, scraped: dict, lead: dict) -> dict:
    template = vertical.get("demoOutputTemplate", {})
    word_limit = int(vertical.get("emailWordLimit", 85))
    try:
        result = call_gemini(client, build_prompt(vertical, scraped))
    except Exception as exc:  # network/API/parse errors must not stop the batch
        lead["qualification_reason"] = f"AI error: {short_error(exc)}"
        lead["outcome"] = "error"
        return lead

    words = word_count(result.cold_email_body)
    if words >= word_limit:
        print(f"         Note: email is {words} words (limit {word_limit}); review before sending.")

    lead.update(
        qualified=bool(result.qualified),
        fit_score=max(1, min(10, int(result.fit_score))),
        primary_hex=safe_hex(result.recommended_primary_hex, template.get("primaryColor", "#1E3A8A")),
        accent_hex=safe_hex(result.recommended_accent_hex, template.get("accentColor", "#F59E0B")),
        qualification_reason=result.qualification_reason.strip(),
        cold_email_subject=result.cold_email_subject.strip(),
        cold_email_body=result.cold_email_body.strip(),
        outcome="qualified" if result.qualified else "disqualified",
    )
    return lead


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "client"


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def write_enriched_csv(leads: list[dict]) -> None:
    with open(ENRICHED_CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for lead in leads:
            row = dict(lead)
            row["emails"] = "; ".join(lead["emails"])
            row["phones"] = "; ".join(lead["phones"])
            writer.writerow(row)


def write_batch_json(leads: list[dict], vertical: dict) -> int:
    template = vertical.get("demoOutputTemplate", {})
    batch: dict[str, dict] = {}
    for lead in leads:
        if not lead["qualified"]:
            continue
        slug = base_slug = slugify(lead["company_name"])
        n = 2
        while slug in batch:
            slug = f"{base_slug}-{n}"
            n += 1
        batch[slug] = {
            "companyName": lead["company_name"],
            "city": lead["city"],
            "primaryColor": lead["primary_hex"],
            "accentColor": lead["accent_hex"],
            "ratePerSqFt": template.get("defaultRatePerSqFt", 0.0),
            "ctaText": template.get("ctaText", ""),
            "contactEmail": lead["emails"][0] if lead["emails"] else "",
            "contactPhone": lead["phones"][0] if lead["phones"] else "",
        }
    with open(BATCH_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(batch, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return len(batch)


def print_summary(leads: list[dict], vertical_name: str) -> None:
    counts = {"qualified": 0, "disqualified": 0, "unreachable": 0, "error": 0}
    for lead in leads:
        counts[lead["outcome"]] += 1

    print()
    print("=" * 64)
    print(f"  RESULTS - {vertical_name}")
    print("=" * 64)
    print(f"  {'Company':<34}{'Score':>6}   Result")
    print("  " + "-" * 60)
    for lead in leads:
        print(f"  {lead['company_name'][:33]:<34}{lead['fit_score']:>6}   {lead['outcome'].upper()}")
    print("  " + "-" * 60)
    print(f"  Total processed:     {len(leads)}")
    print(f"  Qualified:           {counts['qualified']}")
    print(f"  Disqualified:        {counts['disqualified']}")
    print(f"  Unreachable:         {counts['unreachable']}")
    if counts["error"]:
        print(f"  AI errors:           {counts['error']}")
    print()
    print(f"  Enriched leads CSV:  {ENRICHED_CSV_PATH}")
    print(f"  New clients JSON:    {BATCH_JSON_PATH}")
    print("=" * 64)


def main() -> None:
    # Avoid crashes on Windows consoles when a page contains unusual characters.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    api_key = load_api_key()
    vertical_key, vertical = load_vertical()
    template = vertical.get("demoOutputTemplate", {})
    prospects = load_prospect_rows()
    client = genai.Client(api_key=api_key)

    print(f"Vertical: {vertical.get('displayName', vertical_key)} ({vertical.get('targetRegion', '')})")
    print(f"Model:    {get_model_name()}")
    print(f"Leads:    {len(prospects)}")
    print()

    leads: list[dict] = []
    gemini_calls = 0
    total = len(prospects)
    for i, row in enumerate(prospects, start=1):
        name = (row.get("company_name") or "").strip() or "(unnamed)"
        city = (row.get("city") or "").strip()
        url = (row.get("website_url") or "").strip()

        print(f"[{i}/{total}] Scraping {name} ({url})...")
        scraped = scrape_prospect(name, city, url, vertical)
        lead = base_lead(scraped, template)

        if scraped["status"] == "unreachable":
            lead["qualification_reason"] = f"Unreachable: {scraped['error']}"
            lead["outcome"] = "unreachable"
            print(f"         Unreachable - {scraped['error']}. Skipping AI step.")
            leads.append(lead)
            continue

        if gemini_calls:
            time.sleep(SECONDS_BETWEEN_GEMINI_CALLS)
        print("         Analyzing with Gemini...")
        lead = enrich_with_gemini(client, vertical, scraped, lead)
        gemini_calls += 1
        print(f"         -> {lead['outcome'].upper()} (fit score {lead['fit_score']})")
        if lead["outcome"] == "error":
            print(f"            Reason: {lead['qualification_reason'][:300]}")
        leads.append(lead)

    leads.sort(key=lambda l: l["fit_score"], reverse=True)
    OUTPUT_DIR.mkdir(exist_ok=True)
    write_enriched_csv(leads)
    write_batch_json(leads, vertical)
    print_summary(leads, vertical.get("displayName", vertical_key))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped by user.")
        sys.exit(130)
    except PermissionError as exc:
        fail(f"Could not write a file - is it open in Excel? Close it and try again.\n        ({exc})")
