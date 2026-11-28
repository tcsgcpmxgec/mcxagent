"""Score rulebooks/patterns.py on stored history (research only, nothing live reads this).

Two questions, per candle size (5m, 15m, 1h built from 5m candles anchored at 09:00):
1. Patterns: of the patterns found, how many broke out, and after a breakout how many reached T1 / T2 or were
   invalidated first. A pattern counts from the candle its last swing is confirmed (2 candles after it); a breakout
   before that candle is not knowable live and is reported apart ("early").
2. Plans: the dashboard's LONG / SHORT plan tracking replayed day by day (closed candles, the plan of the candle
   before; levels frozen on the trigger; stop first when one candle touches both; open at the session end -> out at
   the last close). Points per trade for two exits: all out at T1, or all out at T2 (stop until then).
   Costs: COST_PTS per round trip subtracted in the "net" columns (unverified, CLAUDE.md says about 7-8 points).

Segments are scored apart so a contract roll never sits inside the candles: the Nov contract (stored parquet) up to
its last full day, then the Dec contract (Kite candles saved by the caller).

Usage: python3 research/patterns_eval.py --nov ~/hist_big/CRUDEOILM26NOVFUT.parquet --dec dec5.json --out report.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any

from cmv.bars import Bar, resample
from core.freshness import IST_TZ
from rulebooks import patterns as pt
from rulebooks.signals import atr_series

COST_PTS = 8.0
HORIZON = {5: 36, 15: 24, 60: 16}   # candles after a pattern is known in which T1 / invalidation must come (3 h, 6 h, 16 h)
WARMUP_SESSIONS = 12


def _bars5(rows: list[dict[str, Any]]) -> list[Bar]:
    return [Bar(r["_t"], float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), 5, float(r.get("volume") or 0)) for r in rows]


def resample_v(rows: list[dict[str, Any]], minutes: int) -> list[Bar]:
    """cmv.bars.resample plus each bucket's summed volume (the levels use it for VWAP and POC)."""
    from datetime import timedelta
    vol: dict[datetime, float] = defaultdict(float)
    for r in rows:
        t = r["_t"]
        anchor = t.replace(hour=9, minute=0, second=0, microsecond=0)
        k = int((t - anchor) // timedelta(minutes=minutes))
        if k >= 0:
            vol[anchor + timedelta(minutes=minutes * k)] += float(r.get("volume") or 0)
    return [Bar(b.start, b.o, b.h, b.l, b.c, b.minutes, vol.get(b.start, 0.0)) for b in resample(rows, minutes)]


def load_nov(path: str, start: date, end: date) -> list[dict[str, Any]]:
    import pandas as pd
    d = pd.read_parquet(path)
    out = []
    for r in d.to_dict("records"):
        t = pd.Timestamp(r["timestamp"]).to_pydatetime()
        t = (t if t.tzinfo else t.replace(tzinfo=IST_TZ)).astimezone(IST_TZ)
        if start <= t.date() <= end:
            out.append({"timestamp": t, "_t": t, "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"], "volume": r.get("volume") or 0})
    return out


def load_dec(path: str) -> list[dict[str, Any]]:
    rows = json.load(open(path))
    out = []
    for r in rows:
        t = datetime.fromisoformat(r["t"]).astimezone(IST_TZ)
        out.append({"timestamp": t, "_t": t, "open": r["o"], "high": r["h"], "low": r["l"], "close": r["c"], "volume": r.get("v") or 0})
    return out


def full_days(rows: list[dict[str, Any]], min_rows: int = 150) -> set[date]:
    c = Counter(r["_t"].date() for r in rows)
    return {d for d, n in c.items() if n >= min_rows}


# ------------------------------------------------------------ 1. patterns
def pattern_stats(bars: list[Bar], days: set[date], tf: int) -> list[dict[str, Any]]:
    """Every distinct pattern whose last swing falls on a scored day, followed HORIZON[tf] candles after it is known."""
    atrs, piv = atr_series(bars), pt.fractal_swings(bars)
    idx_of = {b.start: i for i, b in enumerate(bars)}
    seen: dict[tuple, dict[str, Any]] = {}
    for e in range(pt.LOOKBACK // 2, len(bars), 20):
        for p in pt.detect_patterns(bars, atrs, e, [x for x in piv if x.i + pt.K <= e]):
            last_i = p["_last_i"]
            if pt._day(bars[last_i]) not in days:
                continue
            key = (p["pattern_name"], tuple(v["t"] for v in p["vertices"]))
            if key in seen:
                continue
            h = last_i + pt.K + HORIZON[tf]  # follow it a fixed number of candles after it is known, then score
            again = [q for q in pt.detect_patterns(bars, atrs, e, [x for x in piv if x.i + pt.K <= e], horizon=h)
                     if q["pattern_name"] == p["pattern_name"] and tuple(v["t"] for v in q["vertices"]) == key[1]]
            seen[key] = again[0] if again else p
    out = []
    for (name, _), p in seen.items():
        known = p["_last_i"] + pt.K
        bi = idx_of.get(datetime.fromisoformat(p["breakout_t"])) if p["breakout_t"] else None
        if bi is not None and bi < known:
            res = "early"
        elif bi is None:
            res = "invalidated before breakout" if p["status"] == "INVALIDATED" else "never broke out"
        elif p["status"] == "TARGET_REACHED":
            res = "T2" if p["t2_hit"] else "T1"
        elif p["status"] == "INVALIDATED":
            res = "failed after breakout"
        else:
            res = "open"
        pts = None
        if res in ("T1", "T2", "failed after breakout", "open"):
            # a trade on the pattern: in at the breakout close, out at T1, at the invalidation price, or at the
            # close of the last candle followed (fills at the level: slightly kind to a failed breakout)
            sgn = 1 if p["bias"] == "BULLISH" else -1
            e0 = bars[bi].c
            if res in ("T1", "T2"):
                pts = (p["measured_target_1"] - e0) * sgn
            elif res == "failed after breakout":
                pts = (p["invalidation_price"] - e0) * sgn
            else:
                pts = (bars[min(len(bars) - 1, p["_last_i"] + pt.K + HORIZON[tf])].c - e0) * sgn
        out.append({"name": name, "bias": p["bias"], "result": res, "confidence": p["confidence"],
                    "day": str(pt._day(bars[p["_last_i"]])), "breakout_t": p["breakout_t"], "pts": pts})
    # the same shape found on overlapping swing windows (triangles, wedges): one per name and breakout candle
    uniq: dict[tuple, dict[str, Any]] = {}
    for o in out:
        k = (o["name"], o["breakout_t"]) if o["breakout_t"] else (o["name"], id(o))
        if k not in uniq or o["confidence"] > uniq[k]["confidence"]:
            uniq[k] = o
    return list(uniq.values())


# ------------------------------------------------------------ 2. plans
SWEEPS: list[dict[str, Any]] = []   # filled by plan_trades (one replay per day gives both)
NOTCONF: list[dict[str, Any]] = []  # triggers the candle / volume / structure checks turned down


def plan_trades(bars: list[Bar], days: list[date], basis: str = "PRIOR_DAY") -> list[dict[str, Any]]:
    starts = {}
    for i, b in enumerate(bars):
        starts.setdefault(pt._day(b), i)
    order = sorted(starts)
    trades: list[dict[str, Any]] = []
    for day in days:
        if day not in starts:
            continue
        k = order.index(day)
        lo = starts[order[max(0, k - WARMUP_SESSIONS)]]
        hi = starts[order[k + 1]] if k + 1 < len(order) else len(bars)
        sub = bars[lo:hi]
        r = pt.replay(sub, day, basis)
        for x in r.get("sweeps") or []:
            SWEEPS.append(dict(x, day=str(day)))
        open_by_side: dict[str, dict[str, Any]] = {}
        NOTCONF.extend(e for e in r["track"]["events"] if e["event"] == "NOT_CONFIRMED")
        for e in r["track"]["events"]:
            s = e["side"]
            if e["event"].endswith("_ACTIVE"):
                # filled at the trigger candle's close (the plan triggers on a close past its level)
                open_by_side[s] = {"day": str(day), "side": s, "entry": e["price"], "level": e["entry"], "t": e["t"], "events": []}
                continue
            if s not in open_by_side:
                continue
            open_by_side[s]["events"].append(e)
            if e["event"] in ("STOPPED_OUT", "T2_HIT"):
                trades.append(open_by_side.pop(s))
        last = sub[-1].c
        for s, t in open_by_side.items():
            t["events"].append({"event": "SESSION_END", "price": last})
            trades.append(t)
        # attach the frozen levels from the end state or from the events
    return trades


def score_trades(trades: list[dict[str, Any]], bars_by_day: dict[str, list[Bar]] | None = None) -> dict[str, Any]:
    """Points per trade, all out at T1 vs all out at T2. Needs each trade's levels: taken from the events."""
    out = {"n": len(trades), "by_outcome": Counter(), "t1_exit": [], "t2_exit": []}
    for t in trades:
        ev = [e["event"] for e in t["events"]]
        sgn = 1 if t["side"] == "LONG" else -1
        stop = next((e["price"] for e in t["events"] if e["event"] == "STOPPED_OUT"), None)
        t1 = next((e["price"] for e in t["events"] if e["event"] == "T1_HIT"), None)
        t2 = next((e["price"] for e in t["events"] if e["event"] == "T2_HIT"), None)
        end = next((e["price"] for e in t["events"] if e["event"] == "SESSION_END"), None)
        if "T2_HIT" in ev:
            oc = "T1 and T2"
        elif "T1_HIT" in ev and "STOPPED_OUT" in ev:
            oc = "T1, then stopped"
        elif "T1_HIT" in ev:
            oc = "T1, open at close"
        elif "STOPPED_OUT" in ev:
            oc = "stopped before T1"
        else:
            oc = "open at close, no T1"
        out["by_outcome"][oc] += 1
        e0 = t["entry"]
        # all out at T1: T1 if touched first, else stop, else the session close
        p1 = (t1 - e0) * sgn if t1 is not None else ((stop - e0) * sgn if stop is not None else (end - e0) * sgn)
        p2 = (t2 - e0) * sgn if t2 is not None else ((stop - e0) * sgn if stop is not None else (end - e0) * sgn)
        out["t1_exit"].append(round(p1, 1))
        out["t2_exit"].append(round(p2, 1))
    for k in ("t1_exit", "t2_exit"):
        v = out[k]
        out[k + "_sum"] = round(sum(v), 1)
        out[k + "_net"] = round(sum(v) - COST_PTS * len(v), 1)
        out[k + "_win"] = round(sum(1 for x in v if x > 0) / len(v) * 100, 1) if v else None
        del out[k]
    out["by_outcome"] = dict(out["by_outcome"])
    return out


def score_sweeps(sw: list[dict[str, Any]]) -> dict[str, Any]:
    """Sweep reversal trades: all out at T1 (pts_t1) and held for T2 with the stop (pts_t2), after COST_PTS each."""
    def agg(xs: list[dict[str, Any]]) -> dict[str, Any]:
        xs = [x for x in xs if x.get("traded") and x.get("pts_t1") is not None]
        if not xs:
            return {"n": 0}
        a, b = [x["pts_t1"] for x in xs], [x["pts_t2"] for x in xs]
        return {"n": len(xs), "win_t1": round(sum(1 for v in a if v > 0) / len(a) * 100, 1),
                "net_t1": round(sum(a) - COST_PTS * len(a), 1), "net_t2": round(sum(b) - COST_PTS * len(b), 1),
                "by_status": dict(Counter(x["status"] for x in xs))}
    cut = "2026-09-29"
    return {"found": len(sw), "all": agg(sw), "bull_traps_short": agg([x for x in sw if x["side"] == "SHORT"]),
            "bear_traps_long": agg([x for x in sw if x["side"] == "LONG"]),
            "signs_3": agg([x for x in sw if x["n_signs"] == 3]), "signs_4": agg([x for x in sw if x["n_signs"] == 4]),
            "flagged_not_entered": len([x for x in sw if not x.get("traded")]),
            "signs_5": agg([x for x in sw if x["n_signs"] == 5]),
            "htf_level": agg([x for x in sw if "into a prior-day / week / pivot zone" in x["signs"]]),
            "first_half": agg([x for x in sw if x["day"] < cut]), "second_half": agg([x for x in sw if x["day"] >= cut]),
            "by_level": {g: agg([x for x in sw if x["level_name"].split()[0] == g]) for g in sorted({x["level_name"].split()[0] for x in sw})}}


def run(nov: str, dec: str, start: date) -> dict[str, Any]:
    segs = []
    nov_rows = load_nov(nov, date(2026, 7, 1), date(2026, 11, 17))
    nov_days = sorted(d for d in full_days(nov_rows) if d >= start)
    segs.append(("Nov contract", nov_rows, nov_days))
    dec_rows = load_dec(dec)
    dec_days = sorted(d for d in full_days(dec_rows, 80) if d >= date(2026, 11, 18))
    segs.append(("Dec contract", dec_rows, dec_days))
    report: dict[str, Any] = {"segments": [], "by_tf": {}}
    for name, rows, days in segs:
        report["segments"].append({"name": name, "days": len(days), "from": str(days[0]), "to": str(days[-1])})
    for tf in (5, 15, 60):
        pats, trades = [], []
        SWEEPS.clear(); NOTCONF.clear()
        for name, rows, days in segs:
            bars = _bars5(rows) if tf == 5 else resample_v(rows, tf)
            pats += pattern_stats(bars, set(days), tf)
            for t in plan_trades(bars, days):
                t["segment"] = name
                trades.append(t)
        by = defaultdict(Counter)
        pts = defaultdict(list)
        for p in pats:
            by[p["name"]][p["result"]] += 1
            if p["pts"] is not None:
                pts[p["name"]].append(p["pts"])
        long_t = [t for t in trades if t["side"] == "LONG"]
        short_t = [t for t in trades if t["side"] == "SHORT"]
        report["by_tf"][tf] = {"patterns": {k: dict(v) for k, v in sorted(by.items())},
                               "pattern_trades": {k: {"n": len(v), "gross": round(sum(v), 1), "net": round(sum(v) - COST_PTS * len(v), 1),
                                                      "win": round(sum(1 for x in v if x > 0) / len(v) * 100, 1)} for k, v in sorted(pts.items())},
                               "pattern_list": pats,
                               "plans": {"all": score_trades(trades), "long": score_trades(long_t), "short": score_trades(short_t)},
                               "plans_by_day": dict(Counter(t["day"] for t in trades)),
                               "sweeps": score_sweeps(list(SWEEPS)),
                               "not_confirmed": {"n": len(NOTCONF), "failed": dict(Counter(k for e in NOTCONF for k in ("candle", "volume", "structure") if not e["checks"][k]))}}
        print(f"tf {tf}: {len(pats)} patterns, {len(trades)} plan trades", flush=True)
    return report


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--nov", required=True)
    ap.add_argument("--dec", required=True)
    ap.add_argument("--start", default="2026-08-03")
    ap.add_argument("--out", default="patterns_eval.json")
    a = ap.parse_args(argv)
    rep = run(a.nov, a.dec, date.fromisoformat(a.start))
    json.dump(rep, open(a.out, "w"), indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
