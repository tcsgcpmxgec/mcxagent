"""Faster trend read from closed bars only. Pure functions, no lookahead.

Three votes, each +1 (bullish), -1 (bearish) or 0:
  1. swing structure: the last two swing highs AND last two swing lows both rising / both falling
  2. VWAP: close on one side of the session VWAP AND the VWAP sloping the same way over SLOPE_BARS
  3. opening range: close beyond the first OPENING_RANGE_BARS bars of the session
Score >= +2 is BULLISH, <= -2 is BEARISH, otherwise NEUTRAL. The counts are named assumptions.
"""

from __future__ import annotations

from typing import Any, Final

from core.levels import session_vwap, swing_points

OPENING_RANGE_BARS: Final[int] = 6   # 30 minutes of 5-minute bars
SLOPE_BARS: Final[int] = 6
MIN_SESSION_BARS: Final[int] = 8


def swing_vote(window: list[dict[str, Any]]) -> int:
    pts = swing_points(window)
    highs = [p.price for p in pts if p.kind == "SWING_HIGH"]
    lows = [p.price for p in pts if p.kind == "SWING_LOW"]
    if len(highs) < 2 or len(lows) < 2:
        return 0
    if highs[-1] > highs[-2] and lows[-1] > lows[-2]:
        return 1
    if highs[-1] < highs[-2] and lows[-1] < lows[-2]:
        return -1
    return 0


def vwap_vote(session: list[dict[str, Any]], close: float) -> int:
    if len(session) < MIN_SESSION_BARS:
        return 0
    now = session_vwap(session)
    before = session_vwap(session[:-SLOPE_BARS])
    if now is None or before is None:
        return 0
    if close > now and now > before:
        return 1
    if close < now and now < before:
        return -1
    return 0


def opening_range_vote(session: list[dict[str, Any]], close: float) -> int:
    if len(session) <= OPENING_RANGE_BARS:
        return 0
    first = session[:OPENING_RANGE_BARS]
    hi = max(float(r["high"]) for r in first)
    lo = min(float(r["low"]) for r in first)
    if close > hi:
        return 1
    if close < lo:
        return -1
    return 0


def fast_trend(window: list[dict[str, Any]], session: list[dict[str, Any]], close: float) -> tuple[str, str]:
    """(bias, detail). `session` is the current session's closed bars, `window` the bars used for swings."""
    s, v, o = swing_vote(window), vwap_vote(session, close), opening_range_vote(session, close)
    score = s + v + o
    bias = "BULLISH" if score >= 2 else ("BEARISH" if score <= -2 else "NEUTRAL")
    return bias, f"swing {s:+d}, vwap {v:+d}, opening range {o:+d}"
