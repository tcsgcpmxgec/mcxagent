"""Session range breakout (owner's 17 Nov 2026 chart reading: 09:00-14:15 range 7851-7920, close above at 14:30, ran to
8054). Research only.

On 15m candles, from 11:00 to 22:00 IST: the range = high/low of today's last K closed candles before this one. If the
range is narrow (height <= R x ATR14 of the 15m candles) and this candle CLOSES beyond it -> trade that way.
Stop: the far side of the range (stop=far) or its middle (stop=mid), -/+ 1 pt. Target: entry +/- T x range height,
or none (exit 23:15). Breakeven after 1 x range height in favour. At most one trade per side per day.
1 lot CRUDEOILM, fills at the close -/+ 1 pt, stop on candle extremes, costs from core.costs.
"""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, time

from cmv.bars import resample
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from research.structure_rule import MULT, SLIP, atr_series, summ
from core.costs import round_trip_cost_inr


def run(rows, K: int, R: float, stop_mode: str, T: float | None, start: date, end: date):
    bars = resample(rows, 15)
    A = atr_series(bars)
    trades, pos, taken = [], None, set()

    def close(px, t, why):
        nonlocal pos
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["entry"])
        inr = pts * MULT - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=MULT, lots=1)
        trades.append({"opened": f"{pos['t']:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": pos["side"],
                       "entry": pos["entry"], "exit": round(px, 1), "pts": round(pts, 1), "net_inr": round(inr),
                       "why": why, "range": pos["range"]})
        pos = None

    for i, b in enumerate(bars):
        d, t = b.start.date(), b.end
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
            elif sg * (b.h if sg > 0 else b.l) - sg * pos["entry"] >= pos["h"]:
                pos["stop"] = max(pos["stop"], pos["entry"]) if sg > 0 else min(pos["stop"], pos["entry"])
        if pos or not (time(11, 0) <= t.time() <= time(22, 0)):
            continue
        prev = [x for x in bars[max(0, i - K):i] if x.start.date() == d]
        if len(prev) < K:
            continue
        hi, lo = max(x.h for x in prev), min(x.l for x in prev)
        h = hi - lo
        if h <= 0 or h > R * A[i - 1]:
            continue
        for side, cond in (("LONG", b.c > hi), ("SHORT", b.c < lo)):
            if cond and (d, side) not in taken:
                sg = 1 if side == "LONG" else -1
                entry = b.c + sg * SLIP
                far = lo - 1 if sg > 0 else hi + 1
                stop = far if stop_mode == "far" else (hi + lo) / 2 - sg * 1
                pos = {"side": side, "entry": entry, "stop": stop, "t": t, "h": h,
                       "tgt": entry + sg * T * h if T else None, "range": f"{lo:.0f}-{hi:.0f}"}
                taken.add((d, side))
                break
    return trades


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start, end, day = date(2026, 8, 10), rows[-1]["timestamp"].date(), "2026-11-17"
    sessions = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(sessions[len(sessions) // 2])
    out = {}
    print("1 lot CRUDEOILM, costs + 1 pt slippage a side.")
    for K, R, sm, T in itertools.product((8, 12, 16, 20), (2.0, 3.0, 4.0), ("far", "mid"), (1.0, 1.5, 2.0, None)):
        tr = run(rows, K, R, sm, T, start, end)
        s = summ(tr)
        h1 = summ([x for x in tr if x["opened"][:10] < mid])
        h2 = summ([x for x in tr if x["opened"][:10] >= mid])
        d17 = [x for x in tr if x["opened"].startswith(day)]
        name = f"K{K} R{R:g} stop-{sm} T{T if T else '-'}"
        out[name] = {"full": s, "halves": [h1, h2], "day": d17}
        print(f"  {name:24s} tr {s.get('trades', 0):3d} win {s.get('win_pct', 0):3d}% PF {str(s.get('profit_factor')):5s} "
              f"net {s.get('net_inr', 0):+7,.0f} DD {s.get('max_drawdown_inr', 0):+7,.0f} halves {h1.get('net_inr', 0):+6,.0f}/"
              f"{h2.get('net_inr', 0):+6,.0f} | 17Nov " + "; ".join(f"{x['opened'][11:]} {x['side'][0]} {x['entry']:.0f}->{x['exit']:.0f} {x['net_inr']:+}" for x in d17))
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
