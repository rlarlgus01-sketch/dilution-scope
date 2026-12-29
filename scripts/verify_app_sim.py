#!/usr/bin/env python3
"""
verify_app_sim.py — runs the *whole* page script (dc-core + dc-app) inside
Duktape (dukpy) with a small DOM stub and the real data/filings.json, then
drives the UI handlers the way a user would:

  boot → load data → render KPI/table/presets → search → filter chip →
  reset → open row detail → "Load into Calculator" → mode toggle → Calculate

It proves the wiring between index.html, its JSON data and the calculator
without needing a browser (the remote browser cannot open localhost).

  python3 scripts/verify_app_sim.py
"""
from __future__ import annotations

import json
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
    print("dukpy required:", e)
    sys.exit(2)

DOM_STUB = r"""
var __els = {};
function El(id) {
  this.id = id; this.innerHTML = ''; this.textContent = ''; this.value = '';
  this.hidden = false; this.style = {}; this.attrs = {}; this.listeners = {};
  var self = this;
  this.classList = { _s: {}, add: function (c) { this._s[c] = 1; }, remove: function (c) { delete this._s[c]; }, contains: function (c) { return !!this._s[c]; } };
}
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.getAttribute = function (k) { return this.attrs.hasOwnProperty(k) ? this.attrs[k] : null; };
El.prototype.addEventListener = function (ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
El.prototype.focus = function () {};
El.prototype.scrollIntoView = function () {};
function __get(id) { if (!__els[id]) __els[id] = new El(id); return __els[id]; }
var document = {
  documentElement: new El('html'), body: new El('body'), readyState: 'complete',
  getElementById: __get, addEventListener: function () {}
};
var window = { matchMedia: function () { return { matches: false }; } };
var localStorage = { _d: {}, getItem: function (k) { return this._d.hasOwnProperty(k) ? this._d[k] : null; }, setItem: function (k, v) { this._d[k] = String(v); } };
function Thenable(v) { this.v = v; }
Thenable.prototype.then = function (cb) {
  try { var r = cb(this.v); return (r && typeof r.then === 'function') ? r : new Thenable(r); }
  catch (e) { __errors.push('then: ' + e.message); return new Thenable(undefined); }
};
Thenable.prototype.catch = function (cb) { return this; };
var __errors = [];
function fetch(url) { return new Thenable({ ok: true, status: 200, json: function () { return new Thenable(FILINGS_DATA); } }); }
"""


def main() -> int:
    html = HTML.read_text(encoding="utf-8")
    core = re.search(r'<script id="dc-core">(.*?)</script>', html, re.S).group(1)
    app = re.search(r'<script id="dc-app">(.*?)</script>', html, re.S).group(1)
    data = json.loads(DATA.read_text(encoding="utf-8"))

    js = DOM_STUB + "\nvar FILINGS_DATA = " + json.dumps(data) + ";\n" + core + "\n" + app + "\n"
    js += r"""
;(function () {
  var results = {};
  function E(id) { return __get(id); }
  function rowCount() { var h = E('filing-rows').innerHTML; return (h.match(/<tr /g) || []).length; }
  function fire(el, ev, evtObj) { (E(el).listeners[ev] || []).forEach(function (fn) { fn(evtObj || {}); }); }
  results.afterBootRows = rowCount();
  results.afterBootResultLine = E('result-line').textContent;
  results.kpiHtmlHas = E('kpis').innerHTML.indexOf('Filings tracked') !== -1;
  results.kpiValue20 = E('kpis').innerHTML.indexOf('>20<') !== -1;
  results.freshness = E('freshness').innerHTML;
  results.presetsHtml = E('presets').innerHTML.length > 0;
  results.detailHiddenBefore = E('detail-panel').getAttribute('aria-hidden');

  // 1) search
  fire('search', 'input', { target: { value: 'rime' } });
  results.searchRimeRows = rowCount();
  results.searchRimeLine = E('result-line').textContent;
  // 2) reset
  fire('reset-filters', 'click', {});
  results.resetRows = rowCount();
  // 3) form chip 424B5
  fire('form-chips', 'click', { target: { closest: function () { return { getAttribute: function () { return '424B5'; } }; } } });
  results.chip424B5Rows = rowCount();
  fire('reset-filters', 'click', {});
  // 4) open first row detail (sorted first = GDHG, 2026-12-28)
  fire('filing-rows', 'click', { target: { closest: function () { return { getAttribute: function () { return '0'; } }; } } });
  results.detailTitle = E('detail-title').textContent;
  results.detailHasEdgar = E('detail-body').innerHTML.indexOf('sec.gov') !== -1;
  results.detailHasLoad = E('detail-body').innerHTML.indexOf('Load into Calculator') !== -1;
  results.detailAriaHiddenOpen = E('detail-panel').getAttribute('aria-hidden');
  // 5) click "Load into Calculator" for that filing
  var acc = null;
  (data_filings || []).forEach(function (f) { if (f.ticker === 'GDHG') acc = f.accession; });
  fire('detail-body', 'click', { target: { closest: function () { return { getAttribute: function () { return acc; } }; } } });
  results.prefillPrice = E('calc-price').value;
  results.prefillShares = E('calc-shares').value;
  results.prefillNewShares = E('calc-newshares').value;
  results.prefillWarrants = E('calc-warrants').value;
  results.prefillMode = { amountHidden: E('field-amount').hidden, sharesHidden: E('field-newshares').hidden };
  results.detailAriaHiddenClosed = E('detail-panel').getAttribute('aria-hidden');
  results.outCardsAfterPrefill = E('out-cards').innerHTML;
  results.chartSvg = E('chart-box').innerHTML.indexOf('<svg') !== -1;

  // 6) switch to amount mode and run a simple calculation via the form submit
  fire('mode-amount', 'click', {});
  E('calc-price').value = '1';
  E('calc-shares').value = '1000000';
  E('calc-amount').value = '1000000';
  E('calc-discount').value = '20';
  E('calc-fee').value = '5';
  E('calc-warrants').value = '250000';
  fire('calc-form', 'submit', { preventDefault: function () {} });
  results.calcCards = E('out-cards').innerHTML;
  results.calcBasis = E('calc-basis').textContent;

  // 7) theme toggle
  fire('theme-toggle', 'click', {});
  results.themeAfterToggle = document.documentElement.getAttribute('data-theme');
  results.themeLabel = E('theme-toggle').textContent;

  // 8) reset inputs
  fire('reset-inputs', 'click', {});
  results.afterResetPrice = E('calc-price').value;
  results.jsErrors = __errors;
  return JSON.stringify(results);
})();
"""
    js = js.replace("(data_filings || []).forEach", "(FILINGS_DATA.filings || []).forEach")
    res = json.loads(dukpy.evaljs(js))
    errs: list[str] = []

    def chk(cond, msg):
        if not cond:
            errs.append(msg)

    chk(res["afterBootRows"] == 20, f"boot rows = {res['afterBootRows']}")
    chk("Showing 20 of 20 filings" in res["afterBootResultLine"], f"result line: {res['afterBootResultLine']}")
    chk(res["kpiHtmlHas"] and res["kpiValue20"], "KPI cards not rendered")
    chk("EDGAR window 2026-12-21" in res["freshness"], f"freshness: {res['freshness'][:120]}")
    chk(res["presetsHtml"], "presets not rendered")
    chk(res["detailHiddenBefore"] in ("true", None), "detail should start aria-hidden=true (or unset in stub)")
    chk(res["searchRimeRows"] == 1, f"search rime rows = {res['searchRimeRows']}")
    chk("RIME" in res["searchRimeLine"] or "rime" in res["searchRimeLine"].lower(), "search line missing query")
    chk(res["resetRows"] == 20, f"reset rows = {res['resetRows']}")
    chk(res["chip424B5Rows"] == 7, f"424B5 chip rows = {res['chip424B5Rows']}")
    chk(res["detailTitle"].startswith("GDHG"), f"detail title = {res['detailTitle']}")
    chk(res["detailHasEdgar"] and res["detailHasLoad"], "detail missing EDGAR link or prefill button")
    chk(res["detailAriaHiddenOpen"] == "false", "detail should open")
    chk(abs(float(res["prefillPrice"]) - 0.6) < 1e-9 and str(res["prefillShares"]) == "1716565", f"prefill GDHG price/shares: {res['prefillPrice']} / {res['prefillShares']}")
    chk(str(res["prefillNewShares"]) == "31000000" and str(res["prefillWarrants"]) == "50000000", f"prefill GDHG new shares/warrants: {res['prefillNewShares']} / {res['prefillWarrants']}")
    chk(res["prefillMode"] == {"amountHidden": True, "sharesHidden": False}, f"prefill mode: {res['prefillMode']}")
    chk(res["detailAriaHiddenClosed"] == "true", "detail should close after prefill")
    chk("Dilution Rate (%)" in res["outCardsAfterPrefill"] and "94.8%" in res["outCardsAfterPrefill"], "GDHG prefill dilution card wrong")
    chk("97.9%" in res["outCardsAfterPrefill"], "GDHG prefill fully-diluted card missing")
    chk(res["chartSvg"], "chart SVG missing after prefill")
    chk("55.6%" in res["calcCards"] and "Net Proceeds" in res["calcCards"], "manual calc cards wrong")
    chk("55.6%" in res["calcBasis"] and "60.0%" in res["calcBasis"], f"calc basis text: {res['calcBasis']}")
    chk(res["themeAfterToggle"] == "light" and "Dark" in res["themeLabel"], f"theme toggle: {res['themeAfterToggle']} / {res['themeLabel']}")
    chk(res["afterResetPrice"] == "", "reset inputs failed")
    chk(not res["jsErrors"], f"JS runtime errors: {res['jsErrors']}")

    if errs:
        print(f"APP SIMULATION FAILED ({len(errs)}):")
        for e in errs:
            print(" -", e)
        return 1
    print("APP SIMULATION OK — boot→filter→search→detail→prefill→calculate→theme flow passed in Duktape with real filings.json (20 rows).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
