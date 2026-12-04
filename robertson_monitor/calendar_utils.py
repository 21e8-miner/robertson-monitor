"""NYSE session calendar utilities for Robertson Monitor."""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache

import exchange_calendars as xc
import pandas as pd

from .config import NY_TZ


@lru_cache(maxsize=1)
def get_calendar() -> xc.ExchangeCalendar:
    """Return the cached NYSE (XNYS) trading calendar."""
    return xc.get_calendar("XNYS")


def now_ny() -> datetime:
    """Return the current timezone-aware timestamp in America/New_York."""
    return datetime.now(NY_TZ)


def iso_date(value: pd.Timestamp | datetime | str) -> str:
    """Format a date-like value as YYYY-MM-DD."""
    return pd.Timestamp(value).strftime("%Y-%m-%d")


def completed_session(as_of: datetime | None = None) -> pd.Timestamp:
    """Return the most recent completed NYSE session.

    A session is treated as completed 15 minutes after its scheduled close
    to allow end-of-day data feeds to settle.
    """
    cal = get_calendar()
    current = as_of or now_ny()
    day = pd.Timestamp(current.date())

    # Clamp safely if local clock exceeds the installed calendar's last session.
    if day > cal.last_session:
        return cal.last_session

    if cal.is_session(day):
        close_utc = cal.session_close(day)
        current_utc = pd.Timestamp(current).tz_convert("UTC")
        if current_utc >= close_utc + pd.Timedelta(minutes=15):
            return day
        return cal.previous_session(day)

    return cal.date_to_session(day, direction="previous")


def trading_sessions(start, end) -> pd.DatetimeIndex:
    """Return tz-naive NYSE trading sessions in [start, end] inclusive."""
    start_ts = pd.Timestamp(start).normalize()
    end_ts = pd.Timestamp(end).normalize()
    if start_ts.tzinfo is not None:
        start_ts = start_ts.tz_localize(None)
    if end_ts.tzinfo is not None:
        end_ts = end_ts.tz_localize(None)
    if start_ts > end_ts:
        return pd.DatetimeIndex([])

    cal = get_calendar()
    clamped_start = max(start_ts, cal.first_session)
    clamped_end = min(end_ts, cal.last_session)
    if clamped_start > clamped_end:
        return pd.DatetimeIndex([])

    idx = pd.DatetimeIndex(cal.sessions_in_range(clamped_start, clamped_end))
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    return idx


def session_age(date_val, as_of_completed: pd.Timestamp | None = None) -> int:
    """Return the number of completed NYSE sessions strictly after date_val."""
    target_end = as_of_completed if as_of_completed is not None else completed_session()
    next_day = pd.Timestamp(date_val).normalize() + pd.Timedelta(days=1)
    return max(0, len(trading_sessions(next_day, target_end)))
