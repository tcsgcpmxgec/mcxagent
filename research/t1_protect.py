"""What happens to the lots still open after CMV books T1 (owner, 19 Nov 2026: "if T1 is booked and the market
reverses, T2 can eat T1's profit; how would the stop have worked?"). Research only: nothing here changes the live engine.

Live today: at T1 (1 ATR) one lot closes and the rest keep the entry stop (2 ATR). The 3 ATR trail only tightens the
stop once the best move passes 1 ATR, and reaches breakeven only after a 3 ATR move. A reversal right after T1 costs
+1 ATR on lot 1 and -2 ATR on lot 2, so the trade ends about -1 ATR.

Variants, applied to the remaining lots the moment T1 is booked (on top of the live stop, trail, targets and signal
exits; a stop is never loosened):
  be          stop to the entry price
  be_cost     stop to entry + 8 pts in our favour (about one round trip of costs, core.costs, unverified)
  lock0.5     stop to entry + 0.5 ATR in our favour
  trail2      the trail runs 2 ATR behind the best price instead of 3
  trail1.5    the trail runs 1.5 ATR behind the best price
And the live PROFIT_LOCK switch (core.book_exit.lock_stop, every price, not tied to T1):
  lock_1/0.5  once the best move reaches 1 ATR, the stop keeps half of it
  lock_0.5/0.5

Fills follow research.cmv_backtest: inside a 5-minute bar the stop is checked against the adverse extreme first, then
the trail / targets on the favourable extreme, so a stop moved at T1 is first tested on the NEXT 5-minute bar. A reversal
inside the same 5-minute bar as T1 is not seen (slightly kind to every variant, the baseline included).

Run (Cloud Shell; copy the stored history first):
  mkdir -p ~/hist && gsutil -m cp "gs://mcx01-514711-mcx-history/history/CRUDEOILM/contract/*.parquet" ~/hist/
  python3 -m research.t1_protect --hist ~/hist --out research/results/t1_protect.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, timedelta
import json
from typing import Any, Callable

from cmv import decision
from core import book_exit
from research import cmv_backtest as bt
from research.rule_variants import DEC_EXP, LIVE_CMV, NOV_EXP, day_net, stitched_rows

COST_PTS = 8.0

VARIANTS: dict[str, dict[str, Any]] = {
    "live (no change after T1)": {},
    "T1 -> stop to breakeven": {"t1_stop_atr": 0.0},
    "T1 -> stop to breakeven + costs": {"t1_stop_pts": COST_PTS},
    "T1 -> stop locks 0.5 ATR": {"t1_stop_atr": 0.5},
    "T1 -> trail 2 ATR": {"t1_trail_atr": 2.0},
    "T1 -> trail 1.5 ATR": {"t1_trail_atr": 1.5},
    "T1 -> breakeven + trail 2 ATR": {"t1_stop_atr": 0.0, "t1_trail_atr": 2.0},
    "PROFIT_LOCK=1/0.5": {"lock": (1.0, 0.5)},
    "PROFIT_LOCK=0.5/0.5": {"lock": (0.5, 0.5)},
}


def _tighten(p: decision.OpenTrade, new: float) -> None:
    sg = 1.0 if p.side == "LONG" else -1.0
    if sg * (new - p.stop) > 0:
        p.stop = round(new, 2)


def make_on_price(orig: Callable[..., Any], v: dict[str, Any]) -> Callable[..., Any]:
    def on_price(position: decision.OpenTrade, price: float, cfg: Any):
        if v.get("t1_trail_atr") and position.targets_hit >= 1:
            cfg = replace(cfg, trail_atr=v["t1_trail_atr"])
        res = orig(position, price, cfg)
        if not res[0] and v.get("lock"):
            lk = book_exit.lock_stop(position.side, position.entry, position.best, position.stop, position.atr, v["lock"])
            if lk is not None:
                position.stop = lk
        return res
    return on_price


def make_on_target(orig: Callable[..., Any], v: dict[str, Any]) -> Callable[..., Any]:
    def on_target(position: decision.OpenTrade, price: float, cfg: Any):
        before = position.targets_hit
        n, why = orig(position, price, cfg)
        if n and before == 0 and position.targets_hit >= 1 and n < position.lots:
            sg = 1.0 if position.side == "LONG" else -1.0
            if "t1_stop_atr" in v:
                _tighten(position, position.entry + sg * v["t1_stop_atr"] * position.atr)
            if "t1_stop_pts" in v:
                _tighten(position, position.entry + sg * v["t1_stop_pts"])
        return n, why
    return on_target


def run(v: dict[str, Any], m1: bt.Series, m2: bt.Series, start: date, end: date) -> dict[str, Any]:
    if start > end:
        return {"trades": 0, "net_inr": 0}
    op, ot = decision.on_price, decision.on_target
    try:
        decision.on_price, decision.on_target = make_on_price(op, v), make_on_target(ot, v)
        return bt.run(LIVE_CMV, m1, m2, m2, NOV_EXP, DEC_EXP, start, end)
    finally:
        decision.on_price, decision.on_target = op, ot


def t1_profile(r: dict[str, Any]) -> dict[str, int]:
    """Trades that booked T1, and how many of those still ended with a net loss (the owner's question)."""
    tl = r.get("trade_list") or []
    t1 = [t for t in tl if "T1" in t.get("exit_reason", "")]
    return {"t1_booked": len(t1), "t1_then_net_loss": sum(1 for t in t1 if t["net_inr"] < 0),
            "t1_then_t2": sum(1 for t in t1 if "T2" in t.get("exit_reason", "")),
            "t1_then_net_loss_inr": int(sum(t["net_inr"] for t in t1 if t["net_inr"] < 0))}


def verdict(base: dict[str, Any], cand: dict[str, Any], halves: list[tuple[dict[str, Any], dict[str, Any]]]) -> str:
    """Like research.cmv_backtest.verdict, with the drawdown test the right way round (drawdowns are negative)."""
    why = []
    if cand.get("trades", 0) < bt.MIN_TRADES_TO_ADOPT:
        why.append(f"only {cand.get('trades', 0)} trades")
    if cand.get("net_inr", 0) <= base.get("net_inr", 0):
        why.append("not more net Rs")
    for i, (b, c) in enumerate(halves, 1):
        if c.get("net_inr", 0) <= b.get("net_inr", 0):
            why.append(f"not better in half {i}")
    if cand.get("max_drawdown_inr", 0) < base.get("max_drawdown_inr", 0):
        why.append("deeper drawdown")
    return "CONVINCING" if not why else "NOT YET: " + "; ".join(why)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True, help="folder with CRUDEOILM26NOVFUT / CRUDEOILM26DECFUT parquet files")
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--end", default=None)
    ap.add_argument("--capital", type=float, default=40000.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    bt.CAPITAL = a.capital
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    m1, m2 = bt.Series(nov, LIVE_CMV.timeframe_min), bt.Series(dec, LIVE_CMV.timeframe_min)
    start = date.fromisoformat(a.start)
    end = date.fromisoformat(a.end) if a.end else max(r["timestamp"].date() for r in dec)
    sessions = sorted({r["timestamp"].date() for r in stitched_rows(nov, dec) if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    slim = lambda r: {k: v for k, v in r.items() if k != "trade_list"}  # noqa: E731
    out: dict[str, Any] = {"period": [str(start), str(end)], "sessions": len(sessions), "split": str(mid),
                           "capital": a.capital, "config": LIVE_CMV.to_dict(), "runs": {}}
    print(f"{start}..{end}: {len(sessions)} sessions, halves split at {mid}; real MCX CRUDEOILM 5m, costs included, "
          f"Rs {a.capital:,.0f}; CMV live settings (curve veto, targets 1/2/3, stop 2 ATR, trail 3 ATR)\n")
    print(f"{'variant':34s} {'trades':>6s} {'win%':>4s} {'PF':>5s} {'net Rs':>9s} {'maxDD':>8s} {'half 1':>8s} {'half 2':>8s}"
          f" | T1 booked / then lost / then T2 (Rs lost) | 18 Nov")
    ref = None
    for name, v in VARIANTS.items():
        r = run(v, m1, m2, start, end)
        h = [run(v, m1, m2, start, mid - timedelta(days=1)), run(v, m1, m2, mid, end)]
        vd = "reference" if ref is None else verdict(ref[0], r, list(zip(ref[1], h)))
        if ref is None:
            ref = (r, h)
        p = t1_profile(r)
        print(f"{name:34s} {r.get('trades', 0):6d} {r.get('win_pct', 0):4d} {str(r.get('profit_factor')):>5s} "
              f"{r.get('net_inr', 0):+9,.0f} {r.get('max_drawdown_inr', 0):+8,.0f} {h[0].get('net_inr', 0):+8,.0f} "
              f"{h[1].get('net_inr', 0):+8,.0f} | {p['t1_booked']:3d} / {p['t1_then_net_loss']:2d} / {p['t1_then_t2']:3d} "
              f"({p['t1_then_net_loss_inr']:+,}) | {day_net(r, '2026-11-18'):+,.0f}", flush=True)
        if vd != "reference":
            print(f"{'':34s} -> {vd}")
        out["runs"][name] = {"variant": {k: list(x) if isinstance(x, tuple) else x for k, x in v.items()},
                             "full": slim(r), "halves": [slim(x) for x in h], "verdict": vd, "t1": p,
                             "trades": r.get("trade_list")}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"\nWritten {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
