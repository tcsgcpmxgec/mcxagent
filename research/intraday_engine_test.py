"""Run the separate intraday engine's 16 variants: pick on PROXY 2021-2023, run once on PROXY 2024-2026 and REAL MCX."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from datetime import date
import itertools
import json
from statistics import mean

from research import cmv_backtest as bt
from research import intraday_engine as ie
from research.mae_mfe import excursions
from research.vwap_rsi import stats

P_IN, P_OUT = (date(2021, 1, 4), date(2023, 12, 31)), (date(2024, 1, 1), date(2026, 11, 16))
R1, R2 = (date(2026, 8, 10), date(2026, 11, 11)), (date(2026, 11, 12), date(2026, 11, 16))
_D: dict = {}


def _init(px, nov, dec):
    _D["px"], _D["nov"], _D["dec"] = bt.load5(px), bt.load5(nov), bt.load5(dec)


def _job(a):
    kw, where = a
    if where == "real":
        t = (ie.run(_D["nov"], first_day=R1[0], last_day=R1[1], **kw) + ie.run(_D["dec"], first_day=R2[0], last_day=R2[1], **kw))
    else:
        p = P_IN if where == "in" else P_OUT
        t = ie.run(_D["px"], first_day=p[0], last_day=p[1], **kw)
    return {"kw": kw, "where": where, "stats": stats(t), "trades": t}


def label(kw):
    extra = "".join(f" {k}={v}" for k, v in kw.items() if k not in ("entry", "bias", "exit_mode"))
    return f"{kw['entry']}, bias {kw['bias']}, {kw['exit_mode']}{extra}"


def main(argv=None):  # pragma: no cover - needs data
    ap = argparse.ArgumentParser()
    for k in ("proxy", "nov", "dec", "out"):
        ap.add_argument(f"--{k}", required=True)
    a = ap.parse_args(argv)
    grid = [dict(entry=e, bias=b, exit_mode=x) for e, b, x in itertools.product(
        ("ema_pullback", "bb_breakout", "vwap_reclaim", "macd_cross"), ("ema", "macd"), ("target2R", "atr_trail"))]
    with ProcessPoolExecutor(4, initializer=_init, initargs=(a.proxy, a.nov, a.dec)) as ex:
        ins = list(ex.map(_job, [(kw, "in") for kw in grid]))
        ok = [r for r in ins if (r["stats"].get("trades") or 0) >= 80 and r["stats"].get("profit_factor")]
        chosen = max(ok, key=lambda r: r["stats"]["profit_factor"])["kw"]
        rest = list(ex.map(_job, [(kw, w) for kw in grid for w in ("out", "real")]))
        neigh = []
        for k, vals in (("stop_atr", (1.25, 2.0)), ("ema_n", (40, 60)), ("rsi_mid", (45.0, 55.0))):
            for v in vals:
                neigh.append({**chosen, k: v})
        nres = list(ex.map(_job, [(kw, w) for kw in neigh for w in ("in", "out")]))
        slip = list(ex.map(_job, [({**chosen, "slip": 2.0}, w) for w in ("in", "out")]))
    tab = {label(r["kw"]): {"in": r["stats"]} for r in ins}
    for r in rest:
        tab[label(r["kw"])][r["where"]] = r["stats"]
    f = lambda s: f"{s.get('trades', 0):4d} {str(s.get('profit_factor')):>5s} {s.get('pts_per_trade', 0):+5.1f} {s.get('net_inr', 0):+8,}"
    print("SEPARATE INTRADAY ENGINE | US session 18:00-22:30 entries, flat 23:15, EIA guard | 1 CRUDEOILM lot, costs incl.")
    print("PROXY = Dukascopy WTI x FRED USD/INR (VWAP = TWAP, no volume); REAL = MCX CRUDEOILM with true VWAP")
    print(f"{'variant':44s} {'PROXY 21-23 n PF pts net':>27s} | {'PROXY 24-26':>27s} | {'REAL Aug-Nov 26':>27s}")
    for k, v in tab.items():
        mark = "  <= chosen" if k == label(chosen) else ""
        print(f"{k:44s} {f(v['in']):>27s} | {f(v.get('out', {})):>27s} | {f(v.get('real', {})):>27s}{mark}")
    print(f"\nchosen on 2021-23: {label(chosen)}")
    print("neighbours (small changes):")
    for r in nres:
        print(f"   {label(r['kw']):70s} {r['where']:3s} {f(r['stats'])}")
    for r in slip:
        print(f"   double slippage {r['where']:3s} {f(r['stats'])}")
    px = bt.Series(_D_load(a.proxy), 15)
    out_tr = next(r["trades"] for r in rest if r["kw"] == chosen and r["where"] == "out")
    in_tr = next(r["trades"] for r in ins if r["kw"] == chosen)
    for nm, tr in (("2021-23", in_tr), ("2024-26", out_tr)):
        exs = excursions(tr, px.rows5, px.bars)
        if exs:
            print(f"   edge ratio PROXY {nm}: " + str({h: round(mean(x.get(f'mfe_{h}', 0) for x in exs) / max(1e-9, mean(x.get(f'mae_{h}', 0) for x in exs)), 2) for h in (4, 16)}))
    json.dump({"label": "SEPARATE INTRADAY ENGINE research (PROXY + REAL)", "chosen": label(chosen), "table": tab,
               "neighbours": [{"kw": r["kw"], "where": r["where"], "stats": r["stats"]} for r in nres],
               "double_slippage": [{"where": r["where"], "stats": r["stats"]} for r in slip]}, open(a.out, "w"), indent=1, default=str)
    print(f"Written {a.out}")


def _D_load(p):
    return bt.load5(p)


if __name__ == "__main__":
    main()
