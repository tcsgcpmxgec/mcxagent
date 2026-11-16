"""Hard trading limits, derived from the closed-trade ledger so they survive restarts.

All numbers are named ASSUMPTIONS (env-overridable), chosen in advance, not fitted to results.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from typing import Any, Final

from core.freshness import IST_TZ, parse_timestamp

MAX_TRADES_PER_DAY: Final[int] = int(os.getenv("MAX_TRADES_PER_DAY", "6"))
# Stop for the day once realized loss reaches this fraction of the starting capital (2 full-size stops).
MAX_DAILY_LOSS_FRACTION: Final[float] = float(os.getenv("MAX_DAILY_LOSS_FRACTION", "0.04"))
MAX_CONSECUTIVE_LOSSES: Final[int] = int(os.getenv("MAX_CONSECUTIVE_LOSSES", "3"))
COOLDOWN_MINUTES_AFTER_LOSS: Final[int] = int(os.getenv("COOLDOWN_MINUTES_AFTER_LOSS", "15"))
MAX_OPEN_POSITIONS: Final[int] = int(os.getenv("MAX_OPEN_POSITIONS", "1"))
KILL_SWITCH_ENV: Final[str] = "TRADING_KILL_SWITCH"


@dataclass(frozen=True, slots=True)
class LimitCheck:
    allowed: bool
    reason: str = ""


def kill_switch_on() -> bool:
    return os.getenv(KILL_SWITCH_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def check_limits(
    *,
    now: datetime,
    closed_trades: list[dict[str, Any]],
    open_positions: int,
    baseline_capital_inr: float,
    side: str | None = None,
    cooldown_same_side: bool = False,
) -> LimitCheck:
    if kill_switch_on():
        return LimitCheck(False, "kill switch is on")
    if open_positions >= MAX_OPEN_POSITIONS:
        return LimitCheck(False, f"{open_positions} position(s) already open (max {MAX_OPEN_POSITIONS})")

    today = now.astimezone(IST_TZ).date()
    todays: list[tuple[datetime, float]] = []
    last_side = ""
    for t in sorted(closed_trades, key=lambda x: str(x.get("closed_at") or "")):
        closed_at = parse_timestamp(t.get("closed_at"))
        if closed_at is not None and closed_at.astimezone(IST_TZ).date() == today:
            todays.append((closed_at, float(t.get("realized_pnl_inr", 0.0))))
            last_side = str(t.get("side") or "")
    todays.sort(key=lambda x: x[0])

    if len(todays) >= MAX_TRADES_PER_DAY:
        return LimitCheck(False, f"{len(todays)} trades already closed today (max {MAX_TRADES_PER_DAY})")
    day_pnl = sum(p for _, p in todays)
    if day_pnl <= -MAX_DAILY_LOSS_FRACTION * baseline_capital_inr:
        return LimitCheck(False, f"daily loss limit reached (₹{day_pnl:,.0f})")

    streak = 0
    for _, pnl in reversed(todays):
        if pnl < 0:
            streak += 1
        else:
            break
    if streak >= MAX_CONSECUTIVE_LOSSES:
        return LimitCheck(False, f"{streak} consecutive losses today")
    # Optional: the cooldown guards against re-entering the side that just lost, not against the opposite side.
    opposite = bool(cooldown_same_side and side and last_side and side != last_side)
    if todays and todays[-1][1] < 0 and not opposite:
        wait_until = todays[-1][0] + timedelta(minutes=COOLDOWN_MINUTES_AFTER_LOSS)
        if now < wait_until:
            return LimitCheck(False, f"cooldown after loss until {wait_until.astimezone(IST_TZ):%H:%M} IST")
    return LimitCheck(True)
