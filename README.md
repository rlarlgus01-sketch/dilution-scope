# DilutionScope — US Small-Cap SEC Dilution Tracker & Calculator

A zero-cost, static web tool that tracks recent **SEC EDGAR dilution-related filings** from US small-cap issuers
(424B5, S-3, 424B3, Form 144, financing 8-K) and pairs them with an **interactive dilution calculator**.
Everything runs client-side from one HTML file plus one JSON file — no backend, no database, no paid services.

> Informational and educational filing summary tool only. Not investment, legal, or tax advice.

---

## 1. Folder layout

```
projects/sec-dilution-tracker/
├── index.html                 # the whole app (tracker + calculator + methodology + SEO/JSON-LD)
├── robots.txt                 # allow all crawlers + sitemap pointer
├── sitemap.xml                # live URL sitemap
├── .github/workflows/update-edgar.yml  # daily EDGAR refresh (cron + workflow_dispatch)
├── data/filings.json          # latest verified filings snapshot (20 records, Dec 21–28 2026 window)
├── scripts/
│   ├── fetch_edgar.py         # SEC EDGAR collector / extractor / verifier → writes data/filings.json
│   ├── verify_calculator.py   # JS calculator (dukpy/Duktape) vs independent Python reference
│   ├── verify_app_sim.py      # full page script in Duktape with a DOM stub + real filings.json
│   ├── verify_html.py         # markup, IDs, SEO meta, JSON-LD, disclaimer/advisory-wording scan
│   └── verify_sources.py      # re-opens every EDGAR link and re-checks each evidence quote
├── research/                  # NOT committed (see .gitignore)
│   ├── gemini_log.md          # Gemini 4 Neon (심층 분석 Neon · 사고 수준 높음) prompts & responses
│   └── cache/, raw/, text/    # working copies of EDGAR indexes/documents used while building
└── .cache/edgar/              # NOT committed — download cache of fetch_edgar.py (safe to delete; re-downloads automatically)
```

## 2. Quick start (local)

```bash
cd projects/sec-dilution-tracker
python3 -m http.server 8080
# open http://localhost:8080/
```

`index.html` fetches `data/filings.json`; serve the folder over HTTP (browsers block `fetch` on `file://`).

## 3. What the data file contains

`data/filings.json`

| key | meaning |
|---|---|
| `meta.window` | EDGAR filing-date window covered (here 2026-12-21 → 2026-12-28) |
| `meta.counts_by_form` | record count per form (424B5 7, 8-K 4, 144 3, 424B3 3, S-3 3 = 20) |
| `filings[]` | one record per filing: `ticker`, `company`, `cik`, `form`, `filed`, `accession`, `mechanism`, `tags`, `status`, `summary`, `links.edgar`, `links.index` |
| `filings[].facts` | only figures literally stated in the filing (`null` = not stated). Keys: `shares_offered`, `price_per_share`, `offering_amount_usd`, `net_proceeds_usd`, `warrant_shares`, `warrant_exercise_price`, `shares_outstanding`, `shares_outstanding_asof`, `concurrent_shares`, `shelf_amount_usd`, `resale_shares`, `prefunded_warrant_shares`, `convertible_shares`, `reference_price_usd`, `insider_shares_to_sell`, `insider_agg_market_value_usd`, … |
| `filings[].evidence` | for every fact: the exact sentence (`quote`) from the filing plus its SEC URL |
| `filings[].metrics` | derived-only numbers: `dilution_pct`, `post_offering_shares`, `fully_diluted_pct`, `overhang_pct`, `implied_shares_at_reference`, `implied_gross_usd`, with `dilution_basis` when a basis is needed |
| `filings[].insider` | Form 144 only: reporting person, relationship, broker, approx. sale date, class |

Rules baked into the collector:

* **No invented numbers.** A field stays `null` unless an explicit pattern matched the filing text.
* **Evidence required.** Every non-null fact stores the source sentence; the script asserts the quote is a substring of
  the normalized filing text before writing the file. `verify_sources.py` repeats that check against the live EDGAR URL.
* **Derived metrics are labeled.** `dilution_pct = new shares ÷ (shares outstanding + new shares)`; for ATM programs the
  new-share count is implied at the reference (last-sale) price the filing cites, and `dilution_basis` says so.
* **Small-cap focus.** Large accelerated filers and ETFs are filtered out (filer category from `data.sec.gov`).

## 4. Daily automation (free)

Run daily (GitHub Actions, `.github/workflows/update-edgar.yml` — scheduled `0 7 * * 2-6` UTC = 16:00 KST Tue–Sat, after the EDGAR nightly index rebuild that starts about 10:00 p.m. ET; manual `workflow_dispatch` also supported):

```bash
python3 scripts/fetch_edgar.py --days 7 --out data/filings.json
python3 scripts/fetch_edgar.py --check data/filings.json
```

* `--days N` — calendar-day window ending at the most recent EDGAR daily index that exists.
* The script sends a descriptive `User-Agent` (override with env `SEC_USER_AGENT`) and throttles to ~4 requests/second
  (SEC fair-access limit is 10/s).
* `PINNED` + `DEFAULT_QUOTAS` at the top of `fetch_edgar.py` hold the launch editorial picks; on later days pinned
  accessions that fall out of the window are simply skipped and the per-form quotas are filled automatically by score
  (number of verified facts), max 20 records.

**GitHub Actions (cron) — active workflow** (`.github/workflows/update-edgar.yml`):

```yaml
name: update-edgar
on:
  schedule: [{ cron: "0 7 * * 2-6" }]   # 16:00 KST Tue–Sat = 02:00 ET; after EDGAR nightly index rebuild
  workflow_dispatch: {}
permissions: { contents: write }
jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - env:
          SEC_USER_AGENT: "DilutionScope/1.0 (https://rlarlgus01-sketch.github.io/dilution-scope/; rlarlgus01-sketch@users.noreply.github.com)"
        run: |
          python3 scripts/fetch_edgar.py --days 7 --out data/filings.json
          python3 scripts/fetch_edgar.py --check data/filings.json
      - run: |
          git config user.name "dilutionscope-bot"
          git config user.email "rlarlgus01-sketch@users.noreply.github.com"
          git add data/filings.json
          git diff --cached --quiet || git commit -m "data: refresh SEC EDGAR filings $(date -u +%F)"
          git push
```

A push to `data/filings.json` triggers GitHub Pages' auto-deploy (GitHub Pages builds from `main` `/`).

## 5. Verification suite

```bash
python3 scripts/fetch_edgar.py --check data/filings.json   # schema, equity links, dilution arithmetic, evidence presence
python3 scripts/verify_html.py                             # markup balance, required IDs, meta/title length, JSON-LD, disclaimer + advisory-word scan
python3 scripts/verify_calculator.py                       # 7 hand-computed cases + 300 random cases: page JS vs independent Python reference (dukpy)
python3 scripts/verify_app_sim.py                          # whole page script in Duktape with DOM stub + real filings.json (boot→filter→search→detail→prefill→calc→theme)
python3 scripts/verify_sources.py                          # re-downloads each EDGAR link and re-checks every evidence quote (20 filings / 61 quotes at launch)
```

At launch all five print `OK` (see the task report for the exact outputs). `verify_calculator.py` / `verify_app_sim.py`
need the `dukpy` Python package (Duktape JS engine); the collector and the other checks use only the standard library.

## 6. Free hosting: GitHub Pages vs Cloudflare Pages

| | GitHub Pages | Cloudflare Pages |
|---|---|---|
| Cost | Free for public repos | Free |
| Bandwidth / requests | ~100 GB/month soft limit, 1 GB site | Unlimited requests & bandwidth |
| Deploy trigger | push to branch (or Pages action) | connect repo → auto-deploy on push; or `wrangler pages deploy` |
| Scheduled refresh | GitHub Actions cron (free, public repos) | Needs GitHub Actions / external cron (or Pages Functions + cron trigger) |
| Custom domain | Free, HTTPS | Free, HTTPS, fast global edge |
| Build minutes | Actions free on public repos | 500 builds/month free |

**Recommendation (0원 · 자동화 최적):**

1. **Host on Cloudflare Pages** (drag-and-drop upload or “Connect to Git” → build command: none, output directory: `/`).
   Unlimited bandwidth suits a content/bookmark-driven AdSense page; static output, free TLS, instant rollback.
2. **Refresh with GitHub Actions cron** in the same repo (workflow above): it runs `fetch_edgar.py`, commits
   `data/filings.json`, and Cloudflare Pages redeploys automatically on that push.
3. If you prefer a single vendor, **GitHub Pages** works equally well (repo → Settings → Pages → deploy from `main`
   branch, folder `/`; the same Action commits and Pages republishes). Choose Cloudflare if bandwidth or edge speed matters;
   choose GitHub Pages if you want the fewest accounts.

## 7. SEO / AEO setup

* `<title>`: `DilutionScope | US Small-Cap Dilution Calculator & Tracker` (58 chars)
* `<meta name="description">`: 148 chars (Gemini 4 Neon draft #2)
* Open Graph + Twitter card tags, canonical link, `WebApplication` JSON-LD (`applicationCategory: FinanceApplication`,
  `offers` price 0 USD, `featureList`)
* Internal anchors: `#tracker`, `#calculator`, `#methodology`; downloadable `data/filings.json`
* Cross-link block to `https://usstocksuptop10.blogspot.com/` (in the Methodology section)
* **Live URL (deployed):** `https://rlarlgus01-sketch.github.io/dilution-scope/` — used in `<link rel="canonical">`,
  `og:url`, JSON-LD `url`, `robots.txt`, and `sitemap.xml`. Repository: `https://github.com/rlarlgus01-sketch/dilution-scope`.
  `robots.txt` and `sitemap.xml` live at the repo root and deploy with the site.

## 8. Legal / AdSense (YMYL) design choices

* Positioned strictly as an **educational filing-summary and math tool**; zero buy/sell/short calls, no price targets,
  no "avoid this stock" language. The wording scan in `verify_html.py` blocks advisory patterns.
* Fixed disclaimer (top strip + footer, from Gemini 4 Neon):
  *"This tool is provided for educational and informational purposes only and does not constitute financial, legal, or
  investment advice. All figures are estimates and may contain inaccuracies; always verify offering terms directly against
  official SEC EDGAR filings before making any investment decisions."*
* Every figure in the detail panel shows the **filing quote** and a direct SEC EDGAR link; missing data is labeled
  `N/A (Not stated in filing)` rather than guessed.
* SEC attribution: "not affiliated with or endorsed by the SEC".

## 9. Gemini 4 Neon (심층 분석 Neon · 사고 수준 높음) record

Five short Korean prompts (78–202 chars each) were sent in one new chat after an initial longer prompt (672 chars) was
**discarded** because Gemini switched to Helium mid-answer ("현재 Neon에 대한 수요가 높습니다"). Per the user's rule the
Helium output was thrown away and the retry was done immediately (user steering) with shorter prompts; all five answers
arrived on `Neon 높음` with no fallback notice. Full transcripts: `research/gemini_log.md`.

What came from Gemini and is in the product:

1. **Formula corrections** → theoretical post-offering price = (market cap + proceeds) ÷ post shares; per-share impact =
   price × discount × dilution; market-cap change = issue price × new shares (= gross proceeds); underwriter fee and
   warrant overhang must be separate inputs. All implemented and unit-tested.
2. **Page structure** → sticky bar + tabs, KPI snapshot, tracker search → filter chips → table → detail drawer/bottom sheet,
   calculator, footer. Table kept to 6 columns; detail fields follow the suggested list.
3. **English UI copy** → app name `DilutionScope`, tagline, section titles (SEC Filing Tracker, Filing Details,
   Dilution Calculator, Before vs. After Breakdown, Methodology & Filing Guide), button/filter/empty-state strings,
   six calculator card labels, disclaimer.
4. **SEO** → two title options, two descriptions, five keywords (used in meta/JSON-LD), required `WebApplication` fields.
5. **Differentiation + YMYL guardrails** → one-click filing→calculator prefill, small-cap-specific inputs (discount, fee,
   warrants), five-form focus, free mobile SVG chart, transparent formulas + EDGAR links; five categories of wording to avoid.

## 10. Notes & limitations

* Records cap at 20 (`MAX_TOTAL`); quotas per form are in `DEFAULT_QUOTAS`.
* Form 144 records show the issuer CIK; the EDGAR path may use the reporting person's CIK folder (link is kept as-is).
* ATM dilution is an *implied* figure at the filing's reference price — labeled in `dilution_basis` and the UI (`*`).
* 424B3 "resale" counts are registered shares, not necessarily newly issued shares; the UI shows an overhang ratio
  (registered ÷ outstanding) separately from dilution.
* The remote browser cannot open `localhost`, so UI flows were verified with the Duktape harness (`verify_app_sim.py`)
  and local HTTP serving (`python3 -m http.server` → HTTP 200 for both files); no screenshot was taken.
