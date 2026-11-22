"""Body-swing exit (owner, 20 Nov 2026). Pure functions, used by CMV and the structure book when CMV_EXIT / STR_EXIT
is "body_swing" (default off).

Swings come from 15-minute candle BODIES (open/close, wicks ignored). A body swing high is confirmed when the closes
have turned down by at least k x ATR(15m) from the highest body top since the last swing low (mirrored for lows), so
small wiggles never count and the size follows the market. Confirmation happens at the close of the candle that made
the turn (its end time), so nothing looks ahead.

Exit level for an open trade (LONG; SHORT mirrored): the latest body swing LOW. At entry it is the latest swing low
confirmed before the entry if it lies below the entry; after entry every newly confirmed swing low that is higher
moves it up (never down). The trade exits when a 15m candle CLOSES below the level; wicks through it do not count.
The engine's own stop stays in force on every live price (the emergency stop). No targets.

Backtest (research scratch, 20 Nov 2026; 74 MCX sessions, 1 ATR): CMV +272 -> +728 points per lot, STR +557 -> +1,273,
mostly from trend days; worse on range days.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Sequence

from cmv.bars import Bar

DEFAULT_K = 1.0


def mode_on(var: str) -> bool:
    """True when the env switch (CMV_EXIT / STR_EXIT / EIA_EXIT) is set to body_swing."""
    return os.getenv(var, "").strip().lower() in ("body_swing", "body", "bodyswing")


def k_atr() -> float:
    try:
        k = float(os.getenv("BODY_SWING_ATR", str(DEFAULT_K)))
    except ValueError:
        return DEFAULT_K
    return k if k > 0 else DEFAULT_K


def swings(bars: Sequence[Bar], atrs: Sequence[float], k: float) -> list[tuple[datetime, str, float]]:
    """[(confirmed at = end of the turning candle, 'H' | 'L', body level)] in time order."""
    out: list[tuple[datetime, str, float]] = []
    dirn, ext = 0, None
    for b, a in zip(bars, atrs):
        top, bot = max(b.o, b.c), min(b.o, b.c)
        if ext is None:
            ext, dirn = top, 1
            continue
        if a is None or a <= 0:
            continue
        if dirn > 0:
            if top >= ext:
                ext = top
            elif ext - b.c >= k * a:
                out.append((b.end, "H", ext))
                dirn, ext = -1, bot
        else:
            if bot <= ext:
                ext = bot
            elif b.c - ext >= k * a:
                out.append((b.end, "L", ext))
                dirn, ext = 1, top
    return out


def exit_level(side: str, entry: float, opened: datetime, sw: Sequence[tuple[datetime, str, float]],
               now: datetime) -> float | None:
    """The body-swing exit level at `now` for a trade opened at `opened`, or None while there is none yet."""
    sg = 1 if side == "LONG" else -1
    want = "L" if sg > 0 else "H"
    lvl: float | None = None
    start: float | None = None
    for ct, kind, px in sw:
        if ct > now:
            break
        if kind != want:
            continue
        if ct <= opened:
            start = px          # the latest one before the entry wins
            continue
        if lvl is None or sg * (px - lvl) > 0:
            lvl = px
    if start is not None and sg * (entry - start) > 0:
        lvl = start if lvl is None or sg * (start - lvl) > 0 else lvl
    return lvl


def check(side: str, entry: float, opened: datetime, bars: Sequence[Bar], atrs: Sequence[float],
          k: float | None = None) -> tuple[bool, float | None]:
    """(exit now?, level) on the last CLOSED candle of `bars`."""
    if not bars:
        return False, None
    sw = swings(bars, atrs, k or k_atr())
    lvl = exit_level(side, entry, opened, sw, bars[-1].end)
    if lvl is None:
        return False, None
    sg = 1 if side == "LONG" else -1
    return sg * (bars[-1].c - lvl) < 0, lvl
