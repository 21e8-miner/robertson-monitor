"""Quantitative analytics, Merton structural solver, and Gate A–F logic."""

from __future__ import annotations

from datetime import date, datetime
import io
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
from pandas.tseries.holiday import USFederalHolidayCalendar
from pandas.tseries.offsets import CustomBusinessDay
from scipy.optimize import least_squares
from scipy.special import ndtr

from .calendar_utils import completed_session, iso_date, now_ny, session_age, trading_sessions
from .config import (
    AI_BASKET,
    CDS_ISSUERS,
    CREDIT_SERIES,
    EQUITY_SYMBOLS,
    ISSUER_INPUT_COLUMNS,
    ISSUER_INPUTS_PATH,
    LABOR_CONTEXT_META,
    MACRO_SERIES,
    MOONTOWER_DOCS_URL,
    OPTIONS_SYMBOLS,
    SYMBOL_GROUPS,
    TREASURY_DATASET_URL,
    UNCONFIGURED_CDS_ISSUERS,
)


def rounded(value: Any, digits: int = 2) -> float | None:
    """Round a finite numeric value, returning None for missing or non-finite values."""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return round(num, digits) if np.isfinite(num) else None


def status_label(flag: bool | None) -> str:
    """Map three-valued boolean logic to PASS / FAIL / UNKNOWN."""
    if flag is None:
        return "UNKNOWN"
    return "PASS" if bool(flag) else "FAIL"


def both(*values: bool | None) -> bool | None:
    """Kleene strong three-valued AND."""
    if any(v is not None and not bool(v) for v in values):
        return False
    if any(v is None for v in values):
        return None
    return True


def either(*values: bool | None) -> bool | None:
    """Kleene strong three-valued OR."""
    if any(v is not None and bool(v) for v in values):
        return True
    if any(v is None for v in values):
        return None
    return False


def series_tail(series: pd.Series, count: int = 90) -> list[list[Any]]:
    """Serialize the trailing observations of a pandas Series into [date, value] pairs."""
    out: list[list[Any]] = []
    for dt, val in series.dropna().tail(count).items():
        rval = rounded(val, 4)
        if rval is not None:
            out.append([iso_date(dt), rval])
    return out


def gate_entry(
    gate_id: str,
    name: str,
    flag: bool | None,
    detail: str,
    threshold: str = "",
) -> dict[str, Any]:
    """Build a structured Gate A–F record."""
    return {
        "id": gate_id,
        "name": name,
        "status": status_label(flag),
        "detail": detail,
        "threshold": threshold,
    }


def vol_metrics(df: pd.DataFrame) -> tuple[dict[str, Any], pd.Series, pd.Series | None]:
    """Compute realized volatility, Parkinson volatility, Residual Intensity, and gap share.

    Returns (summary_dict, rv20_series, parkinson20_series_or_None).
    """
    close = df["close"]
    log_ret = np.log(close / close.shift())
    rv = log_ret.rolling(20).std(ddof=1) * np.sqrt(252) * 100

    parkinson: pd.Series | None = None
    if "high" in df.columns and "low" in df.columns:
        parkinson = (
            np.sqrt(
                252
                * np.log(df["high"] / df["low"]).pow(2).rolling(20).mean()
                / (4 * np.log(2))
            )
            * 100
        )

    rv_valid = rv.dropna()
    baseline = float(rv.iloc[-61:-1].median()) if len(rv_valid) >= 61 and len(rv) >= 61 else None
    rv_latest = float(rv.iloc[-1]) if len(rv) and pd.notna(rv.iloc[-1]) else None

    out: dict[str, Any] = {
        "date": iso_date(close.index[-1]),
        "close": rounded(close.iloc[-1]),
        "r5": rounded((close.iloc[-1] / close.iloc[-6] - 1) * 100) if len(close) >= 6 else None,
        "r20": rounded((close.iloc[-1] / close.iloc[-21] - 1) * 100) if len(close) >= 21 else None,
        "rebound": rounded((close.iloc[-1] / close.iloc[-10:].min() - 1) * 100) if len(close) >= 10 else None,
        "rv": rounded(rv_latest),
        "baseline": rounded(baseline),
        "ratio": rounded(rv_latest / baseline, 4) if (rv_latest is not None and baseline and baseline > 0) else None,
        "park": None,
        "ri": None,
        "ri_rank": None,
        "ri_pass_days": None,
        "persistent": None,
        "overnight": None,
        "overnight_rank": None,
    }

    if parkinson is not None and "open" in df.columns:
        ri = rv - parkinson
        ranks: list[float] = []
        flags: list[bool] = []
        for idx_pos in range(max(0, len(ri) - 5), len(ri)):
            hist = ri.iloc[max(0, idx_pos - 252) : idx_pos].dropna()
            if len(hist) == 252 and pd.notna(ri.iloc[idx_pos]):
                rank = float((hist <= ri.iloc[idx_pos]).mean() * 100)
                ranks.append(rank)
                flags.append(bool(ri.iloc[idx_pos] > 0 and rank >= 90))

        overnight_var = np.log(df["open"] / close.shift()).pow(2).rolling(20).sum()
        intraday_var = np.log(close / df["open"]).pow(2).rolling(20).sum()
        total_var = overnight_var + intraday_var
        share = pd.Series(
            np.where(total_var > 0, 100.0 * overnight_var / total_var, np.nan),
            index=df.index,
        )
        share_hist = share.iloc[-253:-1].dropna()
        share_latest = share.iloc[-1]

        out.update(
            park=rounded(parkinson.iloc[-1]),
            ri=rounded(ri.iloc[-1]),
            ri_rank=rounded(ranks[-1]) if len(ranks) == 5 else None,
            ri_pass_days=int(sum(flags)) if len(flags) == 5 else None,
            persistent=bool(sum(flags) >= 3) if len(flags) == 5 else None,
            overnight=rounded(share_latest),
            overnight_rank=(
                rounded((share_hist <= share_latest).mean() * 100)
                if len(share_hist) == 252 and pd.notna(share_latest)
                else None
            ),
        )

    return out, rv, parkinson


def solve_merton(
    equity_value: float,
    debt_barrier: float,
    equity_vol: float,
    risk_free_rate: float,
) -> tuple[float, float, float, float]:
    """Jointly solve the 1-year Merton structural model for (V, sigma_V, DD, d2).

    Assumes T = 1 year, zero payout, physical drift mu = 0 for DD, and
    risk-neutral drift r for d2.
    """
    params = (equity_value, debt_barrier, equity_vol, risk_free_rate)
    if not all(np.isfinite(p) for p in params):
        raise ValueError("finite equity, barrier, volatility, and risk-free rate required")
    if equity_value <= 0 or debt_barrier <= 0 or equity_vol <= 0:
        raise ValueError("positive equity, barrier and volatility required")

    def residuals(log_x: np.ndarray) -> list[float]:
        asset_val, asset_vol = np.exp(log_x)
        d1 = (np.log(asset_val / debt_barrier) + risk_free_rate + 0.5 * asset_vol**2) / asset_vol
        d2 = d1 - asset_vol
        eq_res = (
            asset_val * ndtr(d1)
            - debt_barrier * np.exp(-risk_free_rate) * ndtr(d2)
            - equity_value
        ) / equity_value
        vol_res = (asset_val * ndtr(d1) * asset_vol / equity_value - equity_vol) / equity_vol
        return [float(eq_res), float(vol_res)]

    init = np.log(
        [
            equity_value + debt_barrier * np.exp(-risk_free_rate),
            max(1e-4, equity_vol * equity_value / (equity_value + debt_barrier)),
        ]
    )
    fit = least_squares(residuals, init, max_nfev=500)
    if not fit.success or float(np.linalg.norm(fit.fun)) > 1e-6:
        raise ValueError("Merton solution failed residual check")

    asset_val, asset_vol = np.exp(fit.x)
    dd = (np.log(asset_val / debt_barrier) - 0.5 * asset_vol**2) / asset_vol
    d2 = dd + risk_free_rate / asset_vol
    return float(asset_val), float(asset_vol), float(dd), float(d2)


def validate_issuer_inputs_df(df: pd.DataFrame) -> dict[str, Any]:
    """Validate an audited Merton issuer_inputs DataFrame without modifying it."""
    required = set(ISSUER_INPUT_COLUMNS)
    missing_cols = sorted(required - set(df.columns))
    if missing_cols:
        return {
            "ok": False,
            "total_rows": int(len(df)),
            "valid_rows": 0,
            "covered_symbols": [],
            "issues": [f"Missing required columns: {', '.join(missing_cols)}"],
        }

    issues: list[str] = []
    valid_rows = 0
    covered: set[str] = set()

    for idx, row in df.iterrows():
        row_num = int(idx) + 2  # CSV line number (header is line 1)
        sym = str(row.get("symbol", "")).strip().upper()
        row_errors: list[str] = []

        if sym not in AI_BASKET:
            row_errors.append(f"symbol '{sym}' not in AI basket ({', '.join(AI_BASKET)})")

        try:
            p_end = pd.Timestamp(row["period_end"])
            if pd.isna(p_end):
                raise ValueError
        except Exception:
            p_end = None
            row_errors.append("invalid period_end date")

        try:
            f_date = pd.Timestamp(row["filed_date"])
            if pd.isna(f_date):
                raise ValueError
        except Exception:
            f_date = None
            row_errors.append("invalid filed_date date")

        if p_end is not None and f_date is not None and f_date < p_end:
            row_errors.append("filed_date precedes period_end")

        try:
            shares = float(row["shares_outstanding"])
            if not np.isfinite(shares) or shares <= 0:
                raise ValueError
        except Exception:
            row_errors.append("shares_outstanding must be a positive number")

        for col in ("current_debt_usd", "long_debt_usd"):
            try:
                val = float(row[col])
                if not np.isfinite(val) or val < 0:
                    raise ValueError
            except Exception:
                row_errors.append(f"{col} must be a non-negative number")

        url = str(row.get("source_url", "")).strip()
        if not url.startswith("https://"):
            row_errors.append("source_url must start with https://")

        notes = str(row.get("notes", "")).strip()
        if not notes or notes.lower() == "nan":
            row_errors.append("notes must describe debt/share definitions")

        if row_errors:
            issues.append(f"Row {row_num} ({sym or 'blank'}): {'; '.join(row_errors)}")
        else:
            valid_rows += 1
            covered.add(sym)

    return {
        "ok": len(issues) == 0,
        "total_rows": int(len(df)),
        "valid_rows": valid_rows,
        "covered_symbols": sorted(covered),
        "issues": issues,
    }


def validate_issuer_inputs_csv(csv_text: str) -> dict[str, Any]:
    """Parse and validate CSV text against the audited Merton schema."""
    try:
        df = pd.read_csv(io.StringIO(csv_text))
    except Exception as exc:
        return {
            "ok": False,
            "total_rows": 0,
            "valid_rows": 0,
            "covered_symbols": [],
            "issues": [f"CSV parse error: {exc}"],
        }
    return validate_issuer_inputs_df(df)


def evaluate_merton_models(
    prices: dict[str, Any],
    rate: pd.Series | None,
    is_valid: Callable[[str], bool],
    csv_path: Path | None = None,
    as_of_completed: pd.Timestamp | None = None,
    options_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluate point-in-time Merton Distance-to-Default for audited AI issuers."""
    path = csv_path or ISSUER_INPUTS_PATH
    out: list[dict[str, Any]] = []
    validation: dict[str, Any] = {
        "exists": path.exists(),
        "ok": True,
        "total_rows": 0,
        "valid_rows": 0,
        "covered_symbols": [],
        "issues": [],
    }
    if not path.exists():
        return out, validation

    try:
        df = pd.read_csv(path)
    except Exception as exc:
        validation["ok"] = False
        validation["issues"] = [f"Failed to read issuer_inputs.csv: {exc}"]
        return [{"symbol": "Inputs", "error": validation["issues"][0]}], validation

    validation.update(validate_issuer_inputs_df(df))

    required = set(ISSUER_INPUT_COLUMNS)
    if not required.issubset(df.columns):
        return [{"symbol": "Inputs", "error": "issuer_inputs.csv missing required columns"}], validation

    if rate is None or not is_valid("1Y Treasury"):
        return out, validation

    df = df.copy()
    df["symbol"] = df["symbol"].astype(str).str.strip().str.upper()

    for ticker in AI_BASKET:
        if ticker not in prices or not is_valid(ticker):
            continue
        bars = prices[ticker]["bars"]
        close = bars["close"]
        rows = df[df["symbol"] == ticker]
        if len(close) < 81 or session_age(close.index[-1], as_of_completed) > 0 or rows.empty:
            continue

        try:
            vals = []
            for eval_date in (close.index[-21], close.index[-1]):
                filed_ts = pd.to_datetime(rows["filed_date"], errors="coerce")
                period_ts = pd.to_datetime(rows["period_end"], errors="coerce")
                eligible = rows[(filed_ts <= eval_date) & (period_ts <= eval_date)].copy()
                if eligible.empty:
                    raise ValueError(f"no eligible SEC filing on or before {iso_date(eval_date)}")
                eligible["_filed"] = pd.to_datetime(eligible["filed_date"])
                eligible["_period"] = pd.to_datetime(eligible["period_end"])
                row = eligible.sort_values(["_filed", "_period"]).iloc[-1]

                if (eval_date - pd.Timestamp(row["period_end"])).days > 180:
                    raise ValueError("stale filing (>180 days since period_end)")
                source_url = str(row.get("source_url", "")).strip()
                notes = str(row.get("notes", "")).strip()
                if not source_url.startswith("https://") or not notes or notes.lower() == "nan":
                    raise ValueError("unverified manual inputs (missing https:// source_url or notes)")

                shares = float(row["shares_outstanding"])
                cur_debt = float(row["current_debt_usd"])
                long_debt = float(row["long_debt_usd"])
                if not np.isfinite(shares) or shares <= 0:
                    raise ValueError("shares_outstanding invalid")
                if not (np.isfinite(cur_debt) and np.isfinite(long_debt)) or min(cur_debt, long_debt) < 0:
                    raise ValueError("debt inputs missing or negative")

                barrier = cur_debt + 0.5 * long_debt
                equity_val = float(close.loc[eval_date]) * shares
                log_rets = np.log(close.loc[:eval_date] / close.loc[:eval_date].shift()).dropna().tail(60)
                if len(log_rets) < 60:
                    raise ValueError("insufficient 60-session return history")
                sigma_e = float(log_rets.std(ddof=1) * np.sqrt(252))

                rates_sub = rate.loc[:eval_date]
                if rates_sub.empty:
                    raise ValueError("no 1Y Treasury rate available")
                rf = float(rates_sub.iloc[-1]) / 100.0
                if (
                    len(trading_sessions(rates_sub.index[-1] + pd.Timedelta(days=1), eval_date)) > 2
                    or (eval_date - rates_sub.index[-1]).days > 7
                ):
                    raise ValueError("1Y Treasury rate stale")

                vals.append(
                    (
                        solve_merton(equity_val, barrier, sigma_e, rf),
                        iso_date(eval_date),
                        source_url,
                        notes,
                        iso_date(row["period_end"]),
                        iso_date(row["filed_date"]),
                        equity_val,
                        barrier,
                        rf,
                    )
                )

            old, new = vals
            asset_val, asset_vol, dd, d2 = new[0]
            prior_dd = old[0][2]
            dd_iv: float | None = None
            iv6m_pct: float | None = None
            if options_data and ticker in options_data:
                opt_df = options_data[ticker]
                sub_opt = opt_df.loc[: pd.Timestamp(new[1])]["iv_6m"].dropna()
                if not sub_opt.empty:
                    iv6m = float(sub_opt.iloc[-1])
                    if np.isfinite(iv6m) and iv6m > 0:
                        iv6m_pct = rounded(iv6m * 100.0, 2)
                        try:
                            _, _, solved_dd_iv, _ = solve_merton(new[6], new[7], iv6m, new[8])
                            dd_iv = rounded(solved_dd_iv, 4)
                        except ValueError:
                            dd_iv = None
            out.append(
                {
                    "symbol": ticker,
                    "date": new[1],
                    "prior_date": old[1],
                    "V": rounded(asset_val / 1e9),
                    "asset_vol": rounded(asset_vol * 100),
                    "dd": rounded(dd, 4),
                    "dd_iv": dd_iv,
                    "iv6m": iv6m_pct,
                    "d2": rounded(d2, 4),
                    "prior_dd": rounded(prior_dd, 4),
                    "change": rounded(dd - prior_dd, 4),
                    "source": new[2],
                    "notes": new[3],
                    "period_end": new[4],
                    "filed_date": new[5],
                }
            )
        except (IndexError, ValueError, TypeError, KeyError) as exc:
            out.append({"symbol": ticker, "error": str(exc)})

    return out, validation


def compute_tax_metrics(
    tax: pd.Series | None,
    cpi: pd.Series | None,
    today: date | None = None,
    pce: pd.Series | None = None,
) -> dict[str, Any]:
    """Compute complete 13-week YoY nominal and deflated Federal withholding growth.

    Never extrapolates price indices. Prefers CPIAUCNS on the latest completed
    13-week window; if unreleased recent months or a missing historical CPI month
    (such as BLS's uncollected 2025-10 print) prevent deflation, steps back to
    the latest complete CPI-covered Saturday and falls back to FRED PCEPI when
    available. Unreleased CPI months for the nominal window are always reported.
    """
    if tax is None or tax.empty:
        return {}

    ref_day = pd.Timestamp(today or now_ny().date())
    latest_sat = ref_day - pd.Timedelta(days=(ref_day.weekday() - 5) % 7)
    if latest_sat == ref_day:
        latest_sat -= pd.Timedelta(days=7)

    business = CustomBusinessDay(calendar=USFederalHolidayCalendar())

    def extract_window(end_date: pd.Timestamp) -> pd.Series | None:
        idx = pd.date_range(end_date - pd.Timedelta(days=90), end_date, freq=business)
        if idx.empty or not idx.isin(tax.index).all():
            return None
        return tax.loc[idx]

    def deflate_window(
        window_series: pd.Series,
        price_index: pd.Series | None,
    ) -> tuple[float | None, list[str]]:
        if price_index is None or price_index.empty:
            return None, []
        month_idx = window_series.index.to_period("M").to_timestamp()
        defl = price_index.reindex(month_idx)
        missing = sorted(
            {
                iso_date(m)[:7]
                for m, val in zip(month_idx, defl.to_numpy())
                if not np.isfinite(val) or val <= 0
            }
        )
        arr = defl.to_numpy(dtype=float)
        if missing or not np.isfinite(arr).all() or not (arr > 0).all():
            return None, missing
        return float(np.sum(window_series.to_numpy(dtype=float) / arr)), []

    def try_real_pair(
        end_date: pd.Timestamp,
        price_index: pd.Series | None,
    ) -> tuple[float | None, list[str]]:
        cur_w = extract_window(end_date)
        pri_w = extract_window(end_date - pd.Timedelta(weeks=52))
        if cur_w is None or pri_w is None:
            return None, []
        real_cur, miss_cur = deflate_window(cur_w, price_index)
        real_prior, miss_prior = deflate_window(pri_w, price_index)
        missing = sorted(set(miss_cur + miss_prior))
        if real_cur is not None and real_prior is not None and real_prior > 0:
            return rounded((real_cur / real_prior - 1) * 100), missing
        return None, missing

    # Try latest completed Saturday; if Friday's DTS has not yet settled (e.g. weekend/Monday AM),
    # allow stepping back exactly one week to avoid blanking the metric between releases.
    chosen_end = latest_sat
    current = extract_window(chosen_end)
    if current is None:
        fallback_end = latest_sat - pd.Timedelta(days=7)
        fallback_current = extract_window(fallback_end)
        if fallback_current is not None:
            chosen_end = fallback_end
            current = fallback_current

    prior = extract_window(chosen_end - pd.Timedelta(weeks=52))

    out: dict[str, Any] = {
        "date": iso_date(chosen_end),
        "real_date": None,
        "deflator": None,
        "nominal": None,
        "real": None,
        "missing_cpi_months": [],
        "note": "Complete 13-week windows; prior window offset by 52 weeks.",
    }
    if current is None or prior is None or float(prior.sum()) <= 0:
        return out

    out["nominal"] = rounded((float(current.sum()) / float(prior.sum()) - 1) * 100)

    # Always report missing CPIAUCNS months on the latest nominal window for transparency.
    real_val, missing_cpi = try_real_pair(chosen_end, cpi)
    out["missing_cpi_months"] = missing_cpi
    if real_val is not None:
        out["real"] = real_val
        out["real_date"] = iso_date(chosen_end)
        out["deflator"] = "CPIAUCNS"
        return out

    # Try PCEPI on the latest nominal window before stepping back to a prior month.
    if pce is not None and not pce.empty:
        pce_val, _ = try_real_pair(chosen_end, pce)
        if pce_val is not None:
            out["real"] = pce_val
            out["real_date"] = iso_date(chosen_end)
            out["deflator"] = "PCEPI"
            return out

    # Step back weekly (up to 8 weeks, staying within monthly macro freshness) to find
    # the most recent complete 13-week window strictly covered by published inflation data.
    deflators: list[tuple[str, pd.Series | None]] = [("CPIAUCNS", cpi)]
    if pce is not None and not pce.empty:
        deflators.append(("PCEPI", pce))

    for defl_name, defl_series in deflators:
        if defl_series is None or defl_series.empty:
            continue
        for back_weeks in range(1, 9):
            cand_end = chosen_end - pd.Timedelta(weeks=back_weeks)
            val, _ = try_real_pair(cand_end, defl_series)
            if val is not None:
                out["real"] = val
                out["real_date"] = iso_date(cand_end)
                out["deflator"] = defl_name
                return out

    return out


def evaluate_snapshot(
    data: dict[str, Any],
    is_valid: Callable[[str], bool],
    retrieval_times: dict[str, str],
    errors: dict[str, str],
    cache_meta: dict[str, dict[str, Any]] | None = None,
    as_of: datetime | None = None,
    issuer_csv_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate Gates A–F, composite verdict, charts, and health metadata."""
    current_time = as_of or now_ny()
    comp = completed_session(current_time)

    out: dict[str, Any] = {
        "phase": "ready",
        "updated": current_time.isoformat(),
        "completed_session": iso_date(comp),
        "credit": [],
        "equity": [],
        "cds": [],
        "macro": [],
        "labor_context": [],
        "dd": [],
        "options": [],
        "options_summary": {
            "enabled": False,
            "count": 0,
            "inverted_count": 0,
            "ai_median_iv30": None,
            "date": None,
        },
        "gates": [],
        "charts": {},
        "errors": dict(errors),
        "cache_meta": cache_meta or {},
    }

    # --- 1. Credit spreads (ICE BofA OAS via FRED, percentage points -> bp) ---
    credit: dict[str, pd.Series] = {}
    for name, sid in CREDIT_SERIES.items():
        raw_series = data.get(name)
        if raw_series is None or raw_series.empty:
            continue
        valid_idx = trading_sessions(raw_series.index.min(), comp)
        series = raw_series.loc[raw_series.index.intersection(valid_idx)] * 100.0
        if series.empty:
            continue
        credit[name] = series
        latest = float(series.iloc[-1])
        age_sessions = session_age(series.index[-1], comp)
        out["credit"].append(
            {
                "name": name,
                "series_id": sid,
                "value": rounded(latest),
                "date": iso_date(series.index[-1]),
                "change5": rounded(latest - float(series.iloc[-6])) if len(series) >= 6 else None,
                "change20": rounded(latest - float(series.iloc[-21])) if len(series) >= 21 else None,
                "age": age_sessions,
                "stale": (not is_valid(name)) or age_sessions > 2,
                "source": f"https://fred.stlouisfed.org/series/{sid}",
            }
        )
        out["charts"][name] = series_tail(series, 90)

    # --- 2. Equities, Benchmarks, Vol Indices, and Equal-Weight AI Basket ---
    prices = {sym: data[sym] for sym in EQUITY_SYMBOLS if data.get(sym) is not None}
    metrics: dict[str, dict[str, Any]] = {}
    close_series_map: dict[str, pd.Series] = {}

    for sym, payload in prices.items():
        bars = payload["bars"]
        summary, rv, park = vol_metrics(bars)
        age_sessions = session_age(bars.index[-1], comp)
        summary.update(
            symbol=sym,
            group=SYMBOL_GROUPS.get(sym, "benchmark"),
            quote=payload.get("quote"),
            source=payload.get("history"),
            stale=(not is_valid(sym)) or age_sessions > 0,
            gap_truncated_after=payload.get("gap_truncated_after"),
        )
        metrics[sym] = summary
        close_series_map[sym] = bars["close"]
        out["charts"][sym] = series_tail(bars["close"], 90)
        if sym == "SOXX":
            out["charts"]["SOXX RV"] = series_tail(rv, 90)
            if park is not None:
                out["charts"]["SOXX RI"] = series_tail(rv - park, 90)

    if all(t in prices for t in AI_BASKET):
        joined = pd.concat(
            [prices[t]["bars"]["close"].rename(t) for t in AI_BASKET],
            axis=1,
            join="inner",
        ).dropna()
        basket_rets = joined.pct_change().dropna().mean(axis=1)
        basket_idx = (1.0 + basket_rets).cumprod() * 100.0
        if len(basket_idx) > 0:
            basket_idx = pd.concat([pd.Series([100.0], index=[joined.index[0]]), basket_idx])
            basket_summary, _, _ = vol_metrics(pd.DataFrame({"close": basket_idx}))
            basket_age = session_age(basket_idx.index[-1], comp)
            basket_summary.update(
                symbol="AI basket",
                group="ai",
                quote=None,
                source=None,
                stale=any(not is_valid(t) for t in AI_BASKET) or basket_age > 0,
                gap_truncated_after=None,
            )
            metrics["AI basket"] = basket_summary
            close_series_map["AI basket"] = basket_idx
            out["charts"]["AI basket"] = series_tail(basket_idx, 90)

    out["equity"] = list(metrics.values())

    # --- 3. Single-name 5Y CDS (diagnostic only) ---
    for ticker, slug in CDS_ISSUERS.items():
        key = f"CDS {ticker}"
        quote_cds = data.get(key)
        if quote_cds:
            age_sessions = session_age(quote_cds["date"], comp)
            out["cds"].append(
                {
                    **{k: v for k, v in quote_cds.items() if k != "series"},
                    "symbol": ticker,
                    "age": age_sessions,
                    "stale": (not is_valid(key)) or age_sessions > 2,
                }
            )
            out["charts"][key] = quote_cds["series"]
        else:
            out["cds"].append(
                {
                    "symbol": ticker,
                    "source": f"https://irates.today/name/{slug}.html",
                    "value": None,
                }
            )

    for ticker in UNCONFIGURED_CDS_ISSUERS:
        out["cds"].append(
            {
                "symbol": ticker,
                "value": None,
                "note": "No verified automated comparable CDS feed configured.",
            }
        )

    # --- 3b. Optional Moontower Options & Implied Vol Surface (diagnostic only) ---
    raw_options = data.get("Moontower options")
    options_valid = is_valid("Moontower options")
    options_map: dict[str, pd.DataFrame] = raw_options if isinstance(raw_options, dict) else {}
    if options_map:
        opt_rows: list[dict[str, Any]] = []
        ai_iv30_vals: list[float] = []
        latest_opt_dates: list[str] = []
        for sym in OPTIONS_SYMBOLS:
            df_opt = options_map.get(sym)
            if df_opt is None or df_opt.empty:
                continue
            df_opt = df_opt.loc[:comp]
            if df_opt.empty:
                continue
            last_row = df_opt.iloc[-1]
            last_dt = df_opt.index[-1]
            opt_age = session_age(last_dt, comp)
            iv10 = rounded(float(last_row["iv_10d"]) * 100.0, 1) if pd.notna(last_row["iv_10d"]) else None
            iv30 = rounded(float(last_row["iv_30d"]) * 100.0, 1) if pd.notna(last_row["iv_30d"]) else None
            iv90 = rounded(float(last_row["iv_90d"]) * 100.0, 1) if pd.notna(last_row["iv_90d"]) else None
            iv6m = rounded(float(last_row["iv_6m"]) * 100.0, 1) if pd.notna(last_row["iv_6m"]) else None
            iv30_1d = (
                rounded(float(last_row["iv_30d_daily_change"]) * 100.0, 1)
                if pd.notna(last_row["iv_30d_daily_change"])
                else None
            )
            iv30_1w = (
                rounded(float(last_row["iv_30d_weekly_change"]) * 100.0, 1)
                if pd.notna(last_row["iv_30d_weekly_change"])
                else None
            )
            ts_30_10 = (
                rounded(float(last_row["term_structure_30d_10d"]) * 100.0, 1)
                if pd.notna(last_row["term_structure_30d_10d"])
                else None
            )
            ts_90_30 = (
                rounded(float(last_row["term_structure_90d_30d"]) * 100.0, 1)
                if pd.notna(last_row["term_structure_90d_30d"])
                else None
            )
            rv30 = rounded(float(last_row["rv_30d"]) * 100.0, 1) if pd.notna(last_row["rv_30d"]) else None
            vrp_w = rounded(last_row["vrp_weekly"], 2) if pd.notna(last_row["vrp_weekly"]) else None
            vrp_m = rounded(last_row["vrp_monthly"], 2) if pd.notna(last_row["vrp_monthly"]) else None
            vrp_q = rounded(last_row["vrp_quarterly"], 2) if pd.notna(last_row["vrp_quarterly"]) else None
            inverted = bool(
                (ts_30_10 is not None and ts_30_10 < 0)
                or (ts_90_30 is not None and ts_90_30 < 0)
            )
            obs_str = iso_date(last_dt)
            latest_opt_dates.append(obs_str)
            if sym in AI_BASKET and iv30 is not None:
                ai_iv30_vals.append(iv30)

            opt_rows.append(
                {
                    "symbol": sym,
                    "group": SYMBOL_GROUPS.get(sym, "benchmark"),
                    "date": obs_str,
                    "age": opt_age,
                    "stale": (not options_valid) or opt_age > 1,
                    "iv10": iv10,
                    "iv30": iv30,
                    "iv90": iv90,
                    "iv6m": iv6m,
                    "iv30_1d": iv30_1d,
                    "iv30_1w": iv30_1w,
                    "ts_30_10": ts_30_10,
                    "ts_90_30": ts_90_30,
                    "inverted": inverted,
                    "rv30": rv30,
                    "vrp_w": vrp_w,
                    "vrp_m": vrp_m,
                    "vrp_q": vrp_q,
                    "source": MOONTOWER_DOCS_URL,
                }
            )

            # Enrich matching equity tape row with diagnostic options snapshots
            if sym in metrics:
                metrics[sym].update(iv30=iv30, ts_90_30=ts_90_30, vrp_m=vrp_m)

            # Populate 90-session chart series for IV30, Term Structure (90/30), and Monthly VRP
            iv30_s = df_opt["iv_30d"].dropna() * 100.0
            if len(iv30_s) > 1:
                out["charts"][f"IV30 {sym}"] = series_tail(iv30_s, 90)
            ts_s = df_opt["term_structure_90d_30d"].dropna() * 100.0
            if len(ts_s) > 1:
                out["charts"][f"TS {sym}"] = series_tail(ts_s, 90)
            vrp_s = df_opt["vrp_monthly"].dropna()
            if len(vrp_s) > 1:
                out["charts"][f"VRP {sym}"] = series_tail(vrp_s, 90)

        out["options"] = opt_rows
        out["options_summary"] = {
            "enabled": True,
            "count": len(opt_rows),
            "inverted_count": sum(1 for r in opt_rows if r["inverted"]),
            "ai_median_iv30": rounded(float(np.median(ai_iv30_vals)), 1) if ai_iv30_vals else None,
            "date": max(latest_opt_dates) if latest_opt_dates else None,
        }

    # --- 4. Gates A, B, and Severe Credit Stress ---
    gate_a: bool | None = None
    gate_b: bool | None = None
    gate_e: bool | None = None
    severe: bool | None = None
    details: dict[str, str] = {}

    bb = credit.get("BB")
    if bb is not None and len(bb) >= 21 and is_valid("BB") and session_age(bb.index[-1], comp) <= 2:
        latest_bb = float(bb.iloc[-1])
        win = bb.tail(20)
        low = float(win.min())
        high = float(win.max())
        delta5 = latest_bb - float(bb.iloc[-6])
        delta20 = latest_bb - float(bb.iloc[-21])

        # Tie-safe ordering: check whether the earliest 20-session low precedes the latest 20-session high.
        earliest_low_dt = win[win == low].index[0]
        latest_high_dt = win[win == high].index[-1]
        retr = (high - latest_bb) / (high - low) if (high > low and earliest_low_dt < latest_high_dt) else None

        gate_a = (latest_bb - low >= 20 - 1e-8 and high - latest_bb <= 10 + 1e-8) or (delta5 >= 15 - 1e-8)
        severe = delta20 >= 50 - 1e-8

        details["A"] = (
            f"{latest_bb:.0f} bp; 20d low {low:.0f}, high {high:.0f}; "
            f"5-session {delta5:+.0f} bp (20-session {delta20:+.0f} bp)."
        )
        out["bb_context"] = {
            "current": rounded(latest_bb),
            "low": rounded(low),
            "high": rounded(high),
            "retracement": rounded(retr * 100) if retr is not None else None,
            "target": rounded(max(low + 20, high - 10, high - 0.25 * (high - low))) if retr is not None else None,
            "date": iso_date(bb.index[-1]),
            "change5": rounded(delta5),
            "change20": rounded(delta20),
        }

        # Gate B: align each equity rebound strictly to the latest BB observation date.
        rebound_flags: list[bool | None] = []
        rebound_labels: list[str] = []
        for sym, threshold in (("QQQ", 3.0), ("SOXX", 3.0), ("AI basket", 5.0)):
            m = metrics.get(sym)
            cs = close_series_map.get(sym)
            if m is None or m["stale"] or cs is None:
                rebound_flags.append(None)
                continue
            aligned_close = cs.loc[: bb.index[-1]]
            if len(aligned_close) < 10 or aligned_close.index[-1] != bb.index[-1]:
                rebound_flags.append(None)
                continue
            rb = (float(aligned_close.iloc[-1]) / float(aligned_close.tail(10).min()) - 1) * 100.0
            rebound_flags.append(rb >= threshold)
            rebound_labels.append(f"{sym} {rb:+.1f}%")

        gate_b = both(either(*rebound_flags), retr < 0.25 if retr is not None else None)
        if retr is not None:
            details["B"] = (
                f"Aligned to {iso_date(bb.index[-1])}: {', '.join(rebound_labels) or 'unavailable'}; "
                f"BB retracement {retr * 100:.1f}% (<25% req)."
            )
        else:
            details["B"] = (
                f"Aligned rebounds: {', '.join(rebound_labels) or 'unavailable'}; "
                "BB retracement undefined (20d low must precede high)."
            )

    # --- 5. Gate E: Cross-rating credit contagion ---
    if all(k in credit and is_valid(k) for k in ("BB", "BBB", "AA")):
        aligned_credit = pd.concat([credit[k].rename(k) for k in ("BB", "BBB", "AA")], axis=1, join="inner").dropna()
        if len(aligned_credit) >= 21 and session_age(aligned_credit.index[-1], comp) <= 2:
            diff20 = aligned_credit.diff(20)
            last_diff = diff20.iloc[-1]
            ranks: dict[str, float | None] = {}
            for col in ("BB", "BBB", "AA"):
                hist = diff20[col].iloc[-253:-1].dropna()
                ranks[col] = rounded((hist <= last_diff[col]).mean() * 100) if len(hist) == 252 else None

            gate_e = both(
                bool(last_diff["BB"] >= 20 - 1e-8),
                bool(last_diff["BBB"] >= 15 - 1e-8),
                bool(last_diff["AA"] >= 10 - 1e-8),
                bool(ranks["BBB"] >= 90) if ranks["BBB"] is not None else None,
                bool(ranks["AA"] >= 90) if ranks["AA"] is not None else None,
            )
            bbb_pct = f"{ranks['BBB']:.0f}%ile" if ranks["BBB"] is not None else "n/a"
            aa_pct = f"{ranks['AA']:.0f}%ile" if ranks["AA"] is not None else "n/a"
            details["E"] = (
                f"{iso_date(aligned_credit.index[-1])}: 20d Δ BB {last_diff['BB']:+.0f}, "
                f"BBB {last_diff['BBB']:+.0f} ({bbb_pct}), "
                f"AA {last_diff['AA']:+.0f} ({aa_pct}) bp."
            )
            out["rating_gaps"] = {
                "date": iso_date(aligned_credit.index[-1]),
                "BB_BBB": rounded(float(aligned_credit["BB"].iloc[-1] - aligned_credit["BBB"].iloc[-1])),
                "BBB_AA": rounded(float(aligned_credit["BBB"].iloc[-1] - aligned_credit["AA"].iloc[-1])),
                "BB_AA": rounded(float(aligned_credit["BB"].iloc[-1] - aligned_credit["AA"].iloc[-1])),
                "BBB_rank": ranks["BBB"],
                "AA_rank": ranks["AA"],
            }

    # --- 6. Gate C: Structural stress (Merton DD or Volatility Proxy) ---
    dd_rows, merton_validation = evaluate_merton_models(
        prices,
        data.get("1Y Treasury"),
        is_valid,
        csv_path=issuer_csv_path,
        as_of_completed=comp,
        options_data=options_map if options_valid else None,
    )
    out["dd"] = dd_rows
    out["merton_validation"] = merton_validation
    covered = [row for row in dd_rows if "change" in row]
    model_mode = "volatility proxy"
    gate_c: bool | None = None

    if len(covered) >= 3:
        median_chg = float(np.median([row["change"] for row in covered]))
        crossings = sum(row["prior_dd"] >= 2 and row["dd"] < 2 for row in covered)
        gate_c = median_chg <= -0.5 or crossings >= 2
        model_mode = "Merton model"
        details["C"] = (
            f"{len(covered)} matched issuers; median 20d DD Δ {median_chg:+.2f}σ; "
            f"{crossings} crossed below 2σ."
        )
    else:
        proxy_flags: list[bool | None] = []
        proxy_labels: list[str] = []
        for sym in ("SOXX", "AI basket"):
            m = metrics.get(sym)
            ratio = m["ratio"] if (m and not m["stale"]) else None
            proxy_flags.append(ratio >= 1.5 if ratio is not None else None)
            proxy_labels.append(f"{sym} {ratio:.2f}×" if ratio is not None else f"{sym} n/a")
        gate_c = either(*proxy_flags)
        details["C"] = f"Proxy mode ({'; '.join(proxy_labels)}); trigger ≥1.50×. Not issuer DD."

    out["model_mode"] = model_mode

    # --- 7. Gate D: Volatility regime (Residual Intensity persistence) ---
    gate_d_map = {
        sym: metrics[sym]["persistent"] if (sym in metrics and not metrics[sym]["stale"]) else None
        for sym in ("SPY", "IWM", "QQQ", "SOXX")
    }
    gate_d = either(*gate_d_map.values())
    details["D"] = (
        "; ".join(f"{sym} {status_label(val)}" for sym, val in gate_d_map.items())
        + " (RI > 0 & ≥90th %ile in ≥3/5 sessions)."
    )

    # --- 8. Gate F: Macro confirmation (3 of 6 triggers) + Labor Context ---
    macro_rows: list[dict[str, Any]] = []

    def add_macro(
        key: str,
        label: str,
        value: float | None,
        trigger: str,
        flag: bool | None,
        obs_date: str | None = None,
        unit: str = "",
    ) -> None:
        source_url = (
            f"https://fred.stlouisfed.org/series/{MACRO_SERIES[key]}"
            if key in MACRO_SERIES
            else TREASURY_DATASET_URL
        )
        limit_days = 21 if key in ("Claims", "Continuing") else 75
        age_days = (
            (current_time.date() - pd.Timestamp(obs_date).date()).days
            if obs_date
            else None
        )
        is_stale = age_days is None or age_days > limit_days
        effective_flag = None if is_stale else flag
        macro_rows.append(
            {
                "key": key,
                "name": label,
                "value": rounded(value),
                "unit": unit,
                "trigger": trigger,
                "status": status_label(effective_flag),
                "date": obs_date,
                "age_days": age_days,
                "stale": is_stale,
                "source": source_url,
            }
        )

    s_claims = data.get("Claims")
    val_claims = (
        (float(s_claims.iloc[-1]) / float(s_claims.tail(52).min()) - 1) * 100.0
        if s_claims is not None and len(s_claims) >= 52 and is_valid("Claims")
        else None
    )
    add_macro(
        "Claims",
        "Initial claims vs 52w low",
        val_claims,
        "≥15%",
        val_claims >= 15 if val_claims is not None else None,
        iso_date(s_claims.index[-1]) if s_claims is not None and not s_claims.empty else None,
        "%",
    )

    s_cont = data.get("Continuing")
    val_cont = None
    if (
        s_cont is not None
        and not s_cont.empty
        and is_valid("Continuing")
        and (s_cont.index[-1] - pd.Timedelta(weeks=52)) in s_cont.index
    ):
        prior_cont = float(s_cont.loc[s_cont.index[-1] - pd.Timedelta(weeks=52)])
        if prior_cont > 0:
            val_cont = (float(s_cont.iloc[-1]) / prior_cont - 1) * 100.0
    add_macro(
        "Continuing",
        "Continuing claims YoY",
        val_cont,
        "≥10%",
        val_cont >= 10 if val_cont is not None else None,
        iso_date(s_cont.index[-1]) if s_cont is not None and not s_cont.empty else None,
        "%",
    )

    s_pay = data.get("Payrolls")
    val_pay = (
        (float(s_pay.iloc[-1]) - float(s_pay.iloc[-4])) / 3.0
        if s_pay is not None and len(s_pay) >= 4 and is_valid("Payrolls")
        else None
    )
    add_macro(
        "Payrolls",
        "Payrolls, 3m mean change",
        val_pay,
        "<0",
        val_pay < 0 if val_pay is not None else None,
        iso_date(s_pay.index[-1]) if s_pay is not None and not s_pay.empty else None,
        "k jobs",
    )

    s_hrs = data.get("Hours")
    val_hrs = (
        (float(s_hrs.iloc[-1]) / float(s_hrs.iloc[-4]) - 1) * 100.0
        if s_hrs is not None and len(s_hrs) >= 4 and is_valid("Hours")
        else None
    )
    add_macro(
        "Hours",
        "Aggregate hours, 3m",
        val_hrs,
        "<0%",
        val_hrs < 0 if val_hrs is not None else None,
        iso_date(s_hrs.index[-1]) if s_hrs is not None and not s_hrs.empty else None,
        "%",
    )

    tax_info = compute_tax_metrics(
        data.get("Treasury withholding") if is_valid("Treasury withholding") else None,
        data.get("CPI") if is_valid("CPI") else None,
        today=current_time.date(),
        pce=data.get("PCEPI") if is_valid("PCEPI") else None,
    )
    out["tax"] = tax_info
    val_tax = tax_info.get("real")
    add_macro(
        "Treasury withholding",
        "Real withheld tax, 13w YoY",
        val_tax,
        "<0%",
        val_tax < 0 if val_tax is not None else None,
        tax_info.get("real_date") or tax_info.get("date"),
        "%",
    )

    s_sahm = data.get("Sahm")
    val_sahm = float(s_sahm.iloc[-1]) if s_sahm is not None and not s_sahm.empty and is_valid("Sahm") else None
    add_macro(
        "Sahm",
        "Sahm rule indicator",
        val_sahm,
        "≥0.50",
        val_sahm >= 0.50 if val_sahm is not None else None,
        iso_date(s_sahm.index[-1]) if s_sahm is not None and not s_sahm.empty else None,
        "pp",
    )

    confirmed_count = sum(m["status"] == "PASS" for m in macro_rows)
    unknown_count = sum(m["status"] == "UNKNOWN" for m in macro_rows)
    gate_f: bool | None = (
        True if confirmed_count >= 3 else False if (confirmed_count + unknown_count) < 3 else None
    )
    out["macro"] = macro_rows
    out["macro_summary"] = {"confirmed": confirmed_count, "unknown": unknown_count, "required": 3, "total": 6}
    details["F"] = f"{confirmed_count} of 6 confirmed; {unknown_count} unknown (3 required)."

    # Supplementary labor-market indicators (context only; excluded from Gate F)
    for key, label, unit in LABOR_CONTEXT_META:
        series = data.get(key)
        if series is None or series.empty:
            continue
        latest_val = float(series.iloc[-1])
        chg_3m = (
            rounded(latest_val - float(series.iloc[-4]), 2)
            if len(series) >= 4
            else None
        )
        out["labor_context"].append(
            {
                "key": key,
                "name": label,
                "series_id": MACRO_SERIES[key],
                "value": rounded(latest_val, 2),
                "change3m": chg_3m,
                "unit": unit,
                "date": iso_date(series.index[-1]),
                "stale": not is_valid(key),
                "source": f"https://fred.stlouisfed.org/series/{MACRO_SERIES[key]}",
            }
        )

    # --- 9. Composite Signal Escalation Classification ---
    core = both(gate_a, gate_b, gate_c)
    sev = both(severe, gate_c)
    systemic = both(gate_e, gate_d_map["SPY"], either(core, sev))
    early = both(gate_a, gate_b) if gate_c is not True else False
    broad = both(gate_e, gate_d_map["SPY"], gate_d_map["IWM"])

    # CDS corroboration is diagnostic only: seniority is not verified on the public aggregation.
    local_widening = [
        q["symbol"]
        for q in out["cds"]
        if q.get("change") is not None and q["change"] > 0 and not q.get("stale")
    ]

    if systemic:
        verdict = "SYSTEMIC ESCALATION"
        severity = "critical"
    elif sev:
        verdict = "SEVERE CREDIT ESCALATION"
        severity = "critical"
    elif core:
        verdict = f"AI STRESS — {model_mode.upper()}"
        severity = "high"
    elif broad:
        verdict = "BROAD CREDIT REGIME WARNING"
        severity = "high"
    elif early:
        verdict = "EARLY WARNING — corroboration needed"
        severity = "elevated"
    elif local_widening:
        verdict = "LOCALIZED CREDIT WIDENING"
        severity = "watch"
    elif core is None or broad is None:
        verdict = "INCOMPLETE DATA — no confirmed trigger"
        severity = "incomplete"
    else:
        verdict = "NO CONFIRMED TRIGGER"
        severity = "normal"

    macro_confirmed = bool(gate_f is True and any(x is True for x in (core, sev, systemic, broad)))
    if macro_confirmed:
        verdict += " / MACRO CONFIRMED"

    gate_specs = [
        ("A", "Credit deterioration", gate_a, "BB +20 bp off 20d low & ≤10 bp from high, or +15 bp / 5d"),
        ("B", "False equity recovery", gate_b, "Aligned QQQ/SOXX ≥3% or AI ≥5% rebound; BB retracement <25%"),
        ("C", "Structural stress", gate_c, "Merton DD Δ ≤−0.5σ / ≥2 below 2σ, else RV20 ≥1.5× median"),
        ("D", "Volatility regime", gate_d, "Positive RI (RV20−Parkinson) ≥90th %ile in ≥3 of 5 sessions"),
        ("E", "Credit contagion", gate_e, "20d BB ≥20, BBB ≥15, AA ≥10 bp; BBB & AA ≥90th %ile"),
        ("F", "Economic contraction", gate_f, "≥3 of 6 macro/labor/tax triggers; stale data = UNKNOWN"),
    ]

    out.update(
        verdict=verdict,
        severity=severity,
        macro_confirmed=macro_confirmed,
        local=local_widening,
        severe=status_label(sev),
        systemic=status_label(systemic),
        core=status_label(core),
        broad=status_label(broad),
        gates=[
            gate_entry(gid, name, flag, details.get(gid, "Insufficient fresh data."), thresh)
            for gid, name, flag, thresh in gate_specs
        ],
        retrieval=dict(retrieval_times),
    )
    return out
