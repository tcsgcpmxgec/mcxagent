"""Owner's 17 Nov 2026 questions on the candidate set (stretch 4 ATR + MA slow 40 + targets 1/1.5/3). Research only.

1) T1 missed by 2 points (best 7851, T1 7849): targets a little short of 1 ATR (0.9 / 0.95) so a near miss still fills.
2) The engine reads too much history (15m bars, MA20 = 5 h, MA60/40 = 15/10 h, 8-bar breakout = 2 h), so turns are
   seen late: shorter MAs, shorter breakout, and 5m / 10m working candles with the same bar counts (3x / 1.5x faster).
Verdict against the candidate (more net overall and in each half, no deeper drawdown, >= 20 trades).
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, timedelta
import json
from typing import Any

from research import cmv_backtest as bt
from research import exit_variants as ev
from research.rule_variants import day_net, stitched_rows

CAND: dict[str, Any] = {"stretch": 4.0, "set": {"ma_slow": 40, "targets_atr": "1/1.5/3"}}


def v(**s: Any) -> dict[str, Any]:
    return {"stretch": 4.0, "set": {**CAND["set"], **s}}


VARIANTS: dict[str, dict[str, Any]] = {
    "candidate": CAND,
    # 1) near-miss targets
    "t0.9/1.5/3": v(targets_atr="0.9/1.5/3"),
    "t0.95/1.5/3": v(targets_atr="0.95/1.5/3"),
    "t0.9/1.4/3": v(targets_atr="0.9/1.4/3"),
    # 2) faster reading on 15m
    "ma10/40": v(ma_fast=10), "ma15/40": v(ma_fast=15), "ma10/30": v(ma_fast=10, ma_slow=30),
    "ma10/20": v(ma_fast=10, ma_slow=20), "ma5/20": v(ma_fast=5, ma_slow=20),
    "brk4": v(breakout_n=4), "brk6": v(breakout_n=6), "ma10/30+brk4": v(ma_fast=10, ma_slow=30, breakout_n=4),
    # 2) faster candles, same bar counts
    "tf10": v(timeframe_min=10), "tf5": v(timeframe_min=5),
    "tf10+brk6": v(timeframe_min=10, breakout_n=6), "tf5+ma20/60": v(timeframe_min=5, ma_slow=60),
    # both
    "ma15/40+t0.9": v(ma_fast=15, targets_atr="0.9/1.5/3"),
    # owner 19 Nov 2026: keep the stretch filter only for the most extreme chases (crude is volatile, do not miss entries)
    "stretch5": {"stretch": 5.0, "set": dict(CAND["set"])},
    "stretch6": {"stretch": 6.0, "set": dict(CAND["set"])},
    "no stretch": {"set": dict(CAND["set"])},
}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--capital", type=float, default=40000.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="")
    a = ap.parse_args(argv)
    bt.CAPITAL = a.capital
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    series: dict[int, tuple[bt.Series, bt.Series]] = {}
    start = date.fromisoformat(a.start)
    end = max(r["timestamp"].date() for r in dec)
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    slim = lambda r: {k: x for k, x in r.items() if k != "trade_list"}  # noqa: E731
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sessions), "split": str(mid), "runs": {}}
    print(f"{start}..{end}: {len(sessions)} sessions, split {mid}; real MCX CRUDEOILM 5m, costs, Rs {a.capital:,.0f}")
    ref = None
    names = [n for n in VARIANTS if not a.only or n in a.only.split(",") or n == "candidate"]
    for name in names:
        b = VARIANTS[name]
        tf = b["set"].get("timeframe_min", 15)
        if tf not in series:
            series[tf] = (bt.Series(nov, tf), bt.Series(dec, tf))
        m1, m2 = series[tf]
        r = ev.run(b, {}, m1, m2, start, end)
        h = [ev.run(b, {}, m1, m2, start, mid - timedelta(days=1)), ev.run(b, {}, m1, m2, mid, end)]
        verdict = "reference" if ref is None else bt.verdict(ref[0], r, list(zip(ref[1], h)))
        ref = ref or (r, h)
        t17 = [f"{t['opened'][11:]} {t['side'][0]} {t['pts']:+.0f}" for t in r.get("trade_list") or []
               if t["opened"].startswith("2026-11-17")]
        print(f"  {name:16s} tr {r.get('trades', 0):3d} win {r.get('win_pct', 0):3d}% PF {str(r.get('profit_factor')):5s} "
              f"net {r.get('net_inr', 0):+8,.0f} DD {r.get('max_drawdown_inr', 0):+7,.0f} | halves "
              f"{h[0].get('net_inr', 0):+7,.0f} / {h[1].get('net_inr', 0):+7,.0f} | 11-17 {day_net(r, '2026-11-17'):+6,.0f} "
              f"{'CONVINCING' if verdict == 'CONVINCING' else '' if verdict == 'reference' else 'no':10s} {'; '.join(t17)}",
              flush=True)
        out["runs"][name] = {"full": slim(r), "halves": [slim(x) for x in h], "verdict": verdict,
                             "trades": r.get("trade_list")}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
