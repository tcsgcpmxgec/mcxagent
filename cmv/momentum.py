"""Component A: dual momentum on M1. Pure.

Absolute trend on the working timeframe: close > MA_fast > MA_slow = UP, close < MA_fast < MA_slow = DOWN.
Daily bias (optional): last daily close vs its 20/60-day averages, same rule; it must agree (or the trend is NONE).
Breakout: the newest closed bar closes beyond the high (UP) / low (DOWN) of the previous N bars.
Strength = (close - MA_slow) / ATR, signed (positive for UP).
"""

from __future__ import annotations

from dataclasses import dataclass

from cmv.bars import Bar, atr
from cmv.config import CmvConfig


@dataclass(frozen=True, slots=True)
class Momentum:
    trend: str            # UP / DOWN / NONE
    breakout: bool        # the newest bar broke the N-bar range in the trend direction
    strength: float
    reason: str
    ma_fast: float = 0.0
    ma_slow: float = 0.0
    daily: str = "OFF"    # UP / DOWN / NONE / OFF / UNAVAILABLE


def _sma(xs: list[float], n: int) -> float:
    return sum(xs[-n:]) / n


def _state(closes: list[float], fast: int, slow: int) -> tuple[str, float, float]:
    f, s = _sma(closes, fast), _sma(closes, slow)
    c = closes[-1]
    if c > f > s:
        return "UP", f, s
    if c < f < s:
        return "DOWN", f, s
    return "NONE", f, s


def daily_bias(days: list[Bar], cfg: CmvConfig) -> str:
    if not cfg.daily_bias:
        return "OFF"
    if len(days) < cfg.daily_slow:
        return "UNAVAILABLE"
    return _state([d.c for d in days], cfg.daily_fast, cfg.daily_slow)[0]


def evaluate(bars: list[Bar], days: list[Bar], cfg: CmvConfig) -> Momentum:
    need = max(cfg.ma_slow, cfg.breakout_n + 1, cfg.atr_len + 1)
    if len(bars) < need:
        return Momentum("NONE", False, 0.0, f"momentum: {len(bars)} bars, need {need}")
    closes = [b.c for b in bars]
    st, f, s = _state(closes, cfg.ma_fast, cfg.ma_slow)
    a = atr(bars, cfg.atr_len)
    strength = round((closes[-1] - s) / a, 2) if a > 0 else 0.0
    prev = bars[-cfg.breakout_n - 1:-1]
    hi, lo = max(b.h for b in prev), min(b.l for b in prev)
    last = bars[-1]
    breakout = (st == "UP" and last.c > hi) or (st == "DOWN" and last.c < lo)
    if cfg.entry_mode == "pullback" and a > 0:
        # trend already confirmed; the bar dipped to the fast average and closed back in the trend direction
        band = cfg.pullback_band * a
        breakout = ((st == "UP" and last.l <= f + band and last.c > last.o and last.c > f)
                    or (st == "DOWN" and last.h >= f - band and last.c < last.o and last.c < f))
    db = daily_bias(days, cfg)
    trig = (f"pullback to MA{cfg.ma_fast}{' and rejection' if breakout else ''}" if cfg.entry_mode == "pullback"
            else f"{cfg.breakout_n}-bar range {lo:.0f}-{hi:.0f}{' broken' if breakout else ''}")
    base = (f"{cfg.timeframe_min}m close {last.c:.0f}, MA{cfg.ma_fast} {f:.0f}, MA{cfg.ma_slow} {s:.0f} -> {st}; "
            f"{trig}; daily {db}")
    if st != "NONE" and db == "UNAVAILABLE":
        return Momentum("NONE", breakout, strength, base + " (not enough daily history: fail closed)", f, s, db)
    if st != "NONE" and db not in ("OFF", st):
        return Momentum("NONE", breakout, strength, base + " (daily disagrees)", f, s, db)
    return Momentum(st, breakout, strength, base, f, s, db)
