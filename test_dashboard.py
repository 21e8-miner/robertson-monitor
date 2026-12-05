"""Deterministic unit and integration tests for Robertson Monitor."""

from __future__ import annotations

from datetime import date, datetime
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from scipy.special import ndtr

import dashboard as d
from robertson_monitor.analytics import (
    both,
    compute_tax_metrics,
    either,
    evaluate_merton_models,
    evaluate_snapshot,
    solve_merton,
    status_label,
    validate_issuer_inputs_csv,
    vol_metrics,
)
from robertson_monitor.calendar_utils import completed_session, trading_sessions
from robertson_monitor.config import ISSUER_INPUTS_PATH, NY_TZ
from robertson_monitor.engine import MonitorEngine
from robertson_monitor.fetchers import (
    _parse_dtcc_day_csv,
    _parse_irates_csv,
    parse_moontower_cockpit,
)
from robertson_monitor.server import make_handler


def _make_ohlc(
    idx: pd.DatetimeIndex,
    close: np.ndarray,
    spread_mult: float = 1.01,
    open_vals: np.ndarray | None = None,
) -> pd.DataFrame:
    o = close.copy() if open_vals is None else open_vals
    hi = np.maximum(close, o) * spread_mult
    lo = np.minimum(close, o) / spread_mult
    return pd.DataFrame({"open": o, "high": hi, "low": lo, "close": close}, index=idx)


class MertonTests(unittest.TestCase):
    def test_merton_equation_residuals(self):
        v, sv, dd, d2 = solve_merton(100.0, 50.0, 0.4, 0.04)
        d1 = d2 + sv
        self.assertAlmostEqual(v * ndtr(d1) - 50.0 * np.exp(-0.04) * ndtr(d2), 100.0, places=5)
        self.assertAlmostEqual(v * ndtr(d1) * sv / 100.0, 0.4, places=6)
        self.assertAlmostEqual(dd + 0.04 / sv, d2, places=6)

    def test_merton_rejects_invalid_and_nan_inputs(self):
        with self.assertRaises(ValueError):
            solve_merton(np.nan, 50.0, 0.4, 0.04)
        with self.assertRaises(ValueError):
            solve_merton(100.0, 0.0, 0.4, 0.04)
        with self.assertRaises(ValueError):
            solve_merton(-10.0, 50.0, 0.4, 0.04)
        with self.assertRaises(ValueError):
            solve_merton(100.0, 50.0, 0.4, np.inf)

    def test_validate_issuer_inputs_csv(self):
        header_only = "symbol,period_end,filed_date,shares_outstanding,current_debt_usd,long_debt_usd,source_url,notes\n"
        res = validate_issuer_inputs_csv(header_only)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total_rows"], 0)

        valid_csv = (
            header_only
            + "ORCL,2026-08-31,2026-09-15,2800000000,12000000000,78000000000,"
            "https://www.sec.gov/Archives/edgar/data/1341439/example.htm,10-Q audited debt\n"
        )
        res_ok = validate_issuer_inputs_csv(valid_csv)
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["valid_rows"], 1)
        self.assertEqual(res_ok["covered_symbols"], ["ORCL"])

        bad_csv = (
            header_only
            + "FAKE,2026-09-30,2026-09-01,-10,5,10,http://insecure.example.com,\n"
        )
        res_bad = validate_issuer_inputs_csv(bad_csv)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["valid_rows"], 0)
        self.assertEqual(len(res_bad["issues"]), 1)

    def test_repo_issuer_inputs_csv_is_valid(self):
        csv_text = ISSUER_INPUTS_PATH.read_text(encoding="utf-8")
        res = validate_issuer_inputs_csv(csv_text)
        self.assertTrue(res["ok"], f"issuer_inputs.csv issues: {res['issues']}")
        self.assertGreaterEqual(res["valid_rows"], 5)
        self.assertEqual(res["covered_symbols"], ["APLD", "CRWV", "IREN", "NBIS", "ORCL"])

    def test_merton_gate_c_with_three_audited_issuers(self):
        comp = completed_session()
        idx = trading_sessions("2024-01-02", comp)[-120:]
        rng = np.random.default_rng(7)
        prices = {}
        for sym in ("CRWV", "ORCL", "NBIS"):
            # Construct a sharp drop in the last 20 sessions so DD falls meaningfully
            rets = rng.normal(0.0, 0.012, len(idx))
            rets[-20:] = -0.028
            close = 100.0 * np.exp(np.cumsum(rets))
            prices[sym] = {"bars": _make_ohlc(idx, close), "quote": None, "history": None}

        rate = pd.Series(4.2, index=idx)
        period_end = (idx[-1] - pd.Timedelta(days=60)).strftime("%Y-%m-%d")
        filed_date = (idx[-1] - pd.Timedelta(days=45)).strftime("%Y-%m-%d")

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "issuer_inputs.csv"
            rows = [
                "symbol,period_end,filed_date,shares_outstanding,current_debt_usd,long_debt_usd,source_url,notes"
            ]
            for sym in ("CRWV", "ORCL", "NBIS"):
                rows.append(
                    f"{sym},{period_end},{filed_date},100000000,1500000000,3000000000,"
                    f"https://www.sec.gov/edgar/{sym},Verified 10-Q test row"
                )
            csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

            dd_rows, validation = evaluate_merton_models(
                prices,
                rate,
                is_valid=lambda k: True,
                csv_path=csv_path,
                as_of_completed=comp,
            )
            self.assertTrue(validation["ok"])
            self.assertEqual(len(dd_rows), 3)
            self.assertTrue(all("change" in r for r in dd_rows))
            self.assertTrue(all(r["change"] < 0 for r in dd_rows))

            snapshot = evaluate_snapshot(
                data={**prices, "1Y Treasury": rate},
                is_valid=lambda k: k in prices or k == "1Y Treasury",
                retrieval_times={},
                errors={},
                issuer_csv_path=csv_path,
            )
            self.assertEqual(snapshot["model_mode"], "Merton model")
            gate_c = {g["id"]: g for g in snapshot["gates"]}["C"]
            self.assertEqual(gate_c["status"], "PASS")


class LogicAndVolatilityTests(unittest.TestCase):
    def test_three_valued_logic(self):
        self.assertIsNone(both(True, None))
        self.assertFalse(both(None, False))
        self.assertTrue(both(True, True))
        self.assertTrue(either(None, True))
        self.assertIsNone(either(None, False))
        self.assertFalse(either(False, False))
        self.assertEqual(status_label(True), "PASS")
        self.assertEqual(status_label(False), "FAIL")
        self.assertEqual(status_label(None), "UNKNOWN")

    def test_rolling_vol_and_residual_intensity(self):
        idx = trading_sessions("2024-01-02", completed_session())[-320:]
        rng = np.random.default_rng(42)
        c = 100 * np.exp(np.cumsum(rng.normal(0, 0.015, len(idx))))
        o = c * np.exp(rng.normal(0, 0.003, len(idx)))
        df = _make_ohlc(idx, c, spread_mult=1.01, open_vals=o)
        m, rv, p = vol_metrics(df)

        expected_rv = np.std(np.diff(np.log(c[-21:])), ddof=1) * np.sqrt(252) * 100
        self.assertAlmostEqual(m["rv"], expected_rv, places=2)
        self.assertIsNotNone(m["ri_rank"])
        self.assertIsNotNone(m["persistent"])
        self.assertIsNotNone(m["r20"])
        self.assertGreaterEqual(m["overnight"], 0)
        self.assertLessEqual(m["overnight"], 100)
        self.assertIsNotNone(p)


class GateEvaluationTests(unittest.TestCase):
    def test_all_sources_missing_via_compat_facade(self):
        with patch.object(d, "cached", return_value=None), patch.object(d, "CACHE", {}), patch.object(d, "ERRORS", {}):
            result = d.scan()
        self.assertTrue(all(g["status"] == "UNKNOWN" for g in result["gates"]))
        self.assertEqual(result["verdict"], "INCOMPLETE DATA — no confirmed trigger")
        json.dumps(result, allow_nan=False, default=str)

    def test_gate_a_and_b_with_tied_high_edge_case(self):
        comp = completed_session()
        idx = trading_sessions("2024-01-02", comp)[-320:]

        # BB starts high at 2.40 (day -20), drops to 2.00 (day -10), returns to 2.40 (day -1)
        # Tied high: earliest low precedes latest high, so retracement MUST be 0.0% (not None!)
        bb = pd.Series(2.0, index=idx)
        bb.iloc[-20] = 2.40
        bb.iloc[-10] = 2.00
        bb.iloc[-5:] = np.linspace(2.20, 2.40, 5)

        # QQQ rebounds +6% over last 10 sessions, aligned to BB date
        qqq_close = np.full(len(idx), 400.0)
        qqq_close[-10:] = np.linspace(400.0, 424.0, 10)
        qqq = {"bars": _make_ohlc(idx, qqq_close), "quote": None, "history": None}

        result = evaluate_snapshot(
            data={"BB": bb, "QQQ": qqq},
            is_valid=lambda k: k in ("BB", "QQQ"),
            retrieval_times={},
            errors={},
        )
        gates = {g["id"]: g["status"] for g in result["gates"]}
        self.assertEqual(gates["A"], "PASS")
        self.assertEqual(gates["B"], "PASS")
        self.assertEqual(result["bb_context"]["retracement"], 0.0)
        self.assertEqual(result["verdict"], "EARLY WARNING — corroboration needed")

    def test_gate_e_and_rating_gaps(self):
        comp = completed_session()
        idx = trading_sessions("2024-01-02", comp)[-320:]
        bb = pd.Series(2.0, index=idx)
        bbb = pd.Series(1.2, index=idx)
        aa = pd.Series(0.5, index=idx)
        # Sharp 20-session widening at end -> top percentile + exceeds bp thresholds
        bb.iloc[-20:] = np.linspace(2.0, 2.55, 20)
        bbb.iloc[-20:] = np.linspace(1.2, 1.50, 20)
        aa.iloc[-20:] = np.linspace(0.5, 0.70, 20)

        result = evaluate_snapshot(
            data={"BB": bb, "BBB": bbb, "AA": aa},
            is_valid=lambda k: k in ("BB", "BBB", "AA"),
            retrieval_times={},
            errors={},
        )
        gates = {g["id"]: g["status"] for g in result["gates"]}
        self.assertEqual(gates["E"], "PASS")
        self.assertIn("rating_gaps", result)
        self.assertAlmostEqual(result["rating_gaps"]["BB_BBB"], 105.0, places=1)
        self.assertAlmostEqual(result["rating_gaps"]["BBB_AA"], 80.0, places=1)

    def test_gate_f_macro_three_of_six_and_staleness(self):
        as_of = datetime(2026, 6, 15, 16, 30, tzinfo=NY_TZ)
        weekly = pd.date_range("2025-01-04", "2026-06-13", freq="W-SAT")
        monthly = pd.date_range("2025-01-01", "2026-05-01", freq="MS")

        claims = pd.Series(200.0, index=weekly)
        claims.iloc[-1] = 240.0  # +20% vs 52w low -> PASS

        continuing = pd.Series(1800.0, index=weekly)
        continuing.iloc[-1] = 2050.0  # +13.9% YoY -> PASS

        payrolls = pd.Series(158000.0, index=monthly)
        payrolls.iloc[-1] = 157900.0  # negative 3m mean -> PASS

        hours = pd.Series(34.5, index=monthly)  # flat -> FAIL
        sahm = pd.Series(0.20, index=monthly)  # < 0.50 -> FAIL

        data = {
            "Claims": claims,
            "Continuing": continuing,
            "Payrolls": payrolls,
            "Hours": hours,
            "Sahm": sahm,
            "Unemployment": pd.Series(4.1, index=monthly),
        }
        result = evaluate_snapshot(
            data=data,
            is_valid=lambda k: k in data,
            retrieval_times={},
            errors={},
            as_of=as_of,
        )
        gates = {g["id"]: g["status"] for g in result["gates"]}
        self.assertEqual(gates["F"], "PASS")
        self.assertEqual(result["macro_summary"]["confirmed"], 3)
        self.assertEqual(len(result["labor_context"]), 1)

        # Make Claims stale (>21 days old) -> confirmed drops to 2 and Claims becomes UNKNOWN
        stale_claims = claims.iloc[:-5]
        data["Claims"] = stale_claims
        result_stale = evaluate_snapshot(
            data=data,
            is_valid=lambda k: k in data,
            retrieval_times={},
            errors={},
            as_of=as_of,
        )
        claims_row = [m for m in result_stale["macro"] if m["key"] == "Claims"][0]
        self.assertTrue(claims_row["stale"])
        self.assertEqual(claims_row["status"], "UNKNOWN")

    def test_tax_metrics_weekend_fallback_and_cpi_missing_transparency(self):
        from pandas.tseries.holiday import USFederalHolidayCalendar
        from pandas.tseries.offsets import CustomBusinessDay

        bday = CustomBusinessDay(calendar=USFederalHolidayCalendar())
        # Populate business days up through Friday 2026-06-05, omitting 2026-06-12 (simulating weekend lag)
        idx = pd.date_range("2025-01-01", "2026-06-05", freq=bday)
        tax = pd.Series(1000.0, index=idx)
        # Latest year higher by +5%
        tax.loc["2026-01-01":] = 1050.0
        # CPI available only through May 2026 (June 2026 unreleased)
        cpi = pd.Series(310.0, index=pd.date_range("2025-01-01", "2026-05-01", freq="MS"))

        res = compute_tax_metrics(tax, cpi, today=date(2026, 6, 14))
        self.assertEqual(res["date"], "2026-06-06")
        self.assertAlmostEqual(res["nominal"], 5.0, places=1)
        self.assertEqual(res["missing_cpi_months"], ["2026-06"])
        # Never extrapolates June CPI; steps back to the latest CPI-covered Saturday (2026-05-30)
        self.assertEqual(res["real_date"], "2026-05-30")
        self.assertEqual(res["deflator"], "CPIAUCNS")
        self.assertAlmostEqual(res["real"], 5.0, places=1)

        # When CPI has a permanently missing prior-year month (e.g. Oct 2025), PCEPI fills without extrapolation
        cpi_gapped = cpi.drop(pd.Timestamp("2025-04-01"))
        pce = pd.Series(125.0, index=pd.date_range("2025-01-01", "2026-05-01", freq="MS"))
        res_pce = compute_tax_metrics(tax, cpi_gapped, today=date(2026, 6, 14), pce=pce)
        self.assertEqual(res_pce["deflator"], "PCEPI")
        self.assertEqual(res_pce["real_date"], "2026-05-30")
        self.assertAlmostEqual(res_pce["real"], 5.0, places=1)

        # When neither CPI nor PCE covers any recent complete window, real stays None
        res_none = compute_tax_metrics(tax, cpi_gapped, today=date(2026, 6, 14), pce=None)
        self.assertIsNone(res_none["real"])
        self.assertIsNone(res_none["deflator"])

    def test_cds_parsers_irates_csv_and_dtcc_fallback(self):
        csv_text = (
            "date,cds_5y_bp,cds_prints,cds_notional_musd,share_price_swap_tape\n"
            "2026-11-30,361.0,10,40.8,110.45\n"
            "2026-12-01,,2,10.0,109.33\n"
            "2026-12-04,391.5,8,29.0,\n"
            "# Source: irates.today\n"
        )
        parsed = _parse_irates_csv(csv_text, "oracle")
        self.assertEqual(parsed["date"], "2026-12-04")
        self.assertEqual(parsed["value"], 391.5)
        self.assertEqual(parsed["change"], 30.5)
        self.assertEqual(parsed["prints"], 8)
        self.assertEqual(len(parsed["series"]), 2)

        dtcc_csv = (
            "Action type,Event type,Package indicator,Non-standardized term indicator,"
            "Notional currency-Leg 1,UPI FISN,Underlying Asset Name,UPI Underlier Name,"
            "Expiration Date,Spread-Leg 1,Spread notation-Leg 1,Other payment type,"
            "Notional amount-Leg 1,Fixed rate-Leg 1,Other payment amount\n"
            # Valid Oracle 5Y spread prints
            "NEWT,TRAD,FALSE,FALSE,USD,NA/CDS Corp SN Sr,ORACLE CORPORATION,NT,2031-12-20,0.0388,3,UFRO,\"5,000,000+\",,\n"
            "NEWT,TRAD,FALSE,FALSE,USD,NA/CDS Corp SN Sr,ORACLE CORPORATION,NT,2031-12-20,0.0395,3,UFRO,\"5,000,000+\",,\n"
            # Novation outlier must be ignored
            "NEWT,NOVA,FALSE,FALSE,USD,NA/CDS Corp SN Sr,ORACLE CORPORATION,NT,2031-12-20,0.00021,3,UFRO,\"5,000,000+\",,\n"
            # Valid CoreWeave uncapped 500bp HY upfront print
            "NEWT,TRAD,FALSE,FALSE,USD,NA/CDS Corp SN Sr,COREWEAVE;INC.,COREWEAVE INC,2031-12-20,,,UFRO,\"1,000,000\",0.05,209583.33\n"
        )
        day = _parse_dtcc_day_csv(dtcc_csv, "2026-12-04")
        self.assertIn("oracle", day)
        self.assertAlmostEqual(day["oracle"][0], 391.5, places=1)
        self.assertEqual(day["oracle"][1], 2)
        self.assertIn("coreweave", day)
        self.assertGreater(day["coreweave"][0], 1100.0)
        self.assertLess(day["coreweave"][0], 1350.0)

    def test_moontower_cockpit_parsing_and_snapshot_integration(self):
        comp = completed_session()
        d1 = (comp - pd.Timedelta(days=3)).strftime("%Y-%m-%d")
        d2 = comp.strftime("%Y-%m-%d")
        payload = {
            "data": [
                {
                    "ticker": "CRWV",
                    "date": d1,
                    "close": 48.0,
                    "iv_10d": 1.15,
                    "iv_30d": 1.05,
                    "iv_90d": 0.98,
                    "iv_6m": 0.92,
                    "iv_30d_daily_change": -0.02,
                    "iv_30d_weekly_change": -0.05,
                    "term_structure_30d_10d": -0.087,
                    "term_structure_90d_30d": -0.067,
                    "rv_30d": 1.40,
                    "vrp_weekly": -0.25,
                    "vrp_monthly": -0.35,
                    "vrp_quarterly": -0.20,
                },
                {
                    "ticker": "CRWV",
                    "date": d2,
                    "close": 47.94,
                    "iv_10d": 1.12,
                    "iv_30d": 1.016,
                    "iv_90d": 0.967,
                    "iv_6m": 0.91,
                    "iv_30d_daily_change": -0.034,
                    "iv_30d_weekly_change": -0.10,
                    "term_structure_30d_10d": -0.099,
                    "term_structure_90d_30d": -0.049,
                    "rv_30d": 1.42,
                    "vrp_weekly": -0.30,
                    "vrp_monthly": -0.40,
                    "vrp_quarterly": -0.22,
                },
                {
                    "ticker": "HYG",
                    "date": d2,
                    "close": 79.5,
                    "iv_10d": 0.064,
                    "iv_30d": 0.049,
                    "iv_90d": 0.057,
                    "iv_6m": 0.062,
                    "term_structure_30d_10d": -0.238,
                    "term_structure_90d_30d": 0.169,
                    "rv_30d": 0.039,
                    "vrp_monthly": 0.24,
                },
            ]
        }
        parsed = parse_moontower_cockpit(payload)
        self.assertIn("CRWV", parsed)
        self.assertIn("HYG", parsed)
        self.assertEqual(len(parsed["CRWV"]), 2)

        idx = trading_sessions("2024-01-02", comp)[-120:]
        close = np.full(len(idx), 48.0)
        close[-20:] = np.linspace(58.0, 48.0, 20)
        prices = {"CRWV": {"bars": _make_ohlc(idx, close), "quote": None, "history": None}}
        rate = pd.Series(4.2, index=idx)

        snap = evaluate_snapshot(
            data={**prices, "1Y Treasury": rate, "Moontower options": parsed},
            is_valid=lambda k: k in ("CRWV", "1Y Treasury", "Moontower options"),
            retrieval_times={},
            errors={},
        )
        self.assertTrue(snap["options_summary"]["enabled"])
        self.assertEqual(snap["options_summary"]["count"], 2)
        self.assertEqual(snap["options_summary"]["inverted_count"], 2)
        self.assertIn("IV30 CRWV", snap["charts"])
        self.assertIn("TS CRWV", snap["charts"])
        self.assertIn("VRP CRWV", snap["charts"])
        crwv_opt = [r for r in snap["options"] if r["symbol"] == "CRWV"][0]
        self.assertAlmostEqual(crwv_opt["iv30"], 101.6, places=1)
        self.assertTrue(crwv_opt["inverted"])
        # Diagnostic implied-vol Merton DD populated alongside audited realized-vol DD
        crwv_dd = [r for r in snap["dd"] if r["symbol"] == "CRWV"]
        if crwv_dd and "dd" in crwv_dd[0]:
            self.assertIsNotNone(crwv_dd[0]["dd_iv"])
            self.assertAlmostEqual(crwv_dd[0]["iv6m"], 91.0, places=1)

        # Without MOONTOWER_API_KEY, MonitorEngine does not schedule the optional job
        with patch.dict("os.environ", {}, clear=False):
            import os
            orig = os.environ.pop("MOONTOWER_API_KEY", None)
            try:
                self.assertNotIn("Moontower options", MonitorEngine().build_jobs())
            finally:
                if orig is not None:
                    os.environ["MOONTOWER_API_KEY"] = orig


class EngineAndServerTests(unittest.TestCase):
    def test_engine_cache_preserves_last_good_on_error(self):
        engine = MonitorEngine()
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                return 42
            raise RuntimeError("upstream timeout")

        self.assertEqual(engine.cached("feed", flaky, ttl=60), 42)
        self.assertTrue(engine.is_valid("feed"))
        # Within TTL -> served from cache without calling flaky again
        self.assertEqual(engine.cached("feed", flaky, ttl=60), 42)
        self.assertEqual(calls["n"], 1)
        # Force refresh fails -> preserves 42 for display but marks feed invalid
        self.assertEqual(engine.cached("feed", flaky, ttl=60, force=True), 42)
        self.assertFalse(engine.is_valid("feed"))
        self.assertIn("upstream timeout", engine.errors["feed"])

    def test_verdict_escalation_hierarchy_and_macro_confirmation(self):
        comp = completed_session()
        idx = trading_sessions("2024-01-02", comp)[-320:]
        rng = np.random.default_rng(123)

        # Construct persistent Gate D (large overnight gaps, tight intraday ranges => RI > 0 at top percentile)
        def make_vol_shock_bars():
            close = np.full(len(idx), 100.0)
            open_vals = np.full(len(idx), 100.0)
            for i in range(1, len(idx)):
                if i >= len(idx) - 22:
                    gap = 0.035 if i % 2 == 0 else -0.035
                    open_vals[i] = close[i - 1] * np.exp(gap)
                    close[i] = open_vals[i] * 1.0005
                else:
                    step = rng.normal(0.0, 0.004)
                    open_vals[i] = close[i - 1] * np.exp(step * 0.2)
                    close[i] = open_vals[i] * np.exp(step * 0.8)
            hi = np.maximum(close, open_vals) * 1.001
            lo = np.minimum(close, open_vals) / 1.001
            return {"bars": pd.DataFrame({"open": open_vals, "high": hi, "low": lo, "close": close}, index=idx), "quote": None, "history": None}

        bb = pd.Series(2.0, index=idx)
        bbb = pd.Series(1.2, index=idx)
        aa = pd.Series(0.5, index=idx)
        bb.iloc[-20:] = np.linspace(2.0, 2.65, 20)   # +65 bp (>50 bp severe, >20 bp Gate E)
        bbb.iloc[-20:] = np.linspace(1.2, 1.55, 20)  # +35 bp
        aa.iloc[-20:] = np.linspace(0.5, 0.72, 20)   # +22 bp

        as_of = datetime(comp.year, comp.month, comp.day, 17, 0, tzinfo=NY_TZ)
        weekly = pd.date_range(end=comp, periods=60, freq="W-SAT")
        monthly = pd.date_range(end=comp, periods=18, freq="MS")
        claims = pd.Series(200.0, index=weekly)
        claims.iloc[-1] = 240.0
        cont = pd.Series(1800.0, index=weekly)
        cont.iloc[-1] = 2100.0
        payrolls = pd.Series(158000.0, index=monthly)
        payrolls.iloc[-1] = 157800.0

        data = {
            "BB": bb,
            "BBB": bbb,
            "AA": aa,
            "SPY": make_vol_shock_bars(),
            "SOXX": make_vol_shock_bars(),
            "Claims": claims,
            "Continuing": cont,
            "Payrolls": payrolls,
        }
        res = evaluate_snapshot(
            data=data,
            is_valid=lambda k: k in data,
            retrieval_times={},
            errors={},
            as_of=as_of,
        )
        gates = {g["id"]: g["status"] for g in res["gates"]}
        self.assertEqual(gates["C"], "PASS")
        self.assertEqual(gates["D"], "PASS")
        self.assertEqual(gates["E"], "PASS")
        self.assertEqual(gates["F"], "PASS")
        self.assertEqual(res["verdict"], "SYSTEMIC ESCALATION / MACRO CONFIRMED")
        self.assertEqual(res["severity"], "critical")
        self.assertTrue(res["macro_confirmed"])

    def test_http_handler_endpoints_security_and_cooldown(self):
        engine = MonitorEngine()
        handler_cls = make_handler(engine)

        class _FakeSocket:
            def __init__(self, raw_request: bytes):
                self._in = io.BytesIO(raw_request)
                self._out = io.BytesIO()

            def makefile(self, mode: str, *args, **kwargs):
                return self._in if "r" in mode else self._out

            def sendall(self, data: bytes):
                self._out.write(data)

        def call_http(method: str, path: str, headers: dict[str, str] | None = None, body: bytes = b""):
            hdrs = dict(headers or {})
            if body:
                hdrs.setdefault("Content-Length", str(len(body)))
            raw = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
            for k, v in hdrs.items():
                raw += f"{k}: {v}\r\n"
            raw_bytes = (raw + "\r\n").encode("utf-8") + body
            sock = _FakeSocket(raw_bytes)
            fake_server = SimpleNamespace(server_port=8765)
            handler_cls(sock, ("127.0.0.1", 50000), fake_server)
            response_bytes = sock._out.getvalue()
            head, _, resp_body = response_bytes.partition(b"\r\n\r\n")
            lines = head.decode("utf-8", errors="replace").split("\r\n")
            status_code = int(lines[0].split()[1])
            resp_headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    resp_headers[k.strip().lower()] = v.strip()
            return status_code, resp_headers, resp_body

        # GET /
        code, hdrs, body = call_http("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs["content-type"])
        self.assertEqual(hdrs["x-content-type-options"], "nosniff")
        self.assertIn("content-security-policy", hdrs)
        self.assertIn(b"ROBERTSON", body)

        # GET static assets (both /static/... and relative root paths for GitHub Pages parity)
        code, hdrs, _ = call_http("GET", "/static/styles.css")
        self.assertEqual(code, 200)
        self.assertIn("text/css", hdrs["content-type"])
        code, hdrs, _ = call_http("GET", "/styles.css")
        self.assertEqual(code, 200)
        self.assertIn("text/css", hdrs["content-type"])
        code, _, _ = call_http("GET", "/static/app.js")
        self.assertEqual(code, 200)
        code, _, _ = call_http("GET", "/app.js")
        self.assertEqual(code, 200)

        # Path traversal rejected
        code, _, _ = call_http("GET", "/static/../config.py")
        self.assertEqual(code, 403)

        # GET /api/state, /api/export, /api/merton/template
        code, _, body = call_http("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertIn("verdict", json.loads(body.decode("utf-8")))

        code, hdrs, _ = call_http("GET", "/api/export")
        self.assertEqual(code, 200)
        self.assertIn("attachment;", hdrs["content-disposition"])

        code, _, body = call_http("GET", "/api/merton/template")
        self.assertEqual(code, 200)
        self.assertIn(b"shares_outstanding", body)

        # POST /api/refresh allowed for localhost & 127.0.0.1
        code, _, _ = call_http("POST", "/api/refresh", headers={"Origin": "http://localhost:8765"})
        self.assertEqual(code, 202)

        # Force refresh accepted once, then rate-limited on immediate repeat
        code, _, _ = call_http("POST", "/api/refresh?force=1", headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(code, 202)
        code, _, _ = call_http("POST", "/api/refresh?force=1", headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(code, 429)

        # Cross-origin POST rejected with 403
        code, _, _ = call_http("POST", "/api/refresh", headers={"Origin": "https://evil.example.com"})
        self.assertEqual(code, 403)

        # POST /api/merton/validate
        csv_body = b"symbol,period_end,filed_date,shares_outstanding,current_debt_usd,long_debt_usd,source_url,notes\n"
        code, _, body = call_http("POST", "/api/merton/validate", headers={"Origin": "http://127.0.0.1:8765"}, body=csv_body)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])


if __name__ == "__main__":
    unittest.main()
