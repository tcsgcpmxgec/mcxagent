"""Structure-based stop and target. Pure function; returns a plan or an explicit rejection reason.

Stop: just beyond the nearest same-side level (support for a long, resistance for a short) by a buffer.
Target: the nearest opposing level. The trade is rejected when there is no room (reward/risk too small)
or when the structural stop is unreasonably far. All numbers are named assumptions fixed in advance.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.levels import Level, nearest_levels

STOP_BUFFER_ATR: Final[float] = 0.25  # ASSUMPTION: stop sits this many ATR beyond the level
MIN_STOP_ATR: Final[float] = 0.50  # ASSUMPTION: never tighter than this (noise)
MAX_STOP_ATR: Final[float] = 2.00  # ASSUMPTION: structure farther than this is poor risk, reject
MIN_REWARD_RISK: Final[float] = 1.50  # ASSUMPTION: need at least this much room to the target


@dataclass(frozen=True, slots=True)
class TradePlan:
    direction: str
    entry: float
    stop: float
    target: float
    risk: float
    reward: float
    reward_risk: float
    stop_level: str
    target_level: str


@dataclass(frozen=True, slots=True)
class PlanRejection:
    reason: str


def plan_fixed(direction: str, price: float, risk: float, reward: float, *, min_rr: float = MIN_REWARD_RISK,
               label: str = "FIXED_POINTS") -> TradePlan | PlanRejection:
    """Stop and target a fixed distance from the price (crude points, or ATR multiples already converted)."""
    if direction not in ("LONG", "SHORT"):
        return PlanRejection(f"unknown direction {direction!r}")
    if risk <= 0 or reward <= 0:
        return PlanRejection("stop and target distances must be positive")
    rr = reward / risk
    if rr < min_rr:
        return PlanRejection(f"fixed plan gives {rr:.2f}R (min {min_rr})")
    sign = 1.0 if direction == "LONG" else -1.0
    return TradePlan(direction, round(price, 4), round(price - sign * risk, 4), round(price + sign * reward, 4),
                     round(risk, 4), round(reward, 4), round(rr, 4), label, label)


def plan_trade(
    direction: str, price: float, atr: float, levels: list[Level], *,
    min_stop_atr: float = MIN_STOP_ATR, max_stop_atr: float = MAX_STOP_ATR, min_rr: float = MIN_REWARD_RISK,
    min_stop_points: float = 0.0, max_stop_points: float = 0.0, min_reward_points: float = 0.0,
) -> TradePlan | PlanRejection:
    if atr <= 0:
        return PlanRejection("ATR is not positive")
    support, resistance = nearest_levels(price, levels)
    if direction == "LONG":
        stop_lv, target_lv = support, resistance
    elif direction == "SHORT":
        stop_lv, target_lv = resistance, support
    else:
        return PlanRejection(f"unknown direction {direction!r}")
    if stop_lv is None:
        return PlanRejection("no structural level to place the stop")
    if target_lv is None:
        return PlanRejection("no opposing level to use as the target")

    buffer = STOP_BUFFER_ATR * atr
    stop = stop_lv.price - buffer if direction == "LONG" else stop_lv.price + buffer
    risk = abs(price - stop)
    floor = max(min_stop_atr * atr, min_stop_points)
    if risk < floor:
        risk = floor
        stop = price - risk if direction == "LONG" else price + risk
    if risk > max_stop_atr * atr:
        return PlanRejection(f"structural stop is {risk / atr:.2f} ATR away (max {max_stop_atr})")
    if max_stop_points > 0 and risk > max_stop_points:
        return PlanRejection(f"structural stop is {risk:.0f} points away (max {max_stop_points:.0f})")

    reward = abs(target_lv.price - price)
    if min_reward_points > 0 and reward < min_reward_points:
        return PlanRejection(f"no room: nearest {target_lv.kind} is {reward:.0f} pts away (min {min_reward_points:.0f})")
    rr = reward / risk
    if rr < min_rr:
        return PlanRejection(
            f"no room: nearest {target_lv.kind} gives {rr:.2f}R (min {min_rr})"
        )
    return TradePlan(
        direction, round(price, 4), round(stop, 4), round(target_lv.price, 4),
        round(risk, 4), round(reward, 4), round(rr, 4), stop_lv.kind, target_lv.kind,
    )
