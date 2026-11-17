"""Backtest of fixes for the two 17 Nov 2026 CMV misses. Research only; nothing here changes the live engine.

17 Nov: (1) the 09:30 SHORT (7882, ATR 33) missed T1 (1 ATR = 7849) by 2 pts (low 7851) and was stopped at 7949;
it entered 5 ATR below the 15m MA20, after a gap down. (2) The 7851 -> 8072 rally was never traded: the 15m trend
(close > MA20 > MA60) turned UP only at 19:45 and the daily 5/20 bias (DOWN) blocked it anyway.

Variants (each against the live settings, same data, fills and costs as research.rule_variants):
  stretchK      no entry when the close is more than K ATR from the 15m MA20 (entering after the move)
  tA/B/C        staged targets A/B/C ATR instead of 1/2/3
  revK          SESSION REVERSAL entry, used only when the normal rules give no trend: price has come K ATR off
                today's low (high), closes above (below) today's session average and the 8-bar high (low), and MA20 is
                rising (falling) over 4 bars. Ignores MA60 and the daily bias. Exits as usual (stop, trail, targets).
  revK_1lot     the same, reversal trades sized at 1 lot
  +flip         an open position is closed when a reversal signal fires against it (the next bar may then reverse)
Verdict: research.cmv_backtest.verdict (more net overall AND in each half, no deeper drawdown, >= 20 trades).

Run:  python3 -m research.reversal_variants --hist DIR --out research/results/reversal_variants.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, timedelta
import json
from typing import Any, Callable

from cmv import decision, momentum as momentum_mod
from cmv.bars import atr
from research import cmv_backtest as bt
from research.rule_variants import DEC_EXP, LIVE_CMV, NOV_EXP, day_net, stitched_rows

REV_TAG = "REVERSAL"


def reversal_signal(bars, cfg, k: float) -> tuple[str, bool, str]:
    """(UP/DOWN/NONE, breakout, reason) for the session-reversal rule (see module doc)."""
    if len(bars) < max(cfg.ma_fast + 4, cfg.breakout_n + 1, cfg.atr_len + 1):
        return "NONE", False, ""
    today = [b for b in bars if b.start.date() == bars[-1].start.date()]
    if len(today) < 3:
        return "NONE", False, ""
    a = atr(bars, cfg.atr_len)
    if a <= 0:
        return "NONE", False, ""
    closes = [b.c for b in bars]
    f = sum(closes[-cfg.ma_fast:]) / cfg.ma_fast
    f4 = sum(closes[-cfg.ma_fast - 4:-4]) / cfg.ma_fast
    twap = sum((b.h + b.l + b.c) / 3 for b in today) / len(today)
    lo, hi = min(b.l for b in today), max(b.h for b in today)
    prev = bars[-cfg.breakout_n - 1:-1]
    phi, plo = max(b.h for b in prev), min(b.l for b in prev)
    c = closes[-1]
    if c - lo >= k * a and c > twap and c > phi and f > f4:
        return "UP", True, f"{REV_TAG} up: {c:.0f} is {(c - lo) / a:.1f} ATR off today's low {lo:.0f}, above avg {twap:.0f} and the {cfg.breakout_n}-bar high {phi:.0f}"
    if hi - c >= k * a and c < twap and c < plo and f < f4:
        return "DOWN", True, f"{REV_TAG} down: {c:.0f} is {(hi - c) / a:.1f} ATR off today's high {hi:.0f}, below avg {twap:.0f} and the {cfg.breakout_n}-bar low {plo:.0f}"
    return "NONE", False, ""


def make_evaluate(orig: Callable[..., Any], k: float) -> Callable[..., Any]:
    def evaluate(bars, days, cfg):
        base = orig(bars, days, cfg)
        if base.trend != "NONE":
            return base
        st, brk, why = reversal_signal(bars, cfg, k)
        if st == "NONE":
            return base
        return momentum_mod.Momentum(st, brk, base.strength, why, base.ma_fast, base.ma_slow, base.daily)
    return evaluate


def make_on_bar(orig: Callable[..., Any], *, stretch: float, one_lot: bool, flip_k: float) -> Callable[..., Any]:
    def on_bar(**kw):
        cfg, bars, pos = kw["cfg"], kw["bars"], kw["position"]
        if flip_k and pos is not None:
            st, _, why = reversal_signal(bars, cfg, flip_k)
            if st == ("DOWN" if pos.side == "LONG" else "UP"):
                return decision.Decision("EXIT", pos.side, "reversal against the position: " + why, context={})
        dec = orig(**kw)
        if dec.action != "ENTER":
            return dec
        if stretch:
            a = atr(bars, cfg.atr_len)
            f = sum(b.c for b in bars[-cfg.ma_fast:]) / cfg.ma_fast
            if a > 0 and abs(bars[-1].c - f) > stretch * a:
                return decision.Decision("NONE", dec.side, f"stretched: {abs(bars[-1].c - f) / a:.1f} ATR from MA20",
                                         context=dec.context)
        if one_lot and str(dec.context.get("momentum_reason", "")).startswith(REV_TAG):
            return replace(dec, lots=1)
        return dec
    return on_bar


def variants() -> dict[str, dict[str, Any]]:
    v: dict[str, dict[str, Any]] = {}
    for s in (3.0, 3.5, 4.0, 4.5, 5.0):
        v[f"stretch{s:g}"] = {"stretch": s}
    for t in ("0.75/2/3", "0.75/1.5/3", "0.75/1.5/2.5", "0.75/1.25/3", "1/1.5/3", "0.5/1/2", "1/2/4"):
        v[f"t{t}"] = {"set": {"targets_atr": t}}
    for k in (1.5, 2.0, 3.0):
        v[f"rev{k:g}"] = {"rev": k}
        v[f"rev{k:g}_1lot"] = {"rev": k, "one_lot": True}
        v[f"rev{k:g}+flip"] = {"rev": k, "flip": k}
    for s_ in (3.5, 4.0, 4.5):
        v[f"stretch{s_:g}+t0.75/1.5/3"] = {"stretch": s_, "set": {"targets_atr": "0.75/1.5/3"}}
        v[f"stretch{s_:g}+t0.75/1.5/3+ma40"] = {"stretch": s_, "set": {"targets_atr": "0.75/1.5/3", "ma_slow": 40}}
    v["stretch4+ma40"] = {"stretch": 4.0, "set": {"ma_slow": 40}}
    v["rev2+stretch4"] = {"rev": 2.0, "stretch": 4.0}
    v["rev2+stretch4+t0.75/2/3"] = {"rev": 2.0, "stretch": 4.0, "set": {"targets_atr": "0.75/2/3"}}
    v["rev2_1lot+stretch4"] = {"rev": 2.0, "one_lot": True, "stretch": 4.0}
    return v


def run_cmv(v: dict[str, Any], m1, m2, start: date, end: date) -> dict[str, Any]:
    cfg = replace(LIVE_CMV, **v.get("set", {}))
    orig_eval, orig_bar = momentum_mod.evaluate, decision.on_bar
    try:
        if v.get("rev"):
            decision.momentum_mod.evaluate = make_evaluate(orig_eval, v["rev"])
        if v.get("stretch") or v.get("one_lot") or v.get("flip"):
            decision.on_bar = make_on_bar(orig_bar, stretch=v.get("stretch", 0.0), one_lot=bool(v.get("one_lot")),
                                          flip_k=v.get("flip", 0.0))
        return bt.run(cfg, m1, m2, m2, NOV_EXP, DEC_EXP, start, end) if start <= end else {"trades": 0, "net_inr": 0}
    finally:
        decision.momentum_mod.evaluate = orig_eval
        decision.on_bar = orig_bar


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--capital", type=float, default=40000.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", default="2026-11-16,2026-11-17")
    a = ap.parse_args(argv)
    bt.CAPITAL = a.capital
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, LIVE_CMV.timeframe_min), bt.Series(dec, LIVE_CMV.timeframe_min)
    start = date.fromisoformat(a.start)
    end = max(r["timestamp"].date() for r in dec)
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    days = [x for x in a.days.split(",") if x]
    slim = lambda r: {k: v for k, v in r.items() if k != "trade_list"}  # noqa: E731
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sessions), "split": str(mid), "cmv": {}}

    def line(name, r, h, verdict=""):
        ds = " ".join(f"{d[5:]} {day_net(r, d):+,.0f}" for d in days)
        return (f"  {name:26s} tr {r.get('trades', 0):3d} win {r.get('win_pct', 0):3d}% PF {str(r.get('profit_factor')):5s} "
                f"net {r.get('net_inr', 0):+8,.0f} DD {r.get('max_drawdown_inr', 0):+7,.0f} | halves "
                f"{h[0].get('net_inr', 0):+7,.0f} / {h[1].get('net_inr', 0):+7,.0f} | {ds}" + (f"  -> {verdict}" if verdict else ""))

    print(f"{start}..{end}: {len(sessions)} sessions, split {mid}; real MCX CRUDEOILM 5m, costs, Rs {a.capital:,.0f}")
    base = run_cmv({}, m1, m2, start, end)
    bh = [run_cmv({}, m1, m2, start, mid - timedelta(days=1)), run_cmv({}, m1, m2, mid, end)]
    print(line("LIVE (baseline)", base, bh))
    out["cmv"]["baseline"] = {"full": slim(base), "halves": [slim(x) for x in bh], "trades": base.get("trade_list")}
    for name, v in variants().items():
        r = run_cmv(v, m1, m2, start, end)
        h = [run_cmv(v, m1, m2, start, mid - timedelta(days=1)), run_cmv(v, m1, m2, mid, end)]
        verdict = bt.verdict(base, r, list(zip(bh, h)))
        print(line(name, r, h, "CONVINCING" if verdict == "CONVINCING" else "no"), flush=True)
        out["cmv"][name] = {"full": slim(r), "halves": [slim(x) for x in h], "verdict": verdict, "trades": r.get("trade_list")}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
