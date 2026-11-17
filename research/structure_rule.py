"""Market-structure rule (owner, 17 Nov 2026: "higher price candles, sell and buy candles"). Research only.

Swings: a bar whose high (low) is the highest (lowest) of n bars on each side; known only n bars later (no lookahead).
A swing must differ from the previous opposite swing by >= min_atr x ATR(14) to count (filters noise).
LONG  when the last swing low is HIGHER than the one before (higher low) and a bar closes above the last swing high.
SHORT when the last swing high is LOWER than the one before (lower high) and a bar closes below the last swing low.
Exit (and reverse if the opposite entry is true) when a bar closes beyond the last swing low (long) / high (short);
initial stop = that swing -/+ 1 pt, checked on bar extremes. Entries 09:30-22:45, flatten 23:15. 1 lot CRUDEOILM,
fills at the close -/+ 1 pt slippage, costs from core.costs. Continuous: NOV until the roll, then DEC.
"""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, time, timedelta

from cmv.bars import resample
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows

SLIP = 1.0
MULT = float(get_multiplier("CRUDEOILM"))


def atr_series(bars, n=14):
    out, trs = [], []
    for i, b in enumerate(bars):
        pc = bars[i - 1].c if i else b.c
        trs.append(max(b.h - b.l, abs(b.h - pc), abs(b.l - pc)))
        out.append(sum(trs[-n:]) / min(len(trs), n))
    return out


def run(rows, tf: int, n: int, min_atr: float, start: date, end: date, reverse: bool = True):
    bars = resample(rows, tf)
    A = atr_series(bars)
    highs, lows = [], []          # confirmed swings: (index, price)
    pos, trades = None, []

    def close(px, t, why):
        nonlocal pos
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["entry"])
        inr = pts * MULT - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=MULT, lots=1)
        trades.append({"opened": f"{pos['t']:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": pos["side"],
                       "entry": pos["entry"], "exit": round(px, 1), "pts": round(pts, 1), "net_inr": round(inr), "why": why})
        pos = None

    for i, b in enumerate(bars):
        # confirm the swing at i-n
        j = i - n
        if j >= n:
            w = bars[j - n:j + n + 1]
            a = A[j]
            if bars[j].h == max(x.h for x in w) and (not lows or bars[j].h - lows[-1][1] >= min_atr * a):
                if not highs or highs[-1][0] != j:
                    highs.append((j, bars[j].h))
            if bars[j].l == min(x.l for x in w) and (not highs or highs[-1][1] - bars[j].l >= min_atr * a):
                if not lows or lows[-1][0] != j:
                    lows.append((j, bars[j].l))
        d, t = b.start.date(), b.end
        if d < start or d > end:
            continue
        if pos:  # stop on extremes, flatten
            sg = 1 if pos["side"] == "LONG" else -1
            if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                close((min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])) - sg * SLIP, t, "stop")
            elif t.time() >= time(23, 15):
                close(b.c - sg * SLIP, t, "flatten")
        if len(highs) < 2 or len(lows) < 2:
            continue
        hl = lows[-1][1] > lows[-2][1]
        lh = highs[-1][1] < highs[-2][1]
        long_sig = hl and b.c > highs[-1][1]
        short_sig = lh and b.c < lows[-1][1]
        if pos:
            sg = 1 if pos["side"] == "LONG" else -1
            if (sg > 0 and b.c < lows[-1][1]) or (sg < 0 and b.c > highs[-1][1]):
                close(b.c - sg * SLIP, t, "structure break")
            elif sg > 0:
                pos["stop"] = max(pos["stop"], lows[-1][1] - 1)
            else:
                pos["stop"] = min(pos["stop"], highs[-1][1] + 1)
        if pos is None and time(9, 30) <= t.time() <= time(22, 45) and (reverse or not trades or trades[-1]["closed"] != f"{t:%Y-%m-%d %H:%M}"):
            if long_sig:
                pos = {"side": "LONG", "entry": b.c + SLIP, "stop": lows[-1][1] - 1, "t": t}
            elif short_sig:
                pos = {"side": "SHORT", "entry": b.c - SLIP, "stop": highs[-1][1] + 1, "t": t}
    return trades


def summ(tr):
    s = bt.stats([t["pts"] for t in tr], [t["net_inr"] for t in tr])
    days = {}
    for t in tr:
        days[t["opened"][:10]] = days.get(t["opened"][:10], 0) + t["net_inr"]
    s["green_days"] = f"{sum(v > 0 for v in days.values())}/{len(days)}"
    return s


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    rows = stitched_rows(nov, dec)
    start, end, day = date(2026, 8, 10), rows[-1]["timestamp"].date(), date(2026, 11, 17)
    sessions = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = sessions[len(sessions) // 2]
    out = {}
    print("1 lot CRUDEOILM, costs + 1 pt slippage a side. Rs per trade = pts x 10 - ~Rs 63.")
    for tf, n, m in itertools.product((5, 15), (2, 3, 4), (0.0, 0.5, 1.0, 1.5)):
        tr = run(rows, tf, n, m, start, end)
        t17 = [t for t in tr if t["opened"].startswith(str(day))]
        s, s17 = summ(tr), summ(t17)
        h1 = summ([t for t in tr if t["opened"][:10] < str(mid)])
        h2 = summ([t for t in tr if t["opened"][:10] >= str(mid)])
        name = f"tf{tf} swing{n} min{m:g}ATR"
        print(f"  {name:22s} 17Nov {s17.get('trades', 0):2d} tr {s17.get('net_inr', 0):+6,.0f} | 72 sessions tr {s.get('trades', 0):4d} "
              f"win {s.get('win_pct', 0):3d}% PF {str(s.get('profit_factor')):5s} net {s.get('net_inr', 0):+8,.0f} "
              f"DD {s.get('max_drawdown_inr', 0):+8,.0f} halves {h1.get('net_inr', 0):+7,.0f}/{h2.get('net_inr', 0):+7,.0f} green {s['green_days']}")
        out[name] = {"day": t17, "full": s, "halves": [h1, h2]}
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
