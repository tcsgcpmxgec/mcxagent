"""MCX trading-session helpers: which bars are closed, which session a bar belongs to, previous-session HLC.

MCX crude trades one session per IST calendar day (09:00 to 23:30 IST, or 23:55 IST while US daylight
time is in force; only the close moves with the US clocks, the date boundary does not). So a session is
simply the IST date of the bar. Weekends and exchange holidays have no bars; "previous session" means
the latest earlier date that actually has bars.

Everything here is pure and tested with hand-checked fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from core.freshness import IST_TZ, parse_timestamp


class InsufficientHistoryError(ValueError):
    """Raised when the data does not contain a previous session to build the CPR from."""


@dataclass(frozen=True, slots=True)
class SessionWindow:
    """Bars the engine may use for one decision, plus the previous session's high/low/close."""

    records: list[dict[str, Any]]  # current + previous session, closed bars only, ascending
    current_date: date
    prior_date: date
    prior_hlc: tuple[float, float, float]
    dropped_forming_bar: bool


def session_date(ts: datetime) -> date:
    return ts.astimezone(IST_TZ).date()


def _bar_start(rec: dict[str, Any]) -> datetime | None:
    return parse_timestamp(rec.get("timestamp", rec.get("date")))


def prepare_session_window(
    records: list[dict[str, Any]],
    *,
    now: datetime,
    interval_minutes: int,
) -> SessionWindow:
    """Select the bars a decision at `now` may use.

    1. Only the newest contract if a `contract` column is present (never mix contracts).
    2. Only CLOSED bars: a bar starting at t is closed once t + interval <= now.
    3. Only the current session and the previous session (ATR, volume profile, trend).
    4. The previous session's high, low and close for the CPR.
    """
    rows = [dict(r) for r in records]
    if any("contract" in r for r in rows):
        newest = None
        for r in rows:
            ts = _bar_start(r)
            if ts is not None and (newest is None or ts >= newest[0]):
                newest = (ts, r.get("contract"))
        if newest is not None:
            rows = [r for r in rows if r.get("contract") == newest[1]]

    dated: list[tuple[datetime, dict[str, Any]]] = []
    for r in rows:
        ts = _bar_start(r)
        if ts is not None:
            dated.append((ts, r))
    dated.sort(key=lambda item: item[0])

    cutoff = now - timedelta(minutes=interval_minutes)
    closed = [(ts, r) for ts, r in dated if ts <= cutoff]
    dropped = len(closed) < len(dated)
    if not closed:
        raise InsufficientHistoryError("No closed candles available.")

    by_session: dict[date, list[dict[str, Any]]] = {}
    for ts, r in closed:
        by_session.setdefault(session_date(ts), []).append(r)
    dates = sorted(by_session)
    current = dates[-1]
    if len(dates) < 2:
        raise InsufficientHistoryError(
            f"Only one session ({current}) in the data; a previous session is needed for the CPR."
        )
    prior = dates[-2]
    prior_rows = by_session[prior]
    prior_hlc = (
        max(float(r["high"]) for r in prior_rows),
        min(float(r["low"]) for r in prior_rows),
        float(prior_rows[-1]["close"]),
    )
    window = prior_rows + by_session[current]
    return SessionWindow(window, current, prior, prior_hlc, dropped)
