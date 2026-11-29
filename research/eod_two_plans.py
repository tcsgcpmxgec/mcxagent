"""Owner's way (29 Nov): after the close write two plans for the next day, a long and a short; the market confirms one.
Research backtest only; nothing live uses it.

Each evening, from the closed day only:
  levels    Day and Week CPR (TC / PP / BC), Camarilla (R3 R4 S3 S4) and high / low (research.level_map._lv)
  zones     memory zones of the last 10 sessions (research.memory_zones.zones_from)
  short     trigger = the nearest level at least GAP points below the close
  long      trigger = the nearest level at least GAP points above the close
Next day, 15-minute candles, entries 09:00-22:30:
  break     a candle closes past the trigger (below for the short, above for the long)
  retest    within RETEST candles a candle comes back to within TOUCH points of the trigger and closes back on the
            break side, its body pointing the trade's way (rejection candle)
  confirm   the latest 15m BOS / CHoCH points the trade's way, and the estimated CVD (1-minute candles, close place in
            range x volume) over the retest candle points the trade's way
  enter     at that retest close; stop STOP_BUF points past the extreme since the break; skipped if more than MAX_RISK
  exit      T1 = the next level / zone edge at least 30 points away, T2 the one after. Half off at T1 (stop to entry),
            the rest at T2, the stop, a CHoCH against, or 23:15.
Both plans can fill on the same day (each at most once); one trade open at a time. Points per lot after COST_PTS.

Usage: python3 -m research.eod_two_plans --m5 dec5.parquet --m1 dec1.parquet --start 2026-07-27 --end 2026-11-27
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, time
import json
from typing import Any, Sequence

from research import level_map as lm
from research import memory_zones as mz
from research.patterns_eval import full_days, load_nov, resample_v
from rulebooks import patterns as pt
from rulebooks.patterns import IST_TZ

COST_PTS = 8.0
GAP = 10.0        # a trigger at least this far from the close (closer = price is already on it)
TOUCH = 5.0
RETEST = 8
STOP_BUF = 5.0
MAX_RISK = 60.0
MIN_T1 = 30.0
LAST_ENTRY, FLAT_AT = time(22, 30), time(23, 15)
USE_STRUCT, USE_CVD, USE_RETEST = True, True, True   # research switches: which confirmations an entry needs
PLANS: list = []  # each day's plan, filled by run()
FVG = None  # owner 29 Nov: fair value gap check. None = off; 'with' = the break candle (or the one before) leaves a 3-candle FVG
            # the trade's way; 'retest' = wait for price to come back into that FVG and a candle to close back out the trade's way
FAV = None   # owner 29 Nov 'in the fav only': None = both plans; 'eod' = only the side of the last 1h BOS / CHoCH at the close before;
             # 'live' = only the side of the last 1h BOS / CHoCH whose candle has closed by this 15m close


def _t(b) -> time:
    return b.start.astimezone(IST_TZ).time()


def plans_for(prev: Sequence, week: Sequence, hist: Sequence) -> dict[str, Any]:
    h, l, c = lm._hlc(prev)
    lv = lm._lv("Day", h, l, c, 1) + (lm._lv("Week", *lm._hlc(week), 2) if week else [])
    zones = mz.zones_from(hist)
    trig = sorted({round(p, 1): n for p, n, _ in lv}.items())
    tgt = sorted({p for p, _ in trig} | {z["lo"] for z in zones} | {z["hi"] for z in zones})
    below = [x for x in trig if x[0] <= c - GAP]
    above = [x for x in trig if x[0] >= c + GAP]
    return {"close": c, "short": below[-1] if below else None, "long": above[0] if above else None, "targets": tgt}


def t1_t2(entry: float, up: bool, tgt: Sequence[float]) -> tuple[float, float]:
    far = [x for x in tgt if (x - entry if up else entry - x) >= MIN_T1]
    far = sorted(far) if up else sorted(far, reverse=True)
    t1 = far[0] if far else entry + (MIN_T1 if up else -MIN_T1)
    t2 = far[1] if len(far) > 1 else t1 + (MIN_T1 if up else -MIN_T1)
    return t1, t2


def fvg_at(bars: Sequence, k: int, up: bool) -> tuple[float, float] | None:
    """3-candle fair value gap ending at candle k: (low, high) of the gap left between candle k-2 and candle k."""
    if k < 2:
        return None
    a, c = bars[k - 2], bars[k]
    if up and c.l > a.h:
        return (a.h, c.l)
    if not up and c.h < a.l:
        return (c.h, a.l)
    return None


def run_day(bars: Sequence, j0: int, j1: int, plan: dict[str, Any], sev: Sequence[dict], cvd: dict, fav: Any = None) -> list[dict[str, Any]]:
    """bars[j0..j1] = the day's 15m candles (indices into the full series, so swings / structure see the history)."""
    out: list[dict[str, Any]] = []
    state = {s: {"broke": None, "done": plan[s] is None} for s in ("long", "short")}
    pos = None
    ev_by_i = defaultdict(list)
    for e in sev:
        ev_by_i[e["i"]].append(e)
    last_ev = None
    for e in sev:
        if e["i"] < j0:
            last_ev = e
    for j in range(j0, j1 + 1):
        b = bars[j]
        for e in ev_by_i.get(j, []):
            last_ev = e
        if pos:  # manage the open trade on this candle
            up = pos["up"]
            hit_stop = b.l <= pos["stop"] if up else b.h >= pos["stop"]
            if hit_stop:
                pos["legs"].append((pos["stop"], pos["size"])); pos["exit"] = "stop" if not pos["t1_hit"] else "breakeven"; pos["size"] = 0
            else:
                if not pos["t1_hit"] and (b.h >= pos["t1"] if up else b.l <= pos["t1"]):
                    pos["legs"].append((pos["t1"], 0.5)); pos["size"] = 0.5; pos["t1_hit"] = True; pos["stop"] = pos["entry"]
                if pos["t1_hit"] and (b.h >= pos["t2"] if up else b.l <= pos["t2"]):
                    pos["legs"].append((pos["t2"], pos["size"])); pos["size"] = 0; pos["exit"] = "T2"
                elif any(e["kind"] == "CHoCH" and e["dir"] == ("DOWN" if up else "UP") for e in ev_by_i.get(j, [])):
                    pos["legs"].append((b.c, pos["size"])); pos["size"] = 0; pos["exit"] = "CHoCH against"
                elif _t(b) >= FLAT_AT or j == j1:
                    pos["legs"].append((b.c, pos["size"])); pos["size"] = 0; pos["exit"] = "time"
            if pos["size"] == 0:
                s = 1 if up else -1
                pts = sum(s * (px - pos["entry"]) * w for px, w in pos["legs"]) - COST_PTS
                out.append({k: pos[k] for k in ("day", "side", "level", "level_name", "entry_t", "entry", "stop0", "stop", "t1", "t2", "t1_hit", "exit")}
                           | {"exit_t": pt._iso(b), "pts": round(pts, 1)})
                pos = None
            continue
        if _t(b) > LAST_ENTRY:
            continue
        for side in ("short", "long"):
            st = state[side]
            if st["done"] or pos:
                continue
            up = side == "long"
            lvl, name = plan[side]
            if fav is not None:
                f = fav(b) if callable(fav) else fav
                if f != ("UP" if up else "DOWN"):
                    continue
            if FVG == "retest":
                if st["broke"] is None:
                    if (b.c > lvl) if up else (b.c < lvl):
                        st["broke"] = {"j": j, "ext": b.l if up else b.h, "gap": fvg_at(bars, j, up), "gj": j}
                    continue
                br = st["broke"]
                br["ext"] = min(br["ext"], b.l) if up else max(br["ext"], b.h)
                if (b.c < lvl) if up else (b.c > lvl):
                    st["broke"] = None
                    continue
                if br["gap"] is None:
                    if j - br["j"] <= 1:
                        br["gap"], br["gj"] = fvg_at(bars, j, up), j
                    if br["gap"] is None and j - br["j"] >= 1:
                        st["broke"] = None  # the break left no gap: not this setup
                    continue
                if j == br["gj"]:
                    continue
                if j - br["gj"] > RETEST:
                    st["broke"] = None
                    continue
                lo, hi = br["gap"]
                into = (b.l <= hi) if up else (b.h >= lo)
                out_ok = (b.c > hi and b.c > b.o) if up else (b.c < lo and b.c < b.o)
                if (b.c < lo) if up else (b.c > hi):
                    st["broke"] = None  # closed through the gap: it did not hold
                    continue
                if not (into and out_ok):
                    continue
                stop = (min(br["ext"], b.l) - STOP_BUF) if up else (max(br["ext"], b.h) + STOP_BUF)
                st["done"] = True
                if abs(b.c - stop) > MAX_RISK:
                    out.append({"day": str(pt._day(b)), "side": side.upper(), "level": lvl, "level_name": name, "skipped": "risk", "risk": round(abs(b.c - stop), 1)})
                    continue
                t1, t2 = t1_t2(b.c, up, plan["targets"])
                pos = {"day": str(pt._day(b)), "side": side.upper(), "level": lvl, "level_name": name, "entry_t": pt._iso(b), "entry": b.c,
                       "stop": stop, "stop0": stop, "t1": t1, "t2": t2, "t1_hit": False, "up": up, "size": 1.0, "legs": [], "exit": None}
                continue
            if st["broke"] is None:
                if (b.c > lvl) if up else (b.c < lvl):
                    st["broke"] = {"j": j, "ext": b.l if up else b.h}
                    if not USE_RETEST:
                        st["broke"]["j"] = j - 1  # the break candle itself is the entry candle
                    else:
                        continue
                else:
                    continue
            st["broke"]["ext"] = min(st["broke"]["ext"], b.l) if up else max(st["broke"]["ext"], b.h)
            if j - st["broke"]["j"] > RETEST:
                st["broke"] = None  # no retest in time: wait for a fresh break
                if (b.c > lvl) if up else (b.c < lvl):
                    st["broke"] = {"j": j, "ext": b.l if up else b.h}
                continue
            if (b.c < lvl) if up else (b.c > lvl):  # closed back through: the break failed
                st["broke"] = None
                continue
            touched = ((b.l <= lvl + TOUCH) if up else (b.h >= lvl - TOUCH)) or not USE_RETEST
            body_ok = (b.c > b.o) if up else (b.c < b.o)
            struct_ok = (last_ev is not None and last_ev["dir"] == ("UP" if up else "DOWN")) or not USE_STRUCT
            cvd_ok = ((cvd.get(b.start, 0) > 0) if up else (cvd.get(b.start, 0) < 0)) or not USE_CVD
            if not (touched and body_ok):
                continue
            if FVG == "with" and not (fvg_at(bars, j, up) or fvg_at(bars, j - 1, up)):
                st.setdefault("rejected", []).append({"t": pt._iso(b), "fvg": False})
                continue
            if not (struct_ok and cvd_ok):
                st.setdefault("rejected", []).append({"t": pt._iso(b), "structure": struct_ok, "cvd": cvd_ok})
                continue
            stop = (min(st["broke"]["ext"], b.l) - STOP_BUF) if up else (max(st["broke"]["ext"], b.h) + STOP_BUF)
            st["done"] = True
            if abs(b.c - stop) > MAX_RISK:
                out.append({"day": str(pt._day(b)), "side": side.upper(), "level": lvl, "level_name": name, "skipped": "risk", "risk": round(abs(b.c - stop), 1)})
                continue
            t1, t2 = t1_t2(b.c, up, plan["targets"])
            pos = {"day": str(pt._day(b)), "side": side.upper(), "level": lvl, "level_name": name, "entry_t": pt._iso(b), "entry": b.c,
                   "stop": stop, "stop0": stop, "t1": t1, "t2": t2, "t1_hit": False, "up": up, "size": 1.0, "legs": [], "exit": None}
    for side in ("long", "short"):
        if plan[side] and not any(t.get("side") == side.upper() for t in out):
            out.append({"day": str(pt._day(bars[j0])), "side": side.upper(), "level": plan[side][0], "level_name": plan[side][1],
                        "skipped": "no confirmation" if state[side]["broke"] or state[side].get("rejected") else "level not broken",
                        "rejected": state[side].get("rejected", [])[:3]})
    return out


def cvd_15m(m1_rows: list[dict[str, Any]], bars15: Sequence) -> dict:
    starts = {b.start for b in bars15}
    out: dict = defaultdict(float)
    for b in resample_v(m1_rows, 1):
        k = b.start.replace(minute=b.start.minute - b.start.minute % 15)
        if k in starts:
            out[k] += b.v * (2 * pt.buy_share(b) - 1)
    return out


def summary(tr: Sequence[dict[str, Any]]) -> dict[str, Any]:
    t = [x for x in tr if "pts" in x]
    if not t:
        return {"n": 0}
    return {"n": len(t), "net": round(sum(x["pts"] for x in t), 1), "win": round(100 * sum(x["pts"] > 0 for x in t) / len(t)),
            "avg": round(sum(x["pts"] for x in t) / len(t), 1), "t1_hit": sum(x["t1_hit"] for x in t)}


def run(m5: str, m1: str, start: date, end: date) -> dict[str, Any]:
    rows = load_nov(m5, date(2026, 5, 1), end)
    bars = resample_v(rows, 15)
    piv = pt.fractal_swings(bars)
    sev = pt.structure_events(bars, piv)
    import pandas as pd
    d1 = pd.read_parquet(m1)
    r1 = []
    for r in d1.to_dict("records"):
        t = pd.Timestamp(r["timestamp"]).to_pydatetime().astimezone(IST_TZ)
        r1.append({"timestamp": t, "_t": t, "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"], "volume": r["volume"] or 0})
    cvd = cvd_15m(r1, bars)
    from datetime import timedelta
    h1 = resample_v(rows, 60)
    sev60 = pt.structure_events(h1, pt.fractal_swings(h1))
    known = sorted((h1[e["i"]].start + timedelta(minutes=60), e["dir"]) for e in sev60)  # when each 1h event is known

    def dir_at(t):
        d = None
        for k, v in known:
            if k <= t:
                d = v
            else:
                break
        return d
    idx = defaultdict(list)
    for i, b in enumerate(bars):
        idx[pt._day(b)].append(i)
    good = full_days(rows, 150)
    days = sorted(idx)
    tr: list[dict[str, Any]] = []
    for k, day in enumerate(days):
        if not (start <= day <= end) or day not in good or k == 0:
            continue
        prev_day = days[k - 1]
        prev = [bars[i] for i in idx[prev_day]]
        wk = lambda d: tuple(d.isocalendar()[:2])  # noqa: E731
        pw = [d for d in days[:k] if wk(d) < wk(day)]
        week = [bars[i] for d in pw if wk(d) == wk(pw[-1]) for i in idx[d]] if pw else []
        hist = [bars[i] for d in days[max(0, k - mz.LOOKBACK):k] for i in idx[d]]
        plan = plans_for(prev, week, hist)
        sev_upto = [e for e in sev if e["i"] <= idx[day][-1]]
        fav = None
        if FAV == "eod":
            fav = dir_at(prev[-1].start + timedelta(minutes=15))
            fav = fav or "NONE"
        elif FAV == "live":
            fav = lambda b: dir_at(b.start + timedelta(minutes=15))  # noqa: E731
        day_tr = run_day(bars, idx[day][0], idx[day][-1], plan, sev_upto, cvd, fav)
        for t in day_tr:
            t["plan_close"] = plan["close"]
            t["fav"] = fav if isinstance(fav, str) else None
        PLANS.append({"day": str(day), "fav": fav if isinstance(fav, str) else None, "close": plan["close"], "short": plan["short"], "long": plan["long"]})
        tr += day_tr
    T = [x for x in tr if "pts" in x]
    S = lambda f: summary([x for x in T if f(x)])  # noqa: E731
    mid = sorted({x["day"] for x in tr})
    cut = mid[len(mid) // 2] if mid else ""
    return {"summary": {"all": summary(T), "long": S(lambda x: x["side"] == "LONG"), "short": S(lambda x: x["side"] == "SHORT"),
                        "first_half": S(lambda x: x["day"] < cut), "second_half": S(lambda x: x["day"] >= cut), "cut": cut,
                        "by_month": {m: S(lambda x, m=m: x["day"][:7] == m) for m in sorted({x["day"][:7] for x in T})},
                        "last_2_weeks": S(lambda x: x["day"] >= "2026-11-16"),
                        "plans": len({x["day"] for x in tr}), "skips": {k: sum(1 for x in tr if x.get("skipped") == k) for k in ("level not broken", "no confirmation", "risk")},
                        "exits": {e: sum(1 for x in T if x["exit"] == e) for e in ("stop", "breakeven", "T2", "CHoCH against", "time")}},
            "trades": tr}


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--m5", required=True)
    ap.add_argument("--m1", required=True)
    ap.add_argument("--start", default="2026-07-27")
    ap.add_argument("--end", default="2026-11-27")
    ap.add_argument("--out", default="eod_two_plans.json")
    a = ap.parse_args(argv)
    r = run(a.m5, a.m1, date.fromisoformat(a.start), date.fromisoformat(a.end))
    json.dump(r, open(a.out, "w"), indent=1, default=str)
    print(json.dumps(r["summary"], indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
