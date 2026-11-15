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


def plan_trade(
    direction: str, price: float, atr: float, levels: list[Level]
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
    if risk < MIN_STOP_ATR * atr:
        risk = MIN_STOP_ATR * atr
        stop = price - risk if direction == "LONG" else price + risk
    if risk > MAX_STOP_ATR * atr:
        return PlanRejection(f"structural stop is {risk / atr:.2f} ATR away (max {MAX_STOP_ATR})")

    reward = abs(target_lv.price - price)
    rr = reward / risk
    if rr < MIN_REWARD_RISK:
        return PlanRejection(
            f"no room: nearest {target_lv.kind} gives {rr:.2f}R (min {MIN_REWARD_RISK})"
        )
    return TradePlan(
        direction, round(price, 4), round(stop, 4), round(target_lv.price, 4),
        round(risk, 4), round(reward, 4), round(rr, 4), stop_lv.kind, target_lv.kind,
    )
