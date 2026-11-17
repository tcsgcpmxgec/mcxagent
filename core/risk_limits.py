"""Hard risk limits. The only limits that can stop a trade besides the engine's own rules:

  MAX_RISK_FRACTION        rupee risk of one trade (stop distance x lots) as a share of current equity (sizing)
  MAX_DAILY_LOSS_FRACTION  the hard stop for the day: once today's realized + open loss reaches this share of the
                           starting capital, open trades are closed and no new trade opens until the next session.
                           0 = no daily loss limit (owner, 18 Nov 2026: paper trading, take every trade the rules find)
  MAX_OPEN_POSITIONS       one position at a time
  TRADING_KILL_SWITCH      no new entries while on

Derived from the closed-trade ledger, so they survive restarts. Env-overridable.
"""

from __future__ import annotations

from datetime import datetime
import os
from typing import Any, Final

from core.freshness import IST_TZ, parse_timestamp

MAX_RISK_FRACTION: Final[float] = float(os.getenv("MAX_RISK_FRACTION", "0.02"))
MAX_DAILY_LOSS_FRACTION: Final[float] = float(os.getenv("MAX_DAILY_LOSS_FRACTION", "0.04"))
MAX_OPEN_POSITIONS: Final[int] = int(os.getenv("MAX_OPEN_POSITIONS", "1"))
KILL_SWITCH_ENV: Final[str] = "TRADING_KILL_SWITCH"


def no_limits() -> bool:
    """PAPER_NO_LIMITS=true (owner, 18 Nov 2026: paper trading, no limits on capital or trades): sizing never skips a
    trade (at least 1 lot, no margin cap). Rule-book re-entry is a separate switch (RULEBOOKS_REENTRY): on the
    72-session replay it turned the rejection book from +10,555 to -8,528, so it stays off unless the owner says so.
    Read at call time; research backtests run without it."""
    return os.getenv("PAPER_NO_LIMITS", "").strip().lower() in ("1", "true", "yes", "on")


def kill_switch_on() -> bool:
    return os.getenv(KILL_SWITCH_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def day_realized_inr(closed_trades: list[dict[str, Any]], now: datetime) -> float:
    today = now.astimezone(IST_TZ).date()
    total = 0.0
    for t in closed_trades:
        ts = parse_timestamp(t.get("closed_at"))
        if ts is not None and ts.astimezone(IST_TZ).date() == today:
            total += float(t.get("realized_pnl_inr", 0.0) or 0.0)
    return total


def daily_loss_hit(*, closed_trades: list[dict[str, Any]], unrealized_inr: float, baseline_capital_inr: float,
                   now: datetime) -> str:
    """Reason text when today's realized + open P&L is at or below the daily loss limit, else ''. Off when the
    fraction is 0 or less."""
    if MAX_DAILY_LOSS_FRACTION <= 0:
        return ""
    day = day_realized_inr(closed_trades, now) + unrealized_inr
    limit = MAX_DAILY_LOSS_FRACTION * baseline_capital_inr
    return f"daily loss limit reached (today Rs {day:,.0f}, limit -Rs {limit:,.0f})" if day <= -limit else ""


def entry_block(*, closed_trades: list[dict[str, Any]], open_positions: int, unrealized_inr: float,
                baseline_capital_inr: float, now: datetime) -> str:
    """Why no new entry is allowed now ('' = allowed)."""
    if kill_switch_on():
        return "kill switch is on"
    if open_positions >= MAX_OPEN_POSITIONS:
        return f"{open_positions} position(s) already open (max {MAX_OPEN_POSITIONS})"
    return daily_loss_hit(closed_trades=closed_trades, unrealized_inr=unrealized_inr,
                          baseline_capital_inr=baseline_capital_inr, now=now)
