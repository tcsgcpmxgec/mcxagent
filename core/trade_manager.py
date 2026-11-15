"""Manages an OPEN trade from live prices: protect profit, cut stale or endangered trades.

The entry plan is only a starting point; live markets differ. These rules only ever TIGHTEN risk
or EXIT. They never widen a stop and never add size. All numbers are named assumptions fixed in
advance (not fitted); the backtest/paper evidence will later confirm or change them.

Decision per call: HOLD | MOVE_STOP(new_stop) | EXIT(reason).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from typing import Any, Final

from core.events import event_blackout
from core.freshness import parse_timestamp

# ASSUMPTIONS
BREAKEVEN_AT_R: Final[float] = float(os.getenv("BREAKEVEN_AT_R", "1.0"))   # move stop to entry once +1R reached
BREAKEVEN_LOCK_POINTS: Final[float] = float(os.getenv("BREAKEVEN_LOCK_POINTS", "2.0"))  # covers slippage/costs
TRAIL_START_R: Final[float] = float(os.getenv("TRAIL_START_R", "1.5"))     # start trailing at +1.5R
TRAIL_ATR_MULT: Final[float] = float(os.getenv("TRAIL_ATR_MULT", "1.0"))   # stay 1 ATR behind the best price
STALE_AFTER_MIN: Final[int] = int(os.getenv("STALE_AFTER_MIN", "60"))      # no progress for 60 min -> exit
STALE_MIN_PROGRESS_R: Final[float] = float(os.getenv("STALE_MIN_PROGRESS_R", "0.5"))
NEWS_TIGHTEN_AT_R: Final[float] = 0.0  # on a fresh high-impact headline: if in profit, lock breakeven; if not, exit


@dataclass(frozen=True, slots=True)
class ManagerAction:
    action: str  # HOLD | MOVE_STOP | EXIT
    reason: str = ""
    new_stop: float | None = None


def _r_now(side: str, entry: float, price: float, risk: float) -> float:
    pts = (price - entry) if side == "LONG" else (entry - price)
    return pts / risk if risk > 0 else 0.0


def _tighter(side: str, new: float, old: float) -> bool:
    return new > old if side == "LONG" else new < old


def decide(
    pos: Any,
    *,
    ltp: float,
    now: datetime,
    news_veto_reason: str | None = None,
    opened_news_reason: str | None = None,
) -> ManagerAction:
    side = pos.side
    entry = float(pos.entry_price)
    stop = float(pos.stop_loss)
    risk = abs(entry - float(pos.initial_stop or pos.stop_loss))
    if risk <= 0:
        return ManagerAction("HOLD", "no risk basis")
    peak = float(pos.peak_price) if pos.peak_price is not None else entry
    peak = max(peak, ltp) if side == "LONG" else min(peak, ltp)
    r_now = _r_now(side, entry, ltp, risk)
    r_peak = _r_now(side, entry, peak, risk)
    sign = 1.0 if side == "LONG" else -1.0

    # 1. Scheduled event window opening: do not hold through the whipsaw.
    reason = event_blackout(now)
    if reason:
        return ManagerAction("EXIT", f"event risk: {reason}")

    # 2. Fresh high-impact news that was not present at entry.
    if news_veto_reason and news_veto_reason != opened_news_reason:
        if r_now > 0:
            lock = entry + sign * BREAKEVEN_LOCK_POINTS
            if _tighter(side, lock, stop):
                return ManagerAction("MOVE_STOP", f"news: {news_veto_reason}; lock breakeven", lock)
        else:
            return ManagerAction("EXIT", f"news while not in profit: {news_veto_reason}")

    best_stop = stop
    why = ""
    # 3. Breakeven protection.
    if r_peak >= BREAKEVEN_AT_R:
        be = entry + sign * BREAKEVEN_LOCK_POINTS
        if _tighter(side, be, best_stop):
            best_stop, why = be, f"+{r_peak:.2f}R reached; stop to breakeven"
    # 4. ATR trail behind the best price.
    atr = float(pos.atr_at_entry) if pos.atr_at_entry else 0.0
    if r_peak >= TRAIL_START_R and atr > 0:
        trail = peak - sign * TRAIL_ATR_MULT * atr
        if _tighter(side, trail, best_stop):
            best_stop, why = trail, f"trailing {TRAIL_ATR_MULT:g} ATR behind best price {peak:.2f}"
    if best_stop != stop:
        return ManagerAction("MOVE_STOP", why, round(best_stop, 2))

    # 5. Stale trade: cut it rather than wait for the stop.
    opened = parse_timestamp(pos.opened_at)
    if opened is not None and now - opened >= timedelta(minutes=STALE_AFTER_MIN) and r_peak < STALE_MIN_PROGRESS_R:
        return ManagerAction("EXIT", f"stale: {STALE_AFTER_MIN} min without reaching +{STALE_MIN_PROGRESS_R}R")

    return ManagerAction("HOLD", f"{r_now:+.2f}R (best {r_peak:+.2f}R)")
