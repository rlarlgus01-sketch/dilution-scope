#!/usr/bin/env python3
"""
DilutionScope — SEC EDGAR dilution-filing collector & verifier
==============================================================

Collects recent U.S. small-cap dilution-related filings straight from the
SEC's public EDGAR endpoints, extracts ONLY figures that are literally stated
in the filing text (with the exact sentence as evidence), checks every figure
back against the source text, and writes `data/filings.json` for the static web
tool (`index.html`).

Forms covered
-------------
  424B5  prospectus supplement (public / direct / ATM offerings)
  S-3    shelf registration statement
  424B3  resale prospectus / prospectus supplement
  Form 144  notice of proposed sale by an insider (structured XML)
  8-K    current report with financing items (securities purchase agreements,
         convertible notes, at-the-market agreements)

Design rules
------------
* No number is ever invented. A field is filled only when an explicit pattern
  matches the filing text; otherwise it stays `null` ("Not stated in filing").
* Every filled field carries an `evidence` quote copied from the filing; the
  script asserts the quote exists in the normalized source text.
* Derived metrics (post-offering shares, dilution %, implied shares for ATM)
  are computed only from two stated inputs and are flagged `derived: true`.
* Large accelerated filers and ETFs are excluded (small-cap focus).

Usage
-----
  python3 scripts/fetch_edgar.py                 # collect last 7 calendar days
  python3 scripts/fetch_edgar.py --days 10 --out data/filings.json
  python3 scripts/fetch_edgar.py --check data/filings.json   # self-check only

The script needs only the Python standard library. It sends a descriptive
User-Agent (app name + public contact address, as the SEC fair-access policy
requires; override with the SEC_USER_AGENT env var) and stays well under the
SEC's 10 requests/second fair-access limit.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "filings.json"
DEFAULT_CACHE = ROOT / ".cache" / "edgar"

_DEFAULT_UA = (
    "DilutionScope/1.0 (https://rlarlgus01-sketch.github.io/dilution-scope/; rlarlgus01-sketch@users.noreply.github.com)"
)
_RAW_UA = os.environ.get("SEC_USER_AGENT") or _DEFAULT_UA


def _sanitize_ua(value: str) -> str:
    """Header values must be single-line latin-1 text (no CR/LF, no Hangul)."""
    collapsed = re.sub(r"\s+", " ", value).strip()
    return "".join(ch for ch in collapsed if ord(ch) <= 255).strip()


UA = _sanitize_ua(_RAW_UA) or _DEFAULT_UA

FORMS = ["424B5", "S-3", "424B3", "144", "8-K"]
DEFAULT_QUOTAS = {"424B5": 7, "S-3": 3, "424B3": 3, "144": 3, "8-K": 4}
MAX_TOTAL = 20

# Editorial picks for the launch dataset (SEC accession numbers, Dec 21-28 2026).
# The daily run always prefers a pinned filing when it is inside the window and
# passes verification; every remaining slot is filled automatically by score.
PINNED = [
    "0001493152-26-058350",  # RIME 424B5 ATM
    "0001213900-26-132000",  # SUNE 424B5 public offering + pre-funded warrants
    "0001493152-26-058006",  # BOF 424B5 underwritten offering
    "0001437749-26-040622",  # CLNN 424B5 underwritten + concurrent offering
    "0001493152-26-058360",  # MEDS 424B5 registered direct
    "0001213900-26-133125",  # GDHG 424B5 offering + warrants
    "0001493152-26-057894",  # FUSE 424B5 ATM
    "0001437749-26-040445",  # BEEM S-3 shelf
    "0001104659-26-140615",  # PMN S-3 shelf
    "0001104659-26-140144",  # PVLA S-3 shelf
    "0001411690-26-000072",  # BNGO 424B3 resale
    "0001493152-26-057680",  # SQFT 424B3 warrant exercise
    "0001193125-26-508812",  # LCTX 424B3 resale
    "0001950047-26-012672",  # ACRS Form 144
    "0001861456-26-000001",  # PESI Form 144
    "0001959173-26-008996",  # CBLL Form 144
    "0001493152-26-057586",  # SINT 8-K private placement
    "0001213900-26-132470",  # LHAI 8-K securities purchase agreement
    "0001493152-26-058007",  # MTNB 8-K PIPE
    "0001213900-26-133099",  # TEGO 8-K private placement
]

FORM_NAMES = {
    "424B5": "Prospectus supplement (offering)",
    "S-3": "Shelf registration statement",
    "424B3": "Resale prospectus / supplement",
    "144": "Notice of proposed sale (insider)",
    "8-K": "Current report (financing)",
}

# --------------------------------------------------------------------------- #
# HTTP + cache
# --------------------------------------------------------------------------- #

_last_request = 0.0


def _throttle(min_gap: float = 0.22) -> None:
    global _last_request
    wait = min_gap - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.time()


def http_get(url: str, cache_path: Path | None = None, retries: int = 3, timeout: int = 60) -> bytes:
    """GET a URL with light throttling, gzip handling, disk cache and retries."""
    if cache_path is not None and cache_path.exists() and cache_path.stat().st_size > 0:
        return cache_path.read_bytes()
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        _throttle()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_bytes(data)
            return data
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (403, 404):
                raise
            time.sleep(2 + attempt * 3)
        except Exception as e:  # network hiccup
            last_err = e
            time.sleep(2 + attempt * 3)
    raise RuntimeError(f"GET failed: {url}: {last_err}")


def cache_file(cache_dir: Path, *parts: str) -> Path:
    return cache_dir.joinpath(*parts)


# --------------------------------------------------------------------------- #
# Daily index + EDGAR full-text search
# --------------------------------------------------------------------------- #


def fetch_daily_index(d: date, cache_dir: Path) -> str | None:
    q = (d.month - 1) // 3 + 1
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{d.year}/QTR{q}/form.{d:%Y%m%d}.idx"
    cp = cache_file(cache_dir, "index", f"form.{d:%Y%m%d}.idx")
    try:
        return http_get(url, cp).decode("latin-1", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 403:
            # SEC blocks requests whose User-Agent is not a declared tool with a
            # real contact address (HTTP 403 "Undeclared Automated Tool").
            # Never treat that as "no index for this day".
            body = ""
            try:
                raw = e.read()
                if (e.headers or {}).get("Content-Encoding") == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except Exception:  # noqa: BLE001
                        pass
                body = raw.decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            m = re.search(r"<title>([^<]+)", body)
            if "Undeclared Automated Tool" not in body:
                # SEC's CDN answers 403 (S3 AccessDenied) for an index that has
                # not been published yet (e.g. today's file before ~22:00 ET).
                return None
            reason = m.group(1).strip() if m else body[:200].strip() or e.reason
            raise RuntimeError(
                f"SEC EDGAR returned HTTP 403 for {url}: {reason}. "
                f"Current SEC_USER_AGENT={UA!r}. SEC requires an app name plus a real, "
                "non-GitHub contact email, e.g. 'DilutionScope/1.0 (name@example.com)' "
                "— github.io URLs and users.noreply.github.com addresses are rejected."
            ) from e
        raise


IDX_ROW = re.compile(r"^(.{12})\s+(.+?)\s+(\d+)\s+(\d{8})\s+(edgar/data/\S+)\s*$")


def parse_daily_index(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        m = IDX_ROW.match(line)
        if not m:
            continue
        rows.append(
            {
                "form": m.group(1).strip(),
                "company": m.group(2).strip(),
                "cik": int(m.group(3)),
                "date": m.group(4),
                "path": m.group(5).strip(),
                "accession": m.group(5).strip().split("/")[-1].replace(".txt", ""),
            }
        )
    return rows


def efts_search(query: str, form: str, start: date, end: date, cache_dir: Path, max_hits: int = 100) -> list[dict]:
    """EDGAR full-text search (official efts endpoint)."""
    hits: list[dict] = []
    frm = 0
    while frm < max_hits:
        params = {
            "q": query,
            "forms": form,
            "dateRange": "custom",
            "startdt": start.isoformat(),
            "enddt": end.isoformat(),
            "from": frm,
        }
        url = "https://efts.sec.gov/LATEST/search-index?" + urllib.parse.urlencode(params)
        cp = cache_file(cache_dir, "efts", f"{form}_{re.sub(r'[^a-z0-9]+', '_', query.lower())}_{start}_{end}_{frm}.json")
        data = json.loads(http_get(url, cp))
        page = data.get("hits", {}).get("hits", [])
        if not page:
            break
        for h in page:
            s = h["_source"]
            dn = (s.get("display_names") or [""])[0]
            cik_m = re.search(r"CIK (\d+)\)", dn)
            cik = int(s["ciks"][0]) if s.get("ciks") else (int(cik_m.group(1)) if cik_m else None)
            hits.append(
                {
                    "form": s.get("form") or form,
                    "company": re.sub(r"\s+\(.*$", "", dn).strip(),
                    "cik": cik,
                    "date": (s.get("file_date") or "").replace("-", ""),
                    "accession": s["adsh"],
                    "primary_hint": h["_id"].split(":")[-1] if ":" in h.get("_id", "") else None,
                }
            )
        frm += len(page)
        total = data.get("hits", {}).get("total", {}).get("value", 0)
        if frm >= total:
            break
    return hits


# --------------------------------------------------------------------------- #
# Company metadata (tickers / filer category)
# --------------------------------------------------------------------------- #


def get_company(cik: int, cache_dir: Path) -> dict:
    cp = cache_file(cache_dir, "company", f"CIK{cik:010d}.json")
    try:
        d = json.loads(http_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", cp))
    except Exception:
        return {"cik": cik, "name": None, "tickers": [], "category": "", "exchanges": []}
    return {
        "cik": cik,
        "name": d.get("name"),
        "tickers": d.get("tickers") or [],
        "exchanges": d.get("exchanges") or [],
        "category": (d.get("category") or "").replace("<br>", "; "),
        "sic": d.get("sicDescription"),
    }


def is_small_cap(company: dict) -> bool:
    cat = (company.get("category") or "").lower()
    if "large accelerated filer" in cat:
        return False
    if not company.get("tickers"):
        return False
    nm = (company.get("name") or "").lower()
    if "etf" in nm or "trust" in nm.split()[-1:]:
        return False
    return True


# --------------------------------------------------------------------------- #
# Filing documents
# --------------------------------------------------------------------------- #


class _TextExtractor(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in ("p", "div", "tr", "br", "li", "h1", "h2", "h3", "h4", "table", "td", "th"):
            self.out.append("\n")
        if tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        if tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4"):
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)

    def text(self) -> str:
        t = "".join(self.out)
        t = __import__("html").unescape(t).replace("\xa0", " ")
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n\s*\n+", "\n", t)
        return t


def html_to_text(htm: str) -> str:
    p = _TextExtractor()
    p.feed(htm)
    return p.text()


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def fetch_filing_docs(cik: int, accession: str, form: str, cache_dir: Path) -> dict:
    """Return dict with primary document URL, text, index URL."""
    accn = accession.replace("-", "")
    idx_path = cache_file(cache_dir, "filing_index", f"{accession}.json")
    idx = json.loads(http_get(f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/index.json", idx_path))
    items = idx["directory"]["item"]
    htm = [
        i
        for i in items
        if i["name"].lower().endswith((".htm", ".html")) and "index" not in i["name"].lower()
    ]
    if not htm:
        raise ValueError("no html document in filing")
    if form == "8-K":
        main = [i for i in htm if re.search(r"8-?k", i["name"], re.I) and not i["name"].lower().startswith("ex")]
        main.sort(key=lambda i: int(i.get("size") or 0), reverse=True)
        if main:
            htm = main + [i for i in htm if i is not main[0]]
    else:
        htm.sort(key=lambda i: int(i.get("size") or 0), reverse=True)
    primary = htm[0]["name"]
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn}"
    doc_url = f"{base}/{primary}"
    raw = http_get(doc_url, cache_file(cache_dir, "docs", f"{accession}__{primary}"))
    text = norm(html_to_text(raw.decode("utf-8", errors="ignore")))
    return {
        "primary_doc": primary,
        "url": doc_url,
        "index_url": f"{base}/{accession}-index.htm",
        "text": text,
    }


def fetch_form144(cik: int, accession: str, path: str, cache_dir: Path) -> dict:
    """Fetch the Form 144 submission text and parse its ownership XML."""
    accn = accession.replace("-", "")
    url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/{accn}.txt"
    if path:
        url = "https://www.sec.gov/Archives/" + path
    raw = http_get(url, cache_file(cache_dir, "docs", f"{accession}.txt")).decode("utf-8", errors="replace")
    fm = re.search(r"<TYPE>144(?:/A)?\s*.*?<FILENAME>([^\s<]+)", raw, re.S)
    xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/{fm.group(1)}" if fm else url
    i = raw.find("<edgarSubmission")
    j = raw.find("</edgarSubmission>")
    if i < 0 or j < 0:
        raise ValueError("no ownership XML")
    root = ET.fromstring(raw[i : j + len("</edgarSubmission>")])
    ns = {"e": "http://www.sec.gov/edgar/ownership"}

    def t(el, p):
        x = el.find(p, ns) if el is not None else None
        return x.text.strip() if x is not None and x.text else None

    fd = root.find("e:formData", ns)
    ii = fd.find("e:issuerInfo", ns)
    si = fd.find("e:securitiesInformation", ns)
    out = {
        "issuer_cik": t(ii, "e:issuerCik"),
        "issuer_name": t(ii, "e:issuerName"),
        "person": t(ii, "e:nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold"),
        "relationships": [x.text for x in ii.findall("e:relationshipsToIssuer/e:relationshipToIssuer", ns) if x.text],
        "class": t(si, "e:securitiesClassTitle"),
        "units": t(si, "e:noOfUnitsSold"),
        "agg_value": t(si, "e:aggregateMarketValue"),
        "outstanding": t(si, "e:noOfUnitsOutstanding"),
        "sale_date": t(si, "e:approxSaleDate"),
        "exchange": t(si, "e:securitiesExchangeName"),
        "broker": t(si, "e:brokerOrMarketmakerDetails/e:name"),
        "url": xml_url,
        "raw_url": url,
        "index_url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/{accession}-index.htm",
        "raw_xml_units": t(si, "e:noOfUnitsSold"),
        "raw_xml_agg": t(si, "e:aggregateMarketValue"),
    }
    return out


# --------------------------------------------------------------------------- #
# Extraction helpers
# --------------------------------------------------------------------------- #


def to_int(s: str) -> int | None:
    try:
        return int(str(s).replace(",", "").strip())
    except Exception:
        return None


def to_money(s: str) -> float | None:
    """'3,100,000' -> 3100000; '1.75 million' -> 1750000; '80 million' -> 80000000."""
    if s is None:
        return None
    s = s.replace(",", "").strip()
    m = re.match(r"([0-9]+(?:\.[0-9]+)?)\s*(million|billion)?", s, re.I)
    if not m:
        return None
    v = float(m.group(1))
    if m.group(2):
        v *= 1_000_000 if m.group(2).lower() == "million" else 1_000_000_000
    return v


def quote(text: str, m: re.Match, before: int = 140, after: int = 180) -> str:
    """Return a sentence-bounded quote around a regex match."""
    s = max(0, m.start() - before)
    e = min(len(text), m.end() + after)
    # extend / trim to sentence boundaries when close
    left = text.rfind(". ", max(0, m.start() - 260), m.start())
    if left != -1 and m.start() - left < 260:
        s = left + 2
    right = text.find(". ", m.end(), min(len(text), m.end() + 320))
    if right != -1 and right - m.end() < 320:
        e = right + 1
    return text[s:e].strip()


def first_match(text: str, patterns: list[str], flags=re.I):
    for p in patterns:
        m = re.search(p, text, flags)
        if m:
            return m
    return None


# --------------------------------------------------------------------------- #
# Form-specific extraction
# --------------------------------------------------------------------------- #


def _shares_outstanding_specs():
    return [
        (r"based on ([\d,]+) shares of (?:our )?(?:common stock|Class A Ordinary Shares|ordinary shares)[^.]{0,60}?outstanding,? as of ([A-Z][a-z]+ \d{1,2}, \d{4})", "num_date"),
        (r"calculated based on ([\d,]+) shares of (?:common stock|our outstanding common stock) outstanding,? as of ([A-Z][a-z]+ \d{1,2}, \d{4})", "num_date"),
        (r"Common stock outstanding immediately before this offering(?:\s*\|\s*)+([\d,]+) shares", "num"),
        (r"Total ordinary shares outstanding before this offering(?:\s*\|\s*)+([\d,]+) Class A Ordinary Shares and ([\d,]+) Class B Ordinary Shares", "a_b"),
        (r"[Aa]s of ([A-Z][a-z]+ \d{1,2}, \d{4}), (?:we had|there were) (?:approximately )?([\d,]+) shares of (?:our |Series A )?(?:common stock|Common Stock)", "date_num"),
        (r"([\d,]+) shares of (?:our )?common stock (?:issued and )?outstanding as of ([A-Z][a-z]+ \d{1,2}, \d{4})", "num_date"),
        (r"calculated based on ([\d,]+) shares of our outstanding common stock", "num"),
    ]


def _apply_shares_outstanding(text: str, fields: dict, ev: dict) -> None:
    """Pick the earliest (cover-page) share-count statement across all specs."""
    best = None  # (start, -spec_idx, value, asof, match)
    for idx, (pat, kind) in enumerate(_shares_outstanding_specs()):
        m = re.search(pat, text, re.I)
        if not m:
            continue
        g = m.groups()
        asof = None
        if kind == "num":
            value = to_int(g[0])
        elif kind == "num_date":
            value = to_int(g[0]); asof = iso_date(g[1])
        elif kind == "date_num":
            value = to_int(g[1]); asof = iso_date(g[0])
        elif kind == "a_b":
            value = (to_int(g[0]) or 0) + (to_int(g[1]) or 0)
        else:
            value = None
        if value is None:
            continue
        if asof is None:
            pre = text[max(0, m.start() - 300) : m.start()]
            mm = list(re.finditer(r"A[sS] of ([A-Z][a-z]+ \d{1,2}, \d{4})", pre))
            if mm:
                asof = iso_date(mm[-1].group(1))
            else:
                post = text[m.end() : m.end() + 120]
                mm = re.search(r"as of ([A-Z][a-z]+ \d{1,2}, \d{4})", post)
                if mm:
                    asof = iso_date(mm.group(1))
        cand = (m.start(), -idx, value, asof, m)
        if best is None or cand[:2] < best[:2]:
            best = cand
    if best is None:
        return
    _, _, value, asof, m = best
    fields["shares_outstanding"] = value
    ev["shares_outstanding"] = quote(text, m)
    if asof:
        fields["shares_outstanding_asof"] = asof


def extract_424b5(text: str) -> dict:
    head = text[:9000]
    low = head.lower()
    fields: dict = {}
    ev: dict = {}

    # offering mechanism
    if "at-the-market" in low or "at the market offering" in low:
        mechanism = "ATM"
    elif "pre-funded warrant" in low and ("securities purchase agreement" in text[:20000].lower() or "registered direct" in text[:20000].lower()):
        mechanism = "Registered Direct"
    elif "underwriting agreement" in text[:20000].lower():
        mechanism = "Underwritten Offering"
    elif "best efforts" in low:
        mechanism = "Best-Efforts Offering"
    elif "securities purchase agreement" in low:
        mechanism = "Registered Direct"
    else:
        mechanism = "Public Offering"

    tags = []
    if mechanism == "ATM":
        tags.append("ATM")
    if "pre-funded warrant" in low:
        tags.append("Pre-Funded Warrants")
    if re.search(r"warrants? to purchase", low):
        tags.append("Warrants")
    if "best efforts" in low:
        tags.append("Best Efforts")

    # 1) shares offered (cover page only)
    m = first_match(
        head,
        [
            r"We are offering ([\d,]+) shares of (?:our )?common stock",
            r"We are offering ([\d,]+) (?:Class A )?(?:ordinary|common) shares",
            r"We are offering \(i\) ([\d,]+) Class A ordinary shares",
            r"is offering ([\d,]+) shares of",
            r"Common Stock Offered by Us\s*(?:\|\s*)+([\d,]+) shares",
            r"We are offering ([\d,]+) shares",
        ],
    )
    if m:
        fields["shares_offered"] = to_int(m.group(1))
        ev["shares_offered"] = quote(text, m)

    # 2) offering price per share — explicit offering / purchase price wording only
    m = first_match(
        text[:30000],
        [
            r"(?:public|initial) offering price (?:for each share of common stock )?of (?:US)?\$([\d.,]+) per (?:share|Class A Ordinary Share|ordinary share)",
            r"at an offering price of (?:US)?\$([\d.,]+) per (?:share|Class A Ordinary Share)",
            r"at a purchase price of (?:US)?\$([\d.,]+) per (?:share|Class A Ordinary Share|Pre-Funded Warrant|pre-funded warrant)",
            r"The purchase price of each share of (?:our )?common stock[^.]{0,300}? is \$([\d.,]+) per share",
            r"purchase price of \$([\d.,]+) per (?:pre-funded warrant|Pre-Funded Warrant)",
        ],
    )
    if m and mechanism != "ATM":
        try:
            fields["price_per_share"] = float(m.group(1).replace(",", ""))
            ev["price_per_share"] = quote(text, m)
        except Exception:
            pass

    # 3) gross offering amount (skip shelf-capacity boilerplate)
    amt_patterns = [
        r"aggregate offering price of up to (?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
        r"Up to \$([\d,]+) (?:COMMON STOCK|Common Stock)",
        r"gross proceeds from (?:our sale of securities in this offering|the Offering|this offering|the offering|the Private Placement)[^.$]{0,60}?(?:will be|were|was|are) (?:approximately )?(?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
        r"We will receive (?:approximately )?\$([\d,.]+) in gross proceeds",
    ]
    for pat in amt_patterns:
        if "offering_amount_usd" in fields:
            break
        for mm in re.finditer(pat, text[:80000], re.I):
            q = quote(text, mm)
            ql = q.lower()
            if "shelf registration" in ql or "registration statement" in ql or "prior 12" in ql:
                continue
            v = to_money(mm.group(1))
            if v:
                fields["offering_amount_usd"] = v
                ev["offering_amount_usd"] = q
            break

    # 3b) net proceeds
    for pat in [
        r"net proceeds from (?:this offering|the offering|our sale)[^.$]{0,120}?(?:will be|were|are) (?:approximately )?(?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
        r"net proceeds from (?:this offering|the offering) of (?:approximately )?\$([\d,.]+(?:\s*(?:million|billion))?)",
    ]:
        if "net_proceeds_usd" in fields:
            break
        for mm in re.finditer(pat, text[:80000], re.I):
            q = quote(text, mm)
            if "prior 12" in q.lower():
                continue
            v = to_money(mm.group(1))
            if v:
                fields["net_proceeds_usd"] = v
                ev["net_proceeds_usd"] = q
            break

    # 4) reference price (last sale / closing price), used for ATM math and discount context
    m = first_match(
        text[:30000],
        [
            r"closing price of our common stock on [^.]{0,80}? was \$([\d.]+) per share",
            r"last reported sale prices?[^.]{0,170}?(?:were|was) \$([\d.]+)",
            r"last reported sale price of our common stock (?:on [A-Za-z]+ )?was \$([\d.,]+)",
            r"last reported sales price for our common stock was \$([\d.]+) per share",
            r"last sale price of our common stock[^.]{0,90}? was \$([\d.]+) per share",
        ],
    )
    if m:
        try:
            fields["reference_price_usd"] = float(m.group(1))
            ev["reference_price_usd"] = quote(text, m)
        except Exception:
            pass

    # 5) shares outstanding
    _apply_shares_outstanding(text, fields, ev)

    # 6) warrants (incl. pre-funded)
    m = first_match(
        head,
        [
            r"Pre-Funded Warrants to Purchase (?:up to )?([\d,]+) (?:Shares|Class A Ordinary Shares)",
            r"Warrants to Purchase (?:up to )?([\d,]+) (?:Class A Ordinary Shares|Shares)",
            r"warrants to purchase up to ([\d,]+) (?:Class A Ordinary Shares|shares)",
            r"pre-funded warrants to purchase up to ([\d,]+) shares",
        ],
    )
    if m:
        fields["warrant_shares"] = to_int(m.group(1))
        ev["warrant_shares"] = quote(text, m)

    if fields.get("warrant_shares"):
        for mm in re.finditer(r"exercise price of (?:US)?\$([\d.,]+) per (?:share|Pre-Funded Warrant|Prefunded Warrant)", text[:30000], re.I):
            q = quote(text, mm)
            ql = q.lower()
            if "warrant" in ql and "weighted" not in ql and "outstanding" not in ql:
                try:
                    fields["warrant_exercise_price"] = float(mm.group(1).replace(",", ""))
                    ev["warrant_exercise_price"] = q
                except Exception:
                    pass
                break

    # 7) concurrent offering shares (e.g. Clene concurrent registered direct)
    m = re.search(r"also offering ([\d,]+) shares of our common stock \(the “Concurrent Offering”\)", text[:12000])
    if m:
        fields["concurrent_shares"] = to_int(m.group(1))
        ev["concurrent_shares"] = quote(text, m)

    return {"mechanism": mechanism, "tags": tags, "fields": fields, "evidence": ev}


def iso_date(s: str) -> str | None:
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except Exception:
            pass
    return None


def extract_s3(text: str) -> dict:
    head = text[:12000]
    fields: dict = {}
    ev: dict = {}
    m = first_match(
        head,
        [
            r"may offer up to \$([\d,]+) of our (?:common stock|[a-z ]+)",
            r"offer and sell up to \$([\d,]+) in the aggregate",
            r"up to \$([\d,]+) in the aggregate of the securities",
            r"up to an initial aggregate offering price of \$([\d,]+)",
            r"\$([\d,]{7,}) (?:Common Shares|Common Stock|Ordinary Shares|Preferred Stock|Debt Securities)",
            r"aggregate offering price of \$([\d,]+)",
        ],
    )
    if m:
        fields["shelf_amount_usd"] = to_money(m.group(1))
        ev["shelf_amount_usd"] = quote(text, m)
    # ATM mentioned inside a shelf filing
    m2 = re.search(r"aggregate offering price of up to \$([\d,]+) from time to time through", text[:20000])
    if m2:
        fields["atm_amount_usd"] = to_money(m2.group(1))
        ev["atm_amount_usd"] = quote(text, m2)
    return {"mechanism": "Shelf Registration", "tags": ["Shelf"], "fields": fields, "evidence": ev}


def extract_424b3(text: str) -> dict:
    head = text[:6000]
    fields: dict = {}
    ev: dict = {}
    tags = ["Resale"]
    mechanism = "Resale Registration"

    m = first_match(
        head,
        [
            r"(\d[\d,]+) Shares of (?:Series A )?(?:Common Stock|Class A Ordinary Common Stock|Common Shares)",
            r"Up to ([\d,]+) (?:Shares of Common Stock|Common Shares Offered)",
            r"up to ([\d,]+) of our common shares",
            r"up to an aggregate of ([\d,]+) shares",
            r"up to ([\d,]+) shares of our common stock",
            r"of up to ([\d,]+) shares of our common stock",
        ],
    )
    if m:
        fields["resale_shares"] = to_int(m.group(1))
        ev["resale_shares"] = quote(text, m)

    m2 = first_match(
        head,
        [
            r"issuable upon exercise of outstanding [A-Za-z ]*Warrants[^.]{0,120}?exercise price of \$([\d.]+)",
            r"current exercise price of \$([\d.]+)",
        ],
    )
    if m2:
        fields["warrant_exercise_price"] = float(m2.group(1))
        ev["warrant_exercise_price"] = quote(text, m2)
        mechanism = "Warrant Exercise"
        tags = ["Warrants"]

    _apply_shares_outstanding(text, fields, ev)

    m4 = first_match(
        text[:40000],
        [
            r"Common stock to be outstanding immediately following this offering[^0-9]{0,40}([\d,]+) shares",
            r"Common stock outstanding immediately after this offering\s*\|?\s*([\d,]+) shares",
        ],
    )
    if m4:
        fields["post_offering_shares_stated"] = to_int(m4.group(1))
        ev["post_offering_shares_stated"] = quote(text, m4)

    m5 = re.search(r"an aggregate of ([\d,]+) shares of common stock \(the “Pre-Funded Warrant Shares”\)", text[:8000])
    if m5:
        fields["prefunded_warrant_shares"] = to_int(m5.group(1))
        ev["prefunded_warrant_shares"] = quote(text, m5)

    return {"mechanism": mechanism, "tags": tags, "fields": fields, "evidence": ev}


def extract_8k(text: str) -> dict:
    i = text.find("Item 1.01")
    if i < 0:
        i = text.find("ITEM 1.01")
    seg = text[i : i + 6000] if i >= 0 else text[:6000]
    fields: dict = {}
    ev: dict = {}
    low = seg.lower()
    if "securities purchase agreement" in low:
        mechanism = "Securities Purchase Agreement"
    elif "promissory note" in low or "convertible" in low:
        mechanism = "Convertible Note / Promissory Note"
    elif "at-the-market" in low or "sales agreement" in low:
        mechanism = "ATM"
    else:
        mechanism = "Financing 8-K"
    tags = []
    if "convertible" in low:
        tags.append("Convertible")
    if "warrant" in low:
        tags.append("Warrants")
    if "private placement" in low:
        tags.append("Private Placement")
    if "pre-funded" in low or "prefunded" in low:
        tags.append("Pre-Funded Warrants")

    # warrant shares first (so pre-funded warrant shares are not counted as shares sold)
    m = first_match(
        seg,
        [
            r"warrants to purchase up to ([\d,]+) shares",
            r"pre-funded warrant[^.]{0,120}?to purchase ([\d,]+) shares",
            r"warrant to purchase ([\d,]+) shares",
        ],
    )
    if m:
        fields["warrant_shares"] = to_int(m.group(1))
        ev["warrant_shares"] = quote(seg, m)

    m = first_match(
        seg,
        [
            r"aggregate of ([\d,]+) shares(?: \(the “[^”]+”\))? of the Company’s common stock",
            r"purchased \(i\) ([\d,]+) shares of the Company’s common stock",
            r"agreed to (?:issue and )?sell[^.]{0,80} ([\d,]+) shares",
            r"([\d,]+) shares \(the “[^”]+”\) of (?:the Company’s )?common stock",
        ],
    )
    if m:
        q = quote(seg, m)
        # a pre-funded-warrant issuance is not a share sale ("No shares of Common Stock were issued")
        if "warrant" not in m.group(0).lower():
            fields["shares_offered"] = to_int(m.group(1))
            ev["shares_offered"] = q

    m = first_match(
        seg,
        [
            r"(?:purchase|offering) price of (?:US)?\$([\d.,]+) per (?:share|Pre-Funded Warrant|Prefunded Warrant|pre-funded warrant)",
            r"combined purchase price of (?:US)?\$([\d.,]+) per share",
            r"purchase price of each share(?: of common stock)? (?:is|was) \$([\d.,]+) per share",
        ],
    )
    if m:
        try:
            fields["price_per_share"] = float(m.group(1).replace(",", ""))
            ev["price_per_share"] = quote(seg, m)
        except Exception:
            pass

    m = first_match(
        seg,
        [
            r"gross proceeds of (?:approximately )?(?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
            r"aggregate gross proceeds to the Company of (?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
            r"aggregate purchase price of (?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
            r"aggregate gross proceeds of (?:approximately )?(?:US)?\$([\d,.]+(?:\s*(?:million|billion))?)",
        ],
    )
    if m:
        fields["offering_amount_usd"] = to_money(m.group(1))
        ev["offering_amount_usd"] = quote(seg, m)

    m = first_match(
        seg,
        [
            r"exercise price of (?:US)?\$([\d.,]+) per share",
        ],
    )
    if m:
        try:
            fields["warrant_exercise_price"] = float(m.group(1).replace(",", ""))
            ev["warrant_exercise_price"] = quote(seg, m)
        except Exception:
            pass

    m = re.search(r"initially convertible into up to ([\d,]+) shares", seg)
    if m:
        fields["convertible_shares"] = to_int(m.group(1))
        ev["convertible_shares"] = quote(seg, m)

    return {"mechanism": mechanism, "tags": tags, "fields": fields, "evidence": ev}


def derive_metrics(rec: dict) -> None:
    f = rec["facts"]
    form = rec["form"]
    m: dict = {}

    so = f.get("shares_outstanding")
    ns = f.get("shares_offered")
    ws = f.get("warrant_shares")
    cs = f.get("concurrent_shares") or 0
    p = f.get("price_per_share")

    # implied gross for a fixed-price offering when only shares × price are stated
    if form == "424B5" and ns and p and not f.get("offering_amount_usd"):
        m["implied_gross_usd"] = round(ns * p, 2)

    if form == "8-K" and ns and p and not f.get("offering_amount_usd"):
        m["implied_gross_usd"] = round(ns * p, 2)

    # dilution from new shares (main + concurrent offering shares)
    new_total = (ns or 0) + cs
    if so and new_total:
        post = so + new_total
        m["post_offering_shares"] = post
        m["dilution_pct"] = round(new_total / post * 100, 1)
        if ws:
            m["fully_diluted_pct"] = round((new_total + ws) / (so + new_total + ws) * 100, 1)
    elif so and ws and form == "424B5":
        post = so + ws
        m["post_offering_shares"] = post
        m["dilution_pct"] = round(ws / post * 100, 1)

    # ATM: implied shares at the stated reference (last-sale) price
    if form == "424B5" and rec.get("mechanism") == "ATM" and f.get("offering_amount_usd") and f.get("reference_price_usd"):
        implied = int(round(f["offering_amount_usd"] / f["reference_price_usd"]))
        m["implied_shares_at_reference"] = implied
        if so:
            post = so + implied
            m["post_offering_shares"] = post
            m["dilution_pct"] = round(implied / post * 100, 1)
            m["dilution_basis"] = "implied at stated reference price"

    if form == "424B3":
        rs = f.get("resale_shares")
        if so and rs:
            m["overhang_pct"] = round(rs / so * 100, 1)
        if so and rs and rec.get("mechanism") == "Warrant Exercise":
            post = so + rs
            m["post_offering_shares"] = post
            m["dilution_pct"] = round(rs / post * 100, 1)
            m["dilution_basis"] = "if all warrants are exercised"
        if so and f.get("prefunded_warrant_shares"):
            post = so + f["prefunded_warrant_shares"]
            m["post_offering_shares"] = post
            m["dilution_pct"] = round(f["prefunded_warrant_shares"] / post * 100, 1)
            m["dilution_basis"] = "pre-funded warrants exercised in full"
        elif f.get("post_offering_shares_stated") and so and f["post_offering_shares_stated"] > so:
            post = f["post_offering_shares_stated"]
            m["post_offering_shares"] = post
            m["dilution_pct"] = round((post - so) / post * 100, 1)
            m["dilution_basis"] = "as stated in filing cap table"

    rec["metrics"] = m


def build_record(cand: dict, cache_dir: Path, company: dict) -> dict | None:
    """Fetch documents, extract facts, verify evidence. Returns record or None."""
    form = cand["form"]
    try:
        if form == "144":
            x = fetch_form144(cand["cik"], cand["accession"], cand.get("path", ""), cache_dir)
            # Form 144 index CIK is the reporting person; the issuer CIK comes from the XML.
            issuer_cik = to_int(x.get("issuer_cik")) or cand["cik"]
            issuer_company = get_company(issuer_cik, cache_dir)
            if not is_small_cap(issuer_company):
                return None
            company = issuer_company
            cand = dict(cand, cik=issuer_cik)
            units = to_int(x["units"])
            agg = x["agg_value"]
            agg_v = to_money(agg.replace("$", "")) if agg else None
            facts = {
                "insider_shares_to_sell": units,
                "insider_agg_market_value_usd": agg_v,
                "shares_outstanding": to_int(x["outstanding"]) if x["outstanding"] else None,
            }
            evidence = {}
            if x["units"]:
                evidence["insider_shares_to_sell"] = f'Form 144 XML: <noOfUnitsSold>{x["units"]}</noOfUnitsSold>'
            if x["agg_value"]:
                evidence["insider_agg_market_value_usd"] = f'Form 144 XML: <aggregateMarketValue>{x["agg_value"]}</aggregateMarketValue>'
            if x["outstanding"]:
                evidence["shares_outstanding"] = f'Form 144 XML: <noOfUnitsOutstanding>{x["outstanding"]}</noOfUnitsOutstanding>'
            rec = {
                "form": form,
                "mechanism": "Insider Sale Notice",
                "tags": ["Form 144"] + ([x["relationships"][0]] if x.get("relationships") else []),
                "facts": facts,
                "evidence": evidence,
                "links": {"edgar": x["url"], "index": x["index_url"]},
                "cik": issuer_cik,
                "filer_cik": cand["cik"],
                "insider": {
                    "name": x["person"],
                    "relationship": (x["relationships"] or [None])[0],
                    "broker": x["broker"],
                    "approx_sale_date": x["sale_date"],
                    "class": x["class"],
                    "exchange": x["exchange"],
                },
                "_source_text": None,  # structured XML, verified as parsed fields
                "_xml": x,
                "company_from_filing": x["issuer_name"],
            }
            rec["company"] = company.get("name") or x["issuer_name"] or cand["company"]
            rec["ticker"] = (company.get("tickers") or ["—"])[0]
            return rec

        docs = fetch_filing_docs(cand["cik"], cand["accession"], form, cache_dir)
        text = docs["text"]
        if form == "424B5":
            ex = extract_424b5(text)
        elif form == "S-3":
            ex = extract_s3(text)
        elif form == "424B3":
            ex = extract_424b3(text)
        elif form == "8-K":
            ex = extract_8k(text)
        else:
            return None

        facts = ex["fields"]
        evidence = ev_from_quotes(ex["evidence"], docs["url"])
        rec = {
            "form": form,
            "mechanism": ex["mechanism"],
            "tags": ex["tags"],
            "facts": facts,
            "evidence": evidence,
            "links": {"edgar": docs["url"], "index": docs["index_url"]},
            "_source_text": text,
            "_primary_doc": docs["primary_doc"],
            "company_from_filing": None,
        }
        rec["company"] = company.get("name") or cand["company"]
        rec["ticker"] = (company.get("tickers") or ["—"])[0]
        return rec
    except Exception as e:  # noqa: BLE001
        print(f"  ! {cand['accession']} {form} failed: {e}", file=sys.stderr)
        return None


def ev_from_quotes(ev_map: dict, url: str) -> dict:
    out = {}
    for k, q in ev_map.items():
        out[k] = {"quote": q, "source": url}
    return out


DERIVED_KEYS = {"post_offering_shares", "dilution_pct", "fully_diluted_pct", "overhang_pct", "implied_shares_at_reference"}


def verify_record(rec: dict) -> list[str]:
    errors = []
    text = rec.get("_source_text")
    for k, ev in rec.get("evidence", {}).items():
        q = ev.get("quote") if isinstance(ev, dict) else str(ev)
        if not q:
            errors.append(f"{rec['accession']}: evidence missing for {k}")
            continue
        if text is not None and q not in text:
            errors.append(f"{rec['accession']}: evidence quote for {k} not found in filing text")
    # every non-null fact must have evidence (date fields share their count's quote)
    for k, v in rec.get("facts", {}).items():
        if v is not None and k not in rec.get("evidence", {}) and not k.endswith("_asof"):
            errors.append(f"{rec['accession']}: fact {k}={v} has no evidence")
    # arithmetic self-check
    m = rec.get("metrics", {})
    f = rec.get("facts", {})
    if m.get("dilution_pct") is not None and f.get("shares_outstanding") and not m.get("dilution_basis"):
        new_total = (f.get("shares_offered") or 0) + (f.get("concurrent_shares") or 0)
        if new_total:
            calc = round(new_total / (f["shares_outstanding"] + new_total) * 100, 1)
            if abs(calc - m["dilution_pct"]) > 0.05:
                errors.append(f"{rec['accession']}: dilution_pct mismatch {calc} vs {m['dilution_pct']}")
    return errors


def summarize(rec: dict) -> str:
    """Neutral, fact-only one-liner built from extracted fields."""
    f = rec["facts"]
    form = rec["form"]
    mech = rec["mechanism"]
    parts: list[str] = []
    if mech == "ATM":
        if f.get("offering_amount_usd"):
            parts.append(f"At-the-market program for up to {fmt_usd(f['offering_amount_usd'])}")
        if f.get("reference_price_usd"):
            parts.append(f"reference price {fmt_price(f['reference_price_usd'])}")
        if f.get("shares_outstanding"):
            parts.append(f"{fmt_sh(f['shares_outstanding'])} shares outstanding")
        if f.get("implied_shares_at_reference"):
            parts.append(f"implied {fmt_sh(f['implied_shares_at_reference'])} shares at the reference price")
    elif form == "S-3":
        if f.get("shelf_amount_usd"):
            parts.append(f"Shelf registration for up to {fmt_usd(f['shelf_amount_usd'])}")
        if f.get("atm_amount_usd"):
            parts.append(f"includes a {fmt_usd(f['atm_amount_usd'])} ATM program")
    elif form == "424B3":
        if f.get("resale_shares"):
            parts.append(f"{fmt_sh(f['resale_shares'])} shares registered")
        if f.get("warrant_exercise_price"):
            parts.append(f"warrant exercise price {fmt_price(f['warrant_exercise_price'])}")
        if f.get("shares_outstanding"):
            parts.append(f"{fmt_sh(f['shares_outstanding'])} shares outstanding")
    elif form == "144":
        ins = rec.get("insider") or {}
        if f.get("insider_shares_to_sell"):
            parts.append(f"{fmt_sh(f['insider_shares_to_sell'])} shares proposed for sale")
        if f.get("insider_agg_market_value_usd"):
            parts.append(f"approx. {fmt_usd(f['insider_agg_market_value_usd'])}")
        if ins.get("relationship"):
            parts.append(f"by {ins.get('relationship')}")
        if ins.get("approx_sale_date"):
            parts.append(f"approx. sale date {ins.get('approx_sale_date')}")
    else:  # 424B5 / 8-K
        if not f.get("shares_offered") and f.get("warrant_shares") and "Pre-Funded Warrants" in (rec.get("tags") or []):
            parts.append("Pre-funded warrant financing")
        if f.get("shares_offered"):
            parts.append(f"{fmt_sh(f['shares_offered'])} shares")
        if f.get("concurrent_shares"):
            parts.append(f"plus {fmt_sh(f['concurrent_shares'])} concurrent shares")
        if f.get("price_per_share") is not None:
            parts.append(f"at {fmt_price(f['price_per_share'])} per share")
        if f.get("offering_amount_usd"):
            parts.append(f"gross {fmt_usd(f['offering_amount_usd'])}")
        if f.get("warrant_shares"):
            w = f"warrants for {fmt_sh(f['warrant_shares'])} shares"
            if f.get("warrant_exercise_price") is not None:
                w += f" at {fmt_price(f['warrant_exercise_price'])}"
            parts.append(w)
        if f.get("convertible_shares"):
            parts.append(f"preferred convertible into up to {fmt_sh(f['convertible_shares'])} shares")
        if f.get("shares_outstanding"):
            parts.append(f"{fmt_sh(f['shares_outstanding'])} shares outstanding")
    if not parts:
        return "Key figures are not stated in the filing extract; see the EDGAR source for details."
    s = "; ".join(parts)
    return s[0].upper() + s[1:] + "."


def fmt_price(p: float) -> str:
    s = f"{p:.4f}".rstrip("0")
    if s.endswith("."):
        s += "00"
    elif len(s.split(".")[1]) == 1:
        s += "0"
    return "$" + s


def fmt_usd(v: float) -> str:
    if v >= 1_000_000_000:
        return f"${v/1_000_000_000:,.2f}B"
    if v >= 1_000_000:
        return f"${v/1_000_000:,.2f}M"
    if v >= 1000:
        return f"${v:,.0f}"
    return f"${v:,.2f}"


def fmt_sh(v: int) -> str:
    if v >= 1_000_000_000:
        return f"{v/1_000_000_000:,.2f}B"
    if v >= 1_000_000:
        return f"{v/1_000_000:,.2f}M"
    return f"{v:,}"


# --------------------------------------------------------------------------- #
# Candidate collection
# --------------------------------------------------------------------------- #


def latest_index_date(today: date, cache_dir: Path) -> tuple[date, str]:
    d = today
    for _ in range(10):
        txt = fetch_daily_index(d, cache_dir)
        if txt:
            return d, txt
        d -= timedelta(days=1)
    raise RuntimeError("No EDGAR daily index available in the last 10 days")


def collect_candidates(start: date, end: date, cache_dir: Path, verbose: bool = True) -> list[dict]:
    cands: list[dict] = []
    seen = set()
    # 1) Daily index forms
    d = start
    while d <= end:
        txt = fetch_daily_index(d, cache_dir)
        if txt:
            for r in parse_daily_index(txt):
                if r["form"] in ("424B5", "S-3", "424B3", "144"):
                    key = (r["form"], r["accession"])
                    if key not in seen:
                        seen.add(key)
                        cands.append(r)
        d += timedelta(days=1)
    # 2) 8-K financing via EDGAR full-text search
    for q in ('"securities purchase agreement"', '"convertible note"', '"at-the-market"'):
        try:
            hits = efts_search(q, "8-K", start, end, cache_dir)
        except Exception as e:  # noqa: BLE001
            print(f"  ! efts query failed ({q}): {e}", file=sys.stderr)
            continue
        for h in hits:
            if h["form"] != "8-K" or not h.get("cik"):
                continue
            key = ("8-K", h["accession"])
            if key not in seen:
                seen.add(key)
                cands.append(h)
    if verbose:
        by = {}
        for c in cands:
            by[c["form"]] = by.get(c["form"], 0) + 1
        print(f"candidates: {len(cands)} {by}")
    return cands


def select(records: list[dict], quotas: dict, pinned: list[str], max_total: int) -> list[dict]:
    """Pinned accession first (if verified), then highest score per form quota."""
    by_form: dict[str, list[dict]] = {}
    for r in records:
        by_form.setdefault(r["form"], []).append(r)
    for form, lst in by_form.items():
        lst.sort(key=lambda r: (r["_score"], r["filed"]), reverse=True)

    picked: list[dict] = []
    picked_ids = set()
    for p in pinned:
        for r in records:
            if r["accession"] == p and r["_verified"]:
                picked.append(r); picked_ids.add(r["accession"]); break
    # quotas filled by score, not exceeding per-form quota or max_total
    for form in FORMS:
        quota = quotas.get(form, 0)
        have = sum(1 for r in picked if r["form"] == form)
        for r in by_form.get(form, []):
            if have >= quota or len(picked) >= max_total:
                break
            if r["accession"] in picked_ids or not r["_verified"]:
                continue
            picked.append(r); picked_ids.add(r["accession"]); have += 1
    picked.sort(key=lambda r: (r["filed"], r["form"], r["ticker"]), reverse=True)
    return picked


# --------------------------------------------------------------------------- #
# Main pipeline
# --------------------------------------------------------------------------- #


def run(days: int, out_path: Path, cache_dir: Path) -> int:
    today = datetime.now(timezone.utc).date()
    end, _txt = latest_index_date(today, cache_dir)
    start = end - timedelta(days=days - 1)
    print(f"EDGAR window: {start} .. {end}  (today UTC {today})")
    cands = collect_candidates(start, end, cache_dir)

    # company metadata (cached) and small-cap filter (Form 144 checked at issuer level after XML parse)
    pinned_set = set(PINNED)
    small: list[dict] = []
    for c in cands:
        if c["form"] == "144":
            small.append(c)
            continue
        c["_company"] = get_company(c["cik"], cache_dir)
        if is_small_cap(c["_company"]):
            small.append(c)
    print(f"small-cap / unverified filers to process: {len(small)}", flush=True)

    # fetch documents + extract (dedupe same accession across forms)
    records: list[dict] = []
    attempted = 0
    small.sort(key=lambda c: (c["accession"] not in pinned_set, c["form"] == "144", c["form"], c["date"]), reverse=False)
    for c in small:
        attempted += 1
        if attempted % 25 == 0:
            print(f"  .. {attempted}/{len(small)} processed, records={len(records)}", flush=True)
        rec = build_record(c, cache_dir, c.get("_company") or {})
        if rec is None:
            continue
        rec["accession"] = c["accession"]
        rec["cik"] = rec.get("cik") or c["cik"]
        rec["filed"] = f"{c['date'][:4]}-{c['date'][4:6]}-{c['date'][6:]}"
        rec["form_name"] = FORM_NAMES.get(rec["form"], rec["form"])
        rec["source"] = "SEC EDGAR"
        derive_metrics(rec)
        errs = verify_record(rec)
        rec["_errors"] = errs
        rec["_verified"] = len(errs) == 0
        if not rec["_verified"]:
            print(f"  x verify failed {c['accession']}: {errs[:2]}")
        # scoring for auto-fill
        filled = sum(1 for v in rec["facts"].values() if v not in (None, ""))
        score = filled + (2 if rec["accession"] in pinned_set else 0)
        if rec["form"] == "8-K" and rec["mechanism"] == "Financing 8-K":
            score -= 2
        rec["_score"] = score
        records.append(rec)

    print(f"extracted records: {len(records)}  verified: {sum(1 for r in records if r['_verified'])}")
    picked = select(records, DEFAULT_QUOTAS, PINNED, MAX_TOTAL)

    filings = []
    for r in picked:
        r = dict(r)
        r["summary"] = summarize(r)
        r["status"] = status_label(r)
        for k in ("_source_text", "_company", "_xml", "_errors", "_verified", "_score", "_primary_doc"):
            r.pop(k, None)
        filings.append(r)

    out = {
        "meta": {
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generated_by": "scripts/fetch_edgar.py",
            "source": "U.S. SEC EDGAR (www.sec.gov daily index, data.sec.gov, efts.sec.gov)",
            "window": {"start": start.isoformat(), "end": end.isoformat()},
            "count": len(filings),
            "counts_by_form": {f: sum(1 for x in filings if x["form"] == f) for f in FORMS},
            "disclaimer": DISCLAIMER,
            "about": "Factual summary of SEC filings for information and education only. Figures are extracted only when stated in the filing; 'null' means not stated.",
        },
        "filings": filings,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {out_path}  ({len(filings)} filings)")
    return 0


DISCLAIMER = (
    "This tool is provided for educational and informational purposes only and does not constitute "
    "financial, legal, or investment advice. All figures are estimates and may contain inaccuracies; "
    "always verify offering terms directly against official SEC EDGAR filings before making any investment decisions."
)

FORM_ORDER = {f: i for i, f in enumerate(FORMS)}


def status_label(rec: dict) -> str:
    f = rec["facts"]
    form = rec["form"]
    if form == "424B5":
        if rec["mechanism"] == "ATM":
            return "ATM · takedown"
        if rec["mechanism"] == "Underwritten Offering":
            return "Priced offering"
        if rec["mechanism"] == "Registered Direct":
            return "Registered direct"
        return rec["mechanism"]
    if form == "S-3":
        return "Shelf registration"
    if form == "424B3":
        return rec["mechanism"]
    if form == "144":
        return "Insider sale notice"
    if form == "8-K":
        return rec["mechanism"]
    return rec["mechanism"]


# --------------------------------------------------------------------------- #
# Self-check mode
# --------------------------------------------------------------------------- #


def check_file(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    filings = data["filings"]
    errs = []
    ids = set()
    for r in filings:
        if r["accession"] in ids:
            errs.append(f"duplicate accession {r['accession']}")
        ids.add(r["accession"])
        for k in ("ticker", "company", "cik", "filed", "form", "links", "facts", "metrics"):
            if k not in r:
                errs.append(f"{r.get('accession')}: missing {k}")
        if r["form"] not in FORMS:
            errs.append(f"{r['accession']}: unexpected form {r['form']}")
        if not r["links"].get("edgar", "").startswith("https://www.sec.gov/"):
            errs.append(f"{r['accession']}: edgar link not sec.gov")
        if r.get("metrics", {}).get("dilution_pct") is not None:
            f = r["facts"]
            new_total = (f.get("shares_offered") or 0) + (f.get("concurrent_shares") or 0)
            if f.get("shares_outstanding") and new_total and not r["metrics"].get("dilution_basis"):
                calc = round(new_total / (f["shares_outstanding"] + new_total) * 100, 1)
                if abs(calc - r["metrics"]["dilution_pct"]) > 0.05:
                    errs.append(f"{r['accession']}: dilution arithmetic mismatch")
        for k, v in r["facts"].items():
            if v is not None and k not in r.get("evidence", {}) and not k.endswith("_asof"):
                errs.append(f"{r['accession']}: {k} has no evidence")
    if len(filings) == 0:
        errs.append("no filings")
    if len(filings) > MAX_TOTAL:
        errs.append(f"too many filings: {len(filings)}")
    if errs:
        print("CHECK FAILED:")
        for e in errs:
            print(" -", e)
        return 1
    print(f"CHECK OK: {len(filings)} filings, forms={data['meta'].get('counts_by_form')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Collect and verify SEC EDGAR dilution filings")
    ap.add_argument("--days", type=int, default=7, help="calendar-day window ending at the latest EDGAR index date")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    ap.add_argument("--check", type=Path, default=None, help="only self-check an existing filings.json")
    args = ap.parse_args(argv)
    if args.check:
        return check_file(args.check)
    if _RAW_UA != UA:
        print(
            "NOTE: normalized SEC_USER_AGENT (whitespace/newlines or non-Latin-1 characters were removed).",
            file=sys.stderr,
        )
    if "github.io" in UA or "users.noreply.github.com" in UA:
        print(
            "WARNING: SEC_USER_AGENT contains a GitHub address (github.io / "
            "users.noreply.github.com); SEC EDGAR rejects such User-Agents with 403. "
            "Set SEC_USER_AGENT to 'DilutionScope/1.0 (contact@example.com)' via the "
            "repository secret.",
            file=sys.stderr,
        )
    return run(args.days, args.out, args.cache)


if __name__ == "__main__":
    sys.exit(main())
