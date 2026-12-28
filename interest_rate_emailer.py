"""
interest_rate_emailer.py

Fetches both the policy rate and the average commercial bank deposit rate
for six major economies and emails a summary. Designed to run on GitHub
Actions (see .github/workflows/send-interest-rate.yml) or locally via
cron. No local computer needs to stay on.

Why two rates per bank: a central bank's policy rate (e.g. SBV's 4.5%
refinancing rate) is what it charges commercial banks - it is NOT what
those banks pay savers or charge borrowers. Commercial deposit/lending
rates are set by each bank individually and are usually higher. Showing
both side by side avoids the "why does my bank offer 7-8% when the central
bank rate is 4.5%?" confusion.

Economies covered (each rendered as its own row, each rate degrades
independently if it fails to fetch on a given run):

1. United States - Fed Funds target rate via FRED (public CSV download, no key; the FRED API is used instead when FRED_API_KEY is set), New York Fed target range as fallback; deposit rate = FRED national 12-month CD rate (same route), TradingEconomics as fallback
2. Euro Area - ECB main refinancing rate via ECB Statistical Data Warehouse API (no key); deposit rate via TradingEconomics
3. United Kingdom - BOE Bank Rate via BOE's public statistics page (no key); deposit rate via TradingEconomics
4. Japan - BOJ policy rate via TradingEconomics (BOJ's own site publishes decisions as PDFs with no parsable number)
5. China - PBOC Loan Prime Rate via TradingEconomics (PBOC's own English news index mixes unrelated headlines)
6. Vietnam - SBV refinancing rate via TradingEconomics (SBV's own portal is a noisy multi-widget page)

Both the policy rate and the deposit rate for Japan/China/Vietnam are read
from TradingEconomics, since it reports every country in the same
consistent plain-English sentence format - far more reliable than each
central bank's own differently-structured site.

Usage:
  python interest_rate_emailer.py generate   # fetch rates, build email body -> email_body.txt / email_body.html
  python interest_rate_emailer.py send       # send both bodies (plain text + styled HTML) via SMTP

Required environment variables (set as GitHub Actions secrets, or export locally):
  GMAIL_ADDRESS          - sender gmail address
  GMAIL_APP_PASSWORD     - Gmail App Password (not your normal password)
  INTEREST_RATE_RECIPIENT - recipient email address

Optional environment variables:
  FRED_API_KEY           - free key from https://fred.stlouisfed.org/docs/api/api_key.html;
                            without it FRED's public CSV download is used
  SEND_ONLY_ON_CHANGE    - "true" to only email when a rate actually changed
                            since the last run (compares against last_rates.json)
"""

import os
import re
import sys
import csv
import json
import html
import time
import traceback
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

import botchart
import botkit

# --- Config -----------------------------------------------------------------

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def now_vn():
    """Current time in Vietnam (UTC+7), regardless of the runner's local timezone."""
    return datetime.now(VN_TZ)


FRED_API_KEY = os.environ.get("FRED_API_KEY", "")

GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")
INTEREST_RATE_RECIPIENT = os.environ.get("INTEREST_RATE_RECIPIENT")

SEND_ONLY_ON_CHANGE = os.environ.get("SEND_ONLY_ON_CHANGE", "false").lower() == "true"


EMAIL_BODY_FILE = "email_body.txt"
EMAIL_HTML_FILE = "email_body.html"
STATE_FILE = "last_rates.json"
TE_CACHE_FILE = "te_cache.json"
TE_CACHE_MAX_AGE_HOURS = 6

# Sent with every scrape request. Several central bank sites block the bare
# default "python-requests/x.y" User-Agent, so we look like an ordinary browser.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/json",
}

SOURCES = [
    ("US Federal Reserve", "https://fred.stlouisfed.org/series/DFEDTARU"),
    ("European Central Bank", "https://data.ecb.europa.eu/data/datasets/FM"),
    ("Bank of England", "https://www.bankofengland.co.uk/monetary-policy/the-interest-rate-bank-rate"),
    ("Bank of Japan", "https://tradingeconomics.com/japan/interest-rate"),
    ("People's Bank of China", "https://tradingeconomics.com/china/interest-rate"),
    ("State Bank of Vietnam", "https://tradingeconomics.com/vietnam/interest-rate"),
]

# Deposit rate = what commercial banks actually pay savers, as opposed to
# the policy rate above (what the central bank charges commercial banks).
# All six are read from TradingEconomics for the same consistent-format
# reason the Japan/China/Vietnam policy rates are.
DEPOSIT_SLUGS = {
    "US Federal Reserve": "united-states",
    "European Central Bank": "euro-area",
    "Bank of England": "united-kingdom",
    "Bank of Japan": "japan",
    "People's Bank of China": "china",
    "State Bank of Vietnam": "vietnam",
}

DEPOSIT_SOURCES = [
    (name, f"https://tradingeconomics.com/{slug}/deposit-interest-rate")
    for name, slug in DEPOSIT_SLUGS.items()
]

# --- Scrape helpers ----------------------------------------------------------


def fix_encoding(resp):
    """requests defaults to ISO-8859-1 when a server doesn't send a charset
    header, which mangles UTF-8 pages into mojibake. Re-detect if needed.
    """
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding
    return resp


# --- Fetch --------------------------------------------------------------------


FRED_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
# FRED's public "Download CSV" link on every series page. It needs no API
# key, so the bot gets the same numbers when the FRED_API_KEY secret is not
# set (or when the keyed API fails).
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
# New York Fed's public reference-rate API (no key): the latest effective
# fed funds rate record carries the FOMC target range, used as a last
# resort for the Fed rate if FRED cannot be reached at all.
NYFED_EFFR_URL = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json"

# FRED's national 12-month CD rate (FDIC national rates, updated monthly):
# what US banks pay savers, the US counterpart of the deposit rates the
# other five economies get from TradingEconomics. TradingEconomics has no
# matching United States deposit page, so that lookup failed every run and
# the whole US row was missing from the email and the state file.
US_DEPOSIT_FRED_SERIES = os.environ.get("US_DEPOSIT_FRED_SERIES") or "NDR12MCD"

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _format_rate(value):
    """'3.75' -> '3.75%', 4.0 -> '4.00%': keep FRED's own text when it is
    a string, two decimals for numbers from JSON."""
    if isinstance(value, (int, float)):
        return f"{value:.2f}%"
    return f"{value}%"


def fetch_fred_api_latest(series_id):
    """Latest real observation of a FRED series via the keyed API. FRED
    marks a missing day with the value ".", so the newest row alone can be
    empty: read the last few rows and take the newest one that is a number.
    The key goes in params so it never appears in an error message's URL."""
    if not FRED_API_KEY:
        raise RuntimeError("FRED_API_KEY not set")
    resp = requests.get(
        FRED_OBSERVATIONS_URL,
        params={
            "series_id": series_id,
            "api_key": FRED_API_KEY,
            "file_type": "json",
            "sort_order": "desc",
            "limit": 10,
        },
        headers=HEADERS,
        timeout=15,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"FRED returned HTTP {resp.status_code} for series {series_id}")
    for obs in resp.json().get("observations", []):
        value = (obs.get("value") or "").strip()
        if _NUMBER_RE.fullmatch(value):
            return {"rate": _format_rate(value), "as_of": obs.get("date", "")}
    raise RuntimeError(f"FRED series {series_id} has no recent numeric observation")


def parse_fred_csv(text, series_id):
    """Newest numeric row of a fredgraph.csv download. The header is
    'observation_date,<ID>' (older files say 'DATE,<ID>'), rows are oldest
    first, and a missing day is '.' or empty."""
    latest = None
    for line in text.splitlines()[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        date, value = parts[0], parts[1]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) and _NUMBER_RE.fullmatch(value):
            if latest is None or date > latest["as_of"]:
                latest = {"rate": _format_rate(value), "as_of": date}
    if latest is None:
        raise RuntimeError(f"FRED CSV for {series_id} has no numeric observation")
    return latest


def fetch_fred_csv_latest(series_id):
    """Latest observation of a FRED series from the public CSV download,
    which needs no API key. Only the last ~400 days are asked for, to keep
    the download small (daily series go back decades)."""
    start = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")
    resp = requests.get(
        FRED_CSV_URL,
        params={"id": series_id, "cosd": start},
        headers={**HEADERS, "Accept": "text/csv,text/plain,*/*"},
        timeout=20,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"FRED CSV returned HTTP {resp.status_code} for series {series_id}")
    return parse_fred_csv(resp.text, series_id)


def fetch_fred_latest(series_id):
    """Latest observation of a FRED series: the keyed API when FRED_API_KEY
    is set, otherwise (or if the API fails) the public CSV download."""
    errors = []
    if FRED_API_KEY:
        try:
            return fetch_fred_api_latest(series_id)
        except Exception as e:  # noqa: BLE001
            errors.append(f"FRED API: {e}")
    try:
        return fetch_fred_csv_latest(series_id)
    except Exception as e:  # noqa: BLE001
        errors.append(f"FRED CSV: {e}")
    raise RuntimeError("; ".join(errors))


def fetch_nyfed_target_upper():
    """Upper bound of the FOMC target range from the New York Fed's latest
    effective fed funds rate record (public API, no key)."""
    resp = requests.get(NYFED_EFFR_URL, headers={**HEADERS, "Accept": "application/json"}, timeout=15)
    if resp.status_code >= 400:
        raise RuntimeError(f"NY Fed returned HTTP {resp.status_code}")
    for rec in resp.json().get("refRates", []):
        upper = rec.get("targetRateTo")
        if isinstance(upper, (int, float)):
            return {"rate": _format_rate(upper), "as_of": rec.get("effectiveDate", "")}
    raise RuntimeError("NY Fed EFFR record has no target range")


def fetch_fed_rate():
    """US Fed Funds target rate (upper bound): FRED series DFEDTARU (keyed
    API or public CSV), then the New York Fed's target range."""
    errors = []
    try:
        return fetch_fred_latest("DFEDTARU")
    except Exception as e:  # noqa: BLE001
        errors.append(f"FRED DFEDTARU: {e}")
    try:
        return fetch_nyfed_target_upper()
    except Exception as e:  # noqa: BLE001
        errors.append(f"NY Fed: {e}")
    raise RuntimeError("; ".join(errors))


def fetch_us_deposit_rate():
    """US deposit rate: FRED's national 12-month CD rate (keyed API or
    public CSV), otherwise TradingEconomics as before."""
    errors = []
    try:
        return fetch_fred_latest(US_DEPOSIT_FRED_SERIES)
    except Exception as e:  # noqa: BLE001
        errors.append(f"FRED {US_DEPOSIT_FRED_SERIES}: {e}")
    try:
        return fetch_te_deposit_rate("united-states")
    except Exception as e:  # noqa: BLE001
        errors.append(f"TradingEconomics: {e}")
    raise RuntimeError("; ".join(errors))


def fetch_ecb_rate():
    """ECB main refinancing rate via the ECB Statistical Data Warehouse API."""
    url = (
        "https://data-api.ecb.europa.eu/service/data/FM/"
        "D.U2.EUR.4F.KR.MRR_FR.LEV?lastNObservations=1&format=jsondata"
    )
    resp = requests.get(url, headers={**HEADERS, "Accept": "application/json"}, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    all_series = data["dataSets"][0]["series"]
    # Don't assume the series key - ECB sometimes returns a different
    # dimension combination than "0:0:0:0:0:0" depending on what's live.
    series_key = next(iter(all_series))
    series = all_series[series_key]["observations"]
    latest_key = sorted(series.keys(), key=int)[-1]
    value = series[latest_key][0]
    date = data["structure"]["dimensions"]["observation"][0]["values"][int(latest_key)]["id"]
    return {"rate": f"{value}%", "as_of": date}


def fetch_boe_rate():
    """Bank of England Bank Rate, scraped from their public rate table."""
    url = "https://www.bankofengland.co.uk/boeapps/database/Bank-Rate.asp"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table")
    if not table:
        raise RuntimeError("Rate table not found - page markup may have changed")
    first_row = table.find_all("tr")[1]
    cells = [c.get_text(strip=True) for c in first_row.find_all("td")]
    date, value = cells[0], cells[1]
    return {"rate": f"{value}%", "as_of": date}


def fetch_te_rate(country_slug):
    """Fetches a country's benchmark rate from TradingEconomics, which
    reports it as one consistent plain-English sentence across every
    country page (unlike BOJ/PBOC/SBV's own sites, which are either
    multi-table PDF listings, mixed news feeds, or noisy nav-heavy portals).

    Looks for: "The benchmark interest rate in <Country> was last recorded
    at X percent." plus the reference month from the indicators table.
    """
    url = f"https://tradingeconomics.com/{country_slug}/interest-rate"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    fix_encoding(resp)
    soup = BeautifulSoup(resp.text, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    rate_match = re.search(r"was last recorded at ([\d.]+)\s*percent", text, re.I)
    if not rate_match:
        raise RuntimeError("Rate sentence not found - page markup may have changed")

    as_of_match = re.search(
        r"Interest Rate\s+[\d.]+\s+[\d.]+\s+percent\s+([A-Za-z]{3,9}\.?\s+\d{4})", text
    )
    as_of = as_of_match.group(1) if as_of_match else now_vn().strftime("%Y-%m-%d")

    return {"rate": f"{rate_match.group(1)}%", "as_of": as_of}


def fetch_te_deposit_rate(country_slug):
    """Fetches a country's average commercial bank deposit rate from
    TradingEconomics - a different figure from the central bank's own
    policy rate above. This is what commercial banks actually pay savers,
    which is why it's often higher than the policy rate (e.g. Vietnam's
    SBV refinancing rate sits at 4.5% while banks advertise 6-8% deposit
    rates - the policy rate isn't what banks pay you).

    TradingEconomics phrases this a few different ways depending on the
    country ("increased to X percent in <month/year>", "remained unchanged
    at X percent in <year>", etc) so the regex matches any of them, then
    falls back to the indicators table row for the date if the headline
    sentence didn't include one.
    """
    url = f"https://tradingeconomics.com/{country_slug}/deposit-interest-rate"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    fix_encoding(resp)
    soup = BeautifulSoup(resp.text, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    rate_match = re.search(
        r"Deposit (?:Interest )?(?:Rate|Facility Rate|Rates).{0,120}?"
        r"(?:remained unchanged at|increased to|decreased to|rose to|fell to|stood at|was|averaged|is|at)\s+"
        r"([\d.]+)\s*(?:percent|%)(?:\s+in\s+([A-Za-z]+\.?\s*\d{4}|\d{4}))?",
        text, re.I,
    )
    if not rate_match:
        raise RuntimeError(
            "Rate sentence not found - page markup may have changed. "
            f"Page text sample: {diagnostic_snippet(soup, r'[Dd]eposit')!r}"
        )

    as_of = rate_match.group(2)
    if not as_of:
        table_match = re.search(
            r"Deposit (?:Interest Rate|Facility Rate)\s+[\d.]+\s+[\d.]+\s+percent\s+([A-Za-z]{3,9}\.?\s+\d{4})",
            text,
        )
        as_of = table_match.group(1) if table_match else now_vn().strftime("%Y-%m-%d")

    return {"rate": f"{rate_match.group(1)}%", "as_of": as_of}


def fetch_boj_rate():
    """Bank of Japan policy rate, via TradingEconomics (BOJ's own decisions
    are published as PDFs with no numeric rate in the surrounding page text,
    so the official site can't be scraped for a clean number - see README)."""
    return fetch_te_rate("japan")


def fetch_pboc_rate():
    """PBOC Loan Prime Rate, via TradingEconomics (PBOC's own English news
    index mixes unrelated headlines with rate releases and isn't reliably
    scrapable for just the rate - see README)."""
    return fetch_te_rate("china")


def fetch_sbv_rate():
    """State Bank of Vietnam refinancing rate, via TradingEconomics (SBV's
    own portal is a noisy multi-widget page that doesn't reliably surface
    just the rate figure - see README)."""
    return fetch_te_rate("vietnam")


FETCHERS = [
    ("US Federal Reserve", fetch_fed_rate),
    ("European Central Bank", fetch_ecb_rate),
    ("Bank of England", fetch_boe_rate),
    ("Bank of Japan", fetch_boj_rate),
    ("People's Bank of China", fetch_pboc_rate),
    ("State Bank of Vietnam", fetch_sbv_rate),
]

# --- Commercial bank fetchers -------------------------------------------------
#
# All ten banks below are read from 24hmoney.vn's per-bank rate page rather
# Vietcombank and Techcombank read from each bank's own official site
# (restored from earlier in this project - both patterns were already
# built and verified against real content). The other 8 banks below still
# read from 24hmoney.vn for now - see the status note further down for
# why, and what each would need to move to its own official site too.

COMMERCIAL_BANK_SOURCES = [
    ("Vietcombank", "https://www.vietcombank.com.vn/en/Personal/Cong-cu-Tien-ich/KHCN---Lai-suat"),
    ("Techcombank", "https://techcombank.com/en/tools-utilities/interest-rates"),
    ("BIDV", "https://bidv.com.vn/vn/ca-nhan/cong-cu-tien-ich/lai-suat"),
    ("VietinBank", "https://www.vietinbank.vn/lai-suat-khcn"),
    ("Sacombank", "https://www.sacombank.com.vn/content/dam/sacombank/files/cong-cu/lai-suat/tien-gui/khcn/SACOMBANK_LAISUATNIEMYETTAIQUAY_KHCN_VIE.pdf"),
    ("ACB", "https://acb.com.vn/lai-suat-tien-gui"),
    ("HDBank", "https://hdbank.com.vn/vi/personal/cong-cu/interest-rate"),
    ("TPBank", "https://tpb.vn/cong-cu-tinh-toan/lai-suat"),
    ("MB Bank", "https://www.mbbank.com.vn/ho-tro/bieu-lai-suat?tab=lai-suat-huy-dong"),
    ("VPBank", "https://www.vpbank.com.vn/tai-lieu-bieu-mau"),
]


def diagnostic_snippet(soup, around_pattern=r"12"):
    """Grabs a short snippet of the rendered page's visible text, centered
    on the first occurrence of around_pattern if found, otherwise from the
    start. Included in error messages below so a failure shows what the
    page actually contained instead of just "not found" - turning the next
    debugging round into "read this snippet" instead of another screenshot.
    """
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    match = re.search(around_pattern, text)
    start = max(0, (match.start() - 80 if match else 0))
    return text[start:start + 300]


PLAIN_RATE_PATTERN = re.compile(r"\s*(\d+(?:[.,]\d+)?)\s*%?\s*")


def normalize_rate(rate):
    """Puts a scraped rate string into one format: "2,1%", "2.1", "2.100%"
    and "2.10%" all become "2.10%" (at least two decimals, never rounded). Banks
    write rates differently (BIDV and MB Bank use a decimal comma), so
    comparing the raw strings flagged unchanged rates as changed. Anything
    that isn't a plain number ("-", None, free text) is returned unchanged.
    """
    match = PLAIN_RATE_PATTERN.fullmatch(rate) if isinstance(rate, str) else None
    if not match:
        return rate
    value = Decimal(match.group(1).replace(",", ".")).normalize()  # drops trailing zeros
    if value.as_tuple().exponent > -2:
        value = value.quantize(Decimal("0.01"))
    return f"{value}%"


def render_js_page(url, wait_selector=None, goto_timeout_ms=35000, selector_timeout_ms=40000,
                    settle_ms=3000, attempts=3, click_selector=None, after_click_selector=None):
    """Loads a page with a headless Chromium browser and returns the fully
    rendered HTML, for official bank pages whose content is populated by
    client-side JS. Uses "domcontentloaded" rather than "networkidle"/"load"
    (both of which wait for every page resource - analytics, trackers,
    etc. - which caused real timeouts in practice), then waits specifically
    for the content selector we need. Retries with HTTP/2 disabled after
    the first attempt, since some banking-site WAFs respond to automated
    traffic with a raw connection error under HTTP/2 specifically.

    goto_timeout_ms was raised from 20s to 35s after Vietcombank's page
    timed out even on the lenient "domcontentloaded" wait in practice -
    that points to real network slowness/throttling from GitHub's runner
    IPs reaching that specific site, not a wait-condition problem, so more
    headroom is the applicable fix rather than a different wait strategy.

    selector_timeout_ms was raised from 25s to 40s after Techcombank and
    HDBank both timed out specifically waiting for their PDF download link
    to appear - the same class of real-world slowness as the goto timeout
    above, just at a later stage of the page's JS execution.

    Launches via channel="chrome" - the real, standard Google Chrome
    browser - rather than Playwright's own bundled Chromium build.
    Playwright's bundled build is a stripped-down "headless shell" binary
    with a distinctive fingerprint that sophisticated WAFs (Akamai
    included) have specifically learned to detect; real Chrome presents
    the same signature as an actual visitor's browser. This is a standard,
    documented Playwright feature for exactly this purpose, not a hacky
    workaround - falls back to the bundled Chromium if the "chrome"
    channel isn't installed in the current environment.

    click_selector, when given, is clicked once after wait_selector shows
    (MB Bank keeps its rate table behind a "Xem trước" / preview button),
    unless after_click_selector is already on the page; then the page
    waits for after_click_selector.
    """
    from playwright.sync_api import sync_playwright

    last_error = None
    for attempt in range(attempts):
        args = ["--no-sandbox"]
        if attempt > 0:
            args.append("--disable-http2")
        try:
            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch(headless=True, channel="chrome", args=args)
                except Exception:
                    browser = p.chromium.launch(headless=True, args=args)
                try:
                    page = browser.new_page(
                        user_agent=HEADERS["User-Agent"],
                        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                    )
                    page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout_ms)
                    if wait_selector:
                        page.wait_for_selector(wait_selector, timeout=selector_timeout_ms)
                    if click_selector and not (
                            after_click_selector and page.query_selector(after_click_selector)):
                        page.click(click_selector, timeout=selector_timeout_ms)
                    if after_click_selector:
                        page.wait_for_selector(after_click_selector, timeout=selector_timeout_ms)
                    page.wait_for_timeout(settle_ms)
                    return page.content()
                finally:
                    browser.close()
        except Exception as e:
            last_error = e
            if attempt < attempts - 1:
                time.sleep(5 * (attempt + 1))
    raise last_error


def fetch_vietcombank_official_rates():
    """Vietcombank's own official rate table, for every term listed.

    Vietcombank's rate page is populated by client-side JS (confirmed
    empty in the raw HTML), so this renders it with a headless browser
    first. The page shows one VND rate per term rather than a separate
    counter/online split - Vietnamese financial press has independently
    confirmed Vietcombank deliberately keeps its online rate equivalent to
    its counter rate ("gửi tiết kiệm trực tuyến ở mức tương đương"), so
    both columns use this same figure rather than one being a guess.
    """
    rendered_html = render_js_page(
        "https://www.vietcombank.com.vn/en/Personal/Cong-cu-Tien-ich/KHCN---Lai-suat",
        wait_selector="table",
    )
    soup = BeautifulSoup(rendered_html, "html.parser")
    table = soup.find("table")
    if not table:
        raise RuntimeError(
            f"Rate table not found after page render. Page text sample: {diagnostic_snippet(soup)!r}"
        )

    terms = []
    for row in table.find_all("tr"):
        cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 2 or not re.search(r"\d", cells[0]):
            continue
        term_label, vnd_rate = cells[0], cells[1]
        if not vnd_rate.endswith("%"):
            vnd_rate += "%"
        terms.append({"term": term_label, "counter": vnd_rate, "online": vnd_rate})

    if not terms:
        raise RuntimeError(f"No term rows parsed. Page text sample: {diagnostic_snippet(soup)!r}")
    return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}


def fetch_techcombank_official_rates():
    """Techcombank's own official rate-sheet PDF, for every term listed in
    both the "Phat Loc Savings at Counter" and "Phat Loc Online Savings"
    sections (Normal Customer / under-3-billion-VND tier - representative
    for a typical individual saver, not Techcombank's highest available
    rate at larger balances or Private/Priority tiers).

    Techcombank's interest-rates hub page is a landing page, not a table -
    the actual numbers live in a PDF whose filename has a date stamp that
    changes whenever Techcombank updates it, so the link is discovered
    fresh each run rather than hardcoded. Finding that link still needs a
    headless browser (the download link itself is JS-populated); reading
    the PDF itself just needs pypdf, no browser.
    """
    import io
    from urllib.parse import urljoin
    from pypdf import PdfReader

    hub_url = "https://techcombank.com/en/tools-utilities/interest-rates"
    rendered_html = render_js_page(hub_url, wait_selector="a[href*='lai-suat-tien-gui-tiet-kiem']")
    soup = BeautifulSoup(rendered_html, "html.parser")

    pdf_link = soup.find("a", href=re.compile(r"lai-suat-tien-gui-tiet-kiem.*\.pdf", re.I))
    if not pdf_link:
        raise RuntimeError(
            f"Rate-sheet PDF link not found on hub page. Page text sample: {diagnostic_snippet(soup, r'pdf')!r}"
        )
    pdf_url = urljoin(hub_url, pdf_link["href"])

    pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=20)
    pdf_resp.raise_for_status()
    reader = PdfReader(io.BytesIO(pdf_resp.content))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    pdf_text = re.sub(r"[ \t]+", " ", pdf_text)

    def extract_section_terms(section_pattern):
        section_match = re.search(section_pattern, pdf_text, re.I | re.S)
        if not section_match:
            return {}
        section = section_match.group(0)
        rows = {}
        # Each term row is "<n>M" followed by 12 decimal figures (4
        # customer tiers x 3 balance tiers); the last one is Normal
        # Customer / smallest balance.
        for term_match in re.finditer(r"\b(\d{1,2}M)\b\s*((?:\d\.\d{2}\s*){12})", section):
            term_label = term_match.group(1)
            values = term_match.group(2).split()
            rows[term_label] = f"{values[-1]}%"
        return rows

    counter_rates = extract_section_terms(r"PHAT LOC SAVINGS(?: AT COUNTER)?.*?(?=TIỀN GỬI|FLEXIBLE SAVINGS|$)")
    online_rates = extract_section_terms(r"PHAT LOC ONLINE SAVINGS.*?(?=FLEXIBLE SAVINGS|$)")
    if not counter_rates and not online_rates:
        raise RuntimeError(
            f"No term rows parsed from PDF {pdf_url}. Text sample: {pdf_text[:300]!r}"
        )

    term_order = list(counter_rates.keys())
    for t in online_rates:
        if t not in term_order:
            term_order.append(t)
    terms = [
        {"term": t, "counter": counter_rates.get(t, "-"), "online": online_rates.get(t, "-")}
        for t in term_order
    ]

    as_of_match = re.search(r"Effective from ([A-Za-z]+ \d{1,2}\s*,?\s*\d{4})", pdf_text)
    as_of = as_of_match.group(1) if as_of_match else now_vn().strftime("%Y-%m-%d")
    return {"as_of": as_of, "terms": terms}


def _parse_rate_table(table):
    """Parses a 24hmoney.vn rate table into {term_label: rate_string}."""
    rates = {}
    for row in table.find_all("tr"):
        cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 2 or not re.search(r"\d", cells[0]):
            continue  # skip header row ("Kỳ hạn" / "Lãi suất")
        term, rate = cells[0], cells[1]
        if re.search(r"\d", rate) and not rate.endswith("%"):
            rate += "%"
        rates[term] = rate
    return rates


def fetch_bank_all_rates(bank_slug):
    """Fetches every term/rate combination for a bank from 24hmoney.vn's
    per-bank rate page - confirmed server-rendered (no JavaScript needed)
    and using one consistent table format across every bank tracked here.
    Used for the 8 banks that haven't been individually moved to their own
    official site yet (see BANK_SLUGS / status note).

    Returns both the "tại Quầy" (at counter - walk-in) and "Trực tuyến"
    (online, usually noticeably higher - that gap is each bank's incentive
    to get you using the app instead of a branch) rates for every term the
    bank lists, rather than a single headline figure.

    Known limitation (confirmed in practice, not theoretical): this
    aggregator's comparison table can lag behind a bank's real published
    rate during active rate-hike/cut periods, even though 24hmoney's own
    news coverage is current - the table and the newsroom don't update in
    lockstep. Treat this as a same-week ballpark, not a live number.
    """
    url = f"https://24hmoney.vn/lai-suat-gui-ngan-hang/{bank_slug}"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    fix_encoding(resp)
    soup = BeautifulSoup(resp.text, "html.parser")

    online_heading = soup.find(
        lambda tag: tag.name in ("h2", "h3") and re.search(r"[Tt]rực tuyến|[Oo]nline", tag.get_text())
    )
    counter_heading = soup.find(
        lambda tag: tag.name in ("h2", "h3") and "Quầy" in tag.get_text()
    )
    counter_table = counter_heading.find_next("table") if counter_heading else None
    online_table = online_heading.find_next("table") if online_heading else None

    if not counter_table and not online_table:
        fallback = soup.find("table")
        if not fallback:
            raise RuntimeError(f"No rate table found. Page text sample: {diagnostic_snippet(soup)!r}")
        counter_table = fallback

    counter_rates = _parse_rate_table(counter_table) if counter_table else {}
    online_rates = _parse_rate_table(online_table) if online_table else {}
    if not counter_rates and not online_rates:
        raise RuntimeError(f"Tables found but no term rows parsed. Page text sample: {diagnostic_snippet(soup)!r}")

    as_of_match = re.search(r"th[aá]ng\s+(\d{2}/\d{4})", soup.get_text())
    as_of = as_of_match.group(1) if as_of_match else now_vn().strftime("%Y-%m-%d")

    term_order = list(counter_rates.keys())
    for term in online_rates:
        if term not in term_order:
            term_order.append(term)

    terms = [
        {"term": term, "counter": counter_rates.get(term, "-"), "online": online_rates.get(term, "-")}
        for term in term_order
    ]
    return {"as_of": as_of, "terms": terms}


def _first_table_terms(soup, rate_from_cells):
    """Reads term rows from the FIRST <table> on a rendered page that has
    any, as [{term, counter, online}] with the same rate for both channels.
    rate_from_cells(cells) picks the rate cell out of a row's cell texts,
    or returns None to skip the row.

    Only the first table: BIDV's and MB Bank's pages stack several tables
    (the standard savings table first, then other savings products, loan
    and credit-card rates), and they reuse the same term labels - BIDV's
    "3 Tháng" appeared 3 times and MB Bank's "01 tháng" 8 times, 245 rows
    in all. Merged into one list, the email showed every one of them and
    compared each against the wrong previous row.
    """
    for table in soup.find_all("table"):
        terms = []
        for row in table.find_all("tr"):
            cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
            if len(cells) < 2 or not re.search(r"\d", cells[0]):
                continue  # header row
            if "{{" in " ".join(cells):
                continue  # unrendered template row - the page's data didn't load
            rate = rate_from_cells(cells)
            if rate is None:
                continue
            rate = normalize_rate(rate)
            terms.append({"term": term_key(cells[0]), "counter": rate, "online": rate})
        if terms:
            return terms
    return []


def fetch_bidv_official_rates():
    """BIDV's own official rate table, for every term listed.

    BIDV's rate page is a real interactive form, not just a JS-rendered
    table: the raw HTML contains template placeholders
    ("{{vm.convertFormatNumber(item.VND)}}%") rather than numbers, and a
    region dropdown ("Chọn khu vực": Hà Nội / Hồ Chí Minh) has to be set
    and "Tìm kiếm" (Search) clicked before the table populates. This is a
    step up in fragility from Vietcombank's fetcher above (which only
    needs the page to render, not a form filled in) - if BIDV changes this
    form's structure, this is the fetcher most likely to need attention.

    Uses Hà Nội as the region (BIDV's page defaults to showing rates by
    region; Hà Nội is used here as a single representative choice since
    rates don't typically vary much by region for standard products).

    The region field is a Bootstrap-style dropdown: "Hà Nội" is a
    dropdown-item that's hidden until the dropdown trigger itself is
    clicked open first (confirmed directly from a real failure: Playwright
    found the "Hà Nội" element - <span class="dropdown-item">Hà Nội</span>
    - but reported it as not visible, exactly the symptom of clicking an
    option before its containing dropdown is expanded).
    """
    from playwright.sync_api import sync_playwright

    url = "https://bidv.com.vn/vn/ca-nhan/cong-cu-tien-ich/lai-suat"
    last_error = None
    for attempt in range(3):
        args = ["--no-sandbox"]
        if attempt > 0:
            args.append("--disable-http2")
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=args)
                try:
                    page = browser.new_page(
                        user_agent=HEADERS["User-Agent"],
                        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                    )
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    page.get_by_text("Chọn khu vực", exact=False).first.click(timeout=10000)
                    page.wait_for_timeout(500)
                    page.get_by_text("Hà Nội", exact=False).first.click(timeout=10000)
                    page.get_by_text("Tìm kiếm", exact=False).first.click(timeout=10000)
                    page.wait_for_timeout(3000)
                    rendered_html = page.content()
                finally:
                    browser.close()
            break
        except Exception as e:
            last_error = e
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
            else:
                raise last_error

    soup = BeautifulSoup(rendered_html, "html.parser")
    if not soup.find("table"):
        raise RuntimeError(f"No rate table found after form submit. Page text sample: {diagnostic_snippet(soup)!r}")

    # The VND rate is the 4th column (after term and two foreign-currency
    # columns in BIDV's layout).
    terms = _first_table_terms(
        soup, lambda cells: cells[3] if len(cells) >= 4 and PLAIN_RATE_PATTERN.fullmatch(cells[3]) else None
    )

    if not terms:
        raise RuntimeError(
            f"Table(s) found but still showed template placeholders (form submit likely didn't "
            f"take effect). Page text sample: {diagnostic_snippet(soup)!r}"
        )
    return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}


def fetch_vietinbank_official_rates():
    """VietinBank's own official rate table, for every term listed.

    Lower confidence than the fetchers above: VietinBank's rate page
    (vietinbank.vn/lai-suat-khcn) returned a 405 error on a direct fetch
    attempt during development - a strong signal of active bot-protection
    (a WAF rejecting non-browser-like requests), which a simple GET can't
    get past. This could not be inspected for its real DOM structure the
    way BIDV's page was, so there was no confirmed button/dropdown text to
    target - guessing at Vietnamese UI labels without having seen the page
    would be pure speculation, so this doesn't attempt any interaction.

    Renders the page with a real (headless) browser - which presents a
    genuine browser fingerprint and may get past protection that blocked
    the plain HTTP fetch - via the shared _fetch_generic_official_table
    helper (see its docstring for why that waits on rendered percentage
    text rather than a specific tag).
    """
    return _fetch_generic_official_table("https://www.vietinbank.vn/lai-suat-khcn")


def fetch_sacombank_official_rates():
    """Sacombank's own official rate-sheet PDF, for every term listed in
    both the counter and online sections.

    Unlike Techcombank's equivalent PDF, this one has a stable filename
    with no date stamp, so it can be fetched directly with no discovery
    step (no headless browser needed at all, for either finding the link
    or reading the data).

    Sacombank's table is considerably more granular than Techcombank's:
    each term has separate rates for THREE balance tiers AND up to four
    interest-payment methods (at maturity / quarterly / monthly / paid
    upfront), and - unusually - the number of columns varies by row (short
    terms don't have all four payment methods). Rather than assume a fixed
    column position like the Techcombank fetcher does, this takes the
    FIRST percentage figure after each term label, which is consistently
    the smallest balance tier's "paid at maturity" rate regardless of how
    many additional columns that particular row happens to have.
    """
    url = "https://www.sacombank.com.vn/content/dam/sacombank/files/cong-cu/lai-suat/tien-gui/khcn/SACOMBANK_LAISUATNIEMYETTAIQUAY_KHCN_VIE.pdf"
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    import io
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(resp.content))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    pdf_text = re.sub(r"[ \t]+", " ", pdf_text)

    def extract_section_terms(section_pattern):
        section_match = re.search(section_pattern, pdf_text, re.I | re.S)
        if not section_match:
            return {}
        section = section_match.group(0)
        rows = {}
        for term_match in re.finditer(
            r"((?:Dưới \d+|Từ \d+ đến dưới \d+|\d+)\s*tháng)\s*\n?\s*(\d+\.\d+)%",
            section,
        ):
            term_label, rate = term_match.group(1).strip(), term_match.group(2)
            # A 0.00% rate on an actual fixed term (not a demand/"under 1
            # month" account) is implausible for VND in current conditions
            # - almost certainly bled in from the foreign-currency section
            # (confirmed: that section has its own "tháng" labels paired
            # with legitimate 0.00% values for some currencies/terms,
            # which is a different thing entirely). Skip rather than keep
            # a wrong number - "-" is more honest than a fabricated 0%.
            if rate == "0.00" and not term_label.lower().startswith(("dưới", "không")):
                continue
            rows.setdefault(term_label, f"{rate}%")
        return rows

    counter_rates = extract_section_terms(
        r"TIẾT KIỆM CÓ KỲ HẠN TRUYỀN THỐNG.*?(?=II\.|TIỀN GỬI CÓ KỲ HẠN TRỰC TUYẾN)"
    )
    online_rates = extract_section_terms(
        r"TIỀN GỬI CÓ KỲ HẠN TRỰC TUYẾN.*?(?=III\.|B\.|BẰNG USD|Ngoại tệ|$)"
    )
    if not counter_rates and not online_rates:
        raise RuntimeError(f"No term rows parsed from PDF. Text sample: {pdf_text[:300]!r}")

    term_order = list(counter_rates.keys())
    for t in online_rates:
        if t not in term_order:
            term_order.append(t)
    terms = [
        {"term": t, "counter": counter_rates.get(t, "-"), "online": online_rates.get(t, "-")}
        for t in term_order
    ]

    as_of_match = re.search(r"Hiệu lực từ.*?ngày ([\d.]+)", pdf_text)
    as_of = as_of_match.group(1) if as_of_match else now_vn().strftime("%Y-%m-%d")
    return {"as_of": as_of, "terms": terms}


ACB_RATES_URL = "https://acb.com.vn/lai-suat-tien-gui"
ACB_TERM_RE = re.compile(r"^(\d+)T\*?$")


def _acb_rate(cell):
    """ACB writes rates with a decimal comma and no % sign ("4,90*"), and
    leaves cells empty where a term isn't offered."""
    cell = (cell or "").replace("*", "").strip()
    return normalize_rate(cell) if PLAIN_RATE_PATTERN.fullmatch(cell) else "-"


def parse_acb_rate_tables(soup):
    """Reads ACB's Vietnamese rate page (acb.com.vn/lai-suat-tien-gui).

    Main table: one row per term ("1T", "2T" ... "13T"), then a USD column
    and 8 VND columns. The USD cell spans several rows, so only some rows
    have it: the first VND column (TK Truyền Thống, interest paid at the
    end of the term) is therefore counted from the right, 8 cells from the
    end, rather than at a fixed position from the left.

    Online table ("Tiền gửi Online (LCK)"): term columns across ("1 tháng"
    ... "12 tháng") and one row per amount band; the first band ("< 200"
    million VND) is the one used, as the plain retail rate.
    """
    counter, online = {}, {}
    order = []
    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])] for tr in table.find_all("tr")]
        rows = [r for r in rows if r]
        term_rows = [r for r in rows if ACB_TERM_RE.match(r[0])]
        if term_rows and not counter:
            for r in term_rows:
                months = ACB_TERM_RE.match(r[0]).group(1)
                vnd_cell = r[-8] if len(r) >= 9 else (r[1] if len(r) > 1 else "")
                label = f"{months} tháng"
                counter[label] = _acb_rate(vnd_cell)
                order.append(label)
            continue
        header = next((r for r in rows if sum("tháng" in c.lower() for c in r) >= 2), None)
        band = next((r for r in rows if r[0].lstrip().startswith("<")), None)
        if header and band and not online:
            term_headers = [c for c in header if re.search(r"tuần|tháng", c, re.I)]
            values = band[-len(term_headers):]
            for h, v in zip(term_headers, values):
                online[" ".join(h.lower().split())] = _acb_rate(v)
    for label in online:
        if label not in order:
            order.append(label)
    return [
        {"term": t, "counter": counter.get(t, "-"), "online": online.get(t, "-")}
        for t in order
        if counter.get(t, "-") != "-" or online.get(t, "-") != "-"
    ]


def fetch_acb_official_rates():
    """ACB's own official rate table, for every term listed.

    The English page (acb.com.vn/en/interest-rate) that this used to read
    stopped rendering any rate table (confirmed Dec 2026: the run timed out
    waiting for rate text that never appears). The Vietnamese page
    acb.com.vn/lai-suat-tien-gui does render real <table>s once its
    JavaScript runs, so this waits for a table there and reads it with
    parse_acb_rate_tables.
    """
    rendered_html = render_js_page(ACB_RATES_URL, wait_selector="table td")
    soup = BeautifulSoup(rendered_html, "html.parser")
    terms = parse_acb_rate_tables(soup)
    if not terms:
        raise RuntimeError(f"No ACB term rows parsed. Page text sample: {diagnostic_snippet(soup, r'Kỳ hạn')!r}")
    return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}


class SourceBlockedError(RuntimeError):
    """A bank's site answered with its own "blocked" page instead of the
    document. The bot leaves it at that (no way around the block is tried)
    and uses 24hmoney.vn for that bank."""


def pdf_text_from_response(resp, bank):
    """Text of a downloaded rate-sheet PDF. A bank's firewall can answer
    with a JSON or HTML "blocked" page (HDBank's says "Blocked by HDBank
    Security" with HTTP 200), which pypdf only reports as "Stream has ended
    unexpectedly"; this names the real cause instead."""
    import io
    from pypdf import PdfReader

    body = resp.content or b""
    if not body.lstrip()[:5].startswith(b"%PDF"):
        sample = re.sub(r"\s+", " ", body[:400].decode("utf-8", "replace")).strip()
        if re.search(r"block|chặn|captcha|access denied|forbidden", sample, re.I):
            raise SourceBlockedError(
                f"{bank} site blocked the rate-sheet download (HTTP {resp.status_code}: {sample[:160]!r})")
        raise RuntimeError(
            f"{bank} rate sheet is not a PDF (HTTP {resp.status_code}, "
            f"{resp.headers.get('content-type', '?')}): {sample[:160]!r}")
    reader = PdfReader(io.BytesIO(body))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    return re.sub(r"[ \t]+", " ", text)


def _vn_date(text, pattern):
    """'21-10-2026' / '26/11/2026' after pattern -> '2026-10-21', or None."""
    match = re.search(pattern + r"\s*(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", text or "", re.I)
    if not match:
        return None
    day, month, year = (int(g) for g in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}"


def fetch_hdbank_official_rates():
    """HDBank's own official rate-sheet PDF, for every term listed in both
    the counter and online sections.

    Like Techcombank's PDF, HDBank's filename has a date/timestamp that
    changes whenever they update it, so the current link is discovered
    from their rate-info hub page each run rather than hardcoded (that
    page still needs a headless browser; reading the PDF itself just
    needs pypdf). Like Sacombank's PDF, HDBank's table has multiple named
    rate tiers per term (not a fixed, uniform column count), so this uses
    the same robust "first percentage after the term label" extraction
    rather than assuming a fixed column position.
    """
    from urllib.parse import urljoin

    hub_url = "https://hdbank.com.vn/vi/personal/cong-cu/interest-rate"
    rendered_html = render_js_page(hub_url, wait_selector="a[href*='.pdf']")
    soup = BeautifulSoup(rendered_html, "html.parser")

    pdf_link = soup.find("a", href=re.compile(r"BIEULAISUATTIENGUIKHACHHANGCANHAN.*\.pdf", re.I))
    if not pdf_link:
        for a in soup.find_all("a", href=re.compile(r"\.pdf", re.I)):
            link_text = a.get_text(strip=True).lower()
            if "lãi suất" in link_text or "lai suat" in link_text:
                pdf_link = a
                break
    if not pdf_link:
        pdf_link = soup.find("a", href=re.compile(r"\.pdf", re.I))
    if not pdf_link:
        raise RuntimeError(
            f"Rate-sheet PDF link not found on hub page. Page text sample: {diagnostic_snippet(soup, r'pdf')!r}"
        )
    pdf_url = urljoin(hub_url, pdf_link["href"])

    pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=20)
    pdf_resp.raise_for_status()
    pdf_text = pdf_text_from_response(pdf_resp, "HDBank")

    def extract_section_terms(section_pattern):
        section_match = re.search(section_pattern, pdf_text, re.I | re.S)
        if not section_match:
            return {}
        section = section_match.group(0)
        rows = {}
        for term_match in re.finditer(
            r"((?:Không kỳ hạn|Dưới \d+|Từ \d+ đến dưới \d+|\d+)\s*tháng)\s*\n?\s*(\d+\.\d+)%",
            section,
        ):
            term_label, rate = term_match.group(1).strip(), term_match.group(2)
            rows.setdefault(term_label, f"{rate}%")
        return rows

    counter_rates = extract_section_terms(r"(?:tại quầy|TẠI QUẦY).*?(?=trực tuyến|TRỰC TUYẾN|$)")
    online_rates = extract_section_terms(r"(?:trực tuyến|TRỰC TUYẾN).*?$")
    if not counter_rates and not online_rates:
        raise RuntimeError(f"No term rows parsed from PDF {pdf_url}. Text sample: {pdf_text[:300]!r}")

    term_order = list(counter_rates.keys())
    for t in online_rates:
        if t not in term_order:
            term_order.append(t)
    terms = [
        {"term": t, "counter": counter_rates.get(t, "-"), "online": online_rates.get(t, "-")}
        for t in term_order
    ]
    return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}


TPBANK_RATES_URL = "https://tpb.vn/cong-cu-tinh-toan/lai-suat"


def _cell_rate(text):
    """'4.75' / '4,75%' -> '4.75%'; an empty or non-numeric cell -> '-'."""
    text = (text or "").strip()
    return normalize_rate(text) if PLAIN_RATE_PATTERN.fullmatch(text) else "-"


def _month_term(label):
    """'01 tháng' / '1 THÁNG' -> '1 tháng'; anything else (weeks, KKH) -> None."""
    match = re.fullmatch(r"0*(\d+)\s*tháng", term_key(label), re.I)
    return f"{int(match.group(1))} tháng" if match else None


def _fold(text):
    """Text for matching: composed accents (TPBank's page writes them
    decomposed), lower case."""
    return unicodedata.normalize("NFC", text or "").casefold()


def parse_tpbank_rate_table(soup):
    """TPBank's "Lãi suất" page (tpb.vn/cong-cu-tinh-toan/lai-suat) shows
    the personal deposit table with columns KÌ HẠN | TIẾT KIỆM TRƯỜNG AN LỘC
    | TIẾT KIỆM ĐIỆN TỬ | TIẾT KIỆM TÍNH LÃI CUỐI KỲ. Counter = the plain
    end-of-term savings column, online = TIẾT KIỆM ĐIỆN TỬ. A term a
    product doesn't offer is a blank cell, shown as "-"."""
    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in r.find_all(["th", "td"])] for r in table.find_all("tr")]
        header = next((r for r in rows if any("điện tử" in _fold(c) for c in r)), None)
        if not header:
            continue
        online_i = next(i for i, c in enumerate(header) if "điện tử" in _fold(c))
        counter_i = next((i for i, c in enumerate(header) if "cuối kỳ" in _fold(c)), None)
        terms = []
        for row in rows:
            if len(row) != len(header) or row is header:
                continue
            term = _month_term(row[0])
            if not term:
                continue
            counter = _cell_rate(row[counter_i]) if counter_i is not None else "-"
            terms.append({"term": term, "counter": counter, "online": _cell_rate(row[online_i])})
        if terms:
            return terms
    return []


def tpbank_table_url(page_html):
    """The address TPBank's own rate page loads its personal-customer table
    from: the page's script runs $('#tab-1').load("/wps/wcm/connect" + path
    + "?source=library&srv=cmpnt&cmpntid=..."), with path set just above.
    Reading that same public fragment needs no browser."""
    path = re.search(r"var\s+path\s*=\s*'([^']+)'", page_html)
    component = re.search(
        r"cmpntid=([0-9a-fA-F-]{20,})[\"']\s*;\s*\$\(\s*['\"]#tab-1['\"]\s*\)\.load", page_html)
    if not (path and component):
        return None
    return (f"https://tpb.vn/wps/wcm/connect{path.group(1)}"
            f"?source=library&srv=cmpnt&cmpntid={component.group(1)}")


def fetch_tpbank_official_rates():
    """TPBank's own rate page (tpb.vn/cong-cu-tinh-toan/lai-suat). Its
    table is loaded by the page's script from a public fragment, which is
    read directly; if the page's script changes, the page is rendered in
    the headless browser instead. (The bot used to look for a rate-sheet
    PDF on a product page, but the only "lãi suất" link there is this
    page, which it then read as a PDF.)
    """
    errors = []
    try:
        page = requests.get(TPBANK_RATES_URL, headers=HEADERS, timeout=20)
        page.raise_for_status()
        table_url = tpbank_table_url(fix_encoding(page).text)
        if not table_url:
            raise RuntimeError("table address not found in the page's script")
        fragment = requests.get(table_url, headers={**HEADERS, "Referer": TPBANK_RATES_URL}, timeout=20)
        fragment.raise_for_status()
        terms = parse_tpbank_rate_table(BeautifulSoup(fix_encoding(fragment).text, "html.parser"))
        if terms:
            return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}
        errors.append("rate table fragment had no rate rows")
    except Exception as e:  # noqa: BLE001
        errors.append(str(e))
    try:
        rendered_html = render_js_page(TPBANK_RATES_URL, wait_selector="#tab-1 table")
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"TPBank rate table not read ({'; '.join(errors)}; browser: {e})") from e
    soup = BeautifulSoup(rendered_html, "html.parser")
    terms = parse_tpbank_rate_table(soup)
    if not terms:
        raise RuntimeError(
            f"No TPBank rate table found ({'; '.join(errors)}). "
            f"Page text sample: {diagnostic_snippet(soup, r'(?i)kì hạn')!r}")
    return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}


def _fetch_generic_official_table(url):
    """Shared fallback for banks with no clean static page or PDF found
    (VietinBank, ACB, MB Bank): renders the page with a headless browser
    and reads whatever rate data is present, without any specific
    interaction (none was confirmed necessary or identified for any of
    the three).

    Waits for rendered percentage TEXT to appear rather than a specific
    <table> tag. That distinction matters: ACB, VietinBank, and MB Bank
    all timed out identically waiting for a <table> selector, and ACB is
    confirmed to be a Next.js app whose navigation renders server-side
    while its data table does not - a strong signal that, like many
    modern React/Next.js sites, the rate data may be rendered as styled
    <div> grids rather than a semantic <table> at all, which would make
    "wait for table" hang forever even after the real numbers had already
    loaded. Waiting on percentage text instead is agnostic to which the
    page actually uses.

    Parses the first real <table> that has rate rows, in case one does
    exist (see _first_table_terms for why only the first), and falls back
    to a general "term label followed by a percentage" text pattern
    otherwise. No promises this works for any of the three - if it
    reports "unavailable", check the diagnostic snippet in the error
    against the page's current layout, or consider it may need the kind
    of interaction BIDV's fetcher performs, which would need its own
    investigation to identify correctly.
    """
    rendered_html = render_js_page(url, wait_selector="text=/\\d\\s*%/")
    soup = BeautifulSoup(rendered_html, "html.parser")

    terms = _first_table_terms(
        soup, lambda cells: next((c for c in cells[1:] if PLAIN_RATE_PATTERN.fullmatch(c)), None)
    )

    if not terms:
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
        seen = set()
        for m in re.finditer(
            r"((?:Không kỳ hạn|Dưới \d+|Từ \d+ đến dưới \d+|\d+)\s*(?:tháng|ngày))"
            r"\s*[:\-]?\s*(\d+[.,]\d+)\s*%",
            text,
        ):
            term_label = m.group(1).strip()
            if term_label in seen:
                continue
            seen.add(term_label)
            rate = normalize_rate(m.group(2))
            terms.append({"term": term_label, "counter": rate, "online": rate})

    if not terms:
        raise RuntimeError(
            f"No usable rate rows found via table or text pattern. Page text sample: {diagnostic_snippet(soup)!r}"
        )
    return {"as_of": now_vn().strftime("%Y-%m-%d"), "terms": terms}


MB_RATES_URL = "https://www.mbbank.com.vn/ho-tro/bieu-lai-suat?tab=lai-suat-huy-dong"


def parse_mb_rate_table(soup):
    """MB Bank's deposit rate sheet ("Lãi suất huy động MB"): the first
    table under "Lãi suất tiết kiệm khách hàng cá nhân bằng đồng Việt Nam",
    columns Kỳ hạn | under 1 billion VND: paid at end, upfront, monthly |
    over 1 billion: the same three. The sheet has no separate online rate,
    so counter = under 1 billion, interest paid at end of term, and online
    is "-". Only month terms are kept (not KKH or weeks). The page then
    repeats the table for central and southern branches and for foreign
    currencies; only the first VND table is read."""
    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in r.find_all(["th", "td"])] for r in table.find_all("tr")]
        head = _fold(" ".join(" ".join(r) for r in rows[:2]))
        if "kỳ hạn" not in head or "dưới 1 tỷ" not in head:
            continue
        terms = []
        for row in rows:
            term = _month_term(row[0]) if row else None
            if term and len(row) >= 2:
                terms.append({"term": term, "counter": _cell_rate(row[1]), "online": "-"})
        if terms:
            return terms
    return []


def fetch_mb_official_rates():
    """MB Bank's own deposit rate sheet. The page lists the current sheet
    as a card; its table shows after the card's "Xem trước" (preview)
    button is pressed, so the headless browser presses it."""
    rendered_html = render_js_page(
        MB_RATES_URL,
        wait_selector="text=Xem trước",
        click_selector="text=Xem trước",
        after_click_selector="table:has-text('dưới 1 tỷ')",
        # MB's page is slow from GitHub's runners: one Check sources run read
        # it in 54 s, the next timed out at 40 s on every try.
        goto_timeout_ms=60000,
        selector_timeout_ms=75000,
    )
    soup = BeautifulSoup(rendered_html, "html.parser")
    terms = parse_mb_rate_table(soup)
    if not terms:
        raise RuntimeError(
            f"No MB Bank rate table found. Page text sample: {diagnostic_snippet(soup, r'(?i)kỳ hạn')!r}")
    as_of = _vn_date(soup.get_text(" ", strip=True), r"hiệu lực từ ngày") or now_vn().strftime("%Y-%m-%d")
    return {"as_of": as_of, "terms": terms}


VPBANK_DOCS_URL = (
    "https://www.vpbank.com.vn/tai-lieu-bieu-mau?path=%2Ftai-lieu-bieu-mau%2Flai-suat-huy-dong"
    "%2Fkhach-hang-ca-nhan%2F{year}&category=%2Ftai-lieu-bieu-mau%2Flai-suat-huy-dong"
)


def pick_vpbank_rate_sheet(soup, base_url):
    """The newest personal deposit rate sheet linked on VPBank's documents
    page (category "Lãi suất huy động", "Khách hàng cá nhân"): links under
    /lai-suat-huy-dong/khcn/ ending in .pdf, newest by the "từ ngày
    DD/MM/YYYY" date in the link text, else the first one."""
    from urllib.parse import urljoin

    best = None
    for a in soup.find_all("a", href=re.compile(r"lai-suat-huy-dong/khcn/.*\.pdf", re.I)):
        date = _vn_date(a.get_text(" ", strip=True), r"ngày") or ""
        if best is None or date > best[0]:
            best = (date, urljoin(base_url, a["href"]))
    return best[1] if best else None


def _numbers_after(text, label_pattern):
    """The run of decimal numbers right after the first match of
    label_pattern, e.g. the rates on the '< 1 tỷ' row."""
    match = re.search(label_pattern, text)
    if not match:
        return []
    return re.findall(r"\d+[.,]\d+", re.match(r"[\s\d.,]*", text[match.end():]).group(0))


def parse_vpbank_rate_sheet(pdf_text):
    """VPBank's "Biểu lãi suất huy động vốn bằng VND dành cho khách hàng cá
    nhân" PDF. Section 1 (tiết kiệm thường, interest paid at end of term)
    has a "Tại quầy" table and a "Kênh Online" table; each has the terms
    as columns (1-3 tuần, 1T, 2T ... 36T) and one row per deposit size.
    The smallest size row ("< 1 tỷ") is read; the 1-3 week rate is a cell
    spanning every row, so it may or may not appear on that row's line."""
    section = re.search(r"lĩnh lãi cuối kỳ(.*?)(?:\n\s*2\s*\.|trả lãi trước|$)", pdf_text, re.I | re.S)
    section = section.group(1) if section else pdf_text
    online_at = re.search(r"Kênh\s*Online", section, re.I)
    parts = {"counter": section[:online_at.start()] if online_at else section,
             "online": section[online_at.end():] if online_at else ""}
    rates = {}
    months = None
    for channel, part in parts.items():
        part_months = [int(m) for m in re.findall(r"(?<![\d.,])(\d{1,2})\s*T\b", part)]
        if part_months:
            months = part_months
        if not months:
            continue
        values = _numbers_after(part, r"<\s*1\s*tỷ")
        if len(values) == len(months) + 1:
            values = values[1:]  # the 1-3 week rate came first on this line
        if len(values) != len(months):
            continue
        rates[channel] = dict(zip(months, (normalize_rate(v) for v in values)))
    if not rates:
        if len(re.findall(r"\d+[.,]\d+", pdf_text)) < 10:
            raise RuntimeError(
                "VPBank's rate sheet has no readable numbers: the PDF draws its tables as "
                "pictures, not text, so they can't be read without OCR")
        raise RuntimeError(f"No '< 1 tỷ' rate row read. Text sample: {section[:300]!r}")
    all_months = sorted(set().union(*(r.keys() for r in rates.values())))
    return [{"term": f"{m} tháng",
             "counter": rates.get("counter", {}).get(m, "-"),
             "online": rates.get("online", {}).get(m, "-")} for m in all_months]


# VPBank's sheet lists these terms (months) as its columns. Used only to
# fill in header cells that OCR misreads ("77" for 7T, "TIT" for 11T), and
# only when every header it did read agrees with this list.
VPBANK_SHEET_MONTHS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 18, 24, 36]
VPBANK_OCR_MAX_GAP = 1.5  # percentage points from 24hmoney.vn before the OCR read is distrusted


def ocr_pdf_first_page(pdf_bytes, dpi=300):
    """Tesseract's word list (TSV) for the first page of a PDF, rendered
    with pdftoppm. Needs the tesseract-ocr and poppler-utils packages
    (installed by the workflows)."""
    import shutil
    import subprocess
    import tempfile

    for tool in ("pdftoppm", "tesseract"):
        if not shutil.which(tool):
            raise RuntimeError(f"OCR not available: {tool} is not installed")
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "sheet.pdf")
        with open(pdf_path, "wb") as f:
            f.write(pdf_bytes)
        subprocess.run(["pdftoppm", "-r", str(dpi), "-f", "1", "-l", "1", "-png", pdf_path,
                        os.path.join(tmp, "page")], check=True, capture_output=True, timeout=120)
        images = sorted(n for n in os.listdir(tmp) if n.startswith("page") and n.endswith(".png"))
        if not images:
            raise RuntimeError("pdftoppm made no page image")
        done = subprocess.run(["tesseract", os.path.join(tmp, images[0]), "stdout", "--psm", "11",
                               "-l", "eng", "tsv"], check=True, capture_output=True, timeout=180)
        return done.stdout.decode("utf-8", "replace")


def _ocr_words(tsv_text):
    """Tesseract TSV -> [{text, x (centre), y (centre)}] for non-empty words."""
    words = []
    lines = tsv_text.splitlines()
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) < 12 or not cols[11].strip():
            continue
        left, top, width, height = (int(float(c)) for c in cols[6:10])
        words.append({"text": cols[11].strip(), "x": left + width / 2, "y": top + height / 2})
    return words


def parse_vpbank_ocr(tsv_text):
    """Section 1 of VPBank's sheet (interest paid at end of term) as read by
    OCR: the first '< 1 tỷ' row is the "Tại quầy" (counter) table, the
    second the "Kênh Online" table. Each row's rates are matched to the
    term headers above them by column position. Raises if the layout
    isn't what's expected, so the bot falls back to 24hmoney.vn."""
    words = _ocr_words(tsv_text)
    rate_re = re.compile(r"^\d{1,2}[.,]\d{2}$")
    row_labels = [w for w in words if re.match(r"^<\s*1\s*t", w["text"], re.I)]
    row_labels.sort(key=lambda w: w["y"])
    if len(row_labels) < 2:
        raise RuntimeError(f"OCR found {len(row_labels)} '< 1 tỷ' row(s), expected 2")
    counter_row, online_row = row_labels[0], row_labels[1]
    if not any(re.match(r"^online$", w["text"], re.I) and counter_row["y"] < w["y"] < online_row["y"]
               for w in words):
        raise RuntimeError("OCR did not find 'Kênh Online' between the two '< 1 tỷ' rows")

    def read_row(label):
        cells = sorted((w for w in words if abs(w["y"] - label["y"]) < 25 and w["x"] > label["x"]
                        and rate_re.match(w["text"])), key=lambda w: w["x"])
        headers = sorted((w for w in words if label["y"] - 260 < w["y"] < label["y"] - 60
                          and any(abs(w["x"] - c["x"]) < 45 for c in cells)), key=lambda w: w["x"])
        if len(headers) != len(cells) or len(cells) < 10:
            raise RuntimeError(f"OCR read {len(cells)} rates and {len(headers)} term headers on one row")
        parsed = [int(m.group(1)) if (m := re.fullmatch(r"(\d{1,2})T", h["text"])) else None
                  for h in headers]
        if all(parsed) and parsed == sorted(set(parsed)):
            months = parsed
        elif (len(parsed) == len(VPBANK_SHEET_MONTHS)
              and sum(p is not None for p in parsed) >= len(parsed) // 2
              and all(p is None or p == m for p, m in zip(parsed, VPBANK_SHEET_MONTHS))):
            months = VPBANK_SHEET_MONTHS
        else:
            raise RuntimeError(f"OCR term headers don't match VPBank's terms: {[h['text'] for h in headers]}")
        rates = {}
        for month, cell in zip(months, cells):
            value = float(cell["text"].replace(",", "."))
            if not 0.1 <= value <= 15:
                raise RuntimeError(f"OCR read an unlikely rate {cell['text']} for {month} months")
            rates[month] = normalize_rate(cell["text"])
        return rates

    counter, online = read_row(counter_row), read_row(online_row)
    months = sorted(set(counter) | set(online))
    return [{"term": f"{m} tháng", "counter": counter.get(m, "-"), "online": online.get(m, "-")}
            for m in months]


def check_against_24hmoney(terms, reference_terms, max_gap=VPBANK_OCR_MAX_GAP):
    """Distrust an OCR read when a term both sources list differs from
    24hmoney.vn by more than max_gap points (a misread digit, e.g. 6.30 read
    as 8.30). Rates that moved a little since 24hmoney last updated pass."""
    reference = {term_months(t["term"]): t for t in reference_terms}
    compared = 0
    for t in terms:
        ref = reference.get(term_months(t["term"]))
        if not ref:
            continue
        for key in ("counter", "online"):
            ours, theirs = rate_number(t[key]), rate_number(ref.get(key))
            if ours is None or theirs is None:
                continue
            compared += 1
            if abs(ours - theirs) > max_gap:
                raise RuntimeError(
                    f"OCR read {t[key]} for {t['term']} ({key}) but 24hmoney.vn has {ref.get(key)}")
    return compared


def fetch_vpbank_official_rates():
    """VPBank's own personal deposit rate sheet (PDF), found on its
    documents page under "Lãi suất huy động" for this year (or last year,
    early in January before a new sheet is out)."""
    year = now_vn().year
    pdf_url = None
    for y in (year, year - 1):
        url = VPBANK_DOCS_URL.format(year=y)
        try:
            rendered_html = render_js_page(url, wait_selector="a[href*='lai-suat-huy-dong/khcn']")
        except Exception:  # noqa: BLE001 - no sheet listed for this year
            continue
        soup = BeautifulSoup(rendered_html, "html.parser")
        pdf_url = pick_vpbank_rate_sheet(soup, url)
        if pdf_url:
            break
    if not pdf_url:
        raise RuntimeError("No personal deposit rate sheet linked on VPBank's documents page")
    pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=30)
    pdf_resp.raise_for_status()
    pdf_text = pdf_text_from_response(pdf_resp, "VPBank")
    try:
        terms = parse_vpbank_rate_sheet(pdf_text)
    except RuntimeError as text_error:
        if "pictures" not in str(text_error):
            raise
        # The sheet's tables are drawn as pictures: read them with OCR,
        # then check the numbers against 24hmoney.vn before trusting them.
        tsv = ocr_pdf_first_page(pdf_resp.content)
        terms = parse_vpbank_ocr(tsv)
        try:
            reference = fetch_bank_all_rates("vpbank")["terms"]
        except Exception as e:  # noqa: BLE001 - the OCR read stands on its own checks then
            print(f"VPBank OCR: 24hmoney.vn not available for the cross-check ({e})")
            reference = []
        check_against_24hmoney(terms, reference)
        ocr_text = " ".join(w["text"] for w in _ocr_words(tsv))
        as_of = _vn_date(ocr_text, r"ng[aà]y") or now_vn().strftime("%Y-%m-%d")
        return {"as_of": f"{as_of} (read by OCR from VPBank's PDF)", "terms": terms}
    as_of = _vn_date(pdf_text, r"từ ngày") or now_vn().strftime("%Y-%m-%d")
    return {"as_of": as_of, "terms": terms}


# 24hmoney.vn page for each bank, used only when the bank's own page or
# PDF fails (see fetch_with_24hmoney_fallback). Banks change their sites
# far more often than 24hmoney changes its one consistent table layout:
# in Dec 2026 five of the ten official sources broke in the same week.
FALLBACK_24HMONEY_SLUGS = {
    "Vietcombank": "vietcombank",
    "Techcombank": "techcombank",
    "BIDV": "bidv",
    "VietinBank": "vietinbank",
    "Sacombank": "sacombank",
    "ACB": "acb",
    "HDBank": "hdbank",
    "TPBank": "tpbank",
    "MB Bank": "mbbank",
    "VPBank": "vpbank",
}


def fetch_with_24hmoney_fallback(name, fetcher):
    """Runs a bank's official fetcher, and if it fails, reads the same
    bank's rates from 24hmoney.vn instead, so one changed bank site costs
    a less direct source for that bank rather than a blank row. as_of says
    which source was used, so the email shows it.
    """
    try:
        return fetcher()
    except Exception as official_error:
        slug = FALLBACK_24HMONEY_SLUGS.get(name)
        if not slug:
            raise
        print(f"{name} official source failed ({official_error}), trying 24hmoney.vn.")
        try:
            data = fetch_bank_all_rates(slug)
        except Exception as fallback_error:
            raise RuntimeError(
                f"{official_error} (24hmoney.vn fallback also failed: {fallback_error})"
            ) from official_error
        terms = [
            {**t, "counter": normalize_rate(t["counter"]), "online": normalize_rate(t["online"])}
            for t in data["terms"]
        ]
        return {"as_of": f"{data['as_of']} via 24hmoney.vn (bank site failed)", "terms": terms}


COMMERCIAL_BANK_FETCHERS = [
    ("Vietcombank", fetch_vietcombank_official_rates),
    ("Techcombank", fetch_techcombank_official_rates),
    ("BIDV", fetch_bidv_official_rates),
    ("VietinBank", fetch_vietinbank_official_rates),
    ("Sacombank", fetch_sacombank_official_rates),
    ("ACB", fetch_acb_official_rates),
    ("HDBank", fetch_hdbank_official_rates),
    ("TPBank", fetch_tpbank_official_rates),
    ("MB Bank", fetch_mb_official_rates),
    ("VPBank", fetch_vpbank_official_rates),
]


# --- Special products ---------------------------------------------------------
#
# Certificates of deposit are a fundamentally different product from the
# regular savings tables above: bond-like (fixed term, no early
# withdrawal, but transferable/usable as loan collateral), sold in
# periodic limited-scale issuances rather than an always-open account, and
# priced noticeably higher than regular savings for the same bank. Both
# this and a bank's regular savings rate can be simultaneously accurate -
# they're just different products, which is why this gets its own section
# rather than folding into the terms tables above.
#
# Both Vietcombank's and Techcombank's are tracked here, since both were
# specifically asked about and both have a stable, server-rendered
# official product page with a clean "up to X%" headline (confirmed by
# fetching each directly). Other banks may or may not run an equivalent
# product, and each would need its own page checked the same way these
# two were (see README) before adding it.

SPECIAL_PRODUCT_SOURCES = [
    ("Vietcombank Certificate of Deposit",
     "https://www.vietcombank.com.vn/vi-VN/KHCN/SPDV/Dau-tu/Chung-chi-tien-gui-truc-tuyen"),
    ("Techcombank Bao Loc Certificate of Deposit",
     "https://techcombank.com/en/personal/save/certificate-of-deposit"),
]


def fetch_vcb_certificate_of_deposit_rate():
    """Vietcombank's Certificate of Deposit ("Chứng chỉ tiền gửi trực
    tuyến") headline rate. Sold only through the VCB Digibank app in
    periodic limited issuances - this is NOT the same product as the
    regular Vietcombank savings row in the commercial banks section above.

    Vietcombank's product page for this is a stable, permanent URL that
    they update with the current issuance's headline rate each time,
    rather than a dated news article (which a script has no reliable way
    to discover new instances of on its own). Confirmed server-rendered -
    the rate is present in the raw HTML.

    Takes the MAXIMUM of all matches rather than the first: responsive
    pages often embed more than one copy of the same promotional text
    (e.g. a separate mobile-layout block hidden via CSS, which
    BeautifulSoup still sees since it doesn't execute CSS/JS) - if one
    copy is stale, taking the max is more robust than trusting whichever
    happened to appear first in the raw HTML.
    """
    url = "https://www.vietcombank.com.vn/vi-VN/KHCN/SPDV/Dau-tu/Chung-chi-tien-gui-truc-tuyen"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    fix_encoding(resp)
    soup = BeautifulSoup(resp.text, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    matches = re.findall(r"[Ll]ãi suất.{0,20}?đến\s*(\d+[,.]?\d*)\s*%\s*/\s*năm", text)
    if not matches:
        raise RuntimeError(
            f"Headline rate not found - product may be between issuances. "
            f"Page text sample: {diagnostic_snippet(soup, r'%')!r}"
        )
    rate = max(matches, key=lambda m: float(m.replace(",", "."))).replace(",", ".")
    return {"rate": f"{rate}%", "as_of": now_vn().strftime("%Y-%m-%d")}


def fetch_tcb_certificate_of_deposit_rate():
    """Techcombank's Bao Loc Certificate of Deposit ("Chứng chỉ tiền gửi
    Bảo Lộc") headline rate - Techcombank's equivalent to Vietcombank's
    product above, though structured differently: priced by exact holding
    period (days/months) rather than Vietcombank's fixed 6/9/12-month
    terms, and it's an always-open product rather than periodic limited
    issuances. Sold through Techcombank Mobile.

    Techcombank's product page states a headline "up to X% for 3M holding"
    figure, confirmed present in the raw HTML (server-rendered, same as
    Vietcombank's page above) - this is the rate for a 3-month hold,
    Techcombank's own headline comparison point, not necessarily the
    maximum rate available at longer holding periods.

    Takes the MAXIMUM of all matches rather than the first, for the same
    duplicate/hidden-content-block reason as the Vietcombank fetcher above.
    """
    url = "https://techcombank.com/en/personal/save/certificate-of-deposit"
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    fix_encoding(resp)
    soup = BeautifulSoup(resp.text, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    matches = re.findall(r"profit up to\s*(\d+(?:\.\d+)?)\s*%\s*/\s*year", text, re.I)
    if not matches:
        matches = tcb_cd_reference_table_rates(text)
    if not matches:
        raise RuntimeError(
            f"Headline rate not found - page markup may have changed. "
            f"Page text sample: {diagnostic_snippet(soup, r'%')!r}"
        )
    rate = max(matches, key=float)
    return {"rate": f"{rate}%", "as_of": now_vn().strftime("%Y-%m-%d")}


def tcb_cd_reference_table_rates(text):
    """Techcombank dropped the "profit up to X%/year" headline (Dec 2026)
    and now shows a "reference yield table": one row per holding period,
    with a rate for each customer tier (Private, Priority, Inspire,
    Others). This returns the rates on the 3-month row, the same holding
    period the old headline quoted; the caller takes the highest, which is
    what "up to" meant.
    """
    row = re.search(r"\b3 months?\b[^%]{0,20}?((?:\d+(?:\.\d+)?\s*%\s*){1,4})", text, re.I)
    return re.findall(r"(\d+(?:\.\d+)?)\s*%", row.group(1)) if row else []


SPECIAL_PRODUCT_FETCHERS = [
    ("Vietcombank Certificate of Deposit", fetch_vcb_certificate_of_deposit_rate),
    ("Techcombank Bao Loc Certificate of Deposit", fetch_tcb_certificate_of_deposit_rate),
]


# --- TradingEconomics cache ---------------------------------------------------
#
# TradingEconomics-routed fetches (BOJ/PBOC policy rates, all six deposit
# rates) started returning 405 errors uniformly, while FRED/ECB/BOE's own
# APIs kept working fine on the exact same runs - a precise pattern
# pointing at TradingEconomics specifically, not a general network issue.
# The likely cause: this runs every 30 minutes (~576 requests/day to TE)
# for data that changes at most weekly, which looks like abuse regardless
# of how convincing any individual request is. The fix is to actually
# request less often, not to make requests look more like a browser - a
# cached value reused for a few hours is a legitimate response to that,
# not an attempt to evade detection.

def _load_te_cache():
    if not os.path.exists(TE_CACHE_FILE):
        return {}
    try:
        with open(TE_CACHE_FILE) as f:
            content = f.read().strip()
        return json.loads(content) if content else {}
    except json.JSONDecodeError:
        return {}


def _save_te_cache(cache):
    with open(TE_CACHE_FILE, "w") as f:
        json.dump(cache, f)


def _te_cache_is_fresh(entry):
    if not entry or "fetched_at" not in entry:
        return False
    try:
        fetched_at = datetime.fromisoformat(entry["fetched_at"])
    except ValueError:
        return False
    age_hours = (now_vn() - fetched_at).total_seconds() / 3600
    return age_hours < TE_CACHE_MAX_AGE_HOURS


def cached_te_fetch(cache, cache_key, fetcher, name, label):
    """Wraps a TradingEconomics-routed fetch with a cache: reuses a result
    fetched within the last TE_CACHE_MAX_AGE_HOURS instead of hitting TE
    again, and only makes a real request when the cache is stale or empty.
    """
    entry = cache.get(cache_key)
    if entry and _te_cache_is_fresh(entry):
        return entry["data"]
    result = _try_fetch(fetcher, name, label)
    # Only cache a successful fetch - an error shouldn't get "stuck" for
    # hours; a failed run should just try again next time.
    if result.get("ok"):
        cache[cache_key] = {"data": result, "fetched_at": now_vn().isoformat()}
    return result


# --- State (for change detection) --------------------------------------------


def load_previous_rates():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE) as f:
            content = f.read().strip()
        if not content:
            return None
        return json.loads(content)
    except json.JSONDecodeError:
        print(f"{STATE_FILE} exists but isn't valid JSON, treating as no previous state.")
        return None


def save_rates(results, previous_rates=None):
    """Save this run's rates. A source that failed this run keeps the rate
    it had before, so its next good run compares against a real number."""
    snapshot = {"central_banks": {}, "commercial_banks": {}, "special_products": {}}
    if isinstance(previous_rates, dict):
        for section in snapshot:
            old = previous_rates.get(section)
            if isinstance(old, dict):
                snapshot[section] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in old.items()}
    for name, r in results.get("central_banks", {}).items():
        entry = snapshot["central_banks"].get(name) or {}
        if r["policy"].get("ok"):
            entry["policy"] = r["policy"]["rate"]
        if r["deposit"].get("ok"):
            entry["deposit"] = r["deposit"]["rate"]
        if entry:
            snapshot["central_banks"][name] = entry
    for name, r in results.get("commercial_banks", {}).items():
        if r.get("ok"):
            snapshot["commercial_banks"][name] = r["terms"]
    for name, r in results.get("special_products", {}).items():
        if r.get("ok"):
            snapshot["special_products"][name] = r["rate"]
    with open(STATE_FILE, "w") as f:
        json.dump(snapshot, f)


# --- Rate history and its chart -----------------------------------------------

RATE_HISTORY_FILE = "rate_history.csv"  # date,name,rate: a row only when a rate changes
CHART_FILE = "email_chart.png"
CHART_DAYS = 180
CHART_PANELS = 8
AVERAGE_NAME = "Average, 12-month deposit"


def rate_number(rate):
    """"5,4%" -> 5.4; "4.25% - 4.50%" -> 4.5 (the top of a range); None if there is no number."""
    numbers = _NUMBER_RE.findall(str(rate or "").replace(",", ".").replace(" - ", " "))
    return max(float(n) for n in numbers) if numbers else None


COUNTER_SUFFIX = " counter"  # "MB Bank, 12-month counter": the at-the-counter rate


def rates_to_track(results):
    """{name: percent} of every rate that came back this run: each central
    bank's policy and deposit rate, and each commercial bank's 12-month rate.

    "<bank>, 12-month" is the online rate (usually the best on offer). When a
    bank's sheet has no online rate, its counter rate goes to its own line,
    "<bank>, 12-month counter", and the online line keeps its last value:
    the two are different products, and mixing them drew a fake cut when MB
    Bank's own page (counter rates only) replaced 24hmoney.vn on 22/12/2026
    (online 6.3% -> counter 5.7%)."""
    out = {}
    for name, r in results.get("central_banks", {}).items():
        for kind in ("policy", "deposit"):
            if r.get(kind, {}).get("ok"):
                out[f"{name}, {kind}"] = rate_number(r[kind]["rate"])
    for name, r in results.get("commercial_banks", {}).items():
        if r.get("ok"):
            term = next((t for t in r.get("terms") or [] if term_months(t["term"]) == 12), {})
            online = rate_number(term.get("online"))
            if online is not None:
                out[f"{name}, 12-month"] = online
            else:
                out[f"{name}, 12-month{COUNTER_SUFFIX}"] = rate_number(term.get("counter"))
    return {name: value for name, value in out.items() if value is not None}


def load_rate_history():
    """{name: [(day, rate), ...]}, oldest first."""
    history = {}
    if os.path.exists(RATE_HISTORY_FILE):
        with open(RATE_HISTORY_FILE, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                history.setdefault(row.get("name"), []).append((row.get("date"), row.get("rate")))
    return {name: botchart.daily_last(rows) for name, rows in history.items() if name}


def update_rate_history(results):
    """Adds this run's rates to RATE_HISTORY_FILE where they differ from the
    last ones, and returns the whole history. A source that failed this run
    adds nothing, so its last rate simply holds."""
    history = load_rate_history()
    today = now_vn().date()
    for name, value in rates_to_track(results).items():
        rows = history.setdefault(name, [])
        if not rows or rows[-1][1] != value:
            history[name] = botchart.daily_last(rows + [(today, value)])
    with open(RATE_HISTORY_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "name", "rate"])
        writer.writerows([day.isoformat(), name, rate] for name, rows in history.items() for day, rate in rows)
    return history


def average_series(history):
    """The commercial banks' average 12-month rate on each day it changed. Only
    banks recorded from the first day count, so a bank that is added or comes
    back later does not move the average."""
    banks = [rows for name, rows in history.items() if name.endswith(", 12-month") and rows]
    if not banks:
        return []
    first = min(rows[0][0] for rows in banks)
    banks = [rows for rows in banks if rows[0][0] == first]
    days = sorted({day for rows in banks for day, _ in rows})
    return [(day, sum([v for d, v in rows if d <= day][-1] for rows in banks) / len(banks)) for day in days]


def page_name(name):
    """A history line's name for the Vietnamese status page:
    "MB Bank, 12-month counter" -> "MB Bank, 12 tháng tại quầy"."""
    for end, vi in (((", 12-month" + COUNTER_SUFFIX), ", 12 tháng tại quầy"), (", 12-month", ", 12 tháng online"),
                    (", policy", ", lãi suất điều hành"), (", deposit", ", lãi suất tiền gửi")):
        if name.endswith(end):
            return name[:-len(end)] + vi
    return name


CHART_PAGE_FILE = os.path.join("docs", "chart.json")  # the status page's "Những ngày qua"


def save_page_chart(history):
    """The email's chart for the status page (docs/chart.json), in Vietnamese,
    on every run with rates, email or not: the average 12-month deposit rate
    and the rates that changed in the last CHART_DAYS days, biggest change
    first. Written only when it changes; never stops the run."""
    try:
        today = now_vn().date()

        def panel(name, rows):
            return botchart.panel(name, rows, unit="%", decimals=2, days=CHART_DAYS, today=today, step=True)

        panels = botchart.enough(panel(page_name(name), rows) for name, rows in history.items())
        moved = sorted((p for p in panels if p["low"] != p["high"]),
                       key=lambda p: abs(p["last"] - p["first"]), reverse=True)
        average = panel("Trung bình tiết kiệm 12 tháng", average_series(history))
        note = "Chỉ vẽ các lãi suất có thay đổi." if moved else (
            f"Không lãi suất nào trong {len(panels)} lãi suất theo dõi thay đổi trong {CHART_DAYS} ngày qua.")
        botchart.save_page(CHART_PAGE_FILE, ([average] if average else []) + moved[:CHART_PANELS - 1], note=note)
    except Exception as e:  # noqa: BLE001
        print(f"Could not update {CHART_PAGE_FILE}: {e}")


def history_chart(history):
    """The average 12-month deposit rate and every rate that changed in the
    last CHART_DAYS days, biggest change first. Rates move rarely, so flat
    lines are named in words instead of drawn. Returns
    botchart.email_chart()'s {"png", "html", "text"}."""
    today = now_vn().date()

    def panel(name, rows):
        return botchart.panel(name, rows, unit="%", decimals=2, days=CHART_DAYS, today=today,
                              step=True, numbers="en")

    panels = botchart.enough(panel(name, rows) for name, rows in history.items())
    moved = sorted((p for p in panels if p["low"] != p["high"]),
                   key=lambda p: abs(p["last"] - p["first"]), reverse=True)
    if panels and not moved:
        since = min(p["since"] for p in panels).strftime("%d %b %Y")
        text = f"None of the {len(panels)} tracked rates has changed since {since}, so there is no chart to draw."
        return {"png": None, "html": f'<p style="margin:0;font-size:13px;color:#596170;">{text}</p>', "text": [text]}
    average = panel(AVERAGE_NAME, average_series(history))
    return botchart.email_chart("ratechart", ([average] if average else []) + moved[:CHART_PANELS - 1], lang="en",
                                note="Only rates that changed are drawn." if moved else "")


def prev_entry(previous_rates, name):
    """Backward-compat across two prior state-file formats: the oldest
    stored a flat rate string per bank ({name: "4.5%"}); the version right
    before this one stored {name: {"policy": ..., "deposit": ...}} at the
    top level (no central/commercial split). Both are handled below so
    neither crashes - old-format entries are treated as "no previous data"
    for that bank rather than guessed at.
    """
    if not previous_rates:
        return {}
    section = previous_rates.get("central_banks")
    if isinstance(section, dict) and isinstance(section.get(name), dict):
        return section[name]
    prev = previous_rates.get(name)
    return prev if isinstance(prev, dict) else {}


def prev_commercial_terms(previous_rates, name):
    """Returns the previous run's list of {term, counter, online} dicts for
    a commercial bank, or None if there's no comparable previous data
    (including from the single-rate-per-bank format used before this
    version, which can't be compared term-for-term).
    """
    if not previous_rates:
        return None
    section = previous_rates.get("commercial_banks")
    if not isinstance(section, dict):
        return None
    prev = section.get(name)
    return prev if isinstance(prev, list) else None


def prev_special_rate(previous_rates, name):
    if not previous_rates:
        return None
    section = previous_rates.get("special_products")
    return section.get(name) if isinstance(section, dict) else None


def term_key(label):
    """A term label with Unicode form and whitespace evened out, so the same
    label read twice ("04 tháng" with a regular vs a non-breaking space,
    composed vs decomposed accents) compares equal.
    """
    return " ".join(unicodedata.normalize("NFC", label or "").split())


def rate_changed(prev_rate, rate):
    """True when there is a previous rate and it differs from rate once both
    are normalized - so "2,1%" vs "2.10%" is not a change.
    """
    return bool(prev_rate) and normalize_rate(prev_rate) != normalize_rate(rate)


def pair_with_previous(terms, prev_terms):
    """Pairs each of a bank's term rows with the previous run's row for the
    same term (None when there isn't one), as [(term, prev_term)].

    A label can appear more than once in a bank's list (a page whose
    tables were merged, or a list saved by an older version of this
    script), so the n-th row with a label is paired with the n-th previous
    row with that label - always pairing with the first one compared
    rows from different tables and showed a "was" badge on nearly every
    row even when nothing had changed.
    """
    prev_by_label = {}
    for pt in prev_terms or []:
        prev_by_label.setdefault(term_key(pt.get("term")), []).append(pt)
    seen = Counter()
    pairs = []
    for t in terms:
        key = term_key(t["term"])
        candidates = prev_by_label.get(key, [])
        pairs.append((t, candidates[seen[key]] if seen[key] < len(candidates) else None))
        seen[key] += 1
    return pairs


def term_row_changed(t, prev_t):
    return bool(prev_t) and (
        rate_changed(prev_t.get("counter"), t["counter"]) or rate_changed(prev_t.get("online"), t["online"])
    )


# Term rows are the bulk of the email (~350 bytes of HTML each), and Gmail
# clips an email whose HTML passes ~102 KB, hiding everything after that
# point. When the banks together list more than MAX_TERM_ROWS rows, the
# longest lists are cut down to their key terms until the total fits.
MAX_TERM_ROWS = 80
KEY_TERM_MONTHS = (1, 3, 6, 9, 12, 13, 18, 24, 36)
TERM_MONTHS_PATTERN = re.compile(r"0*(\d+)\s*(?:m|months?|tháng)", re.I)


def term_months(label):
    """Length of a plain month term ("12 months", "12M", "12 Tháng",
    "012 tháng") in months, or None for anything else (weeks, ranges...).
    """
    match = TERM_MONTHS_PATTERN.fullmatch(term_key(label))
    return int(match.group(1)) if match else None


def banks_to_shorten(commercial_banks):
    """Names of the banks whose term lists are shown with key terms only,
    longest list first, until the rows left add up to MAX_TERM_ROWS or less.
    """
    counts = {name: len(r["terms"]) for name, r in commercial_banks.items() if r.get("ok")}
    total = sum(counts.values())
    shortened = set()
    for name in sorted(counts, key=lambda n: counts[n], reverse=True):
        if total <= MAX_TERM_ROWS:
            break
        shortened.add(name)
        total -= max(0, counts[name] - len(KEY_TERM_MONTHS))
    return shortened


def terms_to_show(terms, prev_terms, shorten=False):
    """The (term, prev_term) pairs to show for one bank, and how many rows
    were left out. With shorten, only the first row for each of
    KEY_TERM_MONTHS is kept (or the first len(KEY_TERM_MONTHS) rows, if
    none of the labels is a plain month term), plus every row whose rate
    changed - a change is never hidden.
    """
    pairs = pair_with_previous(terms, prev_terms)
    if not shorten:
        return pairs, 0
    has_key_terms = any(term_months(t["term"]) in KEY_TERM_MONTHS for t, _ in pairs)
    shown, seen_months = [], set()
    for i, (t, prev_t) in enumerate(pairs):
        months = term_months(t["term"])
        if has_key_terms:
            keep = months in KEY_TERM_MONTHS and months not in seen_months
            seen_months.add(months)
        else:
            keep = i < len(KEY_TERM_MONTHS)
        if keep or term_row_changed(t, prev_t):
            shown.append((t, prev_t))
    return shown, len(pairs) - len(shown)


def _terms_signature(terms):
    if terms is None:
        return None
    return [
        (term_key(t.get("term")), normalize_rate(t.get("counter")), normalize_rate(t.get("online")))
        for t in terms
    ]


def has_changed(results, previous_rates):
    """True when a rate that the previous run read now reads differently, by
    the same rule as the email's "was X%" badges. A source missing last time
    (it failed), or a term only one of the two runs lists, is not a change:
    otherwise a source that fails one run and works the next would send an
    email with nothing new in it."""
    if previous_rates is None:
        return True
    for name, r in results.get("central_banks", {}).items():
        prev = prev_entry(previous_rates, name)
        if r["policy"].get("ok") and rate_changed(prev.get("policy"), r["policy"]["rate"]):
            return True
        if r["deposit"].get("ok") and rate_changed(prev.get("deposit"), r["deposit"]["rate"]):
            return True
    for name, r in results.get("commercial_banks", {}).items():
        prev_terms = prev_commercial_terms(previous_rates, name)
        if not (r.get("ok") and prev_terms):
            continue
        if any(term_row_changed(t, p) for t, p in pair_with_previous(r["terms"], prev_terms)):
            return True
    for name, r in results.get("special_products", {}).items():
        if r.get("ok") and rate_changed(prev_special_rate(previous_rates, name), r["rate"]):
            return True
    return False


# --- Formatting ----------------------------------------------------------------


def _try_fetch(fetcher, name, label):
    try:
        data = fetcher()
        return {"ok": True, **data}
    except Exception as e:
        print(f"{name} {label} source failed ({e}), continuing without it.")
        traceback.print_exc()
        return {"ok": False, "error": str(e)}


def _has_rate(value):
    return bool(re.search(r"\d", value or ""))


def drop_empty_terms(terms):
    """Drops term rows with no rate in either channel. 24hmoney.vn's
    per-bank table lists a "9 Tháng" row with "-" in both columns for
    HDBank, TPBank, MB Bank and VPBank, which showed up in the email as
    an empty row for every one of them."""
    return [t for t in terms if _has_rate(t.get("counter")) or _has_rate(t.get("online"))]


TE_ROUTED_POLICY_BANKS = {"Bank of Japan", "People's Bank of China", "State Bank of Vietnam"}


def collect_rates():
    te_cache = _load_te_cache()

    central_banks = {}
    for name, fetcher in FETCHERS:
        if name in TE_ROUTED_POLICY_BANKS:
            policy = cached_te_fetch(te_cache, f"{name}:policy", fetcher, name, "policy rate")
        else:
            policy = _try_fetch(fetcher, name, "policy rate")
        slug = DEPOSIT_SLUGS.get(name)
        if name == "US Federal Reserve":
            deposit = _try_fetch(fetch_us_deposit_rate, name, "deposit rate")
        elif slug:
            deposit = cached_te_fetch(
                te_cache, f"{name}:deposit",
                lambda slug=slug: fetch_te_deposit_rate(slug), name, "deposit rate",
            )
        else:
            deposit = {"ok": False, "error": "no deposit source configured"}
        central_banks[name] = {"policy": policy, "deposit": deposit}

    _save_te_cache(te_cache)

    commercial_banks = {}
    for name, fetcher in COMMERCIAL_BANK_FETCHERS:
        result = _try_fetch(
            lambda name=name, fetcher=fetcher: fetch_with_24hmoney_fallback(name, fetcher),
            name, "deposit rate",
        )
        if result.get("ok"):
            result["terms"] = drop_empty_terms(result.get("terms", []))
        commercial_banks[name] = result

    special_products = {}
    for name, fetcher in SPECIAL_PRODUCT_FETCHERS:
        special_products[name] = _try_fetch(fetcher, name, "special product rate")

    return {"central_banks": central_banks, "commercial_banks": commercial_banks, "special_products": special_products}


def is_stale_annual(as_of):
    """True when as_of is a bare year (e.g. "2023") more than a year old.
    Some countries' deposit rate (Vietnam included) only gets a World-Bank
    annual update rather than a monthly one, so a scrape can return a real,
    correctly-parsed figure that's nonetheless a couple of years old - this
    flags that so it isn't mistaken for a current number.
    """
    match = re.fullmatch(r"\d{4}", (as_of or "").strip())
    if not match:
        return False
    return int(match.group()) < now_vn().year - 1


def format_email_body(results, previous_rates, chart=None):
    central_banks = results.get("central_banks", {})
    commercial_banks = results.get("commercial_banks", {})
    special_products = results.get("special_products", {})

    lines = [f"Central bank interest rates - {now_vn().strftime('%Y-%m-%d %H:%M')}\n"]
    lines.append(f"{'Central bank':<24} | {'Policy rate':<28} | {'Deposit rate'}")
    lines.append("-" * 95)

    def cell(d, prev_val):
        if d.get("ok"):
            s = f"{d['rate']} ({d['as_of']})"
            if is_stale_annual(d["as_of"]):
                s += " [annual figure, may be outdated]"
            if rate_changed(prev_val, d["rate"]):
                s += f" [was {prev_val}]"
            return s
        return f"unavailable ({d.get('error', 'unknown error')})"

    for name, _url in SOURCES:
        r = central_banks.get(name, {"policy": {}, "deposit": {}})
        prev = prev_entry(previous_rates, name)
        policy_cell = cell(r.get("policy", {}), prev.get("policy"))
        deposit_cell = cell(r.get("deposit", {}), prev.get("deposit"))
        lines.append(f"{name:<24} | {policy_cell:<28} | {deposit_cell}")

    lines.append("")
    lines.append("Note: policy rate = what the central bank charges commercial banks.")
    lines.append("Deposit rate = average rate commercial banks pay savers - usually higher.")
    lines.append("Deposit rate is a national average (sometimes only updated annually), not")
    lines.append("any specific bank's current advertised rate, which may run higher or lower.")

    lines.append("")
    lines.append("Vietnam commercial banks - all terms, at-counter vs online (%/year)")
    lines.append("=" * 95)
    shortened = banks_to_shorten(commercial_banks)
    for name, _url in COMMERCIAL_BANK_SOURCES:
        r = commercial_banks.get(name, {})
        lines.append("")
        if not r.get("ok"):
            lines.append(f"{name} - unavailable ({r.get('error', 'unknown error')})")
            continue
        shown, hidden = terms_to_show(r["terms"], prev_commercial_terms(previous_rates, name), name in shortened)
        lines.append(f"{name} (as of {r['as_of']})")
        lines.append(f"  {'Term':<14} | {'At counter':<20} | {'Online'}")
        for t, prev_t in shown:
            counter_s = t["counter"]
            online_s = t["online"]
            if prev_t:
                if rate_changed(prev_t.get("counter"), t["counter"]):
                    counter_s += f" [was {prev_t['counter']}]"
                if rate_changed(prev_t.get("online"), t["online"]):
                    online_s += f" [was {prev_t['online']}]"
            lines.append(f"  {t['term']:<14} | {counter_s:<20} | {online_s}")
        if hidden:
            lines.append(f"  (key terms only - {hidden} more rows on the bank's site)")

    lines.append("")
    lines.append("Special products (not regular savings - see note)")
    lines.append("=" * 95)
    lines.append("Note: certificates of deposit are a different product from regular savings -")
    lines.append("bond-like, fixed term, no early withdrawal, sold in limited issuances. Both")
    lines.append("this and a bank's regular savings rate above can be accurate at once.")
    for name, _url in SPECIAL_PRODUCT_SOURCES:
        r = special_products.get(name, {})
        prev_val = prev_special_rate(previous_rates, name)
        lines.append(f"{name:<40} | {cell(r, prev_val)}")

    if chart:
        lines += ["", f"Changes over the last {CHART_DAYS} days:"] + chart["text"]

    lines.append("")
    lines.append("Policy rate sources:")
    for name, url in SOURCES:
        lines.append(f"  {name}: {url}")
    lines.append("")
    lines.append("Deposit rate sources:")
    for name, url in DEPOSIT_SOURCES:
        lines.append(f"  {name}: {url}")
    lines.append("")
    lines.append("Commercial bank sources:")
    for name, url in COMMERCIAL_BANK_SOURCES:
        lines.append(f"  {name}: {url}")
    lines.append("")
    lines.append("Special product sources:")
    for name, url in SPECIAL_PRODUCT_SOURCES:
        lines.append(f"  {name}: {url}")

    return "\n".join(lines)


FONT_STACK = "-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica Neue,Arial,sans-serif"


def format_email_html(results, previous_rates, chart=None):
    """Email-client-safe HTML version of the summary. Gmail (and most other
    webmail clients) strip <style> blocks and CSS classes, so every style
    here is applied inline on the element itself, and layout uses nested
    <table>s rather than divs/flexbox - the standard approach for HTML email.

    Design system based on actual screenshots of Rework.com's app (a Sales
    CRM view): mostly white/neutral, with color used sparingly as accents
    rather than large solid-color bands - a colored left border and small
    tinted icon chip per section, dark titles (not colored), and color
    reserved for the data itself (bold, large rate figures - matching how
    their "$130,000" deal value is bold and green while everything around
    it stays neutral).
    """
    esc = html.escape
    today = now_vn().strftime("%A, %B %d %Y - %H:%M")

    # --- Palette (named, not incidental) ---
    # Same colours as the other bots' emails and the dashboard: neutral surfaces,
    # one blue accent, colour kept for the data and the status badges.
    INK = "#1D2129"
    SLATE = "#596170"
    MUTED = "#6E7581"
    CANVAS = "#F4F5F7"
    WHITE = "#FFFFFF"
    BORDER = "#E2E4E8"
    HEAD_BG = "#F7F8FA"
    INDIGO, INDIGO_TINT = "#3B5BDB", "#EDF0FC"
    EMERALD, EMERALD_TINT = "#1A7F4B", "#E5F3EB"
    AMBER, AMBER_TINT = "#9A5B06", "#FCF2DF"
    CHANGED_BG, CHANGED_FG = "#FCF2DF", "#9A5B06"
    ERROR_BG, ERROR_FG = "#FBE9E7", "#C6362B"
    STALE_BG, STALE_FG = "#F1F2F4", "#596170"

    def badge(text, bg, fg):
        return (
            f'<span style="display:inline-block;margin-top:6px;font-size:11.5px;'
            f'color:{fg};background:{bg};padding:2px 9px;border-radius:999px;'
            f'font-weight:600;font-family:{FONT_STACK};">{text}</span>'
        )

    def initials(name):
        stopwords = {"of", "the", "and", "bank"}
        words = [w for w in re.split(r"[\s&]+", name) if w and w[0].isalpha() and w.lower() not in stopwords]
        if not words:
            words = [w for w in re.split(r"[\s&]+", name) if w and w[0].isalpha()]
        if not words:
            return "?"
        if len(words) == 1:
            return words[0][:2].upper()
        return (words[0][0] + words[1][0]).upper()

    def avatar_circle(text, bg, fg):
        return (
            f'<span style="display:inline-block;width:24px;height:24px;border-radius:50%;'
            f'background:{bg};color:{fg};font-size:10px;font-weight:700;text-align:center;'
            f'line-height:24px;vertical-align:middle;margin-right:8px;font-family:{FONT_STACK};">{text}</span>'
        )

    def name_with_avatar(name, bg, fg):
        # Plain name: the coloured initials circles were dropped with the rest of the decoration.
        return f'<span style="vertical-align:middle;">{esc(name)}</span>'

    def section_header(icon, title, subtitle, accent, tint):
        return f"""
        <tr>
          <td style="padding:14px 16px;border-bottom:1px solid {BORDER};">
            <div style="font-family:{FONT_STACK};font-size:15px;font-weight:600;color:{INK};">{title}</div>
            <div style="font-family:{FONT_STACK};font-size:12px;color:{SLATE};margin-top:2px;">{subtitle}</div>
          </td>
        </tr>"""

    def col_header(label, accent_text):
        return (
            f'<td style="padding:7px 16px;font-family:{FONT_STACK};font-size:12px;'
            f'font-weight:600;color:{SLATE};background:{HEAD_BG};'
            f'border-bottom:1px solid {BORDER};">{label}</td>'
        )

    def rate_cell(d, prev_val, border, accent):
        if d.get("ok"):
            change_badge = ""
            if rate_changed(prev_val, d["rate"]):
                change_badge = "<br>" + badge(f"changed &middot; was {esc(prev_val)}", CHANGED_BG, CHANGED_FG)
            stale_badge = ""
            if is_stale_annual(d["as_of"]):
                stale_badge = "<br>" + badge("annual figure &middot; may be outdated", STALE_BG, STALE_FG)
            return f"""
              <td style="padding:12px 16px;{border}vertical-align:top;font-family:{FONT_STACK};">
                <span style="font-weight:600;font-size:20px;color:{INK};">{esc(d['rate'])}</span>
                <div style="font-size:12px;color:{SLATE};margin-top:3px;">{esc(d.get('as_of',''))}</div>
                {stale_badge}{change_badge}
              </td>"""
        err = esc(d.get("error", "unknown error"))
        return f"""
              <td style="padding:12px 16px;{border}vertical-align:top;font-family:{FONT_STACK};">
                <span style="font-size:13px;color:{MUTED};font-style:italic;">Unavailable</span><br>
                {badge(err, ERROR_BG, ERROR_FG)}
              </td>"""

    central_banks = results.get("central_banks", {})
    commercial_banks = results.get("commercial_banks", {})
    special_products = results.get("special_products", {})

    rows_html = []
    for i, (name, _url) in enumerate(SOURCES):
        r = central_banks.get(name, {"policy": {}, "deposit": {}})
        prev = prev_entry(previous_rates, name)
        border = "" if i == len(SOURCES) - 1 else f"border-bottom:1px solid {BORDER};"
        row = f"""
            <tr>
              <td style="padding:12px 16px;{border}vertical-align:top;font-family:{FONT_STACK};
                         font-size:14px;font-weight:600;color:{INK};width:30%;">{name_with_avatar(name, INDIGO_TINT, INDIGO)}</td>
              {rate_cell(r.get('policy', {}), prev.get('policy'), border, INDIGO)}
              {rate_cell(r.get('deposit', {}), prev.get('deposit'), border, INDIGO)}
            </tr>"""
        rows_html.append(row)

    shortened = banks_to_shorten(commercial_banks)
    commercial_table_style = f"font-family:{FONT_STACK};"
    col_label_style = (
        f"padding:6px 16px;background:{HEAD_BG};font-size:12px;"
        f"font-weight:600;color:{SLATE};border-bottom:1px solid {BORDER};"
    )

    def bank_block_html(name, r, is_last_bank):
        if not r.get("ok"):
            err = esc(r.get("error", "unknown error"))
            border = "" if is_last_bank else f"border-bottom:1px solid {BORDER};"
            return f"""
            <tr>
              <td colspan="3" style="padding:12px 16px;{border}font-family:{FONT_STACK};">
                <div style="font-size:14px;font-weight:600;color:{INK};margin-bottom:4px;">{name_with_avatar(name, EMERALD_TINT, EMERALD)}</div>
                <span style="font-size:13px;color:{MUTED};font-style:italic;">Unavailable</span><br>
                {badge(err, ERROR_BG, ERROR_FG)}
              </td>
            </tr>"""

        shown, hidden = terms_to_show(r["terms"], prev_commercial_terms(previous_rates, name), name in shortened)
        rows = [f"""
            <tr>
              <td colspan="3" style="padding:14px 16px 6px;font-family:{FONT_STACK};">
                <div style="font-size:14px;font-weight:600;color:{INK};">{name_with_avatar(name, WHITE, EMERALD)}</div>
                <div style="font-size:12px;color:{SLATE};">as of {esc(r['as_of'])}</div>
              </td>
            </tr>
            <tr>
              <td style="{col_label_style}">Term</td>
              <td style="{col_label_style}">At counter</td>
              <td style="{col_label_style}">Online</td>
            </tr>"""]

        # Term rows are the bulk of the email, so they're kept compact: no
        # indentation, and the font comes from the enclosing table (see
        # commercial_table_style) rather than being repeated on every cell.
        for i, (t, prev_t) in enumerate(shown):
            last_row = is_last_bank and not hidden and i == len(shown) - 1
            border = "" if last_row else f"border-bottom:1px solid {BORDER};"
            counter_badge = ""
            online_badge = ""
            if prev_t and rate_changed(prev_t.get("counter"), t["counter"]):
                counter_badge = "<br>" + badge(f"was {esc(prev_t['counter'])}", CHANGED_BG, CHANGED_FG)
            if prev_t and rate_changed(prev_t.get("online"), t["online"]):
                online_badge = "<br>" + badge(f"was {esc(prev_t['online'])}", CHANGED_BG, CHANGED_FG)
            rows.append(
                f'\n<tr><td style="padding:7px 16px;{border}font-size:13px;color:{SLATE};">{esc(t["term"])}</td>'
                f'<td style="padding:7px 16px;{border}font-size:14px;font-weight:600;color:{INK};">{esc(t["counter"])}{counter_badge}</td>'
                f'<td style="padding:7px 16px;{border}font-size:14px;font-weight:600;color:{EMERALD};">{esc(t["online"])}{online_badge}</td></tr>'
            )
        if hidden:
            border = "" if is_last_bank else f"border-bottom:1px solid {BORDER};"
            rows.append(
                f'\n<tr><td colspan="3" style="padding:7px 16px;{border}font-size:12px;color:{SLATE};font-style:italic;">'
                f"Key terms only &middot; {hidden} more rows on the bank's site</td></tr>"
            )
        return "".join(rows)

    commercial_rows_html = [
        bank_block_html(name, commercial_banks.get(name, {}), i == len(COMMERCIAL_BANK_SOURCES) - 1)
        for i, (name, _url) in enumerate(COMMERCIAL_BANK_SOURCES)
    ]

    chart_table = f"""
      <table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0"
             style="max-width:640px;width:100%;background:{WHITE};border-radius:8px;
                    overflow:hidden;border:1px solid {BORDER};margin-top:16px;">
        {section_header("", "Rate Changes", f"Last {CHART_DAYS} days", INDIGO, INDIGO_TINT)}
        <tr><td style="padding:16px;font-family:{FONT_STACK};">{chart["html"]}</td></tr>
      </table>""" if chart else ""

    special_rows_html = []
    for i, (name, _url) in enumerate(SPECIAL_PRODUCT_SOURCES):
        r = special_products.get(name, {})
        prev_val = prev_special_rate(previous_rates, name)
        border = "" if i == len(SPECIAL_PRODUCT_SOURCES) - 1 else f"border-bottom:1px solid {BORDER};"
        special_rows_html.append(f"""
            <tr>
              <td style="padding:12px 16px;{border}vertical-align:top;font-family:{FONT_STACK};
                         font-size:14px;font-weight:600;color:{INK};width:40%;">{name_with_avatar(name, AMBER_TINT, AMBER)}</td>
              {rate_cell(r, prev_val, border, AMBER)}
            </tr>""")

    def sources_block(title, source_list, accent):
        rows = "".join(
            f'<tr><td style="padding:3px 0;font-size:12px;color:{INK};font-family:{FONT_STACK};'
            f'white-space:nowrap;padding-right:12px;">{esc(name)}</td>'
            f'<td style="padding:3px 0;font-size:12px;font-family:{FONT_STACK};">'
            f'<a href="{esc(url)}" style="color:{accent};text-decoration:none;">{esc(url)}</a></td></tr>'
            for name, url in source_list
        )
        return f"""
            <div style="font-family:{FONT_STACK};font-size:12px;font-weight:600;
                        color:{SLATE};margin-bottom:6px;">{title}</div>
            <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:16px;">
              {rows}
            </table>"""

    return f"""\
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="background:{CANVAS};padding:24px 0;">
  <tr>
    <td align="center">
      <table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0"
             style="max-width:640px;width:100%;background:{WHITE};border-radius:8px;
                    overflow:hidden;border:1px solid {BORDER};">
        {section_header("", "Central Bank Interest Rates", esc(today) + " (Vietnam time)", INDIGO, INDIGO_TINT)}
        <tr>
          <td>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                {col_header("Central bank", SLATE)}
                {col_header("Policy rate", INDIGO)}
                {col_header("Deposit rate", INDIGO)}
              </tr>
              {"".join(rows_html)}
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:4px 24px 0;">
            <div style="font-family:{FONT_STACK};font-size:12px;color:{SLATE};line-height:1.5;
                        background:{HEAD_BG};border:1px solid {BORDER};border-radius:6px;padding:10px 12px;margin-top:16px;">
              <strong style="color:{INK};">Policy rate</strong> = what the central bank charges
              commercial banks. <strong style="color:{INK};">Deposit rate</strong> = the average
              rate commercial banks pay savers - usually higher, and set independently by each bank.
              It's a national average (sometimes only updated annually, flagged below when so), not
              any one bank's current advertised rate, which may run higher or lower.
            </div>
          </td>
        </tr>
        <tr>
          <td style="padding:16px 24px 22px;">
            {sources_block("Policy rate sources", SOURCES, INDIGO)}
            {sources_block("Deposit rate sources", DEPOSIT_SOURCES, INDIGO)}
          </td>
        </tr>
      </table>

      {chart_table}

      <table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0"
             style="max-width:640px;width:100%;background:{WHITE};border-radius:8px;
                    overflow:hidden;border:1px solid {BORDER};margin-top:16px;">
        {section_header("", "Vietnam Commercial Banks", "All terms &middot; at counter vs online (%/year)", EMERALD, EMERALD_TINT)}
        <tr>
          <td>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="{commercial_table_style}">
              {"".join(commercial_rows_html)}
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:16px 24px 22px;">
            {sources_block("Sources", COMMERCIAL_BANK_SOURCES, EMERALD)}
          </td>
        </tr>
      </table>

      <table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0"
             style="max-width:640px;width:100%;background:{WHITE};border-radius:8px;
                    overflow:hidden;border:1px solid {BORDER};margin-top:16px;">
        {section_header("", "Special Products", "Not regular savings &middot; see note", AMBER, AMBER_TINT)}
        <tr>
          <td style="padding:16px 20px 4px;">
            <div style="font-family:{FONT_STACK};font-size:12px;color:{SLATE};line-height:1.5;
                        background:{HEAD_BG};border:1px solid {BORDER};border-radius:6px;padding:10px 12px;">
              Certificates of deposit are a different product from regular savings -
              bond-like, fixed term, no early withdrawal, sold in limited issuances.
              Both this and a bank's regular savings rate above can be accurate at once.
            </div>
          </td>
        </tr>
        <tr>
          <td>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
              {"".join(special_rows_html)}
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:16px 24px 22px;">
            {sources_block("Sources", SPECIAL_PRODUCT_SOURCES, AMBER)}
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>"""


# --- Email ------------------------------------------------------------------


def send_email(text_body, html_body, chart_png=None):
    subject = f"Interest Rate Summary - {now_vn().strftime('%Y-%m-%d %H:%M')}"
    # Plain text first, HTML second (botkit does this) - email clients render
    # the last part that they support, so HTML wins in modern clients while
    # plain text still works as a fallback everywhere else.
    msg = botkit.build_email(subject, GMAIL_ADDRESS, INTEREST_RATE_RECIPIENT, text_body, html_body,
                             inline_images=[("ratechart", chart_png, "chart.png")] if chart_png else ())
    botkit.send_email(msg, GMAIL_ADDRESS, GMAIL_APP_PASSWORD, [INTEREST_RATE_RECIPIENT])


# --- Commands -----------------------------------------------------------------


def report_status(level, message):
    """
    Leave a note for the emailer dashboard: a GitHub Actions annotation
    titled "bot-status". Use "error" when no rate came back and no email
    was sent, "warning" when some sources failed.
    """
    text = " ".join(str(message).split()).replace("%", "%25")
    print(f"::{level} title=bot-status::{text}", flush=True)


def rate_status(results):
    """(rates fetched, names of sources that failed). Central-bank deposit
    rates are left out of the failures: several have no source at all."""
    ok = 0
    failed = []
    for name, r in results.get("central_banks", {}).items():
        ok += bool(r.get("policy", {}).get("ok")) + bool(r.get("deposit", {}).get("ok"))
        if not r.get("policy", {}).get("ok"):
            failed.append(name)
    for group in ("commercial_banks", "special_products"):
        for name, r in results.get(group, {}).items():
            if r.get("ok"):
                ok += 1
            else:
                failed.append(name)
    return ok, failed


def cmd_generate():
    # A chart left by an earlier run must not go out with this run's email.
    if os.path.exists(CHART_FILE):
        os.remove(CHART_FILE)

    results = collect_rates()
    ok_count, failed = rate_status(results)
    if ok_count == 0:
        print("No rate fetched from any source - not sending an empty email.")
        report_status("error", "Không lấy được lãi suất nào, không gửi email.")
        open(EMAIL_BODY_FILE, "w").close()
        open(EMAIL_HTML_FILE, "w").close()
        return
    if failed:
        report_status("warning", f"{len(failed)} nguồn lãi suất lỗi: {', '.join(failed)}.")
    previous_rates = load_previous_rates()
    history = update_rate_history(results)
    save_page_chart(history)

    if SEND_ONLY_ON_CHANGE and not has_changed(results, previous_rates):
        print("No rate changes since last run, skipping email.")
        open(EMAIL_BODY_FILE, "w").close()
        open(EMAIL_HTML_FILE, "w").close()
        save_rates(results, previous_rates)
        return

    chart = history_chart(history)
    if chart["png"]:
        with open(CHART_FILE, "wb") as f:
            f.write(chart["png"])
    text_body = format_email_body(results, previous_rates, chart)
    html_body = format_email_html(results, previous_rates, chart)

    with open(EMAIL_BODY_FILE, "w") as f:
        f.write(text_body)
    with open(EMAIL_HTML_FILE, "w") as f:
        f.write(html_body)

    print(text_body)
    save_rates(results, previous_rates)


def cmd_send():
    if not (os.path.exists(EMAIL_BODY_FILE) and os.path.exists(EMAIL_HTML_FILE)):
        print("No email body found, run 'generate' first.")
        return

    with open(EMAIL_BODY_FILE) as f:
        text_body = f.read()
    with open(EMAIL_HTML_FILE) as f:
        html_body = f.read()

    if not text_body.strip():
        print("Email body empty, nothing to send.")
        return

    if not (GMAIL_ADDRESS and GMAIL_APP_PASSWORD and INTEREST_RATE_RECIPIENT):
        print("GMAIL_ADDRESS / GMAIL_APP_PASSWORD / INTEREST_RATE_RECIPIENT not set, skipping send.")
        return

    chart_png = None
    if "cid:ratechart" in html_body and os.path.exists(CHART_FILE):
        with open(CHART_FILE, "rb") as f:
            chart_png = f.read()

    send_email(text_body, html_body, chart_png)
    print("Email sent.")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "generate"
    if command == "generate":
        cmd_generate()
    elif command == "send":
        cmd_send()
    else:
        print(f"Unknown command: {command}. Use 'generate' or 'send'.")
