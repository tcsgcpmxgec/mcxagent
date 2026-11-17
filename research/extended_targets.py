"""Extended profit targets (owner, 17 Nov 2026: "the target ... must work like extended booking"). A target that is
reached does not close the trade: the next target (T1 -> T2 -> T3 ..., spaced `step` x unit) becomes active and the
stop moves up to the previous target (T0 = entry). Exit when price falls back to the last booked target, at the
initial stop, or at 23:15. Unit: the India range height for the session breakout, the risk R for the rejection rule.
2 lots per signal: 'partial' = lot A books at T1, lot B extends; 'both' = both lots extend. Research only."""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date

from research import cmv_backtest as bt
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.plan_backtest import book
from research.rule_variants import stitched_rows


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    R = {"Session breakout": (lambda T, lad: sr2.run(rows, "13:30", "18:30", "day", T, start, end, (1,), ladder=lad), "x range"),
         "Rejection": (lambda T, lad: rj.run(rows, 2.0, 0.3, T, start, end, ladder=lad), "x R")}
    out = {}
    for rule, (fn, u) in R.items():
        hold = fn(None, None)
        cfgs = [("2 lots, hold both to 23:15", hold + hold)]
        for step, mode in itertools.product((0.5, 0.75, 1.0, 1.5), ("partial", "both")):
            lb = fn(None, step)
            la = fn(step, None) if mode == "partial" else lb
            cfgs.append((f"{'A books T1, B extends' if mode == 'partial' else 'both lots extend'}, targets every {step:g}{u}", la + lb))
        res = []
        for nm, tr in cfgs:
            s = book(tr)
            h = [book([t for t in tr if t["closed"][:10] < mid])["net"], book([t for t in tr if t["closed"][:10] >= mid])["net"]]
            d17 = sorted([t for t in tr if t["opened"].startswith("2026-11-17")], key=lambda t: (t["opened"], t["closed"]))
            res.append((s["net"], nm, s, h, d17))
        res.sort(key=lambda r: -r[0])
        print(f"\n{rule} (2 lots per signal, after costs, 72 sessions):")
        for net, nm, s, h, d17 in res:
            print(f"  {nm:52s} net {net:+8,} DD {s['max_dd']:+7,} halves {h[0]:+7,}/{h[1]:+7,} months "
                  f"{' '.join(f'{v:+,}' for v in s['months'].values())} | 17Nov gross {sum(t['pts'] * 10 for t in d17):+,.0f}")
            for t in d17 if nm != res[0][1] and not nm.startswith(("A books T1, B extends, targets every 1x", "A books T1, B extends, targets every 1x R")) else d17:
                pass
        out[rule] = [{"name": n, "net": v, "halves": h, "months": s["months"], "max_dd": s["max_dd"], "day": d} for v, n, s, h, d in res]
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
