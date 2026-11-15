"""Trading costs and margin assumptions for paper P&L, so paper results are not flattered.

Every number here is a NAMED ASSUMPTION, env-overridable, chosen before seeing results. They are
typical retail-broker MCX futures charges and MUST be checked once against the Kite brokerage and
margin calculators for your account; override via env if they differ. They are not fitted to data.
"""

from __future__ import annotations

import os
from typing import Final

BROKERAGE_PER_ORDER_INR: Final[float] = float(os.getenv("BROKERAGE_PER_ORDER_INR", "20"))  # flat, per executed order
CTT_SELL_RATE: Final[float] = float(os.getenv("CTT_SELL_RATE", "0.0001"))        # 0.01% of sell-side turnover
EXCHANGE_TXN_RATE: Final[float] = float(os.getenv("EXCHANGE_TXN_RATE", "0.000026"))  # both sides
SEBI_RATE: Final[float] = float(os.getenv("SEBI_RATE", "0.000001"))              # both sides
GST_RATE: Final[float] = float(os.getenv("GST_RATE", "0.18"))                    # on brokerage + exchange charge
STAMP_BUY_RATE: Final[float] = float(os.getenv("STAMP_BUY_RATE", "0.00002"))     # buy side

# Margin: fraction of contract value blocked per lot. Set it from the Kite margin calculator.
MARGIN_FRACTION: Final[float] = float(os.getenv("MARGIN_FRACTION", "0.12"))
MAX_MARGIN_UTILISATION: Final[float] = float(os.getenv("MAX_MARGIN_UTILISATION", "0.80"))


def round_trip_cost_inr(*, side: str, entry: float, exit: float, multiplier: float, lots: int) -> float:
    """Total charges in rupees for one completed round trip (entry order + exit order)."""
    buy_price, sell_price = (entry, exit) if side == "LONG" else (exit, entry)
    buy_turnover = buy_price * multiplier * lots
    sell_turnover = sell_price * multiplier * lots
    brokerage = 2.0 * BROKERAGE_PER_ORDER_INR
    exchange = EXCHANGE_TXN_RATE * (buy_turnover + sell_turnover)
    total = (
        brokerage
        + exchange
        + CTT_SELL_RATE * sell_turnover
        + SEBI_RATE * (buy_turnover + sell_turnover)
        + GST_RATE * (brokerage + exchange)
        + STAMP_BUY_RATE * buy_turnover
    )
    return round(total, 2)


def max_lots_by_margin(*, price: float, multiplier: float, equity: float) -> int:
    """Largest lot count whose blocked margin fits inside the allowed share of equity."""
    per_lot = price * multiplier * MARGIN_FRACTION
    if per_lot <= 0:
        return 0
    return int((equity * MAX_MARGIN_UTILISATION) // per_lot)
