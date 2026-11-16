"""Standalone backtest of ONE simple rule on stored real 5-minute history. It does not touch the live engine.

Rule (fixed in advance by the owner, 2026-11-16):
  1. ENTRY  : a closed 5-minute bar closes beyond the last confirmed swing high (go LONG) or swing low (go SHORT).
              A level can trigger only once. No trend filter.
  2. STOP   : just beyond the opposite recent confirmed swing (buffer STOP_BUFFER), clamped to [MIN_STOP, MAX_STOP] points.
  3. EXIT   : points trail only, no target: breakeven at +8, then a 12-point trail once +20 is reached. Flat at 23:15 IST.
  4. SKIP   : stretched entries (close further than MAX_EXT_ATR ATR from session VWAP) and the EIA print window.
              Headline news cannot be replayed (no stored headlines); that part of the live rule is NOT tested here.

Honest limits: entries at the break bar's close; inside a bar the stop is checked FIRST (pessimistic); costs use core.costs
plus PAPER_SLIPPAGE_POINTS on entry and exit; one position at a time; MAX_TRADES_PER_DAY.
Verdicts use core.quant_stats (3 time-ordered folds, bootstrap 90% interval, random-side baseline, MIN_TRADES).

Run:  python3 -m research.breakout_backtest --symbol CRUDEOILM --bucket BUCKET --project PROJECT --out breakout_report.json
      (or --local-dir DIR for a local history store)
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from core import quant_stats
from core.costs import round_trip_cost_inr
from core.history_store import HistoryStore, history_key  # noqa: F401  (history_key kept for parity with replay)
from core.paper_trader import PAPER_EXIT_SLIPPAGE_POINTS, PAPER_SLIPPAGE_POINTS

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")
MULTIPLIER = {"CRUDEOILM": 10.0, "CRUDEOIL": 100.0}
FLATTEN = time(23, 15)


@dataclass(frozen=True, slots=True)
class Cfg:
    name: str
    swing_n: int = 2            # bars each side that confirm a swing
    min_stop: float = 10.0
    max_stop: float = 30.0
    stop_buffer: float = 2.0
    be_at: float = 8.0
    trail_start: float = 20.0
    trail_gap: float = 12.0
    max_ext_atr: float | None = 4.0   # None = no stretch filter
    use_eia_skip: bool = True
    max_trades_day: int = 6
    direction: str = "normal"   # normal | fade (diagnostic: opposite side) | random
    seed: int = 0
    first_entry: time = time(9, 20)
    last_entry: time = time(22, 45)


def stitch(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """One continuous series: per calendar day keep the contract with the most volume, so overlap days are not double counted."""
    parts = []
    for i, df in enumerate(frames):
        d = df.copy()
        d["timestamp"] = pd.to_datetime(d["timestamp"], utc=True).dt.tz_convert(IST)
        d["day"] = d["timestamp"].dt.date
        d["src"] = i
        parts.append(d)
    allb = pd.concat(parts, ignore_index=True)
    vol = allb.groupby(["day", "src"])["volume"].sum().reset_index()
    best = vol.sort_values("volume").groupby("day").tail(1)[["day", "src"]]
    out = allb.merge(best, on=["day", "src"]).sort_values("timestamp").reset_index(drop=True)
    return out.drop_duplicates("timestamp")


def _eia_windows(days: list[Any]) -> set[tuple[Any, int]]:
    """(date, minute-of-day IST) values inside -3..+15 min around each Wednesday 10:30 New York print."""
    blocked: set[tuple[Any, int]] = set()
    for d in days:
        if d.weekday() != 2:
            continue
        rel = datetime(d.year, d.month, d.day, 10, 30, tzinfo=NY).astimezone(IST)
        for m in range(-3, 16):
            t = rel + timedelta(minutes=m)
            blocked.add((t.date(), t.hour * 60 + t.minute))
    return blocked


def simulate(df: pd.DataFrame, cfg: Cfg, symbol: str) -> list[dict[str, Any]]:
    mult = MULTIPLIER.get(symbol, 10.0)
    n = cfg.swing_n
    ts = df["timestamp"].tolist()
    hi = df["high"].astype(float).tolist()
    lo = df["low"].astype(float).tolist()
    cl = df["close"].astype(float).tolist()
    vol = df["volume"].astype(float).tolist()
    days = [t.date() for t in ts]
    eia = _eia_windows(sorted(set(days))) if cfg.use_eia_skip else set()
    rng = random.Random(cfg.seed)

    # ATR(14) of true range, and session VWAP, computed bar by bar (no look-ahead).
    atr: list[float] = [0.0] * len(df)
    tr_prev = None
    ema = 0.0
    for i in range(len(df)):
        tr = hi[i] - lo[i] if i == 0 else max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1]))
        ema = tr if i == 0 else (ema * 13 + tr) / 14
        atr[i] = ema
    vwap: list[float] = [0.0] * len(df)
    cum_pv = cum_v = 0.0
    last_day = None
    for i in range(len(df)):
        if days[i] != last_day:
            cum_pv = cum_v = 0.0
            last_day = days[i]
        tp = (hi[i] + lo[i] + cl[i]) / 3
        w = vol[i] if vol[i] > 0 else 1.0
        cum_pv += tp * w
        cum_v += w
        vwap[i] = cum_pv / cum_v

    trades: list[dict[str, Any]] = []
    sw_hi: list[tuple[int, float]] = []   # (bar index confirmed at, level)
    sw_lo: list[tuple[int, float]] = []
    used_hi: set[float] = set()
    used_lo: set[float] = set()
    pos: dict[str, Any] | None = None
    per_day: dict[Any, int] = {}

    def close_pos(i: int, price: float, reason: str) -> None:
        nonlocal pos
        p = pos
        assert p is not None
        slip = PAPER_EXIT_SLIPPAGE_POINTS if reason != "TARGET" else 0.0
        exit_px = price - slip if p["side"] == "LONG" else price + slip
        gross = (exit_px - p["entry"]) if p["side"] == "LONG" else (p["entry"] - exit_px)
        cost_pts = round_trip_cost_inr(side=p["side"], entry=p["entry"], exit=exit_px, multiplier=mult, lots=1) / mult
        net = gross - cost_pts
        trades.append({"entry_time": str(p["t"]), "exit_time": str(ts[i]), "side": p["side"], "entry": round(p["entry"], 2),
                       "exit": round(exit_px, 2), "stop_pts": round(p["risk"], 2), "net_pts": round(net, 2),
                       "r": round(net / p["risk"], 4), "reason": reason, "bars": i - p["i"], "max_fav_pts": round(p["best"], 2)})
        pos = None

    for i in range(len(df)):
        # confirm swings (centre bar i-n has n lower/higher bars each side, all known by bar i)
        c = i - n
        if c >= n:
            if hi[c] > max(hi[c - n:c]) and hi[c] > max(hi[c + 1:c + n + 1]):
                sw_hi.append((i, hi[c]))
            if lo[c] < min(lo[c - n:c]) and lo[c] < min(lo[c + 1:c + n + 1]):
                sw_lo.append((i, lo[c]))
        t_of_day = ts[i].time()

        if pos is not None:
            p = pos
            # stop first (pessimistic), using the stop that stood at the START of this bar
            if (p["side"] == "LONG" and lo[i] <= p["stop"]) or (p["side"] == "SHORT" and hi[i] >= p["stop"]):
                close_pos(i, p["stop"], "STOP" if p["stop"] != p["entry"] else "BREAKEVEN")
            elif t_of_day >= FLATTEN or (i + 1 < len(df) and days[i + 1] != days[i]):
                close_pos(i, cl[i], "EOD")
            else:
                fav = (hi[i] - p["entry"]) if p["side"] == "LONG" else (p["entry"] - lo[i])
                p["best"] = max(p["best"], fav)
                if p["best"] >= cfg.be_at:
                    be = p["entry"]
                    p["stop"] = max(p["stop"], be) if p["side"] == "LONG" else min(p["stop"], be)
                if p["best"] >= cfg.trail_start:
                    peak = p["entry"] + p["best"] if p["side"] == "LONG" else p["entry"] - p["best"]
                    tr_stop = peak - cfg.trail_gap if p["side"] == "LONG" else peak + cfg.trail_gap
                    p["stop"] = max(p["stop"], tr_stop) if p["side"] == "LONG" else min(p["stop"], tr_stop)
            continue

        # ---- look for an entry on the CLOSE of this bar ----
        if t_of_day < cfg.first_entry or t_of_day > cfg.last_entry or per_day.get(days[i], 0) >= cfg.max_trades_day:
            continue
        if (days[i], ts[i].hour * 60 + ts[i].minute) in eia or atr[i] <= 0:
            continue
        # last confirmed levels known BEFORE this bar's own contribution
        last_hi = next(((j, lv) for j, lv in reversed(sw_hi) if j <= i and lv not in used_hi and days[j] == days[i]), None)
        last_lo = next(((j, lv) for j, lv in reversed(sw_lo) if j <= i and lv not in used_lo and days[j] == days[i]), None)
        side = None
        level = None
        if last_hi and cl[i] > last_hi[1] and (i == 0 or cl[i - 1] <= last_hi[1]):
            side, level = "LONG", last_hi[1]
        elif last_lo and cl[i] < last_lo[1] and (i == 0 or cl[i - 1] >= last_lo[1]):
            side, level = "SHORT", last_lo[1]
        if side is None:
            continue
        (used_hi if side == "LONG" else used_lo).add(level)
        if cfg.max_ext_atr is not None and abs(cl[i] - vwap[i]) / atr[i] > cfg.max_ext_atr:
            continue
        # opposite recent swing for the stop (any confirmed swing from the last 2 hours)
        recent = [lv for j, lv in (sw_lo if side == "LONG" else sw_hi) if j <= i and i - j <= 24]
        entry_side = side
        if cfg.direction == "fade":
            entry_side = "SHORT" if side == "LONG" else "LONG"
        elif cfg.direction == "random":
            entry_side = rng.choice(["LONG", "SHORT"])
        entry = cl[i] + (PAPER_SLIPPAGE_POINTS if entry_side == "LONG" else -PAPER_SLIPPAGE_POINTS)
        if cfg.direction == "normal" and recent:
            opp = recent[-1]
            raw = (entry - opp + cfg.stop_buffer) if side == "LONG" else (opp - entry + cfg.stop_buffer)
        else:
            raw = cfg.max_stop
        risk = min(max(raw, cfg.min_stop), cfg.max_stop)
        stop = entry - risk if entry_side == "LONG" else entry + risk
        pos = {"side": entry_side, "entry": entry, "stop": stop, "risk": risk, "best": 0.0, "i": i, "t": ts[i]}
        per_day[days[i]] = per_day.get(days[i], 0) + 1
    if pos is not None:
        close_pos(len(df) - 1, cl[-1], "END_OF_DATA")
    return trades


def summarise(trades: list[dict[str, Any]], random_avg: float = 0.0) -> dict[str, Any]:
    rs = [t["r"] for t in trades]
    n = len(rs)
    wins = [t for t in trades if t["net_pts"] > 0]
    gp = sum(t["net_pts"] for t in trades if t["net_pts"] > 0)
    gl = -sum(t["net_pts"] for t in trades if t["net_pts"] < 0)
    folds = quant_stats.walk_forward(rs)
    lo, hi = quant_stats.bootstrap_ci(rs)
    avg = round(sum(rs) / n, 4) if n else 0.0
    return {
        "n": n, "win_rate": round(len(wins) / n, 3) if n else 0.0, "avg_r": avg,
        "net_points_total": round(sum(t["net_pts"] for t in trades), 1),
        "avg_net_points": round(sum(t["net_pts"] for t in trades) / n, 2) if n else 0.0,
        "avg_stop_pts": round(sum(t["stop_pts"] for t in trades) / n, 1) if n else 0.0,
        "profit_factor": round(gp / gl, 2) if gl else None,
        "folds_avg_r": [f["avg_r"] for f in folds], "ci90_avg_r": [lo, hi],
        "verdict": quant_stats.verdict(n, avg, folds, lo, random_avg),
        "exits": {k: sum(1 for t in trades if t["reason"] == k) for k in sorted({t["reason"] for t in trades})},
    }


def configs() -> list[Cfg]:
    base = Cfg("B1 owner rule: swing-break, stop beyond opposite swing (<=30), BE+8 / trail 12 after +20, stretch<=4ATR, EIA skip")
    return [
        base,
        replace(base, name="B2 same, no stretch filter", max_ext_atr=None),
        replace(base, name="B3 same, swing needs 3 bars each side", swing_n=3),
        replace(base, name="B4 same, stop cap 20 points", max_stop=20.0),
        replace(base, name="B5 DIAGNOSTIC fade: opposite side, same stops and trail", direction="fade"),
    ]


def run(df: pd.DataFrame, symbol: str) -> dict[str, Any]:
    rows = []
    rand_trades = {s: simulate(df, replace(configs()[0], direction="random", seed=s), symbol) for s in (1, 2, 3)}
    rand_avg = sum(sum(t["r"] for t in v) / len(v) for v in rand_trades.values() if v) / 3
    for cfg in configs():
        tr = simulate(df, cfg, symbol)
        s = summarise(tr, rand_avg)
        rows.append({"config": cfg.name, **s, "trades": tr})
    return {"rows": rows, "random_side_avg_r": round(rand_avg, 4)}


def _load(a: argparse.Namespace) -> pd.DataFrame:
    store = HistoryStore(bucket=a.bucket, project_id=a.project, local_dir=a.local_dir)
    keys = [k for k in store.list_keys() if f"/{a.symbol}/contract/" in k]
    frames = [f for f in (store.read(k) for k in sorted(keys)) if f is not None and not f.empty]
    if not frames:
        raise SystemExit(f"No stored contract history for {a.symbol}.")
    return stitch(frames)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="CRUDEOILM")
    ap.add_argument("--bucket")
    ap.add_argument("--project")
    ap.add_argument("--local-dir")
    ap.add_argument("--out", default="breakout_report.json")
    a = ap.parse_args(argv)
    df = _load(a)
    print(f"Bars: {len(df)}  days: {df['day'].nunique()}  {df['timestamp'].min()} -> {df['timestamp'].max()}")
    rep = run(df, a.symbol)
    print(f"Random-side baseline (same stops/trail), avg R: {rep['random_side_avg_r']}\n")
    for r in rep["rows"]:
        print(f"{r['config'][:100]}\n   n={r['n']} win={r['win_rate']} avgR={r['avg_r']} avg_net_pts={r['avg_net_points']} "
              f"total_pts={r['net_points_total']} PF={r['profit_factor']} stop~{r['avg_stop_pts']}\n   folds={r['folds_avg_r']} "
              f"ci90={r['ci90_avg_r']} exits={r['exits']}\n   => {r['verdict']}")
    with open(a.out, "w") as f:
        json.dump({"symbol": a.symbol, "run_at": datetime.now(timezone.utc).isoformat(),
                   "bars": len(df), "first": str(df["timestamp"].min()), "last": str(df["timestamp"].max()),
                   "protocol": "owner breakout rule; entries at break-bar close; stop-first inside bars; costs+slippage included; "
                               f"3 folds; bootstrap 90%; random-side baseline; ADOPT needs >= {quant_stats.MIN_TRADES} trades; "
                               "headline-news skip NOT tested", **rep}, f, indent=2, default=str)
    print(f"\nWritten: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
