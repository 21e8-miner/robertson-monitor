"""Public market and macro data fetchers for Robertson Monitor.

All outbound requests use the configured user-agent string and never
fabricate or substitute missing market observations.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import io
import re
from threading import Lock
from typing import Any

from bs4 import BeautifulSoup
import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .calendar_utils import completed_session, iso_date, now_ny, trading_sessions
from .config import DEFAULT_USER_AGENT, NY_TZ, TREASURY_TAX_URL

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


def fetch_yahoo_price(symbol: str) -> dict[str, Any]:
    """Fetch 2-year daily split-adjusted OHLC bars and regular quote from Yahoo Finance."""
    last_error: Exception | None = None
    encoded = requests.utils.quote(symbol, safe="")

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
            if df.empty:
                raise ValueError("no valid OHLC bars after validation")

            comp = completed_session()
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
            meta = entry.get("meta") or {}
            qt = meta.get("regularMarketTime")
            quote = {
                "value": _rounded(meta.get("regularMarketPrice"), 4),
                "time": datetime.fromtimestamp(qt, NY_TZ).isoformat() if qt else None,
            }
            return {
                "bars": df,
                "quote": quote,
                "source": url,
                "history": f"https://finance.yahoo.com/quote/{encoded}/history/",
                "gap_truncated_after": gap_truncated_after,
            }
        except Exception as exc:
            last_error = exc

    raise RuntimeError(str(last_error) if last_error else f"failed to fetch {symbol}")


def fetch_cds(slug: str) -> dict[str, Any]:
    """Fetch public 5Y CDS transaction-derived observations from iRates (DTCC SBS tape)."""
    url = f"https://irates.today/name/{slug}.html"
    soup = BeautifulSoup(http_get(url).text, "html.parser")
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
        "note": "Transaction-derived, not dealer mark; exact publication lag and seniority unknown",
    }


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
