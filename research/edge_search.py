"""Edge search on LIQUID stored 5-minute bars (owner's request, 2026-11-16).

Everything below is FIXED before the first run. Liquid day = >= 100 bars and < 20% zero-volume bars.
Sessions in date order: first 60% = FIT (used to choose), last 40% = CHECK (never used to choose).

Signal families (direction comes from the rule, never from a trend label):
  ORB_AM r        range of the first r minutes from 09:00 (r = 15, 30, 60); first close beyond it before 17:00 -> follow
  ORB_US r        range of the first r minutes after the NYMEX open (18:30 IST until 1 Nov 2026, 19:30 IST after,
                  US DST); first close beyond it within 3 h -> follow (r = 15, 30)
  PDHL_BREAK      first close beyond the prior day's high/low after 09:30 -> follow
  PDHL_FADE       bar trades beyond the prior day's high/low and closes back inside -> fade
  VWAP_FADE k     close more than k ATR from the session VWAP (k = 2, 3) -> fade (max 2 a day)
  TIME_MOM c k d  at checkpoint c (12:00, 15:00, US open, 20:00) the move since the 09:00 open is beyond k ATR
                  (k = 1, 2): d = follow or fade
  BIG_BAR m d     bar range >= m ATR (m = 2, 3), close in the outer 25% of the bar: d = follow or fade
  EIA d           Wednesday, first 5-minute bar after the EIA release (20:00 IST until 1 Nov, 21:00 after): follow/fade
Exits (every family): stop S in {15, 25, 35} pts x target T in {25, 40, 60, day end}; stop assumed first inside a bar;
  day end = last bar of the session. Entry at the signal bar's close. One position at a time per rule.
Cost: 8 pts per round trip (includes ~1 pt slippage; unverified estimate).

Honesty: about 400 combinations are tested on ~62 sessions, so several will look good in FIT by chance. Only rules
positive in BOTH halves, with >= 15 trades in each, are reported as candidates, and even those need live paper proof.

Run:  python3 -m research.edge_search --parquet <CRUDEOILM contract parquet> --out edge_search.json
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, time
import itertools
import json
from typing import Any, Callable, Final, Iterator

import numpy as np
import pandas as pd

IST: Final[str] = "Asia/Kolkata"
COST: Final[float] = 8.0
STOPS: Final[tuple[float, ...]] = (15.0, 25.0, 35.0)
TARGETS: Final[tuple[float | None, ...]] = (25.0, 40.0, 60.0, None)
FIT_FRACTION: Final[float] = 0.6
DST_END: Final[date] = date(2026, 11, 2)   # first IST trading day on US standard time


def us_open(d: date) -> time:
    return time(19, 30) if d >= DST_END else time(18, 30)


def eia_time(d: date) -> time:
    return time(21, 0) if d >= DST_END else time(20, 0)


def load_liquid(path: str) -> list[tuple[date, pd.DataFrame]]:
    df = pd.read_parquet(path)[["timestamp", "open", "high", "low", "close", "volume"]]
    df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.tz_convert(IST)
    df = df.sort_values("timestamp").reset_index(drop=True)
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14, min_periods=14).mean()
    df["day"] = df["timestamp"].dt.date
    days = []
    for d, g in df.groupby("day"):
        if len(g) >= 100 and (g["volume"] == 0).mean() < 0.2:
            g = g.reset_index(drop=True)
            tp = (g["high"] + g["low"] + g["close"]) / 3
            vol = g["volume"].clip(lower=0)
            g["vwap"] = (tp * vol).cumsum() / vol.cumsum().replace(0, np.nan)
            g["t"] = g["timestamp"].dt.time
            days.append((d, g))
    return days


# ---- signal generators: yield (bar index, side) for one day; `pdh`, `pdl` are the prior day's high and low
Signal = Callable[[date, pd.DataFrame, float, float], Iterator[tuple[int, str]]]


def orb(start: Callable[[date], time], minutes: int, window_h: float) -> Signal:
    def gen(d: date, g: pd.DataFrame, pdh: float, pdl: float) -> Iterator[tuple[int, str]]:
        s = start(d)
        t0 = pd.Timestamp.combine(d, s).tz_localize(IST)
        rng = g[(g["timestamp"] >= t0) & (g["timestamp"] < t0 + pd.Timedelta(minutes=minutes))]
        if len(rng) < max(1, minutes // 5 - 1):
            return
        hi, lo = rng["high"].max(), rng["low"].min()
        end = t0 + pd.Timedelta(hours=window_h) + pd.Timedelta(minutes=minutes)
        for i in g.index[(g["timestamp"] >= t0 + pd.Timedelta(minutes=minutes)) & (g["timestamp"] < end)]:
            c = g.at[i, "close"]
            if c > hi:
                yield i, "LONG"
                return
            if c < lo:
                yield i, "SHORT"
                return
    return gen


def pdhl(mode: str) -> Signal:
    def gen(d: date, g: pd.DataFrame, pdh: float, pdl: float) -> Iterator[tuple[int, str]]:
        done = set()
        for i in g.index[g["t"] >= time(9, 30)]:
            h, lo, c = g.at[i, "high"], g.at[i, "low"], g.at[i, "close"]
            if mode == "break":
                if c > pdh and "L" not in done:
                    done.add("L"); yield i, "LONG"
                elif c < pdl and "S" not in done:
                    done.add("S"); yield i, "SHORT"
            else:
                if h > pdh and c < pdh and "S" not in done:
                    done.add("S"); yield i, "SHORT"
                elif lo < pdl and c > pdl and "L" not in done:
                    done.add("L"); yield i, "LONG"
    return gen


def vwap_fade(k: float) -> Signal:
    def gen(d: date, g: pd.DataFrame, pdh: float, pdl: float) -> Iterator[tuple[int, str]]:
        n = 0
        for i in g.index[g["t"] >= time(9, 30)]:
            a, v, c = g.at[i, "atr"], g.at[i, "vwap"], g.at[i, "close"]
            if not (a > 0) or not (v > 0):
                continue
            if c - v > k * a:
                yield i, "SHORT"; n += 1
            elif v - c > k * a:
                yield i, "LONG"; n += 1
            if n >= 2:
                return
    return gen


def time_mom(check: Callable[[date], time], k: float, follow: bool) -> Signal:
    def gen(d: date, g: pd.DataFrame, pdh: float, pdl: float) -> Iterator[tuple[int, str]]:
        idx = g.index[g["t"] >= check(d)]
        if len(idx) == 0:
            return
        i = idx[0]
        a = g.at[i, "atr"]
        move = g.at[i, "close"] - g.at[0, "open"]
        if not (a > 0) or abs(move) < k * a:
            return
        up = move > 0
        yield i, ("LONG" if up == follow else "SHORT")
    return gen


def big_bar(m: float, follow: bool) -> Signal:
    def gen(d: date, g: pd.DataFrame, pdh: float, pdl: float) -> Iterator[tuple[int, str]]:
        for i in g.index[g["t"] >= time(9, 30)]:
            a, h, lo, c = g.at[i, "atr"], g.at[i, "high"], g.at[i, "low"], g.at[i, "close"]
            r = h - lo
            if not (a > 0) or r < m * a:
                continue
            pos = (c - lo) / r
            if pos >= 0.75:
                yield i, ("LONG" if follow else "SHORT")
            elif pos <= 0.25:
                yield i, ("SHORT" if follow else "LONG")
    return gen


def eia(follow: bool) -> Signal:
    def gen(d: date, g: pd.DataFrame, pdh: float, pdl: float) -> Iterator[tuple[int, str]]:
        if d.weekday() != 2:
            return
        idx = g.index[g["t"] == eia_time(d)]
        if len(idx) == 0:
            return
        i = idx[0]
        up = g.at[i, "close"] > g.at[i, "open"]
        if g.at[i, "close"] == g.at[i, "open"]:
            return
        yield i, ("LONG" if up == follow else "SHORT")
    return gen


def families() -> list[tuple[str, Signal]]:
    out: list[tuple[str, Signal]] = []
    for r in (15, 30, 60):
        out.append((f"ORB_AM {r}m", orb(lambda d: time(9, 0), r, 8.0 - r / 60)))
    for r in (15, 30):
        out.append((f"ORB_US {r}m", orb(us_open, r, 3.0)))
    out += [("PDHL_BREAK", pdhl("break")), ("PDHL_FADE", pdhl("fade"))]
    out += [(f"VWAP_FADE {k:g}ATR", vwap_fade(k)) for k in (2.0, 3.0)]
    checks = (("12:00", lambda d: time(12, 0)), ("15:00", lambda d: time(15, 0)), ("US_OPEN", us_open),
              ("20:00", lambda d: time(20, 0)))
    for (cn, cf), k, f in itertools.product(checks, (1.0, 2.0), (True, False)):
        out.append((f"TIME_MOM {cn} {k:g}ATR {'follow' if f else 'fade'}", time_mom(cf, k, f)))
    for m, f in itertools.product((2.0, 3.0), (True, False)):
        out.append((f"BIG_BAR {m:g}ATR {'follow' if f else 'fade'}", big_bar(m, f)))
    out += [("EIA follow", eia(True)), ("EIA fade", eia(False))]
    return out


def simulate(g: pd.DataFrame, i: int, side: str, stop: float, target: float | None) -> tuple[float, int]:
    """(points before cost, exit index). Stop first inside a bar; day end at the last bar's close."""
    e = g.at[i, "close"]
    hi, lo = g["high"].to_numpy(), g["low"].to_numpy()
    for j in range(i + 1, len(g)):
        if side == "LONG":
            if lo[j] <= e - stop:
                return -stop, j
            if target is not None and hi[j] >= e + target:
                return target, j
        else:
            if hi[j] >= e + stop:
                return -stop, j
            if target is not None and lo[j] <= e - target:
                return target, j
    last = g.at[len(g) - 1, "close"]
    return (last - e) if side == "LONG" else (e - last), len(g) - 1


def run(days: list[tuple[date, pd.DataFrame]]) -> list[dict[str, Any]]:
    cut = days[int(len(days) * FIT_FRACTION)][0]
    rows = []
    prior = {days[k][0]: days[k - 1][1] for k in range(1, len(days))}
    for (name, sig), stop, target in itertools.product(families(), STOPS, TARGETS):
        trades = []
        for d, g in days[1:]:
            p = prior[d]
            pdh, pdl = p["high"].max(), p["low"].min()
            busy = -1
            for i, side in sig(d, g, pdh, pdl):
                if i <= busy or i >= len(g) - 1:
                    continue
                pts, busy = simulate(g, i, side, stop, target)
                trades.append((d, pts - COST))
        fit = [x for d, x in trades if d < cut]
        chk = [x for d, x in trades if d >= cut]

        def s(v: list[float]) -> dict[str, Any]:
            return {"n": len(v), "win_pct": round(100 * sum(1 for x in v if x > 0) / len(v)) if v else 0,
                    "avg": round(float(np.mean(v)), 1) if v else 0.0, "total": round(float(np.sum(v))) if v else 0}
        allv = [x for _, x in trades]
        rows.append({"rule": name, "stop": stop, "target": target or "day end", **s(allv),
                     "fit": s(fit), "check": s(chk),
                     "candidate": bool(len(fit) >= 15 and len(chk) >= 15 and s(fit)["avg"] > 0 and s(chk)["avg"] > 0)})
    return rows


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs real history
    ap = argparse.ArgumentParser()
    ap.add_argument("--parquet", required=True)
    ap.add_argument("--out", default="edge_search.json")
    a = ap.parse_args(argv)
    days = load_liquid(a.parquet)
    rows = run(days)
    cut = days[int(len(days) * FIT_FRACTION)][0]
    print(f"{len(days)} liquid sessions {days[0][0]} .. {days[-1][0]}; FIT before {cut}, CHECK from {cut}. "
          f"{len(rows)} combinations. Cost {COST:g} pts/trade.\n")
    cands = [r for r in rows if r["candidate"]]
    print(f"Candidates (positive in FIT and CHECK, >= 15 trades each): {len(cands)}")
    hdr = f"{'rule':34s} {'stop':>4s} {'tgt':>7s} | {'n':>4s} {'win%':>4s} {'avg':>6s} {'total':>6s} | fit n/win%/avg | check n/win%/avg"
    print(hdr)
    for r in sorted(cands, key=lambda r: -r["check"]["avg"]):
        f, c = r["fit"], r["check"]
        print(f"{r['rule']:34s} {r['stop']:4.0f} {str(r['target']):>7s} | {r['n']:4d} {r['win_pct']:4d} {r['avg']:+6.1f} {r['total']:+6d} | "
              f"{f['n']:3d}/{f['win_pct']:3d}/{f['avg']:+5.1f} | {c['n']:3d}/{c['win_pct']:3d}/{c['avg']:+5.1f}")
    print("\nBest 10 in FIT alone (what a naive search would pick) and how they did in CHECK:")
    for r in sorted((r for r in rows if r["fit"]["n"] >= 15), key=lambda r: -r["fit"]["avg"])[:10]:
        f, c = r["fit"], r["check"]
        print(f"{r['rule']:34s} {r['stop']:4.0f} {str(r['target']):>7s} | fit {f['n']:3d}/{f['win_pct']:3d}%/{f['avg']:+5.1f} -> "
              f"check {c['n']:3d}/{c['win_pct']:3d}%/{c['avg']:+5.1f}")
    by_family = defaultdict(list)
    for r in rows:
        by_family[r["rule"]].append(r)
    print("\nPer rule, share of its 12 stop/target settings that are positive in CHECK (stability):")
    for name, rs in sorted(by_family.items(), key=lambda kv: -sum(x["check"]["avg"] > 0 for x in kv[1])):
        pos = sum(1 for x in rs if x["check"]["avg"] > 0 and x["check"]["n"] >= 10)
        posf = sum(1 for x in rs if x["fit"]["avg"] > 0 and x["fit"]["n"] >= 10)
        print(f"  {name:34s} fit {posf:2d}/12  check {pos:2d}/12  trades/setting ~{int(np.mean([x['n'] for x in rs]))}")
    with open(a.out, "w") as fh:
        json.dump({"sessions": [str(days[0][0]), str(days[-1][0]), len(days)], "cut": str(cut), "rows": rows,
                   "rules": __doc__}, fh, indent=1, default=str)
    print(f"\nWritten: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
