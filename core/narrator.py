"""Turns engine events and market observations into plain-language feed lines. Pure; no I/O.

Nothing is invented: every number in a line comes from the event or observation it describes.
"""

from __future__ import annotations

from typing import Any, Final

# ASSUMPTIONS (named, not fitted): what counts as worth a line in the market feed.
FAST_MOVE_ATR: Final[float] = 1.0       # a move of this many ATR between two checks is called out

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


def narrate_journal(e: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """Journal entry -> [(kind, level, symbol, text)]."""
    ev = e.get("event")
    sym = str(e.get("symbol") or "")
    if ev == "PAPER_OPENED":
        return [("TRADE", "good", sym,
                 f"OPENED {e.get('side')} {sym} x{e.get('lots')} at {_n(e.get('entry'), 2)} | stop {_n(e.get('stop'))} | "
                 f"no fixed target (ATR trail) | slippage {_n(e.get('slippage_points'), 1)} pt")]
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
    if ev == "CMV_DECISION":
        act = e.get("action")
        if act == "NONE":
            return []  # "no setup" every bar is noise; the dashboard shows the latest reason
        level = {"ENTER": "good", "EXIT": "info", "BLOCK": "warn", "SKIP": "warn", "HOLD": "info"}.get(str(act), "info")
        ctx = (f"trend {e.get('trend')}, curve {e.get('curve')} ({e.get('spread_method')} {_n(e.get('curve_value'), 2)}), "
               f"spread {_n(e.get('spread'))}, ATR {_n(e.get('atr'), 1)}")
        lots = f" x{e.get('lots')}" if e.get("lots") else ""
        return [("AGENT", level, sym, f"{act} {e.get('side') or ''}{lots} {sym}: {e.get('reason')} | {ctx}".replace("  ", " "))]
    if ev in ("CURVE_ROLL", "CURVE_CONTRACTS"):
        verb = "Rolled to" if ev == "CURVE_ROLL" else "Trading"
        return [("SYSTEM", "info", sym, f"{verb} {e.get('m1')} (expiry {e.get('m1_expiry')}); curve vs {e.get('m2')}")]
    return []


def observe(prev: dict[str, Any] | None, cur: dict[str, Any]) -> list[Line]:
    """Compare two consecutive looks at one contract and describe what changed in the market."""
    sym = cur.get("symbol", "")
    ltp = cur.get("ltp")
    out: list[Line] = []
    if ltp is None:
        return out
    if prev is None:
        out.append(("MARKET", "info", f"Watching {sym} at {_n(ltp, 2)} | trend {cur.get('trend') or '--'} | "
                                      f"curve {cur.get('curve') or '--'} | M1-M2 {_n(cur.get('live_spread'))}"))
        return out
    atr = float(cur.get("atr") or 0.0)
    p_ltp = prev.get("ltp")
    if p_ltp is not None and atr > 0:
        move = float(ltp) - float(p_ltp)
        if abs(move) >= FAST_MOVE_ATR * atr:
            out.append(("MARKET", "warn", f"{sym} moved {move:+.0f} pts ({abs(move) / atr:.1f} ATR) since the last check, now {_n(ltp, 2)}"))
    for key, label in (("trend", "Trend"), ("curve", "Curve")):
        a, b = prev.get(key), cur.get(key)
        if b and a != b:
            out.append(("MARKET", "info", f"{sym} {label.lower()}: {a or '--'} -> {b}"))
    if cur.get("news_flag") and cur.get("news_flag") != prev.get("news_flag"):
        out.append(("MARKET", "warn", f"News (display only, not a trading rule): {str(cur['news_flag'])[:160]}"))
    return out


def heartbeat(cur: dict[str, Any]) -> Line:
    return ("MARKET", "info",
            f"Still watching {cur.get('symbol')}: {_n(cur.get('ltp'), 2)} | trend {cur.get('trend') or '--'} | "
            f"curve {cur.get('curve') or '--'} | {cur.get('why') or 'no setup'}")
