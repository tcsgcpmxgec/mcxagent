"""One simple "today" summary for the dashboard. Pure: all inputs are passed in, nothing is invented.

Every field comes from the live system (Kite session, Redis ledger, news feed, risk limits, the cmv engine).
Where a source is missing the field says so; it is never filled with a default that looks real.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from cmv.config import CmvConfig
from core.freshness import IST_TZ, parse_timestamp
from core.risk_limits import (
    MAX_DAILY_LOSS_FRACTION, MAX_OPEN_POSITIONS, MAX_RISK_FRACTION, day_realized_inr, entry_block, kill_switch_on,
)


def whats_new() -> list[str]:
    """Plain-English description of the engine, read from the live settings so it can never disagree with them."""
    c = CmvConfig.from_env()
    return [
        f"One engine: Curve + Momentum + Volatility. Decisions at each {c.timeframe_min}-minute close; stops and trails "
        "on every live price (Kite WebSocket, REST fallback). No AI council and no LLM call on the decision path.",
        f"Momentum: {c.timeframe_min}m close above MA{c.ma_fast} above MA{c.ma_slow} = UP (mirrored DOWN), plus a "
        f"{c.breakout_n}-bar breakout" + (f" and the daily {c.daily_fast}/{c.daily_slow}-day trend agreeing." if c.daily_bias else "."),
        f"Curve: spread = near month (M1) - next month (M2), method '{c.spread_method}'. Long only when the curve is "
        "tight or tightening, short only when loose or loosening; otherwise flat and the reason is logged."
        if c.curve_filter else "Curve filter is OFF (momentum only).",
        f"Size: lots = capital x {MAX_RISK_FRACTION * 100:g}% / ({c.stop_atr:g} ATR stop in rupees per lot); under 1 lot "
        f"= no trade. Exits: {c.stop_atr:g} ATR stop, {c.trail_atr:g} ATR trail, trend flip, curve turning against.",
        (f"Hard limits: daily loss -{MAX_DAILY_LOSS_FRACTION * 100:g}% of capital closes everything for the day; "
         if MAX_DAILY_LOSS_FRACTION > 0 else "No daily loss limit (paper trading); ")
        + f"{MAX_OPEN_POSITIONS} position at a time; kill switch. Entries {c.first_entry}-{c.last_entry} IST, flat at 23:15.",
        f"Roll: {c.roll_trading_days} trading days before expiry, from the Kite instruments dump.",
        "Nothing is simulated: no live Kite data means no decision.",
    ]


def _trade_day(t: dict[str, Any], today: Any) -> bool:
    closed = parse_timestamp(t.get("closed_at"))
    return closed is not None and closed.astimezone(IST_TZ).date() == today


def _f(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def staged_targets(pos: Any, cfg: CmvConfig | None = None) -> list[float]:
    """T1/T2/T3 of a CMV position: entry +/- k x ATR(at entry), the same as cmv.decision.target_prices.
    Computed here (not read from the ledger's target_price) so positions opened before targets existed show them."""
    if str(getattr(pos, "strategy_tag", "") or "cmv").split("|")[0].lower() != "cmv":
        return []
    a = _f(getattr(pos, "atr_at_entry", None)) or 0.0
    entry = _f(pos.entry_price) or 0.0
    if a <= 0 or entry <= 0:
        return []
    sgn = 1.0 if pos.side == "LONG" else -1.0
    return [round(entry + sgn * k * a, 2) for k in (cfg or CmvConfig.from_env()).target_levels()]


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
        "engine": str(getattr(pos, "strategy_tag", "") or "cmv").split("|")[0].upper(),
        "symbol": pos.symbol, "side": pos.side, "lots": pos.lots,
        "entry": entry, "price": price, "stop": stop, "initial_stop": initial,
        "target": _f(pos.target_price), "r_now": round(pts / risk, 2) if risk > 0 else None,
        "targets": staged_targets(pos), "targets_hit": int(getattr(pos, "targets_hit", 0) or 0),
        "initial_lots": int(getattr(pos, "initial_lots", 0) or 0) or pos.lots,
        "pnl_inr": _f(pos.unrealized_pnl_inr),
        "stop_moved": abs(stop - initial) > 1e-9,
        "last_management": last_action,
        "opened_at": pos.opened_at,
    }


def symbol_view(symbol: str, rep: dict[str, Any]) -> dict[str, Any]:
    """What the engine saw on its last pass for one contract, and why it did or did not trade."""
    ok = rep.get("status", "OK") == "OK"
    why = rep.get("reason") or "" if ok else f"{rep.get('status')}: {rep.get('status_reason') or ''}"
    return {
        "symbol": symbol, "ok": ok, "why": why, "ltp": rep.get("ltp") if ok else None, "updated_at": rep.get("timestamp"),
        "m1": rep.get("m1"), "m2": rep.get("m2"), "m2_ltp": rep.get("m2_ltp"), "live_spread": rep.get("live_spread"),
        "price_source": rep.get("price_source"), "last_bar": rep.get("bar_start"), "action": rep.get("action"),
        "trend": rep.get("trend"), "breakout": rep.get("breakout"), "strength": rep.get("strength"), "daily": rep.get("daily"),
        "spread": rep.get("spread"), "curve": rep.get("curve"), "curve_value": rep.get("curve_value"),
        "spread_method": rep.get("spread_method"), "atr": rep.get("atr"), "lots": rep.get("lots"),
        "sizing": rep.get("sizing_reason"), "curve_mode": rep.get("curve_mode"), "watch": rep.get("watch") or {},
        "ver": rep.get("ver") or {},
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
    books: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """books: the other paper books, e.g. {"REJ": {"open": [...], "closed": [...]}}. Their trades are shown and
    counted in today's totals; the daily-loss limit and the kill-switch line stay CMV's own book."""
    ist = now.astimezone(IST_TZ)
    today = ist.date()
    books = books or {}
    by_book: dict[str, dict[str, Any]] = {}
    for t in [t for t in closed_trades if _trade_day(t, today)]:
        k = str(t.get("setup") or "cmv").split("|")[0].upper()
        x = by_book.setdefault(k, {"trades": 0, "net_inr": 0.0})
        x["trades"] += 1; x["net_inr"] += float(t.get("realized_pnl_inr") or 0)
    extra_closed, extra_open = [], []
    for name, b in books.items():
        x = by_book.setdefault(name, {"trades": 0, "net_inr": 0.0})
        for t in b.get("closed") or []:
            if _trade_day(t, today):
                extra_closed.append(t); x["trades"] += 1; x["net_inr"] += float(t.get("realized_pnl_inr") or 0)
        extra_open += list(b.get("open") or [])
        x["open"] = len(b.get("open") or [])
    todays = sorted([t for t in closed_trades if _trade_day(t, today)] + extra_closed, key=lambda t: str(t.get("closed_at") or ""))
    gross = sum(float(t.get("gross_pnl_inr", t.get("realized_pnl_inr", 0.0)) or 0.0) for t in todays)
    costs = sum(float(t.get("costs_inr", 0.0) or 0.0) for t in todays)
    net = sum(float(t.get("realized_pnl_inr", 0.0) or 0.0) for t in todays)
    unreal = sum(float(getattr(p, "unrealized_pnl_inr", 0.0) or 0.0) for p in open_positions)  # CMV's book (limits)
    all_open = list(open_positions) + extra_open
    block = entry_block(closed_trades=closed_trades, open_positions=len(open_positions), unrealized_inr=unreal,
                        baseline_capital_inr=baseline_capital_inr, now=now)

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
    elif all_open:
        names = ", ".join(sorted({str(getattr(p, "strategy_tag", "") or "cmv").split("|")[0].upper() for p in all_open}))
        headline = {"level": "go", "text": f"In a paper trade ({len(all_open)} open: {names}). Stops are managed on every live price."}
    elif block:
        headline = {"level": "wait", "text": f"Paused: {block}."}
    else:
        headline = {"level": "go", "text": "Ready (paper): all gates open, waiting for a valid setup. No trade is open."}

    ticks = [float((v or {}).get("tick_age_s")) for v in (connection or {}).get("symbols", {}).values() if (v or {}).get("tick_age_s") is not None]
    fresh = bool(ticks) and max(ticks) <= 90
    gates = [
        {"id": "data", "label": "Live Kite data", "ok": kite.get("session_state") == "ACTIVE" and (fresh or not market_open),
         "detail": kite.get("session_state") if kite.get("session_state") != "ACTIVE" else ("fresh ticks" if fresh else "no fresh tick yet")},
        {"id": "market", "label": "Market open", "ok": bool(market_open), "detail": "open" if market_open else "closed"},
        {"id": "engine", "label": "Engine cycling", "ok": not stalled and bool(market_open) or (not market_open and bool(runner.get("running"))),
         "detail": "stalled" if stalled else ("running" if runner.get("running") else "stopped")},
        {"id": "limits", "label": "Daily loss limit and kill switch", "ok": not block or bool(open_positions) and "already open" in block,
         "detail": "kill switch ON" if kill_switch_on() else (block or "within limits")},
    ]
    permission_closed = [g for g in gates if not g["ok"]]
    if all_open:
        state = "IN A TRADE"
    elif any(g["id"] in ("data", "market", "engine") for g in permission_closed):
        state = "NOT OBSERVING"
    elif permission_closed:
        state = "OBSERVING ONLY"
    else:
        state = "READY"

    return {
        "as_of": ist.isoformat(),
        "state": state,
        "gates": gates,
        "headline": headline,
        "feeds": {
            "kite": kite.get("session_state"), "kite_expires": kite.get("token_expires_at"),
            "redis": redis_backend, "news": news.get("status"),
        },
        "news": {"status": news.get("status"), "flagged": (news.get("recent_high_impact") or [])[:3],
                 "latest": (news.get("latest") or [])[:3]},
        "limits": {"allowed": not block, "reason": block, "trades_today": len(todays),
                   "day_net_inr": round(day_realized_inr(closed_trades, now), 2),
                   "loss_limit_inr": round(MAX_DAILY_LOSS_FRACTION * baseline_capital_inr, 2)},
        "today": {"trades": len(todays), "gross_inr": round(gross, 2), "costs_inr": round(costs, 2), "net_inr": round(net, 2),
                  "by_book": {k: {**v, "net_inr": round(v["net_inr"], 2)} for k, v in sorted(by_book.items())}},
        "open_positions": [position_view(p) for p in all_open],
        "closed_today": [
            {"engine": "-".join(x for x in (str(t.get("setup") or "cmv").split("|")[0].upper(),
                                            (str(t.get("setup") or "").split("|") + ["", "", "", ""])[3]) if x), "symbol": t.get("symbol"), "side": t.get("side"), "lots": t.get("lots"), "entry": t.get("entry_price"), "exit": t.get("exit_price"),
             "reason": t.get("exit_reason"), "r": t.get("realized_r_multiple"), "points": t.get("realized_points"),
             "gross_inr": t.get("gross_pnl_inr", t.get("realized_pnl_inr")), "costs_inr": t.get("costs_inr", 0.0),
             "net_inr": t.get("realized_pnl_inr"), "closed_at": t.get("closed_at")}
            for t in todays[-10:]
        ],
        "engine": {"running": bool(runner.get("running")), "cycles": runner.get("cycle_count"), "last_cycle_age_s": cycle_age_s,
                   "stalled": stalled, "last_error": runner.get("last_error")},
        "symbols": [symbol_view(sym, rep) for sym, rep in sorted((runner.get("last_reports") or {}).items())],
        "whats_new": whats_new(),
    }
