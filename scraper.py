"""Deterministic website scraper for the DFW Lead Enrichment Agent.

Fetches one prospect's homepage and pulls out structured facts (contact info,
brand colors, disqualifier matches, and a clean text snippet) without any AI.
Business rules such as disqualifier keywords come from vertical_config.json.
"""

from __future__ import annotations

import csv
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "vertical_config.json"
PROSPECTS_PATH = BASE_DIR / "prospects.csv"
EXAMPLE_PROSPECTS_PATH = BASE_DIR / "prospects.example.csv"

REQUEST_TIMEOUT_SECONDS = 10
MAX_SNIPPET_CHARS = 3500
MAX_BRAND_COLORS = 3

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK_EMAIL_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico",
    ".css", ".js",
)
JUNK_EMAIL_DOMAINS = (
    "sentry.io", "wixpress.com", "sentry-next.wixpress.com",
    "example.com", "domain.com", "email.com", "yourdomain.com",
)

# US numbers like (214) 555-1234, 214.555.1234, 214-555-1234, +1 214 555 1234.
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?([2-9]\d{2})[\s.\-]?(\d{4})(?!\d)"
)

HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
CSS_VAR_COLOR_RE = re.compile(
    r"--[\w-]+\s*:\s*(#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3}))\b"
)

NON_VISIBLE_TAGS = ("script", "style", "noscript", "svg", "template", "iframe", "head")


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_config(path: Path | str = CONFIG_PATH) -> dict:
    """Load vertical_config.json."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_active_vertical(config: dict) -> dict:
    """Return the active vertical's profile.

    Accepts either the full config (with "activeVertical" and "verticals")
    or an already-resolved vertical profile.
    """
    if "verticals" not in config:
        return config
    active = config.get("activeVertical")
    verticals = config["verticals"]
    if active not in verticals:
        raise KeyError(
            f"activeVertical '{active}' not found in vertical_config.json "
            f"(available: {', '.join(verticals)})"
        )
    return verticals[active]


# ---------------------------------------------------------------------------
# Extraction helpers
# ---------------------------------------------------------------------------

def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url and not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def _is_junk_email(email: str) -> bool:
    lower = email.lower()
    if lower.endswith(JUNK_EMAIL_SUFFIXES):
        return True
    domain = lower.rsplit("@", 1)[-1]
    return any(domain == d or domain.endswith("." + d) for d in JUNK_EMAIL_DOMAINS)


def _extract_emails(soup: BeautifulSoup, raw_html: str) -> list[str]:
    found: list[str] = []
    for a in soup.select('a[href^="mailto:" i]'):
        addr = unquote(a["href"].split(":", 1)[1].split("?", 1)[0]).strip()
        found.extend(EMAIL_RE.findall(addr))
    found.extend(EMAIL_RE.findall(raw_html))

    unique: list[str] = []
    seen: set[str] = set()
    for email in found:
        email = email.strip(".").lower()
        if email not in seen and not _is_junk_email(email):
            seen.add(email)
            unique.append(email)
    return unique


def _format_phone(area: str, prefix: str, line: str) -> str:
    return f"({area}) {prefix}-{line}"


def _extract_phones(soup: BeautifulSoup, visible_text: str) -> list[str]:
    candidates: list[str] = []
    for a in soup.select('a[href^="tel:" i]'):
        candidates.append(unquote(a["href"].split(":", 1)[1]))
    candidates.append(visible_text)

    unique: list[str] = []
    seen: set[str] = set()
    for chunk in candidates:
        for area, prefix, line in PHONE_RE.findall(chunk):
            phone = _format_phone(area, prefix, line)
            if phone not in seen:
                seen.add(phone)
                unique.append(phone)
    return unique


def _normalize_hex(color: str) -> str | None:
    """Return #RRGGBB uppercase, or None for grayscale (incl. white/black)."""
    h = color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    elif len(h) == 8:
        h = h[:6]  # drop alpha channel
    h = h.upper()
    if h[0:2] == h[2:4] == h[4:6]:
        # Grayscale tones (#FFFFFF, #000000, #333333, ...) are rarely brand colors.
        return None
    return f"#{h}"


def _extract_brand_colors(soup: BeautifulSoup) -> list[str]:
    """Rank likely brand colors: theme-color > CSS variables > inline/style usage."""
    scores: Counter[str] = Counter()

    for meta in soup.find_all("meta", attrs={"name": re.compile(r"^theme-color$", re.I)}):
        for match in HEX_COLOR_RE.findall(meta.get("content", "")):
            color = _normalize_hex(match)
            if color:
                scores[color] += 100

    css_chunks = [tag.get_text() for tag in soup.find_all("style")]
    css_chunks += [tag.get("style", "") for tag in soup.find_all(style=True)]

    for chunk in css_chunks:
        for match in CSS_VAR_COLOR_RE.findall(chunk):
            color = _normalize_hex(match)
            if color:
                scores[color] += 5
        for match in HEX_COLOR_RE.findall(chunk):
            color = _normalize_hex(match)
            if color:
                scores[color] += 1

    return [color for color, _ in scores.most_common(MAX_BRAND_COLORS)]


def _visible_text(soup: BeautifulSoup) -> str:
    body = soup.body or soup
    for tag in body.find_all(NON_VISIBLE_TAGS):
        tag.decompose()
    text = body.get_text(separator=" ")
    return re.sub(r"\s+", " ", text).strip()


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Whole-word, case-insensitive pattern for a keyword or phrase.

    "roofr" matches "Roofr" or "app.roofr.com" but not "roofrepair";
    spaces inside a phrase match any run of whitespace.
    """
    parts = [re.escape(p) for p in keyword.strip().split()]
    body = r"\s+".join(parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])", re.IGNORECASE)


def _find_disqualifiers(keywords: list[str], raw_html: str, visible_text: str) -> list[str]:
    haystack = raw_html + " " + visible_text
    return [kw for kw in keywords if kw.strip() and _keyword_pattern(kw).search(haystack)]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def scrape_prospect(company_name: str, city: str, website_url: str, config: dict) -> dict:
    """Scrape one prospect's homepage and return structured facts.

    Never raises for network/HTTP problems: returns status "unreachable"
    with an error message instead.
    """
    vertical = get_active_vertical(config)
    disqualifier_keywords = vertical.get("disqualifierKeywords", [])
    url = _normalize_url(website_url)

    result: dict = {
        "company_name": company_name,
        "city": city,
        "website_url": url,
        "final_url": None,
        "status": "unreachable",
        "http_status": None,
        "error": None,
        "page_title": "",
        "meta_description": "",
        "emails": [],
        "phones": [],
        "brand_hex_colors": [],
        "disqualifier_matches": [],
        "clean_text_snippet": "",
    }

    if not url:
        result["error"] = "No website URL provided"
        return result

    try:
        response = requests.get(
            url, headers=HEADERS, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=True
        )
        result["http_status"] = response.status_code
        result["final_url"] = response.url
        response.raise_for_status()
    except requests.exceptions.Timeout:
        result["error"] = f"Timed out after {REQUEST_TIMEOUT_SECONDS} seconds"
        return result
    except requests.exceptions.HTTPError as exc:
        result["error"] = f"HTTP error {exc.response.status_code}: {exc.response.reason}"
        return result
    except requests.exceptions.RequestException as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    raw_html = response.text
    soup = BeautifulSoup(response.content, "html.parser")

    title_tag = soup.find("title")
    result["page_title"] = re.sub(r"\s+", " ", title_tag.get_text()).strip() if title_tag else ""

    meta_desc = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if meta_desc is None:
        meta_desc = soup.find("meta", attrs={"property": re.compile(r"^og:description$", re.I)})
    result["meta_description"] = (meta_desc.get("content", "") if meta_desc else "").strip()

    # Colors and emails read the full document before non-visible tags are removed.
    result["brand_hex_colors"] = _extract_brand_colors(soup)
    result["emails"] = _extract_emails(soup, raw_html)

    visible_text = _visible_text(soup)
    result["phones"] = _extract_phones(soup, visible_text)
    result["disqualifier_matches"] = _find_disqualifiers(disqualifier_keywords, raw_html, visible_text)
    result["clean_text_snippet"] = visible_text[:MAX_SNIPPET_CHARS]
    result["status"] = "ok"
    return result


def load_prospects(path: Path | str = PROSPECTS_PATH) -> list[dict]:
    """Read prospects CSV (company_name, city, website_url)."""
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return [row for row in csv.DictReader(f) if (row.get("website_url") or "").strip()]


def _print_summary(result: dict) -> None:
    print("=" * 60)
    print(f" {result['company_name']} ({result['city']})")
    print("=" * 60)
    print(f" URL:            {result['website_url']}")
    print(f" Status:         {result['status']}  (HTTP {result['http_status']})")
    if result["error"]:
        print(f" Error:          {result['error']}")
        return
    print(f" Final URL:      {result['final_url']}")
    print(f" Title:          {result['page_title']}")
    print(f" Description:    {result['meta_description'][:120]}")
    print(f" Emails:         {', '.join(result['emails']) or '-'}")
    print(f" Phones:         {', '.join(result['phones']) or '-'}")
    print(f" Brand colors:   {', '.join(result['brand_hex_colors']) or '-'}")
    print(f" Disqualifiers:  {', '.join(result['disqualifier_matches']) or 'none'}")
    print(f" Snippet length: {len(result['clean_text_snippet'])} chars")
    print(f" Snippet:        {result['clean_text_snippet'][:200]}...")


if __name__ == "__main__":
    cfg = load_config()
    active_name = cfg.get("activeVertical")
    print(f"Active vertical: {active_name} - {get_active_vertical(cfg).get('displayName')}")

    prospects_file = PROSPECTS_PATH if PROSPECTS_PATH.exists() else EXAMPLE_PROSPECTS_PATH
    prospects = load_prospects(prospects_file)
    if not prospects:
        raise SystemExit(f"No prospects found in {prospects_file.name}")

    first = prospects[0]
    print(f"Scraping first prospect from {prospects_file.name}...\n")
    _print_summary(scrape_prospect(first["company_name"], first["city"], first["website_url"], cfg))
