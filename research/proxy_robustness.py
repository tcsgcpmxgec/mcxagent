"""PROXY robustness tests of the momentum core (owner's protocol, 2026-11-17). Labelled PROXY: not MCX data.

1. Out-of-sample: every combination of the small grid is run on 2021-2023 ONLY; the best by profit factor (at least 100
   trades) is chosen there, then run ONCE, untouched, on 2024-2026. The default settings are run on both periods too.
2. Small setting changes: MA fast 15/20/25 x breakout 6/8/10 x stop 1.5/2/2.5 ATR (x daily bias 5/20, 20/60, off),
   profit factor of every neighbour, in-sample and out-of-sample for the chosen and the default neighbourhoods.
3. Double slippage: 2 points per side (entry, exit and stops) on the chosen and default settings, both periods.

Sizing: fixed 1 lot on fixed capital (no compounding), so every year is traded and the result measures the edge rather
than the path. Costs included. Profit factor is on points (gross wins / gross losses before costs); net rupees are
after costs.

Run: python3 -m research.proxy_robustness --proxy PROXY_WTI_INR_5minute.parquet --out PROXY_robustness.json
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import date
import itertools
import json
from typing import Any

from cmv.config import CmvConfig
from research import cmv_backtest as bt

IN_SAMPLE = (date(2021, 3, 29), date(2023, 12, 31))   # first 60 sessions of 2021 warm up the daily bias
OUT_SAMPLE = (date(2024, 1, 1), date(2026, 11, 16))
DAILY = {"5/20": dict(daily_bias=True, daily_fast=5, daily_slow=20),
         "20/60": dict(daily_bias=True, daily_fast=20, daily_slow=60),
         "off": dict(daily_bias=False)}
_SERIES: Any = None


def _init(path: str) -> None:
    global _SERIES
    bt.CAPITAL, bt.DAILY_LOSS_FRACTION, bt.NO_COMPOUND = 40000.0, 0.10, True
    _SERIES = bt.Series(bt.load5(path), 15)


def _job(args: tuple[dict[str, Any], tuple[date, date], float]) -> dict[str, Any]:
    params, (start, end), slip = args
    bt.SLIP = slip
    cfg = replace(CmvConfig(), curve_filter=False, vol_sizing=False, ma_fast=params["ma"], breakout_n=params["bo"],
                  stop_atr=params["stop"], **DAILY[params["daily"]])
    r = bt.run(cfg, _SERIES, None, None, date(2099, 12, 31), None, start, end)
    r.pop("trade_list", None)
    r.pop("blocked_by_curve", None)
    return {"params": params, "period": [str(start), str(end)], "slip": slip,
            **{k: r.get(k) for k in ("trades", "win_pct", "avg_win_pts", "avg_loss_pts", "profit_factor", "gross_pts",
                                     "net_inr", "max_drawdown_inr")}}


def key(p: dict[str, Any]) -> str:
    return f"MA{p['ma']} BO{p['bo']} stop{p['stop']} daily {p['daily']}"


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs proxy data
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", required=True)
    ap.add_argument("--out", default="PROXY_robustness.json")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args(argv)
    grid = [dict(ma=m, bo=b, stop=s, daily=d) for m, b, s, d in
            itertools.product((15, 20, 25), (6, 8, 10), (1.5, 2.0, 2.5), tuple(DAILY))]
    default = dict(ma=20, bo=8, stop=2.0, daily="5/20")
    with ProcessPoolExecutor(a.workers, initializer=_init, initargs=(a.proxy,)) as ex:
        ins = list(ex.map(_job, [(p, IN_SAMPLE, 1.0) for p in grid]))
        eligible = [r for r in ins if (r["trades"] or 0) >= 100 and r["profit_factor"]]
        chosen = max(eligible, key=lambda r: r["profit_factor"])["params"] if eligible else default
        neigh = lambda c: [p for p in grid if p["daily"] == c["daily"]]  # the 27 small changes around a daily setting
        oos_jobs = [(p, OUT_SAMPLE, 1.0) for p in {key(p): p for p in neigh(chosen) + neigh(default)}.values()]
        oos = list(ex.map(_job, oos_jobs))
        slip_jobs = [(p, per, 2.0) for p in (chosen, default) for per in (IN_SAMPLE, OUT_SAMPLE)]
        slip = list(ex.map(_job, slip_jobs))
    by_in = {key(r["params"]): r for r in ins}
    by_out = {key(r["params"]): r for r in oos}

    def pf_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        pfs = [r["profit_factor"] or 0.0 for r in rows]
        return {"n": len(pfs), "above_1": sum(1 for x in pfs if x > 1), "min": min(pfs), "median": sorted(pfs)[len(pfs) // 2],
                "max": max(pfs)}

    rep = {"label": "PROXY ROBUSTNESS (Dukascopy WTI x FRED USD/INR, not MCX)", "in_sample": [str(x) for x in IN_SAMPLE],
           "out_of_sample": [str(x) for x in OUT_SAMPLE], "sizing": "1 lot, fixed Rs 40,000 capital, no compounding",
           "chosen_in_sample": key(chosen), "default": key(default),
           "chosen": {"in": by_in[key(chosen)], "out": by_out[key(chosen)]},
           "default_result": {"in": by_in[key(default)], "out": by_out[key(default)]},
           "neighbours_chosen": {"in": pf_stats([by_in[key(p)] for p in neigh(chosen)]),
                                 "out": pf_stats([by_out[key(p)] for p in neigh(chosen)])},
           "neighbours_default": {"in": pf_stats([by_in[key(p)] for p in neigh(default)]),
                                  "out": pf_stats([by_out[key(p)] for p in neigh(default)])},
           "double_slippage": slip, "grid_in_sample": ins, "grid_out_of_sample": oos}
    with open(a.out, "w") as fh:
        json.dump(rep, fh, indent=1, default=str)

    def line(r: dict[str, Any]) -> str:
        return (f"trades {r['trades']:4d} win {r['win_pct']}% PF {r['profit_factor']} avgW {r['avg_win_pts']:+.1f} "
                f"avgL {r['avg_loss_pts']:+.1f} net Rs {r['net_inr']:+,.0f} maxDD Rs {r['max_drawdown_inr']:,.0f}")
    print(rep["label"])
    print(f"\n1) OUT-OF-SAMPLE  chosen on 2021-2023: {key(chosen)}")
    print(f"   in  2021-2023: {line(by_in[key(chosen)])}")
    print(f"   out 2024-2026: {line(by_out[key(chosen)])}")
    print(f"   default {key(default)}\n   in : {line(by_in[key(default)])}\n   out: {line(by_out[key(default)])}")
    print("\n2) SMALL CHANGES (27 neighbours: MA 15/20/25 x breakout 6/8/10 x stop 1.5/2/2.5)")
    for name in ("neighbours_chosen", "neighbours_default"):
        print(f"   {name}: in {rep[name]['in']} | out {rep[name]['out']}")
    print("\n3) DOUBLE SLIPPAGE (2 pts per side)")
    for r in slip:
        print(f"   {key(r['params'])} {r['period'][0][:4]}-{r['period'][1][:4]}: {line(r)}")
    print("\n   best 8 in-sample by PF (>=100 trades):")
    for r in sorted(eligible, key=lambda r: -r["profit_factor"])[:8]:
        print(f"   {key(r['params']):32s} {line(r)}")
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
