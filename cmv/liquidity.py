"""Equal highs / equal lows (liquidity pools) and sweep-and-reclaim detection for CMV.

Pure, zero-look-ahead functions over closed working bars (matching ``research/equal_liquidity.py``):
  - Touch points: today's confirmed swing highs/lows (``k=2``, known 2 bars later) plus the prior session's high/low.
  - Pool: >= 2 touches within ``tol_atr * ATR``, at least ``gap`` bars apart, with no bar in between trading beyond
    the outer touch (the pool stayed intact until the second touch formed).
  - Opposite sweep-and-reclaim: while holding a LONG (SHORT) position, a candle trades beyond an intact HIGH (LOW)
    pool known before that candle, and that candle or one of the next ``reclaim_bars`` is the first close back inside
    the pool level.

Used only when opt-in switches ``CMV_LIQ_EXIT`` or ``CMV_LIQ_TIGHTEN`` are enabled (both default OFF).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from cmv.bars import Bar

POOL_TOL_ATR = 0.2
POOL_GAP = 3
SWING_K = 2


@dataclass(frozen=True, slots=True)
class Pool:
    kind: str            # HIGH (equal highs) | LOW (equal lows)
    level: float         # outer touch (higher of equal highs, lower of equal lows)
    touches: int
    known: int           # index in today's bars from which the pool is known
    swept: int | None    # index of the first bar after second touch trading beyond level (None = intact)


@dataclass(frozen=True, slots=True)
class SweepReclaim:
    side: str            # LONG (equal lows swept & reclaimed) | SHORT (equal highs swept & reclaimed)
    pool_level: float
    touches: int
    sweep_idx: int
    extreme: float       # sweep-to-reclaim extreme (lowest low for LONG, highest high for SHORT)
    reason: str


def swings_k(day: Sequence[Bar], k: int = SWING_K) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Confirmed swing highs and lows of today's closed bars: ``(index, price)``, oldest first."""
    hs: list[tuple[int, float]] = []
    ls: list[tuple[int, float]] = []
    for j in range(k, len(day) - k):
        w = day[j - k:j + k + 1]
        if day[j].h == max(x.h for x in w):
            hs.append((j, day[j].h))
        if day[j].l == min(x.l for x in w):
            ls.append((j, day[j].l))
    return hs, ls


def find_pools(
    day: Sequence[Bar],
    atr_val: float,
    prev_hl: tuple[float, float] | None = None,
    tol_atr: float = POOL_TOL_ATR,
    gap: int = POOL_GAP,
    k: int = SWING_K,
) -> list[Pool]:
    """Equal-highs / equal-lows pools known at the close of ``day[-1]`` (zero look-ahead)."""
    if not day or atr_val <= 0:
        return []
    tol = tol_atr * atr_val
    hs, ls = swings_k(day, k)
    out: list[Pool] = []
    for kind, pts, prev_px in (("HIGH", hs, prev_hl[0] if prev_hl else None),
                               ("LOW", ls, prev_hl[1] if prev_hl else None)):
        sg = 1 if kind == "HIGH" else -1
        touch = ([(-10**6, prev_px)] if prev_px is not None else []) + list(pts)
        used: set[int] = set()
        for bi in range(len(touch) - 1, 0, -1):          # newest second touch first
            jb, pb = touch[bi]
            if bi in used:
                continue
            grp = [(jb, pb)]
            for ai in range(bi - 1, -1, -1):
                ja, pa = touch[ai]
                if ai in used or abs(pa - pb) > tol or jb - ja < gap:
                    continue
                lvl = max(pa, pb) if sg > 0 else min(pa, pb)
                between = day[max(ja + 1, 0):jb]
                if any(sg * ((x.h if sg > 0 else x.l) - lvl) > 0 for x in between):
                    continue
                grp.append((ja, pa))
                used.add(ai)
            if len(grp) < 2:
                continue
            used.add(bi)
            lvl = max(p for _, p in grp) if sg > 0 else min(p for _, p in grp)
            known = jb + k
            swept = next((m for m in range(jb + 1, len(day)) if sg * ((day[m].h if sg > 0 else day[m].l) - lvl) > 0),
                         None)
            out.append(Pool(kind, round(lvl, 1), len(grp), known, swept))
    return out


def _prev_session_hl(bars: Sequence[Bar], days: Sequence[Bar]) -> tuple[float, float] | None:
    if not bars:
        return None
    today = bars[-1].start.date()
    for d in reversed(days):
        if d.start.date() < today:
            return (d.h, d.l)
    prev_dates = [b.start.date() for b in bars if b.start.date() < today]
    if not prev_dates:
        return None
    pd = max(prev_dates)
    pb = [b for b in bars if b.start.date() == pd]
    return (max(b.h for b in pb), min(b.l for b in pb)) if pb else None


def opposite_sweep_reclaim(
    bars: Sequence[Bar],
    days: Sequence[Bar],
    atr_val: float,
    position_side: str,
    *,
    reclaim_bars: int = 2,
    tol_atr: float = POOL_TOL_ATR,
    gap: int = POOL_GAP,
    k: int = SWING_K,
) -> SweepReclaim | None:
    """Return an opposite equal-liquidity sweep-and-reclaim completed on ``bars[-1]``, or ``None``.

    - For an open ``LONG``, checks for equal ``HIGH``s swept upward and closed back below (bull trap / SHORT reclaim).
    - For an open ``SHORT``, checks for equal ``LOW``s swept downward and closed back above (bear trap / LONG reclaim).
    """
    if not bars or atr_val <= 0 or position_side not in ("LONG", "SHORT"):
        return None
    today = bars[-1].start.date()
    day = [b for b in bars if b.start.date() == today]
    i = len(day) - 1
    if i < 1:
        return None
    cur = day[i]
    want_kind = "HIGH" if position_side == "LONG" else "LOW"
    sg = -1 if want_kind == "HIGH" else 1                 # reclaim direction: SHORT (-1) vs LONG (+1)
    prev_hl = _prev_session_hl(bars, days)
    for p in find_pools(day, atr_val, prev_hl, tol_atr=tol_atr, gap=gap, k=k):
        if p.kind != want_kind or p.swept is None or p.known >= p.swept:
            continue
        if not (i - reclaim_bars <= p.swept <= i):
            continue
        if sg * (cur.c - p.level) <= 0:
            continue
        if any(sg * (day[m].c - p.level) > 0 for m in range(p.swept, i)):
            continue                                      # already reclaimed on an earlier bar
        ext = max(x.h for x in day[p.swept:]) if sg < 0 else min(x.l for x in day[p.swept:])
        side = "SHORT" if sg < 0 else "LONG"
        label = "highs" if want_kind == "HIGH" else "lows"
        why = (f"sweep-reclaim of {p.touches} equal {label} {p.level:.0f} "
               f"(swept {day[p.swept].start:%H:%M} to {ext:.0f}, {cur.start:%H:%M} closed {cur.c:.0f})")
        return SweepReclaim(side=side, pool_level=p.level, touches=p.touches, sweep_idx=p.swept, extreme=ext,
                            reason=why)
    return None


def tightened_stop(position_side: str, current_stop: float, bar: Bar, buffer_pts: float = 1.0) -> float | None:
    """Stop tucked just behind the opposite sweep-reclaim bar; returns ``None`` if it would not tighten ``current_stop``."""
    if position_side == "LONG":
        cand = round(bar.l - buffer_pts, 2)
        return cand if cand > current_stop else None
    if position_side == "SHORT":
        cand = round(bar.h + buffer_pts, 2)
        return cand if cand < current_stop else None
    return None
