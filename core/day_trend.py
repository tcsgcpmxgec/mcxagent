"""Shared intraday Day-Trend context (Session VWAP + 1-hour slope + Prior Day Close).

Used by trend-following and price-action engines (`CMV`, `CTB`, and optional `STR` filters)
to distinguish directional trend days from flat/range days using closed 15-minute MCX bars.

Definition (validated across Real MCX 75d, PROXY 6m, and PROXY 1y):
  * ``session_vwap``: cumulative mean of today's typical price ``(H + L + C) / 3`` from 09:00 IST.
  * ``slope``: change in ``session_vwap`` over the last 4 closed 15m bars (~1 hour; or since open).
  * ``pdc``: prior closed session's close (from ``daily_bars`` or previous date in ``bars15``;
    falls back to today's open when unavailable).
  * ``UP``:   ``close > session_vwap`` AND ``slope > 0.1 * atr`` AND ``close > pdc``
  * ``DOWN``: ``close < session_vwap`` AND ``slope < -0.1 * atr`` AND ``close < pdc``
  * ``FLAT``: otherwise (mixed, range-bound, or insufficient data)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from cmv.bars import Bar
from core.freshness import IST_TZ

SLOPE_BARS = 4
SLOPE_ATR_THRESHOLD = 0.10


@dataclass(frozen=True, slots=True)
class DayTrend:
    direction: str          # "UP" | "DOWN" | "FLAT"
    vwap: float
    slope: float
    pdc: float
    close: float
    detail: str


def _ist_date(b: Bar):
    return b.start.astimezone(IST_TZ).date() if b.start.tzinfo is not None else b.start.date()


def evaluate_day_trend(
    bars15: Sequence[Bar],
    atr: float,
    daily_bars: Sequence[Bar] | None = None,
) -> DayTrend:
    """Evaluate today's intraday trend on the latest closed 15-minute bar."""
    if not bars15 or atr <= 0:
        c = float(bars15[-1].c) if bars15 else 0.0
        return DayTrend("FLAT", c, 0.0, c, c, "day_trend: insufficient bars/atr")

    last = bars15[-1]
    today = _ist_date(last)
    today_bars = [b for b in bars15 if _ist_date(b) == today]
    if not today_bars:
        return DayTrend("FLAT", last.c, 0.0, last.c, last.c, "day_trend: no today bars")

    # Resolve prior day close (PDC) strictly from sessions BEFORE today
    pdc: float | None = None
    if daily_bars:
        closed_days = [d for d in daily_bars if _ist_date(d) < today]
        if closed_days:
            pdc = float(closed_days[-1].c)
    if pdc is None:
        prev_bars = [b for b in bars15 if _ist_date(b) < today]
        if prev_bars:
            pdc = float(prev_bars[-1].c)
    if pdc is None:
        pdc = float(today_bars[0].o)

    # Cumulative typical-price session VWAP & 1-hour slope
    tp_sum = 0.0
    vwaps: list[float] = []
    for idx, b in enumerate(today_bars, 1):
        tp_sum += (b.h + b.l + b.c) / 3.0
        vwaps.append(tp_sum / idx)

    vw = vwaps[-1]
    slope = vw - (vwaps[-(SLOPE_BARS + 1)] if len(vwaps) > SLOPE_BARS else vwaps[0])
    close = float(last.c)
    thr = SLOPE_ATR_THRESHOLD * atr

    if close > vw and slope > thr and close > pdc:
        direction = "UP"
    elif close < vw and slope < -thr and close < pdc:
        direction = "DOWN"
    else:
        direction = "FLAT"

    detail = (
        f"DAY={direction} (c={close:.1f}, vwap={vw:.1f}, slope={slope:+.1f}, "
        f"pdc={pdc:.1f}, thr={thr:.1f})"
    )
    return DayTrend(
        direction=direction,
        vwap=round(vw, 2),
        slope=round(slope, 2),
        pdc=round(pdc, 2),
        close=round(close, 2),
        detail=detail,
    )
