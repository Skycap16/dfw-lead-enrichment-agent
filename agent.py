"""DFW Lead Enrichment Agent.

Reads prospects.csv, scrapes each website (scraper.py), asks Gemini for a
structured qualification + cold email, runs anti-fluff quality checks
(plus an optional second-pass Gemini "QA judge"), checks each lead's primary
email (free DNS MX lookup, or an optional paid verification API), and writes:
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
import requests
from pydantic import BaseModel, Field

from scraper import (
    EXAMPLE_PROSPECTS_PATH,
    PROSPECTS_PATH,
    check_email_mx,
    get_active_vertical,
    keyword_pattern,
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

THIN_CONTENT_REASON = "Thin or parked webpage content"

# Tier-2 (optional, paid) email verification APIs. Key + provider come from .env.
EMAIL_VERIFY_TIMEOUT_SECONDS = 20
DEFAULT_EMAIL_VERIFY_PROVIDER = "millionverifier"
EMAIL_VERIFY_PROVIDERS = {
    "millionverifier": "https://api.millionverifier.com/api/v3/",
    "zerobounce": "https://api.zerobounce.net/v2/validate",
}
# Provider result -> email_status. Anything not listed maps to "unknown".
MILLIONVERIFIER_STATUS = {"ok": "valid", "catch_all": "catch-all", "invalid": "invalid", "disposable": "invalid"}
ZEROBOUNCE_STATUS = {
    "valid": "valid", "catch-all": "catch-all", "invalid": "invalid",
    "spamtrap": "invalid", "abuse": "invalid", "do_not_mail": "invalid",
}

# Generic filler that makes cold email read as mass-produced. Matched as whole words/phrases.
BANNED_PHRASES = (
    "innovative solutions", "impressed by your website", "came across your website",
    "hope this email finds you well", "hope this finds you well", "i hope you're doing well",
    "take your business to the next level", "next level", "cutting-edge", "cutting edge",
    "game-changer", "game changer", "revolutionize", "leverage", "synergy", "synergies",
    "state-of-the-art", "best-in-class", "world-class", "seamless", "seamlessly",
    "unlock", "skyrocket", "supercharge", "in today's digital", "digital landscape",
    "touch base", "circle back", "win-win",
)

HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

CSV_COLUMNS = [
    "company_name", "city", "website_url", "qualified", "fit_score",
    "emails", "phones", "primary_hex", "accent_hex", "qualification_reason",
    "cold_email_subject", "cold_email_body", "qa_status", "qa_note", "lead_status",
    "email_status", "email_verified",
]


class LeadAssessment(BaseModel):
    """Structured output schema for the main qualification + email call."""

    qualified: bool = Field(description="True only if the company matches the ideal customer profile.")
    fit_score: int = Field(description="Fit score from 1 (poor fit) to 10 (perfect fit).")
    qualification_reason: str = Field(description="One or two plain sentences explaining the decision.")
    recommended_primary_hex: str = Field(description="Primary brand color as #RRGGBB.")
    recommended_accent_hex: str = Field(description="Accent color as #RRGGBB.")
    cold_email_subject: str = Field(description="Short, specific subject line. No clickbait.")
    cold_email_body: str = Field(description="Plain-text cold email body under the word limit.")
    grounding_detail: str = Field(
        description="The exact concrete detail (copied verbatim from the scraped text) that the email references."
    )


class QaVerdict(BaseModel):
    """Structured output schema for the optional second-pass QA judge."""

    qa_status: str = Field(description='Exactly "PASS" or "REVIEW".')
    qa_note: str = Field(description="One short sentence: what is grounded, or exactly what needs fixing.")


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


def load_vertical() -> tuple[str, dict, dict]:
    """Return (active vertical key, vertical profile, full config)."""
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
    return config.get("activeVertical", ""), vertical, config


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
# Prompts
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
    banned = ", ".join(f'"{p}"' for p in BANNED_PHRASES)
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
   - GROUNDING (mandatory): the email must reference at least one concrete detail that appears in the SCRAPED HOMEPAGE TEXT,
     page title, or meta description: a city or service area they name, a specific service (e.g. hail damage repair),
     a certification (e.g. GAF, HAAG, Owens Corning Preferred), a material (e.g. metal, tile, impact-resistant shingles),
     or years in business. Never invent or assume details that are not in the scraped text.
   - Copy that detail verbatim into "grounding_detail" (a short phrase, exactly as written on their page).
   - "cold_email_body" MUST be under {word_limit} words. Plain text, no markdown, no placeholders like [Name].
   - Use the pitch angle. Plain, friendly, direct language, like one local business owner writing to another.
   - NEVER use these generic filler phrases: {banned}.
     Do not compliment their website in general terms; refer to what is actually on it instead.
   - End with one low-pressure question as the call to action. Sign off simply, without a name.
   - "cold_email_subject": under 8 words, specific to the company.
"""


def build_qa_prompt(vertical: dict, scraped: dict, lead: dict) -> str:
    word_limit = vertical.get("emailWordLimit", 85)
    return f"""You are a strict quality auditor for B2B cold emails. Decide whether this email is safe to send.

SCRAPED SOURCE (the ONLY facts the email may rely on about the recipient):
Company: {scraped['company_name']}
Page title: {scraped['page_title']}
Meta description: {scraped['meta_description']}
Homepage text:
\"\"\"{scraped['clean_text_snippet']}\"\"\"

OUR OFFER (claims about our own product are allowed): {vertical.get('pitchAngle')}

EMAIL TO AUDIT:
Subject: {lead['cold_email_subject']}
Body:
\"\"\"{lead['cold_email_body']}\"\"\"

Return "PASS" only if ALL of these are true:
1. Every statement about the recipient company (services, cities, certifications, materials, history, reviews) is supported by the scraped source.
2. It references at least one concrete detail from the scraped source.
3. It contains zero generic filler or flattery (e.g. "innovative solutions", "impressed by your website", "next level", "leverage").
4. It is under {word_limit} words, plain text, and has no placeholders like [Name].
Otherwise return "REVIEW".

"qa_note": one short sentence. For PASS, name the grounded detail. For REVIEW, quote the exact problem phrase and why.
"""


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

class Pacer:
    """Keeps at least `seconds` between Gemini calls (free-tier RPM limits)."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.last = 0.0

    def wait(self) -> None:
        if self.last:
            remaining = self.seconds - (time.monotonic() - self.last)
            if remaining > 0:
                time.sleep(remaining)
        self.last = time.monotonic()


def get_model_name() -> str:
    return (os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_MODEL_NAME


def call_structured(client: genai.Client, pacer: Pacer, prompt: str, schema: type[BaseModel],
                    temperature: float) -> BaseModel:
    """Call Gemini with a Pydantic response_schema; retry once on rate limits or overload."""
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=schema,
        temperature=temperature,
    )
    for attempt in (1, 2):
        pacer.wait()
        try:
            response = client.models.generate_content(model=get_model_name(), contents=prompt, config=config)
            if isinstance(response.parsed, schema):
                return response.parsed
            return schema.model_validate_json(response.text)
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


# ---------------------------------------------------------------------------
# Quality checks
# ---------------------------------------------------------------------------

def word_count(text: str) -> int:
    return len(text.split())


def safe_hex(value: str, fallback: str) -> str:
    value = (value or "").strip()
    return value.upper() if HEX_RE.match(value) else fallback.upper()


def _normalize_for_match(text: str) -> str:
    text = text.lower().replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", text).strip()


def find_banned_phrases(text: str) -> list[str]:
    return [p for p in BANNED_PHRASES if keyword_pattern(p).search(text)]


def local_quality_issues(scraped: dict, lead: dict, grounding_detail: str, word_limit: int) -> list[str]:
    """Deterministic anti-fluff checks that run on every drafted email (no API cost)."""
    issues: list[str] = []
    email_text = f"{lead['cold_email_subject']} {lead['cold_email_body']}"

    banned = find_banned_phrases(email_text)
    if banned:
        issues.append("Generic filler: " + ", ".join(f'"{b}"' for b in banned))

    words = word_count(lead["cold_email_body"])
    if words >= word_limit:
        issues.append(f"{words} words (limit {word_limit})")

    detail = _normalize_for_match(grounding_detail).strip(" .,:;!\"'")
    source = _normalize_for_match(
        f"{scraped['page_title']} {scraped['meta_description']} {scraped['clean_text_snippet']}"
    )
    if not detail:
        issues.append("No concrete page detail cited")
    elif detail not in source:
        issues.append(f'Cited detail "{grounding_detail.strip()}" not found on their page')
    elif detail not in _normalize_for_match(email_text):
        issues.append(f'Cited detail "{grounding_detail.strip()}" not used in the email')
    return issues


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
        "qa_status": "",
        "qa_note": "",
        "email_status": "",
        "email_verified": False,
        "outcome": "disqualified",
    }


def enrich_with_gemini(client: genai.Client, pacer: Pacer, vertical: dict, scraped: dict,
                       lead: dict) -> tuple[dict, str]:
    """Run the main structured call. Returns (lead, grounding_detail)."""
    template = vertical.get("demoOutputTemplate", {})
    try:
        result = call_structured(client, pacer, build_prompt(vertical, scraped), LeadAssessment, 0.4)
    except Exception as exc:  # network/API/parse errors must not stop the batch
        lead["qualification_reason"] = f"AI error: {short_error(exc)}"
        lead["outcome"] = "error"
        return lead, ""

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
    return lead, result.grounding_detail or ""


def run_quality_gate(client: genai.Client, pacer: Pacer, vertical: dict, scraped: dict, lead: dict,
                     grounding_detail: str, use_judge: bool) -> dict:
    """Set qa_status / qa_note from local checks and (optionally) the Gemini QA judge.

    - Local checks run on every drafted email; any issue -> REVIEW.
    - The QA judge runs only for qualified leads (the emails you would send).
    - With the judge off and no local issues, qa_status stays empty (not audited).
    """
    word_limit = int(vertical.get("emailWordLimit", 85))
    issues = local_quality_issues(scraped, lead, grounding_detail, word_limit)

    judge_status, judge_note = "", ""
    if use_judge and lead["qualified"]:
        print("         QA judge: checking grounding...")
        try:
            verdict = call_structured(client, pacer, build_qa_prompt(vertical, scraped, lead), QaVerdict, 0.0)
            judge_status = "PASS" if verdict.qa_status.strip().upper() == "PASS" else "REVIEW"
            judge_note = verdict.qa_note.strip()
        except Exception as exc:
            judge_status, judge_note = "REVIEW", f"QA judge error: {short_error(exc)}"

    if issues:
        lead["qa_status"] = "REVIEW"
        notes = issues + ([judge_note] if judge_note and judge_status == "REVIEW" else [])
        lead["qa_note"] = "; ".join(notes)
    elif judge_status:
        lead["qa_status"] = judge_status
        lead["qa_note"] = judge_note
    else:
        lead["qa_note"] = f'Local checks passed (cites "{grounding_detail.strip()}")' if grounding_detail else ""
    return lead


def load_email_verifier(config: dict) -> tuple[str, str] | None:
    """Return (provider, api_key) when Tier-2 API verification is on, else None (free MX mode)."""
    if not config.get("verifyEmails", False):
        return None
    key = (os.getenv("EMAIL_VERIFY_API_KEY") or "").strip()
    provider = (os.getenv("EMAIL_VERIFY_PROVIDER") or "").strip().lower() or DEFAULT_EMAIL_VERIFY_PROVIDER
    if not key:
        print("[WARN] verifyEmails is on but EMAIL_VERIFY_API_KEY is empty in .env - using the free MX check.")
        return None
    if provider not in EMAIL_VERIFY_PROVIDERS:
        print(f"[WARN] EMAIL_VERIFY_PROVIDER '{provider}' is not supported "
              f"(use {' or '.join(EMAIL_VERIFY_PROVIDERS)}) - using the free MX check.")
        return None
    return provider, key


def verify_email_api(email: str, provider: str, api_key: str) -> tuple[str, str]:
    """Tier-2 check via the provider's REST API. Returns (email_status, error note)."""
    if provider == "zerobounce":
        params = {"api_key": api_key, "email": email, "ip_address": ""}
    else:
        params = {"api": api_key, "email": email, "timeout": 10}
    try:
        resp = requests.get(EMAIL_VERIFY_PROVIDERS[provider], params=params, timeout=EMAIL_VERIFY_TIMEOUT_SECONDS)
    except requests.exceptions.Timeout:
        return "unknown", "verification API timed out"
    except requests.exceptions.RequestException as exc:
        # Never print the exception text itself: it can contain the request URL with the API key.
        return "unknown", f"verification API unreachable ({type(exc).__name__})"
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return "unknown", f"unexpected verification API response (HTTP {resp.status_code})"
    error = str(data.get("error") or "").strip()
    if error or not resp.ok:
        return "unknown", f"verification API error (HTTP {resp.status_code}): {(error or resp.reason)[:120]}"
    if provider == "zerobounce":
        return ZEROBOUNCE_STATUS.get(str(data.get("status", "")).lower(), "unknown"), ""
    return MILLIONVERIFIER_STATUS.get(str(data.get("result", "")).lower(), "unknown"), ""


def check_lead_email(lead: dict, verifier: tuple[str, str] | None) -> dict:
    """Set email_status / email_verified for the lead's primary email.

    Every lead with an email gets the free Tier-1 MX check. When API mode is on,
    qualified leads whose domain has MX records also get the Tier-2 API check.
    Catch-all addresses are kept and flagged, never dropped.
    """
    if not lead["emails"]:
        return lead
    email = lead["emails"][0]
    status = check_email_mx(email)
    note = ""
    if verifier and lead["qualified"] and status != "invalid_mx":  # no MX = undeliverable; save the credit
        status, note = verify_email_api(email, *verifier)
    lead["email_status"] = status
    lead["email_verified"] = status == "valid"
    print(f"         Email check: {email} -> {status.upper().replace('_', ' ')}" + (f" ({note})" if note else ""))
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
            row["lead_status"] = lead["outcome"]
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
    counts = {"qualified": 0, "disqualified": 0, "thin_content": 0, "unreachable": 0, "error": 0}
    for lead in leads:
        counts[lead["outcome"]] += 1
    qa_review = sum(1 for lead in leads if lead["qa_status"] == "REVIEW")

    print()
    print("=" * 64)
    print(f"  RESULTS - {vertical_name}")
    print("=" * 64)
    print(f"  {'Company':<32}{'Score':>6}   {'Result':<13}QA")
    print("  " + "-" * 60)
    for lead in leads:
        print(f"  {lead['company_name'][:31]:<32}{lead['fit_score']:>6}   "
              f"{lead['outcome'].upper():<13}{lead['qa_status'] or '-'}")
    print("  " + "-" * 60)
    print(f"  Total processed:     {len(leads)}")
    print(f"  Qualified:           {counts['qualified']}")
    print(f"  Disqualified:        {counts['disqualified']}")
    print(f"  Thin / parked:       {counts['thin_content']}")
    print(f"  Unreachable:         {counts['unreachable']}")
    if counts["error"]:
        print(f"  AI errors:           {counts['error']}")
    print(f"  Emails to review:    {qa_review}")
    print()
    print(f"  Enriched leads CSV:  {ENRICHED_CSV_PATH}")
    print(f"  New clients JSON:    {BATCH_JSON_PATH}")
    print("=" * 64)


def main() -> None:
    # Avoid crashes on Windows consoles when a page contains unusual characters.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    api_key = load_api_key()
    vertical_key, vertical, config = load_vertical()
    use_judge = bool(config.get("enableQaJudge", False))
    verifier = load_email_verifier(config)
    template = vertical.get("demoOutputTemplate", {})
    prospects = load_prospect_rows()
    client = genai.Client(api_key=api_key)
    pacer = Pacer(SECONDS_BETWEEN_GEMINI_CALLS)

    print(f"Vertical: {vertical.get('displayName', vertical_key)} ({vertical.get('targetRegion', '')})")
    print(f"Model:    {get_model_name()}")
    print(f"QA judge: {'ON (second Gemini pass for qualified leads)' if use_judge else 'OFF'}")
    print(f"Emails:   {f'API verification ({verifier[0]}) for qualified leads + free MX check' if verifier else 'free DNS MX check'}")
    print(f"Leads:    {len(prospects)}")
    print()

    leads: list[dict] = []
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

        if scraped["status"] == "thin_content":
            lead["qualification_reason"] = THIN_CONTENT_REASON
            lead["qa_note"] = scraped["error"] or ""
            lead["outcome"] = "thin_content"
            print(f"         Thin content - {scraped['error']}. Skipping AI step.")
            leads.append(check_lead_email(lead, verifier))
            continue

        print("         Analyzing with Gemini...")
        lead, grounding_detail = enrich_with_gemini(client, pacer, vertical, scraped, lead)
        if lead["outcome"] != "error":
            lead = run_quality_gate(client, pacer, vertical, scraped, lead, grounding_detail, use_judge)

        qa = f", QA {lead['qa_status']}" if lead["qa_status"] else ""
        print(f"         -> {lead['outcome'].upper()} (fit score {lead['fit_score']}{qa})")
        if lead["outcome"] == "error":
            print(f"            Reason: {lead['qualification_reason'][:300]}")
        elif lead["qa_status"] == "REVIEW":
            print(f"            QA note: {lead['qa_note'][:300]}")
        leads.append(check_lead_email(lead, verifier))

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
