"""One simple "today" summary for the dashboard. Pure: all inputs are passed in, nothing is invented.

Every field comes from the live system (Kite session, Redis ledger, news feed, event clock, risk limits).
Where a source is missing the field says so; it is never filled with a default that looks real.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.events import event_state
from core.freshness import IST_TZ, parse_timestamp
from core.risk_limits import check_limits, kill_switch_on

# Plain-English list of what the engine now does. Shown in the dashboard so changes are visible.
WHATS_NEW: tuple[str, ...] = (
    "Stops and targets sit at real support/resistance levels, sized by current volatility. Trades with no room are skipped.",
    "Open trades are managed live: stop to breakeven at +1R, trail behind the best price, exit stale trades. A stop is only ever tightened.",
    "EIA day: no new trades only from 3 min before to 2 min after the print. Open trades are kept, with profit locked at breakeven. Trading resumes with half risk and faster management.",
    "News agent reads live headlines. A fresh high-impact headline blocks new council entries and tightens or exits open trades.",
    "Every rule signal is paper traded automatically, with costs, slippage and a margin cap, so win rates are measured, not assumed.",
    "Daily limits: max 6 trades, stop at -4% for the day, stop after 3 losses in a row, 15 min pause after a loss, one position at a time.",
    "Data is stored every day. A pre-market brief (US markets, news, levels) and a post-market review run automatically.",
    "Nothing is simulated: no live Kite data means no signal.",
)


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
    if not ok:
        why = f"{rep.get('status')}: {rep.get('status_reason') or ''}".strip()
    elif v.get("plan_rejection"):
        why = f"No trade: {v['plan_rejection']}"
    elif rep.get("direction") in ("LONG", "SHORT") or v.get("signal") in ("LONG", "SHORT"):
        why = v.get("paper_note") or "Signal"
    else:
        why = "No setup: " + ("trend is neutral" if v.get("trend_bias") == "NEUTRAL" else "gate not passed")
    return {
        "symbol": symbol, "ok": ok, "why": why, "ltp": rep.get("ltp") if ok else None, "updated_at": rep.get("timestamp"),
        "regime": v.get("regime"), "trend": v.get("trend_bias"), "signal": v.get("signal"),
        "support": v.get("nearest_support"), "support_kind": v.get("nearest_support_kind"),
        "resistance": v.get("nearest_resistance"), "resistance_kind": v.get("nearest_resistance_kind"),
        "volatility": v.get("volatility_state"), "atr": v.get("atr_14"),
        "stop": v.get("stop_loss") if v.get("signal") in ("LONG", "SHORT") else None,
        "target": v.get("target_price") if v.get("signal") in ("LONG", "SHORT") else None,
        "reward_risk": v.get("reward_to_risk_ratio") if v.get("signal") in ("LONG", "SHORT") else None,
        "win_probability_assumed": v.get("win_probability"), "expectancy_r": v.get("expectancy_r"),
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

    return {
        "as_of": ist.isoformat(),
        "headline": headline,
        "event": {"mode": ev.mode, "reason": ev.reason},
        "feeds": {
            "kite": kite.get("session_state"), "kite_expires": kite.get("token_expires_at"),
            "redis": redis_backend, "news": news.get("status"),
        },
        "news": {"status": news.get("status"), "flagged": (news.get("recent_high_impact") or [])[:3],
                 "latest": (news.get("latest") or [])[:3]},
        "limits": {"allowed": limit.allowed, "reason": limit.reason, "trades_today": len(todays)},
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
        "whats_new": list(WHATS_NEW),
    }
