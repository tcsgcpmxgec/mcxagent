"""AI live check: the facts we give the model, the answer we ask for, and how we check it. Pure; no I/O.

On every closed CMV bar the model reviews the engine's live decision and answers:
  verdict      CONFIRM / CAUTION / REJECT  - is CMV's signal (or its choice to stay flat / hold) right on this live data?
  stance       LONG / SHORT / FLAT         - what position the AI itself would want now
  stop_view    OK / TOO_TIGHT / TOO_WIDE / NA, target_view OK / TOO_NEAR / TOO_FAR / NA - on CMV's plan
  key_levels   support / resistance prices it is watching; each MUST be a price from the facts (else dropped + flagged)
  next_hour    prediction: direction UP / DOWN / SIDEWAYS and the high / low it expects in the next 60 minutes
               (scored live by ai.tracker against the prices the engine sees)
  suggested_stop  the stop it would use now when CMV enters or holds (scored at the trade's close: would it have
               exited better or worse than CMV's own stop and exits?)
  trade_stop   the stop for Gemini's OWN stance when it is LONG or SHORT. The Gemini paper book (ai.gem_engine, a separate
               paper account) trades the stance with this stop; code checks it and sizes the trade
  cmv_missing  one short sentence: what CMV's rules miss on this bar (empty when nothing)
Derived here in code, never taken from the model:
  * engine_stance   - what CMV wants after this bar (ENTER LONG -> LONG, HOLD SHORT -> SHORT, EXIT/NONE/BLOCK/SKIP -> FLAT)
  * agrees          - ai stance == engine stance
  * would_veto      - CMV said ENTER and the AI's verdict is REJECT (the only thing a later veto mode could act on)
  * unsupported_numbers - prices/levels quoted in the AI's reasons that are not in the facts we sent (a hallucination check)
Nothing here opens, sizes or closes a trade (ai.gem_engine trades the Gemini book; CMV's trades never change).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable, Final, Iterable

STANCES: Final[tuple[str, ...]] = ("LONG", "SHORT", "FLAT")
VERDICTS: Final[tuple[str, ...]] = ("CONFIRM", "CAUTION", "REJECT")
STOP_VIEWS: Final[tuple[str, ...]] = ("OK", "TOO_TIGHT", "TOO_WIDE", "NA")
TARGET_VIEWS: Final[tuple[str, ...]] = ("OK", "TOO_NEAR", "TOO_FAR", "NA")
LEVEL_KINDS: Final[tuple[str, ...]] = ("SUPPORT", "RESISTANCE")
DIRECTIONS: Final[tuple[str, ...]] = ("UP", "DOWN", "SIDEWAYS")
MAX_RANGE_ATR: Final[float] = 6.0     # a predicted high-low wider than this many ATR is not a prediction
MAX_STOP_ATR: Final[float] = 5.0      # a suggested stop further than this many ATR from the price is ignored
PREDICTION_SCHEMA: Final[dict[str, Any]] = {"type": "OBJECT", "properties": {
    "direction": {"type": "STRING", "enum": list(DIRECTIONS)},
    "expected_high": {"type": "NUMBER"}, "expected_low": {"type": "NUMBER"}},
    "required": ["direction", "expected_high", "expected_low"]}
BARS_SENT: Final[int] = 24          # ASSUMPTION: 6 hours of 15m bars is enough recent context
DAYS_SENT: Final[int] = 10          # ASSUMPTION: two weeks of daily closes
HEADLINES_SENT: Final[int] = 5
NUM_TOLERANCE: Final[float] = 0.005  # a quoted number within 0.5% of a sent number counts as supported

# Response schema in the OpenAPI subset that google-genai accepts as `response_schema`.
SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": list(VERDICTS)},
        "stance": {"type": "STRING", "enum": list(STANCES)},
        "confidence": {"type": "NUMBER"},
        "stop_view": {"type": "STRING", "enum": list(STOP_VIEWS)},
        "target_view": {"type": "STRING", "enum": list(TARGET_VIEWS)},
        "key_levels": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "price": {"type": "NUMBER"}, "kind": {"type": "STRING", "enum": list(LEVEL_KINDS)}},
            "required": ["price", "kind"]}},
        "next_hour": PREDICTION_SCHEMA,
        "suggested_stop": {"type": "NUMBER"},
        "trade_stop": {"type": "NUMBER"},
        "cmv_missing": {"type": "STRING"},
        "reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
        "risk_flags": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["verdict", "stance", "confidence", "stop_view", "target_view", "next_hour", "reasons"],
    "propertyOrdering": ["stance", "confidence", "trade_stop", "next_hour", "cmv_missing", "verdict", "stop_view",
                         "target_view", "key_levels", "suggested_stop", "reasons", "risk_flags"],
}

SYSTEM: Final[str] = (
    "You are an independent discretionary trader on MCX crude oil futures (CRUDEOILM, prices in INR per barrel), "
    "working next to a rule-based paper-trading engine (CMV). A 15-minute bar has just closed. "
    "FIRST decide your own stance from the price action itself: the 15m bars (trend, higher highs / lower lows, ranges "
    "and breaks, momentum, where the last bar closed), the daily closes, the M1-M2 spread and the news. CMV's rules "
    "(its daily-trend filter, curve veto, breakout and entry window) are already traded by CMV; do NOT use them as a "
    "reason for your own stance. Your stance is valuable exactly when you see a move CMV's rules miss or a CMV trade "
    "that is about to fail. If the 15m move is clear and tradeable, take it even when CMV is flat. "
    "THEN judge CMV's decision on the live facts: verdict CONFIRM if you agree, CAUTION if it is acceptable but weak or risky, "
    "REJECT if you think it is wrong (this includes CMV staying flat when you see a clear trade, or holding a position "
    "you would exit). Judge CMV's stop and targets when it has a plan (else NA). key_levels: at most 4 support or "
    "resistance prices, each copied exactly from a bar high, low or close in the facts. "
    "next_hour: predict the next 60 minutes from the last price: direction (SIDEWAYS = a net move under a quarter of "
    "atr_15m), and the highest and lowest price you expect. suggested_stop: only when CMV enters or holds a position, "
    "the stop price you would use right now (it may equal CMV's stop). "
    "Your stance is also traded in a SEPARATE paper account, the Gemini book (CMV's trades never change): LONG or SHORT "
    "opens or keeps a Gemini position, FLAT closes it. Its job is to catch profitable moves CMV's rules miss and to "
    "avoid stops CMV takes, so trade only when you see a real edge. When your stance is LONG or SHORT give trade_stop: "
    "the protective stop for YOUR position (below the price for LONG, above for SHORT, normally 0.5 to 3 atr_15m away). "
    "gemini_position in the facts is the Gemini book's open position, if any. cmv_missing: one short sentence on what "
    "CMV's rules miss on this bar, or empty. Your answer is recorded and scored live. "
    "Use ONLY the facts in the JSON you are given. Do not use any price, level or event you remember from elsewhere. "
    "If the price action is genuinely unclear (choppy, no structure), answer FLAT. "
    "Every number you write in a reason must be copied from the facts. Keep at most 3 short reasons. "
    "confidence is 0 to 1: how sure you are that YOUR stance beats the alternatives over the next 1-2 hours "
    "(for FLAT: how sure you are that there is no tradeable move)."
)


def _r(v: Any, d: int = 2) -> Any:
    try:
        return round(float(v), d)
    except (TypeError, ValueError):
        return None


RETRY_WAITS_S: Final[tuple[float, ...]] = (3.0, 8.0)   # Vertex 429/503/504 are usually brief capacity limits


def with_retry(fn: Callable[[], Any], *, waits: tuple[float, ...] = RETRY_WAITS_S,
               sleep: Callable[[float], None] = time.sleep) -> Any:
    """Call fn; on a transient model error (429 / 503 / 504 in the message) wait and try again, then re-raise."""
    for i in range(len(waits) + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - only transient codes are retried
            msg = str(exc)
            if i >= len(waits) or not any(c in msg for c in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "504",
                                                             "DEADLINE_EXCEEDED")):
                raise
            sleep(waits[i])
    raise RuntimeError("unreachable")


def engine_stance(action: str, side: str) -> str:
    if action in ("ENTER", "HOLD") and side in ("LONG", "SHORT"):
        return side
    return "FLAT"


def build_facts(*, rec: dict[str, Any], bars: Iterable[Any], days: Iterable[Any], headlines: Iterable[dict[str, Any]] = (),
                position: dict[str, Any] | None = None, plan: dict[str, Any] | None = None,
                gem_position: dict[str, Any] | None = None) -> dict[str, Any]:
    """The only information the model sees. `rec` is the CMV_DECISION journal record of the bar just closed."""
    bl = list(bars)[-BARS_SENT:]
    dl = list(days)[-DAYS_SENT:]
    return {
        "symbol": rec.get("symbol"),
        "bar_closed_at_ist": rec.get("bar_end"),
        "last_price": _r(rec.get("ltp")),
        "last_bar": ({"t": bl[-1].start.strftime("%m-%d %H:%M"), "o": _r(bl[-1].o), "h": _r(bl[-1].h), "l": _r(bl[-1].l),
                      "c": _r(bl[-1].c), "close_below_high": _r(bl[-1].h - bl[-1].c), "close_above_low": _r(bl[-1].c - bl[-1].l)}
                     if bl else None),
        "bars_15m_oldest_first": [{"t": b.start.strftime("%m-%d %H:%M"), "o": _r(b.o), "h": _r(b.h), "l": _r(b.l), "c": _r(b.c)}
                                  for b in bl],
        "daily_closes_oldest_first": [{"d": b.start.strftime("%Y-%m-%d"), "c": _r(b.c)} for b in dl],
        "engine": {
            "name": "CMV (curve + momentum + volatility, rule-based)",
            "decision": rec.get("action"), "side": rec.get("side") or None, "reason": rec.get("reason"),
            "trend_15m": rec.get("trend"), "breakout": rec.get("breakout"), "strength": _r(rec.get("strength"), 3),
            "daily_bias": rec.get("daily"), "atr_15m": _r(rec.get("atr")),
            "m1_m2_spread": _r(rec.get("spread")), "curve_signal": rec.get("curve"),
            "curve_value": _r(rec.get("curve_value"), 3), "curve_change": _r(rec.get("curve_change"), 3),
            "plan": plan or None,
        },
        "open_position": position,
        "gemini_position": gem_position,
        "news_headlines": [{"title": h.get("title"), "source": h.get("source"), "published": h.get("published")}
                           for h in list(headlines)[:HEADLINES_SENT]],
    }


def build_prompt(facts: dict[str, Any]) -> str:
    return ("Facts (JSON):\n" + json.dumps(facts, separators=(",", ":"), default=str)
            + "\n\nFirst: from the price action, what position do YOU want now (with trade_stop for LONG/SHORT), and "
              "what is the next hour likely to do? Then: is CMV's decision on this bar right, what do you think of its "
              "stop and targets, and which levels are you watching?")


def prompt_sha(system: str, prompt: str) -> str:
    return hashlib.sha256((system + "\n" + prompt).encode()).hexdigest()[:16]


_NUM = re.compile(r"-?\d[\d,]*\.?\d*")


def _numbers(obj: Any) -> list[float]:
    out: list[float] = []
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float)):
        return [float(obj)]
    if isinstance(obj, dict):
        for v in obj.values():
            out += _numbers(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out += _numbers(v)
    elif isinstance(obj, str):
        for m in _NUM.findall(obj):
            try:
                out.append(float(m.replace(",", "")))
            except ValueError:
                pass
    return out


def unsupported_numbers(texts: Iterable[str], facts: dict[str, Any]) -> list[float]:
    """Numbers in the AI's text that do not match any number we sent. Only checks values that look like prices or
    levels (abs >= 100 or with a decimal point); small integers such as '20-bar' or '3 ATR' are not checked."""
    known = _numbers(facts)
    bad: list[float] = []
    for t in texts:
        for m in _NUM.findall(t):
            if "." not in m and abs(float(m.replace(",", "") or 0)) < 100:
                continue
            try:
                x = float(m.replace(",", ""))
            except ValueError:
                continue
            if not any(abs(x - k) <= max(abs(k) * NUM_TOLERANCE, 0.01) for k in known):
                bad.append(x)
    return bad


def check_prediction(p: Any, price: Any, atr: Any) -> tuple[dict[str, Any] | None, str]:
    """A usable prediction: known direction, low < high, the current price inside the range, not absurdly wide."""
    if not isinstance(p, dict):
        return None, "missing"
    d = str(p.get("direction") or "").upper()
    try:
        hi, lo, px = float(p.get("expected_high")), float(p.get("expected_low")), float(price)
    except (TypeError, ValueError):
        return None, "high/low not numbers"
    if d not in DIRECTIONS:
        return None, f"bad direction {p.get('direction')!r}"
    if not lo < hi:
        return None, "low not below high"
    if not lo <= px <= hi:
        return None, f"range {lo}-{hi} does not contain the price {px}"
    a = float(atr or 0)
    if a > 0 and hi - lo > MAX_RANGE_ATR * a:
        return None, f"range wider than {MAX_RANGE_ATR:g} ATR"
    return {"direction": d, "expected_high": round(hi, 2), "expected_low": round(lo, 2)}, ""


def check_stop(stop: Any, side: str, price: Any, atr: Any) -> tuple[float | None, str]:
    """A suggested stop on the protective side of the price (below for LONG, above for SHORT), within MAX_STOP_ATR."""
    if stop is None or side not in ("LONG", "SHORT"):
        return None, ""
    try:
        x, px = float(stop), float(price)
    except (TypeError, ValueError):
        return None, "stop not a number"
    if (side == "LONG" and x >= px) or (side == "SHORT" and x <= px):
        return None, f"stop {x} is on the wrong side of the price {px} for a {side}"
    a = float(atr or 0)
    if a > 0 and abs(px - x) > MAX_STOP_ATR * a:
        return None, f"stop more than {MAX_STOP_ATR:g} ATR away"
    return round(x, 2), ""


def parse(raw: str, facts: dict[str, Any]) -> dict[str, Any]:
    """Model text -> validated opinion. Raises ValueError on anything malformed (the caller journals it as ERROR)."""
    try:
        d = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"not JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise ValueError("not a JSON object")
    stance = str(d.get("stance") or "").upper()
    if stance not in STANCES:
        raise ValueError(f"bad stance {d.get('stance')!r}")
    try:
        conf = min(max(float(d.get("confidence")), 0.0), 1.0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bad confidence {d.get('confidence')!r}") from exc
    verdict = str(d.get("verdict") or "").upper()
    if verdict not in VERDICTS:
        raise ValueError(f"bad verdict {d.get('verdict')!r}")
    stop_view = str(d.get("stop_view") or "NA").upper()
    target_view = str(d.get("target_view") or "NA").upper()
    stop_view = stop_view if stop_view in STOP_VIEWS else "NA"
    target_view = target_view if target_view in TARGET_VIEWS else "NA"
    known = _numbers(facts)
    levels, invented = [], []
    for lv in (d.get("key_levels") or [])[:4]:
        try:
            px, kind = float(lv.get("price")), str(lv.get("kind") or "").upper()
        except (AttributeError, TypeError, ValueError):
            continue
        if kind not in LEVEL_KINDS:
            continue
        if any(abs(px - k) <= max(abs(k) * NUM_TOLERANCE, 0.01) for k in known):
            levels.append({"price": round(px, 2), "kind": kind})
        else:
            invented.append(px)
    reasons = [str(x)[:240] for x in (d.get("reasons") or [])][:3]
    flags = [str(x)[:120] for x in (d.get("risk_flags") or [])][:5]
    eng = facts.get("engine") or {}
    es = engine_stance(str(eng.get("decision") or ""), str(eng.get("side") or ""))
    pred, pred_err = check_prediction(d.get("next_hour"), facts.get("last_price"), eng.get("atr_15m"))
    stop, stop_err = check_stop(d.get("suggested_stop"), es, facts.get("last_price"), eng.get("atr_15m"))
    tstop, tstop_err = check_stop(d.get("trade_stop"), stance, facts.get("last_price"), eng.get("atr_15m"))
    if stance in ("LONG", "SHORT") and d.get("trade_stop") is None:
        tstop_err = "no trade_stop for a LONG/SHORT stance"
    missing = str(d.get("cmv_missing") or "").strip()[:240]
    own = [x for x in (pred or {}).values() if isinstance(x, float)] + [x for x in (stop, tstop) if x is not None]
    unsupported = [x for x in unsupported_numbers(reasons + flags + ([missing] if missing else []), facts)
                   if not any(abs(x - k) <= max(abs(k) * NUM_TOLERANCE, 0.01) for k in own)]
    return {
        "verdict": verdict, "stance": stance, "confidence": round(conf, 3), "stop_view": stop_view,
        "target_view": target_view, "key_levels": levels, "reasons": reasons, "risk_flags": flags,
        "engine_stance": es, "agrees": stance == es,
        "would_veto": eng.get("decision") == "ENTER" and verdict == "REJECT",
        "next_hour": pred, "prediction_error": pred_err or None,
        "suggested_stop": stop, "suggested_stop_error": stop_err or None,
        "trade_stop": tstop, "trade_stop_error": tstop_err or None, "cmv_missing": missing,
        "unsupported_numbers": invented + unsupported,
    }
