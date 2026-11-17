"""Gemini live trade watch: while a CMV paper position is open, Gemini advises on the stop as the price moves. Pure.

Asked between bars when the live price has moved enough (see ai.shadow: AI_WATCH_MOVE_ATR, AI_WATCH_NEAR_STOP_ATR):
  action     HOLD (keep CMV's stop) / TIGHTEN_STOP (new_stop, strictly between CMV's stop and the live price) / EXIT_NOW
  next_30min prediction: direction and expected high / low over the next 30 minutes (scored live)
Validated here: a TIGHTEN_STOP whose new_stop is not between the stop and the price is turned into HOLD and flagged.
Advice on a CMV position is never executed. ai.tracker scores it when the trade closes: exit where Gemini said vs where
CMV actually exited. Advice on a Gemini-book position (owner="GEM", ai.gem_engine) IS executed on that book: TIGHTEN_STOP
moves its stop, EXIT_NOW closes it. The stop can never be widened.
"""

from __future__ import annotations

import json
from typing import Any, Final

from ai import opinion

ACTIONS: Final[tuple[str, ...]] = ("HOLD", "TIGHTEN_STOP", "EXIT_NOW")

SYSTEM: Final[str] = (
    "You watch an OPEN paper position of a rule-based engine (CMV) on MCX crude oil futures (CRUDEOILM, INR per barrel) "
    "in the live market. The price has just moved enough to ask you again. CMV manages the trade with its stop, an ATR "
    "trail and staged targets. Decide what you would do with the stop right now: HOLD (keep CMV's stop), TIGHTEN_STOP "
    "(give new_stop, strictly between CMV's current stop and the live price) or EXIT_NOW. "
    "Then predict the next 30 minutes from the live price: direction (SIDEWAYS = a net move under a quarter of the ATR) "
    "and the highest and lowest price you expect. Use ONLY the facts; copy every number in your reasons from them. "
    "Your advice is recorded and scored against what the market does; it does not change the trade."
)

SYSTEM_GEM: Final[str] = (
    "You manage YOUR OWN open paper position in the Gemini book (a separate paper account next to a rule-based engine, "
    "CMV) on MCX crude oil futures (CRUDEOILM, INR per barrel) in the live market. The price has just moved enough to "
    "ask you again. Your answer is EXECUTED on this position: HOLD (keep the stop), TIGHTEN_STOP (give new_stop, "
    "strictly between the current stop and the live price; a stop can never be widened) or EXIT_NOW (close at the live "
    "price). Lock in profit when the move looks done and cut the trade before the stop when it looks wrong. "
    "Then predict the next 30 minutes from the live price: direction (SIDEWAYS = a net move under a quarter of the ATR) "
    "and the highest and lowest price you expect. Use ONLY the facts; copy every number in your reasons from them."
)

SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": list(ACTIONS)},
        "new_stop": {"type": "NUMBER"},
        "confidence": {"type": "NUMBER"},
        "next_30min": opinion.PREDICTION_SCHEMA,
        "reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["action", "confidence", "next_30min", "reasons"],
    "propertyOrdering": ["action", "new_stop", "confidence", "next_30min", "reasons"],
}


def build_facts(*, symbol: str, now: str, price: float, position: dict[str, Any], trigger: str,
                recent_prices: list[dict[str, Any]], bars: list[Any], last_decision: dict[str, Any] | None,
                owner: str = "CMV") -> dict[str, Any]:
    side, entry = position["side"], float(position["entry"])
    sgn = 1 if side == "LONG" else -1
    atr = float(position.get("atr") or 0)
    return {
        "symbol": symbol, "now_ist": now, "live_price": round(price, 2), "why_asked_now": trigger,
        "position": {"side": side, "entry": round(entry, 2), ("cmv_stop" if owner == "CMV" else "stop"): round(float(position["stop"]), 2),
                     "best_price": round(float(position.get("best") or entry), 2), "lots": position.get("lots"),
                     "atr_at_entry": round(atr, 2), "open_points": round(sgn * (price - entry), 2),
                     "targets_left": position.get("targets") or [], "opened_at": position.get("opened_at")},
        "prices_last_minutes_oldest_first": recent_prices[-45:],
        "bars_15m_oldest_first": [{"t": b.start.strftime("%m-%d %H:%M"), "o": round(b.o, 2), "h": round(b.h, 2),
                                   "l": round(b.l, 2), "c": round(b.c, 2)} for b in bars[-8:]],
        "cmv_last_bar": {k: (last_decision or {}).get(k) for k in ("action", "trend", "breakout", "curve", "atr", "reason")}
        if last_decision else None,
    }


def build_prompt(facts: dict[str, Any]) -> str:
    return ("Facts (JSON):\n" + json.dumps(facts, separators=(",", ":"), default=str)
            + "\n\nWhat would you do with this position's stop right now, and where is the price going in the next 30 minutes?")


def parse(raw: str, facts: dict[str, Any]) -> dict[str, Any]:
    try:
        d = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"not JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise ValueError("not a JSON object")
    action = str(d.get("action") or "").upper()
    if action not in ACTIONS:
        raise ValueError(f"bad action {d.get('action')!r}")
    try:
        conf = min(max(float(d.get("confidence")), 0.0), 1.0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bad confidence {d.get('confidence')!r}") from exc
    pos, px = facts["position"], float(facts["live_price"])
    flags: list[str] = []
    new_stop = None
    if action == "TIGHTEN_STOP":
        try:
            x = float(d.get("new_stop"))
        except (TypeError, ValueError):
            x = None
        stop = float(pos["cmv_stop"] if "cmv_stop" in pos else pos["stop"])
        ok = x is not None and ((pos["side"] == "LONG" and stop < x < px) or (pos["side"] == "SHORT" and px < x < stop))
        if ok:
            new_stop = round(x, 2)
        else:
            flags.append(f"TIGHTEN_STOP to {d.get('new_stop')} is not between the stop {stop} and the price {px}: treated as HOLD")
            action = "HOLD"
    pred, pred_err = opinion.check_prediction(d.get("next_30min"), px, pos.get("atr_at_entry"))
    reasons = [str(x)[:240] for x in (d.get("reasons") or [])][:3]
    own = [x for x in (pred or {}).values() if isinstance(x, float)] + ([new_stop] if new_stop is not None else [])
    unsupported = [x for x in opinion.unsupported_numbers(reasons, facts)
                   if not any(abs(x - k) <= max(abs(k) * opinion.NUM_TOLERANCE, 0.01) for k in own)]
    return {"action": action, "new_stop": new_stop, "confidence": round(conf, 3), "next_30min": pred,
            "prediction_error": pred_err or None, "reasons": reasons, "flags": flags, "unsupported_numbers": unsupported}
