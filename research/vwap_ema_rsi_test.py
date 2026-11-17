"""VWAP + 9 EMA + RSI: 4 variants picked on PROXY 2021-2023, run once on PROXY 2024-2026 and REAL MCX; checks."""
from __future__ import annotations

import argparse
from datetime import date, time
import itertools
import json
from statistics import mean

from research import cmv_backtest as bt
from research import vwap_ema_rsi as ver
from research.mae_mfe import excursions
from research.vwap_rsi import stats

P_IN, P_OUT = (date(2021, 1, 4), date(2023, 12, 31)), (date(2024, 1, 1), date(2026, 11, 16))


def main(argv=None):  # pragma: no cover - needs data
    ap = argparse.ArgumentParser()
    for k in ("proxy", "nov", "dec", "out"):
        ap.add_argument(f"--{k}", required=True)
    a = ap.parse_args(argv)
    px = bt.Series(bt.load5(a.proxy), 15)
    nov, dec = bt.load5(a.nov), bt.load5(a.dec)
    nov_s = bt.Series(nov, 15)

    def go(kw, where):
        if where == "real":
            return (ver.run(nov, first_day=date(2026, 8, 10), last_day=date(2026, 11, 11), **kw)
                    + ver.run(dec, first_day=date(2026, 11, 12), last_day=date(2026, 11, 16), **kw))
        p = P_IN if where == "in" else P_OUT
        return ver.run(px.rows5, first_day=p[0], last_day=p[1], **kw)

    f = lambda s: f"n {s.get('trades', 0):4d} win {s.get('win_pct', 0):3d}% PF {str(s.get('profit_factor')):>5s} pts/tr {s.get('pts_per_trade', 0):+5.1f} net Rs {s.get('net_inr', 0):+8,}"
    lab = lambda kw: f"from {kw['start']:%H:%M}, stop {kw['stop_atr'] or 'none'}" + "".join(
        f", {k}={v}" for k, v in kw.items() if k not in ("start", "stop_atr"))
    grid = [dict(start=s, stop_atr=st) for s, st in itertools.product((time(19, 0), time(18, 0)), (None, 1.5))]
    res = {lab(kw): {w: go(kw, w) for w in ("in", "out", "real")} for kw in grid}
    ok = {k: v for k, v in res.items() if len(v["in"]) >= 80 and stats(v["in"]).get("profit_factor")}
    chosen = max(ok, key=lambda k: stats(ok[k]["in"])["profit_factor"])
    ckw = grid[[lab(g) for g in grid].index(chosen)]
    print("VWAP + 9 EMA + RSI(14), 5m | PROXY VWAP = TWAP (no volume) | REAL MCX = true VWAP | 1 CRUDEOILM lot, costs incl.")
    for k, v in res.items():
        print(f"{k:28s}{'  <= chosen on 2021-23' if k == chosen else ''}")
        for w, nm in (("in", "PROXY 2021-23"), ("out", "PROXY 2024-26"), ("real", "REAL MCX Aug-Nov 2026")):
            print(f"   {nm:22s} {f(stats(v[w]))}")
    print("\nneighbours of the chosen variant (small changes):")
    for k, vals in (("ema_n", (7, 12)), ("rsi_lo", (35.0, 45.0)), ("rsi_exit", (70.0, 80.0))):
        for val in vals:
            kw = {**ckw, k: val}
            if k == "rsi_lo":
                kw["rsi_hi"] = 100 - val
            print(f"   {lab(kw):52s} 21-23 {f(stats(go(kw, 'in')))} | 24-26 {f(stats(go(kw, 'out')))} | REAL {f(stats(go(kw, 'real')))}")
    for w in ("in", "out", "real"):
        print(f"   double slippage {w:5s} {f(stats(go({**ckw, 'slip': 2.0}, w)))}")
    for w, ser, tr in (("PROXY 2024-26", px, res[chosen]["out"]), ("REAL", nov_s, [t for t in res[chosen]["real"] if t["day"] < "2026-11-12"])):
        ex = excursions(tr, ser.rows5, ser.bars)
        if ex:
            print(f"   edge ratio {w}: " + str({h: round(mean(x.get(f'mfe_{h}', 0) for x in ex) / max(1e-9, mean(x.get(f'mae_{h}', 0) for x in ex)), 2) for h in (4, 16)}))
    all_t = go(ckw, "in") + go(ckw, "out")
    by = {}
    for t in all_t:
        by.setdefault(t["day"][:4], []).append(t)
    print("   by year (PROXY):", {y: (len(v), stats(v)["profit_factor"], stats(v)["net_inr"]) for y, v in sorted(by.items())})
    ex_r = {}
    for t in res[chosen]["real"]:
        ex_r[t["exit_reason"].split(" ")[0]] = ex_r.get(t["exit_reason"].split(" ")[0], 0) + 1
    print("   REAL exit reasons:", ex_r, "| trades per REAL session:", round(len(res[chosen]["real"]) / 62, 2))
    json.dump({"label": "VWAP+9EMA+RSI research (PROXY TWAP / REAL VWAP)", "chosen": chosen,
               "results": {k: {w: stats(t) for w, t in v.items()} for k, v in res.items()}}, open(a.out, "w"), indent=1)
    print(f"Written {a.out}")


if __name__ == "__main__":
    main()
