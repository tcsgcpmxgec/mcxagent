"""MAE / MFE analysis of backtest trades (maximum adverse / favourable excursion), from the actual 5-minute price path.

Per trade: MFE = best open profit reached (points), MAE = worst open loss reached (points), both from entry to exit,
plus both in ATR units (ATR of 15m bars at entry). Reports:
  1. MAE of winners vs losers  -> where a stop cuts losers without cutting winners
  2. MFE vs the result          -> how much of the best open profit was kept (capture), give-back of winners/losers
  3. edge ratio at N bars       -> avg MFE / avg MAE (in ATR) a fixed time after entry, ignoring exits: entry quality
  4. what-if exits on the SAME trades: lock profit at k ATR, cut at m ATR (path-based, intrabar order conservative)
Labels follow the data: PROXY trades are labelled PROXY.
"""

from __future__ import annotations

import bisect
from datetime import datetime, timedelta
from statistics import mean, median
from typing import Any

from cmv.bars import Bar, atr


def _pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))] if s else 0.0


def excursions(trades: list[dict[str, Any]], rows5: list[dict[str, Any]], bars15: list[Bar],
               horizons: tuple[int, ...] = (4, 8, 16, 32)) -> list[dict[str, Any]]:
    """Add mae/mfe (points and ATR) and fixed-horizon excursions to each trade. rows5: 5m dicts with datetime timestamps."""
    ts = [r["timestamp"] for r in rows5]
    ends15 = [b.end for b in bars15]
    out = []
    for t in trades:
        o = datetime.fromisoformat(t["opened"]).replace(tzinfo=ts[0].tzinfo)
        c = datetime.fromisoformat(t["closed"]).replace(tzinfo=ts[0].tzinfo)
        sgn = 1.0 if t["side"] == "LONG" else -1.0
        i0, i1 = bisect.bisect_left(ts, o), bisect.bisect_left(ts, c)
        path = rows5[i0:max(i1, i0 + 1)]
        if not path:
            continue
        fav = [sgn * ((r["high"] if sgn > 0 else r["low"]) - t["entry"]) for r in path]
        adv = [sgn * (t["entry"] - (r["low"] if sgn > 0 else r["high"])) for r in path]
        a = atr(bars15[:bisect.bisect_right(ends15, o)][-60:], 14) or 1.0
        rec = {**t, "mfe": round(max(0.0, max(fav)), 1), "mae": round(max(0.0, max(adv)), 1), "atr": round(a, 1)}
        rec["mfe_atr"], rec["mae_atr"] = round(rec["mfe"] / a, 2), round(rec["mae"] / a, 2)
        for h in horizons:  # fixed time after entry, ignoring the exit (entry quality)
            hp = rows5[i0:i0 + h * 3]  # h 15-minute bars = 3h five-minute rows
            if hp:
                rec[f"mfe_{h}"] = max(0.0, max(sgn * ((r["high"] if sgn > 0 else r["low"]) - t["entry"]) for r in hp)) / a
                rec[f"mae_{h}"] = max(0.0, max(sgn * (t["entry"] - (r["low"] if sgn > 0 else r["high"])) for r in hp)) / a
        rec["path"] = path
        out.append(rec)
    return out


def what_if(recs: list[dict[str, Any]], lock_atr: float | None, stop_atr: float | None, cost_pts: float) -> dict[str, Any]:
    """Same trades, alternative exits on the actual path: take profit at lock_atr x ATR, cut at stop_atr x ATR, else the
    original exit. Inside a bar the adverse extreme is assumed to come first (conservative)."""
    res = []
    for r in recs:
        sgn = 1.0 if r["side"] == "LONG" else -1.0
        a, e, pnl = r["atr"], r["entry"], r["pts"]
        for b in r["path"]:
            adv = sgn * (e - (b["low"] if sgn > 0 else b["high"]))
            fav = sgn * ((b["high"] if sgn > 0 else b["low"]) - e)
            if stop_atr is not None and adv >= stop_atr * a:
                pnl = -stop_atr * a - 1.0
                break
            if lock_atr is not None and fav >= lock_atr * a:
                pnl = lock_atr * a
                break
        res.append(pnl)
    wins = [x for x in res if x > 0]
    losses = [x for x in res if x <= 0]
    return {"trades": len(res), "win_pct": round(100 * len(wins) / len(res)) if res else 0,
            "pts_per_trade": round(mean(res), 1) if res else 0.0,
            "net_pts_per_trade": round(mean(res) - cost_pts, 1) if res else 0.0,
            "pf": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None}


def report(recs: list[dict[str, Any]], label: str, cost_pts: float) -> dict[str, Any]:
    win = [r for r in recs if r["pts"] > 0]
    los = [r for r in recs if r["pts"] <= 0]
    rep: dict[str, Any] = {"label": label, "trades": len(recs), "winners": len(win), "losers": len(los)}
    for name, g in (("winners", win), ("losers", los)):
        if g:
            rep[f"{name}_mae_atr"] = {"median": round(median(r["mae_atr"] for r in g), 2), "p75": round(_pct([r["mae_atr"] for r in g], .75), 2),
                                      "p90": round(_pct([r["mae_atr"] for r in g], .9), 2)}
            rep[f"{name}_mfe_atr"] = {"median": round(median(r["mfe_atr"] for r in g), 2), "p75": round(_pct([r["mfe_atr"] for r in g], .75), 2)}
    if win:
        rep["winners_capture_pct"] = round(100 * median(r["pts"] / r["mfe"] for r in win if r["mfe"] > 0))
        rep["winners_gave_back_pts_median"] = round(median(r["mfe"] - r["pts"] for r in win), 1)
    if los:
        for k in (0.5, 1.0, 1.5):
            rep[f"losers_that_were_up_{k}_atr_pct"] = round(100 * sum(1 for r in los if r["mfe_atr"] >= k) / len(los))
    rep["edge_ratio"] = {h: round(mean(r.get(f"mfe_{h}", 0) for r in recs) / max(1e-9, mean(r.get(f"mae_{h}", 0) for r in recs)), 2)
                         for h in (4, 8, 16, 32)}
    rep["what_if"] = {"as traded": what_if(recs, None, None, cost_pts)}
    for lock in (1.0, 1.5, 2.0, 3.0):
        rep["what_if"][f"lock profit at {lock} ATR"] = what_if(recs, lock, None, cost_pts)
    for st in (1.0, 1.5):
        rep["what_if"][f"cut loss at {st} ATR"] = what_if(recs, None, st, cost_pts)
    rep["what_if"]["lock 2 ATR + cut 1.5 ATR"] = what_if(recs, 2.0, 1.5, cost_pts)
    return rep


def text(rep: dict[str, Any]) -> str:
    lines = [f"== {rep['label']}: {rep['trades']} trades ({rep['winners']} winners, {rep['losers']} losers)"]
    for k in ("winners_mae_atr", "losers_mae_atr", "winners_mfe_atr", "losers_mfe_atr"):
        if k in rep:
            lines.append(f"   {k:22s} {rep[k]}")
    for k in ("winners_capture_pct", "winners_gave_back_pts_median", "losers_that_were_up_0.5_atr_pct",
              "losers_that_were_up_1.0_atr_pct", "losers_that_were_up_1.5_atr_pct"):
        if k in rep:
            lines.append(f"   {k:34s} {rep[k]}")
    lines.append(f"   edge ratio (MFE/MAE in ATR) after N 15m bars: {rep['edge_ratio']}")
    lines.append("   what-if exits on the same trades (pts/trade before -> after costs):")
    for k, v in rep["what_if"].items():
        lines.append(f"     {k:28s} win {v['win_pct']:3d}% PF {v['pf']}  {v['pts_per_trade']:+6.1f} -> {v['net_pts_per_trade']:+6.1f}")
    return "\n".join(lines)
