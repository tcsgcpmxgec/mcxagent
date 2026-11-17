"""All books together (owner, 17 Nov 2026): CMV candidate (Rs 40k book) + rejection rule + prior-day level breakout +
range breakout (each 1 lot, own book). Real MCX CRUDEOILM 5m, costs, slippage 1 and 2 pts. Research only."""
from __future__ import annotations

import argparse
import json
from datetime import date

from research import cmv_backtest as bt
from research import exit_variants as ev
from research import levels_rule as lr
from research import range_breakout as rb
from research import rejection_rule as rj
from research import structure_rule as sr
from research.plan_backtest import CAND, book
from research.rule_variants import stitched_rows


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, 15), bt.Series(dec, 15)
    rows = stitched_rows(nov, dec)
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    sessions = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(sessions[len(sessions) // 2])
    out = {}
    for slip in (1.0, 2.0):
        bt.SLIP = sr.SLIP = rj.SLIP = rb.SLIP = lr.SLIP = slip
        B = {"live": ev.run({}, {}, m1, m2, start, end)["trade_list"],
             "cand": ev.run(CAND, {}, m1, m2, start, end)["trade_list"],
             "rej": rj.run(rows, 2.0, 0.3, None, start, end),
             "lvl": lr.run(rows, ("break",), ("pd",), "level", 1.0, None, start, end),
             "rb": rb.run(rows, 20, 4.0, "mid", 2.0, start, end)}
        combos = {"LIVE CMV (now)": ["live"], "CMV candidate": ["cand"], "Rejection": ["rej"], "Prior-day levels": ["lvl"],
                  "Range breakout": ["rb"], "PLAN: cand + rej": ["cand", "rej"], "cand + rej + levels": ["cand", "rej", "lvl"],
                  "ALL FOUR: cand + rej + levels + rb": ["cand", "rej", "lvl", "rb"]}
        print(f"\n=== slippage {slip:g} pt a side; {len(sessions)} sessions; halves split {mid} ===")
        print(f"  {'':36s} {'trades':>6s} {'net':>9s} {'maxDD':>8s} {'half1':>8s} {'half2':>8s} {'green':>6s} {'worst day':>9s}  Aug / Sep / Oct / Nov   17 Nov")
        for name, ks in combos.items():
            tr = [t for k in ks for t in B[k]]
            s = book(tr)
            h1 = book([t for t in tr if t["closed"][:10] < mid])["net"]
            h2 = book([t for t in tr if t["closed"][:10] >= mid])["net"]
            print(f"  {name:36s} {s['trades']:6d} {s['net']:+9,} {s['max_dd']:+8,} {h1:+8,} {h2:+8,} {s['green_days']:>6s} {s['worst_day']:+9,}  "
                  f"{' / '.join(f'{v:+,}' for v in s['months'].values())}   {s['days'].get('2026-11-17', 0):+,.0f}")
            out[f"slip{slip:g}/{name}"] = {k: v for k, v in s.items() if k != "days"} | {"halves": [h1, h2]}
        if slip == 1.0:
            out["trades_17nov"] = {k: [t for t in v if t["opened"].startswith("2026-11-17")] for k, v in B.items()}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
