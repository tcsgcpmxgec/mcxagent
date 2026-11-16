"""PROXY tests of two entry changes meant to raise the edge, intraday only (flat 23:15). Labelled PROXY: not MCX data.

Fixed before running (2026-11-17):
  base       saved stronger settings: MA25/MA60, stop 1.5 ATR, trail 3 ATR, daily 20/60, curve off, 1 lot, Rs 40,000 fixed
  vol filter enter only if the 5-session average range >= X x the 60-session median range, X in off/0.9/1.0/1.1/1.25
  entry      breakout (8 bars) | pullback to MA fast within b x ATR and a close back in the trend, b in 0/0.25/0.5
  protocol   grid on 2021-2023 only -> best profit factor with >= 80 trades -> run ONCE on 2024-2026; plus the edge
             ratio (MFE/MAE in ATR after 4 and 16 bars), all neighbours on both periods, and 2 pts/side slippage
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import date
import itertools
import json
from statistics import mean
from typing import Any

from cmv.config import CmvConfig
from research import cmv_backtest as bt
from research.mae_mfe import excursions

IN_SAMPLE = (date(2021, 3, 29), date(2023, 12, 31))
OUT_SAMPLE = (date(2024, 1, 1), date(2026, 10, 31))
VOL = (0.0, 0.9, 1.0, 1.1, 1.25)
ENTRY = (("breakout", 0.0), ("pullback", 0.0), ("pullback", 0.25), ("pullback", 0.5))
_S: Any = None


def _init(path: str) -> None:
    global _S
    bt.CAPITAL, bt.DAILY_LOSS_FRACTION, bt.NO_COMPOUND = 40000.0, 0.10, True
    _S = bt.Series(bt.load5(path), 15)


def name(p: dict[str, Any]) -> str:
    e = "breakout" if p["entry"] == "breakout" else f"pullback b{p['band']}"
    return f"{e}, vol {'off' if not p['vol'] else str(p['vol']) + 'x'}"


def _job(args: tuple[dict[str, Any], tuple[date, date], float]) -> dict[str, Any]:
    p, (start, end), slip = args
    bt.SLIP = slip
    cfg = replace(CmvConfig(), curve_filter=False, vol_sizing=False, ma_fast=25, stop_atr=1.5, daily_fast=20,
                  daily_slow=60, entry_mode=p["entry"], pullback_band=p["band"], vol_filter_min=p["vol"])
    r = bt.run(cfg, _S, None, None, date(2099, 12, 31), None, start, end)
    tl = r.pop("trade_list")
    ex = excursions(tl, _S.rows5, _S.bars) if tl else []
    edge = {h: round(mean(x.get(f"mfe_{h}", 0) for x in ex) / max(1e-9, mean(x.get(f"mae_{h}", 0) for x in ex)), 2)
            for h in (4, 16)} if ex else {}
    n = r.get("trades", 0) or 0
    return {"params": p, "name": name(p), "period": [str(start), str(end)], "slip": slip, "edge_ratio": edge,
            "net_pts_per_trade": round((r.get("gross_pts", 0) or 0) / n - 6.2, 1) if n else None,
            **{k: r.get(k) for k in ("trades", "win_pct", "avg_win_pts", "avg_loss_pts", "profit_factor", "gross_pts",
                                     "net_inr", "max_drawdown_inr")}}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs proxy data
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", required=True)
    ap.add_argument("--out", default="PROXY_edge_tests.json")
    a = ap.parse_args(argv)
    grid = [dict(entry=e, band=b, vol=v) for (e, b), v in itertools.product(ENTRY, VOL)]
    with ProcessPoolExecutor(4, initializer=_init, initargs=(a.proxy,)) as ex:
        ins = list(ex.map(_job, [(p, IN_SAMPLE, 1.0) for p in grid]))
        ok = [r for r in ins if (r["trades"] or 0) >= 80 and r["profit_factor"]]
        chosen = max(ok, key=lambda r: r["profit_factor"])["params"]
        outs = list(ex.map(_job, [(p, OUT_SAMPLE, 1.0) for p in grid]))
        slip = list(ex.map(_job, [(chosen, per, 2.0) for per in (IN_SAMPLE, OUT_SAMPLE)]))
    by_out = {r["name"]: r for r in outs}
    rep = {"label": "PROXY EDGE TESTS (Dukascopy WTI x FRED USD/INR, not MCX)", "chosen_on_2021_2023": name(chosen),
           "in_sample": ins, "out_of_sample": outs, "double_slippage": slip}
    with open(a.out, "w") as fh:
        json.dump(rep, fh, indent=1, default=str)
    print(rep["label"], "| intraday, flat 23:15 | 1 lot | costs 6.2 pts/trade")
    print(f"{'setting':28s} {'2021-23: n  PF  edge4/16  net pts':>40s} | {'2024-26 (unseen): n  PF  edge4/16  net pts':>44s}")
    for r in ins:
        o = by_out[r["name"]]
        mark = "  <= chosen on 2021-23" if r["params"] == chosen else ""
        print(f"{r['name']:28s} {r['trades']:5d} {str(r['profit_factor']):>5s} {str(r['edge_ratio'].get(4)):>5s}/{str(r['edge_ratio'].get(16)):<5s} "
              f"{str(r['net_pts_per_trade']):>6s} | {o['trades']:5d} {str(o['profit_factor']):>5s} {str(o['edge_ratio'].get(4)):>5s}/"
              f"{str(o['edge_ratio'].get(16)):<5s} {str(o['net_pts_per_trade']):>6s}{mark}")
    for r in slip:
        print(f"double slippage, chosen, {r['period'][0][:4]}-{r['period'][1][:4]}: trades {r['trades']} PF {r['profit_factor']} "
              f"net pts/trade {r['net_pts_per_trade']}")
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
