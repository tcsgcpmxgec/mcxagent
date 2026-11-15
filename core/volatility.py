"""Volatility state from ATR and recent range. Pure functions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

# ASSUMPTIONS (fixed before looking at results; revisit only with the validation slice):
CONTRACTING_BELOW: Final[float] = 0.80  # current ATR / previous-session average ATR
EXPANDING_ABOVE: Final[float] = 1.25
RECENT_BARS: Final[int] = 6  # bars used for the short-term range ratio


@dataclass(frozen=True, slots=True)
class VolatilityState:
    atr: float
    prior_session_atr: float
    expansion_ratio: float  # atr / prior_session_atr
    recent_range_ratio: float  # mean true range of the last RECENT_BARS / atr
    state: str  # CONTRACTING | NORMAL | EXPANDING


def true_ranges(records: list[dict[str, Any]]) -> list[float]:
    out: list[float] = []
    prev_close: float | None = None
    for r in records:
        h, l, c = float(r["high"]), float(r["low"]), float(r["close"])
        tr = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
        out.append(tr)
        prev_close = c
    return out


def volatility_state(
    *, atr: float, prior_session_records: list[dict[str, Any]], window_records: list[dict[str, Any]]
) -> VolatilityState:
    prior_tr = true_ranges(prior_session_records)
    prior_atr = sum(prior_tr) / len(prior_tr) if prior_tr else atr
    ratio = atr / prior_atr if prior_atr > 0 else 1.0
    recent = true_ranges(window_records)[-RECENT_BARS:]
    recent_ratio = (sum(recent) / len(recent)) / atr if recent and atr > 0 else 1.0
    if ratio < CONTRACTING_BELOW:
        state = "CONTRACTING"
    elif ratio > EXPANDING_ABOVE:
        state = "EXPANDING"
    else:
        state = "NORMAL"
    return VolatilityState(round(atr, 4), round(prior_atr, 4), round(ratio, 4), round(recent_ratio, 4), state)
