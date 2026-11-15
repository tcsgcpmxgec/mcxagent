"""Immediate support and resistance from closed bars. Pure functions, no I/O.

Level sources (all derived from data in hand, nothing hand-typed):
- previous session high / low / close, CPR (pivot, BC, TC) and classic R1 / S1
- value area high / low and POC of the current + previous session volume profile
- current-session VWAP
- swing highs / lows (fractals) found on closed bars
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

# ASSUMPTION: a swing needs this many lower (higher) bars on each side to count as a fractal.
SWING_LEFT: Final[int] = 2
SWING_RIGHT: Final[int] = 2


@dataclass(frozen=True, slots=True)
class Level:
    price: float
    kind: str


def pivot_levels(prior_high: float, prior_low: float, prior_close: float) -> dict[str, float]:
    pivot = (prior_high + prior_low + prior_close) / 3.0
    bc = (prior_high + prior_low) / 2.0
    tc = 2.0 * pivot - bc
    return {
        "PIVOT": pivot,
        "CPR_BC": bc,
        "CPR_TC": tc,
        "R1": 2.0 * pivot - prior_low,
        "S1": 2.0 * pivot - prior_high,
    }


def session_vwap(records: list[dict[str, Any]]) -> float | None:
    """Volume-weighted typical price of the given bars; None when there is no volume."""
    num = den = 0.0
    for r in records:
        vol = max(float(r.get("volume", 0.0)), 0.0)
        tp = (float(r["high"]) + float(r["low"]) + float(r["close"])) / 3.0
        num += tp * vol
        den += vol
    return num / den if den > 0 else None


def swing_points(
    records: list[dict[str, Any]], left: int = SWING_LEFT, right: int = SWING_RIGHT
) -> list[Level]:
    """Fractal swing highs/lows. The newest `right` bars can never be swings (not confirmed yet)."""
    out: list[Level] = []
    n = len(records)
    for i in range(left, n - right):
        hi = float(records[i]["high"])
        lo = float(records[i]["low"])
        if all(hi > float(records[j]["high"]) for j in range(i - left, i)) and all(
            hi >= float(records[j]["high"]) for j in range(i + 1, i + right + 1)
        ):
            out.append(Level(hi, "SWING_HIGH"))
        if all(lo < float(records[j]["low"]) for j in range(i - left, i)) and all(
            lo <= float(records[j]["low"]) for j in range(i + 1, i + right + 1)
        ):
            out.append(Level(lo, "SWING_LOW"))
    return out


def build_levels(
    *,
    prior_hlc: tuple[float, float, float],
    window: list[dict[str, Any]],
    current_session: list[dict[str, Any]],
    poc: float | None = None,
    vah: float | None = None,
    val: float | None = None,
) -> list[Level]:
    ph, pl, pc = prior_hlc
    levels = [Level(ph, "PRIOR_HIGH"), Level(pl, "PRIOR_LOW"), Level(pc, "PRIOR_CLOSE")]
    levels += [Level(v, k) for k, v in pivot_levels(ph, pl, pc).items()]
    for price, kind in ((poc, "POC"), (vah, "VAH"), (val, "VAL")):
        if price is not None:
            levels.append(Level(float(price), kind))
    vwap = session_vwap(current_session)
    if vwap is not None:
        levels.append(Level(vwap, "VWAP"))
    levels += swing_points(window)
    return levels


def nearest_levels(price: float, levels: list[Level]) -> tuple[Level | None, Level | None]:
    """(nearest support strictly below price, nearest resistance strictly above price)."""
    below = [lv for lv in levels if lv.price < price]
    above = [lv for lv in levels if lv.price > price]
    support = max(below, key=lambda lv: lv.price) if below else None
    resistance = min(above, key=lambda lv: lv.price) if above else None
    return support, resistance
