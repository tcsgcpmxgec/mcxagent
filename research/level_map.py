"""The owner's read mapped back over history (28 Nov). Not a rule set for live trading: a look at how entering only at
levels decided before the open, and only on confirmation there, would have done.

Before the open, from the previous DAY, WEEK and MONTH: CPR (TC / PP / BC), Camarilla (R3 / R4 / S3 / S4) and the
high / low. Levels within CLUSTER_PTS of each other form one zone; a zone is STRONG with 2+ levels or any weekly /
monthly level. Chop between zones is never an entry. On 15-minute candles:
  wall   a candle trades into a strong zone; within WINDOW candles a candle closes back out on the side it came from
         with a BOS / CHoCH that way, and the merged move since the last swing passes the candle + volume checks
         (rulebooks.patterns.confirm_entry) -> enter at that close, away from the zone.
  retest a candle closes through a strong zone; within WINDOW candles price returns into it, and a confirmed candle
         closes back out in the break's direction -> enter.
Stop 1 point beyond the extreme since the touch; skipped if more than MAX_STOP points away. T1 = the next strong zone
at least 30 points away, T2 the one after. Half off at T1; the rest at T2, the stop, a CHoCH against, or 23:15.
One trade at a time; entries 09:15-22:30. Points per lot after COST_PTS. Each trade is tagged WITH or AGAINST the
weekly + monthly direction (price at the open vs the weekly and monthly PP).
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, time
from typing import Any, Sequence

from cmv.bars import Bar
from research.patterns_eval import full_days, load_nov, resample_v
from rulebooks import patterns as pt

COST_PTS = 8.0
CLUSTER_PTS = 15.0
WINDOW = 8
MAX_STOP = 60.0
FIRST_ENTRY, LAST_ENTRY, FLAT_AT = time(9, 15), time(22, 30), time(23, 15)


def _hlc(bs: Sequence[Bar]) -> tuple[float, float, float]:
    return max(b.h for b in bs), min(b.l for b in bs), bs[-1].c


def _lv(tag: str, h: float, l: float, c: float, w: int) -> list[tuple[float, str, int]]:
    cp = pt.cpr(h, l, c)
    r = h - l
    out = [(cp["tc"], tag + " TC", w), (cp["pp"], tag + " PP", w), (cp["bc"], tag + " BC", w),
           (c + 1.1 * r / 4, tag + " R3", w), (c + 1.1 * r / 2, tag + " R4", w), (c - 1.1 * r / 4, tag + " S3", w), (c - 1.1 * r / 2, tag + " S4", w),
           (h, tag + " H", w), (l, tag + " L", w)]
    return out


def level_map(by_day: dict[date, list[Bar]], day: date) -> tuple[list[dict[str, Any]], dict[str, float]]:
    days = sorted(d for d in by_day if d < day)
    if not days:
        return [], {}
    lv = _lv("D", *_hlc(by_day[days[-1]]), 1)
    wk = lambda d: tuple(d.isocalendar()[:2])  # noqa: E731
    pw = [d for d in days if wk(d) < wk(day)]
    piv: dict[str, float] = {}
    if pw:
        w = [d for d in pw if wk(d) == wk(pw[-1])]
        bs = [b for d in w for b in by_day[d]]
        h, l, c = _hlc(bs)
        lv += _lv("W", h, l, c, 2)
        piv["W"] = (h + l + c) / 3
    pm = [d for d in days if (d.year, d.month) < (day.year, day.month)]
    if pm:
        m = [d for d in pm if (d.year, d.month) == (pm[-1].year, pm[-1].month)]
        if len(m) >= 10:  # a month only when most of it is in the candles
            bs = [b for d in m for b in by_day[d]]
            h, l, c = _hlc(bs)
            lv += _lv("M", h, l, c, 3)
            piv["M"] = (h + l + c) / 3
    lv.sort()
    zones: list[dict[str, Any]] = []
    for p, n, w in lv:
        z = zones[-1] if zones else None
        if z and p - z["lo"] <= CLUSTER_PTS:
            z["hi"] = p; z["names"].append(n); z["w"] = max(z["w"], w); z["n"] += 1
        else:
            zones.append({"lo": p, "hi": p, "names": [n], "w": w, "n": 1})
    for z in zones:
        z["mid"] = (z["lo"] + z["hi"]) / 2
        z["strong"] = z["n"] >= 2 or z["w"] >= 2
    return [z for z in zones if z["strong"]], piv


def run_day(hist: Sequence[Bar], day_bars: Sequence[Bar], zones: list[dict[str, Any]], piv: dict[str, float]) -> list[dict[str, Any]]:
    bars = list(hist) + list(day_bars)
    off = len(hist)
    sw = pt.fractal_swings(bars)
    sev = pt.structure_events(bars, sw)
    open_px = day_bars[0].o
    bias = [(1 if open_px > v else -1) for v in piv.values()]
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    watch: list[dict[str, Any]] = []  # zones touched / broken, waiting for confirmation
    for n, b in enumerate(day_bars):
        j = off + n
        tm = b.start.astimezone(pt.IST_TZ).time()
        evs = [e for e in sev if e["i"] == j]
        if pos:
            up, sg = pos["up"], (1 if pos["up"] else -1)
            done = None
            if (b.l <= pos["stop"]) if up else (b.h >= pos["stop"]):
                done = (pos["stop"], "stop")
            else:
                if not pos["t1_hit"] and ((b.h >= pos["t1"]) if up else (b.l <= pos["t1"])):
                    pos["t1_hit"] = True
                if (b.h >= pos["t2"]) if up else (b.l <= pos["t2"]):
                    done = (pos["t2"], "T2")
                elif any(e["kind"] == "CHoCH" and e["dir"] == ("DOWN" if up else "UP") for e in evs):
                    done = (b.c, "CHoCH against")
                elif tm >= FLAT_AT or n == len(day_bars) - 1:
                    done = (b.c, "day end")
            if done:
                rest = (done[0] - pos["fill"]) * sg
                pts = 0.5 * (pos["t1"] - pos["fill"]) * sg + 0.5 * rest if pos["t1_hit"] else rest
                trades.append({**{k: v for k, v in pos.items() if k != "up"}, "out_t": b.start.isoformat(), "out_px": round(done[0], 1),
                               "exit": done[1], "pts": round(pts, 1)})
                pos = None
        prev = bars[j - 1]
        for z in zones:  # new touches and breaks of strong zones
            if any(w["z"] is z and n - w["n"] <= WINDOW for w in watch):
                continue
            if prev.c < z["lo"] and b.h >= z["lo"]:
                kind = "retest" if b.c > z["hi"] else "wall"
                watch.append({"z": z, "n": n, "from": "below", "kind": kind, "ext": b.h if kind == "wall" else b.l})
            elif prev.c > z["hi"] and b.l <= z["hi"]:
                kind = "retest" if b.c < z["lo"] else "wall"
                watch.append({"z": z, "n": n, "from": "above", "kind": kind, "ext": b.l if kind == "wall" else b.h})
        watch = [w for w in watch if n - w["n"] <= WINDOW]
        for w in watch:  # keep the extreme since the touch
            if w["kind"] == "wall":
                w["ext"] = max(w["ext"], b.h) if w["from"] == "below" else min(w["ext"], b.l)
        if pos or not (FIRST_ENTRY <= tm <= LAST_ENTRY):
            continue
        for w in list(watch):
            z = w["z"]
            if w["kind"] == "wall":
                up = w["from"] == "above"          # rejected from above a zone below price -> long; from below -> short
                out_ok = (b.c > z["hi"]) if up else (b.c < z["lo"])
                ext = w["ext"]
            else:
                up = w["from"] == "below"          # broke up through it, came back, closes up again -> long
                if n == w["n"]:
                    continue
                back = (b.l <= z["hi"]) if up else (b.h >= z["lo"])
                out_ok = back and ((b.c > z["hi"]) if up else (b.c < z["lo"]))
                ext = b.l if up else b.h
            if not out_ok:
                continue
            ce = pt.confirm_entry(bars, j, up, z["hi"] if up else z["lo"], sev, None, [p for p in sw if p.i + pt.K <= j])
            if not ce["ok"]:
                continue
            stop = ext - 1 if up else ext + 1
            if abs(b.c - stop) > MAX_STOP or ((stop >= b.c) if up else (stop <= b.c)):
                continue
            ahead = [x["mid"] for x in zones if ((x["lo"] > b.c) if up else (x["hi"] < b.c))]
            t1, t2, _ = pt.t1_t2(b.c, up, ahead)
            aligned = all(x == (1 if up else -1) for x in bias) if bias else None
            pos = {"up": up, "side": "LONG" if up else "SHORT", "setup": w["kind"], "zone": "/".join(z["names"]), "zone_w": z["w"],
                   "in_t": b.start.isoformat(), "fill": b.c, "stop": round(stop, 1), "t1": round(t1, 1), "t2": round(t2, 1), "t1_hit": False,
                   "with_trend": aligned}
            watch.remove(w)
            break
    return trades


def run(path: str, start: date, end: date, tf: int = 15) -> list[dict[str, Any]]:
    rows = load_nov(path, date(2026, 5, 1), end)
    bars = resample_v(rows, tf)
    by = defaultdict(list)
    for b in bars:
        by[pt._day(b)].append(b)
    good = full_days(rows, 150)
    out: list[dict[str, Any]] = []
    order = sorted(by)
    for d in sorted(x for x in good if start <= x <= end):
        zones, piv = level_map({k: v for k, v in by.items() if k in good or k < d}, d)
        if not zones:
            continue
        k = order.index(d)
        hist = [b for x in order[max(0, k - 5):k] for b in by[x]]
        for t in run_day(hist, by[d], zones, piv):
            out.append(dict(t, day=str(d)))
    return out


def summary(tr: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not tr:
        return {"n": 0}
    p = [t["pts"] - COST_PTS for t in tr]
    return {"n": len(p), "win": round(sum(1 for x in p if x > 0) / len(p) * 100), "net": round(sum(p)), "avg": round(sum(p) / len(p), 1),
            "stops": round(sum(1 for t in tr if t["exit"] == "stop") / len(tr) * 100), "avg_stop": round(sum(abs(t["fill"] - t["stop"]) for t in tr) / len(tr))}


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--start", default="2026-07-15")
    ap.add_argument("--end", default="2026-11-19")
    ap.add_argument("--out", default="level_map.json")
    a = ap.parse_args(argv)
    tr = run(a.file, date.fromisoformat(a.start), date.fromisoformat(a.end))
    S = lambda f: summary([t for t in tr if f(t)])  # noqa: E731
    rep = {"all": summary(tr), "long": S(lambda t: t["side"] == "LONG"), "short": S(lambda t: t["side"] == "SHORT"),
           "wall": S(lambda t: t["setup"] == "wall"), "retest": S(lambda t: t["setup"] == "retest"),
           "with_trend": S(lambda t: t["with_trend"] is True), "against_trend": S(lambda t: t["with_trend"] is False),
           "long_with": S(lambda t: t["side"] == "LONG" and t["with_trend"]), "short_with": S(lambda t: t["side"] == "SHORT" and t["with_trend"]),
           "weekly_or_monthly_zone": S(lambda t: t["zone_w"] >= 2), "daily_zone": S(lambda t: t["zone_w"] == 1),
           "first_half": S(lambda t: t["day"] < "2026-09-22"), "second_half": S(lambda t: t["day"] >= "2026-09-22"),
           "by_month": {m: S(lambda t, m=m: t["day"][:7] == m) for m in sorted({t["day"][:7] for t in tr})}}
    json.dump({"summary": rep, "trades": tr}, open(a.out, "w"), indent=1)
    print(json.dumps(rep, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
