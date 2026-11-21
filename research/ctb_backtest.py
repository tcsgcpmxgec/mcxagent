"""Backtest of *The Candlestick Trading Bible* (CTB) decision engine (`ctb.decision`).

Calls the exact same `ctb.decision.on_bar` and `ctb.decision.on_price` functions used by the
live standalone book (`ctb.live`), with realistic MCX round-trip costs (`core.costs`) and
1-point slippage per side.

Supports:
  - Real stored MCX 5-minute history (`CRUDEOILM26NOVFUT.parquet` + `CRUDEOILM26DECFUT.parquet`)
  - PROXY 15-minute WTI*USDINR history (`PROXY_WTI_INR_15minute.parquet`, explicitly labelled PROXY)

Run:
  python3 -m research.ctb_backtest --hist ~/hist --out research/results/ctb_backtest.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, time
import json
import os
from typing import Any, Sequence

from cmv.bars import Bar, daily, from_rows, resample
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from ctb import decision as dec_mod
from ctb.config import CtbConfig
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows

SLIP = 1.0
SYMBOL = "CRUDEOILM"


def _daily_from_15m(bars15: Sequence[Bar]) -> list[Bar]:
    days: dict[date, list[Bar]] = {}
    for b in bars15:
        days.setdefault(b.start.date(), []).append(b)
    out: list[Bar] = []
    for d in sorted(days):
        g = days[d]
        start = g[0].start.replace(hour=9, minute=0, second=0, microsecond=0)
        out.append(Bar(start, g[0].o, max(x.h for x in g), min(x.l for x in g), g[-1].c, 24 * 60))
    return out


def _load_proxy_15m(path: str, start: date | None = None, end: date | None = None) -> list[Bar]:
    import pandas as pd
    df = pd.read_parquet(path)
    if start is not None:
        df = df[df["timestamp"].dt.date >= start]
    if end is not None:
        df = df[df["timestamp"].dt.date <= end]
    rows = df[["timestamp", "open", "high", "low", "close"]].to_dict(orient="records")
    return from_rows(rows, 15)


def run_backtest(
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    cfg: CtbConfig,
    *,
    start: date,
    end: date,
    symbol: str = SYMBOL,
) -> dict[str, Any]:
    """Simulate bar-by-bar execution using `ctb.decision.on_bar` and `ctb.decision.on_price`."""
    mult = float(get_multiplier(symbol))
    equity = cfg.capital_inr
    trades: list[dict[str, Any]] = []
    pos: dec_mod.OpenTrade | None = None
    pos_opened_at: str = ""
    pos_meta: dict[str, Any] = {}
    cur_day: date | None = None
    trades_by_side: dict[str, int] = {"LONG": 0, "SHORT": 0}
    last_exit_idx = -999
    flatten_t = dec_mod._hm(cfg.flatten_at)

    # Index daily bars strictly by date for O(1) prefix lookup without look-ahead
    daily_idx = 0
    window_bars: list[Bar] = []

    def close_pos(exit_px: float, when: Any, reason: str) -> None:
        nonlocal pos, equity, last_exit_idx
        assert pos is not None
        sgn = 1.0 if pos.side == "LONG" else -1.0
        fill = exit_px - sgn * SLIP
        pts = sgn * (fill - pos.entry)
        gross = pts * mult * pos.lots
        cost = round_trip_cost_inr(side=pos.side, entry=pos.entry, exit=fill, multiplier=mult, lots=pos.lots)
        net = gross - cost
        equity += net
        trades.append({
            "opened": pos_opened_at,
            "closed": f"{when:%Y-%m-%d %H:%M}",
            "date": str(when.date()),
            "side": pos.side,
            "pattern": pos.pattern,
            "lots": pos.lots,
            "entry": round(pos.entry, 2),
            "stop": round(pos.stop, 2),
            "target": round(pos.target, 2),
            "exit": round(fill, 2),
            "pts": round(pts, 1),
            "gross_inr": round(gross, 1),
            "cost_inr": round(cost, 1),
            "net_inr": round(net, 1),
            "reason": reason,
            **pos_meta,
        })
        pos = None

    for i, b in enumerate(bars15):
        window_bars.append(b)
        d = b.start.date()
        t = b.end
        if d != cur_day:
            cur_day = d
            trades_by_side = {"LONG": 0, "SHORT": 0}
        while daily_idx < len(daily_bars) and daily_bars[daily_idx].start.date() < d:
            daily_idx += 1

        if d < start or d > end:
            continue

        # 1. Manage open trade intra-bar (conservative order: stop checked before target)
        if pos is not None:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            stop_hit = (sgn > 0 and b.l <= pos.stop) or (sgn < 0 and b.h >= pos.stop)
            tgt_hit = pos.target > 0 and ((sgn > 0 and b.h >= pos.target) or (sgn < 0 and b.l <= pos.target))
            if stop_hit:
                px = min(b.o, pos.stop) if sgn > 0 else max(b.o, pos.stop)
                close_pos(px, t, "STOP")
                last_exit_idx = i
            elif tgt_hit:
                px = max(b.o, pos.target) if sgn > 0 else min(b.o, pos.target)
                close_pos(px, t, "TARGET")
                last_exit_idx = i
            elif t.time() >= flatten_t:
                close_pos(b.c, t, "FLATTEN")
                last_exit_idx = i
            else:
                # Update peak / optional breakeven / optional trail via the same on_price function
                fav_px = b.h if sgn > 0 else b.l
                _hit, _why, new_stop = dec_mod.on_price(pos, fav_px, cfg)
                new_peak = max(pos.peak, b.h) if sgn > 0 else min(pos.peak, b.l)
                if new_stop is not None:
                    be_flag = pos.be_moved or abs(new_stop - pos.entry) < 1e-6
                    pos = replace(pos, stop=new_stop, peak=new_peak, be_moved=be_flag)
                else:
                    pos = replace(pos, peak=new_peak)

        # 2. Evaluate closed bar with ctb.decision.on_bar
        # Pass rolling slice (last 180 closed bars = ~3 sessions, plenty for 1H + EMA21 + wick clusters)
        slice_bars = window_bars[-180:]
        dec = dec_mod.on_bar(
            slice_bars,
            daily_bars[:daily_idx],
            pos,
            t,
            cfg,
            symbol=symbol,
            capital=max(equity, 1000.0),
            trades_today_by_side=trades_by_side,
            bars_since_last_exit=i - last_exit_idx,
        )
        if dec.action == "EXIT" and pos is not None:
            close_pos(b.c, t, "SWEEP_EXIT")
            last_exit_idx = i
        elif dec.action == "HOLD" and pos is not None and dec.stop > 0:
            sgn = 1.0 if pos.side == "LONG" else -1.0
            if sgn * (dec.stop - pos.stop) > 0:
                pos = replace(pos, stop=dec.stop)
        elif dec.action == "ENTER" and pos is None:
            sgn = 1.0 if dec.side == "LONG" else -1.0
            fill_entry = round(b.c + sgn * SLIP, 2)
            # Keep structural stop/target anchored to price levels (slippage shifts effective risk slightly)
            risk_pts = max(1.0, sgn * (fill_entry - dec.stop))
            pos = dec_mod.OpenTrade(
                side=dec.side,
                entry=fill_entry,
                stop=dec.stop,
                target=dec.target,
                lots=dec.lots,
                atr=dec.atr,
                pattern=dec.pattern,
                risk_points=risk_pts,
                peak=fill_entry,
            )
            pos_opened_at = f"{t:%Y-%m-%d %H:%M}"
            pos_meta = {
                "regime": dec.regime,
                "stage": dec.stage,
                "htf_bias": dec.htf_bias,
                "rr_planned": dec.rr,
                "confluence": list(dec.confluence),
            }
            trades_by_side[dec.side] = trades_by_side.get(dec.side, 0) + 1

    # Close any residual open trade on the last bar
    if pos is not None and bars15:
        close_pos(bars15[-1].c, bars15[-1].end, "END_OF_DATA")

    return summarize(trades, start, end, cfg.capital_inr)


def summarize(trades: list[dict[str, Any]], start: date, end: date, capital: float) -> dict[str, Any]:
    def _stats(ts: list[dict[str, Any]]) -> dict[str, Any]:
        if not ts:
            return {"trades": 0, "wins": 0, "win_rate": 0.0, "gross_inr": 0.0, "net_inr": 0.0,
                    "pts_sum": 0.0, "pf": 0.0, "max_dd_inr": 0.0, "avg_net_inr": 0.0}
        wins = [t for t in ts if t["net_inr"] > 0]
        losses = [t for t in ts if t["net_inr"] <= 0]
        gp = sum(t["net_inr"] for t in wins)
        gl = abs(sum(t["net_inr"] for t in losses))
        eq = peak = 0.0
        max_dd = 0.0
        for t in ts:
            eq += t["net_inr"]
            peak = max(peak, eq)
            max_dd = max(max_dd, peak - eq)
        net = sum(t["net_inr"] for t in ts)
        gross = sum(t["gross_inr"] for t in ts)
        pts = sum(t["pts"] for t in ts)
        return {
            "trades": len(ts),
            "wins": len(wins),
            "win_rate": round(100.0 * len(wins) / len(ts), 1),
            "gross_inr": round(gross, 1),
            "net_inr": round(net, 1),
            "pts_sum": round(pts, 1),
            "pf": round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0),
            "max_dd_inr": round(max_dd, 1),
            "avg_net_inr": round(net / len(ts), 1),
        }

    # Split-half by calendar midpoint
    mid_ord = (start.toordinal() + end.toordinal()) // 2
    mid_str = str(date.fromordinal(mid_ord))
    h1 = [t for t in trades if t["date"] <= mid_str]
    h2 = [t for t in trades if t["date"] > mid_str]

    by_pattern: dict[str, dict[str, Any]] = {}
    for pat in sorted({t["pattern"] for t in trades}):
        by_pattern[pat] = _stats([t for t in trades if t["pattern"] == pat])

    by_reason: dict[str, int] = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1

    return {
        "period": f"{start}..{end}",
        "mid": mid_str,
        "capital_inr": capital,
        "overall": _stats(trades),
        "h1": _stats(h1),
        "h2": _stats(h2),
        "by_pattern": by_pattern,
        "exits": by_reason,
        "trades": trades,
    }


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Backtest the Candlestick Trading Bible (CTB) engine")
    ap.add_argument("--hist", required=True, help="Directory with MCX and/or PROXY parquet files")
    ap.add_argument("--out", default="", help="Optional JSON output path")
    ap.add_argument("--proxy", action="store_true", help="Also run on PROXY_WTI_INR_15minute.parquet")
    args = ap.parse_args(argv)

    nov = os.path.join(args.hist, "CRUDEOILM26NOVFUT.parquet")
    dec = os.path.join(args.hist, "CRUDEOILM26DECFUT.parquet")
    rows = stitched_rows(bt.load5(nov), bt.load5(dec))
    bars15 = resample(rows, 15)
    daily_b = daily(rows)
    mcx_start = date(2026, 8, 10)
    mcx_end = bars15[-1].start.date()

    variants = {
        "default_book": CtbConfig(),
        "engulf_fakey": CtbConfig(allow_pin_bar=False, allow_inside_break=False),
        "unconf_pin": CtbConfig(pin_confirm=False),
        "be_at_1R": CtbConfig(breakeven_r=1.0),
        "rr_2_0": CtbConfig(min_rr=2.0, default_rr=2.0),
        "rr_3_0": CtbConfig(min_rr=2.0, default_rr=3.0),
        "trend_only": CtbConfig(allow_range_trades=False),
        "conf_3": CtbConfig(min_confluence=3),
        "pin_only": CtbConfig(allow_engulfing=False, allow_inside_break=False, allow_inside_fakey=False),
        "engulf_only": CtbConfig(allow_pin_bar=False, allow_inside_break=False, allow_inside_fakey=False),
        "inside_only": CtbConfig(allow_pin_bar=False, allow_engulfing=False),
    }

    report: dict[str, Any] = {"mcx_real": {}, "nov17_20_trades": [], "proxy": {}}
    print(f"=== REAL MCX STITCHED ({mcx_start} .. {mcx_end}, {len(bars15)} 15m bars) ===")
    for name, cfg in variants.items():
        res = run_backtest(bars15, daily_b, cfg, start=mcx_start, end=mcx_end)
        o, h1, h2 = res["overall"], res["h1"], res["h2"]
        print(
            f"{name:14s} | n={o['trades']:3d} win={o['win_rate']:4.1f}% "
            f"net=Rs {o['net_inr']:+8.0f} (gross {o['gross_inr']:+8.0f}) pf={o['pf']:4.2f} "
            f"dd=Rs {o['max_dd_inr']:6.0f} | H1={h1['net_inr']:+7.0f} ({h1['trades']}) "
            f"H2={h2['net_inr']:+7.0f} ({h2['trades']})"
        )
        report["mcx_real"][name] = {k: v for k, v in res.items() if k != "trades"}
        if name == "default_book":
            print("  by_pattern:", res["by_pattern"])
            print("  exits:", res["exits"])
            nov_trades = [t for t in res["trades"] if "2026-11-17" <= t["date"] <= "2026-11-20"]
            report["nov17_20_trades"] = nov_trades
            print(f"  17-20 Nov trades ({len(nov_trades)}):")
            for t in nov_trades:
                print(
                    f"    {t['opened']} {t['side']:5s} {t['pattern']:12s} @{t['entry']} "
                    f"sl={t['stop']} tgt={t['target']} -> {t['exit']} ({t['reason']}) "
                    f"pts={t['pts']:+.1f} net=Rs {t['net_inr']:+.0f} [{t['regime']}/{t['stage']} {','.join(t['confluence'])}]"
                )

    proxy_path = os.path.join(args.hist, "PROXY_WTI_INR_15minute.parquet")
    if args.proxy and os.path.exists(proxy_path):
        print("\n=== PROXY (Dukascopy WTI x FRED USDINR — NOT MCX) ===")
        for label, p_start, p_end in [
            ("PROXY_6m_2026", date(2026, 5, 1), date(2026, 11, 16)),
            ("PROXY_1y", date(2025, 11, 16), date(2026, 11, 16)),
        ]:
            # Load 30 extra warmup days before p_start
            warm_start = date.fromordinal(p_start.toordinal() - 35)
            pb = _load_proxy_15m(proxy_path, start=warm_start, end=p_end)
            pd_bars = _daily_from_15m(pb)
            for vname in ("default_book", "engulf_fakey", "be_at_1R", "trend_only"):
                res = run_backtest(pb, pd_bars, variants[vname], start=p_start, end=p_end)
                o, h1, h2 = res["overall"], res["h1"], res["h2"]
                print(
                    f"{label:15s} {vname:13s} | n={o['trades']:4d} win={o['win_rate']:4.1f}% "
                    f"net=Rs {o['net_inr']:+9.0f} pf={o['pf']:4.2f} dd=Rs {o['max_dd_inr']:7.0f} | "
                    f"H1={h1['net_inr']:+8.0f} H2={h2['net_inr']:+8.0f}"
                )
                report["proxy"][f"{label}_{vname}"] = {k: v for k, v in res.items() if k != "trades"}

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w") as f:
            json.dump(report, f, indent=2)
        print(f"\nSaved report -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
