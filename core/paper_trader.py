"""Automatic paper trading of every rule signal, so win rates are MEASURED, not assumed.

Entry: a snapshot with a LONG/SHORT signal, a valid structure plan, passing hard risk gates and
risk limits. Entry price is the live tick plus a named slippage assumption against us. The stop and
target come from the structure plan. Every open/close is journaled with the feature snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from typing import Any, Final

from agents.council_orchestrator import compute_dynamic_position_sizing
from core.contracts import get_contract_specs
from core.costs import max_lots_by_margin
from core.risk_limits import check_limits
from core.trade_manager import decide
from core import engine_config
from core.trade_plan import MIN_REWARD_RISK

# ASSUMPTION: one rupee per side against us on market-style fills (the CRUDEOIL tick is Rs 1).
PAPER_SLIPPAGE_POINTS: Final[float] = float(os.getenv("PAPER_SLIPPAGE_POINTS", "1.0"))
# ASSUMPTION: stops, managed exits and the end-of-day flatten are market orders and fill this far against us.
# Targets are limit orders and get none. Costs (core.costs) are deducted on every close.
PAPER_EXIT_SLIPPAGE_POINTS: Final[float] = float(os.getenv("PAPER_EXIT_SLIPPAGE_POINTS", str(PAPER_SLIPPAGE_POINTS)))
STRATEGY_TAG: Final[str] = "auto_rule"

FEATURE_KEYS: Final[tuple[str, ...]] = (
    "regime", "trend_bias", "signal", "atr_14", "cpr_is_compressed", "cpr_width_pct",
    "nearest_support", "nearest_support_kind", "nearest_resistance", "nearest_resistance_kind",
    "volatility_state", "volatility_ratio", "plan_source", "win_probability", "expectancy_r",
    "trend_detail", "candle_close_pos", "candle_upper_wick_pct", "candle_lower_wick_pct", "probability_basis", "pa_bullish", "pa_bearish", "range_setup", "reversal_setup", "mtf_reason", "mtf_expected", "mtf_atr15", "hour_outlook",
)


@dataclass(frozen=True, slots=True)
class PaperDecision:
    opened: bool
    reason: str
    trade_id: str | None = None


@dataclass(frozen=True, slots=True)
class EntryPlan:
    side: str
    entry: float
    stop: float
    target: float
    lots: int
    slippage_points: float
    event_mode: str


def evaluate_entry(
    *,
    quant: dict[str, Any],
    ltp: float,
    now: datetime,
    symbol: str,
    equity: float,
    baseline: float,
    closed_trades: list[dict[str, Any]],
    open_positions: int,
) -> EntryPlan | PaperDecision:
    """Pure entry decision, shared by live paper trading and the historical replay."""
    signal = str(quant.get("signal", "NO_TRADE"))
    if signal not in ("LONG", "SHORT"):
        return PaperDecision(False, "no signal")
    if quant.get("plan_rejection"):
        return PaperDecision(False, f"plan rejected: {quant['plan_rejection']}")
    if not quant.get("passes_expectancy_gate"):
        return PaperDecision(False, "quant gate not passed")

    from core.events import EVENT_RISK_SCALE, EVENT_SLIPPAGE_POINTS, MODE_DEAD_ZONE, MODE_SCALP, event_state

    ev = event_state(now)
    if ev.mode == MODE_DEAD_ZONE:
        return PaperDecision(False, f"{ev.reason}: no new entries in the dead zone")
    scalp = ev.mode == MODE_SCALP

    limit = check_limits(now=now, closed_trades=closed_trades, open_positions=open_positions, baseline_capital_inr=baseline,
                         side=signal, cooldown_same_side=engine_config.get().cooldown_same_side)
    if not limit.allowed:
        return PaperDecision(False, limit.reason)

    base_slip = EVENT_SLIPPAGE_POINTS if scalp else PAPER_SLIPPAGE_POINTS
    slip = base_slip if signal == "LONG" else -base_slip
    entry = float(ltp) + slip
    stop, target = float(quant["stop_loss"]), float(quant["target_price"])
    risk = abs(entry - stop)
    reward = abs(target - entry)
    geometry_ok = (stop < entry < target) if signal == "LONG" else (target < entry < stop)
    if not geometry_ok or risk <= 0:
        return PaperDecision(False, "live price is outside the planned stop/target")
    cfg = engine_config.get()
    # A range bounce is sized for a high hit rate, so it has its own minimum (the plan builder already applied it).
    min_rr = cfg.range_min_rr if quant.get("plan_source") in ("RANGE_BOUNCE", "LEVEL_BOUNCE") else cfg.min_rr
    if reward / risk < min_rr:
        return PaperDecision(False, f"reward:risk {reward / risk:.2f} at live price below {min_rr}")

    sizing = compute_dynamic_position_sizing(
        current_equity_inr=equity, risk_points=risk, requested_symbol=symbol,
        max_risk_fraction=cfg.max_risk_fraction * (EVENT_RISK_SCALE if scalp else 1.0),
    )
    if not sizing["passes_risk_cap"] or sizing.get("symbol_mismatch") or sizing["dynamic_lots"] < 1:
        return PaperDecision(False, "1 lot does not fit the risk cap")
    multiplier = float(get_contract_specs(symbol)["pnl_multiplier"])
    margin_lots = max_lots_by_margin(price=entry, multiplier=multiplier, equity=equity)
    if margin_lots < 1:
        return PaperDecision(False, "1 lot does not fit the margin limit")
    lots = min(int(sizing["dynamic_lots"]), margin_lots)
    return EntryPlan(signal, entry, stop, target, lots, base_slip, ev.mode)


def try_open(
    *,
    redis_client: Any,
    journal: Any,
    quant: dict[str, Any],
    ltp: float,
    now: datetime,
    symbol: str,
    bar_ts: str,
    council: dict[str, Any] | None = None,
) -> PaperDecision:
    summary = redis_client.get_portfolio_summary()
    baseline = float(summary.get("baseline_capital_inr", 20000.0))
    plan = evaluate_entry(
        quant=quant, ltp=ltp, now=now, symbol=symbol,
        equity=float(summary.get("current_equity_inr", baseline)), baseline=baseline,
        closed_trades=redis_client.list_closed_trades(limit=200),
        open_positions=len(redis_client.list_open_positions()),
    )
    if isinstance(plan, PaperDecision):
        return plan
    signal, entry, stop, target, base_slip = plan.side, plan.entry, plan.stop, plan.target, plan.slippage_points
    ev = type("EV", (), {"mode": plan.event_mode})()
    sizing = {"dynamic_lots": plan.lots}

    pos = redis_client.open_paper_position(
        symbol=symbol, entry_price=entry, stop_loss=stop, target_price=target, side=signal,
        lots=int(sizing["dynamic_lots"]), expectancy_r=float(quant.get("expectancy_r", 0.0)),
        strategy_tag=f"{STRATEGY_TAG}|{quant.get('regime')}|{signal}",
        atr=float(quant.get("mtf_atr15") or quant.get("atr_14") or 0.0) or None,
    )
    expected = quant.get("mtf_expected")
    pos = redis_client.update_position(
        pos, management_log=f"NEWS_AT_OPEN:{quant.get('news_veto_reason') or ''}|EXPECTED:{expected if expected else ''}")
    journal.record({
        "event": "PAPER_OPENED", "trade_id": pos.trade_id, "symbol": symbol, "bar_ts": bar_ts,
        "side": signal, "entry": entry, "ltp": ltp, "stop": stop, "target": target,
        "lots": pos.lots, "slippage_points": base_slip, "event_mode": ev.mode,
        "features": {k: quant.get(k) for k in FEATURE_KEYS},
        "baseline_plan": {k: quant.get(k) for k in ("baseline_stop_loss", "baseline_target_price", "baseline_reward_risk")},
        "news_flag": quant.get("news_veto_reason"),
        "news_status": quant.get("news_status"),
        "council_approved": bool((council or {}).get("approved")) if council is not None else None,
    })
    return PaperDecision(True, "opened", pos.trade_id)


def close_on_opposite_signal(*, redis_client: Any, journal: Any, symbol: str, quant: dict[str, Any], ltp: float) -> list[str]:
    """ENGINE_FLIP_ON_SIGNAL: a valid signal against an open position closes it as a managed exit, so the new side can
    open on the same cycle. Only a signal that passed every engine rule counts."""
    if not engine_config.get().flip_on_signal:
        return []
    signal = str(quant.get("signal", "NO_TRADE"))
    if signal not in ("LONG", "SHORT") or quant.get("plan_rejection") or not quant.get("passes_expectancy_gate"):
        return []
    ids = []
    for pos in redis_client.list_open_positions(symbol=symbol):
        if pos.side == signal:
            continue
        c = redis_client.close_paper_position(
            pos.trade_id, ltp, exit_reason="MANAGED_EXIT", exit_slippage_points=PAPER_EXIT_SLIPPAGE_POINTS, apply_costs=True,
        )
        reason = f"opposite {signal} signal ({quant.get('plan_source')})"
        journal.record({"event": "PAPER_CLOSED", **c.to_dict(), "managed_reason": reason})
        journal.record({"event": "TRADE_MANAGED", "trade_id": pos.trade_id, "symbol": symbol, "ltp": ltp,
                        "action": "EXIT", "reason": reason, "old_stop": float(pos.stop_loss), "new_stop": None})
        ids.append(c.trade_id)
    return ids


def close_triggered(*, redis_client: Any, journal: Any, symbol: str, ltp: float) -> list[str]:
    closed = redis_client.evaluate_and_close_triggered_positions(
        symbol=symbol, current_price=ltp, exit_slippage_points=PAPER_EXIT_SLIPPAGE_POINTS, apply_costs=True,
    )
    for c in closed:
        journal.record({"event": "PAPER_CLOSED", **c.to_dict()})
    return [c.trade_id for c in closed]


def flatten_all(*, redis_client: Any, journal: Any, symbol: str, ltp: float, reason: str) -> list[str]:
    ids = []
    for pos in redis_client.list_open_positions(symbol=symbol):
        c = redis_client.close_paper_position(
            pos.trade_id, ltp, exit_reason=reason, exit_slippage_points=PAPER_EXIT_SLIPPAGE_POINTS, apply_costs=True,
        )
        journal.record({"event": "PAPER_CLOSED", **c.to_dict()})
        ids.append(c.trade_id)
    return ids


def manage_open(
    *, redis_client: Any, journal: Any, symbol: str, ltp: float, now: datetime, news_veto_reason: str | None = None,
) -> list[dict[str, Any]]:
    """Apply the trade manager to every open position of `symbol` at the live price.

    Order matters: hard stop/target first, then management. The stop is only ever tightened.
    """
    out: list[dict[str, Any]] = []
    close_triggered(redis_client=redis_client, journal=journal, symbol=symbol, ltp=ltp)
    redis_client.update_mark_to_market(symbol=symbol, current_price=ltp)  # refreshes peak price
    for pos in redis_client.list_open_positions(symbol=symbol):
        opened_news = pos.management_log.split("NEWS_AT_OPEN:", 1)[-1].split("|", 1)[0] or None
        act = decide(pos, ltp=ltp, now=now, news_veto_reason=news_veto_reason, opened_news_reason=opened_news)
        if act.action == "HOLD":
            continue
        rec = {"event": "TRADE_MANAGED", "trade_id": pos.trade_id, "symbol": symbol, "ltp": ltp,
               "action": act.action, "reason": act.reason, "old_stop": float(pos.stop_loss), "new_stop": act.new_stop}
        if act.action == "MOVE_STOP" and act.new_stop is not None:
            tighter = act.new_stop > float(pos.stop_loss) if pos.side == "LONG" else act.new_stop < float(pos.stop_loss)
            if not tighter:
                continue
            from decimal import Decimal

            redis_client.update_position(pos, stop_loss=Decimal(str(act.new_stop)).quantize(Decimal("0.01")),
                                         management_log=f"{pos.management_log}|{act.reason}"[:500])
        elif act.action == "EXIT":
            c = redis_client.close_paper_position(
                pos.trade_id, ltp, exit_reason="MANAGED_EXIT",
                exit_slippage_points=PAPER_EXIT_SLIPPAGE_POINTS, apply_costs=True,
            )
            journal.record({"event": "PAPER_CLOSED", **c.to_dict(), "managed_reason": act.reason})
        journal.record(rec)
        out.append(rec)
    return out
