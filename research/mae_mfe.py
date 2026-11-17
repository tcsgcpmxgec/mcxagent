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
        risk = t.get("risk_pts") or 0.0
        rec["mae_r"] = round(rec["mae"] / risk, 2) if risk > 0 else None   # MAE-to-stop (undefined without a stop)
        rec["mfe_r"] = round(rec["mfe"] / risk, 2) if risk > 0 else None
        rec["result_r"] = round(t["pts"] / risk, 2) if risk > 0 else None
        rec["giveback"] = round(rec["mfe"] - max(0.0, t["pts"]), 1)          # ETD
        for h in horizons:  # fixed time after entry, ignoring the exit (entry quality)
            hp = rows5[i0:i0 + h * 3]  # h 15-minute bars = 3h five-minute rows
            if hp:
                rec[f"mfe_{h}"] = max(0.0, max(sgn * ((r["high"] if sgn > 0 else r["low"]) - t["entry"]) for r in hp)) / a
                rec[f"mae_{h}"] = max(0.0, max(sgn * (t["entry"] - (r["low"] if sgn > 0 else r["high"])) for r in hp)) / a
        rec["path"] = path
        out.append(rec)
    return out


def what_if(recs: list[dict[str, Any]], lock_atr: float | None, stop_atr: float | None, cost_pts: float,
            be_atr: float | None = None, trail_atr: float | None = None) -> dict[str, Any]:
    """Same trades, alternative exits on the actual path: take profit at lock_atr x ATR, cut at stop_atr x ATR, else the
    original exit. Inside a bar the adverse extreme is assumed to come first (conservative)."""
    res = []
    for r in recs:
        sgn = 1.0 if r["side"] == "LONG" else -1.0
        a, e, pnl = r["atr"], r["entry"], r["pts"]
        armed = False
        risk = r.get("risk_pts") or 0.0
        best = e
        for b in r["path"]:
            if trail_atr is not None:  # replace the trail: initial stop, then trail_atr x ATR behind the best price
                stop = max(e - sgn * risk, best - sgn * trail_atr * a) if sgn > 0 else min(e - sgn * risk, best - sgn * trail_atr * a)
                if (b["low"] <= stop) if sgn > 0 else (b["high"] >= stop):
                    pnl = sgn * (stop - e) - 1.0
                    break
                best = max(best, b["high"]) if sgn > 0 else min(best, b["low"])
            adv = sgn * (e - (b["low"] if sgn > 0 else b["high"]))
            fav = sgn * ((b["high"] if sgn > 0 else b["low"]) - e)
            if armed and adv >= 0:          # breakeven stop touched (adverse first inside a bar)
                pnl = -1.0
                break
            if be_atr is not None and fav >= be_atr * a:
                armed = True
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
    slices: dict[str, list[dict[str, Any]]] = {}
    for r in recs:
        kind = "forced flat 23:15" if "flatten" in r["exit_reason"] else ("trailed stop (in profit)" if r["pts"] > 0
               else "stopped (loss)" if "stop" in r["exit_reason"] else "signal exit")
        slices.setdefault(kind, []).append(r)
    rep["by_exit"] = {k: {"n": len(v), "result_r_median": round(median(x["result_r"] for x in v if x["result_r"] is not None), 2)
                          if any(x["result_r"] is not None for x in v) else None,
                          "mae_r_median": round(median(x["mae_r"] for x in v if x["mae_r"] is not None), 2)
                          if any(x["mae_r"] is not None for x in v) else None,
                          "mfe_r_median": round(median(x["mfe_r"] for x in v if x["mfe_r"] is not None), 2)
                          if any(x["mfe_r"] is not None for x in v) else None,
                          "giveback_pts_median": round(median(x["giveback"] for x in v), 1)} for k, v in slices.items()}
    rs = [r for r in recs if r["mae_r"] is not None]
    rep["winners_mae_r"] = {q: round(_pct([r["mae_r"] for r in rs if r["pts"] > 0], q), 2) for q in (0.5, 0.75, 0.9)}
    rep["losers_mae_r"] = {q: round(_pct([r["mae_r"] for r in rs if r["pts"] <= 0], q), 2) for q in (0.5, 0.75, 0.9)}
    rep["edge_ratio_window_note"] = "fixed window after entry, ignoring the exit (a separate, pre-defined post-entry window)"
    rep["edge_ratio"] = {h: round(mean(r.get(f"mfe_{h}", 0) for r in recs) / max(1e-9, mean(r.get(f"mae_{h}", 0) for r in recs)), 2)
                         for h in (4, 8, 16, 32)}
    rep["what_if"] = {"as traded": what_if(recs, None, None, cost_pts)}
    for lock in (1.0, 1.5, 2.0, 3.0):
        rep["what_if"][f"lock profit at {lock} ATR"] = what_if(recs, lock, None, cost_pts)
    for st in (1.0, 1.5):
        rep["what_if"][f"cut loss at {st} ATR"] = what_if(recs, None, st, cost_pts)
    rep["what_if"]["lock 2 ATR + cut 1.5 ATR"] = what_if(recs, 2.0, 1.5, cost_pts)
    for be in (1.0, 1.5):
        rep["what_if"][f"breakeven after +{be} ATR"] = what_if(recs, None, None, cost_pts, be_atr=be)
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
    lines.append(f"   winners MAE-to-stop (R) p50/p75/p90: {rep['winners_mae_r']} | losers: {rep['losers_mae_r']}")
    for k, v in rep["by_exit"].items():
        lines.append(f"   exit slice {k:26s} {v}")
    lines.append(f"   edge ratio (MFE/MAE in ATR) after N 15m bars: {rep['edge_ratio']}")
    lines.append("   what-if exits on the same trades (pts/trade before -> after costs):")
    for k, v in rep["what_if"].items():
        lines.append(f"     {k:28s} win {v['win_pct']:3d}% PF {v['pf']}  {v['pts_per_trade']:+6.1f} -> {v['net_pts_per_trade']:+6.1f}")
    return "\n".join(lines)


CANDIDATES: dict[str, dict[str, Any]] = {  # declared before looking at any split result
    "as traded": {}, "lock 1 ATR": {"lock_atr": 1.0}, "lock 2 ATR": {"lock_atr": 2.0}, "lock 3 ATR": {"lock_atr": 3.0},
    "cut 1 ATR": {"stop_atr": 1.0}, "cut 1.5 ATR": {"stop_atr": 1.5}, "breakeven +1 ATR": {"be_atr": 1.0},
    "breakeven +1.5 ATR": {"be_atr": 1.5}, "cut 1 ATR + breakeven +1.5 ATR": {"stop_atr": 1.0, "be_atr": 1.5},
}
TRAILS: dict[str, dict[str, Any]] = {f"trail {k} ATR": {"trail_atr": k} for k in (1.5, 2.0, 2.5, 3.0, 3.5, 4.0)}


def validate(recs: list[dict[str, Any]], cut: str, cost_pts: float,
             candidates: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Pick the best candidate exit on trades opened before `cut`; report it once on the trades from `cut` on."""
    fit = [r for r in recs if r["opened"] < cut]
    chk = [r for r in recs if r["opened"] >= cut]
    def ev(rs: list[dict[str, Any]], kw: dict[str, Any]) -> dict[str, Any]:
        return what_if(rs, kw.get("lock_atr"), kw.get("stop_atr"), cost_pts, kw.get("be_atr"), kw.get("trail_atr"))
    cands = candidates or CANDIDATES
    fit_res = {k: ev(fit, kw) for k, kw in cands.items()}
    best = max(fit_res, key=lambda k: fit_res[k]["net_pts_per_trade"])
    return {"cut": cut, "fit_trades": len(fit), "check_trades": len(chk), "fit": fit_res, "chosen_on_fit": best,
            "check_chosen": ev(chk, cands[best]), "check_as_traded": ev(chk, {}),
            "check_all": {k: ev(chk, kw) for k, kw in cands.items()}}
