"""Structure-shift (change of character) setup. Pure function on closed session bars, no lookahead.

Fixed before any backtest result (2026-11-16), so it is not tuned to the day that motivated it:

SHORT when the trend read is BULLISH or NEUTRAL and
  1. the latest close is below the most recent CONFIRMED session swing low (fractal, core.levels rules),
  2. the previous close was still at or above it (a fresh break, fires once),
  3. the highest high since that swing low is at least MIN_LEG_ATR ATR above it (there was a leg to reverse).
LONG is the mirror (trend BEARISH or NEUTRAL, close above the most recent swing high after a down leg).

It exists because the trend vote (core.trend) anchors on the opening range and the session VWAP, which lag a
reversal by an hour or more; the trend-only engine then blocks every trade in the new direction.
"""

from __future__ import annotations

from typing import Any, Final

from core.levels import SWING_LEFT, SWING_RIGHT

MIN_LEG_ATR: Final[float] = 1.0


def _swings(rows: list[dict[str, Any]]) -> list[tuple[int, str, float]]:
    """(index, kind, price) of fractal swings, same rule as core.levels.swing_points; newest bars never qualify."""
    out: list[tuple[int, str, float]] = []
    n = len(rows)
    for i in range(SWING_LEFT, n - SWING_RIGHT):
        hi, lo = float(rows[i]["high"]), float(rows[i]["low"])
        if all(hi > float(rows[j]["high"]) for j in range(i - SWING_LEFT, i)) and all(
            hi >= float(rows[j]["high"]) for j in range(i + 1, i + SWING_RIGHT + 1)
        ):
            out.append((i, "SWING_HIGH", hi))
        if all(lo < float(rows[j]["low"]) for j in range(i - SWING_LEFT, i)) and all(
            lo <= float(rows[j]["low"]) for j in range(i + 1, i + SWING_RIGHT + 1)
        ):
            out.append((i, "SWING_LOW", lo))
    return out


def structure_shift(session: list[dict[str, Any]], trend_bias: str, atr: float,
                    min_leg_atr: float = MIN_LEG_ATR) -> tuple[str | None, str]:
    """(side, why). side is LONG/SHORT on a fresh structure break against the trend read, else None."""
    if atr <= 0 or len(session) < SWING_LEFT + SWING_RIGHT + 2:
        return None, "reversal: not enough session bars"
    # Swings are confirmed on bars before the signal bar, so the break is judged against known structure only.
    swings = _swings(session[:-1])
    close, prev = float(session[-1]["close"]), float(session[-2]["close"])
    if trend_bias in ("BULLISH", "NEUTRAL"):
        lows = [s for s in swings if s[1] == "SWING_LOW"]
        if lows:
            idx, _, level = lows[-1]
            leg = max(float(r["high"]) for r in session[idx:]) - level
            if close < level <= prev:
                if leg >= min_leg_atr * atr:
                    return "SHORT", f"close {close:.0f} broke swing low {level:.0f} after a {leg:.0f} pt leg up"
                return None, f"reversal: leg up only {leg:.0f} pts (< {min_leg_atr:g} ATR)"
    if trend_bias in ("BEARISH", "NEUTRAL"):
        highs = [s for s in swings if s[1] == "SWING_HIGH"]
        if highs:
            idx, _, level = highs[-1]
            leg = level - min(float(r["low"]) for r in session[idx:])
            if close > level >= prev:
                if leg >= min_leg_atr * atr:
                    return "LONG", f"close {close:.0f} broke swing high {level:.0f} after a {leg:.0f} pt leg down"
                return None, f"reversal: leg down only {leg:.0f} pts (< {min_leg_atr:g} ATR)"
    return None, "reversal: no fresh structure break"
