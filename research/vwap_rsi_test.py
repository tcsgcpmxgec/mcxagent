"""Run the VWAP + RSI variants: pick on PROXY 2021-2023, run once on PROXY 2024-2026 and on REAL MCX (Aug-Nov 2026)."""
from __future__ import annotations

import argparse
from datetime import date, time
import itertools
import json

from research import cmv_backtest as bt
from research import vwap_rsi as vr
from research.mae_mfe import excursions
from statistics import mean


def edge(trades, series):
    ex = excursions(trades, series.rows5, series.bars) if trades else []
    return {h: round(mean(x.get(f"mfe_{h}", 0) for x in ex) / max(1e-9, mean(x.get(f"mae_{h}", 0) for x in ex)), 2)
            for h in (4, 16)} if ex else {}


def main(argv=None):  # pragma: no cover - needs data
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", required=True)
    ap.add_argument("--nov", required=True)
    ap.add_argument("--dec", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    px = bt.Series(bt.load5(a.proxy), 15)
    nov, dec = bt.Series(bt.load5(a.nov), 15), bt.Series(bt.load5(a.dec), 15)
    variants = [dict(start=s, tf=tf, exit=ex) for s, tf, ex in itertools.product((time(18, 30), time(19, 30)), (5, 15), ("target2R", "vwap_trail"))]
    label = lambda v: f"from {v['start']:%H:%M}, {v['tf']}m entry, {v['exit']}"
    res = {}
    for v in variants:
        kw = dict(entry_tf=v["tf"], start=v["start"], exit_mode=v["exit"])
        ins = vr.run(px.rows5, first_day=date(2021, 1, 4), last_day=date(2023, 12, 31), **kw)
        out = vr.run(px.rows5, first_day=date(2024, 1, 1), last_day=date(2026, 11, 16), **kw)
        real = (vr.run(nov.rows5, first_day=date(2026, 8, 10), last_day=date(2026, 11, 11), **kw)
                + vr.run(dec.rows5, first_day=date(2026, 11, 12), last_day=date(2026, 11, 16), **kw))
        res[label(v)] = {"v": v, "in": vr.stats(ins), "out": vr.stats(out), "real": vr.stats(real),
                         "_t": (ins, out, real)}
    ok = {k: r for k, r in res.items() if (r["in"].get("trades") or 0) >= 80 and r["in"].get("profit_factor")}
    chosen = max(ok, key=lambda k: ok[k]["in"]["profit_factor"]) if ok else None
    print("VWAP + RSI evening pullback | PROXY uses TWAP (no volume), REAL MCX uses true VWAP | 1 CRUDEOILM lot, costs incl.")
    print(f"{'variant':38s} {'PROXY 2021-23: n PF pts/tr net':>34s} | {'PROXY 2024-26':>30s} | {'REAL MCX Aug-Nov 2026':>30s}")
    f = lambda s: f"{s.get('trades',0):4d} {str(s.get('profit_factor')):>5s} {s.get('pts_per_trade',0):+5.1f} {s.get('net_inr',0):+8,}"
    for k, r in res.items():
        print(f"{k:38s} {f(r['in']):>34s} | {f(r['out']):>30s} | {f(r['real']):>30s}{'  <= chosen on 2021-23' if k == chosen else ''}")
    if chosen:
        ins, out, real = res[chosen]["_t"]
        print(f"\nchosen: {chosen}")
        for name, s in (("PROXY 2021-23", res[chosen]["in"]), ("PROXY 2024-26", res[chosen]["out"]), ("REAL MCX", res[chosen]["real"])):
            print(f"  {name:14s} {s}")
        print(f"  edge ratio (MFE/MAE in ATR after 4/16 15m bars): PROXY 21-23 {edge(ins, px)} | 24-26 {edge(out, px)} | "
              f"REAL {edge([t for t in real if t['opened'] < '2026-11-12'], nov)}")
        for per, (fd, ld) in (("2021-23", (date(2021, 1, 4), date(2023, 12, 31))), ("2024-26", (date(2024, 1, 1), date(2026, 11, 16)))):
            v = res[chosen]["v"]
            s2 = vr.stats(vr.run(px.rows5, entry_tf=v["tf"], start=v["start"], exit_mode=v["exit"], first_day=fd, last_day=ld, slip=2.0))
            print(f"  double slippage PROXY {per}: {s2}")
    for r in res.values():
        r.pop("_t")
        r["v"] = {k: str(x) for k, x in r["v"].items()}
    json.dump({"label": "VWAP+RSI research (PROXY uses TWAP; REAL uses VWAP)", "chosen": chosen, "results": res},
              open(a.out, "w"), indent=1, default=str)
    print(f"Written {a.out}")


if __name__ == "__main__":
    main()
