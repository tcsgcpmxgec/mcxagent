"""Gemini end-of-day review: reads the day's LIVE journal, explains the price moves against CMV's decisions and
Gemini's own live verdicts, and suggests rule changes as testable CMV settings. Never changes a setting.

Each suggestion must be ONE CmvConfig parameter (TUNABLE below) with a value inside the allowed range; anything
else is rejected and listed. Every accepted suggestion comes with the backtest flag that tests it:
    python3 research/cmv_backtest.py <data args> --set stop_atr=2.5
The backtest decides (see --set in research/cmv_backtest.py). One day is never evidence on its own.

Run on the server (POST /api/admin/daily-close, when AI_SHADOW_ENABLED) or locally:
    gsutil -m cp "gs://mcx01-514711-mcx-history/journal/2026-11-18/*.jsonl" ~/j/2026-11-18/
    python3 -m ai.day_review ~/j/2026-11-18 --day 2026-11-18 --out review.json
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import fields, replace
from datetime import date
import json
from pathlib import Path
import re
import sys
from typing import Any, Final

from ai import opinion
from cmv.config import SPREAD_METHODS, CmvConfig

# parameter -> allowed values (tuple) or (min, max) numeric range. ASSUMPTION: wide but sane bounds, not fitted.
TUNABLE: Final[dict[str, Any]] = {
    "ma_fast": (5, 60), "ma_slow": (20, 200), "breakout_n": (2, 30),
    "daily_bias": (True, False), "daily_fast": (2, 20), "daily_slow": (5, 60),
    "curve_filter": (True, False), "curve_mode": ("require", "veto"), "spread_method": SPREAD_METHODS,
    "carry_days": (3, 30), "z_level": (0.1, 2.0),
    "stop_atr": (0.5, 5.0), "trail_atr": (0.5, 6.0), "targets_atr": "ATR list, e.g. 1,2,3 or empty",
    "first_entry": "HH:MM", "last_entry": "HH:MM",
}
MAX_SUGGESTIONS: Final[int] = 3
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

SYSTEM: Final[str] = (
    "You review one live trading day of a rule-based paper-trading engine (CMV) on MCX crude oil futures "
    "(CRUDEOILM, INR per barrel, 15-minute bars), and the live verdicts Gemini gave on each bar. "
    "Use ONLY the facts given; copy every number you write from them. "
    "1) Describe the day's main price moves (times and prices from price_path). "
    "2) Say what CMV got right and wrong against those moves (missed moves, late entries, stops hit, blocked trades). "
    "3) Say which Gemini verdicts were right or wrong. "
    "4) Suggest at most 3 rule changes. Each must change exactly ONE parameter listed in tunable (current value shown) "
    "to a value inside its allowed range, and say which bars of today it would have changed. Prefer no suggestion to a "
    "weak one. The owner backtests every suggestion and adopts it only if the backtest convinces."
)

SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "day_summary": {"type": "STRING"},
        "big_moves": {"type": "ARRAY", "items": {"type": "STRING"}},
        "cmv_right": {"type": "ARRAY", "items": {"type": "STRING"}},
        "cmv_wrong": {"type": "ARRAY", "items": {"type": "STRING"}},
        "gemini_verdicts": {"type": "STRING"},
        "suggestions": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "param": {"type": "STRING"}, "value": {"type": "STRING"}, "why": {"type": "STRING"},
            "expected_effect": {"type": "STRING"}}, "required": ["param", "value", "why"]}},
    },
    "required": ["day_summary", "big_moves", "cmv_right", "cmv_wrong", "suggestions"],
    "propertyOrdering": ["day_summary", "big_moves", "cmv_right", "cmv_wrong", "gemini_verdicts", "suggestions"],
}


def _hm(ts: Any) -> str:
    return str(ts or "")[11:16]


def day_facts(entries: list[dict[str, Any]], cfg: CmvConfig, day: str = "") -> dict[str, Any]:
    by = lambda ev: [e for e in entries if e.get("event") == ev]  # noqa: E731
    path = sorted(by("CURVE_BAR"), key=lambda e: str(e.get("bar_start")))
    decisions = sorted(by("CMV_DECISION"), key=lambda e: str(e.get("bar_start")))
    ops = {(e.get("symbol"), e.get("bar_start")): e for e in by("AI_OPINION") if e.get("status") == "OK"}
    closes = by("PAPER_CLOSED")
    return {
        "day": day,
        "price_path": [{"t": _hm(e.get("bar_start")), "close": e.get("m1_close"), "spread": e.get("spread"),
                        "curve": e.get("curve")} for e in path],
        "cmv_decisions": [{"t": _hm(e.get("bar_start")), "action": e.get("action"), "side": e.get("side") or None,
                           "trend": e.get("trend"), "breakout": e.get("breakout"), "curve": e.get("curve"), "atr": e.get("atr"),
                           "reason": str(e.get("reason") or "")[:120],
                           "gemini": (lambda o: {"verdict": o.get("verdict"), "stance": o.get("stance"),
                                                 "confidence": o.get("confidence")} if o else None)(
                               ops.get((e.get("symbol"), e.get("bar_start"))))}
                          for e in decisions],
        "trades_opened": [{"t": _hm(e.get("bar_ts")), "engine": e.get("engine"), "side": e.get("side"), "entry": e.get("entry"),
                           "stop": e.get("stop"), "lots": e.get("lots"), "trade_id": e.get("trade_id")} for e in by("PAPER_OPENED")],
        "trades_closed": [{"trade_id": e.get("trade_id"), "exit": e.get("exit_price"), "pnl_inr": e.get("realized_pnl_inr"),
                           "exit_reason": e.get("exit_reason"), "partial": bool(e.get("partial"))} for e in closes],
        "gemini_trade_checks": [{"trade_id": e.get("trade_id"), "verdict": e.get("verdict"), "pnl_inr": e.get("pnl_inr"),
                                 "gemini_right": e.get("ai_right")} for e in by("AI_TRADE_CHECK")],
        "decision_counts": dict(Counter(e.get("action") for e in decisions)),
        "tunable": {k: {"current": getattr(cfg, k), "allowed": list(v) if isinstance(v, tuple) else v} for k, v in TUNABLE.items()},
    }


def check_suggestion(s: dict[str, Any], cfg: CmvConfig) -> tuple[dict[str, Any] | None, str]:
    """(accepted suggestion with typed value and backtest flag, '') or (None, why rejected)."""
    p = str(s.get("param") or "").strip()
    raw = str(s.get("value") if s.get("value") is not None else "").strip()
    if p not in TUNABLE:
        return None, f"{p!r} is not a tunable CMV parameter"
    cur = getattr(cfg, p)
    allowed = TUNABLE[p]
    try:
        if isinstance(cur, bool):
            if raw.lower() not in ("true", "false"):
                return None, f"{p} must be true or false"
            val: Any = raw.lower() == "true"
        elif isinstance(cur, int):
            val = int(float(raw))
        elif isinstance(cur, float):
            val = float(raw)
        else:
            val = raw
    except ValueError:
        return None, f"{p}={raw!r} is not a {type(cur).__name__}"
    if isinstance(allowed, tuple) and len(allowed) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in allowed):
        if not allowed[0] <= val <= allowed[1]:
            return None, f"{p}={val} outside {allowed[0]}..{allowed[1]}"
    elif isinstance(allowed, tuple) and val not in allowed:
        return None, f"{p}={val!r} not one of {allowed}"
    elif p in ("first_entry", "last_entry") and not _HHMM.match(val):
        return None, f"{p} must be HH:MM"
    if val == cur:
        return None, f"{p} is already {cur!r}"
    try:
        new = replace(cfg, **{p: val})
        new.target_levels()
        if new.ma_fast >= new.ma_slow or new.daily_fast >= new.daily_slow or new.first_entry >= new.last_entry:
            return None, f"{p}={val!r} breaks fast < slow or first_entry < last_entry"
    except ValueError as exc:
        return None, str(exc)
    flag = f"{p}={'true' if val is True else 'false' if val is False else val}"
    return {"param": p, "from": cur, "to": val, "why": str(s.get("why") or "")[:400],
            "expected_effect": str(s.get("expected_effect") or "")[:300], "backtest_flag": f"--set {flag}"}, ""


def parse(raw: str, facts: dict[str, Any], cfg: CmvConfig) -> dict[str, Any]:
    try:
        d = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"not JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise ValueError("not a JSON object")
    accepted, rejected = [], []
    for s in (d.get("suggestions") or [])[:MAX_SUGGESTIONS]:
        ok, why = check_suggestion(s if isinstance(s, dict) else {}, cfg)
        (accepted.append(ok) if ok else rejected.append({"suggestion": s, "rejected_because": why}))
    texts = [str(d.get("day_summary") or "")] + [str(x) for k in ("big_moves", "cmv_right", "cmv_wrong") for x in d.get(k) or []]
    texts.append(str(d.get("gemini_verdicts") or ""))
    texts += [a["why"] for a in accepted]
    return {
        "day_summary": str(d.get("day_summary") or "")[:1200],
        "big_moves": [str(x)[:300] for x in d.get("big_moves") or []][:6],
        "cmv_right": [str(x)[:300] for x in d.get("cmv_right") or []][:6],
        "cmv_wrong": [str(x)[:300] for x in d.get("cmv_wrong") or []][:6],
        "gemini_verdicts": str(d.get("gemini_verdicts") or "")[:800],
        "suggestions": accepted, "rejected_suggestions": rejected,
        "unsupported_numbers": opinion.unsupported_numbers(texts, facts),
    }


def review_day(entries: list[dict[str, Any]], *, client: Any, model: str, cfg: CmvConfig, day: str) -> dict[str, Any]:
    """One Gemini call. Never raises: failures come back as status ERROR."""
    out: dict[str, Any] = {"event": "AI_DAY_REVIEW", "day": day, "model": model}
    try:
        facts = day_facts(entries, cfg, day)
        if not facts["price_path"]:
            return {**out, "status": "NO_DATA", "error": "no CURVE_BAR entries in the journal for this day"}
        prompt = "Facts (JSON):\n" + json.dumps(facts, separators=(",", ":"), default=str)
        out["prompt_sha"] = opinion.prompt_sha(SYSTEM, prompt)
        conf: dict[str, Any] = {"system_instruction": SYSTEM, "temperature": 0.0,
                                "response_mime_type": "application/json", "response_schema": SCHEMA}
        try:
            import os

            from google.genai import types
            conf["thinking_config"] = types.ThinkingConfig(thinking_level=os.getenv("AI_REVIEW_THINKING", "medium"))
            conf["http_options"] = types.HttpOptions(timeout=int(float(os.getenv("AI_REVIEW_TIMEOUT_S", "240")) * 1000))
            conf = types.GenerateContentConfig(**conf)  # type: ignore[assignment]
        except Exception:  # noqa: BLE001 - tests pass a fake client that takes the dict
            pass
        resp = client.models.generate_content(model=model, contents=prompt, config=conf)
        if not getattr(resp, "text", None):
            raise ValueError("empty response")
        return {**out, "status": "OK", **parse(resp.text, facts, cfg),
                "note": "suggestions are hypotheses from ONE day; adopt only after research/cmv_backtest.py --set says so"}
    except Exception as exc:  # noqa: BLE001
        return {**out, "status": "ERROR", "error": f"{type(exc).__name__}: {exc}"[:300]}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - calls Gemini
    from ai.shadow import AiShadow
    from research.ai_score import load

    ap = argparse.ArgumentParser(description="Gemini end-of-day review of the live journal")
    ap.add_argument("paths", nargs="+", help="journal .jsonl files or directories of ONE day")
    ap.add_argument("--day", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--project", default=None)
    a = ap.parse_args(argv)
    cfg = CmvConfig.from_env()
    ai = AiShadow(journal=None, enabled=True, project_id=a.project)
    r = review_day(load(a.paths), client=ai.client, model=ai.model, cfg=cfg, day=a.day)
    print(json.dumps(r, indent=2, default=str))
    if a.out:
        Path(a.out).write_text(json.dumps(r, indent=2, default=str))
    return 0 if r.get("status") == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
