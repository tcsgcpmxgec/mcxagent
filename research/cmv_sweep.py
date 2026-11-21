"""CMV with non-conflicting equal-liquidity open-trade protection vs CMV as it is.

Research only: all switches default OFF (CMV_LIQ_EXIT=false, CMV_LIQ_TIGHTEN=false) and nothing live changes.
Neither switch ever alters, delays, or vetoes an entry — every flat-bar decision is 100% identical to baseline CMV.
They only act while a CMV position is already open, when a closed 15m candle completes an opposite equal-highs/lows
sweep-and-reclaim (a failed breakout / trap):
  liq_exit     close the open position at the reclaim bar's close instead of riding to the full 2 ATR stop.
  liq_tighten  gentler: tuck the stop 1 pt behind the reclaim bar's extreme (never loosening the existing stop),
               so genuine trend continuations stay alive while traps stop out much tighter than 2 ATR.

Report per variant: trades, net Rs, halves (H1/H2), max drawdown, and trade-by-trade difference vs CMV as it is.
Verdict matches the repo standard: >= 20 trades, more net overall, better in each half, no deeper drawdown.
Small samples are flagged plainly.

Runs (Cloud Shell):
  python3 -m research.cmv_sweep --hist ~/hist --out research/results/cmv_sweep.json
Local smoke check on the 5 real MCX sessions saved in the repo (13-19 Nov 2026, far too few to judge):
  python3 -m research.cmv_sweep --local --out /tmp/cmv_sweep.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, datetime, time
import json
import os
from typing import Any, Sequence

from cmv import decision
from cmv.bars import Bar, daily, resample
from cmv.config import CmvConfig
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research.ctb_backtest import _daily_from_15m, _load_proxy_15m
from research.ctb_sweep import load_local_15m

SLIP = 1.0
FLATTEN = time(23, 15)
CAPITAL = 20000.0
MAX_RISK_FRACTION = 0.05

VARIANTS: dict[str, dict[str, Any]] = {
    "cmv as it is": {},
    "cmv + liq_exit": {"liq_exit": True},
    "cmv + liq_tighten": {"liq_tighten": True},
}


def summarize_trades(trades: list[dict[str, Any]], start: date, end: date) -> dict[str, Any]:
    def _stats(ts: list[dict[str, Any]]) -> dict[str, Any]:
        if not ts:
            return {"trades": 0, "wins": 0, "win_rate": 0.0, "net_inr": 0.0, "pts_sum": 0.0, "max_dd_inr": 0.0}
        wins = [t for t in ts if t["net_inr"] > 0]
        eq = peak = max_dd = 0.0
        for t in ts:
            eq += t["net_inr"]
            peak = max(peak, eq)
            max_dd = max(max_dd, peak - eq)
        return {
            "trades": len(ts),
            "wins": len(wins),
            "win_rate": round(100.0 * len(wins) / len(ts), 1),
            "net_inr": round(sum(t["net_inr"] for t in ts), 1),
            "pts_sum": round(sum(t["pts"] for t in ts), 1),
            "max_dd_inr": round(max_dd, 1),
        }

    mid_str = str(date.fromordinal((start.toordinal() + end.toordinal()) // 2))
    h1 = [t for t in trades if t["closed"][:10] <= mid_str]
    h2 = [t for t in trades if t["closed"][:10] > mid_str]
    return {"period": f"{start}..{end}", "mid": mid_str, "overall": _stats(trades), "h1": _stats(h1), "h2": _stats(h2),
            "trades": trades}


def run_cmv_15m(
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    cfg: CmvConfig,
    *,
    start: date,
    end: date,
    capital: float = CAPITAL,
) -> dict[str, Any]:
    """Simulate CMV bar-by-bar on 15m candles using the exact ``cmv.decision`` functions."""
    mult = float(get_multiplier(cfg.symbol))
    equity = capital
    pos: decision.OpenTrade | None = None
    trades: list[dict[str, Any]] = []
    daily_idx = 0

    def close_pos(p: decision.OpenTrade, px: float, t: datetime, why: str) -> float:
        sgn = 1.0 if p.side == "LONG" else -1.0
        pts = sgn * (px - p.entry)
        cost = round_trip_cost_inr(side=p.side, entry=p.entry, exit=px, multiplier=mult, lots=p.lots)
        net = pts * mult * p.lots - cost
        trades.append({
            "opened": f"{p.opened_at:%Y-%m-%d %H:%M}",
            "closed": f"{t:%Y-%m-%d %H:%M}",
            "side": p.side,
            "lots": p.lots,
            "entry": round(p.entry, 2),
            "stop": round(p.stop, 2),
            "exit": round(px, 2),
            "pts": round(pts, 1),
            "net_inr": round(net, 1),
            "exit_reason": why,
        })
        return net

    for i, b in enumerate(bars15):
        d = b.start.date()
        while daily_idx < len(daily_bars) and daily_bars[daily_idx].start.date() < d:
            daily_idx += 1
        if d < start or d > end:
            continue

        # 1) Open position: conservative order (gap stop -> intra-bar stop -> trail -> 23:15 flatten)
        if pos is not None:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            exit_px, why = None, ""
            if sgn * (b.o - pos.stop) <= 0:
                exit_px, why = b.o - sgn * SLIP, "stop (gap)"
            else:
                hit, _, _ = decision.on_price(pos, b.l if sgn > 0 else b.h, cfg)
                if hit:
                    exit_px, why = pos.stop - sgn * SLIP, "stop/trail"
                else:
                    decision.on_price(pos, b.h if sgn > 0 else b.l, cfg)
            if exit_px is None and b.end.time() >= FLATTEN:
                exit_px, why = b.c - sgn * SLIP, "23:15 flatten"
            if exit_px is not None:
                equity += close_pos(pos, exit_px, b.end, why)
                pos = None
                if b.end.time() >= FLATTEN:
                    continue

        if b.end.time() >= FLATTEN:
            continue

        # 2) Closed 15m bar decision
        window = list(bars15[max(0, i + 1 - bt.WINDOW):i + 1])
        dec = decision.on_bar(
            now=b.end,
            bars=window,
            days=list(daily_bars[:daily_idx]),
            spreads=[],
            m1_closes=[],
            days_between=None,
            position=pos,
            daily_spreads=[],
            capital=max(equity, 1000.0),
            max_risk_fraction=MAX_RISK_FRACTION,
            blocked_by_limits="",
            cfg=cfg,
        )
        if dec.action == "EXIT" and pos is not None:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            equity += close_pos(pos, b.c - sgn * SLIP, b.end, dec.reason.split(":")[0])
            pos = None
        elif dec.action == "HOLD" and pos is not None and dec.stop > 0 and dec.context.get("liq_tighten_stop"):
            sgn = 1.0 if pos.side == "LONG" else -1.0
            if sgn * (dec.stop - pos.stop) > 0:
                pos.stop = dec.stop
        elif dec.action == "ENTER" and pos is None:
            sgn = 1.0 if dec.side == "LONG" else -1.0
            entry = round(b.c + sgn * SLIP, 2)
            stop = round(entry - sgn * abs(b.c - dec.stop), 2)
            pos = decision.OpenTrade(dec.side, entry, stop, entry, dec.lots, float(dec.context["atr"]), b.end,
                                     initial_lots=dec.lots)

    if pos is not None and bars15:
        sgn = 1.0 if pos.side == "LONG" else -1.0
        equity += close_pos(pos, bars15[-1].c - sgn * SLIP, bars15[-1].end, "end of data")

    return summarize_trades(trades, start, end)


def trade_diff(base: list[dict[str, Any]], cand: list[dict[str, Any]]) -> dict[str, Any]:
    """Trade-by-trade diff against CMV as it is, keyed by (opened, side)."""
    k = lambda t: (t["opened"], t["side"])  # noqa: E731
    b, c = {k(t): t for t in base}, {k(t): t for t in cand}
    same = [x for x in b if x in c and all(b[x].get(f) == c[x].get(f) for f in ("exit", "exit_reason", "lots", "net_inr"))]
    changed = [x for x in b if x in c and x not in same]
    row = lambda t: {f: t.get(f) for f in ("opened", "closed", "side", "lots", "entry", "stop", "exit",  # noqa: E731
                                           "exit_reason", "pts", "net_inr")}
    return {
        "same": len(same),
        "added": [row(c[x]) for x in c if x not in b],
        "removed": [row(b[x]) for x in b if x not in c],
        "changed": [{"before": row(b[x]), "after": row(c[x])} for x in changed],
    }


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


def compare_15m(
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    base_cfg: CmvConfig,
    start: date,
    end: date,
    variants: dict[str, dict[str, Any]] = VARIANTS,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    base = None
    for name, kw in variants.items():
        res = run_cmv_15m(bars15, daily_bars, replace(base_cfg, **kw), start=start, end=end)
        if base is None:
            base = res
            out[name] = {"switches": kw, **{k: res[k] for k in ("overall", "h1", "h2")}, "verdict": "reference",
                         "trades": res["trades"]}
            continue
        out[name] = {"switches": kw, **{k: res[k] for k in ("overall", "h1", "h2")}, "verdict": verdict(base, res),
                     "vs_cmv_as_it_is": trade_diff(base["trades"], res["trades"]), "trades": res["trades"]}
    return out


def compare_5m(
    m1: bt.Series,
    m2: bt.Series | None,
    next_m1: bt.Series | None,
    m1_expiry: date,
    m2_expiry: date | None,
    base_cfg: CmvConfig,
    start: date,
    end: date,
    variants: dict[str, dict[str, Any]] = VARIANTS,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    base = None
    for name, kw in variants.items():
        raw = bt.run(replace(base_cfg, **kw), m1, m2, next_m1, m1_expiry, m2_expiry, start, end)
        res = summarize_trades(raw["trades"], start, end)
        if base is None:
            base = res
            out[name] = {"switches": kw, **{k: res[k] for k in ("overall", "h1", "h2")}, "verdict": "reference",
                         "trades": res["trades"]}
            continue
        out[name] = {"switches": kw, **{k: res[k] for k in ("overall", "h1", "h2")}, "verdict": verdict(base, res),
                     "vs_cmv_as_it_is": trade_diff(base["trades"], res["trades"]), "trades": res["trades"]}
    return out


def _print(label: str, res: dict[str, Any]) -> None:
    print(f"\n=== {label} ===\n{'variant':18s} {'tr':>3s} {'win%':>5s} {'net Rs':>8s} {'maxDD':>7s} {'H1':>7s} {'H2':>7s} "
          f"{'same':>4s} {'+add':>4s} {'-rem':>4s} {'chg':>4s}  verdict")
    for name, r in res.items():
        o, d = r["overall"], r.get("vs_cmv_as_it_is")
        dd = (f"{d['same']:4d} {len(d['added']):4d} {len(d['removed']):4d} {len(d['changed']):4d}" if d
              else f"{'':4s} {'':4s} {'':4s} {'':4s}")
        print(f"{name:18s} {o['trades']:3d} {o['win_rate']:5.1f} {o['net_inr']:+8.0f} {o['max_dd_inr']:7.0f} "
              f"{r['h1']['net_inr']:+7.0f} {r['h2']['net_inr']:+7.0f} {dd}  {r['verdict']}")
    for name, r in res.items():
        d = r.get("vs_cmv_as_it_is")
        if not d or not (d["added"] or d["removed"] or d["changed"]):
            continue
        print(f"  {name}:")
        for t in d["added"]:
            print(f"    + {t['opened']} {t['side']:5s} @{t['entry']} -> {t['exit']} {t['exit_reason']} Rs {t['net_inr']:+.0f}")
        for t in d["removed"]:
            print(f"    - {t['opened']} {t['side']:5s} @{t['entry']} (was Rs {t['net_inr']:+.0f})")
        for x in d["changed"]:
            b, a = x["before"], x["after"]
            print(f"    ~ {b['opened']} {b['side']:5s} @{b['entry']}: exit {b['exit']} ({b['exit_reason']}) -> "
                  f"{a['exit']} ({a['exit_reason']}), Rs {b['net_inr']:+.0f} -> {a['net_inr']:+.0f}")


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI entrypoint
    ap = argparse.ArgumentParser(description="CMV equal-liquidity open-trade protection vs CMV as it is")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hist", help="directory with CRUDEOILM26NOVFUT/DECFUT parquet (and optional PROXY_WTI_INR_15minute.parquet)")
    g.add_argument("--local", action="store_true", help="the 5 real MCX sessions saved in the repo (13-19 Nov, smoke check only)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    report: dict[str, Any] = {}
    if a.local:
        bars = load_local_15m()
        days = sorted({b.start.date() for b in bars})
        print(f"LOCAL 15m candles {days[0]}..{days[-1]} ({len(days)} sessions, momentum-only 1 lot): "
              f"far too few to judge, smoke check only")
        base_cfg = CmvConfig(curve_filter=False, daily_bias=False, vol_sizing=False)
        report["local"] = compare_15m(bars, _daily_from_15m(bars), base_cfg, days[0], days[-1])
        _print("CMV LOCAL (13-19 Nov, smoke check, momentum-only 1 lot)", report["local"])
    else:
        nov = bt.load5(os.path.join(a.hist, "CRUDEOILM26NOVFUT.parquet"))
        dec = bt.load5(os.path.join(a.hist, "CRUDEOILM26DECFUT.parquet"))
        m1 = bt.Series(nov, 15)
        m2 = bt.Series(dec, 15)
        m1_exp, m2_exp = date(2026, 11, 19), date(2026, 12, 18)
        end_d = max(m1.bars[-1].start.date(), m2.bars[-1].start.date())
        # A) Momentum-only (full ~70 sessions, 1 lot, daily_bias ON as live)
        cfg_mom = CmvConfig(curve_filter=False, daily_bias=True, vol_sizing=False)
        report["mcx_real_mom_1lot"] = compare_5m(m1, m2, m2, m1_exp, m2_exp, cfg_mom, date(2026, 8, 10), end_d)
        _print(f"CMV REAL MCX momentum 1-lot (2026-08-10..{end_d})", report["mcx_real_mom_1lot"])
        # B) Momentum + vol sizing (full ~70 sessions)
        cfg_vol = CmvConfig(curve_filter=False, daily_bias=True, vol_sizing=True)
        report["mcx_real_mom_vol"] = compare_5m(m1, m2, m2, m1_exp, m2_exp, cfg_vol, date(2026, 8, 10), end_d)
        _print(f"CMV REAL MCX momentum + vol sizing (2026-08-10..{end_d})", report["mcx_real_mom_vol"])
        # C) Full CMV with curve filter (M1+M2 overlap)
        cfg_full = CmvConfig(curve_filter=True, daily_bias=True, vol_sizing=True)
        m2_start = m2.bars[0].start.date()
        report["mcx_real_full_curve"] = compare_5m(m1, m2, m2, m1_exp, m2_exp, cfg_full, m2_start, end_d)
        _print(f"CMV REAL MCX full (curve + vol sizing, {m2_start}..{end_d})", report["mcx_real_full_curve"])
        # D) Optional PROXY 6m / 1y (clearly labelled NOT MCX)
        proxy = os.path.join(a.hist, "PROXY_WTI_INR_15minute.parquet")
        if os.path.exists(proxy):
            for label, p0, p1 in (("PROXY_6m", date(2026, 5, 1), date(2026, 11, 16)),
                                  ("PROXY_1y", date(2025, 11, 16), date(2026, 11, 16))):
                pb = _load_proxy_15m(proxy, start=date.fromordinal(p0.toordinal() - 45), end=p1)
                report[label] = compare_15m(pb, _daily_from_15m(pb), cfg_mom, p0, p1)
                _print(f"CMV {label} (WTI x USD/INR, NOT MCX)", report[label])
        else:
            print(f"\n(no {proxy}: PROXY runs skipped)")
    with open(a.out, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
