"""AI live check: the facts we give the model, the answer we ask for, and how we check it. Pure; no I/O.

On every closed CMV bar the model reviews the engine's live decision and answers:
  verdict      CONFIRM / CAUTION / REJECT  - is CMV's signal (or its choice to stay flat / hold) right on this live data?
  stance       LONG / SHORT / FLAT         - what position the AI itself would want now
  stop_view    OK / TOO_TIGHT / TOO_WIDE / NA, target_view OK / TOO_NEAR / TOO_FAR / NA - on CMV's plan
  key_levels   support / resistance prices it is watching; each MUST be a price from the facts (else dropped + flagged)
Derived here in code, never taken from the model:
  * engine_stance   - what CMV wants after this bar (ENTER LONG -> LONG, HOLD SHORT -> SHORT, EXIT/NONE/BLOCK/SKIP -> FLAT)
  * agrees          - ai stance == engine stance
  * would_veto      - CMV said ENTER and the AI's verdict is REJECT (the only thing a later veto mode could act on)
  * unsupported_numbers - prices/levels quoted in the AI's reasons that are not in the facts we sent (a hallucination check)
Nothing here opens, sizes or closes a trade.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Final, Iterable

STANCES: Final[tuple[str, ...]] = ("LONG", "SHORT", "FLAT")
VERDICTS: Final[tuple[str, ...]] = ("CONFIRM", "CAUTION", "REJECT")
STOP_VIEWS: Final[tuple[str, ...]] = ("OK", "TOO_TIGHT", "TOO_WIDE", "NA")
TARGET_VIEWS: Final[tuple[str, ...]] = ("OK", "TOO_NEAR", "TOO_FAR", "NA")
LEVEL_KINDS: Final[tuple[str, ...]] = ("SUPPORT", "RESISTANCE")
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
        "reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
        "risk_flags": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["verdict", "stance", "confidence", "stop_view", "target_view", "reasons"],
    "propertyOrdering": ["verdict", "stance", "confidence", "stop_view", "target_view", "key_levels", "reasons", "risk_flags"],
}

SYSTEM: Final[str] = (
    "You are a live second opinion for a rule-based paper-trading engine (CMV) on MCX crude oil futures "
    "(CRUDEOILM, prices in INR per barrel). A 15-minute bar has just closed and CMV has made its decision. "
    "Judge that decision on the live facts: verdict CONFIRM if you agree, CAUTION if it is acceptable but weak or risky, "
    "REJECT if you think it is wrong (this includes CMV staying flat when you see a clear trade, or holding a position "
    "you would exit). Judge CMV's stop and targets when it has a plan (else NA). key_levels: at most 4 support or "
    "resistance prices, each copied exactly from a bar high, low or close in the facts. "
    "Your answer is recorded, shown next to CMV's decision and scored when trades close; it does not place trades. "
    "Use ONLY the facts in the JSON you are given. Do not use any price, level or event you remember from elsewhere. "
    "If the facts are not enough to prefer a side, answer FLAT. "
    "Every number you write in a reason must be copied from the facts. Keep at most 3 short reasons. "
    "confidence is 0 to 1: how sure you are that your stance beats the alternatives over the next 1-2 hours."
)


def _r(v: Any, d: int = 2) -> Any:
    try:
        return round(float(v), d)
    except (TypeError, ValueError):
        return None


def engine_stance(action: str, side: str) -> str:
    if action in ("ENTER", "HOLD") and side in ("LONG", "SHORT"):
        return side
    return "FLAT"


def build_facts(*, rec: dict[str, Any], bars: Iterable[Any], days: Iterable[Any], headlines: Iterable[dict[str, Any]] = (),
                position: dict[str, Any] | None = None, plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """The only information the model sees. `rec` is the CMV_DECISION journal record of the bar just closed."""
    bl = list(bars)[-BARS_SENT:]
    dl = list(days)[-DAYS_SENT:]
    return {
        "symbol": rec.get("symbol"),
        "bar_closed_at_ist": rec.get("bar_end"),
        "last_price": _r(rec.get("ltp")),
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
        "news_headlines": [{"title": h.get("title"), "source": h.get("source"), "published": h.get("published")}
                           for h in list(headlines)[:HEADLINES_SENT]],
    }


def build_prompt(facts: dict[str, Any]) -> str:
    return ("Facts (JSON):\n" + json.dumps(facts, separators=(",", ":"), default=str)
            + "\n\nIs CMV's decision on this bar right? Give your verdict, the position you would want now, your view of "
              "CMV's stop and targets, and the levels you are watching.")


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
    return {
        "verdict": verdict, "stance": stance, "confidence": round(conf, 3), "stop_view": stop_view,
        "target_view": target_view, "key_levels": levels, "reasons": reasons, "risk_flags": flags,
        "engine_stance": es, "agrees": stance == es,
        "would_veto": eng.get("decision") == "ENTER" and verdict == "REJECT",
        "unsupported_numbers": invented + unsupported_numbers(reasons + flags, facts),
    }
