"""Market structure, top-down HTF analysis, and cycle stage detector from *The Candlestick Trading Bible*.

Encodes:
  - Confirmed swing highs/lows (``k`` bars either side; strictly zero look-ahead).
  - Top-down HTF bias from completed 1H bars + closed prior-day bars (book p.70-75).
  - Working-timeframe regime: ``TREND_UP`` | ``TREND_DOWN`` | ``RANGE`` | ``CHOP`` (book p.51-69).
  - Market stage: ``BALANCE`` | ``BREAKOUT`` | ``IMPULSE`` | ``RETRACEMENT`` | ``EXHAUSTION``
    (matching *The Candlestick Trading Bible* and ``docs/analysis/2026-11-17_20_book_reading.md``).
  - Active impulse leg for 50%-61.8% Fibonacci retracement confluence (book p.96, 120-121, 154-155).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from cmv.bars import Bar
from ctb.config import CtbConfig
from ctb.patterns import bar_body, bar_range, is_doji, lower_wick, upper_wick


@dataclass(frozen=True, slots=True)
class SwingPoint:
    index: int
    time: datetime
    price: float
    kind: str  # HIGH | LOW


@dataclass(frozen=True, slots=True)
class HtfContext:
    bias: str                              # UP | DOWN | NEUTRAL
    major_levels: tuple[tuple[float, str], ...]   # (price, label)
    reason: str


@dataclass(frozen=True, slots=True)
class MarketStructure:
    regime: str                  # TREND_UP | TREND_DOWN | RANGE | CHOP
    stage: str                   # BALANCE | BREAKOUT | IMPULSE | RETRACEMENT | EXHAUSTION
    ema8: float
    ema21: float
    ema21_slope: float
    range_low: float | None
    range_high: float | None
    fib_50: float | None         # 50% retracement of active impulse (trend only)
    fib_618: float | None        # 61.8% retracement of active impulse (trend only)
    swings: tuple[SwingPoint, ...]
    detail: str


def ema_series(values: Sequence[float], period: int) -> list[float]:
    if not values or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def confirmed_swings(bars: Sequence[Bar], k: int = 2) -> list[SwingPoint]:
    """Strict non-look-ahead swing highs/lows: pivot at ``i`` is only emitted once ``i + k < len(bars)``."""
    n = len(bars)
    if n < 2 * k + 1:
        return []
    out: list[SwingPoint] = []
    for i in range(k, n - k):
        hi = bars[i].h
        lo = bars[i].l
        if all(hi >= bars[j].h for j in range(i - k, i + k + 1) if j != i) and any(
            hi > bars[j].h for j in range(i - k, i + k + 1) if j != i
        ):
            out.append(SwingPoint(i, bars[i].start, hi, "HIGH"))
        if all(lo <= bars[j].l for j in range(i - k, i + k + 1) if j != i) and any(
            lo < bars[j].l for j in range(i - k, i + k + 1) if j != i
        ):
            out.append(SwingPoint(i, bars[i].start, lo, "LOW"))
    return out


def resample_1h(bars15: Sequence[Bar]) -> list[Bar]:
    """Completed 1-hour bars anchored at 09:00 IST from closed 15m bars (incomplete bucket dropped)."""
    buckets: dict[datetime, list[Bar]] = {}
    for b in bars15:
        anchor = b.start.replace(hour=9, minute=0, second=0, microsecond=0)
        slot = int((b.start - anchor) // timedelta(minutes=60))
        if slot < 0:
            continue
        start = anchor + timedelta(minutes=60 * slot)
        buckets.setdefault(start, []).append(b)
    out: list[Bar] = []
    keys = sorted(buckets)
    for idx, start in enumerate(keys):
        g = sorted(buckets[start], key=lambda x: x.start)
        complete = (g[-1].end >= start + timedelta(minutes=60)) or (
            idx < len(keys) - 1 and keys[idx + 1].date() == start.date()
        )
        if not complete:
            continue
        out.append(Bar(start, g[0].o, max(x.h for x in g), min(x.l for x in g), g[-1].c, 60))
    return out


def htf_bias(bars15: Sequence[Bar], daily_bars: Sequence[Bar], atr15: float) -> HtfContext:
    """Top-down HTF bias and major levels (book p.70-75): prior sessions + completed 1H structure."""
    levels: list[tuple[float, str]] = []
    votes_up = 0
    votes_down = 0
    notes: list[str] = []

    today = bars15[-1].start.date() if bars15 else None
    closed_days = [d for d in daily_bars if today is None or d.start.date() < today]
    if closed_days:
        prev_day = closed_days[-1]
        levels.append((prev_day.h, "PDH"))
        levels.append((prev_day.l, "PDL"))
        levels.append((prev_day.c, "PDC"))
        if len(closed_days) >= 2:
            prev2 = closed_days[-2]
            levels.append((prev2.h, "PD2H"))
            levels.append((prev2.l, "PD2L"))
        # Daily directional bias: 5d vs 20d SMA if enough days, else last 3 closed daily closes
        dcloses = [d.c for d in closed_days]
        if len(dcloses) >= 20:
            ma5 = sum(dcloses[-5:]) / 5.0
            ma20 = sum(dcloses[-20:]) / 20.0
            if dcloses[-1] > ma5 > ma20:
                votes_up += 1
                notes.append("D:UP(c>MA5>MA20)")
            elif dcloses[-1] < ma5 < ma20:
                votes_down += 1
                notes.append("D:DOWN(c<MA5<MA20)")
            else:
                notes.append("D:MIXED")
        elif len(dcloses) >= 3:
            if dcloses[-1] > dcloses[-2] and prev_day.c > prev_day.o:
                votes_up += 1
                notes.append("D:UP(2d)")
            elif dcloses[-1] < dcloses[-2] and prev_day.c < prev_day.o:
                votes_down += 1
                notes.append("D:DOWN(2d)")

    # 1H structure & major 1H swings
    bars1h = resample_1h(bars15)
    if len(bars1h) >= 8:
        c1h = [b.c for b in bars1h]
        e8 = ema_series(c1h, 8)[-1]
        e21 = ema_series(c1h, 21)[-1]
        sw1h = confirmed_swings(bars1h[-40:], k=2)
        h1h = [s for s in sw1h if s.kind == "HIGH"]
        l1h = [s for s in sw1h if s.kind == "LOW"]
        for s in h1h[-2:]:
            levels.append((s.price, "H1_SWING_H"))
        for s in l1h[-2:]:
            levels.append((s.price, "H1_SWING_L"))
        hh_hl = len(h1h) >= 2 and len(l1h) >= 2 and h1h[-1].price > h1h[-2].price and l1h[-1].price > l1h[-2].price
        lh_ll = len(h1h) >= 2 and len(l1h) >= 2 and h1h[-1].price < h1h[-2].price and l1h[-1].price < l1h[-2].price
        if hh_hl or (c1h[-1] > e21 and e8 > e21):
            votes_up += 1
            notes.append("1H:UP")
        elif lh_ll or (c1h[-1] < e21 and e8 < e21):
            votes_down += 1
            notes.append("1H:DOWN")
        else:
            notes.append("1H:FLAT")

    if votes_up > votes_down:
        bias = "UP"
    elif votes_down > votes_up:
        bias = "DOWN"
    else:
        bias = "NEUTRAL"

    # Deduplicate levels that are within 0.25 ATR
    dedup: list[tuple[float, str]] = []
    tol = max(2.0, 0.25 * atr15) if atr15 > 0 else 2.0
    for px, lbl in levels:
        if not any(abs(px - existing) <= tol for existing, _ in dedup):
            dedup.append((px, lbl))
    return HtfContext(bias=bias, major_levels=tuple(dedup), reason=" ".join(notes) or "no HTF")


def _overlap_ratio(bars: Sequence[Bar]) -> float:
    """Average vertical overlap between consecutive bars (high overlap = noisy chop)."""
    if len(bars) < 2:
        return 0.0
    ratios: list[float] = []
    for a, b in zip(bars[:-1], bars[1:]):
        ov = max(0.0, min(a.h, b.h) - max(a.l, b.l))
        denom = max(bar_range(a), bar_range(b), 1e-6)
        ratios.append(ov / denom)
    return sum(ratios) / len(ratios)


def _range_bounds(bars: Sequence[Bar], atr_val: float, tol_atr: float) -> tuple[float, float] | None:
    """Detect definable horizontal range bounds (at least 2 touches each edge, height >= 1.5 ATR)."""
    if len(bars) < 10 or atr_val <= 0:
        return None
    w = bars[-24:]
    hi = max(b.h for b in w)
    lo = min(b.l for b in w)
    height = hi - lo
    if height < 1.5 * atr_val:
        return None
    tol = max(2.0, tol_atr * atr_val)
    top_touches = sum(1 for b in w if b.h >= hi - tol)
    bot_touches = sum(1 for b in w if b.l <= lo + tol)
    if top_touches >= 2 and bot_touches >= 2:
        return (lo, hi)
    return None


def analyze_structure(bars15: Sequence[Bar], atr_val: float, cfg: CtbConfig) -> MarketStructure:
    """Classify working-timeframe regime (TREND/RANGE/CHOP) and cycle stage (book p.51-69)."""
    closes = [b.c for b in bars15]
    e8_s = ema_series(closes, cfg.ema_fast)
    e21_s = ema_series(closes, cfg.ema_slow)
    e8 = e8_s[-1]
    e21 = e21_s[-1]
    e21_prev = e21_s[-5] if len(e21_s) >= 5 else e21_s[0]
    slope = e21 - e21_prev

    recent = bars15[-min(len(bars15), cfg.level_lookback_bars):]
    swings = confirmed_swings(recent, k=cfg.swing_k)
    highs = [s for s in swings if s.kind == "HIGH"]
    lows = [s for s in swings if s.kind == "LOW"]

    cur = bars15[-1]
    last8 = bars15[-8:] if len(bars15) >= 8 else bars15
    box_h = max(b.h for b in last8) - min(b.l for b in last8)
    avg_body = sum(bar_body(b) for b in last8) / len(last8)
    overlap = _overlap_ratio(last8)
    ema_crosses = sum(
        1 for a, b in zip(last8[:-1], last8[1:])
        if (a.c - e21) * (b.c - e21) < 0
    )

    hh = len(highs) >= 2 and highs[-1].price > highs[-2].price
    hl = len(lows) >= 2 and lows[-1].price > lows[-2].price
    lh = len(highs) >= 2 and highs[-1].price < highs[-2].price
    ll = len(lows) >= 2 and lows[-1].price < lows[-2].price

    up_ma = cur.c > e21 and e8 > e21 and slope > 0.10 * atr_val
    down_ma = cur.c < e21 and e8 < e21 and slope < -0.10 * atr_val

    # 1. Regime classification: TREND_UP / TREND_DOWN / RANGE / CHOP
    range_bounds = _range_bounds(bars15[:-1], atr_val, cfg.cluster_tol_atr)
    r_lo = range_bounds[0] if range_bounds else None
    r_hi = range_bounds[1] if range_bounds else None

    is_chop = (
        atr_val > 0
        and (
            (box_h < 1.5 * atr_val and overlap >= 0.55)
            or (overlap >= 0.65 and avg_body < 0.35 * atr_val and abs(slope) < 0.12 * atr_val)
            or (ema_crosses >= 3 and abs(slope) < 0.12 * atr_val and range_bounds is None)
        )
    )

    if (hh and hl) or (up_ma and not ll):
        regime = "TREND_UP"
    elif (lh and ll) or (down_ma and not hh):
        regime = "TREND_DOWN"
    elif is_chop:
        regime = "CHOP"
    elif range_bounds is not None:
        regime = "RANGE"
    else:
        regime = "CHOP" if (overlap >= 0.60 and abs(slope) < 0.12 * atr_val) else "RANGE"

    # 2. Active impulse leg -> 50% & 61.8% Fibonacci retracement (book p.96, 120-121, 154-155)
    fib_50: float | None = None
    fib_618: float | None = None
    if regime == "TREND_UP" and lows and highs:
        imp_low = lows[-1].price
        imp_high = max(highs[-1].price, max(b.h for b in recent[lows[-1].index:]))
        if imp_high - imp_low >= 1.5 * atr_val:
            leg = imp_high - imp_low
            fib_50 = imp_high - 0.50 * leg
            fib_618 = imp_high - 0.618 * leg
    elif regime == "TREND_DOWN" and lows and highs:
        imp_high = highs[-1].price
        imp_low = min(lows[-1].price, min(b.l for b in recent[highs[-1].index:]))
        if imp_high - imp_low >= 1.5 * atr_val:
            leg = imp_high - imp_low
            fib_50 = imp_low + 0.50 * leg
            fib_618 = imp_low + 0.618 * leg

    # 3. Stage classification: BALANCE / BREAKOUT / IMPULSE / RETRACEMENT / EXHAUSTION
    dist_e21 = (cur.c - e21) / atr_val if atr_val > 0 else 0.0
    last3 = bars15[-3:] if len(bars15) >= 3 else bars15
    big_up = sum(1 for b in last3 if b.c > b.o and bar_body(b) >= 0.6 * atr_val)
    big_dn = sum(1 for b in last3 if b.c < b.o and bar_body(b) >= 0.6 * atr_val)
    ext_up_tails = sum(1 for b in last3 if bar_range(b) > 0 and upper_wick(b) >= 0.35 * bar_range(b))
    ext_dn_tails = sum(1 for b in last3 if bar_range(b) > 0 and lower_wick(b) >= 0.35 * bar_range(b))

    if regime == "CHOP":
        stage = "BALANCE"
    elif regime == "RANGE":
        if r_hi is not None and cur.c > r_hi:
            stage = "BREAKOUT"
        elif r_lo is not None and cur.c < r_lo:
            stage = "BREAKOUT"
        else:
            stage = "BALANCE"
    elif regime == "TREND_UP":
        if dist_e21 >= 2.0 and (ext_up_tails >= 2 or is_doji(cur)):
            stage = "EXHAUSTION"
        elif big_up >= 2 and dist_e21 >= 1.3:
            stage = "IMPULSE"
        elif highs and cur.c > highs[-1].price and bars15[-2].c <= highs[-1].price:
            stage = "BREAKOUT"
        elif dist_e21 <= 0.85 or (fib_50 is not None and cur.l <= fib_50 + 0.35 * atr_val):
            stage = "RETRACEMENT"
        else:
            stage = "IMPULSE"
    else:  # TREND_DOWN
        if dist_e21 <= -2.0 and (ext_dn_tails >= 2 or is_doji(cur)):
            stage = "EXHAUSTION"
        elif big_dn >= 2 and dist_e21 <= -1.3:
            stage = "IMPULSE"
        elif lows and cur.c < lows[-1].price and bars15[-2].c >= lows[-1].price:
            stage = "BREAKOUT"
        elif dist_e21 >= -0.85 or (fib_50 is not None and cur.h >= fib_50 - 0.35 * atr_val):
            stage = "RETRACEMENT"
        else:
            stage = "IMPULSE"

    detail = (
        f"{regime}/{stage} e8={e8:.1f} e21={e21:.1f} slope={slope:+.1f} "
        f"ov={overlap:.2f}"
        + (f" range={r_lo:.0f}-{r_hi:.0f}" if r_lo is not None and r_hi is not None else "")
    )
    return MarketStructure(
        regime=regime,
        stage=stage,
        ema8=e8,
        ema21=e21,
        ema21_slope=slope,
        range_low=r_lo,
        range_high=r_hi,
        fib_50=fib_50,
        fib_618=fib_618,
        swings=tuple(swings),
        detail=detail,
    )
