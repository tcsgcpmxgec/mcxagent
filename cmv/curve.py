"""Component B: term-structure filter on spread = M1 - M2. Pure.

A raw `spread > 0` test is not used: on MCX the next month usually trades above the near month (cost of carry), and
the sign alone says little. Two relative methods (choose with CMV_SPREAD_METHOD; the backtest compares them):

  zscore  value  = z-score of the newest spread vs the previous `z_window` closed bars
  carry   value  = (spread + theoretical carry) / ATR, theoretical carry = M1 x rate x days between expiries / 365,
                   i.e. how far M1 trades above (tight) or below (loose) the price that pure carry implies

  carrymom value  = (spread - mean of the last `carry_days` DAILY closing spreads) / ATR, i.e. carry momentum: is the
                   curve tighter (+) or looser (-) than over the past days (idea from the carry-momentum literature,
                   adapted to an intraday entry)

All: change = value now - value `trend_bars` bars ago.
  supports LONG  when value >= +level (tight)  or change >= +z_change (tightening)
  supports SHORT when value <= -level (loose)  or change <= -z_change (loosening)
If both are true at once (e.g. tight but loosening fast) the curve is MIXED and supports neither side.
Tight = near month rich = prompt supply is scarce; loose = near month cheap = supply is ample.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import sqrt

from cmv.config import CmvConfig


@dataclass(frozen=True, slots=True)
class CurveState:
    signal: str             # TIGHT / TIGHTENING / LOOSE / LOOSENING / MIXED / NEUTRAL / UNAVAILABLE
    supports_long: bool
    supports_short: bool
    spread: float | None
    value: float | None     # z (zscore) or ATR units (carry)
    change: float | None
    reason: str


def _z(xs: list[float], i: int, w: int) -> float | None:
    """z-score of xs[i] against the `w` values before it."""
    if i - w < 0:
        return None
    win = xs[i - w:i]
    m = sum(win) / w
    var = sum((x - m) ** 2 for x in win) / w
    if var <= 0:
        return None
    return (xs[i] - m) / sqrt(var)


def values(spreads: list[float], m1: list[float], days_between: int | None, atr: float, cfg: CmvConfig,
           daily_spreads: list[float] | None = None) -> list[float | None]:
    if cfg.spread_method == "carrymom":
        d = (daily_spreads or [])[-cfg.carry_days:]
        if len(d) < cfg.carry_days or atr <= 0:
            return [None] * len(spreads)
        mean = sum(d) / len(d)
        return [(s - mean) / atr for s in spreads]
    if cfg.spread_method == "zscore":
        return [_z(spreads, i, cfg.z_window) for i in range(len(spreads))]
    if days_between is None or atr <= 0:
        return [None] * len(spreads)
    return [(s + p * cfg.carry_rate * days_between / 365.0) / atr for s, p in zip(spreads, m1)]


def evaluate(spreads: list[float], m1: list[float], days_between: int | None, atr: float, cfg: CmvConfig,
             daily_spreads: list[float] | None = None) -> CurveState:
    """`spreads`/`m1`: one value per closed working bar of M1 and M2 (aligned), oldest first."""
    if not spreads:
        return CurveState("UNAVAILABLE", False, False, None, None, None, "curve: no M2 prices")
    vals = values(spreads, m1, days_between, atr, cfg, daily_spreads)
    v = vals[-1]
    k = cfg.trend_bars
    prev = vals[-k - 1] if len(vals) > k else None
    if v is None:
        why = {"zscore": "not enough spread history", "carry": "M2 expiry or ATR unknown",
               "carrymom": f"needs {cfg.carry_days} days of daily spreads"}[cfg.spread_method]
        return CurveState("UNAVAILABLE", False, False, spreads[-1], None, None, f"curve ({cfg.spread_method}): {why}")
    level = cfg.z_level if cfg.spread_method == "zscore" else cfg.carry_band_atr
    ch = (v - prev) if prev is not None else None
    tight, loose = v >= level, v <= -level
    tightening = ch is not None and ch >= cfg.z_change
    loosening = ch is not None and ch <= -cfg.z_change
    up, down = tight or tightening, loose or loosening
    if up and down:
        sig = "MIXED"
        up = down = False
    elif tight:
        sig = "TIGHT"
    elif loose:
        sig = "LOOSE"
    elif tightening:
        sig = "TIGHTENING"
    elif loosening:
        sig = "LOOSENING"
    else:
        sig = "NEUTRAL"
    unit = {"zscore": "z", "carry": "ATR vs carry", "carrymom": f"ATR vs {cfg.carry_days}-day mean"}[cfg.spread_method]
    ch_txt = f"{ch:+.2f}" if ch is not None else "n/a"
    reason = (f"curve {sig}: spread {spreads[-1]:+.0f}, {cfg.spread_method} {v:+.2f} {unit} "
              f"(level ±{level:g}), change over {k} bars {ch_txt}")
    return CurveState(sig, up, down, spreads[-1], round(v, 3), round(ch, 3) if ch is not None else None, reason)
