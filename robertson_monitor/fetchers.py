"""Public market and macro data fetchers for Robertson Monitor.

All outbound requests use the configured user-agent string and never
fabricate or substitute missing market observations.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta
import io
import math
import os
import re
from threading import Lock
import time
from typing import Any
import zipfile

from bs4 import BeautifulSoup
import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .calendar_utils import completed_session, iso_date, now_ny, session_age, trading_sessions
from .config import (
    CBOE_INDEX_CSV_URLS,
    CDS_DTCC_PATTERNS,
    DEFAULT_USER_AGENT,
    DTCC_SEC_CREDITS_URL_TEMPLATE,
    DTCC_SEC_DASHBOARD_URL,
    MOONTOWER_COCKPIT_URL,
    NY_TZ,
    OPTIONS_SYMBOLS,
    TREASURY_TAX_URL,
    TTL_CDS,
)

_UA_LOCK = Lock()
_USER_AGENT = DEFAULT_USER_AGENT


def set_user_agent(user_agent: str) -> None:
    """Update the User-Agent header used for all outbound HTTP requests."""
    global _USER_AGENT
    cleaned = user_agent.strip()
    if not cleaned:
        raise ValueError("User-Agent must be a non-empty string")
    with _UA_LOCK:
        _USER_AGENT = cleaned


def get_user_agent() -> str:
    """Return the configured outbound User-Agent header."""
    with _UA_LOCK:
        return _USER_AGENT


def _build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        status=2,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


_SESSION = _build_session()


def _rounded(val: Any, digits: int = 4) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return round(num, digits) if np.isfinite(num) else None


def http_get(url: str, timeout: int = 15, **params: Any) -> requests.Response:
    """Perform an HTTP GET using the shared session and configured User-Agent."""
    headers = {
        "User-Agent": get_user_agent(),
        "Accept": "*/*",
    }
    resp = _SESSION.get(url, params=params, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp


def fetch_fred(series_id: str) -> pd.Series:
    """Fetch a FRED time series via graph CSV with HTML data-table fallback."""
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv"
    today = now_ny().date()
    start = (today - timedelta(days=1100)).isoformat()

    try:
        resp = http_get(url, id=series_id, cosd=start)
        df = pd.read_csv(io.StringIO(resp.text))
        if df.shape[1] < 2:
            raise ValueError("unexpected FRED CSV shape")
        col = series_id if series_id in df.columns else df.columns[1]
        series = (
            pd.Series(
                pd.to_numeric(df[col], errors="coerce").values,
                index=pd.to_datetime(df.iloc[:, 0], errors="coerce"),
            )
            .dropna()
            .sort_index()
        )
        series = series[series.index.notna()]
        if series.empty:
            raise ValueError("empty FRED series")
    except (requests.RequestException, ValueError, KeyError, IndexError):
        # FRED table page provides a second public path when graph CSV fails.
        fallback_url = f"https://fred.stlouisfed.org/data/{series_id}"
        soup = BeautifulSoup(http_get(fallback_url).text, "html.parser")
        matches = re.findall(
            r"(?m)^\s*(\d{4}-\d{2}-\d{2})\s+([-+]?(?:\d+(?:\.\d+)?|\.\d+))\s*$",
            soup.get_text(),
        )
        if not matches:
            for tr in soup.find_all("tr"):
                cols = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
                if (
                    len(cols) == 2
                    and re.fullmatch(r"\d{4}-\d{2}-\d{2}", cols[0])
                    and re.fullmatch(r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)", cols[1])
                ):
                    matches.append((cols[0], cols[1]))
        if not matches:
            raise ValueError(f"no dated FRED observations in fallback table for {series_id}")
        series = pd.Series(
            [float(v) for _, v in matches],
            index=pd.to_datetime([d for d, _ in matches]),
        ).sort_index()

    series = series.loc[start : today.isoformat()]
    if series.empty:
        raise ValueError(f"no recent FRED observations for {series_id}")
    return series[~series.index.duplicated(keep="last")]


def fetch_cboe_index(symbol: str) -> pd.DataFrame | None:
    """Fetch official daily OHLC history from CBOE CDN for ^VIX or ^VXN."""
    csv_url = CBOE_INDEX_CSV_URLS.get(symbol)
    if not csv_url:
        return None
    resp = http_get(csv_url, timeout=15)
    df = pd.read_csv(io.StringIO(resp.text))
    df.columns = [c.strip().lower() for c in df.columns]
    if not {"date", "open", "high", "low", "close"}.issubset(df.columns):
        return None
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.normalize()
    df = df.dropna(subset=["date"]).set_index("date")[["open", "high", "low", "close"]]
    df = df.apply(pd.to_numeric, errors="coerce").dropna()
    df = df[
        (df > 0).all(axis=1)
        & (df["high"] >= df[["open", "close", "low"]].max(axis=1))
        & (df["low"] <= df[["open", "close", "high"]].min(axis=1))
    ]
    df = df[~df.index.duplicated(keep="last")].sort_index()
    cutoff = pd.Timestamp(now_ny().date() - timedelta(days=760))
    return df.loc[df.index >= cutoff]


def fetch_yahoo_price(symbol: str) -> dict[str, Any]:
    """Fetch 2-year daily split-adjusted OHLC bars and regular quote from Yahoo Finance.

    For CBOE volatility indices (^VIX, ^VXN), merges/falls back to official CBOE
    daily history CSV whenever Yahoo's latest completed bar is missing or NaN.
    """
    last_error: Exception | None = None
    encoded = requests.utils.quote(symbol, safe="")
    comp = completed_session()
    yahoo_result: dict[str, Any] | None = None

    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            url = f"https://{host}/v8/finance/chart/{encoded}"
            payload = http_get(
                url,
                range="2y",
                interval="1d",
                events="div,splits",
            ).json()
            chart = payload.get("chart") or {}
            if chart.get("error"):
                err_desc = chart["error"].get("description") or str(chart["error"])
                raise ValueError(f"Yahoo chart error: {err_desc}")
            results = chart.get("result") or []
            if not results:
                raise ValueError("empty Yahoo chart result")
            entry = results[0]

            timestamps = entry.get("timestamp")
            if not timestamps:
                raise ValueError("missing Yahoo timestamps")

            idx = (
                pd.to_datetime(timestamps, unit="s", utc=True)
                .tz_convert(NY_TZ)
                .tz_localize(None)
                .normalize()
            )
            quote_block = (entry.get("indicators") or {}).get("quote", [{}])[0]
            df = pd.DataFrame(
                {k: pd.to_numeric(quote_block.get(k), errors="coerce") for k in ("open", "high", "low", "close")},
                index=idx,
            ).dropna()

            df = df[
                (df > 0).all(axis=1)
                & (df["high"] >= df[["open", "close", "low"]].max(axis=1))
                & (df["low"] <= df[["open", "close", "high"]].min(axis=1))
            ]
            df = df[~df.index.duplicated(keep="last")].sort_index()

            meta = entry.get("meta") or {}
            qt = meta.get("regularMarketTime")
            quote = {
                "value": _rounded(meta.get("regularMarketPrice"), 4),
                "time": datetime.fromtimestamp(qt, NY_TZ).isoformat() if qt else None,
            }
            yahoo_result = {
                "bars": df,
                "quote": quote,
                "source": url,
                "history": f"https://finance.yahoo.com/quote/{encoded}/history/",
            }
            break
        except Exception as exc:
            last_error = exc

    if yahoo_result is not None:
        df = yahoo_result["bars"]
        quote = yahoo_result["quote"]
        source_url = yahoo_result["source"]
        history_url = yahoo_result["history"]
    else:
        df = pd.DataFrame(columns=["open", "high", "low", "close"])
        quote = None
        source_url = ""
        history_url = f"https://finance.yahoo.com/quote/{encoded}/history/"

    if symbol in CBOE_INDEX_CSV_URLS and (df.empty or df.index.max() < comp):
        try:
            cboe_df = fetch_cboe_index(symbol)
            if cboe_df is not None and not cboe_df.empty:
                if df.empty:
                    df = cboe_df
                    source_url = CBOE_INDEX_CSV_URLS[symbol]
                    history_url = CBOE_INDEX_CSV_URLS[symbol]
                else:
                    df = cboe_df.combine_first(df).sort_index()
        except Exception:
            if df.empty and last_error is not None:
                raise RuntimeError(str(last_error))

    if df.empty:
        raise RuntimeError(str(last_error) if last_error else f"no valid OHLC bars for {symbol}")

    valid_sessions = trading_sessions(df.index.min(), comp)
    df = df.loc[df.index.intersection(valid_sessions)]
    if len(df) < 2:
        raise ValueError("insufficient valid completed bars")

    expected = trading_sessions(df.index.min(), df.index.max())
    missing = expected.difference(df.index)
    gap_truncated_after: str | None = None
    if len(missing):
        # Keep only the contiguous tail so missing sessions never enter multi-session returns.
        gap_truncated_after = iso_date(missing[-1])
        df = df.loc[df.index > missing[-1]]
    if len(df) < 2:
        raise ValueError("insufficient contiguous completed bars")

    # Yahoo historical OHLC is split-adjusted; no dividend adjustment is applied to OHLC.
    return {
        "bars": df,
        "quote": quote,
        "source": source_url,
        "history": history_url,
        "gap_truncated_after": gap_truncated_after,
    }


_DTCC_BATCH_LOCK = Lock()
_DTCC_BATCH_CACHE: tuple[float, dict[str, dict[str, tuple[float, int]]]] | None = None


def _prev_imm_date(trade_date: date) -> date:
    """Return the most recent quarterly IMM coupon date (Mar/Jun/Sep/Dec 20) <= trade_date."""
    candidates = [
        date(year, month, 20)
        for year in (trade_date.year - 1, trade_date.year)
        for month in (3, 6, 9, 12)
        if date(year, month, 20) <= trade_date
    ]
    return max(candidates)


def _isda_par_spread_bp(
    cash_upfront_frac: float,
    coupon: float,
    trade_date: date,
    exp_date: date,
    r: float = 0.045,
    recovery: float = 0.40,
) -> float:
    """Invert the standard flat-hazard ISDA SNAC upfront equation for 5Y par spread (bp)."""
    # Under ISDA SNAC, the full coupon is paid at the next IMM date and accrued is rebated
    # at settlement, so cash upfront closely matches the continuous-coupon PV difference.
    tenor = (exp_date - trade_date).days / 365.25
    if tenor <= 0:
        raise ValueError("non-positive CDS tenor")

    def pv_upfront(spread: float) -> float:
        lam = max(spread, 1e-6) / (1.0 - recovery)
        rl = r + lam
        rpv01 = (1.0 - math.exp(-rl * tenor)) / rl
        return (spread - coupon) * rpv01

    lo, hi = 0.0001, 2.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if pv_upfront(mid) < cash_upfront_frac:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi) * 10000.0


def _parse_irates_csv(csv_text: str, slug: str) -> dict[str, Any]:
    """Parse an official iRates single-name CSV download."""
    data_lines = [line for line in csv_text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if len(data_lines) < 2:
        raise ValueError(f"empty iRates CSV for {slug}")

    reader = csv.DictReader(data_lines)
    rows_by_date: dict[str, tuple[float, int | None]] = {}
    for row in reader:
        dt = (row.get("date") or "").strip()
        bp_s = (row.get("cds_5y_bp") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dt) or not bp_s:
            continue
        try:
            bp = float(bp_s.replace(",", ""))
        except ValueError:
            continue
        if not np.isfinite(bp) or bp <= 0:
            continue
        prints_s = (row.get("cds_prints") or "").strip()
        prints_val: int | None = None
        if prints_s:
            try:
                prints_val = int(float(prints_s.replace(",", "")))
            except ValueError:
                prints_val = None
        rows_by_date[dt] = (bp, prints_val)

    if not rows_by_date:
        raise ValueError(f"no dated five-year transaction rows in iRates CSV for {slug}")

    ordered_dates = sorted(rows_by_date)
    series = [(dt, rows_by_date[dt][0]) for dt in ordered_dates]
    latest_date, latest_val = series[-1]
    prev_date = series[-2][0] if len(series) > 1 else None
    change = _rounded(latest_val - series[-2][1], 2) if len(series) > 1 else None

    return {
        "date": latest_date,
        "value": _rounded(latest_val, 2),
        "change": change,
        "previous_date": prev_date,
        "prints": rows_by_date[latest_date][1],
        "source": f"https://irates.today/name/{slug}.html",
        "series": series,
        "note": "Transaction-derived (iRates / DTCC SEC SBS tape), not dealer mark; exact publication lag and seniority unverified",
    }


def _parse_irates_html(html_text: str, slug: str) -> dict[str, Any]:
    """Parse an iRates HTML issuer page table."""
    url = f"https://irates.today/name/{slug}.html"
    soup = BeautifulSoup(html_text, "html.parser")
    rows: list[tuple[str, float]] = []

    for table in soup.find_all("table"):
        if "5y CDS" not in table.get_text(" ", strip=True):
            continue
        for tr in table.find_all("tr"):
            cells = [x.get_text(" ", strip=True) for x in tr.find_all("td")]
            if (
                len(cells) >= 2
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[0])
                and re.fullmatch(r"[\d,.]+", cells[1])
            ):
                rows.append((cells[0], float(cells[1].replace(",", ""))))

    if not rows:
        raise ValueError(f"no dated five-year transaction rows found for {slug}")

    rows = sorted(dict(rows).items())
    latest_date, latest_val = rows[-1]
    prev_date = rows[-2][0] if len(rows) > 1 else None
    change = _rounded(latest_val - rows[-2][1], 2) if len(rows) > 1 else None

    text = soup.get_text(" ", strip=True)
    prints_match = re.search(r"on\s+([\d,]+)\s+five-year prints", text, re.I)
    summary_date = re.search(r"last traded at .+? on (\d{1,2} \w+ \d{4})", text, re.I)
    prints: int | None = None
    if prints_match and summary_date:
        try:
            if iso_date(pd.to_datetime(summary_date.group(1))) == latest_date:
                prints = int(prints_match.group(1).replace(",", ""))
        except ValueError:
            prints = None

    return {
        "date": latest_date,
        "value": _rounded(latest_val, 2),
        "change": change,
        "previous_date": prev_date,
        "prints": prints,
        "source": url,
        "series": rows,
        "note": "Transaction-derived (iRates / DTCC SEC SBS tape), not dealer mark; exact publication lag and seniority unverified",
    }


def _parse_dtcc_day_csv(csv_text: str, trade_date_str: str) -> dict[str, tuple[float, int]]:
    """Extract 5Y senior corporate single-name CDS spreads for configured slugs from one DTCC SEC SBS CSV."""
    trade_dt = date.fromisoformat(trade_date_str)
    reader = csv.DictReader(io.StringIO(csv_text))
    by_slug_spreads: dict[str, list[float]] = {slug: [] for slug in CDS_DTCC_PATTERNS}
    by_slug_ufro: dict[str, list[float]] = {slug: [] for slug in CDS_DTCC_PATTERNS}
    by_slug_5y_prints: dict[str, int] = {slug: 0 for slug in CDS_DTCC_PATTERNS}

    for row in reader:
        if (row.get("Action type") or "").strip().upper() != "NEWT":
            continue
        if (row.get("Event type") or "").strip().upper() != "TRAD":
            continue
        if (row.get("Package indicator") or "").strip().upper() == "TRUE":
            continue
        if (row.get("Non-standardized term indicator") or "").strip().upper() == "TRUE":
            continue
        ccy = (row.get("Notional currency-Leg 1") or "").strip().upper()
        if ccy and ccy != "USD":
            continue
        fisn = (row.get("UPI FISN") or "").strip().upper()
        if "CDS" not in fisn or "SN" not in fisn:
            continue

        underlier = (
            (row.get("Underlying Asset Name") or "") + " " + (row.get("UPI Underlier Name") or "")
        ).upper()
        matched_slug: str | None = None
        for slug, patterns in CDS_DTCC_PATTERNS.items():
            if any(pat in underlier for pat in patterns):
                matched_slug = slug
                break
        if matched_slug is None:
            continue

        exp_str = (row.get("Expiration Date") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp_str):
            continue
        try:
            exp_dt = date.fromisoformat(exp_str)
        except ValueError:
            continue
        tenor_years = (exp_dt - trade_dt).days / 365.25
        if not (4.5 <= tenor_years <= 5.5):
            continue

        by_slug_5y_prints[matched_slug] += 1

        spread_s = (row.get("Spread-Leg 1") or "").strip()
        if spread_s:
            try:
                raw_sp = float(spread_s.replace(",", ""))
                notation = (row.get("Spread notation-Leg 1") or "").strip()
                sp_bp = raw_sp if (notation == "4" and raw_sp >= 1.0) else raw_sp * 10000.0
                if 5.0 <= sp_bp <= 5000.0:
                    by_slug_spreads[matched_slug].append(sp_bp)
            except ValueError:
                pass
            continue

        if (row.get("Other payment type") or "").strip().upper() == "UFRO":
            not_s = (row.get("Notional amount-Leg 1") or "").strip()
            cpn_s = (row.get("Fixed rate-Leg 1") or "").strip()
            uf_s = (row.get("Other payment amount") or "").strip()
            # Only convert uncapped 500bp HY upfronts where payment direction is unambiguous.
            if not_s and not not_s.endswith("+") and cpn_s and uf_s:
                try:
                    notional = float(not_s.replace(",", ""))
                    coupon = float(cpn_s)
                    upfront = float(uf_s.replace(",", ""))
                    if notional > 0 and coupon >= 0.045 and (upfront / notional) >= 0.05:
                        sp_bp = _isda_par_spread_bp(upfront / notional, coupon, trade_dt, exp_dt)
                        if 50.0 <= sp_bp <= 5000.0:
                            by_slug_ufro[matched_slug].append(sp_bp)
                except ValueError:
                    pass

    out: dict[str, tuple[float, int]] = {}
    for slug in CDS_DTCC_PATTERNS:
        vals = by_slug_spreads[slug] or by_slug_ufro[slug]
        if vals:
            out[slug] = (round(float(np.median(vals)), 2), by_slug_5y_prints[slug])
    return out


def _fetch_dtcc_window(lookback_sessions: int = 45) -> dict[str, dict[str, tuple[float, int]]]:
    """Fetch and parse recent DTCC SEC SBS EOD credit archives once across all CDS issuers."""
    global _DTCC_BATCH_CACHE
    now_ts = time.time()
    with _DTCC_BATCH_LOCK:
        if _DTCC_BATCH_CACHE is not None and (now_ts - _DTCC_BATCH_CACHE[0]) < TTL_CDS:
            return _DTCC_BATCH_CACHE[1]

        comp = completed_session()
        start = comp - pd.Timedelta(days=int(lookback_sessions * 1.7) + 10)
        sessions_list = [iso_date(dt) for dt in trading_sessions(start, comp)[-lookback_sessions:]]

        def _fetch_one(dstr: str) -> tuple[str, dict[str, tuple[float, int]]]:
            url = DTCC_SEC_CREDITS_URL_TEMPLATE.format(date=dstr.replace("-", "_"))
            try:
                resp = http_get(url, timeout=15)
                with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                    names = zf.namelist()
                    if not names:
                        return dstr, {}
                    with zf.open(names[0]) as fh:
                        csv_text = fh.read().decode("utf-8-sig", errors="replace")
                return dstr, _parse_dtcc_day_csv(csv_text, dstr)
            except Exception:
                return dstr, {}

        by_slug: dict[str, dict[str, tuple[float, int]]] = {slug: {} for slug in CDS_DTCC_PATTERNS}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for dstr, parsed in pool.map(_fetch_one, sessions_list):
                for slug, entry in parsed.items():
                    by_slug[slug][dstr] = entry

        _DTCC_BATCH_CACHE = (time.time(), by_slug)
        return by_slug


def fetch_cds_dtcc(slug: str) -> dict[str, Any]:
    """Fetch single-name 5Y CDS observations directly from DTCC SEC SBS public dissemination."""
    if slug not in CDS_DTCC_PATTERNS:
        raise ValueError(f"no DTCC reference-entity pattern configured for {slug}")
    window = _fetch_dtcc_window()
    dated = window.get(slug) or {}
    if not dated:
        raise ValueError(f"no recent 5Y SEC SBS prints found on DTCC for {slug}")

    ordered_dates = sorted(dated)
    series = [(dt, dated[dt][0]) for dt in ordered_dates]
    latest_date, latest_val = series[-1]
    prev_date = series[-2][0] if len(series) > 1 else None
    change = _rounded(latest_val - series[-2][1], 2) if len(series) > 1 else None

    return {
        "date": latest_date,
        "value": _rounded(latest_val, 2),
        "change": change,
        "previous_date": prev_date,
        "prints": dated[latest_date][1],
        "source": DTCC_SEC_DASHBOARD_URL,
        "series": series,
        "note": "Transaction-derived directly from DTCC SEC SBS public dissemination (5Y senior corporate prints), not dealer mark",
    }


def fetch_cds(slug: str) -> dict[str, Any]:
    """Fetch public 5Y CDS transaction-derived observations (iRates CSV/HTML with DTCC SEC SBS fallback).

    If iRates succeeds but its latest print is stale (>2 sessions old), checks DTCC SEC SBS
    direct prints and appends any newer verified observations.
    """
    last_error: Exception | None = None
    primary: dict[str, Any] | None = None

    try:
        csv_url = f"https://irates.today/name/{slug}.csv"
        primary = _parse_irates_csv(http_get(csv_url).text, slug)
    except Exception as exc:
        last_error = exc

    if primary is None:
        try:
            html_url = f"https://irates.today/name/{slug}.html"
            primary = _parse_irates_html(http_get(html_url).text, slug)
        except Exception as exc:
            last_error = exc

    if primary is not None:
        if session_age(primary["date"]) > 2:
            try:
                dtcc = fetch_cds_dtcc(slug)
                if dtcc["date"] > primary["date"]:
                    merged = dict(primary["series"])
                    for dt_str, val in dtcc["series"]:
                        if dt_str > primary["date"]:
                            merged[dt_str] = val
                    ordered = sorted(merged.items())
                    latest_date, latest_val = ordered[-1]
                    prev_date = ordered[-2][0] if len(ordered) > 1 else None
                    return {
                        "date": latest_date,
                        "value": _rounded(latest_val, 2),
                        "change": _rounded(latest_val - ordered[-2][1], 2) if len(ordered) > 1 else None,
                        "previous_date": prev_date,
                        "prints": dtcc.get("prints"),
                        "source": dtcc["source"],
                        "series": ordered,
                        "note": dtcc["note"],
                    }
            except Exception:
                pass
        return primary

    try:
        return fetch_cds_dtcc(slug)
    except Exception as exc:
        raise RuntimeError(f"iRates failed ({last_error}); DTCC fallback failed ({exc})") from exc


def fetch_treasury_withholding() -> pd.Series:
    """Fetch daily Federal Withheld Individual/FICA tax deposits from Treasury Fiscal Data."""
    start = (now_ny().date() - timedelta(days=520)).isoformat()
    params = {
        "filter": (
            f"record_date:gte:{start},"
            "transaction_catg:eq:Taxes - Withheld Individual/FICA,"
            "transaction_type:eq:Deposits"
        ),
        "fields": "record_date,transaction_catg,transaction_type,transaction_today_amt",
        "sort": "record_date",
        "page[size]": 10000,
    }
    payload = http_get(TREASURY_TAX_URL, **params).json()
    records = payload.get("data") or []
    df = pd.DataFrame(records)
    total_pages = int(payload.get("meta", {}).get("total-pages", 1))
    if df.empty or total_pages != 1:
        raise ValueError("missing or multi-page incomplete Treasury response")
    if df["record_date"].duplicated().any():
        raise ValueError("duplicate tax dates; verify category/account before aggregating")
    if not (df["transaction_catg"] == "Taxes - Withheld Individual/FICA").all():
        raise ValueError("unexpected Treasury transaction category")

    series = pd.Series(
        pd.to_numeric(df["transaction_today_amt"], errors="raise").values,
        index=pd.to_datetime(df["record_date"]),
    ).sort_index()
    return series


def get_moontower_api_key() -> str | None:
    """Return the optional Moontower API key from the environment, or None if unset."""
    key = os.environ.get("MOONTOWER_API_KEY", "").strip()
    return key or None


_MOONTOWER_NUMERIC_COLS: tuple[str, ...] = (
    "close",
    "iv_10d",
    "iv_30d",
    "iv_90d",
    "iv_6m",
    "iv_10d_daily_change",
    "iv_30d_daily_change",
    "iv_30d_weekly_change",
    "iv_30d_monthly_change",
    "term_structure_30d_10d",
    "term_structure_90d_30d",
    "rv_7d",
    "rv_30d",
    "rv_90d",
    "vrp_weekly",
    "vrp_monthly",
    "vrp_quarterly",
)


def parse_moontower_cockpit(payload: dict[str, Any]) -> dict[str, pd.DataFrame]:
    """Parse a Moontower /v1/cockpit JSON response into per-ticker DataFrames indexed by date."""
    records = payload.get("data") or []
    if not isinstance(records, list) or not records:
        raise ValueError("empty Moontower cockpit response")

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in records:
        ticker = str(row.get("ticker") or "").strip().upper()
        dt = str(row.get("date") or "").strip()
        if not ticker or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dt):
            continue
        grouped.setdefault(ticker, []).append(row)

    out: dict[str, pd.DataFrame] = {}
    for ticker, rows in grouped.items():
        df = pd.DataFrame(rows)
        idx = pd.to_datetime(df["date"], errors="coerce")
        valid_mask = idx.notna()
        df = df.loc[valid_mask].copy()
        df.index = pd.DatetimeIndex(idx[valid_mask]).normalize()
        for col in _MOONTOWER_NUMERIC_COLS:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            else:
                df[col] = np.nan
        df = df[list(_MOONTOWER_NUMERIC_COLS)]
        df = df[~df.index.duplicated(keep="last")].sort_index()
        if not df.empty:
            out[ticker] = df

    if not out:
        raise ValueError("no valid dated rows in Moontower cockpit response")
    return out


def fetch_moontower_cockpit(
    symbols: list[str] | None = None,
    lookback_days: int = 140,
) -> dict[str, pd.DataFrame]:
    """Fetch batched options cockpit analytics (IV, term structure, VRP) from Moontower API."""
    api_key = get_moontower_api_key()
    if not api_key:
        raise RuntimeError("MOONTOWER_API_KEY not configured")

    tickers = symbols or OPTIONS_SYMBOLS
    start = (now_ny().date() - timedelta(days=lookback_days)).isoformat()
    headers = {
        "User-Agent": get_user_agent(),
        "Accept": "application/json",
        "X-API-Key": api_key,
    }
    params: list[tuple[str, str]] = [("ticker", sym) for sym in tickers]
    params.append(("start_date", start))

    resp = _SESSION.get(MOONTOWER_COCKPIT_URL, params=params, headers=headers, timeout=25)
    if resp.status_code in (401, 403):
        raise RuntimeError(f"Moontower authentication failed (HTTP {resp.status_code})")
    resp.raise_for_status()
    return parse_moontower_cockpit(resp.json())
