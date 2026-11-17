"""Owner's 17 Nov 2026 request: find settings that would have taken 2-6 trades on 17 Nov (counter-trend bounce
allowed: daily filter off) and made money that day, then check each over the whole stored period. Research only.
Grid: working candle 5/10/15 min, MA fast/slow, breakout bars, with/without the session-reversal entry
(research.reversal_variants, k=2), stretch 4 ATR, targets 1/1.5/3, costs as research.cmv_backtest.
Step 1 runs 17 Nov only; step 2 runs the qualifying settings over 10 Aug - 17 Nov with halves.
"""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, timedelta

from research import cmv_backtest as bt
from research import exit_variants as ev
from research.rule_variants import stitched_rows

DAY = date(2026, 11, 17)


def main(argv=None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    start, end = date(2026, 8, 10), max(r["timestamp"].date() for r in dec)
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    series = {tf: (bt.Series(nov, tf), bt.Series(dec, tf)) for tf in (5, 10, 15)}
    grid = []
    for tf, f, s, b, rev in itertools.product((5, 10, 15), (5, 10, 20), (20, 30, 40, 60), (4, 8), (0.0, 2.0)):
        if f < s:
            grid.append({"name": f"tf{tf} ma{f}/{s} brk{b}{' +rev' if rev else ''}",
                         "base": {"stretch": 4.0, "rev": rev, "set": {"timeframe_min": tf, "ma_fast": f, "ma_slow": s,
                                  "breakout_n": b, "daily_bias": False, "targets_atr": "1/1.5/3"}}})
    hits = []
    for g in grid:
        m1, m2 = series[g["base"]["set"]["timeframe_min"]]
        r = ev.run(g["base"], {}, m1, m2, DAY, DAY)
        tl = r.get("trade_list") or []
        if 2 <= len(tl) <= 6 and r.get("net_inr", 0) > 0:
            hits.append((g, r))
    print(f"{len(hits)} of {len(grid)} settings took 2-6 trades on {DAY} and made money that day.\n")
    out = []
    for g, r in sorted(hits, key=lambda x: -x[1]["net_inr"]):
        m1, m2 = series[g["base"]["set"]["timeframe_min"]]
        full = ev.run(g["base"], {}, m1, m2, start, end)
        h = [ev.run(g["base"], {}, m1, m2, start, mid - timedelta(days=1)), ev.run(g["base"], {}, m1, m2, mid, end)]
        days_pos = {}
        for t in full.get("trade_list") or []:
            days_pos[t["opened"][:10]] = days_pos.get(t["opened"][:10], 0) + t["net_inr"]
        tday = "; ".join(f"{t['opened'][11:]} {t['side'][0]} {t['entry']:.0f}->{t['exit']:.0f} {t['net_inr']:+.0f}"
                         for t in r["trade_list"])
        print(f"  {g['name']:26s} 17Nov {r['net_inr']:+6,.0f} ({len(r['trade_list'])} tr) | 72 sessions: "
              f"tr {full.get('trades', 0):3d} PF {str(full.get('profit_factor')):5s} net {full.get('net_inr', 0):+8,.0f} "
              f"DD {full.get('max_drawdown_inr', 0):+8,.0f} halves {h[0].get('net_inr', 0):+7,.0f}/{h[1].get('net_inr', 0):+7,.0f} "
              f"| green days {sum(v > 0 for v in days_pos.values())}/{len(days_pos)}\n      17 Nov: {tday}", flush=True)
        out.append({"name": g["name"], "day": r["net_inr"], "day_trades": r["trade_list"],
                    "full": {k: v for k, v in full.items() if k != "trade_list"},
                    "halves": [h[0].get("net_inr"), h[1].get("net_inr")]})
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
