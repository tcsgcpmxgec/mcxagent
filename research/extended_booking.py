"""Extended booking (owner, 17 Nov 2026): lot A books at the first target, lot B has no fixed target and trails the
best price at `trail` x ATR(entry) once price has reached the first target; closing frees the rule for its next
signal (e.g. 17 Nov's 20:15 short after the 8072 rejection). 2 lots per signal. Research only."""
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
    R = {"Session breakout": lambda T, be, tr, tf: sr2.run(rows, "13:30", "18:30", "day", T, start, end, (1,), be, tr, tf),
         "Rejection": lambda T, be, tr, tf: rj.run(rows, 2.0, 0.3, T, start, end, be, tr, tf)}
    out = {}
    for rule, fn in R.items():
        res = []
        hold = fn(None, None, None, 0.0)
        cfgs = [("2 lots, hold both to 23:15", hold + hold)]
        for A, trl, tf, be in itertools.product((None, 1.0), (1.0, 1.5, 2.0, 3.0), (0.0, 1.0), (False, True)):
            if A is None and be:
                continue
            la = fn(A, None, None, 0.0) if A else fn(None, None, trl, tf)
            lb = fn(None, 1.0 if be else None, trl, tf)
            nm = (f"A at 1x" if A else "A trails too") + f", B trails {trl:g} ATR from {'start' if tf == 0 else '1x'}" + (", B stop->entry at 1x" if be else "")
            cfgs.append((nm, la + lb))
        for nm, tr in cfgs:
            s = book(tr)
            h = [book([t for t in tr if t["closed"][:10] < mid])["net"], book([t for t in tr if t["closed"][:10] >= mid])["net"]]
            d17 = sorted([t for t in tr if t["opened"].startswith("2026-11-17")], key=lambda t: t["opened"])
            res.append((s["net"], nm, s, h, d17))
        res.sort(key=lambda r: -r[0])
        print(f"\n{rule} (2 lots per signal, after costs, 72 sessions):")
        for net, nm, s, h, d17 in res[:8] + [r for r in res if r[1].startswith("2 lots")]:
            print(f"  {nm:50s} net {net:+8,} DD {s['max_dd']:+7,} halves {h[0]:+7,}/{h[1]:+7,} months "
                  f"{' '.join(f'{v:+,}' for v in s['months'].values())} | 17Nov gross {sum(t['pts'] * 10 for t in d17):+,.0f}")
        out[rule] = [{"name": n, "net": v, "halves": h, "months": s["months"], "max_dd": s["max_dd"], "day": d}
                     for v, n, s, h, d in res]
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
