"""CTB with the liquidity-sweep switches vs CTB as it is (owner, 21 Nov 2026: test only; show what the sweep changes,
trade by trade, before anything is switched on). Research only: the switches default OFF and nothing live changes.

Switches (ctb.config, env CTB_SWEEP_*; CTB_SWEEP=true turns pattern/confluence/stop on; exit/tighten are separate):
  sweep_exit        open-trade protection: exit an open CTB trade when a closed bar completes an opposite wick-cluster
                    sweep-and-reclaim (never alters entries or widens stops).
  sweep_tighten     gentler open-trade protection: tighten stop 1 pt behind the opposite sweep-reclaim bar (never loosens).
  sweep_pattern     new pattern SWEEP_RECLAIM: a candle runs through a wick cluster (>= 2 touches, CTB's own clusters)
                    and that candle or one of the next sweep_reclaim_bars closes back inside -> trade back into the
                    range; stop beyond the sweep extreme + sweep_stop_buf_atr. It then goes through CTB's whole chain
                    (stage vetoes, key level, confluence, HTF, stop width, opposing-cluster block, target / R:R, sizing).
  sweep_confluence  any CTB pattern on the side of a fresh sweep-and-reclaim gets one extra factor LIQ_SWEEP.
  sweep_stop        a stop that sits just inside a same-side cluster (< sweep_pool_near_atr) moves past it
                    (cluster edge -/+ 1 - sweep_pool_buf_atr x ATR); the stop-width and R:R checks then run on the new stop.
Targets already go to the next opposing level in CTB (ctb.levels.next_target_level): no change there.

Report per variant: trades, net Rs, halves, drawdown, and the trade-by-trade difference against CTB as it is
(added / removed / changed). Verdict as the other studies: more net, better in each half, no deeper drawdown,
>= 20 trades. Small samples are flagged.

Runs (Cloud Shell):
  python3 -m research.ctb_sweep --hist ~/hist --out research/results/ctb_sweep.json            (real MCX + PROXY if present)
  local smoke check on the candles saved in tests/ (13-19 Nov, too few to judge):
    python3 -m research.ctb_sweep --local --out /tmp/ctb_sweep.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, datetime
import json
import os
from typing import Any, Sequence

from cmv.bars import Bar, from_rows
from ctb.config import CtbConfig

LOCAL_FILES = (
    "tests/data_crude_15m_2026-11-13_17.json",      # list of rows
    "tests/data_crude_2026-11-18_5m_15m.json",      # {"15m": rows}  (18 Nov to 18:45)
    "docs/analysis/2026-11-19_15m.json",            # {"bars": [{t,o,h,l,c,...}]}  (full day)
)


def load_local_15m(paths: Sequence[str] = LOCAL_FILES) -> list[Bar]:
    """The 15m candles saved in the repo, merged into one series (13, 16, 17, 18 (part), 19 Nov 2026)."""
    rows: dict[str, dict[str, Any]] = {}
    for p in paths:
        with open(p) as fh:
            d = json.load(fh)
        if isinstance(d, dict) and "bars" in d:
            src = [{"timestamp": x["t"], "open": x["o"], "high": x["h"], "low": x["l"], "close": x["c"]} for x in d["bars"]]
        else:
            src = d["15m"] if isinstance(d, dict) else d
        for r in src:
            rows[str(r["timestamp"])] = r
    return from_rows([rows[k] for k in sorted(rows)], 15)


VARIANTS: dict[str, dict[str, Any]] = {
    "ctb as it is": {},
    "sweep exit": {"sweep_exit": True},
    "sweep tighten": {"sweep_tighten": True},
    "sweep confluence": {"sweep_confluence": True},
    "sweep conf+exit": {"sweep_confluence": True, "sweep_exit": True},
    "sweep conf+tighten": {"sweep_confluence": True, "sweep_tighten": True},
    "sweep pattern": {"sweep_pattern": True},
    "sweep stop": {"sweep_stop": True},
    "sweep all": {"sweep_pattern": True, "sweep_confluence": True, "sweep_stop": True},
}


def trade_diff(base: list[dict[str, Any]], cand: list[dict[str, Any]]) -> dict[str, Any]:
    """Trade by trade against CTB as it is, keyed by entry time and side."""
    k = lambda t: (t["opened"], t["side"])  # noqa: E731
    b, c = {k(t): t for t in base}, {k(t): t for t in cand}
    same = [x for x in b if x in c and all(b[x][f] == c[x][f] for f in ("pattern", "stop", "target", "exit", "lots"))]
    changed = [x for x in b if x in c and x not in same]
    row = lambda t: {f: t[f] for f in ("opened", "side", "pattern", "lots", "entry", "stop", "target", "exit", "reason",  # noqa: E731
                                       "net_inr")}
    return {"same": len(same),
            "added": [row(c[x]) for x in c if x not in b],
            "removed": [row(b[x]) for x in b if x not in c],
            "changed": [{"before": row(b[x]), "after": row(c[x])} for x in changed]}


def verdict(base: dict[str, Any], cand: dict[str, Any]) -> str:
    o, b = cand["overall"], base["overall"]
    why = []
    if o["trades"] < 20:
        why.append(f"only {o['trades']} trades")
    if o["net_inr"] <= b["net_inr"]:
        why.append("not more net")
    for h in ("h1", "h2"):
        if cand[h]["net_inr"] <= base[h]["net_inr"]:
            why.append(f"not better in {h}")
    if o["max_dd_inr"] > b["max_dd_inr"]:
        why.append("deeper drawdown")
    return "CONVINCING" if not why else "NOT YET: " + "; ".join(why)


def compare(bars15: Sequence[Bar], daily_bars: Sequence[Bar], start: date, end: date,
            variants: dict[str, dict[str, Any]] = VARIANTS) -> dict[str, Any]:
    from research.ctb_backtest import run_backtest
    out: dict[str, Any] = {}
    base = None
    for name, kw in variants.items():
        res = run_backtest(bars15, daily_bars, replace(CtbConfig(), **kw), start=start, end=end)
        if base is None:
            base = res
            out[name] = {"switches": kw, **{k: res[k] for k in ("overall", "h1", "h2")}, "verdict": "reference",
                         "trades": res["trades"]}
            continue
        out[name] = {"switches": kw, **{k: res[k] for k in ("overall", "h1", "h2")}, "verdict": verdict(base, res),
                     "vs_ctb_as_it_is": trade_diff(base["trades"], res["trades"]), "trades": res["trades"]}
    return out


def _print(label: str, res: dict[str, Any]) -> None:
    print(f"\n=== {label} ===\n{'variant':18s} {'tr':>3s} {'win%':>5s} {'net Rs':>8s} {'maxDD':>7s} {'H1':>7s} {'H2':>7s} "
          f"{'same':>4s} {'+add':>4s} {'-rem':>4s} {'chg':>4s}  verdict")
    for name, r in res.items():
        o, d = r["overall"], r.get("vs_ctb_as_it_is")
        dd = (f"{d['same']:4d} {len(d['added']):4d} {len(d['removed']):4d} {len(d['changed']):4d}" if d
              else f"{'':4s} {'':4s} {'':4s} {'':4s}")
        print(f"{name:18s} {o['trades']:3d} {o['win_rate']:5.1f} {o['net_inr']:+8.0f} {o['max_dd_inr']:7.0f} "
              f"{r['h1']['net_inr']:+7.0f} {r['h2']['net_inr']:+7.0f} {dd}  {r['verdict']}")
    for name, r in res.items():
        d = r.get("vs_ctb_as_it_is")
        if not d or not (d["added"] or d["removed"] or d["changed"]):
            continue
        print(f"  {name}:")
        for t in d["added"]:
            print(f"    + {t['opened']} {t['side']:5s} {t['pattern']:13s} @{t['entry']} sl {t['stop']} tgt {t['target']} "
                  f"-> {t['exit']} {t['reason']} Rs {t['net_inr']:+.0f}")
        for t in d["removed"]:
            print(f"    - {t['opened']} {t['side']:5s} {t['pattern']:13s} @{t['entry']} (was Rs {t['net_inr']:+.0f})")
        for x in d["changed"]:
            b, a = x["before"], x["after"]
            print(f"    ~ {b['opened']} {b['side']:5s} {b['pattern']:13s} stop {b['stop']} -> {a['stop']}, exit {b['exit']} "
                  f"{b['reason']} -> {a['exit']} {a['reason']}, Rs {b['net_inr']:+.0f} -> {a['net_inr']:+.0f}")


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs data
    ap = argparse.ArgumentParser(description="CTB liquidity-sweep switches vs CTB as it is")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hist", help="directory with CRUDEOILM26NOVFUT/DECFUT parquet (and PROXY_WTI_INR_15minute.parquet)")
    g.add_argument("--local", action="store_true", help="the 15m candles saved in the repo (13-19 Nov, smoke check only)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    from research.ctb_backtest import _daily_from_15m
    report: dict[str, Any] = {}
    if a.local:
        bars = load_local_15m()
        days = sorted({b.start.date() for b in bars})
        print(f"LOCAL 15m candles {days[0]}..{days[-1]} ({len(days)} sessions): far too few to judge, smoke check only")
        report["local"] = compare(bars, _daily_from_15m(bars), days[0], days[-1])
        _print("LOCAL (smoke check)", report["local"])
    else:
        from cmv.bars import daily, resample
        from research import cmv_backtest as bt
        from research.ctb_backtest import _load_proxy_15m
        from research.rule_variants import stitched_rows
        rows = stitched_rows(bt.load5(os.path.join(a.hist, "CRUDEOILM26NOVFUT.parquet")),
                             bt.load5(os.path.join(a.hist, "CRUDEOILM26DECFUT.parquet")))
        bars = resample(rows, 15)
        report["mcx_real"] = compare(bars, daily(rows), date(2026, 8, 10), bars[-1].start.date())
        _print(f"REAL MCX (stitched NOV/DEC, 2026-08-10..{bars[-1].start.date()})", report["mcx_real"])
        proxy = os.path.join(a.hist, "PROXY_WTI_INR_15minute.parquet")
        if os.path.exists(proxy):
            for label, p0, p1 in (("PROXY_6m", date(2026, 5, 1), date(2026, 11, 16)),
                                  ("PROXY_1y", date(2025, 11, 16), date(2026, 11, 16))):
                pb = _load_proxy_15m(proxy, start=date.fromordinal(p0.toordinal() - 35), end=p1)
                report[label] = compare(pb, _daily_from_15m(pb), p0, p1)
                _print(f"{label} (WTI x USD/INR, NOT MCX)", report[label])
        else:
            print(f"\n(no {proxy}: PROXY runs skipped)")
    with open(a.out, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
