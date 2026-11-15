"""Candle shape at the nearest level. Plain arithmetic on one closed bar; no pattern guessing.

An entry is refused when the signal bar argues against it:
  * the close sits in the wrong half of its own range (LONG needs the upper half, SHORT the lower half)
  * the bar was REJECTED at the level in front of the trade: a wick of at least WICK_REJECT_FRACTION of the
    bar's range reaching within NEAR_LEVEL_ATR of the next resistance (LONG) or support (SHORT)
  * the entry is stretched: the close is more than max_extension_atr ATR away from the session VWAP
    (the entry is a chase, not a pullback)
"""

from __future__ import annotations

from typing import Any, Final

CLOSE_POS_MIN: Final[float] = 0.5
WICK_REJECT_FRACTION: Final[float] = 0.35
NEAR_LEVEL_ATR: Final[float] = 0.25


def candle_features(bar: dict[str, Any]) -> dict[str, float]:
    o, h, lo, c = (float(bar[k]) for k in ("open", "high", "low", "close"))
    rng = h - lo
    if rng <= 0:
        return {"range": 0.0, "body_pct": 0.0, "upper_wick_pct": 0.0, "lower_wick_pct": 0.0, "close_pos": 0.5}
    return {
        "range": round(rng, 4),
        "body_pct": round(abs(c - o) / rng, 4),
        "upper_wick_pct": round((h - max(o, c)) / rng, 4),
        "lower_wick_pct": round((min(o, c) - lo) / rng, 4),
        "close_pos": round((c - lo) / rng, 4),
    }


def check_entry(
    direction: str, bar: dict[str, Any], *, atr: float, support: float | None, resistance: float | None,
    vwap: float | None, max_extension_atr: float,
) -> tuple[bool, str, dict[str, float]]:
    f = candle_features(bar)
    h, lo, c = float(bar["high"]), float(bar["low"]), float(bar["close"])
    near = NEAR_LEVEL_ATR * atr
    if direction == "LONG":
        if f["close_pos"] < CLOSE_POS_MIN:
            return False, f"signal bar closed in the lower half of its range ({f['close_pos']:.2f})", f
        if resistance is not None and h >= resistance - near and f["upper_wick_pct"] >= WICK_REJECT_FRACTION:
            return False, f"rejected at resistance {resistance:.2f} (upper wick {f['upper_wick_pct']:.0%} of the bar)", f
        if vwap is not None and max_extension_atr > 0 and atr > 0 and (c - vwap) > max_extension_atr * atr:
            return False, f"stretched {(c - vwap) / atr:.1f} ATR above VWAP (chasing)", f
    elif direction == "SHORT":
        if f["close_pos"] > 1.0 - CLOSE_POS_MIN:
            return False, f"signal bar closed in the upper half of its range ({f['close_pos']:.2f})", f
        if support is not None and lo <= support + near and f["lower_wick_pct"] >= WICK_REJECT_FRACTION:
            return False, f"rejected at support {support:.2f} (lower wick {f['lower_wick_pct']:.0%} of the bar)", f
        if vwap is not None and max_extension_atr > 0 and atr > 0 and (vwap - c) > max_extension_atr * atr:
            return False, f"stretched {(vwap - c) / atr:.1f} ATR below VWAP (chasing)", f
    return True, "", f
