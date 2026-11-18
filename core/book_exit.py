"""Shared exits for the paper books (owner, 18 Nov 2026: "booking should follow the way CMV exits"; "waiting and losing
the best price is not good, this is for all"). Both switches default OFF; with them off every book behaves as before.

BOOKS_CMV_EXIT=true   REJ and VER exit exactly like CMV: cmv.decision.on_price (stop first, then the trail_atr x ATR
                      trail behind the best price, never loosening) and cmv.decision.on_target (staged targets
                      CMV_TARGETS_ATR, e.g. 1/2/3 x ATR at entry; lots split by cmv.decision.target_lots, the last
                      target closes the rest; 1 lot = all out at T1). Each book keeps its own entry stop and its own
                      signal exits (VER: VWAP / RSI; both: 23:15 flatten, daily-loss stop).
PROFIT_LOCK=A/K       every book (CMV, REJ, SES, VER): once the best open profit reaches A x ATR(at entry), the stop
                      moves to entry + K x (best - entry) so a trade that has no room to reach its target gives back
                      at most (1 - K) of its best move. Never loosens a stop. Example 0.5/0.5.

Backtest on 72 sessions (10 Aug - 17 Nov, 1 lot, costs; research scratch, 18 Nov) was NEGATIVE for both on REJ and VER:
REJ hold +10,555 vs CMV exit -5,296, lock 0.5/0.5 -5,877; VER (12:30) -9,379 vs CMV exit -28,129. Live comparison only.
"""

from __future__ import annotations

import os
from typing import Any

from cmv import decision
from cmv.config import CmvConfig
from core import paper_trader


def cfg_of(owner: Any) -> CmvConfig:
    """CMV's live config (targets, trail) from the engine runner; the env config when the owner has none."""
    cfg = getattr(owner, "cfg", None)
    return cfg if isinstance(cfg, CmvConfig) else CmvConfig.from_env()


def cmv_exit_on() -> bool:
    return os.getenv("BOOKS_CMV_EXIT", "false").strip().lower() in ("1", "true", "yes", "on")


def profit_lock() -> tuple[float, float] | None:
    """(from ATR, keep share) or None when PROFIT_LOCK is unset / off."""
    raw = os.getenv("PROFIT_LOCK", "").strip().lower()
    if raw in ("", "0", "off", "false", "no"):
        return None
    a, k = (float(x) for x in raw.replace(",", "/").split("/"))
    if a <= 0 or not 0 < k < 1:
        raise ValueError(f"PROFIT_LOCK must be A/K with A > 0 and 0 < K < 1, got {raw!r}")
    return a, k


def lock_stop(side: str, entry: float, best: float, stop: float, atr: float, lock: tuple[float, float] | None) -> float | None:
    """New stop from the profit lock, or None when it does not tighten the stop."""
    if not lock or atr <= 0:
        return None
    sg = 1.0 if side == "LONG" else -1.0
    run = sg * (best - entry)
    if run < lock[0] * atr:
        return None
    new = round(entry + sg * lock[1] * run, 2)
    return new if sg * (new - stop) > 0 else None


def manage(*, redis_client: Any, journal: Any, pos: Any, ltp: float, cfg: CmvConfig, label: str,
           cmv_exit: bool, lock: tuple[float, float] | None) -> tuple[bool, str]:
    """One live price for one position. Returns (fully closed, what happened). Stop first (the book's stop, trailed or
    locked), then CMV's staged targets and trail when cmv_exit, then the profit lock. Same order as CMV's loop."""
    sg = 1.0 if pos.side == "LONG" else -1.0
    entry, atr = float(pos.entry_price), float(pos.atr_at_entry or 0.0)
    best = float(pos.peak_price or entry)
    best = max(best, ltp) if sg > 0 else min(best, ltp)
    ot = decision.OpenTrade(pos.side, entry, float(pos.stop_loss), best, pos.lots, atr,
                            targets_hit=int(pos.targets_hit or 0), initial_lots=int(pos.initial_lots or pos.lots))
    if cmv_exit:
        hit, why, new_stop = decision.on_price(ot, ltp, cfg)
    else:  # the book's own fixed stop only
        hit, why, new_stop = (sg * (ltp - ot.stop) <= 0), f"stop {ot.stop:.2f} hit at {ltp:.2f}", None
        why = why if hit else ""
    if hit:
        moved = float(pos.stop_loss) != float(pos.initial_stop or pos.stop_loss)
        paper_trader.close_position(redis_client=redis_client, journal=journal, pos=pos, ltp=ltp,
                                    exit_reason="TRAILING_STOP" if moved else "STOP_LOSS", detail=f"{label}: {why}")
        return True, why
    lk = lock_stop(pos.side, entry, ot.best, ot.stop if new_stop is None else new_stop, atr, lock)
    if lk is not None:
        new_stop, why = lk, (f"profit lock: best {ot.best:.1f} is {sg * (ot.best - entry):.0f} pts >= {lock[0]:g} ATR, "
                             f"keep {lock[1] * 100:.0f}% -> stop {lk:.1f}")
        ot.stop = lk
    if cmv_exit:
        n, twhy = decision.on_target(ot, ltp, cfg)
        if n:
            if new_stop is not None:  # keep a stop that moved on this same price for the remaining lots
                paper_trader.move_stop(redis_client=redis_client, journal=journal, pos=pos, new_stop=new_stop, ltp=ltp,
                                       reason=f"{label}: {why}")
            paper_trader.take_target(redis_client=redis_client, journal=journal, pos=pos, ltp=ltp, lots=n,
                                     targets_hit=ot.targets_hit, detail=f"{label}: {twhy}")
            return n >= pos.lots, twhy
    if new_stop is not None:
        paper_trader.move_stop(redis_client=redis_client, journal=journal, pos=pos, new_stop=new_stop, ltp=ltp,
                               reason=f"{label}: {why}")
        return False, why
    return False, ""
