"""Points caught by day type (owner, 17 Nov 2026: "check how the long points process on which day trend").
Day types use the same definition as the day book (15m bars of the session):
  Trend up/down  : body >= 50% of the day's range and close in the outer quarter
  Reversal up/dn : first extreme in the first half of the day, close back past 60/40% of the range, open >= 30% from it
  Range          : body < 25% of the range;  Mixed: everything else.
Rules at their final exits: CMV candidate (1/1.5/3 ATR targets), rejection (hold to 23:15), session breakout
(extended targets every 1x India range). Points gross per lot (1 pt slippage a side in fills); 'best' = best
favourable move after entry that day; net Rs after costs. Research only."""
from __future__ import annotations

import argparse
import json
from datetime import date

from cmv.bars import resample
from research import cmv_backtest as bt
from research import exit_variants as ev
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.plan_backtest import CAND
from research.rejection_exit import mfe
from research.rule_variants import stitched_rows

TYPES = ["Trend up", "Trend down", "Reversal up", "Reversal down", "Range", "Mixed"]


def day_types(bars):
    by = {}
    for b in bars:
        by.setdefault(str(b.start.date()), []).append(b)
    out = {}
    for d, B in by.items():
        o, c = B[0].o, B[-1].c
        hi = max(b.h for b in B); lo = min(b.l for b in B)
        hiI = max(range(len(B)), key=lambda i: (B[i].h, -i)); loI = min(range(len(B)), key=lambda i: (B[i].l, i))
        R = hi - lo; body = c - o; cp = (c - lo) / R if R else .5
        t = "Mixed"
        if R and abs(body) < .25 * R:
            t = "Range"
        if R and body >= .5 * R and cp >= .75:
            t = "Trend up"
        elif R and -body >= .5 * R and cp <= .25:
            t = "Trend down"
        elif R and loI < hiI and loI < len(B) / 2 and cp >= .6 and o - lo >= .3 * R:
            t = "Reversal up"
        elif R and hiI < loI and hiI < len(B) / 2 and cp <= .4 and hi - o >= .3 * R:
            t = "Reversal down"
        out[d] = (t, R)
    return out


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    rows = stitched_rows(nov, dec)
    bars = resample(rows, 15)
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    dt = {d: v for d, v in day_types(bars).items() if str(start) <= d <= str(end)}
    runs = {
        "CMV candidate": ev.run(CAND, {}, bt.Series(nov, 15), bt.Series(dec, 15), start, end)["trade_list"],
        "Rejection (hold to 23:15)": rj.run(rows, 2.0, 0.3, None, start, end),
        "Session breakout (extended 1x)": sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0),
    }
    out = {"days": {t: sum(1 for v in dt.values() if v[0] == t) for t in TYPES}, "rules": {}}
    print("Days by type:", ", ".join(f"{t} {n}" for t, n in out["days"].items()))
    for name, tr in runs.items():
        tr = mfe(tr, bars)
        g = {}
        for t in tr:
            k = (dt.get(t["opened"][:10], ("?", 0))[0], t["side"])
            x = g.setdefault(k, {"n": 0, "win": 0, "pts": 0.0, "best": 0.0, "net": 0, "days": []})
            x["n"] += 1; x["win"] += t["pts"] > 0; x["pts"] += t["pts"]; x["best"] += t["mfe_day"]; x["net"] += t["net_inr"]
            x["days"].append(f"{t['opened'][5:10]} {t['pts']:+.0f}")
        print(f"\n{name}")
        print(f"  {'day type':14s} {'side':5s} {'trades':>6s} {'wins':>4s} {'points':>7s} {'pts/trade':>9s} {'best':>6s} {'caught':>6s} {'net Rs':>8s}")
        for t in TYPES + ["?"]:
            for s in ("LONG", "SHORT"):
                x = g.get((t, s))
                if not x:
                    continue
                print(f"  {t:14s} {s:5s} {x['n']:6d} {x['win']:4d} {x['pts']:+7.0f} {x['pts'] / x['n']:+9.0f} {x['best']:6.0f} "
                      f"{x['pts'] / x['best'] * 100 if x['best'] else 0:5.0f}% {x['net']:+8,}")
        out["rules"][name] = {f"{k[0]}|{k[1]}": v for k, v in g.items()}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
