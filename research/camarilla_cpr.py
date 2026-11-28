"""CPR + Camarilla, levels set the day before (owner 28 Nov: "R3 is the wall of reversal"; if the level breaks there is
room, else it reverses). Research only; nothing live uses it.

Levels from the previous session's H / L / C: CPR (TC, PP, BC) and Camarilla R3 / R4 / S3 / S4
(R3 = C + 1.1 x range / 4, R4 = C + 1.1 x range / 2, mirror for S). Four setups on closed candles:
  R3 wall  -> SHORT: a candle touches R3 (high >= R3) without closing above R4, and a candle closes back below R3.
                     Stop 1 point above the high since the touch (at most R4 + 1). T1 CPR TC (else PP), T2 PP / BC / S3.
  S3 wall  -> LONG:  the mirror at S3 (stop below the low since the touch, at most S4 - 1). T1 CPR BC, T2 PP / TC / R3.
  R4 break -> LONG:  a close above R4. Stop 1 point under R3. T1 R4 + (R4 - R3), T2 R4 + 2 (R4 - R3).
  S4 break -> SHORT: a close below S4. Stop 1 point over S3. Mirror targets.
Half off at T1, the rest at T2, the stop, or 23:15. One trade at a time; each setup once a day; entries 09:15-22:30.
Points per lot after COST_PTS.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, time
from typing import Any, Sequence

from cmv.bars import Bar
from research.patterns_eval import full_days, load_dec, load_nov, resample_v
from rulebooks import patterns as pt

COST_PTS = 8.0
FIRST_ENTRY, LAST_ENTRY, FLAT_AT = time(9, 15), time(22, 30), time(23, 15)


def camarilla(h: float, l: float, c: float) -> dict[str, float]:
    r = h - l
    return {"R3": c + 1.1 * r / 4, "R4": c + 1.1 * r / 2, "S3": c - 1.1 * r / 4, "S4": c - 1.1 * r / 2}


def levels_for(prev: Sequence[Bar]) -> dict[str, float]:
    h, l, c = max(b.h for b in prev), min(b.l for b in prev), prev[-1].c
    cp = pt.cpr(h, l, c)
    return {**camarilla(h, l, c), "TC": cp["tc"], "PP": cp["pp"], "BC": cp["bc"], "PDH": h, "PDL": l, "PDC": c}


def run_day(day_bars: Sequence[Bar], L: dict[str, float]) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    used: set[str] = set()
    touch_hi = touch_lo = None  # the high since R3 was touched / the low since S3 was touched
    for n, b in enumerate(day_bars):
        tm = b.start.astimezone(pt.IST_TZ).time()
        last = n == len(day_bars) - 1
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
                elif tm >= FLAT_AT or last:
                    done = (b.c, "day end")
            if done:
                rest = (done[0] - pos["fill"]) * sg
                pts = 0.5 * (pos["t1"] - pos["fill"]) * sg + 0.5 * rest if pos["t1_hit"] else rest
                trades.append({**{k: v for k, v in pos.items() if k != "up"}, "out_t": b.start.isoformat(), "out_px": round(done[0], 1),
                               "exit": done[1], "pts": round(pts, 1)})
                pos = None
        # the walls: remember the extreme since the touch
        if b.h >= L["R3"]:
            touch_hi = max(touch_hi or b.h, b.h)
        if b.l <= L["S3"]:
            touch_lo = min(touch_lo or b.l, b.l)
        if pos or not (FIRST_ENTRY <= tm <= LAST_ENTRY):
            continue
        setup = None
        if "R4 break" not in used and b.c > L["R4"]:
            setup = ("R4 break", True, L["R3"] - 1, L["R4"] + (L["R4"] - L["R3"]), L["R4"] + 2 * (L["R4"] - L["R3"]))
        elif "S4 break" not in used and b.c < L["S4"]:
            setup = ("S4 break", False, L["S3"] + 1, L["S4"] - (L["S3"] - L["S4"]), L["S4"] - 2 * (L["S3"] - L["S4"]))
        elif "R3 wall" not in used and touch_hi is not None and b.c < L["R3"] and b.c <= L["R4"]:
            stop = min(touch_hi + 1, L["R4"] + 1)
            t1 = L["TC"] if L["TC"] < b.c - 10 else L["PP"]
            t2 = next((x for x in (L["PP"], L["BC"], L["S3"]) if x < t1 - 10), t1 - (b.c - t1))
            setup = ("R3 wall", False, stop, t1, t2)
        elif "S3 wall" not in used and touch_lo is not None and b.c > L["S3"] and b.c >= L["S4"]:
            stop = max(touch_lo - 1, L["S4"] - 1)
            t1 = L["BC"] if L["BC"] > b.c + 10 else L["PP"]
            t2 = next((x for x in (L["PP"], L["TC"], L["R3"]) if x > t1 + 10), t1 + (t1 - b.c))
            setup = ("S3 wall", True, stop, t1, t2)
        if setup:
            name, up, stop, t1, t2 = setup
            if ((stop < b.c) if up else (stop > b.c)) and ((t1 > b.c) if up else (t1 < b.c)):
                used.add(name)
                pos = {"up": up, "setup": name, "side": "LONG" if up else "SHORT", "in_t": b.start.isoformat(), "fill": b.c,
                       "stop": round(stop, 1), "t1": round(t1, 1), "t2": round(t2, 1), "t1_hit": False,
                       "vs_cpr": "above" if b.c > L["TC"] else ("below" if b.c < L["BC"] else "inside")}
            if name in ("R3 wall",):
                touch_hi = None
            if name in ("S3 wall",):
                touch_lo = None
    return trades


def run(nov: str, dec: str | None, tf: int, start: date, nov_end: date) -> list[dict[str, Any]]:
    segs = [load_nov(nov, date(2026, 6, 1), nov_end)]
    if dec:
        segs.append([r for r in load_dec(dec) if r["_t"].date() > nov_end])
    out: list[dict[str, Any]] = []
    for rows in segs:
        bars = resample_v(rows, tf)
        days = sorted(d for d in full_days(rows, 80) if d >= start)
        by = defaultdict(list)
        for b in bars:
            by[pt._day(b)].append(b)
        order = sorted(by)
        for d in days:
            k = order.index(d) if d in by else -1
            if k <= 0:
                continue
            L = levels_for(by[order[k - 1]])
            for t in run_day(by[d], L):
                out.append(dict(t, day=str(d), levels={x: round(v, 1) for x, v in L.items()}))
    return out


def summary(tr: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not tr:
        return {"n": 0}
    p = [t["pts"] - COST_PTS for t in tr]
    return {"n": len(p), "win": round(sum(1 for x in p if x > 0) / len(p) * 100), "net": round(sum(p)), "avg": round(sum(p) / len(p), 1)}


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--nov", required=True)
    ap.add_argument("--dec", default="")
    ap.add_argument("--nov-end", default="2026-11-19")
    ap.add_argument("--start", default="2026-07-15")
    ap.add_argument("--tf", type=int, default=15)
    ap.add_argument("--out", default="camarilla_cpr.json")
    a = ap.parse_args(argv)
    tr = run(a.nov, a.dec or None, a.tf, date.fromisoformat(a.start), date.fromisoformat(a.nov_end))
    rep = {"all": summary(tr), "long": summary([t for t in tr if t["side"] == "LONG"]), "short": summary([t for t in tr if t["side"] == "SHORT"]),
           "by_setup": {s: summary([t for t in tr if t["setup"] == s]) for s in ("R3 wall", "S3 wall", "R4 break", "S4 break")},
           "first_half": summary([t for t in tr if t["day"] < "2026-09-22"]), "second_half": summary([t for t in tr if t["day"] >= "2026-09-22"]),
           "by_month": {m: summary([t for t in tr if t["day"][:7] == m]) for m in sorted({t["day"][:7] for t in tr})}}
    json.dump({"summary": rep, "trades": tr}, open(a.out, "w"), indent=1)
    print(json.dumps(rep, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
