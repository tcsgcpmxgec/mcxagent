"""Turns engine events and market observations into plain-language feed lines. Pure; no I/O.

Nothing is invented: every number in a line comes from the event or observation it describes.
"""

from __future__ import annotations

from typing import Any, Final

# ASSUMPTIONS (named, not fitted): what counts as worth a line in the market feed.
FAST_MOVE_ATR: Final[float] = 1.0       # a move of this many ATR between two checks is called out
NEAR_LEVEL_ATR: Final[float] = 0.25     # within this many ATR of support/resistance counts as "testing" it

Line = tuple[str, str, str]  # (kind, level, text)


def _n(v: Any, d: int = 0) -> str:
    try:
        return f"{float(v):,.{d}f}"
    except (TypeError, ValueError):
        return "--"


def _inr(v: Any) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "--"
    return f"{'-' if f < 0 else ''}₹{abs(f):,.2f}"


def why_no_trade(*, view: dict[str, Any], status: str = "OK", status_reason: str = "", direction: str = "NO_TRADE") -> str:
    """One sentence on why the engine is or is not trading right now."""
    if status != "OK":
        return f"{status}: {status_reason}".strip(": ")
    if view.get("plan_rejection"):
        return f"No trade: {view['plan_rejection']}"
    if view.get("signal") in ("LONG", "SHORT") or direction in ("LONG", "SHORT"):
        return str(view.get("paper_note") or "Signal found")
    if view.get("trend_bias") == "NEUTRAL":
        return "No setup: trend is neutral"
    return "No setup: entry gate not passed"


def _agent_line(agents: dict[str, Any]) -> str:
    names = (("quant_audit", "Quant"), ("risk_audit", "Risk"), ("macro_audit", "Macro"), ("execution_audit", "Execution"))
    parts = []
    for key, label in names:
        a = agents.get(key) or {}
        vote = a.get("vote")
        if vote is None:
            continue
        mark = "yes" if vote == "APPROVE" else "NO"
        why = "" if vote == "APPROVE" else f" ({str(a.get('rationale', ''))[:90]})"
        parts.append(f"{label} {mark}{why}")
    return " | ".join(parts)


def narrate_journal(e: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """Journal entry -> [(kind, level, symbol, text)]."""
    ev = e.get("event")
    sym = str(e.get("symbol") or "")
    if ev == "PAPER_OPENED":
        mode = "" if e.get("event_mode") in (None, "NORMAL") else f" | {str(e['event_mode']).replace('EVENT_', '').lower()} mode"
        return [("TRADE", "good", sym,
                 f"OPENED {e.get('side')} {sym} x{e.get('lots')} at {_n(e.get('entry'), 2)} | stop {_n(e.get('stop'))} | "
                 f"target {_n(e.get('target'))} | slippage {_n(e.get('slippage_points'), 1)} pt{mode}")]
    if ev == "PAPER_CLOSED":
        net = e.get("realized_pnl_inr")
        extra = f" | {e['managed_reason']}" if e.get("managed_reason") else ""
        costs = f", costs {_inr(e.get('costs_inr'))}" if e.get("costs_inr") else ""
        return [("TRADE", "good" if float(net or 0) > 0 else "bad", sym,
                 f"CLOSED {e.get('side')} {sym}: {e.get('exit_reason')} at {_n(e.get('exit_price'), 2)} | "
                 f"{_inr(net)} net ({_n(e.get('realized_r_multiple'), 2)}R{costs}){extra}")]
    if ev == "TRADE_MANAGED":
        if e.get("action") == "MOVE_STOP":
            return [("TRADE", "info", sym, f"Moved {sym} stop {_n(e.get('old_stop'))} -> {_n(e.get('new_stop'))}: {e.get('reason')}")]
        return [("TRADE", "warn", sym, f"Exiting {sym}: {e.get('reason')}")]
    if ev == "CYCLE_BLOCKED":
        return [("SYSTEM", "warn", sym, f"{sym}: no signal. {e.get('status')}: {e.get('reason')}")]
    if ev in ("MONITOR_STALE_TICK", "MONITOR_NO_TICK"):
        return [("SYSTEM", "warn", sym, f"{sym}: cannot manage the open trade, no fresh price ({e.get('reason') or 'stale tick'})")]
    if ev == "CYCLE_EVALUATED":
        q = e.get("quant") or {}
        council = e.get("council") or {}
        if q.get("signal") in ("LONG", "SHORT"):
            plan = ""
            if q.get("stop_loss") and q.get("target_price"):
                plan = f" | stop {_n(q['stop_loss'])} target {_n(q['target_price'])} ({_n(q.get('reward_to_risk_ratio'), 1)}R)"
            votes = _agent_line(e.get("agents") or {})
            decision = f"Council: {council.get('decision')} ({council.get('votes_for_approve')}/4)" if council else ""
            lines = [("AGENT", "info", sym, f"Signal {q['signal']} on {sym}{plan}. {decision}".strip())]
            if votes:
                lines.append(("AGENT", "info", sym, votes))
            if e.get("paper_note"):
                lines.append(("AGENT", "good" if e["paper_note"] == "opened" else "warn", sym, f"Paper trade: {e['paper_note']}"))
            return lines
        view = {**q, "paper_note": e.get("paper_note")}
        return [("AGENT", "info", sym, f"{sym}: " + why_no_trade(view=view))]
    return []


def observe(prev: dict[str, Any] | None, cur: dict[str, Any]) -> list[Line]:
    """Compare two consecutive looks at one contract and describe what changed in the market."""
    sym = cur.get("symbol", "")
    ltp = cur.get("ltp")
    out: list[Line] = []
    if ltp is None:
        return out
    if prev is None:
        out.append(("MARKET", "info",
                    f"Watching {sym} at {_n(ltp, 2)} | trend {cur.get('trend') or '--'} | {cur.get('regime') or '--'} | "
                    f"volatility {cur.get('volatility') or '--'}"))
        return out
    atr = float(cur.get("atr") or 0.0)
    p_ltp = prev.get("ltp")
    if p_ltp is not None:
        move = float(ltp) - float(p_ltp)
        if atr > 0 and abs(move) >= FAST_MOVE_ATR * atr:
            out.append(("MARKET", "warn", f"{sym} moved {move:+.0f} pts ({abs(move) / atr:.1f} ATR) since the last check, now {_n(ltp, 2)}"))
        for key, kind_key, up in (("resistance", "resistance_kind", True), ("support", "support_kind", False)):
            lvl = prev.get(key)
            if lvl is None or p_ltp is None:
                continue
            name = f"{prev.get(kind_key) or key} {_n(lvl)}"
            if up and float(p_ltp) < float(lvl) <= float(ltp):
                out.append(("MARKET", "warn", f"{sym} broke above {name}"))
            elif (not up) and float(p_ltp) > float(lvl) >= float(ltp):
                out.append(("MARKET", "warn", f"{sym} broke below {name}"))
        if atr > 0:
            for key, kind_key in (("resistance", "resistance_kind"), ("support", "support_kind")):
                lvl = cur.get(key)
                if lvl is None:
                    continue
                near = abs(float(ltp) - float(lvl)) <= NEAR_LEVEL_ATR * atr
                was_near = prev.get(key) is not None and abs(float(p_ltp) - float(prev[key])) <= NEAR_LEVEL_ATR * atr
                if near and not was_near:
                    out.append(("MARKET", "info", f"{sym} testing {cur.get(kind_key) or key} {_n(lvl)} ({abs(float(ltp) - float(lvl)):.0f} pts away)"))
    for key, label in (("trend", "Trend bias"), ("regime", "Regime"), ("volatility", "Volatility")):
        a, b = prev.get(key), cur.get(key)
        if b and a != b:
            out.append(("MARKET", "info", f"{sym} {label.lower()}: {a or '--'} -> {b}"))
    if prev.get("event_mode") != cur.get("event_mode") and cur.get("event_mode"):
        names = {"NORMAL": "Normal trading resumed", "EVENT_DEAD_ZONE": "EIA window: no new entries, open trades are protected",
                 "EVENT_SCALP": "EIA scalp window: half risk, faster management"}
        out.append(("MARKET", "warn", names.get(cur["event_mode"], str(cur["event_mode"]))))
    if cur.get("news_flag") and cur.get("news_flag") != prev.get("news_flag"):
        out.append(("MARKET", "warn", f"News flag: {str(cur['news_flag'])[:160]}"))
    elif prev.get("news_flag") and not cur.get("news_flag"):
        out.append(("MARKET", "info", "News flag cleared"))
    return out


def heartbeat(cur: dict[str, Any]) -> Line:
    return ("MARKET", "info",
            f"Still watching {cur.get('symbol')}: {_n(cur.get('ltp'), 2)} | trend {cur.get('trend') or '--'} | "
            f"{cur.get('why') or 'no setup'}")
