#!/usr/bin/env python3
"""
verify_sources.py — re-opens every EDGAR source linked from data/filings.json
and confirms that each stored evidence quote still appears in the live document.

  python3 scripts/verify_sources.py            # uses the shared .cache/edgar cache
  python3 scripts/verify_sources.py --fresh    # forces a re-download

Checks per filing:
  * links.edgar / links.index start with https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/
  * the accession (no dashes) and CIK in the URL match the record
  * for 424B5 / S-3 / 424B3 / 8-K: every evidence quote is a substring of the normalized filing text
  * for Form 144: the XML values for units / aggregate market value / outstanding match the record
  * every non-null fact has an evidence entry (except *_asof which shares its count's quote)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_edgar as fe  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--data", type=Path, default=ROOT / "data" / "filings.json")
    args = ap.parse_args()
    data = json.loads(args.data.read_text(encoding="utf-8"))
    filings = data["filings"]
    cache = ROOT / ".cache" / "verify"
    errs: list[str] = []
    checked_quotes = 0

    for f in filings:
        accn = f["accession"].replace("-", "")
        cik = int(f.get("filer_cik") or f["cik"])
        link = f["links"]["edgar"]
        prefix = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/"
        if f["form"] == "144":
            # Form 144 can sit under the reporting person's CIK folder rather than the issuer's.
            if not (link.startswith("https://www.sec.gov/Archives/edgar/data/") and accn in link):
                errs.append(f"{f['ticker']}: Form 144 edgar link {link} does not contain accession {accn}")
                continue
        else:
            if not link.startswith(prefix):
                errs.append(f"{f['ticker']}: edgar link {link} does not match cik/accession prefix {prefix}")
                continue
            if not f["links"]["index"].startswith(prefix):
                errs.append(f"{f['ticker']}: index link mismatch")

        for k, v in f["facts"].items():
            if v is not None and k not in f.get("evidence", {}) and not k.endswith("_asof"):
                errs.append(f"{f['ticker']}: fact {k} has no evidence")

        if f["form"] == "144":
            cp = None if args.fresh else fe.cache_file(cache, "docs", f"{f['accession']}__src.xml")
            raw = fe.http_get(link, cp).decode("utf-8", "replace")
            root = ET.fromstring(raw)
            ns = {"e": "http://www.sec.gov/edgar/ownership"}
            units = root.findtext(".//e:noOfUnitsSold", namespaces=ns)
            agg = root.findtext(".//e:aggregateMarketValue", namespaces=ns)
            outn = root.findtext(".//e:noOfUnitsOutstanding", namespaces=ns)
            if fe.to_int(units) != f["facts"].get("insider_shares_to_sell"):
                errs.append(f"{f['ticker']}: 144 units {units} != {f['facts'].get('insider_shares_to_sell')}")
            if fe.to_money((agg or "").replace("$", "")) != f["facts"].get("insider_agg_market_value_usd"):
                errs.append(f"{f['ticker']}: 144 aggregateMarketValue {agg} mismatch")
            if fe.to_int(outn) != f["facts"].get("shares_outstanding"):
                errs.append(f"{f['ticker']}: 144 unitsOutstanding {outn} mismatch")
            checked_quotes += 1
            continue

        primary = link.rsplit("/", 1)[-1]
        cp = None if args.fresh else fe.cache_file(cache, "docs", f"{f['accession']}__{primary}")
        raw = fe.http_get(link, cp).decode("utf-8", errors="ignore")
        text = fe.norm(fe.html_to_text(raw))
        for k, ev in f["evidence"].items():
            q = ev["quote"] if isinstance(ev, dict) else ev
            if q not in text:
                errs.append(f"{f['ticker']}: quote for {k} not found in live EDGAR text")
            checked_quotes += 1
        # key numbers should appear inside their own quote
        for k, v in f["facts"].items():
            ev = f["evidence"].get(k)
            if ev and isinstance(v, (int, float)) and not k.endswith("_asof"):
                q = ev["quote"]
                if isinstance(v, float):
                    variants = {f"{v:,.0f}", f"{v:g}", f"{v:,.2f}"}
                    if v >= 1e6:
                        variants.add(f"{v/1e6:g} million")
                    if v >= 1e9:
                        variants.add(f"{v/1e9:g} billion")
                else:
                    variants = {f"{v:,}", f"{v}"}
                if not any(x in q for x in variants) and k not in ("shares_outstanding",):
                    errs.append(f"{f['ticker']}: number for {k} ({v}) not literally in its quote")

    if errs:
        print(f"SOURCE VERIFY FAILED ({len(errs)}):")
        for e in errs[:40]:
            print(" -", e)
        return 1
    print(f"SOURCE VERIFY OK — {len(filings)} filings, {checked_quotes} evidence checks against live SEC EDGAR documents.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
