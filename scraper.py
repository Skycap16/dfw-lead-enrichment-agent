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
from urllib.parse import unquote, urljoin, urlparse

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
CSS_VAR_DECL_RE = re.compile(r"(--[\w-]+)\s*:\s*([^;}]*)")

# --- Brand color heuristics -------------------------------------------------
# CSS variables injected by site builders / frameworks rather than the business.
PLATFORM_VAR_PREFIXES = ("--wp-", "--wp--", "--wix", "--bs-", "--e-a-", "--oxy")
# Inline <style id="..."> blocks emitted by WordPress core (preset palettes, gradients).
PLATFORM_STYLE_ID_RE = re.compile(r"^(global-styles|wp-|classic-theme|core-block)", re.IGNORECASE)
# A color must be used at least this much (weighted) to count; single stray uses are noise.
MIN_COLOR_SCORE = 2
# Variable names that usually hold the site's real brand palette
# (e.g. Elementor global colors, theme "--color-accent", "--brand-primary").
BRAND_VAR_HINT_RE = re.compile(r"primary|secondary|accent|brand|e-global-color", re.IGNORECASE)
# Variable names for neutral UI tones, never the brand (e.g. --color-gray-200).
NEUTRAL_VAR_RE = re.compile(r"gr[ae]y|neutral|muted|shadow|border|overlay", re.IGNORECASE)
# Default colors shipped by WordPress, Wix, Elementor, Bootstrap, and common themes.
PLATFORM_DEFAULT_COLORS = frozenset({
    # WordPress core preset palette, admin theme, block editor, default button
    "#ABB8C3", "#F78DA7", "#CF2E2E", "#FF6900", "#FCB900", "#7BDCB5", "#00D084",
    "#8ED1FC", "#0693E3", "#9B51E0", "#007CBA", "#006BA1", "#005A87", "#2271B1",
    "#135E96", "#3858E9", "#7A00DF", "#32373C", "#1E1E1E", "#CC1818", "#F0B849",
    # Wix editor / UI blues
    "#116DFF", "#3899EC", "#0F62E6", "#4EB7F5",
    # Oxygen builder navigation default, browser default link blue
    "#4831B0", "#0000FF",
    # Elementor default globals, Hello Elementor link pink
    "#6EC1E4", "#54595F", "#7A7A7A", "#61CE70", "#CC3366", "#333366",
    # Bootstrap defaults
    "#007BFF", "#0D6EFD", "#6C757D", "#28A745", "#198754", "#DC3545", "#FFC107",
    "#17A2B8", "#0DCAF0",
})
# Stylesheets that never contain the business's own colors.
SKIP_STYLESHEET_PARTS = (
    "/wp-includes/", "/wp-admin/", "/wp-content/plugins/", "/mu-plugins/",
    "/elementor/css/custom-", "font-awesome", "fontawesome", "fonts.googleapis",
    "bootstrap", "animate",
)
SITE_CSS_FILE_RE = re.compile(r"/uploads/.*(post-\d+|universal|global|kit|/\d+)\.css", re.IGNORECASE)
MAX_STYLESHEETS = 3
STYLESHEET_TIMEOUT_SECONDS = 5
MAX_STYLESHEET_CHARS = 400_000
SIMILAR_COLOR_DISTANCE = 48  # RGB distance under which two shades count as one color

NON_VISIBLE_TAGS = ("script", "style", "noscript", "svg", "template", "iframe", "head")

# --- Thin / parked page detection -------------------------------------------
MIN_VISIBLE_TEXT_CHARS = 150
THIN_PAGE_SCAN_MAX_CHARS = 1500  # placeholder phrases only count on short pages
THIN_PAGE_MARKERS = {
    "CAPTCHA / bot check": (
        # Not bare "captcha": real contact forms say "protected by reCAPTCHA".
        "complete the captcha", "solve the captcha", "captcha challenge",
        "verify you are human", "are you a robot", "checking your browser",
        "just a moment", "attention required", "enable javascript and cookies",
        "access denied",
    ),
    "Under construction": (
        "under construction", "coming soon", "launching soon", "site is being built",
        "maintenance mode", "we'll be back soon", "website is under maintenance",
    ),
    "Parked domain": (
        "domain is for sale", "domain may be for sale", "buy this domain",
        "this domain is parked", "parked free", "domain for sale",
    ),
}
# Domain-parking services: a hit anywhere in the HTML means the site is parked.
PARKING_HTML_MARKERS = (
    "sedoparking.com", "parkingcrew.net", "bodis.com/", "parklogic.com",
    "dsparking.com", "hugedomains.com/domain_profile", "afternic.com/forsale",
)

# --- Tier-1 email check: DNS MX lookup over HTTPS (free, no extra packages) ---
DNS_OVER_HTTPS_URL = "https://dns.google/resolve"
DNS_TIMEOUT_SECONDS = 5
DNS_STATUS_NOERROR = 0
DNS_STATUS_NXDOMAIN = 3
DNS_TYPE_MX = 15
_MX_CACHE: dict[str, str] = {}  # domain -> result, so each domain is queried once per run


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


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    h = color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _normalize_hex(color: str) -> str | None:
    """Return #RRGGBB uppercase, or None if it is unlikely to be a brand color.

    Rejects near-grays (incl. white/black), near-white/near-black tints, and
    known platform default colors (WordPress, Wix, Elementor, Bootstrap).
    """
    h = color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    elif len(h) == 8:
        h = h[:6]  # drop alpha channel
    h = h.upper()
    hex_color = f"#{h}"
    if hex_color in PLATFORM_DEFAULT_COLORS:
        return None

    r, g, b = (v / 255 for v in _hex_to_rgb(hex_color))
    hi, lo = max(r, g, b), min(r, g, b)
    lightness = (hi + lo) / 2
    if lightness < 0.06 or lightness > 0.94:
        return None
    saturation = (hi - lo) / (1 - abs(2 * lightness - 1))
    if saturation < 0.18:
        return None  # grays and washed-out neutrals are rarely brand colors
    return hex_color


def _same_site(url: str, page_url: str) -> bool:
    def host(u: str) -> str:
        return urlparse(u).netloc.lower().removeprefix("www.")
    return host(url) == host(page_url)


def _pick_site_stylesheets(soup: BeautifulSoup, page_url: str) -> list[str]:
    """Choose a few same-site stylesheets most likely to hold the brand palette."""
    ranked: list[tuple[int, int, str]] = []
    for i, link in enumerate(soup.find_all("link", href=True)):
        rel = [r.lower() for r in (link.get("rel") or [])]
        if "stylesheet" not in rel:
            continue
        url = urljoin(page_url, link["href"])
        lower = url.lower()
        if not _same_site(url, page_url) or any(part in lower for part in SKIP_STYLESHEET_PARTS):
            continue
        if SITE_CSS_FILE_RE.search(lower):
            rank = 0  # page-builder output: Elementor post/kit CSS, Oxygen universal.css
        elif "/wp-content/uploads/" in lower or "/wp-content/themes/" in lower:
            rank = 1
        else:
            rank = 2
        ranked.append((rank, i, url))
    ranked.sort()
    return [url for _, _, url in ranked[:MAX_STYLESHEETS]]


def _fetch_site_stylesheets(soup: BeautifulSoup, page_url: str) -> list[str]:
    """Download up to MAX_STYLESHEETS site stylesheets; failures are skipped."""
    css: list[str] = []
    for url in _pick_site_stylesheets(soup, page_url):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=STYLESHEET_TIMEOUT_SECONDS)
            if resp.ok:
                css.append(resp.text[:MAX_STYLESHEET_CHARS])
        except requests.exceptions.RequestException:
            continue
    return css


def _color_distance(a: str, b: str) -> float:
    return sum((x - y) ** 2 for x, y in zip(_hex_to_rgb(a), _hex_to_rgb(b))) ** 0.5


def _extract_brand_colors(soup: BeautifulSoup, extra_css: list[str] | None = None) -> list[str]:
    """Rank likely brand colors.

    Weights: theme-color meta (100) > brand-named CSS variables such as
    --e-global-color-primary or --color-accent (20) > other non-platform CSS
    variables (5) > any other hex usage (1). Platform variables (--wp-*,
    --wix*, --bs-*, --oxy*), WordPress core inline styles, and platform default
    colors are ignored; colors scoring under MIN_COLOR_SCORE are dropped; and
    near-identical shades (e.g. --accent / --accent-darker) collapse into one.
    """
    scores: Counter[str] = Counter()

    for meta in soup.find_all("meta", attrs={"name": re.compile(r"^theme-color$", re.I)}):
        for match in HEX_COLOR_RE.findall(meta.get("content", "")):
            color = _normalize_hex(match)
            if color:
                scores[color] += 100

    css_chunks = [
        tag.get_text() for tag in soup.find_all("style")
        if not PLATFORM_STYLE_ID_RE.match(tag.get("id") or "")
    ]
    css_chunks += [tag.get("style", "") for tag in soup.find_all(style=True)]
    css_chunks += list(extra_css or [])

    for chunk in css_chunks:
        for m in CSS_VAR_DECL_RE.finditer(chunk):
            name, value = m.group(1).lower(), m.group(2).strip()
            if name.startswith(PLATFORM_VAR_PREFIXES) or NEUTRAL_VAR_RE.search(name):
                continue  # ignore the whole value, including gradients
            if HEX_COLOR_RE.fullmatch(value):
                color = _normalize_hex(value)
                if color:
                    scores[color] += 20 if BRAND_VAR_HINT_RE.search(name) else 5
        # Variable values were scored (or ignored) above; blank them before counting raw uses.
        without_vars = CSS_VAR_DECL_RE.sub(lambda m: m.group(1) + ":", chunk)
        for m in HEX_COLOR_RE.finditer(without_vars):
            color = _normalize_hex(m.group(0))
            if color:
                scores[color] += 1

    picked: list[str] = []
    for color, score in scores.most_common():
        if score < MIN_COLOR_SCORE:
            break
        if all(_color_distance(color, p) >= SIMILAR_COLOR_DISTANCE for p in picked):
            picked.append(color)
        if len(picked) == MAX_BRAND_COLORS:
            break
    return picked


def _visible_text(soup: BeautifulSoup) -> str:
    body = soup.body or soup
    for tag in body.find_all(NON_VISIBLE_TAGS):
        tag.decompose()
    text = body.get_text(separator=" ")
    return re.sub(r"\s+", " ", text).strip()


def detect_thin_content(title: str, visible_text: str, raw_html: str = "") -> str | None:
    """Return a short reason if the page is too thin to judge, else None.

    Thin = under MIN_VISIBLE_TEXT_CHARS of visible text, a domain-parking page,
    or a short page that is really a CAPTCHA / bot check / "under construction".
    Placeholder phrases are only checked on short pages so a real site that
    mentions "coming soon" in passing is not flagged.
    """
    lower_html = raw_html.lower()
    for marker in PARKING_HTML_MARKERS:
        if marker in lower_html:
            return f"Parked domain ({marker})"

    if len(visible_text) < MIN_VISIBLE_TEXT_CHARS:
        return f"Only {len(visible_text)} characters of visible text"

    if len(visible_text) <= THIN_PAGE_SCAN_MAX_CHARS:
        haystack = f"{title} {visible_text}".lower()
        for label, markers in THIN_PAGE_MARKERS.items():
            for marker in markers:
                if marker in haystack:
                    return f'{label} ("{marker}")'
    return None


def keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Whole-word, case-insensitive pattern for a keyword or phrase.

    "roofr" matches "Roofr" or "app.roofr.com" but not "roofrepair";
    spaces inside a phrase match any run of whitespace.
    """
    parts = [re.escape(p) for p in keyword.strip().split()]
    body = r"\s+".join(parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])", re.IGNORECASE)


def _find_disqualifiers(keywords: list[str], raw_html: str, visible_text: str) -> list[str]:
    haystack = raw_html + " " + visible_text
    return [kw for kw in keywords if kw.strip() and keyword_pattern(kw).search(haystack)]


def _lookup_mx(domain: str) -> str:
    try:
        resp = requests.get(
            DNS_OVER_HTTPS_URL,
            params={"name": domain, "type": "MX"},
            headers={"Accept": "application/dns-json"},
            timeout=DNS_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.exceptions.RequestException, ValueError):
        return "unverified"  # timeout / network problem / bad response

    status = data.get("Status")
    if status == DNS_STATUS_NXDOMAIN:
        return "invalid_mx"  # the domain does not exist
    if status != DNS_STATUS_NOERROR:
        return "unverified"  # SERVFAIL etc.: the DNS answer is inconclusive
    # A "null MX" record ("0 .") means the domain explicitly accepts no mail (RFC 7505).
    hosts = [
        str(a.get("data", "")).split()[-1].rstrip(".")
        for a in data.get("Answer") or []
        if a.get("type") == DNS_TYPE_MX and str(a.get("data", "")).strip()
    ]
    return "valid_mx" if any(hosts) else "invalid_mx"


def check_email_mx(email: str) -> str:
    """Tier-1 (free) email check: does the email's domain have mail (MX) servers?

    Uses Google's public DNS-over-HTTPS API through `requests`. Returns
    "valid_mx" (MX records found), "invalid_mx" (no MX records / domain does
    not exist), or "unverified" (timeout or inconclusive DNS answer).
    Each domain is looked up at most once per run.
    """
    email = (email or "").strip().lower()
    domain = email.rsplit("@", 1)[-1].strip(".") if "@" in email else ""
    if not domain or "." not in domain:
        return "invalid_mx"
    if domain not in _MX_CACHE:
        _MX_CACHE[domain] = _lookup_mx(domain)
    return _MX_CACHE[domain]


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
    result["brand_hex_colors"] = _extract_brand_colors(
        soup, _fetch_site_stylesheets(soup, response.url)
    )
    result["emails"] = _extract_emails(soup, raw_html)

    visible_text = _visible_text(soup)
    result["phones"] = _extract_phones(soup, visible_text)
    result["disqualifier_matches"] = _find_disqualifiers(disqualifier_keywords, raw_html, visible_text)
    result["clean_text_snippet"] = visible_text[:MAX_SNIPPET_CHARS]

    thin_reason = detect_thin_content(result["page_title"], visible_text, raw_html)
    if thin_reason:
        result["status"] = "thin_content"
        result["error"] = thin_reason
    else:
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
