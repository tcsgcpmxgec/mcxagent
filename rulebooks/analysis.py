"""Analysis chart data (owner 29 Nov): everything read at the close to plan the next session. Display only.

From closed 15-minute candles up to and including `day` (and 5-minute ones for the delta):
  zig zag (alternating 2-candle fractal swings), BOS / CHoCH, patterns active at the close (15m and 1h), 3-candle fair
  value gaps still open near price, the day's volume profile (POC / VAH / VAL), estimated delta and day CVD (volume
  split by where each 5-minute close sits in its range; not real buy / sell trades), and the next session's plan
  (rulebooks/day_plan.build_plan: Day and Week CPR + Camarilla, memory zones, short and long triggers with T1 / T2).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Sequence

from cmv.bars import Bar
from core.freshness import IST_TZ
from rulebooks import day_plan as dp
from rulebooks import patterns as pt
from rulebooks.signals import atr_series



def _iso(b: Bar) -> str:
    return b.start.astimezone(IST_TZ).isoformat()


FLAT_ATR = 0.5   # a line that moves less than half an ATR over the move counts as flat; two lines whose drift differs by less are parallel


def channel(bars: Sequence[Bar], piv: Sequence[pt.Pivot], sev: Sequence[dict[str, Any]], atrs: Sequence[float]) -> dict[str, Any] | None:
    """The move since the last CHoCH read as one channel (owner 29 Nov; display only, not tested): from the swing the
    CHoCH started from to the last candle. With 2+ swing highs and 2+ swing lows: a line through the last two highs and one
    through the last two lows -> parallel channel (drawn TradingView style: the base line through the move's side swings,
    a parallel through the opposite extreme), flat top / flat bottom (one line flat), or disjoint channel (not parallel).
    Fewer swings: a regression trend (least squares on the closes, a band of 2 standard deviations).
    A close outside the lines after the last swing used is the break (dir, t, price)."""
    ch = [e for e in sev if e["kind"] == "CHoCH"]
    n = len(bars)
    if not ch or n < 10:
        return None
    e = ch[-1]
    up = e["dir"] == "UP"
    src = [p for p in piv if p.kind == ("L" if up else "H") and p.i < e["i"]]
    i0 = src[-1].i if src else max(0, e["i"] - 8)
    seg = [p for p in piv if p.i >= i0 and p.i + pt.K <= n - 1]
    hs, ls = [p for p in seg if p.kind == "H"], [p for p in seg if p.kind == "L"]
    at = atrs[-1] or 1.0
    span = n - 1 - i0
    t = lambda i: _iso(bars[min(i, n - 1)])  # noqa: E731
    line = lambda a, b: (lambda i: a.price + (b.price - a.price) * (i - a.i) / (b.i - a.i))  # noqa: E731
    out: dict[str, Any] = {"dir": "UP" if up else "DOWN", "from_t": t(i0)}
    if len(hs) >= 2 and len(ls) >= 2:
        fh, fl = line(hs[-2], hs[-1]), line(ls[-2], ls[-1])
        dh, dl = fh(n - 1) - fh(i0), fl(n - 1) - fl(i0)
        flat_h, flat_l = abs(dh) < FLAT_ATR * at, abs(dl) < FLAT_ATR * at
        last_i = max(hs[-1].i, ls[-1].i)
        if abs(dh - dl) < FLAT_ATR * at:
            kind = "Parallel channel"
            base = fl if up else fh  # the side the move leans on
            slope = (base(n - 1) - base(i0)) / max(1, span)
            far = max(hs, key=lambda p: p.price) if up else min(ls, key=lambda p: p.price)
            par = lambda i: far.price + slope * (i - far.i)  # noqa: E731
            hi_f, lo_f = (par, base) if up else (base, par)
        elif flat_h != flat_l:
            kind = "Flat top" if flat_h else "Flat bottom"
            hi_f, lo_f = fh, fl
        else:
            kind = "Disjoint channel"
            hi_f, lo_f = fh, fl
        if kind == "Parallel channel":
            a_hi, a_lo = (far.i, (ls[-2] if up else hs[-2]).i) if up else ((hs[-2] if not up else ls[-2]).i, far.i)
        else:
            a_hi, a_lo = hs[-2].i, ls[-2].i
        a0 = max(a_hi, a_lo)
        if hi_f(n - 1) > lo_f(n - 1) and hi_f(a0) > lo_f(a0):  # each line from its own first swing; lines that cross are not a channel
            lines = [[[t(a_hi), round(hi_f(a_hi), 1)], [t(n - 1), round(hi_f(n - 1), 1)]], [[t(a_lo), round(lo_f(a_lo), 1)], [t(n - 1), round(lo_f(n - 1), 1)]]]
        else:
            hs = ls = []
    if not (len(hs) >= 2 and len(ls) >= 2):
        if span < 8:
            return None
        xs = list(range(i0, n)); ys = [bars[i].c for i in xs]; mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        vx = sum((x - mx) ** 2 for x in xs) or 1.0
        sl = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
        f = lambda i: my + sl * (i - mx)  # noqa: E731
        sd = (sum((y - f(x)) ** 2 for x, y in zip(xs, ys)) / len(xs)) ** 0.5
        kind, last_i = "Regression trend", i0
        hi_f, lo_f = (lambda i: f(i) + 2 * sd), (lambda i: f(i) - 2 * sd)
        lines = [[[t(i0), round(v(i0), 1)], [t(n - 1), round(v(n - 1), 1)]] for v in (hi_f, f, lo_f)]
    out.update(kind=kind, lines=lines, brk=None)
    for j in range(last_i + pt.K + 1, n):
        if bars[j].c > hi_f(j) or bars[j].c < lo_f(j):
            out["brk"] = {"dir": "UP" if bars[j].c > hi_f(j) else "DOWN", "t": t(j), "price": bars[j].c}
            break
    return out


def _tf(bars: Sequence[Bar], keep_days: Sequence[date], step_min: int, d5: Sequence[Bar]) -> dict[str, Any]:
    piv = pt.fractal_swings(bars)
    zz = pt.alternate(piv)
    sev = pt.structure_events(bars, piv)
    first = next((i for i, b in enumerate(bars) if dp._day(b) in set(keep_days)), 0)
    shown = bars[first:]
    atrs = atr_series(bars)
    found = pt.detect_patterns(bars, atrs, len(bars) - 1, [p for p in piv if p.i + pt.K <= len(bars) - 1])
    act, _ = pt.active_patterns(found, len(bars) - 1)
    pats = [pt._public(p) for p in act if p["_last_i"] >= first][:4]
    # the breakout candle checked like 28 Nov (patterns.confirm_entry: candle, volume + delta of the move, structure)
    at = {_iso(b): i for i, b in enumerate(bars)}
    for p in pats:
        j = at.get(p.get("breakout_t") or "")
        if j is None or p["status"] not in ("BREAKOUT_CONFIRMED", "TARGET_REACHED"):
            continue
        cf = pt.confirm_entry(bars, j, p["bias"] == "BULLISH", p.get("neckline_or_boundary"), sev, p["pattern_name"], piv)
        p["confirm"] = {k: cf[k] for k in ("candle", "volume", "structure", "ok", "buy_pct", "volume_x", "structure_event")}
    # fair value gaps of the shown candles, with the candle that filled them (None = still open)
    fvg = []
    for i in range(max(2, first), len(bars)):
        a, c = bars[i - 2], bars[i]
        for up, lo, hi in ((True, a.h, c.l), (False, c.h, a.l)):
            if hi - lo < 3:
                continue
            end = next((j for j in range(i + 1, len(bars)) if ((bars[j].l <= lo) if up else (bars[j].h >= hi))), None)
            fvg.append([_iso(bars[i - 1]), _iso(bars[end]) if end is not None else None, round(lo, 1), round(hi, 1), up])
    # estimated delta per candle from the 5-minute candles inside it, and the running day total
    starts = [b.start for b in shown]
    delta, buy, tot = defaultdict(float), defaultdict(float), defaultdict(float)
    k = 0
    for b in d5:
        while k + 1 < len(starts) and starts[k + 1] <= b.start:
            k += 1
        if not starts or b.start < starts[0] or b.start >= starts[k] + timedelta(minutes=step_min):
            continue
        sh = pt.buy_share(b)
        delta[starts[k]] += b.v * (2 * sh - 1)
        buy[starts[k]] += b.v * sh
        tot[starts[k]] += b.v
    cvd, acc, last = [], 0.0, None
    for b in shown:
        if dp._day(b) != last:
            acc, last = 0.0, dp._day(b)
        acc += delta.get(b.start, 0.0)
        cvd.append([_iso(b), round(acc), round(delta.get(b.start, 0.0)),
                    round(100 * buy[b.start] / tot[b.start]) if tot.get(b.start) else None])
    # each day's own CPR + Camarilla (from the previous session, and the previous week), drawn over that day only
    # (owner 29 Nov: see how the levels carried from one day to the next); same formulas as the plan (day_plan._levels)
    by_day: dict[date, list[Bar]] = defaultdict(list)
    for b in bars:
        by_day[dp._day(b)].append(b)
    ds = sorted(by_day)
    wk = lambda d: tuple(d.isocalendar()[:2])  # noqa: E731
    first_wk = wk(ds[0]) if ds else None
    hist = []
    for k in range(1, len(ds)):
        d, prev = ds[k], by_day[ds[k - 1]]
        pw = [x for x in ds[:k] if wk(x) < wk(d)]
        week = [b for x in pw if wk(x) == wk(pw[-1]) for b in by_day[x]] if pw and wk(pw[-1]) != first_wk else []  # the first week may be cut
        lv = dp._levels("Day", *dp._hlc(prev)) + (dp._levels("Week", *dp._hlc(week)) if week else [])
        hist.append({"day": str(d), "from": _iso(by_day[d][0]), "to": _iso(by_day[d][-1]), "levels": [[round(p, 1), n] for p, n in lv]})
    return {"hist": hist, "channel": channel(bars, piv, sev, atrs), "bars": [[_iso(b), b.o, b.h, b.l, b.c, round(b.v or 0)] for b in shown],
            "zz": [[_iso(bars[p.i]), p.price, p.kind] for p in zz if p.i >= first],
            "sev": [[e["t"], e["kind"], e["dir"], e["level"], e["from_t"]] for e in sev if e["i"] >= first],
            "patterns": pats, "fvg": fvg, "cvd": cvd}


def build(bars15: Sequence[Bar], bars5: Sequence[Bar], day: date, bars60: Sequence[Bar] | None = None) -> dict[str, Any]:
    """bars15 / bars5 / bars60: closed candles, oldest first, up to and including `day`. Every candle given is shown
    (owner 29 Nov: the whole history the chart has, not one week). bars60 = Kite's own hour candles (longer history);
    without them the hours are built from the 15-minute candles."""
    b15 = [b for b in bars15 if dp._day(b) <= day]
    days = sorted({dp._day(b) for b in b15})
    if not days or days[-1] != day:
        return {"day": str(day), "error": "no candles for this day yet"}
    b60 = [b for b in bars60 if dp._day(b) <= day] if bars60 else dp._hour_bars(b15)
    d5 = [b for b in bars5 if dp._day(b) <= day]
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:  # MCX trades Monday to Friday
        nxt += timedelta(days=1)
    plan = dp.build_plan(b15, nxt)  # every candle up to the close of `day` -> the next session's plan
    for side in ("short", "long"):
        if plan and plan.get(side):
            t1, t2 = dp.targets_from(plan[side]["level"], side == "long", plan["targets"])
            plan[side].update(t1=round(t1, 1), t2=round(t2, 1), t3=round(dp.t3_from(plan[side]["level"], side == "long", plan["targets"]), 1))
    today = [b for b in b15 if dp._day(b) == day]
    vp = pt.volume_profile(today, rows=30)
    hi, lo = max(b.h for b in today), min(b.l for b in today)
    rows, step = [0.0] * 30, (hi - lo) / 30 or 1.0
    for b in today:
        a, z = int((b.l - lo) // step), min(29, int((b.h - lo) // step))
        for q in range(max(0, a), z + 1):
            rows[q] += b.v / (z - a + 1)
    return {"day": str(day), "close": today[-1].c, "plan": plan, "market": dp.market_now(plan, b15, today[-1].c) if plan else "",
            "tf15": _tf(b15, days, 15, d5), "tf60": _tf(b60, sorted({dp._day(b) for b in b60}), 60, d5),
            "vp": {"lo": lo, "step": step, "rows": [round(x) for x in rows], "from": _iso(today[0]), "to": _iso(today[-1]),
                   **({k: round(v, 1) for k, v in vp.items()} if vp else {})}}
