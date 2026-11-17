"""Partial booking for the rejection and session-breakout rules (owner, 17 Nov 2026: "the target must be increased and
partial booking"). Each signal trades 2 lots: lot A exits at target A, lot B at target B (or holds to 23:15); with
be=yes lot B's stop moves to its entry once price reaches target A. Session targets are multiples of the India range
height measured from the broken level; rejection targets are multiples of the risk (entry to the day extreme).
Compared with 2 lots held to 23:15. Real MCX CRUDEOILM 5m, costs, slippage 1 pt. Research only."""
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
    out = {}
    runners = {
        "Session breakout": (lambda T, be: sr2.run(rows, "13:30", "18:30", "day", T, start, end, (1,), be),
                             (0.5, 1.0), (1.5, 2.0, 3.0, None)),
        "Rejection": (lambda T, be: rj.run(rows, 2.0, 0.3, T, start, end, be), (1.0, 1.5), (2.0, 3.0, 4.0, None)),
    }
    for rule, (fn, As, Bs) in runners.items():
        res = []
        hold = fn(None, None)
        for A, B, be in [(None, None, False)] + list(itertools.product(As, Bs, (False, True))):
            if A is None:
                tr = hold + hold
                name = "2 lots, hold both to 23:15"
            else:
                tr = fn(A, None) + fn(B, A if be else None)
                name = f"lot A at {A:g}x, lot B at {B if B else 'hold'}{'x' if B else ''}{', B stop->entry at A' if be else ''}"
            s = book(tr)
            h = [book([t for t in tr if t["closed"][:10] < mid])["net"], book([t for t in tr if t["closed"][:10] >= mid])["net"]]
            d17 = [t for t in tr if t["opened"].startswith("2026-11-17")]
            res.append((s["net"], name, s, h, d17))
        res.sort(key=lambda r: -r[0])
        unit = "range height from the level" if rule.startswith("Session") else "risk (R)"
        print(f"\n{rule}: 2 lots per signal, targets in {unit}. After costs, 72 sessions:")
        for net, name, s, h, d17 in res[:8] + [r for r in res if r[1].startswith("2 lots")]:
            g17 = sum(t["pts"] * 10 for t in d17)
            print(f"  {name:48s} net {net:+8,} maxDD {s['max_dd']:+7,} halves {h[0]:+7,}/{h[1]:+7,} months "
                  f"{' '.join(f'{v:+,}' for v in s['months'].values())} | 17 Nov gross Rs {g17:+,.0f}")
        out[rule] = [{"name": n, "net": v, "halves": h, "months": s["months"], "max_dd": s["max_dd"], "day": d}
                     for v, n, s, h, d in res]
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
