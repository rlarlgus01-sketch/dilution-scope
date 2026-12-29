#!/usr/bin/env python3
"""
verify_calculator.py — cross-checks the DilutionScope calculator (JavaScript
inside index.html) against an independent Python reference implementation.

It extracts the pure `dc-core` script from index.html and runs it inside
Duktape (dukpy, a Python JS engine), so the same functions the browser uses are
the ones being tested. No network needed.

  python3 scripts/verify_calculator.py
"""
from __future__ import annotations

import json
import math
import random
import re
import site
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "index.html"
DATA = ROOT / "data" / "filings.json"

for p in (site.getusersitepackages(), *(site.getsitepackages() if hasattr(site, "getsitepackages") else ())):
    if p and p not in sys.path:
        sys.path.append(p)
try:
    import dukpy
except Exception as e:  # pragma: no cover
    print("dukpy is required (duktape JS engine):", e)
    sys.exit(2)


def extract_core(html: str) -> str:
    m = re.search(r'<script id="dc-core">(.*?)</script>', html, re.S)
    if not m:
        raise SystemExit("dc-core script not found in index.html")
    return m.group(1)


def js_eval(core: str, expr: str):
    js = core + "\n;(function(){\n" + expr + "\n})();"
    return dukpy.evaljs(js)


# --------------------------------------------------------------------------- #
# Python reference implementation (written independently from the JS)
# --------------------------------------------------------------------------- #


def ref_compute(case: dict) -> dict:
    price = case.get("price")
    S = case.get("sharesOut")
    discount = case.get("discountPct", 0) or 0
    fee = case.get("feePct", 0) or 0
    W = case.get("warrants", 0) or 0
    discount = max(0.0, min(100.0, float(discount)))
    fee = max(0.0, min(100.0, float(fee)))
    has_price = isinstance(price, (int, float)) and price > 0
    d = discount / 100.0

    N = None
    gross = None
    if case.get("mode") == "shares":
        ns = case.get("newShares")
        if isinstance(ns, (int, float)) and ns >= 0:
            N = float(ns)
            if has_price:
                gross = N * price * (1 - d)
    else:
        amt = case.get("amount")
        if isinstance(amt, (int, float)) and amt >= 0 and has_price and (1 - d) > 0:
            N = amt / (price * (1 - d))
            gross = float(amt)

    out = dict(newShares=N, postShares=None, dilutionPct=None, postPrice=None, perShareImpact=None,
               grossProceeds=gross, netProceeds=None, fullyDilutedPct=None, fullyDilutedShares=None,
               issuePrice=(price * (1 - d)) if has_price else None)
    if isinstance(S, (int, float)) and N is not None:
        out["postShares"] = S + N
        out["dilutionPct"] = N / out["postShares"] * 100 if out["postShares"] > 0 else None
    if has_price and isinstance(S, (int, float)) and N is not None and out["postShares"]:
        out["postPrice"] = (S * price + N * out["issuePrice"]) / out["postShares"]
        out["perShareImpact"] = price - out["postPrice"]
    if gross is not None:
        out["netProceeds"] = gross * (1 - fee / 100.0)
    if out["postShares"]:
        out["fullyDilutedShares"] = out["postShares"] + W
        out["fullyDilutedPct"] = ((N + W) / out["fullyDilutedShares"] * 100) if W > 0 else None
    return out


def close(a, b, tol=1e-6):
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=1e-6)


def main() -> int:
    html = HTML.read_text(encoding="utf-8")
    core = extract_core(html)
    failures: list[str] = []

    # ---------- fixed, hand-computed cases ----------
    fixed = [
        # BOF-like: 500,000 shares @ $2.00, 19,642,060 shares out -> 2.48% dilution
        dict(name="BOF", mode="shares", price=2.00, sharesOut=19642060, newShares=500000, discountPct=0, feePct=0, warrants=0),
        # SUNE-like: 2,165,332 @ $0.75, 6,513,108 out, 466,667 warrants
        dict(name="SUNE", mode="shares", price=0.75, sharesOut=6513108, newShares=2165332, discountPct=0, feePct=0, warrants=466667),
        # discounted funding amount: $1,000,000 at $1.00, 20% discount -> 1,250,000 shares
        dict(name="disc20", mode="amount", price=1.00, sharesOut=1000000, amount=1000000, discountPct=20, feePct=5, warrants=250000),
        # shares mode with discount and fee: 1,000,000 new at $2.00, 10% discount, 7% fee
        dict(name="shares_disc", mode="shares", price=2.00, sharesOut=1000000, newShares=1000000, discountPct=10, feePct=7, warrants=0),
        # RIME-like ATM: $3.1M at $0.11, 7,353,238 out
        dict(name="RIME", mode="amount", price=0.11, sharesOut=7353238, amount=3100000, discountPct=0, feePct=0, warrants=0),
        # GDHG-like: 31M shares @ $0.60, 1,716,565 out, 50M warrants
        dict(name="GDHG", mode="shares", price=0.60, sharesOut=1716565, newShares=31000000, discountPct=0, feePct=0, warrants=50000000),
        # no price -> share-count math still works in shares mode, price outputs stay null
        dict(name="noprice", mode="shares", price=None, sharesOut=17246356, newShares=25450980, discountPct=0, feePct=0, warrants=0),
    ]
    # expected hand values (independent arithmetic)
    hand = {
        "BOF": dict(dilutionPct=500000 / 20142060 * 100, postShares=20142060, postPrice=2.0, perShareImpact=0.0, grossProceeds=1000000.0),
        "SUNE": dict(dilutionPct=2165332 / 8678440 * 100, fullyDilutedPct=(2165332 + 466667) / (8678440 + 466667) * 100, postShares=8678440),
        "disc20": dict(newShares=1250000.0, postShares=2250000.0, dilutionPct=1250000 / 2250000 * 100,
                       postPrice=(1000000 + 1000000) / 2250000, perShareImpact=1 - 2000000 / 2250000,
                       netProceeds=950000.0, fullyDilutedPct=(1250000 + 250000) / (2250000 + 250000) * 100),
        "shares_disc": dict(newShares=1000000.0, postShares=2000000.0, dilutionPct=50.0, postPrice=(2000000 + 1800000) / 2000000,
                            perShareImpact=0.1, grossProceeds=1800000.0, netProceeds=1674000.0),
        "RIME": dict(newShares=3100000 / 0.11, dilutionPct=(3100000 / 0.11) / (7353238 + 3100000 / 0.11) * 100, postPrice=0.11),
        "GDHG": dict(dilutionPct=31000000 / 32716565 * 100, fullyDilutedPct=(31000000 + 50000000) / (32716565 + 50000000) * 100),
        "noprice": dict(postShares=17246356 + 25450980, dilutionPct=25450980 / (17246356 + 25450980) * 100),
    }

    cases_json = json.dumps(fixed)
    res_json = js_eval(core, """
        var cases = %s;
        var out = cases.map(function(c){ return DilutionCore.computeDilution(c); });
        return JSON.stringify(out);
    """ % cases_json)
    results = json.loads(res_json)
    for case, res in zip(fixed, results):
        name = case["name"]
        ref = ref_compute(case)
        for k in ("newShares", "postShares", "dilutionPct", "postPrice", "perShareImpact", "grossProceeds", "netProceeds", "fullyDilutedPct"):
            if not close(res.get(k), ref.get(k)):
                failures.append(f"{name}: {k} JS={res.get(k)} ref={ref.get(k)}")
        for k, v in hand.get(name, {}).items():
            if not close(res.get(k), v):
                failures.append(f"{name}: {k} JS={res.get(k)} hand={v}")
        # identity: post price == price * (1 - discount * dilution) for priced cases
        if case.get("price") and res.get("postPrice") is not None:
            ident = case["price"] * (1 - (case.get("discountPct", 0) / 100.0) * (res["dilutionPct"] / 100.0))
            if not close(ident, res["postPrice"], tol=1e-9):
                failures.append(f"{name}: theoretical price identity off ({ident} vs {res['postPrice']})")

    # ---------- randomized cross-check ----------
    rng = random.Random(20261229)
    rnd = []
    for i in range(300):
        mode = rng.choice(["amount", "shares"])
        price = round(rng.uniform(0.01, 400), 4)
        S = rng.randint(100_000, 2_000_000_000)
        d = round(rng.choice([0, 0, rng.uniform(0, 60)]), 1)
        fee = round(rng.choice([0, rng.uniform(0, 10)]), 1)
        W = rng.choice([0, int(S * rng.uniform(0, 1))])
        if mode == "amount":
            amt = round(price * S * rng.uniform(0.001, 5), 2)
            rnd.append(dict(mode=mode, price=price, sharesOut=S, amount=amt, discountPct=d, feePct=fee, warrants=W))
        else:
            ns = int(S * rng.uniform(0.001, 5))
            rnd.append(dict(mode=mode, price=price, sharesOut=S, newShares=ns, discountPct=d, feePct=fee, warrants=W))
    rnd_res = json.loads(js_eval(core, """
        var cases = %s;
        return JSON.stringify(cases.map(function(c){ return DilutionCore.computeDilution(c); }));
    """ % json.dumps(rnd)))
    bad = 0
    for c, r in zip(rnd, rnd_res):
        ref = ref_compute(c)
        for k in ("newShares", "postShares", "dilutionPct", "postPrice", "perShareImpact", "grossProceeds", "netProceeds", "fullyDilutedPct", "fullyDilutedShares", "issuePrice"):
            if not close(r.get(k), ref.get(k), tol=1e-7):
                bad += 1
                if bad <= 10:
                    failures.append(f"random {c} :: {k} JS={r.get(k)} ref={ref.get(k)}")
    # ---------- edge / empty inputs ----------
    edge = json.loads(js_eval(core, """
        return JSON.stringify([
          DilutionCore.computeDilution({mode:'amount', price:'', sharesOut:'', amount:''}),
          DilutionCore.computeDilution({mode:'shares', price:0, sharesOut:1000, newShares:500}),
          DilutionCore.computeDilution({mode:'amount', price:1, sharesOut:1000, amount:1000, discountPct:100}),
          DilutionCore.computeDilution({mode:'amount', price:'1.00', sharesOut:'1,000', amount:'$1,000'})
        ]);
    """))
    if edge[0]["valid"] is not False:
        failures.append("empty inputs should be invalid")
    if edge[1]["newShares"] != 500 or edge[1]["dilutionPct"] != round(500 / 1500 * 100, 10) and not close(edge[1]["dilutionPct"], 500 / 1500 * 100):
        failures.append(f"price=0 shares-mode dilution wrong: {edge[1]}")
    if edge[2]["valid"] is not False or edge[2]["newShares"] is not None:
        failures.append("100% discount must not divide by zero")
    if not close(edge[3]["newShares"], 1000.0) or not close(edge[3]["dilutionPct"], 50.0):
        failures.append(f"string-formatted inputs not parsed: {edge[3]}")

    # ---------- data-driven tests against real filings.json ----------
    if DATA.exists():
        data = json.loads(DATA.read_text(encoding="utf-8"))
        filings = data["filings"]
        out = json.loads(js_eval(core, """
            var filings = %s;
            var counts = {};
            ['ALL'].concat(DilutionCore.FORMS).forEach(function(k){
              counts[k] = DilutionCore.filterFilings(filings, {form: k}).length;
            });
            var res = {
              counts: counts,
              qRime: DilutionCore.filterFilings(filings, {query:'rime'}).map(function(f){return f.ticker;}),
              qClene: DilutionCore.filterFilings(filings, {query:'clene'}).map(function(f){return f.ticker;}),
              qCik: DilutionCore.filterFilings(filings, {query:'923601'}).map(function(f){return f.ticker;}),
              qNone: DilutionCore.filterFilings(filings, {query:'zzzz-nothing'}).length,
              firstFiled: DilutionCore.filterFilings(filings, {}).slice(0,3).map(function(f){return f.ticker + ':' + f.filed;}),
              kpi: DilutionCore.renderKPI(filings),
              rowsOk: filings.every(function(f, i){ var h = DilutionCore.renderRow(f, i); return h.indexOf(f.ticker) !== -1 && h.indexOf(f.filed) !== -1; }),
              detailsOk: filings.every(function(f){ var h = DilutionCore.renderDetail(f); return h.indexOf('View on SEC EDGAR') !== -1 && h.indexOf('Load into Calculator') !== -1 && h.indexOf('sec.gov') !== -1; }),
              prefill: {}
            };
            filings.forEach(function(f){ res.prefill[f.ticker] = DilutionCore.prefillFromFiling(f); });
            var valid = DilutionCore.computeDilution({mode:'amount', price:1, sharesOut:1000000, amount:1000000, discountPct:20, feePct:5, warrants:250000});
            res.cards = DilutionCore.buildOutputCards(valid).map(function(c){return c.label + '=' + c.value;});
            res.chart = DilutionCore.renderChart(valid);
            res.chartEmpty = DilutionCore.renderChart(DilutionCore.computeDilution({}));
            res.presetTickers = DilutionCore.presetCandidates(filings).map(function(f){return f.ticker;});
            return JSON.stringify(res);
        """ % json.dumps(filings)))
        expect_counts = {"ALL": 20, "424B5": 7, "S-3": 3, "424B3": 3, "144": 3, "8-K": 4}
        for k, v in expect_counts.items():
            if out["counts"].get(k) != v:
                failures.append(f"filter count {k}: JS={out['counts'].get(k)} expected={v}")
        if out["qRime"] != ["RIME"]:
            failures.append(f"query rime -> {out['qRime']}")
        if out["qClene"] != ["CLNN"]:
            failures.append(f"query clene -> {out['qClene']}")
        if out["qCik"] != ["RIME"]:
            failures.append(f"query CIK -> {out['qCik']}")
        if out["qNone"] != 0:
            failures.append("query should find nothing")
        if out["firstFiled"][0] != "GDHG:2026-12-28":
            failures.append(f"sort order unexpected: {out['firstFiled']}")
        if out["kpi"][0]["value"] != "20":
            failures.append(f"KPI count wrong: {out['kpi'][0]}")
        if out["kpi"][2]["value"] != "$1.20B":
            failures.append(f"KPI shelf total wrong: {out['kpi'][2]}")
        if out["kpi"][3]["value"] != "2.5% – 94.8%":
            failures.append(f"KPI dilution range wrong: {out['kpi'][3]}")
        if not out["rowsOk"] or not out["detailsOk"]:
            failures.append("renderRow/renderDetail missing core fields")
        p = out["prefill"]
        if not (p["RIME"]["mode"] == "amount" and p["RIME"]["amount"] == 3100000 and p["RIME"]["price"] == 0.11 and p["RIME"]["sharesOut"] == 7353238):
            failures.append(f"prefill RIME wrong: {p['RIME']}")
        if not (p["SUNE"]["mode"] == "shares" and p["SUNE"]["newShares"] == 2165332 and p["SUNE"]["price"] == 0.75 and p["SUNE"]["warrants"] == 466667):
            failures.append(f"prefill SUNE wrong: {p['SUNE']}")
        if not (p["BOF"]["mode"] == "shares" and p["BOF"]["newShares"] == 500000 and abs(p["BOF"]["discountPct"] - 3.8) < 0.05):
            failures.append(f"prefill BOF wrong: {p['BOF']}")
        if not (p["GDHG"]["mode"] == "shares" and p["GDHG"]["newShares"] == 31000000 and p["GDHG"]["warrants"] == 50000000):
            failures.append(f"prefill GDHG wrong: {p['GDHG']}")
        if not any(c.startswith("Dilution Rate (%)") and c.endswith("55.6%") for c in out["cards"]):
            failures.append(f"output cards missing dilution: {out['cards']}")
        if "<svg" not in out["chart"] or "<svg" in out["chartEmpty"]:
            failures.append("chart rendering wrong")
        if len(out["presetTickers"]) != 4:
            failures.append(f"presets: {out['presetTickers']}")

    if failures:
        print("CALCULATOR VERIFY FAILED (%d):" % len(failures))
        for f in failures[:40]:
            print(" -", f)
        return 1
    print("CALCULATOR VERIFY OK — 7 hand-computed cases + 300 random cases + UI/state checks passed (dukpy/duktape, %d JS lines)." % core.count("\n"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
