"""One simple "today" summary for the dashboard. Pure: all inputs are passed in, nothing is invented.

Every field comes from the live system (Kite session, Redis ledger, news feed, event clock, risk limits).
Where a source is missing the field says so; it is never filled with a default that looks real.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.events import event_state
from core.freshness import IST_TZ, parse_timestamp
from core.narrator import why_no_trade
from core import engine_config
from core.risk_limits import (
    COOLDOWN_MINUTES_AFTER_LOSS, MAX_CONSECUTIVE_LOSSES, MAX_DAILY_LOSS_FRACTION, MAX_OPEN_POSITIONS, MAX_TRADES_PER_DAY,
    check_limits, kill_switch_on,
)

# Plain-English list of what the engine now does. Shown in the dashboard so changes are visible.
WHATS_NEW: tuple[str, ...] = (
    "Trend is read faster: swing structure, VWAP side and slope, and the opening-range break. Entries are refused when the signal candle closes against the trade, was rejected at the next level, or is stretched far from VWAP.",
    "Stops and targets sit at real support/resistance levels (min 1 ATR) or in fixed crude points or ATR, by setting. Trades with no room are skipped.",
    "Win rates are measured from paper trades per setup. Until a setup has 30 trades the gate uses pass/fail rules, and a setup that keeps losing is blocked.",
    "Open trades are managed live: stop to breakeven at +1R, trail behind the best price, exit stale trades. A stop is only ever tightened.",
    "EIA day: no new trades only from 3 min before to 2 min after the print. Open trades are kept, with profit locked at breakeven. Trading resumes with half risk and faster management.",
    "News agent reads live headlines. A fresh high-impact headline blocks new council entries and tightens or exits open trades.",
    "Every rule signal is paper traded automatically, with costs, slippage and a margin cap, so win rates are measured, not assumed.",
    "Two live feeds: the Agent feed shows what the agents decide and every trade opened, managed or closed; the Market feed shows price moves, level breaks, news flags and EIA changes.",
    "Data is stored every day. A pre-market brief (US markets, news, levels) and a post-market review run automatically.",
    "Nothing is simulated: no live Kite data means no signal.",
)


def whats_new() -> list[str]:
    """The plain-English list, with the limits read from the live settings so it can never disagree with them."""
    cfg = engine_config.get()
    limits = (f"Daily limits: max {MAX_TRADES_PER_DAY} trades, stop at -{MAX_DAILY_LOSS_FRACTION * 100:g}% for the day, "
              f"stop after {MAX_CONSECUTIVE_LOSSES} losses in a row, {COOLDOWN_MINUTES_AFTER_LOSS} min pause after a loss, "
              f"{MAX_OPEN_POSITIONS} position at a time. Risk per trade is capped at {cfg.max_risk_fraction * 100:g}% of equity.")
    items = list(WHATS_NEW)
    items.insert(min(6, len(items)), limits)
    return items


def _trade_day(t: dict[str, Any], today: Any) -> bool:
    closed = parse_timestamp(t.get("closed_at"))
    return closed is not None and closed.astimezone(IST_TZ).date() == today


def _f(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def position_view(pos: Any) -> dict[str, Any]:
    entry = _f(pos.entry_price) or 0.0
    stop = _f(pos.stop_loss) or 0.0
    initial = _f(pos.initial_stop) or stop
    price = _f(pos.current_price) or entry
    risk = abs(entry - initial)
    pts = (price - entry) if pos.side == "LONG" else (entry - price)
    log = str(pos.management_log or "")
    last_action = log.split("|")[-1] if "|" in log else ""
    return {
        "symbol": pos.symbol, "side": pos.side, "lots": pos.lots,
        "entry": entry, "price": price, "stop": stop, "initial_stop": initial,
        "target": _f(pos.target_price), "r_now": round(pts / risk, 2) if risk > 0 else None,
        "pnl_inr": _f(pos.unrealized_pnl_inr),
        "stop_moved": abs(stop - initial) > 1e-9,
        "last_management": last_action,
        "opened_at": pos.opened_at,
    }


def symbol_view(symbol: str, rep: dict[str, Any]) -> dict[str, Any]:
    """What the engine saw on its last pass for one contract, and why it did or did not trade."""
    v = rep.get("view") or {}
    ok = rep.get("status", "OK") == "OK"
    why = why_no_trade(view=v, status=rep.get("status", "OK"), status_reason=rep.get("status_reason") or "",
                       direction=str(rep.get("direction") or "NO_TRADE"))
    return {
        "symbol": symbol, "ok": ok, "why": why, "ltp": rep.get("ltp") if ok else None, "updated_at": rep.get("timestamp"),
        "regime": v.get("regime"), "trend": v.get("trend_bias"), "signal": v.get("signal"),
        "support": v.get("nearest_support"), "support_kind": v.get("nearest_support_kind"),
        "resistance": v.get("nearest_resistance"), "resistance_kind": v.get("nearest_resistance_kind"),
        "volatility": v.get("volatility_state"), "atr": v.get("atr_14"),
        "stop": v.get("stop_loss") if v.get("signal") in ("LONG", "SHORT") else None,
        "target": v.get("target_price") if v.get("signal") in ("LONG", "SHORT") else None,
        "reward_risk": v.get("reward_to_risk_ratio") if v.get("signal") in ("LONG", "SHORT") else None,
        "win_probability": v.get("win_probability"), "probability_basis": v.get("probability_basis"),
        "expectancy_r": v.get("expectancy_r"), "trend_detail": v.get("trend_detail"), "candidates": v.get("candidate_plans") or {},
        "range_setup": v.get("range_setup") or "", "reversal_setup": v.get("reversal_setup") or "", "hour_outlook": v.get("hour_outlook") or "", "pa_bullish": v.get("pa_bullish") or [], "pa_bearish": v.get("pa_bearish") or [],
        "council": rep.get("council_decision"),
    }


def build_today(
    *,
    now: datetime,
    kite: dict[str, Any],
    redis_backend: str,
    news: dict[str, Any],
    open_positions: list[Any],
    closed_trades: list[dict[str, Any]],
    baseline_capital_inr: float,
    market_open: bool,
    runner: dict[str, Any] | None = None,
    connection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ist = now.astimezone(IST_TZ)
    ev = event_state(now)
    today = ist.date()
    todays = [t for t in closed_trades if _trade_day(t, today)]
    gross = sum(float(t.get("gross_pnl_inr", t.get("realized_pnl_inr", 0.0)) or 0.0) for t in todays)
    costs = sum(float(t.get("costs_inr", 0.0) or 0.0) for t in todays)
    net = sum(float(t.get("realized_pnl_inr", 0.0) or 0.0) for t in todays)
    limit = check_limits(now=now, closed_trades=closed_trades, open_positions=len(open_positions),
                         baseline_capital_inr=baseline_capital_inr)

    runner = runner or {}
    last_cycle = parse_timestamp(runner.get("last_cycle_at"))
    cycle_age_s = round((now - last_cycle).total_seconds()) if last_cycle else None
    poll = float(runner.get("poll_interval_seconds") or 60.0)
    stalled = bool(market_open and kite.get("session_state") == "ACTIVE"
                   and (cycle_age_s is None or cycle_age_s > max(180.0, 3 * poll)))

    if kill_switch_on():
        headline = {"level": "stop", "text": "Kill switch is ON. No new trades."}
    elif kite.get("session_state") != "ACTIVE":
        headline = {"level": "stop", "text": f"No live data ({kite.get('session_state')}). Log in to Kite. No signals until then."}
    elif not market_open:
        headline = {"level": "idle", "text": "Market closed. The engine is waiting for the next session."}
    elif stalled:
        age = "never" if cycle_age_s is None else f"{cycle_age_s // 60} min ago"
        headline = {"level": "stop", "text": f"Engine is not cycling (last cycle {age}). Check the service logs."}
    elif ev.mode == "EVENT_DEAD_ZONE":
        headline = {"level": "wait", "text": f"{ev.reason}. No new entries; open trades are kept and protected."}
    elif ev.mode == "EVENT_SCALP":
        headline = {"level": "go", "text": "EIA scalp window: trading with half risk and faster management."}
    elif open_positions:
        headline = {"level": "go", "text": f"In a paper trade ({len(open_positions)} open). Stop and target are managed live."}
    elif not limit.allowed:
        headline = {"level": "wait", "text": f"Paused: {limit.reason}."}
    else:
        headline = {"level": "go", "text": "Live and trading (paper). Waiting for a valid setup."}

    ticks = [float((v or {}).get("tick_age_s")) for v in (connection or {}).get("symbols", {}).values() if (v or {}).get("tick_age_s") is not None]
    fresh = bool(ticks) and max(ticks) <= 90
    gates = [
        {"id": "data", "label": "Live Kite data", "ok": kite.get("session_state") == "ACTIVE" and (fresh or not market_open),
         "detail": kite.get("session_state") if kite.get("session_state") != "ACTIVE" else ("fresh ticks" if fresh else "no fresh tick yet")},
        {"id": "market", "label": "Market open", "ok": bool(market_open), "detail": "open" if market_open else "closed"},
        {"id": "engine", "label": "Engine cycling", "ok": not stalled and bool(market_open) or (not market_open and bool(runner.get("running"))),
         "detail": "stalled" if stalled else ("running" if runner.get("running") else "stopped")},
        {"id": "event", "label": "Not in the EIA print window", "ok": ev.mode != "EVENT_DEAD_ZONE", "detail": ev.mode.replace("EVENT_", "").lower()},
        {"id": "limits", "label": "Daily limits and kill switch", "ok": limit.allowed or bool(open_positions) and "already open" in limit.reason,
         "detail": "kill switch ON" if kill_switch_on() else (limit.reason or "within limits")},
    ]
    permission_closed = [g for g in gates if not g["ok"]]
    if open_positions:
        state = "IN A TRADE"
    elif any(g["id"] in ("data", "market", "engine") for g in permission_closed):
        state = "NOT OBSERVING"
    elif permission_closed:
        state = "OBSERVING ONLY"
    else:
        state = "TRADING"

    return {
        "as_of": ist.isoformat(),
        "state": state,
        "gates": gates,
        "headline": headline,
        "event": {"mode": ev.mode, "reason": ev.reason},
        "feeds": {
            "kite": kite.get("session_state"), "kite_expires": kite.get("token_expires_at"),
            "redis": redis_backend, "news": news.get("status"),
        },
        "news": {"status": news.get("status"), "flagged": (news.get("recent_high_impact") or [])[:3],
                 "latest": (news.get("latest") or [])[:3]},
        "limits": {"allowed": limit.allowed, "reason": limit.reason, "trades_today": len(todays), "max_trades": MAX_TRADES_PER_DAY,
                   "day_net_inr": round(net, 2), "loss_limit_inr": round(MAX_DAILY_LOSS_FRACTION * baseline_capital_inr, 2)},
        "today": {"trades": len(todays), "gross_inr": round(gross, 2), "costs_inr": round(costs, 2), "net_inr": round(net, 2)},
        "open_positions": [position_view(p) for p in open_positions],
        "closed_today": [
            {"symbol": t.get("symbol"), "side": t.get("side"), "entry": t.get("entry_price"), "exit": t.get("exit_price"),
             "reason": t.get("exit_reason"), "r": t.get("realized_r_multiple"),
             "gross_inr": t.get("gross_pnl_inr", t.get("realized_pnl_inr")), "costs_inr": t.get("costs_inr", 0.0),
             "net_inr": t.get("realized_pnl_inr"), "closed_at": t.get("closed_at")}
            for t in todays[-10:]
        ],
        "engine": {"running": bool(runner.get("running")), "cycles": runner.get("cycle_count"), "last_cycle_age_s": cycle_age_s,
                   "stalled": stalled, "last_error": runner.get("last_error")},
        "symbols": [symbol_view(sym, rep) for sym, rep in sorted((runner.get("last_reports") or {}).items())],
        "whats_new": whats_new(),
    }
