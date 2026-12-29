#!/usr/bin/env python3
"""
verify_html.py — static QA for index.html: markup balance, required IDs,
SEO meta/JSON-LD, responsiveness hooks, and YMYL/advisory wording checks.

  python3 scripts/verify_html.py
"""
from __future__ import annotations

import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "index.html"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

REQUIRED_IDS = [
    "theme-toggle", "freshness", "kpis", "search", "reset-filters", "form-chips", "result-line",
    "filing-table", "filing-rows", "empty-state", "calc-form", "calc-price", "calc-shares",
    "calc-amount", "calc-newshares", "calc-discount", "calc-fee", "calc-warrants", "calc-run",
    "reset-inputs", "mode-amount", "mode-shares", "field-amount", "field-newshares", "presets",
    "out-cards", "chart-box", "calc-basis", "detail-backdrop", "detail-panel", "detail-title",
    "detail-sub", "detail-close", "detail-body", "footer-disclaimer", "tracker", "calculator", "methodology",
]

ADVISORY_WORDS = [r"\brecommend(?:ed|s|ation)?\b", r"\bshould buy\b", r"\bsell now\b", r"\bbuy now\b",
                  r"\bshort (?:this|it)\b", r"\bprice target\b", r"\bguarantee[ds]?\b", r"\bwill (?:fall|drop|crash|rise)\b",
                  r"\bavoid (?:this|the stock)\b", r"\bstrong buy\b", r"\boverweight\b", r"\bunderweight\b"]


class Balance(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.errors = []
        self.ids = []
        self.text_parts = []
        self.in_script = 0
        self.in_style = 0

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if "id" in d:
            self.ids.append(d["id"])
        if tag == "script":
            self.in_script += 1
        if tag == "style":
            self.in_style += 1
        if tag in VOID:
            return
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        d = dict(attrs)
        if "id" in d:
            self.ids.append(d["id"])

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if tag == "script":
            self.in_script = max(0, self.in_script - 1)
        if tag == "style":
            self.in_style = max(0, self.in_style - 1)
        if not self.stack:
            self.errors.append(f"stray closing </{tag}>")
            return
        if self.stack[-1] == tag:
            self.stack.pop()
        else:
            # tolerate optional-close elements
            if tag in self.stack:
                while self.stack and self.stack[-1] != tag:
                    self.errors.append(f"unclosed <{self.stack.pop()}> before </{tag}>")
                if self.stack:
                    self.stack.pop()
            else:
                self.errors.append(f"unexpected </{tag}>")

    def handle_data(self, data):
        if not self.in_script and not self.in_style:
            self.text_parts.append(data)


def main() -> int:
    html = HTML.read_text(encoding="utf-8")
    errs: list[str] = []

    # 1) markup balance
    b = Balance()
    b.feed(html)
    errs += b.errors
    if b.stack:
        errs.append("unclosed tags at EOF: " + ", ".join(b.stack))

    # 2) duplicate ids / required ids
    ids = b.ids
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        errs.append("duplicate ids: " + ", ".join(dup))
    for i in REQUIRED_IDS:
        if i not in ids:
            errs.append(f"missing required id #{i}")

    # 3) every $('id') used by the app script exists in HTML
    app = re.search(r'<script id="dc-app">(.*?)</script>', html, re.S)
    if not app:
        errs.append("dc-app script missing")
    else:
        for m in re.finditer(r"\$\('([A-Za-z0-9_-]+)'\)", app.group(1)):
            if m.group(1) not in ids:
                errs.append(f"dc-app references missing id #{m.group(1)}")

    # 4) SEO meta
    import html as _html
    tm = re.search(r"<title>(.*?)</title>", html, re.S)
    title = _html.unescape(tm.group(1).strip()) if tm else ""
    if not title or len(title) > 60:
        errs.append(f"title length/contents invalid ({len(title)}): {title}")
    dm = re.search(r'<meta name="description" content="([^"]*)"', html)
    if not dm:
        errs.append("meta description missing")
    else:
        desc = dm.group(1)
        if not (60 <= len(desc) <= 155):
            errs.append(f"meta description length {len(desc)} outside 60-155")
    if '<link rel="canonical"' not in html:
        errs.append("canonical link missing")
    if 'name="viewport"' not in html:
        errs.append("viewport meta missing")
    if 'og:title' not in html or 'og:description' not in html:
        errs.append("Open Graph meta missing")

    # 5) JSON-LD
    ld_blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    if not ld_blocks:
        errs.append("JSON-LD missing")
    else:
        try:
            ld = json.loads(ld_blocks[0])
            for k in ("@context", "@type", "name", "url", "description", "applicationCategory", "operatingSystem", "offers", "featureList"):
                if k not in ld:
                    errs.append(f"JSON-LD missing {k}")
            if ld.get("@type") != "WebApplication":
                errs.append("JSON-LD @type is not WebApplication")
            if ld.get("offers", {}).get("price") != "0":
                errs.append("JSON-LD offers price is not 0")
        except Exception as e:
            errs.append(f"JSON-LD invalid JSON: {e}")

    # 6) no external scripts / stylesheets (single-file + zero-cost)
    if re.search(r'<script[^>]+src=', html):
        errs.append("external script tag found")
    if re.search(r'<link[^>]+rel="stylesheet"', html):
        errs.append("external stylesheet found")
    if "http://" in html.replace("http://www.w3.org", ""):
        errs.append("insecure http:// link found")

    # 7) disclaimer requirements
    text = " ".join(b.text_parts)
    text = re.sub(r"\s+", " ", text)
    if "does not constitute financial, legal, or investment advice" not in text:
        errs.append("mandatory disclaimer sentence missing")
    if "Not investment, legal, or tax advice" not in text:
        errs.append("top disclaimer strip missing")
    if "Not stated in filing" not in text:
        errs.append("N/A wording missing")

    # 8) advisory wording scan (visible text + core JS strings)
    core = re.search(r'<script id="dc-core">(.*?)</script>', html, re.S)
    scan = text + " " + (core.group(1) if core else "")
    for pat in ADVISORY_WORDS:
        for m in re.finditer(pat, scan, re.I):
            errs.append(f"advisory-like wording: “{m.group(0)}”")

    # 9) mobile table scroll hook
    if "overflow-x: auto" not in html or "min-width: 760px" not in html:
        errs.append("mobile table horizontal-scroll CSS missing")

    # 10) contrast token sanity (dark + light variables defined)
    for tok in ("--bg:", "--text:", "--panel:", "--accent:"):
        if html.count(tok) < 2:
            errs.append(f"theme token {tok} not defined for both themes")

    if errs:
        print(f"HTML VERIFY FAILED ({len(errs)}):")
        for e in errs:
            print(" -", e)
        return 1
    print(f"HTML VERIFY OK — title {len(title)} chars, meta {len(desc)} chars, {len(ids)} ids, JSON-LD valid, disclaimer + advisory scan clean.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
