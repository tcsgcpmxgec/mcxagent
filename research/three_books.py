"""The three-rule set (owner, 17 Nov 2026): CMV candidate (Rs 40k book) + rejection rule (1 lot) + session breakout
(Europe breaks the India 09:00-13:30 range, stop at the day extreme, hold to 23:15; 1 lot). Each its own book.
Real MCX CRUDEOILM 5m, 10 Aug - 17 Nov. Prints the full-period result after costs (slippage 1 and 2 pts) and every
trade of one day with entry, stop, target and exit times. Research only."""
from __future__ import annotations

import argparse
import json
from datetime import date

from research import cmv_backtest as bt
from research import exit_variants as ev
from research import rejection_rule as rj
from research import session_ranges as sr2
from research import structure_rule as sr
from research.plan_backtest import CAND, book
from research.rule_variants import stitched_rows


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--day", default="2026-11-17")
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, 15), bt.Series(dec, 15)
    rows = stitched_rows(nov, dec)
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    out = {}
    for slip in (1.0, 2.0):
        bt.SLIP = sr.SLIP = rj.SLIP = sr2.SLIP = slip
        B = {"live": ev.run({}, {}, m1, m2, start, end)["trade_list"],
             "cand": ev.run(CAND, {}, m1, m2, start, end)["trade_list"],
             "rej": rj.run(rows, 2.0, 0.3, None, start, end),
             "sess": sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,))}
        print(f"\n=== slippage {slip:g} pt a side, {len(ss)} sessions, halves split {mid}, after costs ===")
        print(f"  {'':34s} {'trades':>6s} {'net':>9s} {'gross':>9s} {'maxDD':>8s} {'half1':>8s} {'half2':>8s} {'green':>6s} {'worst day':>9s}  Aug / Sep / Oct / Nov")
        for name, ks in {"LIVE CMV (now)": ["live"], "CMV candidate": ["cand"], "Rejection": ["rej"],
                         "Session breakout": ["sess"], "THREE RULES TOGETHER": ["cand", "rej", "sess"]}.items():
            tr = [t for k in ks for t in B[k]]
            s = book(tr)
            gross = sum(t["pts"] * 10 * t.get("lots", 1) for t in tr)
            h1 = book([t for t in tr if t["closed"][:10] < mid])["net"]
            h2 = book([t for t in tr if t["closed"][:10] >= mid])["net"]
            print(f"  {name:34s} {s['trades']:6d} {s['net']:+9,} {gross:+9,.0f} {s['max_dd']:+8,} {h1:+8,} {h2:+8,} {s['green_days']:>6s} "
                  f"{s['worst_day']:+9,}  {' / '.join(f'{v:+,}' for v in s['months'].values())}")
            out[f"slip{slip:g}/{name}"] = {k: v for k, v in s.items() if k != "days"} | {"halves": [h1, h2], "gross": gross}
        if slip == 1.0:
            keep = B
    print(f"\n=== {a.day}: every trade (slippage 1 pt included in fills; Rs before brokerage = pts x 10 x lots) ===")
    rows_out = []
    for k, label in (("cand", "CMV candidate"), ("rej", "Rejection"), ("sess", "Session breakout"), ("live", "(live CMV now)")):
        for t in keep[k]:
            if t["opened"].startswith(a.day):
                rows_out.append((label, t))
    for label, t in sorted(rows_out, key=lambda x: x[1]["opened"]):
        stop = t.get("stop") or (round(t["entry"] - (1 if t["side"] == "LONG" else -1) * t["risk_pts"], 1) if "risk_pts" in t else "")
        print(f"  {label:17s} {t['side']:5s} x{t.get('lots', 1)}  entry {t['opened'][11:]} @ {t['entry']:.0f}  stop {stop}  "
              f"target {t.get('target') or ('T1/T2/T3' if label.startswith('CMV') or label.startswith('(live') else 'none: hold to 23:15')}  "
              f"exit {t['closed'][11:]} @ {t['exit']:.0f} ({t.get('why') or t.get('exit_reason')})  {t['pts']:+.0f} pts  "
              f"gross Rs {t['pts'] * 10 * t.get('lots', 1):+,.0f}  net Rs {t['net_inr']:+,}")
        if label.startswith("Session"):
            print(f"  {'':17s} signal: {t['signal']}")
    with open(a.out, "w") as fh:
        json.dump(out | {"day": {lbl: t for lbl, t in rows_out}}, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
