# Robertson Monitor

[![Live Dashboard](https://img.shields.io/badge/Live%20Dashboard-GitHub%20Pages-0ea5e9?style=flat)](https://21e8-miner.github.io/robertson-monitor/)
[![CI](https://github.com/21e8-miner/robertson-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/21e8-miner/robertson-monitor/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**Live Shareable Dashboard:** https://21e8-miner.github.io/robertson-monitor/ *(auto-refreshed via GitHub Actions)*

A self-contained browser dashboard for monitoring **credit–equity divergence**, **volatility regimes**, **single-name CDS prints**, **macro contraction triggers**, and **audited Merton structural Distance-to-Default (DD)**.

View the live hosted snapshot directly at the link above, or run locally on your workstation (`127.0.0.1`) for real-time 2-minute polling and private local Merton `issuer_inputs.csv` evaluation. **No fabricated market data, no external CDNs, no API keys required, and no brokerage or order functionality.**

---

## What's Improved in v4.0

- **Modular Python Architecture (`robertson_monitor/`)**: Refactored into cleanly separated `config`, `calendar_utils`, `fetchers`, `analytics`, `engine`, and `server` modules with a thin `dashboard.py` CLI facade.
- **Quantitative & Reliability Fixes**:
  - Thread-safe TTL cache & error isolation (`MonitorEngine` with lock-protected cache, connection-pooled `requests.Session` with automatic retries/backoff, and cooldown-protected force refresh).
  - Fixed Gate B retracement tie edge-case so tied 20-session highs occurring after an earlier trough compute exact retracement rather than `None`.
  - Hardened Merton solver against `NaN`/non-finite inputs, deterministic SEC filing tie-breaking, and strict 60-return validation.
  - Added weekend/pre-settlement fallback for Treasury 13-week withholding tax windows and transparent reporting of unreleased CPI months (never extrapolating CPI).
  - Fixed `http://localhost:<port>` CSRF origin handling alongside `127.0.0.1` and added strict security headers (`CSP`, `X-Content-Type-Options`, path-traversal guards).
  - Surfaced previously computed-but-hidden analytics: cross-rating spreads (`BB − BBB`, `BBB − AA`, `BB − AA`), `SOXX` Residual Intensity (`RI = RV20 − Parkinson`) chart, all 7 configured single-name CDS series, and supplementary labor-market context.
- **Interactive Browser Dashboard**:
  - Hover crosshairs & live multi-series tooltips on every SVG chart.
  - `30D` / `60D` / `90D` timeframe selector, clickable legend series toggles, AI Borrowers vs. Hyperscalers CDS switcher, and RV20 vs. Residual Intensity mode toggle.
  - Visual BB OAS 20-session range gauge with approximate joint A/B threshold marker.
  - Sortable, group-filterable Market Tape (`All` / `Benchmarks` / `AI Basket` / `Vol Indices`).
  - Built-in **Export JSON** snapshot download, **Merton CSV Template** download, live **`issuer_inputs.csv` validator**, feed cache TTL inspector, and in-memory session scan log.
- **Headless CLI Mode**: Run `python dashboard.py --once --export snapshot.json` for a quick terminal Gate A–F report without launching the web server.

---

## Quick Start

### Windows

1. Clone or download this repository. Install **Python 3.11+** from [python.org](https://www.python.org/downloads/).
2. Double-click `start-windows.bat` (or run it in Command Prompt / PowerShell). On first launch, it creates `.venv` and installs dependencies from PyPI.
3. Your browser opens at **http://127.0.0.1:8765**. Keep the terminal window open; press `Ctrl+C` to stop.

### macOS / Linux

```bash
chmod +x start-mac-linux.sh
./start-mac-linux.sh
```

### Manual / CLI Usage

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# Launch local dashboard
python dashboard.py --port 8765 --interval 120

# Headless one-shot scan + JSON export
python dashboard.py --once --export snapshot.json

# Run without auto-opening browser
python dashboard.py --no-browser
```

---

## Signal Framework (Gates A–F)

All gates evaluate under **Kleene three-valued logic** (`PASS`, `FAIL`, `UNKNOWN`). Missing, failed, or stale feeds never silently confirm a trigger.

| Gate | Dimension | Rule |
|---|---|---|
| **A** | Credit deterioration | BB OAS ≥ 20 bp above trailing 20-session low **and** ≤ 10 bp below 20-session high, **or** +15 bp over 5 sessions. |
| **B** | False equity recovery | Aligned to latest BB date: QQQ or SOXX 10d rebound ≥ 3% (or equal-weight AI basket ≥ 5%) **and** BB retracement strictly `< 25%` (low preceding high). |
| **C** | Structural stress | Audited Merton DD on ≥ 3 AI issuers (median 20d Δ ≤ −0.5σ or ≥ 2 crossings below 2σ); otherwise volatility proxy (`SOXX` or AI basket `RV20 ≥ 1.5×` prior 60-reading median). |
| **D** | Volatility regime | Positive Residual Intensity (`RV20 − Parkinson`) at or above its preceding 252-reading 90th percentile in ≥ 3 of 5 completed sessions (`SPY`, `IWM`, `QQQ`, `SOXX`). Includes overnight squared variance share. |
| **E** | Credit contagion | Matched 20-session widening: BB ≥ 20 bp, BBB ≥ 15 bp, AA ≥ 10 bp, with BBB & AA ≥ 90th historical percentile. |
| **F** | Economic contraction | ≥ 3 of 6 triggers: initial claims ≥ 15% above 52w low; continuing claims ≥ +10% YoY; 3m mean payrolls < 0; 3m aggregate hours < 0%; real 13-week withheld tax YoY < 0%; Sahm ≥ 0.50. |

Public single-name 5Y CDS prints (`CRWV`, `ORCL`, `MSFT`, `GOOGL`, `AMZN`, `META`, `NVDA`) appear separately as **diagnostic observations** only, because exact seniority and dissemination latency are not verified on public aggregations.

---

## Public Data Sources & Refresh Cadence

| Feed | Source | Cache TTL | Availability & Notes |
|---|---|---|---|
| Credit OAS (`BB`, `HY`, `BBB`, `AA`) | ICE BofA via FRED CSV (with HTML table fallback) | 15 min | Daily close, typically published following business day. |
| Equity & Index OHLC / Quotes | Yahoo Finance chart API (dual-host failover) | 2 min | Regular quotes may be delayed; gates use completed NYSE sessions only (15 min post-close). |
| Single-Name 5Y CDS | iRates CSV/HTML with automatic DTCC SEC SBS public dissemination fallback | 5 min | Thin prints; transaction-derived, not executable dealer marks. |
| Macro & Labor Series | BLS / DOL / BEA via FRED | 60 min | Weekly / monthly releases; subject to revisions. |
| Withholding Tax Receipts | U.S. Treasury Fiscal Data (DTS Table II) | 60 min | Business-day cash flows; real YoY uses `CPIAUCNS` (falling back to `PCEPI` on missing historical CPI months, stepping back to latest published price-index month without extrapolation). |
| Options & Implied Vol Surface *(optional)* | Moontower Cockpit API (`/v1/cockpit`) | 15 min | Enabled automatically when `MOONTOWER_API_KEY` is set (env var locally or GitHub Actions Repository Secret). Adds IV10/30/90/6M, term-structure slopes, VRP, credit ETFs (`HYG`/`LQD`), and diagnostic implied-vol Merton DD. |

> **Licensing note:** FRED ICE BofA credit indices are licensed for internal use only. Review ICE / FRED licensing terms before redistributing market data. This repository contains code only and includes no republished market histories.

---

## Merton Structural Model (`issuer_inputs.csv`)

`issuer_inputs.csv` contains audited, point-in-time SEC EDGAR 10-K / 10-Q / 6-K balance-sheet debt and share counts for all five AI basket issuers (`CRWV`, `IREN`, `NBIS`, `APLD`, `ORCL`), enabling Gate C's structural Merton DD mode (requires ≥ 3 matched issuers). Update or append rows as new filings are published:

```csv
symbol,period_end,filed_date,shares_outstanding,current_debt_usd,long_debt_usd,source_url,notes
```

- **Units**: `shares_outstanding`, `current_debt_usd`, and `long_debt_usd` are absolute units (not millions).
- **Point-in-time integrity**: Supply rows covering both the latest completed session and 20 sessions prior. Filings older than 180 days from `period_end`, missing `https://` source URLs, or blank notes are rejected.
- **Model specification**: 1-year horizon, zero-payout Black–Scholes–Merton joint fit for `(V, σ_V)` against equity market cap and 60-session realized equity volatility; default barrier `D = current_debt + 0.5 × long_debt`; physical DD uses `μ = 0` and risk-neutral `d2` uses FRED 1Y Treasury (`DGS1`).
- Use the **Validate CSV** button in the UI (or `POST /api/merton/validate`) to check schema and field validity before relying on rows.

---

## Repository Layout

```text
robertson-monitor/
├── dashboard.py                  # CLI entry point & compatibility facade
├── robertson_monitor/
│   ├── config.py                 # Series definitions, thresholds, TTLs
│   ├── calendar_utils.py         # NYSE session calendar & age helpers
│   ├── fetchers.py               # FRED, Yahoo Finance, iRates & Treasury fetchers
│   ├── analytics.py              # Vol metrics, Merton solver, Gate A–F engine
│   ├── engine.py                 # Thread-safe TTL cache & concurrent scanner
│   ├── server.py                 # Local HTTP server & JSON REST endpoints
│   └── static/                   # Zero-dependency dashboard UI (HTML/CSS/JS)
├── issuer_inputs.csv             # Audited Merton inputs (headers only)
├── test_dashboard.py             # Deterministic unit & integration test suite
├── start-windows.bat             # One-click Windows launcher
├── start-mac-linux.sh            # One-click macOS/Linux launcher
├── requirements.txt
├── pyproject.toml
└── .github/workflows/ci.yml      # Cross-platform Python CI matrix
```

---

## Testing

```bash
python -m unittest -v test_dashboard.py
```

All tests are deterministic, offline-safe, and run automatically via GitHub Actions across Python 3.11–3.13 on Linux and Windows.

---

## Disclaimer

This software is a personal research dashboard. Thresholds are heuristic and not backtested investment rules. Nothing in this repository constitutes investment advice, a trading signal, or a solicitation.
