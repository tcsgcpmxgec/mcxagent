"""Manages an OPEN trade from live prices: protect profit, cut stale or endangered trades.

The entry plan is only a starting point; live markets differ. These rules only ever TIGHTEN risk
or EXIT. They never widen a stop and never add size. All numbers are named assumptions fixed in
advance (not fitted); the backtest/paper evidence will later confirm or change them.

Decision per call: HOLD | MOVE_STOP(new_stop) | EXIT(reason). Event handling: see decide().
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from typing import Any, Final

from core.events import MODE_DEAD_ZONE, MODE_SCALP, event_state
from core.freshness import parse_timestamp

# ASSUMPTIONS
BREAKEVEN_AT_R: Final[float] = float(os.getenv("BREAKEVEN_AT_R", "1.0"))   # move stop to entry once +1R reached
BREAKEVEN_LOCK_POINTS: Final[float] = float(os.getenv("BREAKEVEN_LOCK_POINTS", "2.0"))  # covers slippage/costs
TRAIL_START_R: Final[float] = float(os.getenv("TRAIL_START_R", "1.5"))     # start trailing at +1.5R
TRAIL_ATR_MULT: Final[float] = float(os.getenv("TRAIL_ATR_MULT", "1.0"))   # stay 1 ATR behind the best price
STALE_AFTER_MIN: Final[int] = int(os.getenv("STALE_AFTER_MIN", "60"))      # no progress for 60 min -> exit
STALE_MIN_PROGRESS_R: Final[float] = float(os.getenv("STALE_MIN_PROGRESS_R", "0.5"))
# Points mode (scalps): breakeven, trail and give-back measured in crude points, not in R of the stop.
TRAIL_MODE: Final[str] = os.getenv("TRAIL_MODE", "r").strip().lower()                  # r | points
BE_AT_POINTS: Final[float] = float(os.getenv("BE_AT_POINTS", "8"))                     # stop to entry once +8 points
TRAIL_START_POINTS: Final[float] = float(os.getenv("TRAIL_START_POINTS", "20"))        # start trailing at +20 points
TRAIL_GAP_POINTS: Final[float] = float(os.getenv("TRAIL_GAP_POINTS", "12"))            # stay 12 points behind the best price
GIVEBACK_MIN_POINTS: Final[float] = float(os.getenv("GIVEBACK_MIN_POINTS", "20"))      # after +20 points ...
GIVEBACK_FRACTION: Final[float] = float(os.getenv("GIVEBACK_FRACTION", "0.5"))         # ... exit if half the best gain is gone
# mtf mode (TRAIL_MODE=mtf): distances in ATR of 15-minute candles, stored as the position's atr_at_entry.
MTF_BE_ATR: Final[float] = 1.0
MTF_TRAIL_ATR: Final[float] = 1.5
MTF_TRAIL_NEAR_ATR: Final[float] = 0.75


def _expected(pos: Any) -> float | None:
    log = str(getattr(pos, "management_log", "") or "")
    if "EXPECTED:" not in log:
        return None
    raw = log.split("EXPECTED:", 1)[1].split("|", 1)[0].strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


# Event-scalp mode (EIA window): take profit sooner, trail closer, give up on stale trades faster.
SCALP_BREAKEVEN_AT_R: Final[float] = float(os.getenv("SCALP_BREAKEVEN_AT_R", "0.75"))
SCALP_TRAIL_START_R: Final[float] = float(os.getenv("SCALP_TRAIL_START_R", "1.0"))
SCALP_TRAIL_ATR_MULT: Final[float] = float(os.getenv("SCALP_TRAIL_ATR_MULT", "0.75"))
SCALP_STALE_AFTER_MIN: Final[int] = int(os.getenv("SCALP_STALE_AFTER_MIN", "20"))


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

    # 1. Scheduled event. Trades are NOT closed because of it. Around the print (dead zone) profit is
    #    locked at breakeven and the hard stop stays; in the scalp window management is faster.
    ev = event_state(now)
    be_at, trail_start, trail_mult, stale_min = BREAKEVEN_AT_R, TRAIL_START_R, TRAIL_ATR_MULT, STALE_AFTER_MIN
    if ev.mode == MODE_DEAD_ZONE:
        if r_now > 0:
            lock = entry + sign * BREAKEVEN_LOCK_POINTS
            if _tighter(side, lock, stop):
                return ManagerAction("MOVE_STOP", f"{ev.reason}: lock breakeven", round(lock, 2))
        return ManagerAction("HOLD", f"{ev.reason}: holding, hard stop in place")
    if ev.mode == MODE_SCALP:
        be_at, trail_start, trail_mult, stale_min = (
            SCALP_BREAKEVEN_AT_R, SCALP_TRAIL_START_R, SCALP_TRAIL_ATR_MULT, SCALP_STALE_AFTER_MIN,
        )

    # 2. High-impact news that was NOT active at entry. A story that was already flagged when the trade
    #    opened is not "new" just because another outlet's headline became the top one (the reason text
    #    embeds the headline, so comparing text would exit on every re-ordering of the same story).
    if news_veto_reason and not opened_news_reason:
        if r_now > 0:
            lock = entry + sign * BREAKEVEN_LOCK_POINTS
            if _tighter(side, lock, stop):
                return ManagerAction("MOVE_STOP", f"news: {news_veto_reason}; lock breakeven", lock)
        else:
            return ManagerAction("EXIT", f"news while not in profit: {news_veto_reason}")

    best_stop = stop
    why = ""
    if TRAIL_MODE == "mtf":
        # Market-based management for ENGINE_STRATEGY=mtf (research/mtf_study.py mode D1), no fixed target:
        # after +1 ATR15 the stop goes to breakeven (+lock); then it trails 1.5 ATR15 behind the best price, tightened to
        # 0.75 ATR15 once the expected zone has been reached. No stale or give-back exit; day-end flatten still applies.
        atr15 = float(pos.atr_at_entry) if pos.atr_at_entry else 0.0
        gain = (peak - entry) * sign
        if atr15 <= 0 or gain < MTF_BE_ATR * atr15:
            return ManagerAction("HOLD", f"{(ltp - entry) * sign:+.0f} pts (best {gain:+.0f}); trail starts at +{MTF_BE_ATR * atr15:.0f}")
        expected = _expected(pos)
        reached = expected is not None and (peak - expected) * sign >= 0
        gap = (MTF_TRAIL_NEAR_ATR if reached else MTF_TRAIL_ATR) * atr15
        cand = entry + sign * BREAKEVEN_LOCK_POINTS
        trail = peak - sign * gap
        if _tighter(side, trail, cand):
            cand = trail
        if _tighter(side, cand, best_stop):
            what = "expected zone reached; " if reached else ""
            return ManagerAction("MOVE_STOP", f"{what}trailing {gap:.0f} pts behind best price {peak:.2f}", round(cand, 2))
        return ManagerAction("HOLD", f"{(ltp - entry) * sign:+.0f} pts (best {gain:+.0f})")
    if TRAIL_MODE == "points" and ev.mode != MODE_SCALP:
        peak_pts = (peak - entry) * sign
        now_pts = (ltp - entry) * sign
        if peak_pts >= GIVEBACK_MIN_POINTS and now_pts <= peak_pts * (1.0 - GIVEBACK_FRACTION):
            return ManagerAction("EXIT", f"gave back {GIVEBACK_FRACTION:.0%} of the best gain (+{peak_pts:.0f} pts peak, +{now_pts:.0f} now)")
        if peak_pts >= BE_AT_POINTS:
            be = entry + sign * BREAKEVEN_LOCK_POINTS
            if _tighter(side, be, best_stop):
                best_stop, why = be, f"+{peak_pts:.0f} pts reached; stop to breakeven"
        if peak_pts >= TRAIL_START_POINTS:
            trail = peak - sign * TRAIL_GAP_POINTS
            if _tighter(side, trail, best_stop):
                best_stop, why = trail, f"trailing {TRAIL_GAP_POINTS:g} pts behind best price {peak:.2f}"
        if best_stop != stop:
            return ManagerAction("MOVE_STOP", why, round(best_stop, 2))
        opened = parse_timestamp(pos.opened_at)
        if opened is not None and now - opened >= timedelta(minutes=stale_min) and peak_pts < BE_AT_POINTS:
            return ManagerAction("EXIT", f"stale: {stale_min} min without reaching +{BE_AT_POINTS:g} pts")
        return ManagerAction("HOLD", f"{now_pts:+.0f} pts (best {peak_pts:+.0f})")
    # 3. Breakeven protection.
    if r_peak >= be_at:
        be = entry + sign * BREAKEVEN_LOCK_POINTS
        if _tighter(side, be, best_stop):
            best_stop, why = be, f"+{r_peak:.2f}R reached; stop to breakeven"
    # 4. ATR trail behind the best price.
    atr = float(pos.atr_at_entry) if pos.atr_at_entry else 0.0
    if r_peak >= trail_start and atr > 0:
        trail = peak - sign * trail_mult * atr
        if _tighter(side, trail, best_stop):
            best_stop, why = trail, f"trailing {trail_mult:g} ATR behind best price {peak:.2f}"
    if best_stop != stop:
        return ManagerAction("MOVE_STOP", why, round(best_stop, 2))

    # 5. Stale trade: cut it rather than wait for the stop.
    opened = parse_timestamp(pos.opened_at)
    if opened is not None and now - opened >= timedelta(minutes=stale_min) and r_peak < STALE_MIN_PROGRESS_R:
        return ManagerAction("EXIT", f"stale: {stale_min} min without reaching +{STALE_MIN_PROGRESS_R}R")

    return ManagerAction("HOLD", f"{r_now:+.2f}R (best {r_peak:+.2f}R)")
