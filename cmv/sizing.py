"""Component C: volatility-scaled sizing. Pure.

ATR is measured on the working timeframe in points, converted to rupees per lot with the contract multiplier
(CRUDEOIL 100 bbl, CRUDEOILM 10 bbl). The stop is `stop_atr` x ATR away, so the rupee risk of one lot is
stop_atr x ATR x multiplier, and

    lots = floor(capital x MAX_RISK_FRACTION / (stop_atr x ATR x multiplier))

Below 1 lot the trade is skipped and logged. With vol sizing off the engine trades exactly 1 lot, still only when one
lot's stop fits the risk cap. The lots are also capped by the margin assumption in core.costs.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import floor

from core.contracts import get_multiplier
from core.costs import max_lots_by_margin
from core.risk_limits import no_limits


@dataclass(frozen=True, slots=True)
class Size:
    lots: int
    stop_points: float
    risk_per_lot_inr: float
    budget_inr: float
    reason: str


def size(*, symbol: str, capital: float, max_risk_fraction: float, atr_points: float, stop_atr: float,
         price: float, vol_sizing: bool = True) -> Size:
    mult = float(get_multiplier(symbol))
    stop_points = stop_atr * atr_points
    per_lot = stop_points * mult
    budget = capital * max_risk_fraction
    if atr_points <= 0 or per_lot <= 0:
        return Size(0, 0.0, 0.0, budget, "ATR unavailable")
    by_risk = floor(budget / per_lot)
    if no_limits():  # paper, no capital limits: the risk-based size, never under 1 lot, no margin cap
        lots = max(1, by_risk) if vol_sizing else 1
        return Size(lots, stop_points, per_lot, budget,
                    f"{lots} lot(s): no capital limits (PAPER_NO_LIMITS); risk size would be {by_risk}")
    if by_risk < 1:
        return Size(0, stop_points, per_lot, budget,
                    f"under 1 lot: stop {stop_points:.0f} pts = Rs {per_lot:,.0f}/lot > risk budget Rs {budget:,.0f}")
    lots = by_risk if vol_sizing else 1
    by_margin = max_lots_by_margin(price=price, multiplier=mult, equity=capital)
    if by_margin < 1:
        return Size(0, stop_points, per_lot, budget, "1 lot does not fit the margin assumption")
    capped = min(lots, by_margin)
    why = (f"{capped} lot(s): budget Rs {budget:,.0f} / (stop {stop_points:.0f} pts x {mult:g}) = {by_risk}"
           + (f", margin cap {by_margin}" if capped < lots else "") + ("" if vol_sizing else " (fixed 1 lot)"))
    return Size(capped, stop_points, per_lot, budget, why)
