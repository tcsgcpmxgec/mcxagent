"""Setup study: do immediate support/resistance give a real reason to BUY or SELL? (owner's request, 2026-11-16)

Event study on stored REAL 5-minute bars. No engine trend label, no standard target: every trade is defined only by
the immediate zones (core.levels + core.range_mode.significant_zones, the same zones the live engine builds).

Fixed BEFORE looking at any result (do not tune these after reading the output and re-read the same period):
  zones      built from bars BEFORE the signal bar only (prior day H/L/C + pivots, today's VWAP, swings,
             today's high/low, opening range); clustered within 0.5 ATR; kept if structural or touched twice
  near       a bar "tests" a zone when its low/high comes within max(3 pts, 0.3 ATR) of it
  setups     REJECTION_LONG   bar tests a support zone and closes back above it, close in the upper half of the bar
             REJECTION_SHORT  mirror at a resistance zone
             BREAK_HOLD_LONG  previous bar closed above a resistance zone (bar before it closed below it); this bar
                              retests the zone and closes above it again, upper half
             BREAK_HOLD_SHORT mirror
  stop       beyond the zone that defines the trade by 0.25 ATR; at least 20 pts; no trade if over 35 pts
  target     the NEXT zone in the trade direction (no fixed number); no trade if it is under 20 pts away
  entry      the signal bar's close; first 30 minutes skipped (opening range forming); no entry after 23:00 IST
  exit       stop or target, stop assumed first inside a bar; else the session's last bar close (flat by day end)
  cost       8 pts per round trip (unverified estimate, see CLAUDE.md)
  one trade at a time per session (the next signal is only taken after the previous trade exits)
Split: sessions in date order, first 60% = "fit", last 40% = "check". A setup only counts if it is positive in both.

Run:  python3 -m research.setup_study --bucket mcx01-514711-mcx-history --project mcx01-514711 --symbol CRUDEOILM
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
from typing import Any, Final

import pandas as pd

from core.freshness import IST_TZ
from core.levels import build_levels
from core.range_mode import significant_zones

NEAR_PTS: Final[float] = 3.0
NEAR_ATR: Final[float] = 0.3
STOP_BUFFER_ATR: Final[float] = 0.25
MIN_STOP: Final[float] = 20.0
MAX_STOP: Final[float] = 35.0
MIN_ROOM: Final[float] = 20.0
COST: Final[float] = 8.0
SKIP_FIRST_BARS: Final[int] = 6
LAST_ENTRY_MIN: Final[int] = 23 * 60
SWING_WINDOW: Final[int] = 150
FIT_FRACTION: Final[float] = 0.6


@dataclass
class Trade:
    day: str
    time: str
    setup: str
    side: str
    zone_kind: str
    entry: float
    stop: float
    target: float
    risk: float
    room: float
    result: str = ""
    points: float = 0.0   # before cost
    mfe: float = 0.0      # best move in favour before exit
    hit20: bool = False   # reached +20 before the stop


def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.rolling(n, min_periods=n).mean()


def _zone_label(z: Any, levels: list[Any], atr: float) -> str:
    kinds = sorted({lv.kind for lv in levels if z.low - 0.5 * atr <= lv.price <= z.high + 0.5 * atr})
    return "+".join(k for k in kinds if not k.startswith("SWING")) or "SWING"


def find_signal(prev2: dict, prev: dict, bar: dict, zones: list[Any], atr: float) -> tuple[str, str, Any] | None:
    """(setup, side, zone) or None. Rejection is checked before break-and-hold; nearest zone first."""
    o, h, lo, c = (float(bar[k]) for k in ("open", "high", "low", "close"))
    rng = h - lo
    if rng <= 0:
        return None
    pos = (c - lo) / rng
    near = max(NEAR_PTS, NEAR_ATR * atr)
    below = sorted((z for z in zones if z.high <= c), key=lambda z: c - z.high)
    above = sorted((z for z in zones if z.low >= c), key=lambda z: z.low - c)
    for z in below[:1]:
        if lo <= z.high + near and pos >= 0.5:
            pc, p2c = float(prev["close"]), float(prev2["close"])
            if pc > z.high and p2c <= z.high:
                return "BREAK_HOLD_LONG", "LONG", z
            return "REJECTION_LONG", "LONG", z
    for z in above[:1]:
        if h >= z.low - near and pos <= 0.5:
            pc, p2c = float(prev["close"]), float(prev2["close"])
            if pc < z.low and p2c >= z.low:
                return "BREAK_HOLD_SHORT", "SHORT", z
            return "REJECTION_SHORT", "SHORT", z
    return None


def study(df: pd.DataFrame) -> list[Trade]:
    df = df.sort_values("timestamp").reset_index(drop=True).copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df["day"] = df["timestamp"].dt.tz_convert(IST_TZ).dt.date
    df["atr"] = _atr(df)
    recs = df.to_dict("records")
    days = sorted(df["day"].unique())
    idx_by_day: dict[Any, list[int]] = defaultdict(list)
    for i, d in enumerate(df["day"]):
        idx_by_day[d].append(i)
    trades: list[Trade] = []
    for di in range(1, len(days)):
        prior = [recs[i] for i in idx_by_day[days[di - 1]]]
        today = idx_by_day[days[di]]
        if not prior or len(today) <= SKIP_FIRST_BARS + 2:
            continue
        prior_hlc = (max(float(r["high"]) for r in prior), min(float(r["low"]) for r in prior), float(prior[-1]["close"]))
        busy_until = -1
        for k in range(SKIP_FIRST_BARS, len(today)):
            i = today[k]
            bar = recs[i]
            ts = bar["timestamp"].tz_convert(IST_TZ)
            if ts.hour * 60 + ts.minute >= LAST_ENTRY_MIN:
                break
            if i <= busy_until:
                continue
            atr = float(bar["atr"]) if pd.notna(bar["atr"]) else 0.0
            if atr <= 0:
                continue
            session_before = [recs[j] for j in today[:k]]          # zones from bars BEFORE the signal bar
            window = recs[max(0, i - SWING_WINDOW): i]
            levels = build_levels(prior_hlc=prior_hlc, window=window, current_session=session_before)
            zones = significant_zones(levels, session_before, atr)
            sig = find_signal(recs[i - 2], recs[i - 1], bar, zones, atr)
            if sig is None:
                continue
            setup, side, z = sig
            c = float(bar["close"])
            if side == "LONG":
                stop = z.low - STOP_BUFFER_ATR * atr
                risk = max(c - stop, MIN_STOP)
                stop = c - risk
                nxt = [w for w in zones if w.low > c + 1e-9 and w is not z]
                target = min(w.low for w in nxt) if nxt else None
                room = (target - c) if target is not None else 0.0
            else:
                stop = z.high + STOP_BUFFER_ATR * atr
                risk = max(stop - c, MIN_STOP)
                stop = c + risk
                nxt = [w for w in zones if w.high < c - 1e-9 and w is not z]
                target = max(w.high for w in nxt) if nxt else None
                room = (c - target) if target is not None else 0.0
            if risk > MAX_STOP or target is None or room < MIN_ROOM:
                continue
            t = Trade(str(days[di]), ts.strftime("%H:%M"), setup, side, _zone_label(z, levels, atr),
                      c, round(stop, 2), round(target, 2), round(risk, 2), round(room, 2))
            exit_i = today[-1]
            for j in today[k + 1:]:
                b = recs[j]
                hi, lo = float(b["high"]), float(b["low"])
                fav = (hi - c) if side == "LONG" else (c - lo)
                stop_hit = lo <= stop if side == "LONG" else hi >= stop
                if stop_hit:
                    t.result, t.points, exit_i = "STOP", -risk, j
                    break
                t.mfe = max(t.mfe, fav)
                if fav >= 20:
                    t.hit20 = True
                if (hi >= target) if side == "LONG" else (lo <= target):
                    t.result, t.points, exit_i = "TARGET", room, j
                    break
            if not t.result:
                last = float(recs[today[-1]]["close"])
                t.result, t.points = "DAY_END", (last - c) if side == "LONG" else (c - last)
            busy_until = exit_i
            trades.append(t)
    return trades


def summarize(trades: list[Trade]) -> dict[str, Any]:
    days = sorted({t.day for t in trades})
    cut = days[int(len(days) * FIT_FRACTION)] if days else ""

    def stats(ts: list[Trade]) -> dict[str, Any]:
        if not ts:
            return {"n": 0}
        net = [t.points - COST for t in ts]
        wins = sum(1 for x in net if x > 0)
        return {"n": len(ts), "win_pct": round(100 * wins / len(ts)), "avg_net_pts": round(sum(net) / len(ts), 1),
                "total_net_pts": round(sum(net)), "hit20_pct": round(100 * sum(t.hit20 for t in ts) / len(ts)),
                "avg_risk": round(sum(t.risk for t in ts) / len(ts), 1), "avg_room": round(sum(t.room for t in ts) / len(ts), 1)}

    groups: dict[str, list[Trade]] = defaultdict(list)
    for t in trades:
        groups["ALL"].append(t)
        groups[t.setup].append(t)
        groups[f"{t.setup} @ {t.zone_kind}"].append(t)
    out = {}
    for g, ts in groups.items():
        fit = [t for t in ts if t.day < cut]
        chk = [t for t in ts if t.day >= cut]
        s = stats(ts)
        s["fit"], s["check"] = stats(fit), stats(chk)
        s["holds"] = bool(s["fit"].get("n", 0) >= 15 and s["check"].get("n", 0) >= 10
                          and s["fit"].get("avg_net_pts", 0) > 0 and s["check"].get("avg_net_pts", 0) > 0)
        out[g] = s
    daily = defaultdict(lambda: [0, 0.0])
    for t in trades:
        daily[t.day][0] += 1
        daily[t.day][1] += t.points - COST
    return {"split_day": str(cut), "groups": out,
            "daily": {d: {"trades": v[0], "net_pts": round(v[1])} for d, v in sorted(daily.items())}}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs real history
    from core.history_store import HistoryStore
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="CRUDEOILM")
    ap.add_argument("--bucket")
    ap.add_argument("--project")
    ap.add_argument("--local-dir")
    ap.add_argument("--contract", help="tradingsymbol; default: the stored contract with the most bars")
    ap.add_argument("--out", default="setup_study.json")
    a = ap.parse_args(argv)
    store = HistoryStore(bucket=a.bucket, project_id=a.project, local_dir=a.local_dir)
    keys = [k for k in store.list_keys() if f"/{a.symbol}/contract/" in k and (not a.contract or a.contract in k)]
    frames = [(k, store.read(k)) for k in keys]
    frames = [(k, f) for k, f in frames if f is not None and not f.empty]
    if not frames:
        print("No stored history.")
        return 2
    key, df = max(frames, key=lambda kv: len(kv[1]))
    trades = study(df)
    rep = summarize(trades)
    rep["contract"] = key
    rep["rules"] = __doc__
    with open(a.out, "w") as f:
        json.dump({**rep, "trades": [t.__dict__ for t in trades]}, f, indent=1, default=str)
    print(f"{key}: {len(trades)} trades, split at {rep['split_day']} (fit before, check from). Cost {COST:g} pts/trade.\n")
    print(f"{'group':58s} {'n':>4s} {'win%':>5s} {'avg':>6s} {'total':>7s} {'+20%':>5s} {'risk':>5s} {'room':>5s} | fit avg (n) | check avg (n)")
    for g, s in sorted(rep["groups"].items(), key=lambda kv: (kv[0] != "ALL", "@" in kv[0], -kv[1]["n"])):
        if s["n"] < 10 and g != "ALL":
            continue
        f, c = s["fit"], s["check"]
        print(f"{g[:58]:58s} {s['n']:4d} {s['win_pct']:5d} {s['avg_net_pts']:+6.1f} {s['total_net_pts']:+7d} {s['hit20_pct']:5d} "
              f"{s['avg_risk']:5.1f} {s['avg_room']:5.1f} | {f.get('avg_net_pts', 0):+5.1f} ({f.get('n', 0):3d}) | "
              f"{c.get('avg_net_pts', 0):+5.1f} ({c.get('n', 0):3d}) {'HOLDS' if s['holds'] else ''}")
    print(f"\nWritten: {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
