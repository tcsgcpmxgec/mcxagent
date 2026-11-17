"""Owner's plan, 17 Nov 2026: live CMV vs the candidate CMV (stretch 4 ATR + MA slow 40 + targets 1/1.5/3) vs candidate +
rejection rule (research.rejection_rule X2 W0.3, no target, 1 lot, own book). Real MCX CRUDEOILM 5m, 10 Aug - 17 Nov,
costs included; slippage 1 pt a side, and a stress run at 2 pts. Research only.
"""
from __future__ import annotations

import argparse
import json
from datetime import date

from research import cmv_backtest as bt
from research import exit_variants as ev
from research import rejection_rule as rj
from research import structure_rule as sr
from research.rule_variants import stitched_rows

CAND = {"stretch": 4.0, "set": {"ma_slow": 40, "targets_atr": "1/1.5/3"}}


def book(tr):
    tr = sorted(tr, key=lambda t: t["closed"])
    eq = pk = dd = 0.0
    streak = worst = 0
    for t in tr:
        eq += t["net_inr"]; pk = max(pk, eq); dd = min(dd, eq - pk)
        streak = streak + 1 if t["net_inr"] <= 0 else 0; worst = max(worst, streak)
    days = {}
    for t in tr:
        days[t["closed"][:10]] = days.get(t["closed"][:10], 0) + t["net_inr"]
    mon = {}
    for t in tr:
        mon[t["closed"][:7]] = mon.get(t["closed"][:7], 0) + t["net_inr"]
    w = [t for t in tr if t["net_inr"] > 0]
    gl = -sum(t["net_inr"] for t in tr if t["net_inr"] <= 0)
    return {"trades": len(tr), "net": round(eq), "win_pct": round(100 * len(w) / len(tr)) if tr else 0,
            "pf": round(sum(t["net_inr"] for t in w) / gl, 2) if gl else None, "max_dd": round(dd),
            "worst_losing_streak": worst, "green_days": f"{sum(v > 0 for v in days.values())}/{len(days)}",
            "worst_day": round(min(days.values())) if days else 0, "months": {k: round(v) for k, v in sorted(mon.items())},
            "days": days}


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
        bt.SLIP = slip; sr.SLIP = slip; rj.SLIP = slip
        live = ev.run({}, {}, m1, m2, start, end)["trade_list"]
        cand = ev.run(CAND, {}, m1, m2, start, end)["trade_list"]
        rej = rj.run(rows, 2.0, 0.3, None, start, end)
        plans = {"1 LIVE CMV (today)": live, "2 CMV candidate": cand, "3 Rejection rule alone": rej,
                 "4 PLAN: CMV candidate + rejection": cand + rej}
        print(f"\n=== slippage {slip:g} pt a side; {start}..{end}, {len(sessions)} sessions, halves split {mid}; Rs 40,000 CMV book, rejection 1 lot ===")
        print(f"  {'':36s} {'trades':>6s} {'win%':>5s} {'PF':>5s} {'net':>9s} {'maxDD':>8s} {'half1':>8s} {'half2':>8s} {'lose-run':>8s} {'green':>6s} {'worst day':>9s}  months (Aug Sep Oct Nov)")
        for k, tr in plans.items():
            s = book(tr)
            h1 = book([t for t in tr if t["closed"][:10] < mid])["net"]
            h2 = book([t for t in tr if t["closed"][:10] >= mid])["net"]
            print(f"  {k:36s} {s['trades']:6d} {s['win_pct']:5d} {str(s['pf']):>5s} {s['net']:+9,} {s['max_dd']:+8,} {h1:+8,} {h2:+8,} "
                  f"{s['worst_losing_streak']:8d} {s['green_days']:>6s} {s['worst_day']:+9,}  {' '.join(f'{v:+,}' for v in s['months'].values())}")
            out[f"slip{slip:g}/{k}"] = {kk: vv for kk, vv in s.items() if kk != "days"} | {"halves": [h1, h2]}
            if slip == 1.0 and k.startswith("4"):
                plan_days = s["days"]
            if slip == 1.0 and k.startswith("1"):
                live_days = s["days"]
    print("\nLast 6 sessions, live CMV vs plan (slippage 1):")
    for d in [str(x) for x in sessions[-6:]]:
        print(f"  {d}  live {live_days.get(d, 0):+7,.0f}   plan {plan_days.get(d, 0):+7,.0f}")
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
