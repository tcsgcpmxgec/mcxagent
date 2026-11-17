"""Exit on the opposite rejection (owner's 17 Nov 2026 chart: long from 7911/7944, exit when the 8072 new high with a
90% upper wick is confirmed by the 20:00 close below its low -> 8042). Research only.
Exit a LONG when a candle makes a new day high with an upper wick >= W of its range and, within 4 candles, a candle
closes below that candle's low (mirror for shorts). Rejection book: optionally reverse on the same signal.
Reports per month: trades, points caught on longs and shorts (gross, 1 lot, 1 pt slippage in fills), the share of the
best available move captured (sum of points / sum of the best favourable move after entry), and net Rs after costs."""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta

from cmv.bars import resample
from research import cmv_backtest as bt
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.rule_variants import stitched_rows


def mfe(trades, bars):
    by = {}
    for b in bars:
        by.setdefault(b.start.date(), []).append(b)
    for t in trades:
        o = datetime.strptime(t["opened"], "%Y-%m-%d %H:%M")
        c = datetime.strptime(t["closed"], "%Y-%m-%d %H:%M")
        seg = [b for b in by.get(o.date(), []) if o <= b.start.replace(tzinfo=None) < c]
        sg = 1 if t["side"] == "LONG" else -1
        t["mfe"] = max([sg * ((b.h if sg > 0 else b.l) - t["entry"]) for b in seg] + [0.0])
        day = [b for b in by.get(o.date(), []) if b.start.replace(tzinfo=None) >= o]
        t["mfe_day"] = max([sg * ((b.h if sg > 0 else b.l) - t["entry"]) for b in day] + [0.0])
    return trades


def table(name, tr):
    mon = {}
    for t in tr:
        m = mon.setdefault(t["opened"][:7], {"n": 0, "L": 0.0, "S": 0.0, "nL": 0, "nS": 0, "mfe": 0.0, "net": 0})
        m["n"] += 1
        m["L" if t["side"] == "LONG" else "S"] += t["pts"]
        m["nL" if t["side"] == "LONG" else "nS"] += 1
        m["mfe"] += t["mfe_day"]
        m["net"] += t["net_inr"]
    print(f"\n  {name}")
    print(f"    {'month':8s} {'trades':>6s} {'long pts':>13s} {'short pts':>13s} {'total pts':>9s} {'best avail':>10s} {'caught':>6s} {'net Rs':>8s}")
    tot = {"n": 0, "L": 0, "S": 0, "nL": 0, "nS": 0, "mfe": 0, "net": 0}
    for k, m in sorted(mon.items()):
        for f in tot:
            tot[f] += m[f]
        print(f"    {k:8s} {m['n']:6d} {m['L']:+8.0f} ({m['nL']:2d}) {m['S']:+8.0f} ({m['nS']:2d}) {m['L'] + m['S']:+9.0f} {m['mfe']:10.0f} "
              f"{(m['L'] + m['S']) / m['mfe'] * 100 if m['mfe'] else 0:5.0f}% {m['net']:+8,}")
    print(f"    {'TOTAL':8s} {tot['n']:6d} {tot['L']:+8.0f} ({tot['nL']:2d}) {tot['S']:+8.0f} ({tot['nS']:2d}) {tot['L'] + tot['S']:+9.0f} "
          f"{tot['mfe']:10.0f} {(tot['L'] + tot['S']) / tot['mfe'] * 100:5.0f}% {tot['net']:+8,}")
    return tot


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    bars = resample(rows, 15)
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    out = {}
    print("1 lot per signal; points gross (1 pt slippage a side in fills); 'best avail' = best favourable move after entry "
          "that day; 'caught' = total pts / best avail; net Rs after costs.")
    runs = {
        "REJECTION, now: hold to 23:15": rj.run(rows, 2.0, 0.3, None, start, end),
        "SESSION, now: extended targets 1x range": sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0),
    }
    for W in (0.3, 0.4, 0.5):
        runs[f"REJECTION, exit on opposite rejection (wick {W:.0%}), no reverse"] = rj.run(rows, 2.0, 0.3, None, start, end, rej_exit=W, reverse=False)
        runs[f"REJECTION, exit on opposite rejection (wick {W:.0%}) + reverse"] = rj.run(rows, 2.0, 0.3, None, start, end, rej_exit=W, reverse=True)
        runs[f"SESSION, exit on opposite rejection (wick {W:.0%})"] = sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), rej_exit=W)
        runs[f"SESSION, ext. targets 1x + exit on opposite rejection (wick {W:.0%})"] = sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0, rej_exit=W)
    summary = []
    for name, tr in runs.items():
        tr = mfe(tr, bars)
        tot = table(name, tr)
        h = [sum(t["net_inr"] for t in tr if t["opened"][:10] < mid), sum(t["net_inr"] for t in tr if t["opened"][:10] >= mid)]
        d17 = [f"{t['opened'][11:]} {t['side'][0]} {t['entry']:.0f}->{t['exit']:.0f} {t['closed'][11:]} {t['why']} {t['pts']:+.0f}" for t in tr if t["opened"].startswith("2026-11-17")]
        print(f"    halves (net Rs): {h[0]:+,} / {h[1]:+,}   17 Nov: {'; '.join(d17)}")
        summary.append((name, tot, h))
        out[name] = {"total": tot, "halves": h, "day17": d17}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
