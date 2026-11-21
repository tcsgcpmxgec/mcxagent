"""Pure candlestick pattern detectors from *The Candlestick Trading Bible*.

Detects the four primary actionable signals taught in the book (on CLOSED bars only):
  1. PIN_BAR       - Hammer / Shooting Star / Pin Bar rejection tail (p.34-38, 81-85)
  2. ENGULFING     - Bullish / Bearish Engulfing bar (p.16-18, 109-111)
  3. INSIDE_FAKEY  - Inside Bar False Breakout / stop-hunt reversal (p.148-155)
  4. INSIDE_BREAK  - Confirmed breakout of a Mother + Inside Bar pause (p.137-145)

Also provides anatomy helpers (body, upper/lower wick, Doji / indecision detection)
used by market structure and exhaustion analysis.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from cmv.bars import Bar
from ctb.config import CtbConfig


@dataclass(frozen=True, slots=True)
class PatternSignal:
    pattern: str               # PIN_BAR | ENGULFING | INSIDE_FAKEY | INSIDE_BREAK
    side: str                  # LONG | SHORT
    stop_ref: float            # structural extreme (tail / engulfing / mother-bar extreme)
    zone_low: float            # price zone touched by the signal (for level confluence checks)
    zone_high: float
    strong_color: bool         # bullish close for LONG / bearish close for SHORT (book p.81)
    detail: str


def bar_range(b: Bar) -> float:
    return max(0.0, b.h - b.l)


def bar_body(b: Bar) -> float:
    return abs(b.c - b.o)


def upper_wick(b: Bar) -> float:
    return max(0.0, b.h - max(b.o, b.c))


def lower_wick(b: Bar) -> float:
    return max(0.0, min(b.o, b.c) - b.l)


def is_doji(b: Bar, max_body_ratio: float = 0.12) -> bool:
    """Indecision candle: open and close virtually equal (book p.20-21)."""
    rng = bar_range(b)
    return rng > 0 and (bar_body(b) / rng) <= max_body_ratio


def is_inside(mother: Bar, child: Bar) -> bool:
    """Child candle completely contained within mother candle's high-low range (book p.137)."""
    return child.h <= mother.h and child.l >= mother.l and (bar_range(mother) > bar_range(child))


def detect_pin_bar(bar: Bar, atr_val: float, cfg: CtbConfig) -> PatternSignal | None:
    """Hammer / Shooting Star / Pin Bar (book p.34-38, 81-85)."""
    if not cfg.allow_pin_bar or atr_val <= 0:
        return None
    rng = bar_range(bar)
    if rng < cfg.pin_min_range_atr * atr_val or rng <= 0:
        return None
    body = bar_body(bar)
    uw = upper_wick(bar)
    lw = lower_wick(bar)
    body_ratio = body / rng
    if body_ratio > cfg.pin_body_max_ratio:
        return None
    # Bullish pin bar: long lower tail rejecting lower prices, small nose above
    if (lw / rng) >= cfg.pin_wick_ratio and (uw / rng) <= cfg.pin_nose_max_ratio:
        if lw >= cfg.pin_tail_to_body * max(body, 0.05 * rng):
            return PatternSignal(
                pattern="PIN_BAR",
                side="LONG",
                stop_ref=bar.l,
                zone_low=bar.l,
                zone_high=max(bar.o, bar.c),
                strong_color=bar.c >= bar.o,
                detail=f"bullish pin bar (lower wick {lw:.1f} = {100*lw/rng:.0f}% of range)",
            )
    # Bearish pin bar: long upper tail rejecting higher prices, small nose below
    if (uw / rng) >= cfg.pin_wick_ratio and (lw / rng) <= cfg.pin_nose_max_ratio:
        if uw >= cfg.pin_tail_to_body * max(body, 0.05 * rng):
            return PatternSignal(
                pattern="PIN_BAR",
                side="SHORT",
                stop_ref=bar.h,
                zone_low=min(bar.o, bar.c),
                zone_high=bar.h,
                strong_color=bar.c <= bar.o,
                detail=f"bearish pin bar (upper wick {uw:.1f} = {100*uw/rng:.0f}% of range)",
            )
    return None


def detect_engulfing(prev: Bar, bar: Bar, atr_val: float, cfg: CtbConfig) -> PatternSignal | None:
    """Bullish / Bearish Engulfing bar (book p.16-18, 109-111)."""
    if not cfg.allow_engulfing or atr_val <= 0:
        return None
    rng = bar_range(bar)
    if rng < cfg.engulf_min_range_atr * atr_val or rng <= 0:
        return None
    body = bar_body(bar)
    if (body / rng) < cfg.engulf_min_body_ratio:
        return None
    prev_body = bar_body(prev)
    if prev_body <= 0 or body <= prev_body:
        return None
    gap_tol = 0.10 * atr_val
    # Bullish engulfing: prior bearish body engulfed by current bullish body
    if prev.c < prev.o and bar.c > bar.o:
        if bar.o <= prev.c + gap_tol and bar.c >= prev.o and bar.c > prev.h - 0.15 * bar_range(prev):
            return PatternSignal(
                pattern="ENGULFING",
                side="LONG",
                stop_ref=min(prev.l, bar.l),
                zone_low=min(prev.l, bar.l),
                zone_high=bar.c,
                strong_color=True,
                detail=f"bullish engulfing (body {body:.1f} > prev {prev_body:.1f})",
            )
    # Bearish engulfing: prior bullish body engulfed by current bearish body
    if prev.c > prev.o and bar.c < bar.o:
        if bar.o >= prev.c - gap_tol and bar.c <= prev.o and bar.c < prev.l + 0.15 * bar_range(prev):
            return PatternSignal(
                pattern="ENGULFING",
                side="SHORT",
                stop_ref=max(prev.h, bar.h),
                zone_low=bar.c,
                zone_high=max(prev.h, bar.h),
                strong_color=True,
                detail=f"bearish engulfing (body {body:.1f} > prev {prev_body:.1f})",
            )
    return None


def detect_inside_fakey(bars: Sequence[Bar], atr_val: float, cfg: CtbConfig) -> PatternSignal | None:
    """Inside Bar False Breakout / Fakey (book p.148-155).

    Supports both 3-bar fakey (mother -> inside -> false-break bar that pokes past the inside/mother
    boundary and closes back inside mother) and 4-bar fakey (mother -> inside -> poke bar -> reversal
    bar closing back inside mother range).
    """
    if not cfg.allow_inside_fakey or atr_val <= 0 or len(bars) < 3:
        return None
    cur = bars[-1]
    # Check 3-bar fakey first: bars[-3]=mother, bars[-2]=inside, bars[-1]=cur
    mother, inside = bars[-3], bars[-2]
    if is_inside(mother, inside) and bar_range(mother) >= cfg.inside_mother_min_atr * atr_val:
        # Bullish fakey: poked below inside.l (stop-hunt) and closed back inside mother above inside.l
        if cur.l < inside.l and cur.c > inside.l and cur.c <= mother.h and cur.c >= cur.o:
            return PatternSignal(
                pattern="INSIDE_FAKEY",
                side="LONG",
                stop_ref=min(cur.l, mother.l),
                zone_low=cur.l,
                zone_high=inside.h,
                strong_color=cur.c > cur.o,
                detail=f"bullish 3-bar inside-bar false break (low {cur.l:.1f} < inside {inside.l:.1f}, close {cur.c:.1f})",
            )
        # Bearish fakey: poked above inside.h and closed back inside mother below inside.h
        if cur.h > inside.h and cur.c < inside.h and cur.c >= mother.l and cur.c <= cur.o:
            return PatternSignal(
                pattern="INSIDE_FAKEY",
                side="SHORT",
                stop_ref=max(cur.h, mother.h),
                zone_low=inside.l,
                zone_high=cur.h,
                strong_color=cur.c < cur.o,
                detail=f"bearish 3-bar inside-bar false break (high {cur.h:.1f} > inside {inside.h:.1f}, close {cur.c:.1f})",
            )

    # Check 4-bar fakey: bars[-4]=mother, bars[-3]=inside, bars[-2]=poke, bars[-1]=reversal
    if len(bars) >= 4:
        mother, inside, poke = bars[-4], bars[-3], bars[-2]
        if is_inside(mother, inside) and bar_range(mother) >= cfg.inside_mother_min_atr * atr_val:
            if poke.l < inside.l and cur.c > inside.l and cur.c > poke.h and cur.c > cur.o:
                return PatternSignal(
                    pattern="INSIDE_FAKEY",
                    side="LONG",
                    stop_ref=min(poke.l, cur.l, mother.l),
                    zone_low=min(poke.l, cur.l),
                    zone_high=inside.h,
                    strong_color=True,
                    detail=f"bullish 4-bar inside-bar false break (trap low {poke.l:.1f}, close {cur.c:.1f})",
                )
            if poke.h > inside.h and cur.c < inside.h and cur.c < poke.l and cur.c < cur.o:
                return PatternSignal(
                    pattern="INSIDE_FAKEY",
                    side="SHORT",
                    stop_ref=max(poke.h, cur.h, mother.h),
                    zone_low=inside.l,
                    zone_high=max(poke.h, cur.h),
                    strong_color=True,
                    detail=f"bearish 4-bar inside-bar false break (trap high {poke.h:.1f}, close {cur.c:.1f})",
                )
    return None


def detect_inside_break(bars: Sequence[Bar], atr_val: float, cfg: CtbConfig) -> PatternSignal | None:
    """Inside Bar confirmed breakout (book p.137-145).

    Mother bar -> inside bar (pause/consolidation) -> decisive full-body close beyond mother bar.
    """
    if not cfg.allow_inside_break or atr_val <= 0 or len(bars) < 3:
        return None
    mother, inside, cur = bars[-3], bars[-2], bars[-1]
    if not is_inside(mother, inside) or bar_range(mother) < cfg.inside_mother_min_atr * atr_val:
        return None
    rng = bar_range(cur)
    if rng <= 0 or (bar_body(cur) / rng) < 0.45:
        return None
    # Bullish breakout: solid bullish close above mother high, small upper wick (real break)
    if cur.c > mother.h and cur.c > cur.o and (upper_wick(cur) / rng) <= 0.30:
        return PatternSignal(
            pattern="INSIDE_BREAK",
            side="LONG",
            stop_ref=inside.l,
            zone_low=inside.l,
            zone_high=mother.h,
            strong_color=True,
            detail=f"bullish inside-bar breakout above mother {mother.h:.1f} (close {cur.c:.1f})",
        )
    # Bearish breakout: solid bearish close below mother low, small lower wick (real break)
    if cur.c < mother.l and cur.c < cur.o and (lower_wick(cur) / rng) <= 0.30:
        return PatternSignal(
            pattern="INSIDE_BREAK",
            side="SHORT",
            stop_ref=inside.h,
            zone_low=mother.l,
            zone_high=inside.h,
            strong_color=True,
            detail=f"bearish inside-bar breakout below mother {mother.l:.1f} (close {cur.c:.1f})",
        )
    return None


def detect_confirmed_pin_bar(prev: Bar, bar: Bar, atr_val: float, cfg: CtbConfig) -> PatternSignal | None:
    """2-bar confirmed pin bar handover: ``prev`` is a rejection pin bar and ``bar`` closes past it
    in the reversal direction without violating the rejection tail (book p.92-94 & 18 Nov reading)."""
    pin = detect_pin_bar(prev, atr_val, cfg)
    if pin is None:
        return None
    rng = bar_range(bar)
    if rng <= 0:
        return None
    if pin.side == "LONG":
        if bar.c > max(prev.o, prev.c) and bar.c > bar.o and bar.l >= prev.l:
            return PatternSignal(
                pattern="PIN_BAR",
                side="LONG",
                stop_ref=prev.l,
                zone_low=prev.l,
                zone_high=max(prev.o, prev.c),
                strong_color=True,
                detail=f"confirmed {pin.detail} (close {bar.c:.1f} > pin body)",
            )
    else:
        if bar.c < min(prev.o, prev.c) and bar.c < bar.o and bar.h <= prev.h:
            return PatternSignal(
                pattern="PIN_BAR",
                side="SHORT",
                stop_ref=prev.h,
                zone_low=min(prev.o, prev.c),
                zone_high=prev.h,
                strong_color=True,
                detail=f"confirmed {pin.detail} (close {bar.c:.1f} < pin body)",
            )
    return None


def detect_all(bars: Sequence[Bar], atr_val: float, cfg: CtbConfig) -> list[PatternSignal]:
    """Return all patterns firing on ``bars[-1]``, ordered by book priority (reversal traps first)."""
    if not bars:
        return []
    pin_sig = (
        detect_confirmed_pin_bar(bars[-2], bars[-1], atr_val, cfg)
        if (cfg.pin_confirm and len(bars) >= 2)
        else detect_pin_bar(bars[-1], atr_val, cfg)
    )
    out: list[PatternSignal] = []
    for sig in (
        detect_inside_fakey(bars, atr_val, cfg),
        pin_sig,
        detect_engulfing(bars[-2], bars[-1], atr_val, cfg) if len(bars) >= 2 else None,
        detect_inside_break(bars, atr_val, cfg),
    ):
        if sig is not None:
            out.append(sig)
    return out


def sweep_signal(side: str, pool_lo: float, pool_hi: float, touches: int, extreme: float, bar: Bar,
                 atr_val: float, cfg: CtbConfig) -> PatternSignal:
    """SWEEP_RECLAIM (owner 21 Nov 2026, research switch sweep_pattern, default OFF): the close back inside a swept
    wick cluster. Stop reference beyond the sweep extreme by sweep_stop_buf_atr x ATR; zone = extreme .. cluster."""
    sgn = 1.0 if side == "LONG" else -1.0
    stop_ref = extreme - sgn * cfg.sweep_stop_buf_atr * atr_val
    lo, hi = (extreme, pool_hi) if sgn > 0 else (pool_lo, extreme)
    edge = pool_lo if sgn > 0 else pool_hi
    return PatternSignal(
        "SWEEP_RECLAIM", side, stop_ref, lo, hi, (bar.c > bar.o) if sgn > 0 else (bar.c < bar.o),
        f"SWEEP_RECLAIM {side}: {touches} equal {'lows' if sgn > 0 else 'highs'} {edge:.0f} swept to {extreme:.0f}, "
        f"closed back {'above' if sgn > 0 else 'below'} at {bar.c:.0f}",
    )
