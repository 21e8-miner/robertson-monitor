#!/usr/bin/env python3
"""Robertson Monitor CLI entry point and compatibility facade.

Run locally with:
    python dashboard.py
    python dashboard.py --port 8765 --interval 120 --no-browser
    python dashboard.py --once --export snapshot.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from threading import Thread
import webbrowser

import numpy as np

from robertson_monitor.analytics import (
    both,
    compute_tax_metrics as tax_metrics,
    either,
    evaluate_merton_models,
    evaluate_snapshot,
    rounded,
    series_tail as series,
    solve_merton as merton,
    status_label as status,
    vol_metrics as volmetrics,
)
from robertson_monitor.calendar_utils import (
    completed_session as completed,
    iso_date as iso,
    now_ny as now,
    session_age as age,
    trading_sessions as sessions,
)
from robertson_monitor.config import (
    AI_BASKET as AI,
    CDS_ISSUERS as CDS,
    CREDIT_SERIES as CREDIT,
    EQUITY_SYMBOLS as SYMBOLS,
    MACRO_SERIES as MACRO,
    ROOT,
    VERSION,
)
from robertson_monitor.engine import MonitorEngine
from robertson_monitor.fetchers import (
    fetch_cds as cds,
    fetch_fred as fred,
    fetch_treasury_withholding as taxes,
    fetch_yahoo_price as price,
    get_user_agent,
    set_user_agent,
)
from robertson_monitor.server import create_server

# Default engine & compatibility aliases for direct scripting/testing
ENGINE = MonitorEngine()
CACHE = ENGINE.cache
ERRORS = ENGINE.errors


def cached(key, func, ttl, force=False):
    """Module-level cache wrapper delegating to the default MonitorEngine."""
    return ENGINE.cached(key, func, ttl, force=force)


def scan(force: bool = False) -> dict:
    """Run a full scan using the module-level MonitorEngine (respecting patched CACHE/ERRORS)."""
    ENGINE.cache = CACHE
    ENGINE.errors = ERRORS
    job_map = ENGINE.build_jobs()
    raw_data = {}
    for key, (fn, ttl) in job_map.items():
        raw_data[key] = cached(key, fn, ttl)
    return evaluate_snapshot(
        data=raw_data,
        is_valid=lambda k: k in CACHE and k not in ERRORS,
        retrieval_times={},
        errors=dict(ERRORS),
    )


def _print_cli_summary(result: dict) -> None:
    print(f"Robertson Monitor v{VERSION}")
    print(f"Verdict:           {result.get('verdict')}")
    print(f"Completed session: {result.get('completed_session')}")
    print(f"Model mode:        {result.get('model_mode')}")
    print(f"Updated:           {result.get('updated')}")
    print("-" * 72)
    for g in result.get("gates", []):
        print(f"  Gate {g['id']} [{g['status']:7s}] {g['name']:24s} | {g['detail']}")
    print("-" * 72)
    errs = result.get("errors") or {}
    if errs:
        print(f"Failed feeds ({len(errs)}):")
        for key, msg in sorted(errs.items()):
            print(f"  - {key}: {msg}")
    else:
        print("All configured public feeds retrieved cleanly.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="robertson-monitor",
        description="Local credit–equity divergence dashboard (Robertson Monitor).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    parser.add_argument(
        "--interval",
        type=int,
        default=120,
        help="Background scan cadence in seconds, minimum 60 (default: 120)",
    )
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single live scan, print terminal summary, and exit",
    )
    parser.add_argument(
        "--export",
        type=Path,
        default=None,
        help="Optional path to write a JSON snapshot after scanning (used with --once)",
    )
    parser.add_argument(
        "--user-agent",
        default=None,
        help="Override outbound HTTP User-Agent string",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.user_agent:
        set_user_agent(args.user_agent)

    engine = MonitorEngine()

    if args.once:
        result = engine.scan(force=True)
        _print_cli_summary(result)
        if args.export:
            args.export.parent.mkdir(parents=True, exist_ok=True)
            args.export.write_text(
                json.dumps(
                    result,
                    indent=2,
                    allow_nan=False,
                    default=lambda v: bool(v) if isinstance(v, np.bool_) else str(v),
                ),
                encoding="utf-8",
            )
            print(f"Snapshot exported to {args.export}")
        return 0

    server = create_server(engine, host=args.host, port=args.port)
    Thread(target=engine.run_loop, args=(max(60, args.interval),), daemon=True).start()
    url = f"http://{args.host}:{args.port}"
    print(f"Robertson Monitor v{VERSION}: {url} — Ctrl+C to stop", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
