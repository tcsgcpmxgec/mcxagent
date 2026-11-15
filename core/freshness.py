"""Freshness gate: decide whether live data is good enough to produce a signal.

Fails closed. Anything missing, unparseable, stale or not from Kite means NO signal.
Thresholds are named settings (assumptions, see inline comments), overridable by env.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from typing import Any, Final

IST_TZ: Final[timezone] = timezone(timedelta(hours=5, minutes=30))

# ASSUMPTION: a Kite quote older than 90s during market hours is not "live" for 5-minute decisions.
MAX_TICK_AGE_SECONDS: Final[float] = float(os.getenv("MAX_TICK_AGE_SECONDS", "90"))
# ASSUMPTION: the newest candle may be at most 2 intervals old while the market is open
# (the forming candle is 0..1 intervals old; the 2nd allows for one delayed bar).
MAX_CANDLE_AGE_INTERVALS: Final[float] = float(os.getenv("MAX_CANDLE_AGE_INTERVALS", "2"))

LIVE_TICK_SOURCE: Final[str] = "KITE_CONNECT_QUOTE"
LIVE_CANDLE_SOURCE: Final[str] = "KITE_CONNECT_API"

STATUS_OK: Final[str] = "OK"
STATUS_NO_LIVE_DATA: Final[str] = "NO_LIVE_DATA"
STATUS_MARKET_CLOSED: Final[str] = "MARKET_CLOSED"
STATUS_SESSION_EXPIRED: Final[str] = "SESSION_EXPIRED"


@dataclass(frozen=True, slots=True)
class FreshnessResult:
    status: str
    reason: str = ""
    tick_age_s: float | None = None
    candle_age_s: float | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


def parse_timestamp(value: Any) -> datetime | None:
    """Parse datetime/pandas Timestamp/ISO string. Naive values are Kite IST wall-clock times."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        elif hasattr(value, "to_pydatetime"):
            dt = value.to_pydatetime()
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST_TZ)
    return dt


def interval_minutes(interval: str) -> int:
    """'5minute' -> 5, '15minute' -> 15, 'minute' -> 1."""
    digits = "".join(ch for ch in interval if ch.isdigit())
    return int(digits) if digits else 1


def check_freshness(
    *,
    tick_ts: Any,
    tick_source: str,
    last_candle_ts: Any,
    candle_source: str,
    interval: str,
    now: datetime,
    max_tick_age_s: float = MAX_TICK_AGE_SECONDS,
    max_candle_age_intervals: float = MAX_CANDLE_AGE_INTERVALS,
) -> FreshnessResult:
    """Validate that tick and candles are live Kite data and recent. Call only while the market is open."""
    if tick_source != LIVE_TICK_SOURCE:
        return FreshnessResult(STATUS_NO_LIVE_DATA, f"tick source is {tick_source!r}, not live Kite quote")
    if candle_source != LIVE_CANDLE_SOURCE:
        return FreshnessResult(STATUS_NO_LIVE_DATA, f"candle source is {candle_source!r}, not live Kite history")

    tick_dt = parse_timestamp(tick_ts)
    if tick_dt is None:
        return FreshnessResult(STATUS_NO_LIVE_DATA, "tick has no usable exchange timestamp")
    candle_dt = parse_timestamp(last_candle_ts)
    if candle_dt is None:
        return FreshnessResult(STATUS_NO_LIVE_DATA, "latest candle has no usable timestamp")

    tick_age = (now - tick_dt).total_seconds()
    candle_age = (now - candle_dt).total_seconds()
    if tick_age < -5:
        return FreshnessResult(STATUS_NO_LIVE_DATA, "tick timestamp is in the future", tick_age, candle_age)
    if tick_age > max_tick_age_s:
        return FreshnessResult(
            STATUS_NO_LIVE_DATA, f"tick is {tick_age:.0f}s old (max {max_tick_age_s:.0f}s)", tick_age, candle_age
        )
    max_candle_age_s = max_candle_age_intervals * interval_minutes(interval) * 60
    if candle_age > max_candle_age_s:
        return FreshnessResult(
            STATUS_NO_LIVE_DATA,
            f"latest candle is {candle_age:.0f}s old (max {max_candle_age_s:.0f}s)",
            tick_age,
            candle_age,
        )
    return FreshnessResult(STATUS_OK, "", tick_age, candle_age)
