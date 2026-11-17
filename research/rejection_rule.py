"""Rejection reversal (owner's 17 Nov 2026 chart: 8072 high with an 18-pt upper wick after a 220-pt rise, then a lower
high and a close below the rejection candle -> fell to 7947). Research only.

On 15m candles, entries 11:00-22:30 IST, one per side per day:
SHORT: price has risen >= X ATR from today's low; a candle makes the new day high with an upper wick >= W x its range;
       within the next 4 candles a candle CLOSES below that rejection candle's low -> short at the close.
LONG : mirror (fall >= X ATR from today's high, new day low with a long lower wick, close above its high).
Stop: the day extreme -/+ 1 pt. Target: entry -/+ R x risk, or none (exit 23:15). 1 lot CRUDEOILM, costs, 1 pt slippage.
"""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, time

from cmv.bars import resample
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from research.structure_rule import MULT, SLIP, atr_series, summ


def run(rows, X: float, W: float, R: float | None, start: date, end: date, be: float | None = None,
        trail: float | None = None, trail_from: float = 0.0, ladder: float | None = None,
        rej_exit: float | None = None, reverse: bool = True):
    bars = resample(rows, 15)
    A = atr_series(bars)
    trades, pos, taken, armed = [], None, set(), {}
    dhi = dlo = None
    cur = None

    def close(px, t, why):
        nonlocal pos
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["entry"])
        inr = pts * MULT - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=MULT, lots=1)
        trades.append({"opened": f"{pos['t']:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": pos["side"],
                       "entry": pos["entry"], "exit": round(px, 1), "pts": round(pts, 1), "net_inr": round(inr), "why": why})
        pos = None

    for i, b in enumerate(bars):
        d, t = b.start.date(), b.end
        if d != cur:
            cur, dhi, dlo, armed = d, b.h, b.l, {}
        newhi, newlo = b.h > dhi, b.l < dlo
        dhi, dlo = max(dhi, b.h), min(dlo, b.l)
        if d < start or d > end:
            continue
        if pos:
            sg = 1 if pos["side"] == "LONG" else -1
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                close((min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])) - sg * SLIP, t, "stop")
            elif pos["tgt"] is not None and ((sg > 0 and b.h >= pos["tgt"]) or (sg < 0 and b.l <= pos["tgt"])):
                close(pos["tgt"] - sg * SLIP, t, "target")
            elif t.time() >= time(23, 15):
                close(b.c - sg * SLIP, t, "flatten")
            elif be and ((sg > 0 and b.h >= pos["be_px"]) or (sg < 0 and b.l <= pos["be_px"])):
                pos["stop"] = max(pos["stop"], pos["entry"]) if sg > 0 else min(pos["stop"], pos["entry"])
            if pos and ladder:  # extended target: each time T(n) = entry + n x ladder x risk is reached, the stop goes to T(n-1)
                pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                n = int(sg * (pos["best"] - pos["entry"]) // (ladder * pos["risk"]))
                if n >= 1:
                    lock = pos["entry"] + sg * (n - 1) * ladder * pos["risk"]
                    pos["stop"] = max(pos["stop"], lock) if sg > 0 else min(pos["stop"], lock)
                    pos["ladder_n"] = n
            if pos and trail:
                pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                if sg * (pos["best"] - pos["entry"]) >= trail_from * pos["risk"]:
                    ts = pos["best"] - sg * trail * pos["atr"]
                    pos["stop"] = max(pos["stop"], ts) if sg > 0 else min(pos["stop"], ts)
        a, rng = A[i], b.h - b.l
        if rng > 0 and newhi and (dhi - dlo) >= X * a and (b.h - max(b.o, b.c)) >= W * rng:
            armed["SHORT"] = (i, b.l)
        if rng > 0 and newlo and (dhi - dlo) >= X * a and (min(b.o, b.c) - b.l) >= W * rng:
            armed["LONG"] = (i, b.h)
        if rej_exit and rng > 0 and newhi and (b.h - max(b.o, b.c)) >= rej_exit * rng:
            armed["XLONG"] = (i, b.l)
        if rej_exit and rng > 0 and newlo and (min(b.o, b.c) - b.l) >= rej_exit * rng:
            armed["XSHORT"] = (i, b.h)
        if rej_exit and pos:
            sgp = 1 if pos["side"] == "LONG" else -1
            key = "XLONG" if sgp > 0 else "XSHORT"
            if key in armed and 0 < i - armed[key][0] <= 4 and ((sgp > 0 and b.c < armed[key][1]) or (sgp < 0 and b.c > armed[key][1])):
                close(b.c - sgp * SLIP, t, "opposite rejection")
                if not reverse:
                    taken.add((d, "SHORT" if sgp > 0 else "LONG"))
        if newhi:
            armed.pop("SHORT", None) if not (armed.get("SHORT") and armed["SHORT"][0] == i) else None
        if newlo:
            armed.pop("LONG", None) if not (armed.get("LONG") and armed["LONG"][0] == i) else None
        if pos or not (time(11, 0) <= t.time() <= time(22, 30)):
            continue
        for side in ("SHORT", "LONG"):
            if side in armed and (d, side) not in taken and 0 < i - armed[side][0] <= 4:
                lvl = armed[side][1]
                if (side == "SHORT" and b.c < lvl) or (side == "LONG" and b.c > lvl):
                    sg = 1 if side == "LONG" else -1
                    entry = b.c + sg * SLIP
                    stop = (dlo - 1) if sg > 0 else (dhi + 1)
                    risk = abs(entry - stop)
                    pos = {"side": side, "entry": entry, "stop": stop, "t": t, "tgt": entry + sg * R * risk if R else None,
                           "be_px": entry + sg * (be or 0) * risk, "best": entry, "risk": risk, "atr": A[i]}
                    taken.add((d, side))
                    break
    return trades


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    sessions = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(sessions[len(sessions) // 2])
    out = {}
    for X, W, R in itertools.product((2.0, 3.0, 4.0, 5.0), (0.3, 0.4, 0.5), (1.0, 1.5, 2.0, None)):
        tr = run(rows, X, W, R, start, end)
        s = summ(tr)
        h = [summ([x for x in tr if x["opened"][:10] < mid]), summ([x for x in tr if x["opened"][:10] >= mid])]
        mon = {}
        for x in tr:
            mon[x["opened"][:7]] = mon.get(x["opened"][:7], 0) + x["net_inr"]
        d17 = [x for x in tr if x["opened"].startswith("2026-11-17")]
        name = f"X{X:g} W{W:g} R{R if R else '-'}"
        out[name] = {"full": s, "halves": h, "months": mon, "day": d17}
        print(f"  {name:14s} tr {s.get('trades', 0):3d} win {s.get('win_pct', 0):3d}% PF {str(s.get('profit_factor')):5s} "
              f"net {s.get('net_inr', 0):+7,.0f} halves {h[0].get('net_inr', 0):+6,.0f}/{h[1].get('net_inr', 0):+6,.0f} "
              f"months {' '.join(f'{v:+,}' for k, v in sorted(mon.items()))} | 17Nov "
              + "; ".join(f"{x['opened'][11:]} {x['side'][0]} {x['entry']:.0f}->{x['exit']:.0f} {x['net_inr']:+}" for x in d17))
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
