"""Multi-timeframe structure engine, research version (owner's design, 2026-11-16). Backtest on LIQUID 5-minute bars.

FIXED before the first run (do not tune after reading the output and re-read the same period):

Candles   15m, 1h, 2h, 3h built from closed 5-minute bars, anchored at the 09:00 session open. A higher-timeframe
          candle is used only once it is complete (no lookahead). Decisions are made at each 15-minute close.
Structure per 1h / 2h / 3h: fractal swings (1 bar each side) over the last 30 candles of that timeframe;
          last two swing highs AND lows rising = UP, both falling = DOWN, else RANGE.
Side      bias UP when at least two of 1h/2h/3h are UP and none is DOWN; DOWN mirrored; otherwise MIXED.
          BUY setups need bias UP or MIXED; SELL setups need bias DOWN or MIXED.
Zones     1h/2h/3h swing highs and lows (last 30 candles), prior-day high/low/close, today's high/low and the first
          hour's high/low (from completed 15m candles); prices within 0.5 x ATR15 merged into one zone.
          ATR15 = 14-period ATR of 15-minute candles.
Setups    REJECTION   15m candle reaches within 0.25 ATR15 of the nearest support zone below its close, closes above
                      the zone in the upper half of its range -> BUY (resistance mirrored -> SELL)
          BREAK_RETEST one of the previous 4 15m candles closed above a resistance zone (the candle before it closed
                      at or below it); this candle comes back to within 0.25 ATR15 of the zone and closes above it,
                      upper half -> BUY (support broken mirrored -> SELL)
Room      the next zone in the trade direction must be at least PROFIT_LOCK (25) points away.
Stop      beyond the defining zone by 0.25 ATR15, at least 1 x ATR15; no trade if more than 2.5 x ATR15.
Exits     A  profit lock: close at +25 pts (Rs 250 on 1 lot) when touched; stop; flat at the session's last bar
          B  = A plus the live loss management (breakeven at +8 lock 2, trail 12 behind best after +20,
             60 min stale exit if +8 never reached), evaluated on 5-minute closes
          C  target = the next zone (expected move) instead of +25; stop; day end   (how many points it could take)
Entry     the 15m close; from 10:00 (first hour forms the opening range) until 23:00 IST; one position at a time.
Costs     NOT part of any rule. Reported separately at 8 pts per round trip.
Split     sessions in date order, first 60% FIT, last 40% CHECK.

Confirmed version (--confirm, owner's refinement, fixed before its first run):
Entry     the setup candle above only ARMS the trade; the NEXT 15m candle must confirm by closing beyond the setup
          candle's high (BUY) / low (SELL); entry at that close. Otherwise the setup is dropped.
Stop      beyond the zone and the setup candle by 0.25 ATR15, at least 1 x ATR15, no trade if over 2.5 x ATR15.
Expected  profit = distance to the next zone (logged, NOT a target); needs at least 1 x ATR15 of room (or no zone).
Exits     D1 market-based: after +1 ATR15 stop to breakeven (+2); then trail 1.5 ATR15 behind the best price; once the
             expected zone is reached trail 0.75 ATR15; day end. No target.
          D2 the live manager with no target: breakeven +8 (lock 2), trail 12 after +20, give back half after +20,
             60-min stale exit if +8 never reached; day end.

Run:  python3 -m research.mtf_study --parquet <CRUDEOILM contract parquet> --out mtf_study.json
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, time
import json
from typing import Any, Final

import numpy as np
import pandas as pd

from research.edge_search import load_liquid

PROFIT_LOCK: Final[float] = 25.0
COST_REPORT: Final[float] = 8.0
NEAR_ATR: Final[float] = 0.25
MERGE_ATR: Final[float] = 0.5
STOP_BUF_ATR: Final[float] = 0.25
MIN_STOP_ATR: Final[float] = 1.0
MAX_STOP_ATR: Final[float] = 2.5
HTF: Final[tuple[int, ...]] = (60, 120, 180)
LOOKBACK: Final[int] = 30
FIT_FRACTION: Final[float] = 0.6
FIRST_ENTRY: Final[time] = time(10, 0)
LAST_ENTRY: Final[time] = time(23, 0)


@dataclass
class Bar:
    start: pd.Timestamp
    end: pd.Timestamp
    o: float
    h: float
    l: float
    c: float


@dataclass
class Trade:
    day: str
    time: str
    setup: str
    side: str
    bias: str
    detail: str
    entry: float
    stop: float
    zone_target: float
    results: dict[str, float] = field(default_factory=dict)  # exit mode -> points before cost


def resample(g: pd.DataFrame, minutes: int) -> list[Bar]:
    d = g["timestamp"].iloc[0].normalize() + pd.Timedelta(hours=9)
    key = ((g["timestamp"] - d) // pd.Timedelta(minutes=minutes)).astype(int)
    out = []
    for k, x in g.groupby(key):
        if k < 0:
            continue
        s = d + pd.Timedelta(minutes=minutes * k)
        out.append(Bar(s, x["timestamp"].iloc[-1] + pd.Timedelta(minutes=5), float(x["open"].iloc[0]),
                       float(x["high"].max()), float(x["low"].min()), float(x["close"].iloc[-1])))
    return out


def swings(bars: list[Bar]) -> tuple[list[float], list[float]]:
    hs, ls = [], []
    for i in range(1, len(bars) - 1):
        if bars[i].h > bars[i - 1].h and bars[i].h >= bars[i + 1].h:
            hs.append(bars[i].h)
        if bars[i].l < bars[i - 1].l and bars[i].l <= bars[i + 1].l:
            ls.append(bars[i].l)
    return hs, ls


def structure(bars: list[Bar]) -> str:
    hs, ls = swings(bars[-LOOKBACK:])
    if len(hs) < 2 or len(ls) < 2:
        return "RANGE"
    if hs[-1] > hs[-2] and ls[-1] > ls[-2]:
        return "UP"
    if hs[-1] < hs[-2] and ls[-1] < ls[-2]:
        return "DOWN"
    return "RANGE"


def merge(prices: list[float], gap: float) -> list[tuple[float, float]]:
    zs: list[list[float]] = []
    for p in sorted(prices):
        if zs and p - zs[-1][0] <= gap:
            zs[-1].append(p)
        else:
            zs.append([p])
    return [(min(z), max(z)) for z in zs]


def atr_of(bars: list[Bar], n: int = 14) -> float:
    if len(bars) < n + 1:
        return 0.0
    trs = [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(bars[-n - 1:-1], bars[-n:])]
    return float(np.mean(trs))


def exits(g5: pd.DataFrame, t0: pd.Timestamp, side: str, entry: float, stop: float, zone_target: float) -> dict[str, float]:
    sgn = 1.0 if side == "LONG" else -1.0
    after = g5[g5["timestamp"] >= t0]
    res: dict[str, float] = {}
    last = float(g5["close"].iloc[-1])
    # A: profit lock / stop / day end
    for mode, tgt in (("A", entry + sgn * PROFIT_LOCK), ("C", zone_target)):
        out = None
        for _, b in after.iterrows():
            if (b.low <= stop) if side == "LONG" else (b.high >= stop):
                out = -abs(entry - stop); break
            if (b.high >= tgt) if side == "LONG" else (b.low <= tgt):
                out = abs(tgt - entry); break
        res[mode] = out if out is not None else sgn * (last - entry)
    # B: A plus live loss management on 5-minute closes
    cur_stop, peak, out = stop, 0.0, None
    for n, (_, b) in enumerate(after.iterrows()):
        if (b.low <= cur_stop) if side == "LONG" else (b.high >= cur_stop):
            out = sgn * (cur_stop - entry); break
        best = (b.high - entry) if side == "LONG" else (entry - b.low)
        peak = max(peak, best)
        if peak >= PROFIT_LOCK:
            out = PROFIT_LOCK; break
        now = sgn * (b.close - entry)
        if peak >= 20 and now <= peak * 0.5:
            out = now; break
        if peak >= 8:
            be = entry + sgn * 2
            cur_stop = max(cur_stop, be) if side == "LONG" else min(cur_stop, be)
        if peak >= 20:
            tr = (entry + sgn * (peak - 12))
            cur_stop = max(cur_stop, tr) if side == "LONG" else min(cur_stop, tr)
        if (n + 1) * 5 >= 60 and peak < 8:
            out = now; break
    res["B"] = out if out is not None else sgn * (last - entry)
    return res


def exits_managed(g5: pd.DataFrame, t0: pd.Timestamp, side: str, entry: float, stop: float, expected: float | None,
                  atr: float) -> dict[str, float]:
    sgn = 1.0 if side == "LONG" else -1.0
    after = g5[g5["timestamp"] >= t0]
    last = float(g5["close"].iloc[-1])
    res: dict[str, float] = {}
    # D1: ATR-based management, no target
    cur, best, out = stop, entry, None
    for _, b in after.iterrows():
        if (b.low <= cur) if side == "LONG" else (b.high >= cur):
            out = sgn * (cur - entry); break
        best = max(best, b.high) if side == "LONG" else min(best, b.low)
        gain = sgn * (best - entry)
        new = cur
        if gain >= atr:
            new = entry + sgn * 2
            reached = expected is not None and ((best >= expected) if side == "LONG" else (best <= expected))
            gap = (0.75 if reached else 1.5) * atr
            trail = best - sgn * gap
            new = max(new, trail) if side == "LONG" else min(new, trail)
        cur = max(cur, new) if side == "LONG" else min(cur, new)
    res["D1"] = out if out is not None else sgn * (last - entry)
    # D2: live points manager, no target
    cur, peak, out = stop, 0.0, None
    for n, (_, b) in enumerate(after.iterrows()):
        if (b.low <= cur) if side == "LONG" else (b.high >= cur):
            out = sgn * (cur - entry); break
        peak = max(peak, (b.high - entry) if side == "LONG" else (entry - b.low))
        now = sgn * (b.close - entry)
        if peak >= 20 and now <= peak * 0.5:
            out = now; break
        if peak >= 8:
            be = entry + sgn * 2
            cur = max(cur, be) if side == "LONG" else min(cur, be)
        if peak >= 20:
            tr = entry + sgn * (peak - 12)
            cur = max(cur, tr) if side == "LONG" else min(cur, tr)
        if (n + 1) * 5 >= 60 and peak < 8:
            out = now; break
    res["D2"] = out if out is not None else sgn * (last - entry)
    return res


def study(days: list[tuple[date, pd.DataFrame]], confirm: bool = False) -> list[Trade]:
    trades: list[Trade] = []
    htf_hist: dict[int, list[Bar]] = {m: [] for m in HTF}
    m15_hist: list[Bar] = []
    prev_day: pd.DataFrame | None = None
    for d, g in days:
        b15 = resample(g, 15)
        htf_today = {m: resample(g, m) for m in HTF}
        if prev_day is None:
            prev_day = g
            m15_hist += b15
            for m in HTF:
                htf_hist[m] += htf_today[m]
            continue
        pdh, pdl, pdc = float(prev_day["high"].max()), float(prev_day["low"].min()), float(prev_day["close"].iloc[-1])
        busy_until = g["timestamp"].iloc[0] - pd.Timedelta(days=1)
        pending = None
        for k, bar in enumerate(b15):
            t_end = bar.end
            if not (FIRST_ENTRY <= t_end.time() <= LAST_ENTRY) or t_end <= busy_until:
                pending = None
                continue
            if confirm and pending is not None:
                p_setup, p_side, p_z, p_bar, p_atr, p_states, p_bias, p_expected = pending
                pending = None
                ok = bar.c > p_bar.h if p_side == "LONG" else bar.c < p_bar.l
                if ok:
                    e = bar.c
                    sgn = 1 if p_side == "LONG" else -1
                    if p_side == "LONG":
                        stop = min(p_z[0], p_bar.l) - STOP_BUF_ATR * p_atr
                        stop = min(stop, e - MIN_STOP_ATR * p_atr)
                    else:
                        stop = max(p_z[1], p_bar.h) + STOP_BUF_ATR * p_atr
                        stop = max(stop, e + MIN_STOP_ATR * p_atr)
                    room = None if p_expected is None else sgn * (p_expected - e)
                    if abs(e - stop) <= MAX_STOP_ATR * p_atr and (room is None or room >= p_atr):
                        tr = Trade(str(d), t_end.strftime("%H:%M"), p_setup, p_side, p_bias, "/".join(p_states), e,
                                   round(stop, 1), round(p_expected, 1) if p_expected is not None else 0.0)
                        tr.results = {**exits(g, t_end, p_side, e, stop, p_expected if p_expected is not None else e + sgn * 1e6),
                                      **exits_managed(g, t_end, p_side, e, stop, p_expected, p_atr)}
                        trades.append(tr)
                        after = g[g["timestamp"] >= t_end]
                        busy_until = t_end
                        cur_best, cur_stop = e, stop
                        for _, b in after.iterrows():  # wait for the D1 exit (one position at a time)
                            busy_until = b["timestamp"] + pd.Timedelta(minutes=5)
                            if (b.low <= cur_stop) if p_side == "LONG" else (b.high >= cur_stop):
                                break
                            cur_best = max(cur_best, b.high) if p_side == "LONG" else min(cur_best, b.low)
                            if sgn * (cur_best - e) >= p_atr:
                                reached = p_expected is not None and sgn * (cur_best - p_expected) >= 0
                                tr_px = cur_best - sgn * (0.75 if reached else 1.5) * p_atr
                                be = e + sgn * 2
                                cand = max(be, tr_px) if p_side == "LONG" else min(be, tr_px)
                                cur_stop = max(cur_stop, cand) if p_side == "LONG" else min(cur_stop, cand)
                        continue
            done15 = m15_hist + b15[: k + 1]
            atr = atr_of(done15)
            if atr <= 0:
                continue
            states, htf_done = [], {}
            for m in HTF:
                done = htf_hist[m] + [b for b in htf_today[m] if b.start + pd.Timedelta(minutes=m) <= t_end]
                htf_done[m] = done
                states.append(structure(done))
            ups, downs = states.count("UP"), states.count("DOWN")
            bias = "UP" if ups >= 2 and downs == 0 else ("DOWN" if downs >= 2 and ups == 0 else "MIXED")
            prices = [pdh, pdl, pdc]
            for m in HTF:
                hs, ls = swings(htf_done[m][-LOOKBACK:])
                prices += hs + ls
            today_done = b15[: k]  # zones from candles BEFORE the signal candle
            if today_done:
                prices += [max(b.h for b in today_done), min(b.l for b in today_done)]
                first_hour = [b for b in today_done if b.start < today_done[0].start + pd.Timedelta(hours=1)]
                prices += [max(b.h for b in first_hour), min(b.l for b in first_hour)]
            zones = merge(prices, MERGE_ATR * atr)
            near = NEAR_ATR * atr
            rngb = bar.h - bar.l
            if rngb <= 0:
                continue
            pos = (bar.c - bar.l) / rngb
            sig = None
            sup = sorted((z for z in zones if z[1] < bar.c), key=lambda z: bar.c - z[1])
            res = sorted((z for z in zones if z[0] > bar.c), key=lambda z: z[0] - bar.c)
            prev4 = b15[max(0, k - 4): k]
            prevall = b15[max(0, k - 5): k]
            if bias in ("UP", "MIXED") and sup and pos >= 0.5:
                z = sup[0]
                if bar.l <= z[1] + near:
                    broke = any(prevall[j].c > z[1] and (j == 0 or prevall[j - 1].c <= z[1]) for j in range(1, len(prevall)))
                    sig = ("BREAK_RETEST" if broke and prev4 else "REJECTION", "LONG", z)
            if sig is None and bias in ("DOWN", "MIXED") and res and pos <= 0.5:
                z = res[0]
                if bar.h >= z[0] - near:
                    broke = any(prevall[j].c < z[0] and (j == 0 or prevall[j - 1].c >= z[0]) for j in range(1, len(prevall)))
                    sig = ("BREAK_RETEST" if broke and prev4 else "REJECTION", "SHORT", z)
            if sig is None:
                continue
            setup, side, z = sig
            if confirm:
                expected = (res[0][0] if res else None) if side == "LONG" else (sup[0][1] if sup else None)
                pending = (setup, side, z, bar, atr, states, bias, expected)
                continue
            e = bar.c
            if side == "LONG":
                stop = min(z[0] - STOP_BUF_ATR * atr, e - MIN_STOP_ATR * atr)
                nxt = [x for x in res]
                tgt = nxt[0][0] if nxt else None
                room = (tgt - e) if tgt else 0.0
            else:
                stop = max(z[1] + STOP_BUF_ATR * atr, e + MIN_STOP_ATR * atr)
                nxt = [x for x in sup]
                tgt = nxt[0][1] if nxt else None
                room = (e - tgt) if tgt else 0.0
            if abs(e - stop) > MAX_STOP_ATR * atr or tgt is None or room < PROFIT_LOCK:
                continue
            tr = Trade(str(d), t_end.strftime("%H:%M"), setup, side, bias, "/".join(states), e, round(stop, 1), round(tgt, 1))
            tr.results = exits(g, t_end, side, e, stop, tgt)
            trades.append(tr)
            # one position at a time: wait for the A-mode exit (approximation: next 15m close after exit)
            sgn = 1 if side == "LONG" else -1
            after = g[g["timestamp"] >= t_end]
            busy_until = t_end
            for _, b in after.iterrows():
                busy_until = b["timestamp"] + pd.Timedelta(minutes=5)
                if ((b.low <= stop) if side == "LONG" else (b.high >= stop)) or sgn * ((b.high if side == "LONG" else b.low) - e) >= PROFIT_LOCK:
                    break
        m15_hist += b15
        for m in HTF:
            htf_hist[m] += htf_today[m]
        prev_day = g
    return trades


def report(trades: list[Trade], days: list[tuple[date, pd.DataFrame]]) -> dict[str, Any]:
    cut = str(days[int(len(days) * FIT_FRACTION)][0])
    out: dict[str, Any] = {"cut": cut, "modes": {}}
    modes = [m for m in ("A", "B", "C", "D1", "D2") if trades and m in trades[0].results]
    for mode in modes:
        def st(ts: list[Trade]) -> dict[str, Any]:
            g = [t.results[mode] for t in ts]
            if not g:
                return {"n": 0}
            return {"n": len(g), "win_pct": round(100 * np.mean([x > 0 for x in g])), "gross_pts": round(sum(g)),
                    "gross_per_trade": round(float(np.mean(g)), 1), "net_pts": round(sum(g) - COST_REPORT * len(g)),
                    "net_per_trade": round(float(np.mean(g)) - COST_REPORT, 1)}
        groups = {"ALL": trades}
        for t in trades:
            groups.setdefault(t.setup, []).append(t)
            groups.setdefault(f"{t.setup} {t.side}", []).append(t)
            groups.setdefault(f"bias {t.bias}", []).append(t)
        out["modes"][mode] = {k: {**st(v), "fit": st([t for t in v if t.day < cut]),
                                  "check": st([t for t in v if t.day >= cut])} for k, v in groups.items()}
    daily: dict[str, list[float]] = defaultdict(list)
    key = "D1" if trades and "D1" in trades[0].results else "A"
    for t in trades:
        daily[t.day].append(t.results[key])
    out["daily_A"] = {d: {"trades": len(v), "gross_pts": round(sum(v)), "net_pts": round(sum(v) - COST_REPORT * len(v))}
                      for d, v in sorted(daily.items())}
    return out


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs real history
    ap = argparse.ArgumentParser()
    ap.add_argument("--parquet", required=True)
    ap.add_argument("--out", default="mtf_study.json")
    ap.add_argument("--confirm", action="store_true", help="confirmed-entry version with managed exits (D1, D2)")
    a = ap.parse_args(argv)
    days = load_liquid(a.parquet)
    trades = study(days, confirm=a.confirm)
    rep = report(trades, days)
    print(f"{len(days)} liquid sessions; FIT before {rep['cut']}. Costs NOT in rules; net shown at {COST_REPORT:g} pts/trade.")
    names = {"A": "A profit lock +25 / stop / day end", "B": "B = A + live loss management",
             "C": "C target next zone (expected move)", "D1": "D1 no target, market-based (ATR) management",
             "D2": "D2 no target, live points manager"}
    for mode in [m for m in ("A", "B", "C", "D1", "D2") if m in rep["modes"]]:
        print(f"\n== {names[mode]}")
        print(f"{'group':26s} {'n':>4s} {'win%':>5s} {'gross/tr':>8s} {'net/tr':>7s} {'net pts':>8s} | fit n/win%/net | check n/win%/net")
        for k, s in sorted(rep["modes"][mode].items(), key=lambda kv: (kv[0] != "ALL", -kv[1].get("n", 0))):
            if s.get("n", 0) < 5:
                continue
            f, c = s["fit"], s["check"]
            print(f"{k:26s} {s['n']:4d} {s['win_pct']:5d} {s['gross_per_trade']:+8.1f} {s['net_per_trade']:+7.1f} {s['net_pts']:+8d} | "
                  f"{f.get('n', 0):3d}/{f.get('win_pct', 0):3d}/{f.get('net_per_trade', 0):+5.1f} | "
                  f"{c.get('n', 0):3d}/{c.get('win_pct', 0):3d}/{c.get('net_per_trade', 0):+5.1f}")
    dl = rep["daily_A"]
    pos = sum(1 for v in dl.values() if v["net_pts"] > 0)
    print(f"\nDays with trades: {len(dl)}, positive (net, mode A): {pos}, avg trades/day {np.mean([v['trades'] for v in dl.values()]):.1f}, "
          f"avg gross pts/day {np.mean([v['gross_pts'] for v in dl.values()]):+.1f}")
    with open(a.out, "w") as fh:
        json.dump({**rep, "trades": [t.__dict__ for t in trades], "rules": __doc__}, fh, indent=1, default=str)
    print(f"Written: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
