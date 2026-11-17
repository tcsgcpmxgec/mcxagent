"""Paper executor: opens, adjusts and closes paper positions in the Redis ledger and journals every change.

It makes no trading decisions. The Curve + Momentum + Volatility engine (cmv.decision) decides; this module fills the
order at the live price with a named slippage assumption against us and deducts costs (core.costs) on every close.
Targets: with CMV_TARGETS_ATR unset there is no target and the ledger stores a placeholder that is never reached. With
staged targets set (e.g. "1,2,3"), the ledger stores the LAST target and `take_target` closes each target's share.
"""

from __future__ import annotations

from decimal import Decimal
import os
from typing import Any, Final

# ASSUMPTION: one point per side against us on market-style fills (the CRUDEOIL tick is Rs 1).
PAPER_SLIPPAGE_POINTS: Final[float] = float(os.getenv("PAPER_SLIPPAGE_POINTS", "1.0"))
PAPER_EXIT_SLIPPAGE_POINTS: Final[float] = float(os.getenv("PAPER_EXIT_SLIPPAGE_POINTS", str(PAPER_SLIPPAGE_POINTS)))
STRATEGY_TAG: Final[str] = "cmv"
NO_TARGET_POINTS: Final[float] = 100000.0


def open_position(*, redis_client: Any, journal: Any, symbol: str, side: str, ltp: float, stop_points: float,
                  lots: int, atr: float, bar_ts: str, reason: str, context: dict[str, Any],
                  strategy_tag: str | None = None, target_atr: list[float] | None = None) -> Any:
    sgn = 1.0 if side == "LONG" else -1.0
    entry = float(ltp) + sgn * PAPER_SLIPPAGE_POINTS
    stop = entry - sgn * stop_points
    target_prices = [round(entry + sgn * k * atr, 2) for k in (target_atr or [])] if atr else []
    pos = redis_client.open_paper_position(
        symbol=symbol, entry_price=entry, stop_loss=stop, side=side, lots=lots,
        target_price=target_prices[-1] if target_prices else max(1.0, entry + sgn * NO_TARGET_POINTS), expectancy_r=0.0,
        strategy_tag=strategy_tag or f"{STRATEGY_TAG}|{context.get('spread_method')}|{side}", atr=atr or None,
    )
    journal.record({"event": "PAPER_OPENED", "trade_id": pos.trade_id, "symbol": symbol, "bar_ts": bar_ts,
                    "side": side, "entry": entry, "ltp": ltp, "stop": round(stop, 2), "lots": pos.lots,
                    "targets": target_prices or None,
                    "slippage_points": PAPER_SLIPPAGE_POINTS, "reason": reason, "context": context,
                    "engine": (strategy_tag or STRATEGY_TAG).split("|")[0].upper()})
    return pos


def move_stop(*, redis_client: Any, journal: Any, pos: Any, new_stop: float, ltp: float, reason: str) -> None:
    old = float(pos.stop_loss)
    redis_client.update_position(pos, stop_loss=Decimal(str(new_stop)).quantize(Decimal("0.01")),
                                 management_log=f"{pos.management_log}|{reason}"[-500:])
    journal.record({"event": "TRADE_MANAGED", "trade_id": pos.trade_id, "symbol": pos.symbol, "ltp": ltp,
                    "action": "MOVE_STOP", "reason": reason, "old_stop": old, "new_stop": new_stop})


def close_position(*, redis_client: Any, journal: Any, pos: Any, ltp: float, exit_reason: str, detail: str = "") -> Any:
    c = redis_client.close_paper_position(pos.trade_id, ltp, exit_reason=exit_reason,
                                          exit_slippage_points=PAPER_EXIT_SLIPPAGE_POINTS, apply_costs=True)
    journal.record({"event": "PAPER_CLOSED", **c.to_dict(), "managed_reason": detail})
    return c


def take_target(*, redis_client: Any, journal: Any, pos: Any, ltp: float, lots: int, targets_hit: int, detail: str) -> Any:
    """Close `lots` of the position at a staged target; the rest stays open with targets_hit recorded."""
    c = redis_client.close_paper_position(pos.trade_id, ltp, exit_reason=f"TARGET_{targets_hit}",
                                          exit_slippage_points=PAPER_EXIT_SLIPPAGE_POINTS, apply_costs=True,
                                          lots=lots, position_updates={"targets_hit": targets_hit})
    journal.record({"event": "PAPER_CLOSED", **c.to_dict(), "managed_reason": detail,
                    "partial": lots < int(pos.lots), "targets_hit": targets_hit})
    return c


def flatten_all(*, redis_client: Any, journal: Any, symbol: str, ltp: float, reason: str) -> list[str]:
    return [close_position(redis_client=redis_client, journal=journal, pos=p, ltp=ltp, exit_reason=reason).trade_id
            for p in redis_client.list_open_positions(symbol=symbol)]
