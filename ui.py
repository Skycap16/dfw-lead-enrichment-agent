"""Local web dashboard for the DFW Lead Enrichment Agent.

Standard library only (no new packages): serves a single-page dashboard on
http://localhost:8080 that can switch the active vertical, toggle the QA judge
and API email verification, edit prospects.csv, run agent.py with live progress, and browse results.

Run:  python ui.py            (opens your browser automatically)
      python ui.py --no-browser --port 8090
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "vertical_config.json"
PROSPECTS_PATH = BASE_DIR / "prospects.csv"
EXAMPLE_PROSPECTS_PATH = BASE_DIR / "prospects.example.csv"
AGENT_PATH = BASE_DIR / "agent.py"
OUTPUT_DIR = BASE_DIR / "output"
ENRICHED_CSV_PATH = OUTPUT_DIR / "enriched_leads.csv"
BATCH_JSON_PATH = OUTPUT_DIR / "new_clients_batch.json"
ENV_PATH = BASE_DIR / ".env"
EMAIL_VERIFY_PROVIDERS = ("millionverifier", "zerobounce")

HOST = "127.0.0.1"  # never expose the dashboard to the network
DEFAULT_PORT = 8080
PORT_FALLBACK_RANGE = 10
PROSPECT_COLUMNS = ["company_name", "city", "website_url"]
MAX_BODY_BYTES = 1_000_000
MAX_PROSPECT_ROWS = 1000
MAX_LOG_LINES = 400
ALLOWED_HOSTNAMES = {"localhost", "127.0.0.1"}

CONFIG_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Config & prospects
# ---------------------------------------------------------------------------

def read_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def read_env_value(name: str) -> str:
    """Read one value from .env (stdlib only; the value itself never reaches the browser)."""
    value = os.environ.get(name, "")
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            key, sep, val = line.strip().partition("=")
            if sep and key.strip().removeprefix("export ").strip() == name:
                value = val.strip().strip("\"'")
    return value.strip()


def email_verify_view() -> dict:
    provider = read_env_value("EMAIL_VERIFY_PROVIDER").lower() or "millionverifier"
    return {
        "keyConfigured": bool(read_env_value("EMAIL_VERIFY_API_KEY")),
        "provider": provider,
        "providerSupported": provider in EMAIL_VERIFY_PROVIDERS,
    }


def config_view(config: dict) -> dict:
    verticals = {}
    for key, v in config.get("verticals", {}).items():
        verticals[key] = {
            "displayName": v.get("displayName", key),
            "targetRegion": v.get("targetRegion", ""),
            "idealCustomerProfile": v.get("idealCustomerProfile", ""),
            "pitchAngle": v.get("pitchAngle", ""),
            "serviceKeywords": v.get("serviceKeywords", []),
            "disqualifierKeywords": v.get("disqualifierKeywords", []),
            "emailWordLimit": v.get("emailWordLimit", 85),
        }
    return {
        "activeVertical": config.get("activeVertical", ""),
        "enableQaJudge": bool(config.get("enableQaJudge", False)),
        "verifyEmails": bool(config.get("verifyEmails", False)),
        "emailVerify": email_verify_view(),
        "verticals": verticals,
    }


def update_config(changes: dict) -> dict:
    with CONFIG_LOCK:
        config = read_config()
        if "activeVertical" in changes:
            key = changes["activeVertical"]
            if not isinstance(key, str) or key not in config.get("verticals", {}):
                raise ValueError(f"Unknown vertical: {key!r}")
            config["activeVertical"] = key
        if "enableQaJudge" in changes:
            if not isinstance(changes["enableQaJudge"], bool):
                raise ValueError("enableQaJudge must be true or false")
            config["enableQaJudge"] = changes["enableQaJudge"]
        if "verifyEmails" in changes:
            if not isinstance(changes["verifyEmails"], bool):
                raise ValueError("verifyEmails must be true or false")
            config["verifyEmails"] = changes["verifyEmails"]
        write_json_atomic(CONFIG_PATH, config)
        return config_view(config)


def read_prospects_text() -> tuple[str, bool]:
    """Return (csv text, loaded_from_example)."""
    if PROSPECTS_PATH.exists():
        return PROSPECTS_PATH.read_text(encoding="utf-8-sig"), False
    if EXAMPLE_PROSPECTS_PATH.exists():
        return EXAMPLE_PROSPECTS_PATH.read_text(encoding="utf-8-sig"), True
    return ",".join(PROSPECT_COLUMNS) + "\n", True


def save_prospects_text(text: str) -> int:
    """Validate and save prospects CSV text. Returns the number of rows."""
    rows = list(csv.reader(io.StringIO(text.strip())))
    rows = [r for r in rows if any(cell.strip() for cell in r)]
    if not rows:
        raise ValueError("Prospects list is empty.")
    header = [c.strip().lower() for c in rows[0]]
    if header != PROSPECT_COLUMNS:
        raise ValueError("First line must be exactly: " + ",".join(PROSPECT_COLUMNS))
    body = rows[1:]
    if len(body) > MAX_PROSPECT_ROWS:
        raise ValueError(f"Too many rows (max {MAX_PROSPECT_ROWS}).")
    clean: list[list[str]] = []
    for n, row in enumerate(body, start=2):
        if len(row) != 3:
            raise ValueError(f"Line {n} needs 3 values (company_name,city,website_url); found {len(row)}.")
        name, city, url = (c.strip() for c in row)
        if not name or not url:
            raise ValueError(f"Line {n} is missing a company_name or website_url.")
        clean.append([name, city, url])
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(PROSPECT_COLUMNS)
    writer.writerows(clean)
    tmp = PROSPECTS_PATH.with_suffix(".csv.tmp")
    tmp.write_text(buf.getvalue(), encoding="utf-8")
    os.replace(tmp, PROSPECTS_PATH)
    return len(clean)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

def _derive_status(row: dict, qualified: bool) -> str:
    """Fallback for CSVs written before the lead_status column existed."""
    if qualified:
        return "qualified"
    reason = row.get("qualification_reason", "")
    if reason.startswith("Thin"):
        return "thin_content"
    if reason.startswith("Unreachable"):
        return "unreachable"
    if reason.startswith("AI error"):
        return "error"
    return "disqualified"


def load_results() -> dict:
    leads: list[dict] = []
    updated = None
    if ENRICHED_CSV_PATH.exists():
        updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(ENRICHED_CSV_PATH.stat().st_mtime))
        with open(ENRICHED_CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                qualified = (row.get("qualified") or "").strip().lower() == "true"
                try:
                    score = int(row.get("fit_score") or 0)
                except ValueError:
                    score = 0
                leads.append({
                    "company_name": row.get("company_name", ""),
                    "city": row.get("city", ""),
                    "website_url": row.get("website_url", ""),
                    "qualified": qualified,
                    "fit_score": score,
                    "emails": [e for e in (row.get("emails") or "").split("; ") if e],
                    "phones": [p for p in (row.get("phones") or "").split("; ") if p],
                    "primary_hex": row.get("primary_hex", ""),
                    "accent_hex": row.get("accent_hex", ""),
                    "qualification_reason": row.get("qualification_reason", ""),
                    "cold_email_subject": row.get("cold_email_subject", ""),
                    "cold_email_body": row.get("cold_email_body", ""),
                    "qa_status": row.get("qa_status", ""),
                    "qa_note": row.get("qa_note", ""),
                    "lead_status": row.get("lead_status") or _derive_status(row, qualified),
                    # Older CSVs have no email columns: treat them as not checked.
                    "email_status": (row.get("email_status") or "").strip().lower(),
                    "email_verified": (row.get("email_verified") or "").strip().lower() == "true",
                })

    batch: dict = {}
    if BATCH_JSON_PATH.exists():
        try:
            batch = json.loads(BATCH_JSON_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            batch = {}
    by_name = {v.get("companyName"): (slug, v) for slug, v in batch.items() if isinstance(v, dict)}
    for lead in leads:
        match = by_name.get(lead["company_name"]) if lead["qualified"] else None
        lead["calculator"] = {match[0]: match[1]} if match else None

    leads.sort(key=lambda l: l["fit_score"], reverse=True)
    summary = {
        "total": len(leads),
        "qualified": sum(l["lead_status"] == "qualified" for l in leads),
        "disqualified": sum(l["lead_status"] == "disqualified" for l in leads),
        "thin_or_unreachable": sum(l["lead_status"] in ("thin_content", "unreachable", "error") for l in leads),
        "qa_review": sum(l["qa_status"] == "REVIEW" for l in leads),
    }
    return {"leads": leads, "summary": summary, "updated": updated}


# ---------------------------------------------------------------------------
# Agent runner
# ---------------------------------------------------------------------------

class AgentRunner:
    """Runs agent.py as a subprocess and captures its console output."""

    PROGRESS_RE = re.compile(r"^\[(\d+)/(\d+)\]")
    TOTAL_RE = re.compile(r"^Leads:\s+(\d+)")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.log: list[str] = []
        self.current = 0
        self.total = 0
        self.exit_code: int | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        with self.lock:
            if self.running():
                return False
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self.log, self.current, self.total = [], 0, 0
            self.exit_code, self.finished_at = None, None
            self.started_at = time.time()
            self.proc = subprocess.Popen(
                [sys.executable, "-u", str(AGENT_PATH)],
                cwd=str(BASE_DIR), env=env, creationflags=flags,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
            return True

    def _pump(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip()
            print("  [agent] " + line, flush=True)
            with self.lock:
                self.log.append(line)
                if len(self.log) > MAX_LOG_LINES:
                    del self.log[: len(self.log) - MAX_LOG_LINES]
                if m := self.PROGRESS_RE.match(line):
                    self.current, self.total = int(m.group(1)), int(m.group(2))
                elif m := self.TOTAL_RE.match(line):
                    self.total = int(m.group(1))
        code = proc.wait()
        with self.lock:
            self.exit_code = code
            self.finished_at = time.time()

    def status(self) -> dict:
        with self.lock:
            return {
                "running": self.running(),
                "current": self.current,
                "total": self.total,
                "exit_code": self.exit_code,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "log": list(self.log),
            }

    def stop(self) -> None:
        if self.running():
            self.proc.terminate()


RUNNER = AgentRunner()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "LeadDashboard/1.1"

    # -- helpers --------------------------------------------------------------
    def _host_allowed(self) -> bool:
        """Block DNS-rebinding: only answer requests addressed to localhost."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ALLOWED_HOSTNAMES

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return (urlparse(origin).hostname or "").lower() in ALLOWED_HOSTNAMES

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._send(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"error": message}, status)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            raise ValueError("Request too large.")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def log_message(self, fmt: str, *args) -> None:  # keep the console readable
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            super().log_message(fmt, *args)

    # -- routes ---------------------------------------------------------------
    def do_GET(self) -> None:
        if not self._host_allowed():
            return self._error("Forbidden host", HTTPStatus.FORBIDDEN)
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/state":
                text, from_example = read_prospects_text()
                return self._json({
                    "config": config_view(read_config()),
                    "prospects": text,
                    "prospectsFromExample": from_example,
                    "run": RUNNER.status(),
                })
            if path == "/api/run":
                return self._json(RUNNER.status())
            if path == "/api/results":
                return self._json(load_results())
            if path == "/download/enriched_leads.csv":
                if not ENRICHED_CSV_PATH.exists():
                    return self._error("No results yet - run the agent first.", HTTPStatus.NOT_FOUND)
                return self._send(200, ENRICHED_CSV_PATH.read_bytes(), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="enriched_leads.csv"'})
            return self._error("Not found", HTTPStatus.NOT_FOUND)
        except (OSError, json.JSONDecodeError) as exc:
            return self._error(f"{type(exc).__name__}: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:
        # Custom header + JSON content type force a CORS preflight, which this
        # server never approves, so other websites cannot trigger these actions.
        if not (self._host_allowed() and self._origin_allowed()):
            return self._error("Forbidden", HTTPStatus.FORBIDDEN)
        if self.headers.get("X-Dashboard") != "1" or "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._error("Forbidden", HTTPStatus.FORBIDDEN)
        path = urlparse(self.path).path
        try:
            data = self._read_json()
            if path == "/api/config":
                changes = {k: data[k] for k in ("activeVertical", "enableQaJudge", "verifyEmails") if k in data}
                return self._json({"config": update_config(changes)})
            if path == "/api/prospects":
                if RUNNER.running():
                    return self._error("The agent is running - wait for it to finish.", HTTPStatus.CONFLICT)
                count = save_prospects_text(str(data.get("text", "")))
                return self._json({"saved": count})
            if path == "/api/run":
                if not RUNNER.start():
                    return self._error("The agent is already running.", HTTPStatus.CONFLICT)
                return self._json(RUNNER.status())
            return self._error("Not found", HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            return self._error(str(exc))
        except OSError as exc:
            return self._error(f"Could not save: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DFW Lead Enrichment Dashboard</title>
<style>
  :root {
    --bg: #f5f6f8; --panel: #ffffff; --ink: #14171f; --muted: #5b6372; --line: #e2e5ea;
    --brand: #1e3a8a; --brand-ink: #ffffff; --ok: #15803d; --ok-bg: #dcfce7; --warn: #a16207;
    --warn-bg: #fef3c7; --bad: #b91c1c; --bad-bg: #fee2e2; --idle: #475569; --idle-bg: #e2e8f0;
    --info: #1d4ed8; --info-bg: #dbeafe;
    --radius: 12px; --shadow: 0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.08);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0f1218; --panel: #171b23; --ink: #e8ebf1; --muted: #9aa3b2; --line: #2a303b;
      --brand: #3b5bdb; --ok: #4ade80; --ok-bg: #14321f; --warn: #facc15; --warn-bg: #3a2f0b;
      --bad: #f87171; --bad-bg: #3b1515; --idle: #cbd5e1; --idle-bg: #2a303b;
      --info: #93c5fd; --info-bg: #172a4d;
      --shadow: 0 1px 2px rgba(0,0,0,.4);
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--ink);
         font: 15px/1.5 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  header { background: var(--panel); border-bottom: 1px solid var(--line); position: sticky; top: 0; z-index: 5; }
  .bar { max-width: 1280px; margin: 0 auto; padding: 12px 20px; display: flex; gap: 16px;
         align-items: center; flex-wrap: wrap; }
  .title { font-weight: 700; font-size: 17px; margin-right: auto; }
  .title small { display: block; font-weight: 400; color: var(--muted); font-size: 12.5px; }
  label.field { display: flex; align-items: center; gap: 8px; font-size: 13.5px; color: var(--muted); }
  select, textarea, button { font: inherit; color: inherit; }
  select { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 6px 10px; }
  .switch { position: relative; width: 40px; height: 22px; flex: none; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider { position: absolute; inset: 0; background: var(--idle-bg); border-radius: 22px; cursor: pointer; transition: .15s; }
  .slider::before { content: ""; position: absolute; width: 16px; height: 16px; left: 3px; top: 3px;
                    background: #fff; border-radius: 50%; transition: .15s; box-shadow: var(--shadow); }
  .switch input:checked + .slider { background: var(--brand); }
  .switch input:checked + .slider::before { transform: translateX(18px); }
  .switch input:focus-visible + .slider { outline: 2px solid var(--brand); outline-offset: 2px; }
  main { max-width: 1280px; margin: 0 auto; padding: 20px; display: grid; gap: 20px; }
  .panel { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius);
           box-shadow: var(--shadow); padding: 16px 18px; }
  .panel h2 { margin: 0 0 10px; font-size: 15px; }
  .rules { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px 20px; font-size: 13.5px; }
  .rules dt { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
  .rules dd { margin: 2px 0 0; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip { background: var(--idle-bg); color: var(--idle); border-radius: 999px; padding: 1px 9px; font-size: 12.5px; }
  .two { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
  textarea { width: 100%; min-height: 190px; border: 1px solid var(--line); border-radius: 8px; padding: 10px;
             background: var(--bg); font: 13px/1.5 ui-monospace, Consolas, monospace; resize: vertical; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-top: 10px; }
  .btn { border: 1px solid var(--line); background: var(--panel); color: var(--ink); border-radius: 8px; padding: 7px 14px;
         cursor: pointer; font-weight: 600; font-size: 13.5px; text-decoration: none; display: inline-flex; gap: 6px; align-items: center; }
  .btn:hover:not(:disabled) { border-color: var(--brand); }
  .btn.primary { background: var(--brand); border-color: var(--brand); color: var(--brand-ink); }
  .btn:disabled, .btn[aria-disabled="true"] { opacity: .5; cursor: not-allowed; pointer-events: none; }
  .btn.small { padding: 4px 10px; font-size: 12.5px; }
  .hint { color: var(--muted); font-size: 12.5px; }
  .progress { height: 8px; background: var(--idle-bg); border-radius: 8px; overflow: hidden; margin: 6px 0 10px; }
  .progress > div { height: 100%; width: 0; background: var(--brand); transition: width .3s; }
  pre.log { margin: 0; height: 190px; overflow: auto; background: var(--bg); border: 1px solid var(--line);
            border-radius: 8px; padding: 10px; font: 12px/1.5 ui-monospace, Consolas, monospace; white-space: pre-wrap; }
  .status-line { display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 13.5px; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--idle); flex: none; }
  .dot.live { background: var(--ok); animation: pulse 1s infinite alternate; }
  .dot.err { background: var(--bad); }
  @keyframes pulse { to { opacity: .35; } }
  .summary { display: flex; gap: 12px; flex-wrap: wrap; align-items: stretch; }
  .stat { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 10px 16px; min-width: 120px; box-shadow: var(--shadow); }
  .stat b { display: block; font-size: 22px; line-height: 1.2; }
  .stat span { color: var(--muted); font-size: 12.5px; }
  .summary .spacer { flex: 1; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 16px; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); box-shadow: var(--shadow);
          padding: 16px; display: flex; flex-direction: column; gap: 10px; min-width: 0; }
  .card-head { display: flex; gap: 12px; align-items: flex-start; }
  .score { flex: none; width: 46px; height: 46px; border-radius: 10px; display: grid; place-items: center;
           font-weight: 800; font-size: 19px; }
  .score.hi { background: var(--ok-bg); color: var(--ok); }
  .score.mid { background: var(--warn-bg); color: var(--warn); }
  .score.lo { background: var(--bad-bg); color: var(--bad); }
  .score.none { background: var(--idle-bg); color: var(--idle); }
  .card h3 { margin: 0; font-size: 15.5px; overflow-wrap: anywhere; }
  .card .sub { color: var(--muted); font-size: 12.5px; overflow-wrap: anywhere; }
  .card .sub a { color: inherit; }
  .badges { display: flex; gap: 6px; flex-wrap: wrap; }
  .badge { font-size: 11.5px; font-weight: 700; letter-spacing: .03em; border-radius: 6px; padding: 2px 8px; text-transform: uppercase; }
  .b-ok { background: var(--ok-bg); color: var(--ok); }
  .b-warn { background: var(--warn-bg); color: var(--warn); }
  .b-bad { background: var(--bad-bg); color: var(--bad); }
  .b-idle { background: var(--idle-bg); color: var(--idle); }
  .b-info { background: var(--info-bg); color: var(--info); }
  .kv .badge { margin-left: 6px; font-size: 10.5px; padding: 1px 6px; vertical-align: 1px; }
  .toggles { display: flex; gap: 16px; align-items: center; flex-wrap: wrap; }
  .field .mode { font-size: 11.5px; display: block; line-height: 1.2; }
  .mode.on { color: var(--ok); } .mode.off { color: var(--warn); }
  .swatches { display: flex; gap: 14px; flex-wrap: wrap; font-size: 12.5px; color: var(--muted); }
  .swatch { display: inline-flex; align-items: center; gap: 6px; }
  .swatch i { width: 18px; height: 18px; border-radius: 5px; border: 1px solid var(--line); display: inline-block; }
  .kv { font-size: 13px; overflow-wrap: anywhere; }
  .kv b { color: var(--muted); font-weight: 600; }
  .reason { font-size: 13.5px; margin: 0; }
  .email { background: var(--bg); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; font-size: 13.5px; }
  .email .subj { font-weight: 700; margin-bottom: 4px; }
  .email .body { white-space: pre-wrap; overflow-wrap: anywhere; }
  .qa-note { font-size: 12.5px; color: var(--muted); margin: 0; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: auto; }
  .empty { text-align: center; color: var(--muted); padding: 40px 10px; }
  #toast { position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%); background: var(--ink); color: var(--bg);
           padding: 9px 16px; border-radius: 8px; font-size: 13.5px; opacity: 0; transition: opacity .2s; pointer-events: none; z-index: 10; }
  #toast.show { opacity: 1; }
  @media (max-width: 860px) {
    header { position: static; }
    .two { grid-template-columns: 1fr; }
    .grid { grid-template-columns: 1fr; }
    .bar { padding: 10px 14px; }
    main { padding: 14px; }
  }
</style>
</head>
<body>
<header>
  <div class="bar">
    <div class="title">DFW Lead Enrichment Agent<small>Local dashboard &middot; data stays on this computer</small></div>
    <label class="field">Vertical
      <select id="vertical" aria-label="Active vertical"></select>
    </label>
    <div class="toggles">
    <label class="field" title="Runs a second Gemini pass on qualified leads to verify each email is grounded in the scraped page">
      <span class="switch"><input type="checkbox" id="qaJudge" aria-label="QA judge"><span class="slider"></span></span>
      QA judge (grounding audit)
    </label>
    <label class="field" id="verifyField">
      <span class="switch"><input type="checkbox" id="verifyEmails" aria-label="Verify emails (API)" aria-describedby="verifyMode"><span class="slider"></span></span>
      <span>Verify emails (API)<span class="mode" id="verifyMode"></span></span>
    </label>
    </div>
  </div>
</header>

<main>
  <section class="panel" aria-labelledby="rules-h">
    <h2 id="rules-h">Active vertical rules</h2>
    <dl class="rules" id="rules"></dl>
  </section>

  <div class="two">
    <section class="panel" aria-labelledby="prospects-h">
      <h2 id="prospects-h">Prospects <span class="hint" id="prospectsHint"></span></h2>
      <textarea id="prospects" spellcheck="false" aria-label="Prospects CSV"></textarea>
      <div class="row">
        <button class="btn" id="saveBtn">Save Prospects</button>
        <button class="btn primary" id="runBtn">Run Enrichment Agent</button>
        <span class="hint">Columns: company_name,city,website_url</span>
      </div>
    </section>

    <section class="panel" aria-labelledby="run-h">
      <h2 id="run-h">Run status</h2>
      <div class="status-line"><span class="dot" id="runDot"></span><span id="runText">Idle</span></div>
      <div class="progress" aria-hidden="true"><div id="runBar"></div></div>
      <pre class="log" id="runLog" aria-live="polite">No run yet in this session.</pre>
    </section>
  </div>

  <section aria-labelledby="results-h">
    <h2 id="results-h" style="font-size:15px;margin:0 0 10px">Results <span class="hint" id="updated"></span></h2>
    <div class="summary" id="summary"></div>
    <div class="grid" id="cards" style="margin-top:16px"></div>
  </section>
</main>
<div id="toast" role="status"></div>

<script>
const $ = (s) => document.querySelector(s);
const HEX = /^#[0-9a-fA-F]{6}$/;
let state = { config: null, running: false, prospectsDirty: false };
let pollTimer = null;

function el(tag, attrs = {}, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return n;
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Dashboard": "1" },
    body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("show"), 2600);
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = el("textarea", { style: "position:fixed;opacity:0" }); ta.value = text;
    document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
  }
  toast(label + " copied");
}

// ---------- config ----------
function renderConfig() {
  const cfg = state.config;
  const sel = $("#vertical"); sel.replaceChildren();
  for (const [key, v] of Object.entries(cfg.verticals)) {
    sel.append(el("option", { value: key, selected: key === cfg.activeVertical }, v.displayName));
  }
  $("#qaJudge").checked = cfg.enableQaJudge;
  $("#verifyEmails").checked = cfg.verifyEmails;
  const ev = cfg.emailVerify, mode = $("#verifyMode");
  const providerName = ev.provider === "zerobounce" ? "ZeroBounce" : ev.provider === "millionverifier" ? "MillionVerifier" : ev.provider;
  let modeText, modeCls = "";
  if (!ev.keyConfigured) {
    modeText = "No API key - free MX-only";
    if (cfg.verifyEmails) modeCls = "off";
  } else if (!ev.providerSupported) {
    modeText = "Unknown provider - free MX-only"; modeCls = "off";
  } else if (cfg.verifyEmails) {
    modeText = `${providerName} key set - API on`; modeCls = "on";
  } else {
    modeText = `${providerName} key set - free MX-only`;
  }
  mode.textContent = modeText; mode.className = "mode " + modeCls;
  $("#verifyField").title = modeText.replace(" - ", ": ") + ". Off: free DNS MX check on every lead's email. " +
    "On: qualified leads' emails are also verified with your MillionVerifier or ZeroBounce key " +
    `(EMAIL_VERIFY_API_KEY in .env${ev.providerSupported ? "" : `; "${ev.provider}" is not supported`}). ` +
    "Catch-all emails are flagged, never removed.";
  const v = cfg.verticals[cfg.activeVertical] || {};
  const chips = (list) => el("div", { class: "chips" }, (list || []).map((k) => el("span", { class: "chip" }, k)));
  $("#rules").replaceChildren(
    el("div", {}, el("dt", {}, "Region"), el("dd", {}, v.targetRegion || "-")),
    el("div", {}, el("dt", {}, "Ideal customer"), el("dd", {}, v.idealCustomerProfile || "-")),
    el("div", {}, el("dt", {}, "Pitch angle"), el("dd", {}, v.pitchAngle || "-")),
    el("div", {}, el("dt", {}, "Fit signals"), el("dd", {}, chips(v.serviceKeywords))),
    el("div", {}, el("dt", {}, "Disqualifiers"), el("dd", {}, chips(v.disqualifierKeywords))),
    el("div", {}, el("dt", {}, "Email rules"), el("dd", {},
      `Under ${v.emailWordLimit} words, must cite a detail from their page, no generic filler` +
      (cfg.enableQaJudge ? "; QA judge audits qualified leads" : ""))),
    el("div", {}, el("dt", {}, "Email verification"), el("dd", {},
      cfg.verifyEmails && cfg.emailVerify.keyConfigured && cfg.emailVerify.providerSupported
        ? "Paid API check for qualified leads (after the free DNS MX check)"
        : "Free DNS MX check (domain can receive mail)")),
  );
}

async function saveConfig(changes) {
  try {
    const data = await api("/api/config", changes);
    state.config = data.config; renderConfig();
    toast("Saved - applies to the next run");
  } catch (e) { toast("Error: " + e.message); renderConfig(); }
}

// ---------- prospects ----------
async function saveProspects(quiet) {
  const data = await api("/api/prospects", { text: $("#prospects").value });
  state.prospectsDirty = false;
  $("#prospectsHint").textContent = `(${data.saved} saved to prospects.csv)`;
  if (!quiet) toast(`Saved ${data.saved} prospects`);
  return data.saved;
}

// ---------- run ----------
function renderRun(run) {
  state.running = run.running;
  $("#runBtn").disabled = run.running; $("#saveBtn").disabled = run.running;
  const dot = $("#runDot"); dot.className = "dot" + (run.running ? " live" : run.exit_code ? " err" : "");
  let text = "Idle";
  if (run.running) text = run.total ? `Running - lead ${run.current} of ${run.total}` : "Starting...";
  else if (run.exit_code === 0) text = "Finished";
  else if (run.exit_code !== null) text = "Stopped with an error - see log";
  $("#runText").textContent = text;
  const pct = run.total ? Math.round(((run.running ? Math.max(run.current - 1, 0) : run.current) / run.total) * 100) : 0;
  $("#runBar").style.width = (run.exit_code === 0 ? 100 : pct) + "%";
  if (run.log.length) {
    const log = $("#runLog"); const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
    log.textContent = run.log.join("\n");
    if (atBottom) log.scrollTop = log.scrollHeight;
  }
}

async function pollRun() {
  try {
    const run = await api("/api/run");
    renderRun(run);
    if (!run.running) {
      clearInterval(pollTimer); pollTimer = null;
      await loadResults();
      toast(run.exit_code === 0 ? "Enrichment finished" : "Agent stopped - check the run log");
    }
  } catch (e) { /* server restarting; keep polling */ }
}

async function startRun() {
  try {
    await saveProspects(true);
    const run = await api("/api/run", {});
    renderRun(run);
    if (!pollTimer) pollTimer = setInterval(pollRun, 1000);
  } catch (e) { toast("Error: " + e.message); }
}

// ---------- results ----------
const STATUS = {
  qualified: ["Qualified", "b-ok"], disqualified: ["Disqualified", "b-bad"],
  thin_content: ["Thin / parked", "b-idle"], unreachable: ["Unreachable", "b-idle"], error: ["AI error", "b-bad"],
};

const EMAIL_STATUS = {
  valid: ["Valid", "b-ok", "Mailbox confirmed by the verification API"],
  valid_mx: ["Valid MX", "b-info", "Domain has mail servers (free DNS check); the mailbox itself is not confirmed"],
  "catch-all": ["Catch-all", "b-warn", "Domain accepts all addresses, so this mailbox cannot be confirmed - your call"],
  invalid: ["Invalid", "b-bad", "Verification API says this address will bounce"],
  invalid_mx: ["Invalid", "b-bad", "Domain has no mail (MX) servers - email will bounce"],
  unknown: ["Unknown", "b-idle", "Verification API could not decide (or the check failed)"],
  unverified: ["Unverified", "b-idle", "DNS check timed out - not verified"],
};

function emailBadge(status) {
  const s = EMAIL_STATUS[status];
  return s ? el("span", { class: `badge ${s[1]}`, title: s[2] }, s[0]) : null;
}

function swatch(label, hex) {
  if (!HEX.test(hex || "")) return null;
  const i = el("i"); i.style.background = hex;
  return el("span", { class: "swatch" }, i, `${label} ${hex.toUpperCase()}`);
}

function safeHref(url) {
  try { const u = new URL(url); return ["http:", "https:"].includes(u.protocol) ? u.href : null; } catch { return null; }
}

function card(lead) {
  const s = lead.fit_score;
  const scoreCls = s >= 7 ? "hi" : s >= 4 ? "mid" : s >= 1 ? "lo" : "none";
  const [stLabel, stCls] = STATUS[lead.lead_status] || ["Unknown", "b-idle"];
  const badges = [el("span", { class: `badge ${stCls}` }, stLabel)];
  if (lead.qa_status === "PASS") badges.push(el("span", { class: "badge b-ok", title: lead.qa_note }, "QA Pass"));
  if (lead.qa_status === "REVIEW") badges.push(el("span", { class: "badge b-warn", title: lead.qa_note }, "QA Review"));

  const href = safeHref(lead.website_url);
  const sub = el("div", { class: "sub" }, lead.city ? lead.city + " · " : "",
    href ? el("a", { href, target: "_blank", rel: "noopener noreferrer" }, lead.website_url) : lead.website_url);

  const contacts = [];
  if (lead.emails.length) {
    const [primary, ...rest] = lead.emails;
    contacts.push(el("div", { class: "kv" }, el("b", {}, "Email: "), primary, emailBadge(lead.email_status),
      rest.length ? ", " + rest.join(", ") : null));
  }
  if (lead.phones.length) contacts.push(el("div", { class: "kv" }, el("b", {}, "Phone: "), lead.phones.join(", ")));

  const actions = [];
  if (lead.cold_email_body) {
    actions.push(el("button", { class: "btn small", onclick: () =>
      copyText(`Subject: ${lead.cold_email_subject}\n\n${lead.cold_email_body}`, "Email") }, "Copy Email"));
  }
  if (lead.calculator) {
    actions.push(el("button", { class: "btn small", onclick: () =>
      copyText(JSON.stringify(lead.calculator, null, 2), "Calculator JSON") }, "Copy Calculator JSON"));
  }

  return el("article", { class: "card" },
    el("div", { class: "card-head" },
      el("div", { class: `score ${scoreCls}`, title: "Fit score (1-10)", "aria-label": `Fit score ${s}` }, String(s)),
      el("div", { style: "min-width:0" }, el("h3", {}, lead.company_name), sub)),
    el("div", { class: "badges" }, badges),
    (lead.lead_status === "qualified" || lead.lead_status === "disqualified")
      ? el("div", { class: "swatches" }, swatch("Primary", lead.primary_hex), swatch("Accent", lead.accent_hex)) : null,
    contacts.length ? el("div", {}, contacts) : null,
    lead.qualification_reason ? el("p", { class: "reason" }, lead.qualification_reason) : null,
    lead.cold_email_body ? el("div", { class: "email" },
      el("div", { class: "subj" }, lead.cold_email_subject), el("div", { class: "body" }, lead.cold_email_body)) : null,
    lead.qa_note ? el("p", { class: "qa-note" }, (lead.qa_status ? "QA: " : "Note: ") + lead.qa_note) : null,
    actions.length ? el("div", { class: "actions" }, actions) : null,
  );
}

async function loadResults() {
  const data = await api("/api/results");
  const s = data.summary;
  $("#updated").textContent = data.updated ? `(last run ${data.updated})` : "";
  const dl = el("a", { class: "btn", href: "/download/enriched_leads.csv", "aria-disabled": s.total ? null : "true" }, "Download CSV");
  $("#summary").replaceChildren(
    el("div", { class: "stat" }, el("b", {}, s.total), el("span", {}, "Total")),
    el("div", { class: "stat" }, el("b", {}, s.qualified), el("span", {}, "Qualified")),
    el("div", { class: "stat" }, el("b", {}, s.disqualified), el("span", {}, "Disqualified")),
    el("div", { class: "stat" }, el("b", {}, s.thin_or_unreachable), el("span", {}, "Thin / unreachable")),
    el("div", { class: "stat" }, el("b", {}, s.qa_review), el("span", {}, "Emails to review")),
    el("div", { class: "spacer" }),
    el("div", { style: "display:flex;align-items:center" }, dl),
  );
  const cards = $("#cards");
  cards.replaceChildren(...(data.leads.length ? data.leads.map(card)
    : [el("div", { class: "empty panel", style: "grid-column:1/-1" }, "No results yet. Add prospects and click Run Enrichment Agent.")]));
}

// ---------- init ----------
async function init() {
  const data = await api("/api/state");
  state.config = data.config; renderConfig();
  $("#prospects").value = data.prospects;
  $("#prospectsHint").textContent = data.prospectsFromExample ? "(sample data - click Save to create prospects.csv)" : "(prospects.csv)";
  renderRun(data.run);
  if (data.run.running && !pollTimer) pollTimer = setInterval(pollRun, 1000);
  await loadResults();
}

$("#vertical").addEventListener("change", (e) => saveConfig({ activeVertical: e.target.value }));
$("#qaJudge").addEventListener("change", (e) => saveConfig({ enableQaJudge: e.target.checked }));
$("#verifyEmails").addEventListener("change", (e) => saveConfig({ verifyEmails: e.target.checked }));
$("#prospects").addEventListener("input", () => { state.prospectsDirty = true; });
$("#saveBtn").addEventListener("click", () => saveProspects(false).catch((e) => toast("Error: " + e.message)));
$("#runBtn").addEventListener("click", startRun);
window.addEventListener("beforeunload", (e) => { if (state.prospectsDirty) e.preventDefault(); });
init().catch((e) => toast("Could not load dashboard: " + e.message));
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def make_server(port: int) -> tuple[ThreadingHTTPServer, int]:
    last_error: OSError | None = None
    for candidate in range(port, port + PORT_FALLBACK_RANGE):
        try:
            return ThreadingHTTPServer((HOST, candidate), DashboardHandler), candidate
        except OSError as exc:
            last_error = exc
    raise SystemExit(f"[ERROR] Ports {port}-{port + PORT_FALLBACK_RANGE - 1} are all in use ({last_error}).")


def main() -> None:
    args = sys.argv[1:]
    open_browser = "--no-browser" not in args
    port = DEFAULT_PORT
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
        except (IndexError, ValueError):
            raise SystemExit("[ERROR] --port needs a number, e.g. --port 8090")

    if not CONFIG_PATH.exists():
        raise SystemExit("[ERROR] vertical_config.json was not found next to ui.py.")

    server, actual_port = make_server(port)
    url = f"http://localhost:{actual_port}"
    print(f"Dashboard running at {url}")
    if actual_port != port:
        print(f"(Port {port} was busy, so {actual_port} is used instead.)")
    print("Keep this window open while you use the dashboard. Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard...")
    finally:
        RUNNER.stop()
        server.server_close()


if __name__ == "__main__":
    main()
