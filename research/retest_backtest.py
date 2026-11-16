"""Standalone backtest of the BREAK & RETEST pullback entry on stored real 5-minute history. Live engine untouched.

Why this test: on 2026-11-16 the engine's own "break & retest" read was the only method whose forward moves beat both the
day's drift and the 7.5-point round-trip cost (a lead from ~19 overlapping bars = ~3-4 episodes, NOT evidence).

Trigger = the engine's own definition (core.price_action.break_retest logic, same constants): a level was broken by a close, price
came back within RETEST_NEAR_ATR of it and held, and the latest bar closes away from it again in the break direction.
Levels = prior-day high/low/close, pivots, session VWAP, 5-minute swing points (volume-profile levels need the live feed, so they
are not included). A level + side triggers at most once per day.

Two views, both net of costs:
  A) NO-TARGET FORWARD MOVE: points gained/lost in the trade direction 15/30/60 minutes after entry. No stop, no target.
  B) MANAGED TRADE: stop beyond the retest extreme (clamped), breakeven at +8, 12-point trail after +20 (variant: fixed target).
Baselines: random side on the same entry bars (3 seeds) and the opposite side. Verdicts via core.quant_stats.

Run: python3 -m research.retest_backtest --symbol CRUDEOILM --bucket BUCKET --project PROJECT --out retest_report.json
"""

from __future__ import annotations

import argparse
import json
import random
import statistics as st
import sys
from dataclasses import dataclass, replace
from datetime import datetime, time, timezone
from typing import Any

import pandas as pd

from core import quant_stats
from core.costs import round_trip_cost_inr
from core.levels import Level, pivot_levels, swing_points
from core.paper_trader import PAPER_EXIT_SLIPPAGE_POINTS, PAPER_SLIPPAGE_POINTS
from core.price_action import BREAK_MARGIN_ATR, RETEST_LOOKBACK, RETEST_NEAR_ATR
from research.breakout_backtest import FLATTEN, MULTIPLIER, _eia_windows, _load, summarise

WINDOW = 120
HORIZONS = (15, 30, 60)


@dataclass(frozen=True, slots=True)
class RCfg:
    name: str
    min_stop: float = 10.0
    max_stop: float = 30.0
    stop_buffer: float = 2.0
    be_at: float = 8.0
    trail_start: float = 20.0
    trail_gap: float = 12.0
    target: float | None = None
    max_ext_atr: float | None = 4.0
    use_eia_skip: bool = True
    max_trades_day: int = 6
    direction: str = "normal"
    seed: int = 0
    first_entry: time = time(9, 20)
    last_entry: time = time(22, 45)


def _retest(w: list[dict[str, float]], levels: list[Level], atr: float) -> tuple[int, float, str, float] | None:
    """Same logic as core.price_action.break_retest, but also returns the level price and the retest extreme."""
    if len(w) < 4 or atr <= 0:
        return None
    cur = w[-1]
    price = cur["close"]
    near, margin = RETEST_NEAR_ATR * atr, BREAK_MARGIN_ATR * atr
    start = max(1, len(w) - RETEST_LOOKBACK)
    best = None
    for lv in levels:
        L = lv.price
        if abs(price - L) > 3 * atr:
            continue
        for side in (1, -1):
            if side == 1 and not (price > L + margin and cur["close"] > cur["open"]):
                continue
            if side == -1 and not (price < L - margin and cur["close"] < cur["open"]):
                continue
            brk = next((i for i in range(start, len(w) - 1)
                        if ((w[i]["close"] > L + margin and w[i - 1]["close"] <= L) if side == 1
                            else (w[i]["close"] < L - margin and w[i - 1]["close"] >= L))), None)
            if brk is None:
                continue
            held = [j for j in range(brk + 1, len(w))
                    if ((w[j]["low"] <= L + near and w[j]["close"] > L - margin) if side == 1
                        else (w[j]["high"] >= L - near and w[j]["close"] < L + margin))]
            if held:
                d = abs(price - L)
                extreme = min(w[j]["low"] for j in range(brk + 1, len(w))) if side == 1 else max(w[j]["high"] for j in range(brk + 1, len(w)))
                if best is None or d < best[0]:
                    best = (d, side, L, lv.kind, extreme)
    return (best[1], best[2], best[3], best[4]) if best else None


def _profile(df: pd.DataFrame, i: int) -> dict[str, float] | None:
    """POC / value area from the trailing 700 bars, exactly as the engine's window does (24 bins)."""
    from quant_engine import compute_vectorized_volume_profile_poc
    frame = df.iloc[max(0, i - 699):i + 1][["timestamp", "open", "high", "low", "close", "volume"]]
    try:
        return compute_vectorized_volume_profile_poc(frame, num_bins=24)
    except Exception:
        return None


def signals(df: pd.DataFrame, with_profile: bool = False) -> list[dict[str, Any]]:
    """Every first-time break & retest trigger, with ATR, VWAP and the retest extreme at that bar.

    Extra fields for layered tests: `immediate` (no other level lies between the retested level and price), `room` (points to the
    next level ahead in the trade direction), `range12` (last hour's high-low), `atr_rel` (ATR / median ATR of ~3 days) and,
    with `with_profile`, the POC position. POC/VAH/VAL also join the level list when `with_profile` is set."""
    rows = df[["timestamp", "open", "high", "low", "close", "volume", "day"]].to_dict("records")
    n = len(rows)
    atr = [0.0] * n
    e = 0.0
    for i, r in enumerate(rows):
        tr = r["high"] - r["low"] if i == 0 else max(r["high"] - r["low"], abs(r["high"] - rows[i - 1]["close"]), abs(r["low"] - rows[i - 1]["close"]))
        e = tr if i == 0 else (e * 13 + tr) / 14
        atr[i] = e
    day_hlc: dict[Any, tuple[float, float, float]] = {}
    for d, g in df.groupby("day"):
        day_hlc[d] = (float(g["high"].max()), float(g["low"].min()), float(g["close"].iloc[-1]))
    days = sorted(day_hlc)
    prior = {d: day_hlc[days[k - 1]] for k, d in enumerate(days) if k > 0}
    out: list[dict[str, Any]] = []
    fired: set[tuple[Any, float, int]] = set()
    prof: dict[str, float] | None = None
    cum_pv = cum_v = 0.0
    last_day = None
    for i in range(n):
        r = rows[i]
        if r["day"] != last_day:
            cum_pv = cum_v = 0.0
            last_day = r["day"]
        w_ = r["volume"] if r["volume"] > 0 else 1.0
        cum_pv += (r["high"] + r["low"] + r["close"]) / 3 * w_
        cum_v += w_
        vwap = cum_pv / cum_v
        if r["day"] not in prior or i < 30:
            continue
        win = rows[max(0, i - WINDOW + 1):i + 1]
        ph, pl, pc = prior[r["day"]]
        levels = [Level(ph, "PRIOR_HIGH"), Level(pl, "PRIOR_LOW"), Level(pc, "PRIOR_CLOSE"), Level(vwap, "VWAP")]
        levels += [Level(v, k) for k, v in pivot_levels(ph, pl, pc).items()]
        levels += swing_points(win)
        if with_profile:
            if i % 12 == 0 or prof is None:
                prof = _profile(df, i)
            if prof:
                levels += [Level(float(prof["poc_price"]), "POC"), Level(float(prof["value_area_high"]), "VAH"),
                           Level(float(prof["value_area_low"]), "VAL")]
        hit = _retest(win, levels, atr[i])
        if not hit:
            continue
        side, L, kind, extreme = hit
        key = (r["day"], round(L, 1), side)
        if key in fired:
            continue
        fired.add(key)
        close = r["close"]
        others = [lv.price for lv in levels if abs(lv.price - L) > 0.1 * atr[i]]
        between = [x for x in others if (L < x < close if side == 1 else close < x < L)]
        ahead = [x for x in others if (x > close if side == 1 else x < close)]
        room = (min(ahead) - close) if (ahead and side == 1) else (close - max(ahead)) if ahead else 3 * atr[i]
        hist = atr[max(0, i - 864):i + 1]
        out.append({"i": i, "side": "LONG" if side == 1 else "SHORT", "level": L, "kind": kind, "extreme": extreme,
                    "atr": atr[i], "vwap": vwap, "ext_atr": abs(close - vwap) / atr[i] if atr[i] else 0.0,
                    "immediate": not between, "room": room,
                    "range12": max(x["high"] for x in rows[max(0, i - 11):i + 1]) - min(x["low"] for x in rows[max(0, i - 11):i + 1]),
                    "atr_rel": atr[i] / st.median(hist) if hist else 1.0,
                    "poc_side": (None if not prof else ("above" if close > prof["poc_price"] else "below"))})
    return out


def forward_moves(df: pd.DataFrame, sigs: list[dict[str, Any]], side_mode: str = "normal", seed: int = 0) -> dict[str, Any]:
    """View A: net points in the trade direction at +15/30/60 min, no stop, no target. Cost = round trip + slippage."""
    cl = df["close"].astype(float).tolist()
    days = df["day"].tolist()
    rng = random.Random(seed)
    cost = (PAPER_SLIPPAGE_POINTS + PAPER_EXIT_SLIPPAGE_POINTS) + 3.5   # ~Rs 35 charges per lot on CRUDEOILM ~= 3.5 pts
    res: dict[str, list[float]] = {f"{h}m": [] for h in HORIZONS}
    for s in sigs:
        i = s["i"]
        side = s["side"]
        if side_mode == "opposite":
            side = "SHORT" if side == "LONG" else "LONG"
        elif side_mode == "random":
            side = rng.choice(["LONG", "SHORT"])
        sgn = 1 if side == "LONG" else -1
        for h in HORIZONS:
            j = i + h // 5
            if j >= len(cl) or days[j] != days[i]:
                continue
            res[f"{h}m"].append(sgn * (cl[j] - cl[i]) - cost)
    out = {}
    for k, v in res.items():
        out[k] = {"n": len(v), "avg_net_pts": round(st.mean(v), 2) if v else 0.0,
                  "pct_positive": round(sum(x > 0 for x in v) / len(v), 3) if v else 0.0}
    return out


def manage(df: pd.DataFrame, sigs: list[dict[str, Any]], cfg: RCfg, symbol: str) -> list[dict[str, Any]]:
    """View B: sequential single-position simulation of the managed trade."""
    mult = MULTIPLIER.get(symbol, 10.0)
    ts = df["timestamp"].tolist()
    hi = df["high"].astype(float).tolist()
    lo = df["low"].astype(float).tolist()
    cl = df["close"].astype(float).tolist()
    days = df["day"].tolist()
    eia = _eia_windows(sorted(set(days))) if cfg.use_eia_skip else set()
    rng = random.Random(cfg.seed)
    by_i = {s["i"]: s for s in sigs}
    trades: list[dict[str, Any]] = []
    per_day: dict[Any, int] = {}
    i = 0
    while i < len(df):
        s = by_i.get(i)
        t_of_day = ts[i].time()
        if (s is None or t_of_day < cfg.first_entry or t_of_day > cfg.last_entry or per_day.get(days[i], 0) >= cfg.max_trades_day
                or (days[i], ts[i].hour * 60 + ts[i].minute) in eia or (cfg.max_ext_atr is not None and s["ext_atr"] > cfg.max_ext_atr)):
            i += 1
            continue
        side = s["side"]
        if cfg.direction == "opposite":
            side = "SHORT" if side == "LONG" else "LONG"
        elif cfg.direction == "random":
            side = rng.choice(["LONG", "SHORT"])
        entry = cl[i] + (PAPER_SLIPPAGE_POINTS if side == "LONG" else -PAPER_SLIPPAGE_POINTS)
        if cfg.direction == "normal":
            raw = (entry - s["extreme"] + cfg.stop_buffer) if side == "LONG" else (s["extreme"] - entry + cfg.stop_buffer)
        else:
            raw = cfg.max_stop
        risk = min(max(raw, cfg.min_stop), cfg.max_stop)
        stop = entry - risk if side == "LONG" else entry + risk
        target = None if cfg.target is None else (entry + cfg.target if side == "LONG" else entry - cfg.target)
        best = 0.0
        per_day[days[i]] = per_day.get(days[i], 0) + 1
        j = i + 1
        exit_px, reason = cl[-1], "END_OF_DATA"
        while j < len(df):
            long_ = side == "LONG"
            if (long_ and lo[j] <= stop) or (not long_ and hi[j] >= stop):
                exit_px, reason = stop, ("BREAKEVEN" if abs(stop - entry) < 1e-9 else "STOP")
                break
            if target is not None and ((long_ and hi[j] >= target) or (not long_ and lo[j] <= target)):
                exit_px, reason = target, "TARGET"
                break
            if ts[j].time() >= FLATTEN or days[j] != days[i]:
                exit_px, reason = cl[j - 1] if days[j] != days[i] else cl[j], "EOD"
                break
            fav = (hi[j] - entry) if long_ else (entry - lo[j])
            best = max(best, fav)
            if best >= cfg.be_at:
                stop = max(stop, entry) if long_ else min(stop, entry)
            if best >= cfg.trail_start:
                peak = entry + best if long_ else entry - best
                tr = peak - cfg.trail_gap if long_ else peak + cfg.trail_gap
                stop = max(stop, tr) if long_ else min(stop, tr)
            j += 1
        slip = 0.0 if reason == "TARGET" else PAPER_EXIT_SLIPPAGE_POINTS
        ex = exit_px - slip if side == "LONG" else exit_px + slip
        gross = (ex - entry) if side == "LONG" else (entry - ex)
        net = gross - round_trip_cost_inr(side=side, entry=entry, exit=ex, multiplier=mult, lots=1) / mult
        trades.append({"entry_time": str(ts[i]), "side": side, "kind": s["kind"], "entry": round(entry, 2), "exit": round(ex, 2),
                       "stop_pts": round(risk, 2), "net_pts": round(net, 2), "r": round(net / risk, 4), "reason": reason,
                       "bars": j - i, "max_fav_pts": round(best, 2)})
        i = min(j, len(df) - 1) + 1
    return trades


def configs() -> list[RCfg]:
    base = RCfg("T1 break&retest, stop beyond retest extreme (10-30), BE+8 / trail 12 after +20, stretch<=4ATR, EIA skip")
    return [
        base,
        replace(base, name="T2 same, no stretch filter", max_ext_atr=None),
        replace(base, name="T3 same, fixed 45-point target instead of trail", target=45.0),
        replace(base, name="T4 same, stop 10-20", max_stop=20.0),
    ]


def run(df: pd.DataFrame, symbol: str) -> dict[str, Any]:
    sigs = signals(df)
    by_kind: dict[str, int] = {}
    for s in sigs:
        by_kind[s["kind"]] = by_kind.get(s["kind"], 0) + 1
    view_a = {"signals": len(sigs), "by_level_kind": by_kind,
              "normal": forward_moves(df, sigs), "opposite": forward_moves(df, sigs, "opposite"),
              "random_side": {f"seed{s}": forward_moves(df, sigs, "random", s) for s in (1, 2, 3)}}
    rand = [manage(df, sigs, replace(configs()[0], direction="random", seed=s), symbol) for s in (1, 2, 3)]
    rand_avg = sum(sum(t["r"] for t in v) / len(v) for v in rand if v) / 3 if any(rand) else 0.0
    rows = []
    for cfg in configs():
        tr = manage(df, sigs, cfg, symbol)
        rows.append({"config": cfg.name, **summarise(tr, rand_avg), "trades": tr})
    opp = manage(df, sigs, replace(configs()[0], name="T5 DIAGNOSTIC opposite side, same stops and trail", direction="opposite"), symbol)
    rows.append({"config": "T5 DIAGNOSTIC opposite side, same stops and trail", **summarise(opp, rand_avg), "trades": opp})
    return {"view_a_forward_move": view_a, "view_b_managed": rows, "random_side_avg_r": round(rand_avg, 4)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="CRUDEOILM")
    ap.add_argument("--bucket")
    ap.add_argument("--project")
    ap.add_argument("--local-dir")
    ap.add_argument("--out", default="retest_report.json")
    a = ap.parse_args(argv)
    df = _load(a)
    print(f"Bars: {len(df)}  days: {df['day'].nunique()}  {df['timestamp'].min()} -> {df['timestamp'].max()}")
    rep = run(df, a.symbol)
    va = rep["view_a_forward_move"]
    print(f"\nVIEW A  no stop, no target, net of costs. Signals: {va['signals']}  by level: {va['by_level_kind']}")
    for label, key in (("break&retest side", "normal"), ("opposite side", "opposite")):
        print(f"  {label:18s}", " | ".join(f"{h}: avg {v['avg_net_pts']:+.1f} pts, {v['pct_positive']:.0%} positive (n={v['n']})" for h, v in va[key].items()))
    for k, d in va["random_side"].items():
        print(f"  random {k:12s}", " | ".join(f"{h}: avg {v['avg_net_pts']:+.1f}" for h, v in d.items()))
    print(f"\nVIEW B  managed trades (random-side avg R on same signals: {rep['random_side_avg_r']})")
    for r in rep["view_b_managed"]:
        print(f"{r['config'][:105]}\n   n={r['n']} win={r['win_rate']} avgR={r['avg_r']} avg_net_pts={r['avg_net_points']} total_pts={r['net_points_total']} "
              f"PF={r['profit_factor']} stop~{r['avg_stop_pts']}\n   folds={r['folds_avg_r']} ci90={r['ci90_avg_r']} exits={r['exits']}\n   => {r['verdict']}")
    with open(a.out, "w") as f:
        json.dump({"symbol": a.symbol, "run_at": datetime.now(timezone.utc).isoformat(), "bars": len(df),
                   "first": str(df["timestamp"].min()), "last": str(df["timestamp"].max()),
                   "protocol": "engine break&retest definition; levels exclude volume-profile; one trigger per level+side+day; entries at signal-bar close; "
                               "stop-first inside bars; costs+slippage included; 3 folds; bootstrap 90%; random and opposite baselines; "
                               f"ADOPT needs >= {quant_stats.MIN_TRADES} trades; headline news NOT tested", **rep}, f, indent=2, default=str)
    print(f"\nWritten: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
