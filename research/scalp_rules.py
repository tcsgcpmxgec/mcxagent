"""30-point scalp rules on stored real MCX 5-minute history (CRUDEOILM, M1 stitched at the roll). Research only.

Owner's ask (17 Nov 2026): scalp ~30-point moves while they happen; find which kinds of rules work on our data, form a
rule set, then test it with Gemini grounding. Nothing here touches the live engine.

Trade: 1 lot, one at a time, target +30 pts (limit: filled at the target, no slippage), stop STOP pts (market: 1 pt
slippage; a gap through it fills at the bar open), optional breakeven (stop to entry + 2 once +BE pts was reached, from
the next bar), optional time stop (exit at the close after N bars), flat 23:15, at most MAX_PER_DAY scalps a day and a
daily loss limit. Entries at the 5m bar close + 1 pt. Costs: core.costs per round trip.
5-minute bars cannot show the order inside a bar, so when the stop and the target are both inside one bar the STOP is
assumed first (pessimistic).

Entry kinds (signal on the closed 5m bar):
  brk6    close beyond the high/low of the previous 6 bars (30 min)
  vwap    close crosses the session VWAP (reclaim / loss), within 0.5 ATR of it
  ema     pullback to EMA9 that held, on the VWAP side (VER-like, no RSI)
  orb     first close beyond today's first-30-minute range (once per side per day)
  momo    a wide bar (>= 1.5 ATR5) closing in its top/bottom 20%
Filters (noise reduction):
  vw      trade only on the VWAP side (long above, short below)
  t15     15m trend agrees: 15m close vs its MA20 and the MA20 rising/falling over 4 bars
  room    >= 30 pts to the nearest level in the trade direction (previous-day H/L/C, first-30-min H/L, session H/L
          before this bar)
  atr     ATR(5m) >= 10 pts (enough movement for 30 pts)
Windows: all 09:30-22:45 or us 17:30-22:45.

Selection is honest: every rule set is ranked on the FIRST half only; the report shows how the top ones then did on the
SECOND half (out of sample) and over the whole period.

Run:
  gsutil -m cp "gs://mcx01-514711-mcx-history/history/CRUDEOILM/contract/*.parquet" DIR
  python3 -m research.scalp_rules --hist DIR --out research/results/scalp_rules.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import itertools
import json
from typing import Any, Final

from cmv.bars import daily, resample
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from ver import rules as ver_rules

TARGET: Final[float] = 30.0
SLIP: Final[float] = 1.0
MAX_PER_DAY: Final[int] = 6
DAILY_LOSS_INR: Final[float] = 1600.0
FLAT: Final[time] = time(23, 15)
WINDOWS: Final[dict[str, tuple[time, time]]] = {"all": (time(9, 30), time(22, 45)), "us": (time(17, 30), time(22, 45))}


@dataclass
class F:  # per-5m-bar features, computed once
    t: datetime
    end: datetime
    o: float
    h: float
    l: float
    c: float
    vwap: float
    ema: float
    atr: float
    hi6: float | None
    lo6: float | None
    t15: str            # UP / DOWN / NONE from the last CLOSED 15m bar
    orh: float | None   # first-30-min high/low (None before 09:30)
    orl: float | None
    sess_h: float       # session high/low BEFORE this bar
    sess_l: float
    levels: tuple[float, ...]
    first_of_day: bool


def features(rows: list[dict[str, Any]]) -> list[F]:
    b5 = ver_rules.build(rows, 9)
    b15 = resample(rows, 15)
    c15 = [b.c for b in b15]
    ma = [sum(c15[max(0, i - 19):i + 1]) / min(i + 1, 20) for i in range(len(c15))]
    t15_at: list[tuple[datetime, str]] = []
    for i, b in enumerate(b15):
        st = "NONE"
        if i >= 23:
            if b.c > ma[i] and ma[i] > ma[i - 4]:
                st = "UP"
            elif b.c < ma[i] and ma[i] < ma[i - 4]:
                st = "DOWN"
        t15_at.append((b.end, st))
    days = {d.start.date(): d for d in daily(rows)}
    day_list = sorted(days)
    out: list[F] = []
    j = 0
    cur = "NONE"
    day = None
    for i, b in enumerate(b5):
        while j < len(t15_at) and t15_at[j][0] <= b.end:
            cur = t15_at[j][1]
            j += 1
        d = b.t.date()
        first = d != day
        if first:
            day, sh, sl, orh, orl = d, b.h, b.l, b.h, b.l
            k = day_list.index(d)
            pd = days[day_list[k - 1]] if k > 0 else None
        prev_sh, prev_sl = sh, sl
        if b.end.time() <= time(9, 30):
            orh, orl = max(orh, b.h), min(orl, b.l)
        sh, sl = max(sh, b.h), min(sl, b.l)
        have_or = b.end.time() >= time(9, 30)
        lv = [x for x in ((pd.h, pd.l, pd.c) if pd else ())]
        if have_or:
            lv += [orh, orl]
        prev6 = b5[max(0, i - 6):i]
        same_day = [x for x in prev6 if x.t.date() == d]
        out.append(F(b.t, b.end, b.o, b.h, b.l, b.c, b.vwap, b.ema, b.atr,
                     max(x.h for x in same_day) if len(same_day) == 6 else None,
                     min(x.l for x in same_day) if len(same_day) == 6 else None,
                     cur, orh if have_or else None, orl if have_or else None,
                     prev_sh if not first else b.h, prev_sl if not first else b.l, tuple(lv), first))
    return out


def signal(kind: str, fs: list[F], i: int, used: set[str]) -> str | None:
    x, p = fs[i], fs[i - 1]
    if kind == "brk6":
        if x.hi6 is not None and x.c > x.hi6:
            return "LONG"
        if x.lo6 is not None and x.c < x.lo6:
            return "SHORT"
    elif kind == "vwap":
        if p.t.date() == x.t.date() and x.atr > 0:
            if p.c <= p.vwap and x.c > x.vwap and x.c - x.vwap <= 0.5 * x.atr:
                return "LONG"
            if p.c >= p.vwap and x.c < x.vwap and x.vwap - x.c <= 0.5 * x.atr:
                return "SHORT"
    elif kind == "ema":
        if x.c > x.vwap and x.l <= x.ema < x.c:
            return "LONG"
        if x.c < x.vwap and x.h >= x.ema > x.c:
            return "SHORT"
    elif kind == "orb":
        if x.orh is not None and x.end.time() > time(9, 30):
            if x.c > x.orh and "L" not in used:
                used.add("L")
                return "LONG"
            if x.c < x.orl and "S" not in used:
                used.add("S")
                return "SHORT"
    elif kind == "momo":
        rng = x.h - x.l
        if x.atr > 0 and rng >= 1.5 * x.atr:
            if x.c > x.o and x.c >= x.h - 0.2 * rng:
                return "LONG"
            if x.c < x.o and x.c <= x.l + 0.2 * rng:
                return "SHORT"
    return None


def passes(filters: tuple[str, ...], x: F, side: str) -> bool:
    sg = 1 if side == "LONG" else -1
    for f in filters:
        if f == "vw" and sg * (x.c - x.vwap) <= 0:
            return False
        if f == "t15" and x.t15 != ("UP" if sg > 0 else "DOWN"):
            return False
        if f == "atr" and x.atr < 10:
            return False
        if f == "room":
            lv = list(x.levels) + [x.sess_h, x.sess_l]
            ahead = [sg * (v - x.c) for v in lv if sg * (v - x.c) > 2]
            if ahead and min(ahead) < TARGET:
                return False
    return True


def simulate(fs: list[F], start: date, end: date, kind: str, filters: tuple[str, ...], window: str, stop: float,
             be: float | None, tstop: int | None) -> list[dict[str, Any]]:
    mult = float(get_multiplier("CRUDEOILM"))
    w0, w1 = WINDOWS[window]
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    day, n_day, pnl_day, used = None, 0, 0.0, set()

    def close(px: float, x: F, why: str) -> None:
        nonlocal pos, pnl_day
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["e"])
        inr = pts * mult - round_trip_cost_inr(side=pos["side"], entry=pos["e"], exit=px, multiplier=mult, lots=1)
        trades.append({"day": str(x.t.date()), "opened": pos["at"], "closed": f"{x.end:%H:%M}", "side": pos["side"],
                       "entry": pos["e"], "exit": round(px, 1), "pts": round(pts, 1), "net_inr": round(inr, 0), "why": why})
        pnl_day += inr
        pos = None

    for i in range(1, len(fs)):
        x = fs[i]
        d = x.t.date()
        if d < start or d > end:
            continue
        if d != day:
            if pos is not None:  # a short session ended before 23:15: close at its last bar
                p = fs[i - 1]
                close(p.c - (1 if pos["side"] == "LONG" else -1) * SLIP, p, "session end")
            day, n_day, pnl_day, used = d, 0, 0.0, set()
        if pos is not None:
            sg = 1 if pos["side"] == "LONG" else -1
            if sg * (x.o - pos["stop"]) <= 0:
                close(x.o - sg * SLIP, x, "stop (gap)")
            elif (sg > 0 and x.l <= pos["stop"]) or (sg < 0 and x.h >= pos["stop"]):
                close(pos["stop"] - sg * SLIP, x, "stop" if pos["stop"] != pos["s0"] else "stop")
            elif (sg > 0 and x.h >= pos["tgt"]) or (sg < 0 and x.l <= pos["tgt"]):
                close(pos["tgt"], x, "target")
            else:
                pos["bars"] += 1
                if be is not None and sg * ((x.h if sg > 0 else x.l) - pos["e"]) >= be:
                    pos["stop"] = max(pos["stop"], pos["e"] + 2) if sg > 0 else min(pos["stop"], pos["e"] - 2)
                if x.end.time() >= FLAT:
                    close(x.c - sg * SLIP, x, "23:15 flatten")
                elif tstop is not None and pos["bars"] >= tstop:
                    close(x.c - sg * SLIP, x, "time stop")
        if pos is not None or x.end.time() >= FLAT:
            continue
        if not (w0 <= x.end.time() <= w1) or n_day >= MAX_PER_DAY or pnl_day <= -DAILY_LOSS_INR:
            continue
        side = signal(kind, fs, i, used)
        if side and passes(filters, x, side):
            sg = 1 if side == "LONG" else -1
            e = x.c + sg * SLIP
            pos = {"side": side, "e": e, "stop": e - sg * stop, "s0": e - sg * stop, "tgt": e + sg * TARGET,
                   "at": f"{x.end:%H:%M}", "bars": 0}
            n_day += 1
    return trades


def summary(tr: list[dict[str, Any]]) -> dict[str, Any]:
    s = bt.stats([t["pts"] for t in tr], [t["net_inr"] for t in tr])
    if tr:
        s["targets_hit_pct"] = round(100 * sum(t["why"] == "target" for t in tr) / len(tr))
    return s


FILTER_SETS: Final[list[tuple[str, ...]]] = [(), ("vw",), ("t15",), ("vw", "t15"), ("room",), ("vw", "room"),
                                             ("t15", "room"), ("vw", "t15", "room"), ("vw", "t15", "atr"),
                                             ("vw", "t15", "room", "atr")]
KINDS: Final[list[str]] = ["brk6", "vwap", "ema", "orb", "momo"]
STOPS: Final[list[float]] = [15.0, 20.0, 25.0]
BES: Final[list[float | None]] = [None, 15.0]
TSTOPS: Final[list[int | None]] = [None, 12]


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--end", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args(argv)
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    rows = stitched_rows(nov, dec)
    fs = features(rows)
    start = date.fromisoformat(a.start)
    end = date.fromisoformat(a.end) if a.end else fs[-1].t.date()
    sessions = sorted({x.t.date() for x in fs if start <= x.t.date() <= end})
    mid = sessions[len(sessions) // 2]
    h1, h2 = (start, mid - timedelta(days=1)), (mid, end)
    print(f"period {start}..{end}: {len(sessions)} sessions; rules chosen on {h1[0]}..{h1[1]}, checked on {h2[0]}..{h2[1]}; "
          f"target {TARGET:g} pts, 1 lot, costs included")
    res = []
    for kind, flt, win, stop, be, ts in itertools.product(KINDS, FILTER_SETS, WINDOWS, STOPS, BES, TSTOPS):
        tr = simulate(fs, start, end, kind, flt, win, stop, be, ts)
        a1 = [t for t in tr if t["day"] < str(mid)]
        a2 = [t for t in tr if t["day"] >= str(mid)]
        res.append({"rule": {"entry": kind, "filters": list(flt), "window": win, "stop": stop, "breakeven_at": be,
                             "time_stop_bars": ts},
                    "in_sample": summary(a1), "out_of_sample": summary(a2), "full": summary(tr)})
    ok = [r for r in res if r["in_sample"].get("trades", 0) >= 20]
    ok.sort(key=lambda r: r["in_sample"].get("net_inr", 0), reverse=True)

    def name(r: dict[str, Any]) -> str:
        u = r["rule"]
        return (f"{u['entry']:5s} {'+'.join(u['filters']) or '-':16s} {u['window']:3s} stop {u['stop']:2.0f} "
                f"BE {('+%g' % u['breakeven_at']) if u['breakeven_at'] else '-':3s} T {u['time_stop_bars'] or '-':>2}")

    def cell(s: dict[str, Any]) -> str:
        return (f"{s.get('trades', 0):3d} tr {s.get('win_pct', 0):3d}% PF {str(s.get('profit_factor')):5s} "
                f"Rs {s.get('net_inr', 0):+7,.0f}")
    print(f"\nTOP {a.top} BY FIRST HALF (>= 20 trades)            first half (chosen)        | second half (unseen)       | full")
    for r in ok[:a.top]:
        print(f"  {name(r)} | {cell(r['in_sample'])} | {cell(r['out_of_sample'])} | {cell(r['full'])}")
    both = [r for r in ok if r["out_of_sample"].get("net_inr", 0) > 0 and r["in_sample"].get("net_inr", 0) > 0
            and r["out_of_sample"].get("trades", 0) >= 15]
    print(f"\n{len(both)} of {len(ok)} rule sets with >= 20 first-half trades were positive in BOTH halves "
          f"(and >= 15 second-half trades). Best by the weaker half:")
    both.sort(key=lambda r: min(r["in_sample"]["net_inr"], r["out_of_sample"]["net_inr"]), reverse=True)
    for r in both[:a.top]:
        print(f"  {name(r)} | {cell(r['in_sample'])} | {cell(r['out_of_sample'])} | {cell(r['full'])}")
    by_kind: dict[str, list[float]] = {}
    for r in ok:
        by_kind.setdefault(r["rule"]["entry"], []).append(r["full"].get("net_inr", 0))
    print("\nEntry kinds over all their settings (full period): share of settings with a positive net")
    for k, v in by_kind.items():
        print(f"  {k:5s} {sum(x > 0 for x in v):3d} / {len(v):3d} positive, median Rs {sorted(v)[len(v) // 2]:+,.0f}")
    with open(a.out, "w") as fh:
        json.dump({"period": [str(start), str(end)], "split": str(mid), "target": TARGET, "results": res}, fh, default=str)
    print(f"\nWritten {a.out} ({len(res)} rule sets)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
