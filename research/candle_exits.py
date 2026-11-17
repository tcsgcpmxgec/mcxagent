"""Candle-signal exits (owner, 17 Nov 2026: use the chart's candle-by-candle signals to exit). Research only.
Each trade from the rejection rule (hold) and the session breakout (extended 1x) keeps its own stop/targets; a candle
signal against the position closes it earlier, at that candle's close (1 pt slippage). Signals (long; mirror short):
  c2h   : 15m close below the low of the previous 8 candles (2 hours)
  c1h   : close below the low of the previous 4 candles (1 hour)
  big   : a candle against the trade with a body >= 0.8 ATR
  wick  : a new day high with an upper wick >= W of the candle, then within 4 candles a close below that candle's low
  lowc  : close below the previous candle's low after a new day high in the last 2 candles
Armed: always, or only once the trade has run k ATR in its favour (best price since entry)."""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, datetime

from cmv.bars import resample
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.plan_backtest import book
from research.rule_variants import stitched_rows
from research.structure_rule import MULT, SLIP, atr_series


def apply(trades, bars, AT, sig, k, W=0.5):
    by = {}
    for b in bars:
        by.setdefault(b.start.date(), []).append(b)
    out = []
    for t in trades:
        o = datetime.strptime(t["opened"], "%Y-%m-%d %H:%M"); c = datetime.strptime(t["closed"], "%Y-%m-%d %H:%M")
        day = by[o.date()]; sg = 1 if t["side"] == "LONG" else -1
        best = t["entry"]; dext = None; arm = None; new_ext_at = -9; done = None
        for i, b in enumerate(day):
            st, en = b.start.replace(tzinfo=None), b.end.replace(tzinfo=None)
            ext = b.h if sg > 0 else b.l
            isnew = dext is None or sg * (ext - dext) > 0
            dext = ext if dext is None else (max(dext, ext) if sg > 0 else min(dext, ext))
            if isnew:
                new_ext_at = i
            if st < o:
                continue
            if en >= c:
                break
            best = max(best, b.h) if sg > 0 else min(best, b.l)
            a = AT[id(b)]
            rg = b.h - b.l
            if isnew and rg > 0 and ((b.h - max(b.o, b.c)) if sg > 0 else (min(b.o, b.c) - b.l)) >= W * rg:
                arm = (i, b.l if sg > 0 else b.h)
            if sg * (best - t["entry"]) < k * a:
                continue
            prev = day[max(0, i - 8):i]; prev4 = day[max(0, i - 4):i]
            fire = {
                "c2h": bool(prev) and (b.c < min(x.l for x in prev) if sg > 0 else b.c > max(x.h for x in prev)),
                "c1h": bool(prev4) and (b.c < min(x.l for x in prev4) if sg > 0 else b.c > max(x.h for x in prev4)),
                "big": -sg * (b.c - b.o) >= 0.8 * a,
                "wick": arm is not None and 0 < i - arm[0] <= 4 and sg * (b.c - arm[1]) < 0,
                "lowc": i > 0 and i - new_ext_at <= 2 and i != new_ext_at and (b.c < day[i - 1].l if sg > 0 else b.c > day[i - 1].h),
            }
            if any(fire[s] for s in sig.split("+")):
                done = (b.c - sg * SLIP, en, sig); break
        if done:
            px, en, why = done
            pts = sg * (px - t["entry"])
            t = dict(t, closed=f"{en:%Y-%m-%d %H:%M}", exit=round(px, 1), pts=round(pts, 1), why="candle " + why,
                     net_inr=round(pts * MULT - round_trip_cost_inr(side=t["side"], entry=t["entry"], exit=px, multiplier=MULT, lots=1)))
        out.append(t)
    return out


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    bars = resample(rows, 15)
    AT = {id(b): v for b, v in zip(bars, atr_series(bars))}
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    R = {"REJECTION": rj.run(rows, 2.0, 0.3, None, start, end),
         "SESSION": sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0)}
    out = {}
    for rule, base in R.items():
        print(f"\n{rule} (1 lot, after costs, 72 sessions)")
        res = []
        for sig, k in [("none", 0)] + list(itertools.product(("c2h", "c1h", "big", "wick", "lowc", "big+c2h", "wick+big", "wick+c2h"), (0, 2, 3, 4, 5, 6))):
            tr = base if sig == "none" else apply([dict(t) for t in base], bars, AT, sig, k)
            s = book(tr)
            h = [sum(t["net_inr"] for t in tr if t["closed"][:10] < mid), sum(t["net_inr"] for t in tr if t["closed"][:10] >= mid)]
            pts = sum(t["pts"] for t in tr)
            d17 = [f"{t['entry']:.0f}->{t['exit']:.0f} {t['closed'][11:]} {t['pts']:+.0f}" for t in tr if t["opened"].startswith("2026-11-17")]
            res.append((s["net"], f"{sig} after {k} ATR" if sig != "none" else "hold (now)", s, h, pts, d17))
        base_net = res[0][0]
        res.sort(key=lambda r: -r[0])
        for net, nm, s, h, pts, d17 in res[:12] + [r for r in res if r[1] == "hold (now)"]:
            print(f"  {nm:22s} pts {pts:+6.0f} net {net:+8,} ({net - base_net:+7,}) DD {s['max_dd']:+7,} halves {h[0]:+7,.0f}/{h[1]:+7,.0f} "
                  f"win {s['win_pct']:2d}% | 17 Nov {'; '.join(d17)}")
        out[rule] = [{"name": nm, "net": net, "pts": pts, "dd": s["max_dd"], "halves": h, "months": s["months"], "d17": d17}
                     for net, nm, s, h, pts, d17 in res]
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
