"""Configuration constants for Robertson Monitor."""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "4.0.0"
ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
ISSUER_INPUTS_PATH = ROOT / "issuer_inputs.csv"

DEFAULT_USER_AGENT = os.environ.get(
    "ROBERTSON_USER_AGENT",
    f"Mozilla/5.0 (compatible; RobertsonMonitor/{VERSION}; +https://github.com/21e8-miner/robertson-monitor)",
)

NY_TZ = ZoneInfo("America/New_York")

# ICE BofA OAS series via FRED (quoted in percentage points; converted to bp * 100)
CREDIT_SERIES: dict[str, str] = {
    "BB": "BAMLH0A1HYBB",
    "HY": "BAMLH0A0HYM2",
    "BBB": "BAMLC0A4CBBB",
    "AA": "BAMLC0A2CAA",
}

# Macro & rate series via FRED
MACRO_SERIES: dict[str, str] = {
    "Claims": "IC4WSA",
    "Continuing": "CC4WSA",
    "Payrolls": "PAYEMS",
    "Hours": "AWHAE",
    "Sahm": "SAHMREALTIME",
    "CPI": "CPIAUCNS",
    "PCEPI": "PCEPI",
    "Pay index": "CES0500000017",
    "Labor force": "CLF16OV",
    "Unemployment": "UNRATE",
    "Participation": "CIVPART",
    "1Y Treasury": "DGS1",
}

# Supplementary labor-market series displayed as context (excluded from Gate F)
LABOR_CONTEXT_META: list[tuple[str, str, str]] = [
    ("Unemployment", "Unemployment rate (U-3)", "%"),
    ("Participation", "Labor force participation", "%"),
    ("Labor force", "Civilian labor force", "k"),
    ("Pay index", "Aggregate weekly payrolls index", "idx"),
]

# Equity & options universe
BENCHMARK_SYMBOLS: list[str] = ["QQQ", "SOXX", "NVDA", "IWM", "SPY"]
VOL_INDEX_SYMBOLS: list[str] = ["^VIX", "^VXN"]
AI_BASKET: list[str] = ["CRWV", "IREN", "NBIS", "APLD", "ORCL"]
CREDIT_ETF_SYMBOLS: list[str] = ["HYG", "LQD"]
EQUITY_SYMBOLS: list[str] = BENCHMARK_SYMBOLS + VOL_INDEX_SYMBOLS + AI_BASKET
OPTIONS_SYMBOLS: list[str] = BENCHMARK_SYMBOLS + AI_BASKET + CREDIT_ETF_SYMBOLS

SYMBOL_GROUPS: dict[str, str] = {
    **{s: "benchmark" for s in BENCHMARK_SYMBOLS},
    **{s: "volatility" for s in VOL_INDEX_SYMBOLS},
    **{s: "ai" for s in AI_BASKET},
    **{s: "credit_etf" for s in CREDIT_ETF_SYMBOLS},
    "AI basket": "ai",
}

# Public single-name 5Y CDS transaction aggregations (iRates / SEC SBS via DTCC)
CDS_ISSUERS: dict[str, str] = {
    "CRWV": "coreweave",
    "ORCL": "oracle",
    "MSFT": "microsoft",
    "GOOGL": "alphabet",
    "AMZN": "amazon",
    "META": "meta",
    "NVDA": "nvidia",
}

CDS_AI_ISSUERS: tuple[str, ...] = ("CRWV", "ORCL")
CDS_HYPERSCALER_ISSUERS: tuple[str, ...] = ("MSFT", "GOOGL", "AMZN", "META", "NVDA")
UNCONFIGURED_CDS_ISSUERS: tuple[str, ...] = ("NBIS", "IREN", "APLD")

# Reference-entity match tokens for DTCC SEC SBS public dissemination fallback
CDS_DTCC_PATTERNS: dict[str, tuple[str, ...]] = {
    "coreweave": ("COREWEAVE",),
    "oracle": ("ORACLE",),
    "microsoft": ("MICROSOFT",),
    "alphabet": ("ALPHABET", "GOOGLE"),
    "amazon": ("AMAZON",),
    "meta": ("META PLATFORMS",),
    "nvidia": ("NVIDIA",),
}

DTCC_SEC_CREDITS_URL_TEMPLATE = (
    "https://kgc0418-tdw-data-0.s3.amazonaws.com/sec/eod/SEC_CUMULATIVE_CREDITS_{date}.zip"
)
DTCC_SEC_DASHBOARD_URL = "https://pddata.dtcc.com/ppd/secdashboard"
CBOE_INDEX_CSV_URLS: dict[str, str] = {
    "^VIX": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
    "^VXN": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VXN_History.csv",
}
MOONTOWER_COCKPIT_URL = "https://api.moontower.ai/v1/cockpit"
MOONTOWER_DOCS_URL = "https://api.moontower.ai/docs"

TREASURY_TAX_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
    "v1/accounting/dts/deposits_withdrawals_operating_cash"
)
TREASURY_DATASET_URL = (
    "https://fiscaldata.treasury.gov/datasets/daily-treasury-statement/"
)

# Refresh cache TTLs (seconds)
TTL_CREDIT = 900
TTL_RATE = 900
TTL_EQUITY = 120
TTL_CDS = 300
TTL_MACRO = 3600
TTL_TAX = 3600
TTL_OPTIONS = 900

# Minimum interval (seconds) between forced cache-bypass refreshes
FORCE_REFRESH_COOLDOWN = 15

# Audited Merton issuer CSV schema
ISSUER_INPUT_COLUMNS: tuple[str, ...] = (
    "symbol",
    "period_end",
    "filed_date",
    "shares_outstanding",
    "current_debt_usd",
    "long_debt_usd",
    "source_url",
    "notes",
)
