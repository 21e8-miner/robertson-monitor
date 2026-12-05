"""Concurrent data-refresh engine, thread-safe TTL cache, and scan history."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
import time
from typing import Any, Callable

from .analytics import evaluate_snapshot
from .calendar_utils import now_ny
from .config import (
    CDS_ISSUERS,
    CREDIT_SERIES,
    EQUITY_SYMBOLS,
    FORCE_REFRESH_COOLDOWN,
    MACRO_SERIES,
    NY_TZ,
    TTL_CDS,
    TTL_CREDIT,
    TTL_EQUITY,
    TTL_MACRO,
    TTL_OPTIONS,
    TTL_RATE,
    TTL_TAX,
    VERSION,
)
from .fetchers import (
    fetch_cds,
    fetch_fred,
    fetch_moontower_cockpit,
    fetch_treasury_withholding,
    fetch_yahoo_price,
    get_moontower_api_key,
)


def initial_state() -> dict[str, Any]:
    """Return the clean pre-scan state."""
    return {
        "version": VERSION,
        "phase": "starting",
        "verdict": "Waiting for first source retrieval",
        "severity": "incomplete",
        "macro_confirmed": False,
        "gates": [],
        "credit": [],
        "equity": [],
        "cds": [],
        "macro": [],
        "labor_context": [],
        "dd": [],
        "options": [],
        "options_summary": {"enabled": False, "count": 0, "inverted_count": 0, "ai_median_iv30": None, "date": None},
        "errors": {},
        "charts": {},
        "cache_meta": {},
        "scan_history": [],
    }


class MonitorEngine:
    """Thread-safe scan coordinator with in-memory TTL caching and scan log."""

    def __init__(
        self,
        issuer_csv_path: Path | None = None,
        max_workers: int = 8,
        history_size: int = 50,
    ) -> None:
        self.issuer_csv_path = issuer_csv_path
        self.max_workers = max_workers
        self.cache: dict[str, tuple[float, Any, int]] = {}
        self.errors: dict[str, str] = {}
        self.cache_lock = Lock()
        self.state_lock = Lock()
        self.scan_lock = Lock()
        self.wake_event = Event()
        self.state: dict[str, Any] = initial_state()
        self.scan_history: deque[dict[str, Any]] = deque(maxlen=history_size)
        self._last_force_ts: float = 0.0
        self._force_pending: bool = False
        self._scan_in_progress: bool = False

    def build_jobs(self) -> dict[str, tuple[Callable[[], Any], int]]:
        """Construct the mapping of feed key -> (fetcher_callable, ttl_seconds)."""
        jobs: dict[str, tuple[Callable[[], Any], int]] = {}
        for name, sid in CREDIT_SERIES.items():
            jobs[name] = (lambda s=sid: fetch_fred(s), TTL_CREDIT)
        for name, sid in MACRO_SERIES.items():
            ttl = TTL_RATE if name == "1Y Treasury" else TTL_MACRO
            jobs[name] = (lambda s=sid: fetch_fred(s), ttl)
        for sym in EQUITY_SYMBOLS:
            jobs[sym] = (lambda s=sym: fetch_yahoo_price(s), TTL_EQUITY)
        for ticker, slug in CDS_ISSUERS.items():
            jobs[f"CDS {ticker}"] = (lambda sl=slug: fetch_cds(sl), TTL_CDS)
        jobs["Treasury withholding"] = (fetch_treasury_withholding, TTL_TAX)
        if get_moontower_api_key():
            jobs["Moontower options"] = (fetch_moontower_cockpit, TTL_OPTIONS)
        return jobs

    def cached(
        self,
        key: str,
        func: Callable[[], Any],
        ttl: int,
        force: bool = False,
    ) -> Any:
        """Fetch key through the thread-safe in-memory TTL cache."""
        now_ts = time.time()
        with self.cache_lock:
            entry = self.cache.get(key)
            has_error = key in self.errors
        if entry is not None and not force and not has_error and (now_ts - entry[0]) < ttl:
            return entry[1]

        try:
            value = func()
            fetched_ts = time.time()
            with self.cache_lock:
                self.cache[key] = (fetched_ts, value, ttl)
                self.errors.pop(key, None)
            return value
        except Exception as exc:
            with self.cache_lock:
                self.errors[key] = str(exc)[:300]
            # Preserve last successful data for display while blocking affected gates.
            return entry[1] if entry is not None else None

    def is_valid(self, key: str) -> bool:
        """Return True iff key has a cached value and did not fail on its last fetch."""
        with self.cache_lock:
            return key in self.cache and key not in self.errors

    def scan(
        self,
        force: bool = False,
        jobs: dict[str, tuple[Callable[[], Any], int]] | None = None,
    ) -> dict[str, Any]:
        """Run a full concurrent source scan and return the evaluated state."""
        with self.scan_lock:
            started = time.perf_counter()
            with self.state_lock:
                self._scan_in_progress = True
                self.state["scanning"] = True

            job_map = jobs if jobs is not None else self.build_jobs()
            try:
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    futures = {
                        key: pool.submit(self.cached, key, fn, ttl, force)
                        for key, (fn, ttl) in job_map.items()
                    }
                    raw_data = {key: fut.result() for key, fut in futures.items()}

                now_ts = time.time()
                with self.cache_lock:
                    retrieval_times = {
                        k: datetime.fromtimestamp(ts, NY_TZ).isoformat()
                        for k, (ts, _, _) in self.cache.items()
                    }
                    errors_snapshot = dict(self.errors)
                    cache_meta = {
                        k: {
                            "fetched_at": datetime.fromtimestamp(ts, NY_TZ).isoformat(),
                            "ttl": ttl,
                            "expires_in": max(0, int(ttl - (now_ts - ts))),
                            "ok": k not in self.errors,
                        }
                        for k, (ts, _, ttl) in self.cache.items()
                    }

                result = evaluate_snapshot(
                    data=raw_data,
                    is_valid=self.is_valid,
                    retrieval_times=retrieval_times,
                    errors=errors_snapshot,
                    cache_meta=cache_meta,
                    issuer_csv_path=self.issuer_csv_path,
                )
                duration_ms = int((time.perf_counter() - started) * 1000)

                history_entry = {
                    "updated": result["updated"],
                    "verdict": result["verdict"],
                    "severity": result["severity"],
                    "gates": {g["id"]: g["status"] for g in result["gates"]},
                    "failed_count": len(errors_snapshot),
                    "duration_ms": duration_ms,
                    "forced": force,
                }
                self.scan_history.appendleft(history_entry)

                result["version"] = VERSION
                result["duration_ms"] = duration_ms
                result["scanning"] = False
                result["scan_history"] = list(self.scan_history)

                with self.state_lock:
                    self.state = result
                    self._scan_in_progress = False
                return result
            except Exception as exc:
                with self.state_lock:
                    self._scan_in_progress = False
                    self.state = {
                        **self.state,
                        "phase": "error",
                        "scanning": False,
                        "fatal": str(exc),
                        "updated": now_ny().isoformat(),
                        "verdict": "SCAN FAILED — previous data only",
                        "severity": "incomplete",
                    }
                raise

    def request_refresh(self, force: bool = False) -> tuple[bool, str]:
        """Wake the background loop for an immediate scan.

        When force=True, enforces a short cooldown to protect public endpoints.
        """
        if force:
            now_ts = time.time()
            remaining = int(FORCE_REFRESH_COOLDOWN - (now_ts - self._last_force_ts))
            if remaining > 0:
                return False, f"Force refresh cooldown active ({remaining}s remaining)"
            self._last_force_ts = now_ts
            self._force_pending = True
        self.wake_event.set()
        return True, "Force refresh queued" if force else "Refresh queued"

    def get_state(self) -> dict[str, Any]:
        """Return a thread-safe shallow copy of the current dashboard state."""
        with self.state_lock:
            return dict(self.state)

    def run_loop(self, interval: int, stop_event: Event | None = None) -> None:
        """Continuously scan on the configured interval until stopped."""
        wait_interval = max(60, int(interval))
        while stop_event is None or not stop_event.is_set():
            force = self._force_pending
            self._force_pending = False
            try:
                self.scan(force=force)
            except Exception:
                # Error state is already recorded inside self.state by scan().
                pass
            self.wake_event.wait(wait_interval)
            self.wake_event.clear()
