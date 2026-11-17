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
        if e.get("engine") in ("REJ", "SES"):
            name = "Rejection" if e.get("engine") == "REJ" else "Session breakout"
            plan = ("no target, flat at 23:15" if e.get("engine") == "REJ"
                    else "extended targets every 1x India range, candle exit once up 3 ATR")
            why = str(e.get("reason") or "").split(" | ")[0].split(": ", 1)[-1]
            return [("TRADE", "good", sym, f"{e.get('engine')} ({name}) OPENED {e.get('side')} {sym} x{e.get('lots')} at "
                                          f"{_n(e.get('entry'), 0)} | stop {_n(e.get('stop'), 0)} | {plan} | {why[:140]}")]
        if e.get("engine") == "GEM":
            c = e.get("context") or {}
            return [("AI", "good", sym, f"Gemini book OPENED {e.get('side')} {sym} x{e.get('lots')} at {_n(e.get('entry'), 2)} | "
                                        f"stop {_n(e.get('stop'), 1)} | {c.get('relation')} (CMV {c.get('cmv_action')} "
                                        f"{c.get('cmv_side') or ''}) | {str(c.get('cmv_missing') or '')[:140]}".replace(" )", ")"))]
        if e.get("engine") == "VER":
            return [("TRADE", "good", sym, f"VER OPENED {e.get('side')} {sym} x{e.get('lots')} at {_n(e.get('entry'), 2)} | "
                                          f"exit on VWAP cross, RSI 80/20 or the ATR stop | slippage {_n(e.get('slippage_points'), 1)} pt")]
        return [("TRADE", "good", sym,
                 f"CMV OPENED {e.get('side')} {sym} x{e.get('lots')} at {_n(e.get('entry'), 2)} | stop {_n(e.get('stop'))} | "
                 f"no fixed target (ATR trail) | slippage {_n(e.get('slippage_points'), 1)} pt")]
    if ev == "PAPER_CLOSED":
        net = e.get("realized_pnl_inr")
        extra = f" | {e['managed_reason']}" if e.get("managed_reason") else ""
        costs = f", costs {_inr(e.get('costs_inr'))}" if e.get("costs_inr") else ""
        setup = str(e.get("setup") or "")
        if setup.startswith("gem"):
            rel = setup.split("|")[1] if "|" in setup else ""
            return [("AI", "good" if float(net or 0) > 0 else "bad", sym,
                     f"Gemini book CLOSED {e.get('side')} {sym}: {e.get('exit_reason')} at {_n(e.get('exit_price'), 2)} | "
                     f"{_inr(net)} net{costs} | {rel}{extra}")]
        if setup.startswith(("rej|", "ses|")):
            book = setup[:3].upper()
            pts = e.get("realized_points")
            return [("TRADE", "good" if float(net or 0) > 0 else "bad", sym,
                     f"{book} CLOSED {e.get('side')} {sym}: {str(e.get('exit_reason') or '').lower().replace('_', ' ')} at "
                     f"{_n(e.get('exit_price'), 0)} | {_n(pts, 0)} pts, {_inr(net)} net{costs}{extra}")]
        eng = "VER " if setup.startswith("ver") else "CMV "
        return [("TRADE", "good" if float(net or 0) > 0 else "bad", sym,
                 f"{eng}CLOSED {e.get('side')} {sym}: {e.get('exit_reason')} at {_n(e.get('exit_price'), 2)} | "
                 f"{_inr(net)} net ({_n(e.get('realized_r_multiple'), 2)}R{costs}){extra}")]
    if ev == "TRADE_MANAGED":
        if e.get("action") == "MOVE_STOP" and str(e.get("reason") or "").startswith("Gemini"):
            return [("AI", "info", sym, f"Gemini book stop {_n(e.get('old_stop'), 1)} -> {_n(e.get('new_stop'), 1)}: {e.get('reason')}")]
        if e.get("action") == "MOVE_STOP" and str(e.get("reason") or "").startswith("Session breakout"):
            return [("TRADE", "good", sym, f"SES stop {_n(e.get('old_stop'), 0)} -> {_n(e.get('new_stop'), 0)}: "
                                          f"{str(e.get('reason')).split(': ', 1)[-1]}")]
        if e.get("action") == "MOVE_STOP":
            return [("TRADE", "info", sym, f"Moved {sym} stop {_n(e.get('old_stop'))} -> {_n(e.get('new_stop'))}: {e.get('reason')}")]
        return [("TRADE", "warn", sym, f"Exiting {sym}: {e.get('reason')}")]
    if ev == "CYCLE_BLOCKED":
        return [("SYSTEM", "warn", sym, f"{sym}: no signal. {e.get('status')}: {e.get('reason')}")]
    if ev in ("MONITOR_STALE_TICK", "MONITOR_NO_TICK"):
        return [("SYSTEM", "warn", sym, f"{sym}: cannot manage the open trade, no fresh price ({e.get('reason') or 'stale tick'})")]
    if ev == "CMV_DECISION":
        act = e.get("action")
        if act in ("NONE", "HOLD"):
            look = e.get("looking_for") or e.get("reason") or ""
            bar = str(e.get("bar_start") or "")[11:16]
            return [("AGENT", "info", sym, f"{bar} bar: {look}")] if look else []
        level = {"ENTER": "good", "EXIT": "info", "BLOCK": "warn", "SKIP": "warn"}.get(str(act), "info")
        lots = f" x{e.get('lots')}" if e.get("lots") else ""
        ctx = (f"trend {e.get('trend')}{' + breakout' if e.get('breakout') else ''}, curve {e.get('curve')} "
               f"({e.get('spread_method')} {_n(e.get('curve_value'), 2)}), ATR {_n(e.get('atr'), 1)}")
        if act == "ENTER":
            return [("AGENT", level, sym, f"ENTER {e.get('side')}{lots} at ~{_n(e.get('ltp'), 0)} | {ctx}")]
        why = str(e.get("reason") or "")
        if act == "BLOCK" and "disagree" in why:
            why = f"curve {e.get('curve')} is against a {e.get('side')}"
        return [("AGENT", level, sym, f"{act} {e.get('side') or ''}: {why[:160]} | {ctx}".replace(" :", ":"))]
    if ev == "VER_DECISION":
        act = e.get("action")
        if act == "NONE":
            return []
        level = {"ENTER": "good", "EXIT": "info", "BLOCK": "warn"}.get(str(act), "info")
        return [("AGENT", level, sym, f"VER {act} {e.get('side') or ''}: {e.get('reason')}".replace("  ", " "))]
    if ev == "RULEBOOK_DECISION":
        act = str(e.get("action"))
        if act in ("ENTER", "EXIT", "TARGET"):  # shown by OPENED / CLOSED / stop moved
            return []
        book = str(e.get("book") or "").upper()
        return [("AGENT", "warn", sym, f"{book or 'Rule books'} {str(e.get('bar_start') or '')[11:16]} {act}: "
                                       f"{str(e.get('reason') or '')[:180]}".replace(" :", ":"))]
    if ev == "RULEBOOK_MARKET":
        return [("MARKET", "info", sym, str(x)) for x in e.get("lines") or []]
    if ev == "GEM_DECISION":
        act = str(e.get("action"))
        if act in ("NONE", "HOLD", "ENTER", "REVERSE"):  # entries show as "Gemini book OPENED"
            return []
        return [("AI", "warn" if act in ("SKIP", "BLOCK") else "info", sym,
                 f"Gemini book {str(e.get('bar_start') or '')[11:16]} bar: {act} {e.get('side') or ''}: {str(e.get('reason') or '')[:180]}")]
    if ev == "AI_OPINION":  # live second opinion: shown and scored, never acted on
        bar = str(e.get("bar_start") or "")[11:16]
        if e.get("status") != "OK":
            return [("AI", "warn", sym, f"Gemini {bar} bar: no check ({e.get('status')}: {str(e.get('error') or '')[:120]})")]
        cmv = f"CMV {e.get('engine_action')} {e.get('engine_side') or ''}".strip()
        verdict = str(e.get("verdict"))
        plan = ""
        if e.get("stop_view") not in (None, "NA") or e.get("target_view") not in (None, "NA"):
            plan = f" | stop {e.get('stop_view')}, targets {e.get('target_view')}"
        lv = ", ".join(f"{'S' if x.get('kind') == 'SUPPORT' else 'R'} {_n(x.get('price'))}" for x in e.get("key_levels") or [])
        lv = f" | levels {lv}" if lv else ""
        nh = e.get("next_hour") or {}
        if nh:
            lv += f" | next hr {nh.get('direction')} {_n(nh.get('expected_low'))}-{_n(nh.get('expected_high'))}"
        if e.get("suggested_stop") is not None:
            lv += f" | Gemini stop {_n(e.get('suggested_stop'), 1)}"
        why = "; ".join(e.get("reasons") or [])[:180]
        warn = " | unverified numbers dropped" if e.get("unsupported_numbers") else ""
        level = {"CONFIRM": "good", "CAUTION": "warn", "REJECT": "warn"}.get(verdict, "info")
        return [("AI", level, sym, f"Gemini {bar} bar: {verdict} {cmv} (Gemini wants {e.get('stance')}, "
                                   f"{_n(e.get('confidence'), 2)}){plan}{lv} | {why}{warn}")]
    if ev == "AI_TRADE_CHECK":
        t = e.get("today") or {}
        res = {True: "Gemini was RIGHT", False: "Gemini was WRONG", None: "not scored"}[e.get("ai_right")]
        sa = e.get("stop_advice") or {}
        adv = ""
        if sa.get("result") in ("BETTER", "WORSE", "SAME"):
            adv = (f" | stop advice ({sa.get('advice')} via {sa.get('advice_source')}) would exit {_n(sa.get('gemini_exit'), 1)} vs CMV "
                   f"{_n(sa.get('cmv_exit'), 1)}: {sa.get('result')} by {_n(abs(float(sa.get('points_diff') or 0)), 1)} pts")
        elif sa.get("result") == "NOT_TRIGGERED":
            adv = f" | stop advice never hit ({sa.get('advice_given', 0)} given)"
        return [("AI", "good" if e.get("ai_right") else "info", sym,
                 f"Gemini check on closed trade: Gemini said {e.get('verdict') or 'nothing'}, trade {_inr(e.get('pnl_inr'))} -> {res}"
                 f"{adv} | today right {t.get('right', 0)} / wrong {t.get('wrong', 0)} / caution {t.get('caution', 0)}")]
    if ev == "AI_TRADE_ADVICE":
        tm = str(e.get("journal_ts") or "")[11:16]
        if e.get("status") != "OK":
            return [("AI", "warn", sym, f"Gemini {tm} trade watch: no advice ({e.get('status')}: {str(e.get('error') or '')[:100]})")]
        act = str(e.get("action"))
        what = f"TIGHTEN stop {_n(e.get('cmv_stop'), 1)} -> {_n(e.get('new_stop'), 1)}" if act == "TIGHTEN_STOP" else act
        p30 = e.get("next_30min") or {}
        pred = f" | next 30m {p30.get('direction')} {_n(p30.get('expected_low'))}-{_n(p30.get('expected_high'))}" if p30 else ""
        why = "; ".join(e.get("reasons") or [])[:160]
        if e.get("book") == "GEM":
            what = f"TIGHTEN stop {_n(e.get('stop'), 1)} -> {_n(e.get('new_stop'), 1)}" if act == "TIGHTEN_STOP" else act
        who = "Gemini book" if e.get("book") == "GEM" else "Gemini"
        return [("AI", "warn" if act != "HOLD" else "info", sym,
                 f"{who} {tm} trade watch ({e.get('side')} @ {_n(e.get('price'), 1)}): {what}{pred} | {why}")]
    if ev == "AI_PREDICTION_CHECK":
        if e.get("status") != "OK":
            return []
        pr = e.get("predicted") or {}
        mark = "right" if e.get("direction_right") else "wrong"
        rng = "inside" if e.get("inside_range") else "outside"
        src = "next hr" if e.get("source") == "bar" else "next 30m"
        return [("AI", "good" if e.get("direction_right") else "info", sym,
                 f"Gemini {str(e.get('made_at'))[11:16]} {src} call {pr.get('direction')} {_n(pr.get('expected_low'))}-"
                 f"{_n(pr.get('expected_high'))}: went {e.get('actual_direction')} ({_n(e.get('actual_low'))}-{_n(e.get('actual_high'))}) "
                 f"-> direction {mark}, {rng} range"
                 + (f" | CMV rules held {(e.get('cmv') or {}).get('stance')}: {'right' if (e.get('cmv') or {}).get('right') else 'wrong'}"
                    if (e.get("cmv") or {}).get("call") else ""))]
    if ev == "AI_DAY_REVIEW":
        if e.get("status") != "OK":
            return [("AI", "warn", "", f"Gemini day review {e.get('day')}: {e.get('status')} {str(e.get('error') or '')[:120]}")]
        sug = "; ".join(f"{x.get('param')} {x.get('from')} -> {x.get('to')}" for x in e.get("suggestions") or []) or "no rule change needed"
        return [("AI", "info", "", f"Gemini day review {e.get('day')}: {str(e.get('day_summary') or '')[:200]} | "
                                   f"suggests (backtest first): {sug}")]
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
    if p_ltp is not None:
        for key, word, up in (("buy_trigger", "BUY", True), ("sell_trigger", "SELL", False)):
            lvl = cur.get(key)
            if lvl is None:
                continue
            crossed = (float(p_ltp) <= float(lvl) < float(ltp)) if up else (float(p_ltp) >= float(lvl) > float(ltp))
            if crossed:
                out.append(("MARKET", "warn", f"{sym} {'above' if up else 'below'} the {word} trigger {_n(lvl)} at {_n(ltp)}: "
                                              f"a {word} needs the {cur.get('next_check') or 'next'} 15m close "
                                              f"{'above' if up else 'below'} it"))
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
