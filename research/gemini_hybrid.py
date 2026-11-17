"""Gemini predicts, CMV trades: backtest of Gemini's market call combined with CMV's rules. Research only.

Step 1 (--ask): for every closed 15m bar of the M1 contract (NOV until the 12 Nov roll, then DEC) Gemini gets the facts
up to that bar and answers ONE position-independent market call:
    regime      TREND_UP / TREND_DOWN / RANGE / UNCLEAR
    next_hour   UP / DOWN / SIDEWAYS, confidence, range_high / range_low
  Dates are hidden (bars are labelled D0 = today, D-1 = yesterday ... plus the weekday and time) so the model cannot
  recall what happened on that day. Answers are cached (research/results/gemini_regime_cache.jsonl), so step 2 can be
  re-run any number of times without new calls.
Step 2 (--test): research.cmv_backtest.run (cmv.decision as live: curve veto, targets 1/2/3, Rs 40,000) with Gemini's
call plugged in:
  H1 filter    CMV takes an entry only when Gemini's regime is a trend in that direction
  H2 unlock    a CMV breakout blocked ONLY by the daily filter is taken when Gemini's regime is a trend that way
  H1+H2        both
  H3 gemini    Gemini's regime replaces CMV's MA20/MA60 trend AND the daily filter; CMV's 8-bar breakout, curve veto,
               sizing, 2 ATR stop, 3 ATR trail and T1-T3 targets trade it; exit when Gemini's regime flips
  H3+daily     H3 with CMV's daily filter kept
Verdict (research.cmv_backtest.verdict): more net Rs than CMV alone over the period AND in each half, no deeper
drawdown, >= 20 trades. A missing or failed answer counts as UNCLEAR (no Gemini permission).

Run:
  gsutil -m cp "gs://mcx01-514711-mcx-history/history/CRUDEOILM/contract/*.parquet" DIR
  python3 -m research.gemini_hybrid --hist DIR --ask --test --out research/results/gemini_hybrid.json
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import os
import subprocess
import threading
import time
from typing import Any, Callable, Final

from cmv import decision, momentum as momentum_mod
from cmv.bars import Bar, atr, daily, resample
from cmv.contracts import roll_date
from research import cmv_backtest as bt
from research.rule_variants import DEC_EXP, LIVE_CMV, NOV_EXP, stitched_rows

CACHE: Final[str] = "research/results/gemini_regime_cache.jsonl"
MODEL: Final[str] = os.getenv("AI_MODEL", "gemini-3.5-flash")
REGIMES: Final[tuple[str, ...]] = ("TREND_UP", "TREND_DOWN", "RANGE", "UNCLEAR")
DAYS_SENT: Final[int] = 10
BARS_SENT: Final[int] = 32

SYSTEM: Final[str] = (
    "You read the market for a rule-based trading engine on MCX crude oil futures (INR per barrel). A 15-minute bar has "
    "just closed. Classify the market right now from the facts only: TREND_UP or TREND_DOWN when price structure shows a "
    "clear directional move that is likely to continue for the next 1-2 hours (higher highs and higher lows or the "
    "reverse, closes holding beyond the session average, pullbacks being bought or sold); RANGE when price is rotating "
    "between levels without follow-through (give range_high and range_low); UNCLEAR when neither fits. The engine only "
    "trades in the direction of your trend, so a false TREND costs money and RANGE is fine when in doubt. Consider the "
    "session (gap, open, session average, session high/low) as well as the previous days, but do not let the previous "
    "days overrule a clear move in today's session. Also predict the next hour: UP, DOWN or SIDEWAYS (a net move under a "
    "quarter of atr_15m). Use ONLY the facts; the dates are hidden on purpose, do not try to recall prices from memory. "
    "confidence is 0 to 1."
)
SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "regime": {"type": "STRING", "enum": list(REGIMES)},
        "next_hour": {"type": "STRING", "enum": ["UP", "DOWN", "SIDEWAYS"]},
        "confidence": {"type": "NUMBER"},
        "range_high": {"type": "NUMBER"},
        "range_low": {"type": "NUMBER"},
        "reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["regime", "next_hour", "confidence", "reasons"],
    "propertyOrdering": ["regime", "next_hour", "confidence", "range_high", "range_low", "reasons"],
}


# ---------------------------------------------------------------- facts (no dates)
def _r(x: float) -> float:
    return round(float(x), 1)


def build_facts(i: int, bars: list[Bar], days: list[Bar], vwap: dict[datetime, float]) -> dict[str, Any]:
    b = bars[i]
    d0 = b.start.date()
    session_days = sorted({x.start.date() for x in bars[max(0, i - BARS_SENT):i + 1]})
    label = {d: f"D{session_days.index(d) - len(session_days) + 1}" if d != d0 else "D0" for d in session_days}
    prev_days = [x for x in days if x.start.date() < d0][-DAYS_SENT:]
    today = [x for x in bars[:i + 1] if x.start.date() == d0]
    a = atr(bars[:i + 1], 14)
    o = today[0].o
    pc = prev_days[-1].c if prev_days else None
    vw = vwap.get(b.start)
    opening = [x for x in today if x.start < today[0].start + timedelta(minutes=30)]
    return {
        "now": f"D0 ({b.start:%A}) {b.end:%H:%M} IST, the 15m bar {b.start:%H:%M}-{b.end:%H:%M} just closed",
        "last_close": _r(b.c), "atr_15m": _r(a),
        "session": {"open": _r(o), "gap_vs_previous_close": _r(o - pc) if pc else None,
                    "gap_in_atr": round((o - pc) / a, 2) if pc and a else None,
                    "high": _r(max(x.h for x in today)), "low": _r(min(x.l for x in today)),
                    "session_vwap": _r(vw) if vw else None,
                    "close_vs_vwap_in_atr": round((b.c - vw) / a, 2) if vw and a else None,
                    "first_30min_high": _r(max(x.h for x in opening)), "first_30min_low": _r(min(x.l for x in opening))},
        "previous_day": ({"high": _r(prev_days[-1].h), "low": _r(prev_days[-1].l), "close": _r(prev_days[-1].c)}
                         if prev_days else None),
        "daily_closes_oldest_first": [{"d": f"D-{len(prev_days) - k}", "c": _r(x.c)} for k, x in enumerate(prev_days)],
        "bars_15m_oldest_first": [{"t": f"{label[x.start.date()]} {x.start:%H:%M}", "o": _r(x.o), "h": _r(x.h),
                                   "l": _r(x.l), "c": _r(x.c)} for x in bars[max(0, i - BARS_SENT + 1):i + 1]],
    }


def session_vwap(rows: list[dict[str, Any]], bars: list[Bar]) -> dict[datetime, float]:
    """VWAP of the session up to each 15m bar's end, from the 5m rows (typical price x volume)."""
    out: dict[datetime, float] = {}
    pv = vv = 0.0
    day = None
    j = 0
    rows = sorted(rows, key=lambda r: r["timestamp"])
    for b in bars:
        while j < len(rows) and rows[j]["timestamp"] < b.end:
            r = rows[j]
            if r["timestamp"].date() != day:
                day, pv, vv = r["timestamp"].date(), 0.0, 0.0
            tp = (float(r["high"]) + float(r["low"]) + float(r["close"])) / 3
            v = float(r.get("volume") or 0)
            pv, vv = pv + tp * v, vv + v
            j += 1
        if day == b.start.date() and vv > 0:
            out[b.start] = pv / vv
    return out


# ---------------------------------------------------------------- Gemini calls (cached, parallel)
class Client:
    """Vertex client on the gcloud user token (Cloud Shell's default credentials are unreliable); refreshed every 40 min."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = 0.0
        self._c: Any = None

    def get(self) -> Any:
        with self._lock:
            if self._c is None or time.time() - self._at > 2400:
                from google import genai
                from google.genai import types
                from google.oauth2.credentials import Credentials

                tok = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True,
                                     check=True).stdout.strip()
                self._c = genai.Client(vertexai=True, project="mcx01-514711", location="global",
                                       credentials=Credentials(tok), http_options=types.HttpOptions(timeout=90000))
                self._at = time.time()
            return self._c


def ask(client: Client, facts: dict[str, Any]) -> dict[str, Any]:
    from google.genai import types

    cfg = types.GenerateContentConfig(system_instruction=SYSTEM, temperature=0.0, response_mime_type="application/json",
                                      response_schema=SCHEMA, thinking_config=types.ThinkingConfig(thinking_level="low"))
    prompt = "Facts (JSON):\n" + json.dumps(facts, separators=(",", ":")) + "\n\nWhat is the market doing right now?"
    last = None
    for wait in (0, 5, 15, 40):
        time.sleep(wait)
        try:
            resp = client.get().models.generate_content(model=MODEL, contents=prompt, config=cfg)
            d = json.loads(resp.text)
            if d.get("regime") not in REGIMES:
                raise ValueError(f"bad regime {d.get('regime')!r}")
            um = getattr(resp, "usage_metadata", None)
            d["tokens"] = [getattr(um, k, None) for k in ("prompt_token_count", "candidates_token_count",
                                                          "thoughts_token_count")] if um else None
            return d
        except Exception as exc:  # noqa: BLE001 - retried, then recorded as an error
            last = f"{type(exc).__name__}: {str(exc)[:200]}"
    return {"regime": "UNCLEAR", "error": last}


def load_cache(path: str = CACHE) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if os.path.exists(path):
        for line in open(path):
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not e.get("error"):
                out[e["bar_start"]] = e
    return out


def ask_all(bars: list[Bar], days: list[Bar], vwap: dict[datetime, float], sessions: set[date], workers: int) -> None:
    cache = load_cache()
    todo = [i for i, b in enumerate(bars) if b.start.date() in sessions and b.start.isoformat() not in cache
            and (9 * 60 + 30) <= b.end.hour * 60 + b.end.minute <= 23 * 60 and i >= BARS_SENT]
    print(f"Gemini calls to make: {len(todo)} (cached {len(cache)})", flush=True)
    client, lock, done, t0 = Client(), threading.Lock(), 0, time.time()

    def one(i: int) -> dict[str, Any]:
        f = build_facts(i, bars, days, vwap)
        return {"bar_start": bars[i].start.isoformat(), "close": bars[i].c, **ask(client, f)}

    with ThreadPoolExecutor(max_workers=workers) as ex, open(CACHE, "a") as fh:
        for fut in as_completed([ex.submit(one, i) for i in todo]):
            e = fut.result()
            with lock:
                fh.write(json.dumps(e) + "\n")
                fh.flush()
                done += 1
                if done % 50 == 0 or done == len(todo):
                    print(f"  {done}/{len(todo)} answered ({time.time() - t0:.0f}s)", flush=True)


# ---------------------------------------------------------------- backtest with Gemini plugged in
def _regime(cache: dict[str, dict[str, Any]], bars: list[Bar]) -> str:
    return str((cache.get(bars[-1].start.isoformat()) or {}).get("regime") or "UNCLEAR") if bars else "UNCLEAR"


def _agrees(reg: str, side: str | None) -> bool:
    return (side == "LONG" and reg == "TREND_UP") or (side == "SHORT" and reg == "TREND_DOWN")


def hybrid_on_bar(orig: Callable[..., Any], cache: dict[str, dict[str, Any]], *, filt: bool, unlock: bool) -> Callable[..., Any]:
    def on_bar(**kw):
        dec = orig(**kw)
        reg = _regime(cache, kw["bars"])
        if dec.action == "ENTER" and filt and not _agrees(reg, dec.side):
            return decision.Decision("NONE", dec.side, f"Gemini filter: regime {reg}", context=dec.context)
        if unlock and dec.action == "NONE" and kw["position"] is None and "daily disagrees" in str(
                dec.context.get("momentum_reason") or ""):
            d2 = orig(**{**kw, "cfg": replace(kw["cfg"], daily_bias=False)})
            if d2.action == "ENTER" and _agrees(reg, d2.side):
                return replace(d2, reason="Gemini unlock: " + d2.reason)
        return dec
    return on_bar


def gemini_evaluate(orig: Callable[..., Any], cache: dict[str, dict[str, Any]], keep_daily: bool) -> Callable[..., Any]:
    def evaluate(bars, days, cfg):
        base = orig(bars, days, replace(cfg, daily_bias=False))
        if len(bars) < cfg.breakout_n + 1:
            return base
        reg = _regime(cache, bars)
        st = {"TREND_UP": "UP", "TREND_DOWN": "DOWN"}.get(reg, "NONE")
        prev = bars[-cfg.breakout_n - 1:-1]
        hi, lo = max(b.h for b in prev), min(b.l for b in prev)
        c = bars[-1].c
        brk = (st == "UP" and c > hi) or (st == "DOWN" and c < lo)
        db = momentum_mod.daily_bias(days, replace(cfg, daily_bias=True)) if keep_daily else "OFF"
        why = f"Gemini regime {reg} -> {st}; 8-bar range {lo:.0f}-{hi:.0f}{' broken' if brk else ''}; daily {db}"
        if keep_daily and st != "NONE" and db not in (st,):
            return momentum_mod.Momentum("NONE", brk, base.strength, why + " (daily disagrees)", base.ma_fast, base.ma_slow, db)
        return momentum_mod.Momentum(st, brk, base.strength, why, base.ma_fast, base.ma_slow, db)
    return evaluate


VARIANTS: dict[str, dict[str, Any]] = {
    "H1 Gemini filter on CMV": {"filt": True},
    "H2 Gemini unlocks daily-blocked CMV": {"unlock": True},
    "H1+H2": {"filt": True, "unlock": True},
    "H3 Gemini trend + CMV trading": {"gem": True},
    "H3 + daily filter": {"gem": True, "keep_daily": True},
}


def run_variant(v: dict[str, Any], cache, m1, m2, start: date, end: date) -> dict[str, Any]:
    orig_eval, orig_bar = momentum_mod.evaluate, decision.on_bar
    try:
        if v.get("gem"):
            decision.momentum_mod.evaluate = gemini_evaluate(orig_eval, cache, bool(v.get("keep_daily")))
        if v.get("filt") or v.get("unlock"):
            decision.on_bar = hybrid_on_bar(orig_bar, cache, filt=bool(v.get("filt")), unlock=bool(v.get("unlock")))
        return bt.run(LIVE_CMV, m1, m2, m2, NOV_EXP, DEC_EXP, start, end) if start <= end else {"trades": 0, "net_inr": 0}
    finally:
        decision.momentum_mod.evaluate = orig_eval
        decision.on_bar = orig_bar


def test(m1, m2, cache, start: date, end: date, sessions: list[date]) -> dict[str, Any]:
    mid = sessions[len(sessions) // 2]
    slim = lambda r: {k: v for k, v in r.items() if k != "trade_list"}  # noqa: E731
    regs: dict[str, int] = {}
    for e in cache.values():
        if start.isoformat() <= e["bar_start"][:10] <= end.isoformat():
            regs[e["regime"]] = regs.get(e["regime"], 0) + 1
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sessions), "halves_split": str(mid),
                           "gemini_regimes": regs, "variants": {}}

    def line(n: str, r: dict[str, Any], h: list[dict[str, Any]]) -> str:
        return (f"  {n:38s} trades {r.get('trades', 0):3d} win {r.get('win_pct', 0):3d}% PF {str(r.get('profit_factor')):5s} "
                f"net Rs {r.get('net_inr', 0):+8,.0f} maxDD {r.get('max_drawdown_inr', 0):+7,.0f} | halves "
                f"{h[0].get('net_inr', 0):+,.0f} / {h[1].get('net_inr', 0):+,.0f}")
    print(f"\nperiod {start}..{end}: {len(sessions)} sessions, halves split {mid}; Gemini regimes {regs}")
    base = run_variant({}, cache, m1, m2, start, end)
    bh = [run_variant({}, cache, m1, m2, start, mid - timedelta(days=1)), run_variant({}, cache, m1, m2, mid, end)]
    print(line("CMV alone (live settings)", base, bh))
    out["variants"]["CMV alone"] = {"full": slim(base), "halves": [slim(x) for x in bh], "trades": base.get("trade_list")}
    for name, v in VARIANTS.items():
        r = run_variant(v, cache, m1, m2, start, end)
        h = [run_variant(v, cache, m1, m2, start, mid - timedelta(days=1)), run_variant(v, cache, m1, m2, mid, end)]
        verdict = bt.verdict(base, r, list(zip(bh, h)))
        print(line(name, r, h) + f"\n  {'':38s} -> {verdict}")
        out["variants"][name] = {"full": slim(r), "halves": [slim(x) for x in h], "verdict": verdict,
                                 "trades": r.get("trade_list")}
    return out


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history and Vertex
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--start", default="2026-10-19", help="first session with both M1 and M2 stored")
    ap.add_argument("--end", default=None)
    ap.add_argument("--ask", action="store_true", help="ask Gemini for every bar not in the cache")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", default="research/results/gemini_hybrid.json")
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    rows = stitched_rows(nov, dec)
    start = date.fromisoformat(a.start)
    end = date.fromisoformat(a.end) if a.end else max(r["timestamp"].date() for r in rows)
    sessions = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    if a.ask:
        bars = resample(rows, 15)
        roll = roll_date(NOV_EXP, LIVE_CMV.roll_trading_days)
        days = [x for x in daily(nov) if x.start.date() < roll] + [x for x in daily(dec) if x.start.date() >= roll]
        ask_all(bars, days, session_vwap(rows, bars), set(sessions), a.workers)
    if a.test:
        m1, m2 = bt.Series(nov, 15), bt.Series(dec, 15)
        res = test(m1, m2, load_cache(), start, end, sessions)
        with open(a.out, "w") as fh:
            json.dump(res, fh, indent=1, default=str)
        print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
