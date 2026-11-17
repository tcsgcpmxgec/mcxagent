"""The crude-oil scalping guide (owner, 17 Nov 2026), implemented as a whole on REAL MCX CRUDEOIL 5-minute data. Research.

Every element of the guide, and what this file does with it:
  CONTRACT     CL ($10/tick) / MCL ($1/tick). MCX CRUDEOIL = 100 bbl (Rs 100/point), 1 MCX point ~ 1 CL tick (USD/INR
               ~90-94). Costs ~1.9 pts a round trip on 1 CRUDEOIL lot vs ~6.2 on 1 CRUDEOILM lot, so the guide's
               10-20 tick scalps are only possible on CRUDEOIL: this file trades CRUDEOIL.
  TIMING       Liquidity is in the US session, NYMEX pit 09:00-14:30 New York; the late Asian session is thin. Entries
               only from 09:00 New York (19:30 IST in US winter, 18:30 in US summer) until 30 min before the MCX close
               (23:55 IST in US winter, 23:30 in summer); flat 10 min before the close. Variant "morning": the first
               2.5 hours only ("prioritize the regular US morning session").
  NEWS         Stand aside around the weekly EIA report (Wednesday 10:30 New York): no entries 30 min either side and
               no position held into it. OPEC / Fed: unscheduled or after the MCX close -> not modelled (no history).
  INDICATORS   Session VWAP (real MCX volume, anchored 09:00 IST) + 9 EMA and 20 EMA for immediate momentum; volume
               profile for value area / high-volume nodes.
  TIMEFRAME    The guide uses 1-3 minute or tick charts: --tf 1 runs on real Kite 1-minute candles
               (research.fetch_kite_minute), --tf 5 on the stored 5-minute history. Every lookback is in MINUTES
               (last hour, 15 min since the day high, 15 min on the trend side), so both timeframes test the same rule.
  ORDER FLOW   DOM / tape / buy walls: no order-book history -> NOT tested.
  SETUPS (each needs several factors at once, confirmed by a CLOSED bar; entry at the close + 1 pt slippage):
   VWAP_BOUNCE      trend side of VWAP (3 closes before on that side, EMA9 beyond EMA20 = momentum), the bar touches
                    VWAP and is a pin bar (wick >= 50% of the bar, close in its outer 40%). Stop 2 ticks beyond the
                    tail. Target 10-15 ticks (variants 10 / 15).
   LEVEL_MOMENTUM   momentum through a key level: yesterday's high/low (the guide's example) or a round 50-point
                    number, the bar closes through it on a volume burst (>= 2x the 20-bar average) and in its outer
                    30%. Stop back inside the level (3 ticks). Target 10-20 ticks (variants 10 / 20).
   NODE_BREAKOUT    volume node breakout: the last hour's volume profile (its 70% value area = the consolidation);
                    a bar closes beyond it on >= 1.5x volume. Stop just inside the consolidation (3 ticks inside its
                    edge). Target 15-20 ticks (variants 15 / 20).
   RANGE_REJECTION  range scalping, low-volatility only: today's ATR below the median of the last 10 sessions (no
                    catalyst), the day high (low) made >= 15 min ago and tested again this bar without a close beyond
                    it (second failure), bar closes back in its lower (upper) half. Stop 3 ticks above (below) the
                    double top (bottom). Target the range midpoint (variant: 10 ticks).
   VALUE_AREA_80    the 80% rule: today's US-session open is outside yesterday's value area (volume profile, 70%), then
                    two consecutive 30-min periods (anchored at the US open) close inside it -> trade to the other
                    edge. Stop 3 ticks outside the edge it came back through. Target the other edge (variant 20).
  RISK         hard stop on every trade, beyond the invalidation point, max 10-15 ticks: a setup whose stop is more
               than 15 points away is skipped. One position at a time.
  SCALE OUT    "lock in profit on half and let the rest run": variant with 2 lots, 1 at the target, the stop of the
               other to breakeven + 1, then it exits at 2 x target, its stop, or the session flat.
Fills: stop and target inside one 5-minute bar -> the stop is taken first (pessimistic). Targets are limit fills.

Run: python3 -m research.scalp_article --hist ~/hist_big --day 2026-11-17      (one session, every signal shown)
     python3 -m research.scalp_article --hist ~/hist_big --start 2026-10-01    (every variant, the whole period)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import itertools
import json
from statistics import median
from typing import Any, Final

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from ver import rules as ver_rules
from ver.rules import NY, Bar5

SYMBOL: Final[str] = "CRUDEOIL"
SLIP: Final[float] = 1.0
TICK: Final[float] = 1.0          # 1 MCX point ~ 1 CL tick
MAX_STOP: Final[float] = 15.0     # the guide's 10-15 tick maximum risk
SETUPS: Final[tuple[str, ...]] = ("VWAP_BOUNCE", "LEVEL_MOMENTUM", "NODE_BREAKOUT", "RANGE_REJECTION", "VALUE_AREA_80")
TARGETS: Final[dict[str, tuple[Any, ...]]] = {"VWAP_BOUNCE": (10.0, 15.0), "LEVEL_MOMENTUM": (10.0, 20.0),
                                              "NODE_BREAKOUT": (15.0, 20.0), "RANGE_REJECTION": ("mid", 10.0),
                                              "VALUE_AREA_80": ("edge", 20.0)}


@dataclass
class Sig:
    setup: str
    side: str
    i: int
    stop: float
    guide: float          # the setup's own target distance (midpoint / other edge) when it has one
    why: str


def us_hours(d: date) -> tuple[time, time, time]:
    """(US open IST, last entry IST, flatten IST) for an MCX session date."""
    dst = bool(datetime(d.year, d.month, d.day, 12, tzinfo=NY).dst())
    us_open = datetime(d.year, d.month, d.day, 9, 0, tzinfo=NY).astimezone(IST_TZ).time()
    close = time(23, 30) if dst else time(23, 55)
    c = datetime.combine(d, close)
    return us_open, (c - timedelta(minutes=30)).time(), (c - timedelta(minutes=10)).time()


def eia_near(t: datetime, before: int = 30, after: int = 30) -> bool:
    e = ver_rules.eia_time(t.date())
    if not e:
        return False
    d = (t - datetime.combine(t.date(), e, tzinfo=t.tzinfo)).total_seconds() / 60
    return -before <= d <= after


def ema(xs: list[float], n: int) -> list[float]:
    k, out = 2 / (n + 1), []
    for i, x in enumerate(xs):
        out.append(x if i == 0 else x * k + out[-1] * (1 - k))
    return out


def profile(bars: list[Bar5], frac: float = 0.70) -> tuple[float, float, float] | None:
    """(VAL, POC, VAH) from real volume spread over each bar's 1-point steps."""
    vol: dict[int, float] = {}
    for b in bars:
        lo, hi = int(round(b.l)), int(round(b.h))
        if b.v <= 0 or hi < lo:
            continue
        for p in range(lo, hi + 1):
            vol[p] = vol.get(p, 0.0) + b.v / (hi - lo + 1)
    if not vol:
        return None
    total, poc = sum(vol.values()), max(vol, key=lambda p: (vol[p], -p))
    lo = hi = poc
    acc = vol[poc]
    lo_end, hi_end = min(vol), max(vol)
    while acc < frac * total and (lo > lo_end or hi < hi_end):
        up = vol.get(hi + 1, 0.0) + vol.get(hi + 2, 0.0) if hi < hi_end else -1.0
        dn = vol.get(lo - 1, 0.0) + vol.get(lo - 2, 0.0) if lo > lo_end else -1.0
        if up >= dn:
            acc, hi = acc + max(up, 0.0), hi + 2
        else:
            acc, lo = acc + max(dn, 0.0), lo - 2
    return float(lo), float(poc), float(hi)


class Market:
    """Real 5m bars + everything the setups need, computed once without look-ahead."""

    def __init__(self, rows: list[dict[str, Any]], tf: int = 5):
        self.tf = tf
        self.b = ver_rules.build(rows, 9)
        self.e20 = ema([x.c for x in self.b], 20)
        self.day_idx: dict[date, list[int]] = {}
        for i, x in enumerate(self.b):
            self.day_idx.setdefault(x.t.date(), []).append(i)
        self.days = sorted(self.day_idx)
        self.prev_va: dict[date, tuple[float, float, float] | None] = {}
        self.prev_hl: dict[date, tuple[float, float]] = {}
        self.atr_med: dict[date, float | None] = {}
        day_atr: list[float] = []
        for k, d in enumerate(self.days):
            if k > 0:
                pb = [self.b[j] for j in self.day_idx[self.days[k - 1]]]
                self.prev_va[d] = profile(pb)
                self.prev_hl[d] = (max(x.h for x in pb), min(x.l for x in pb))
            self.atr_med[d] = median(day_atr[-10:]) if len(day_atr) >= 5 else None
            idx = self.day_idx[d]
            atrs = [self.b[j].atr for j in idx if self.b[j].atr > 0 and self.b[j].v > 0]
            if atrs:
                day_atr.append(median(atrs))

    def signals(self, i: int) -> list[Sig]:
        cache = self.__dict__.setdefault("_sig", {})
        if i not in cache:
            cache[i] = self._signals(i)
        return cache[i]

    def _signals(self, i: int) -> list[Sig]:
        b, x = self.b, self.b[i]
        d = x.t.date()
        idx = self.day_idx[d]
        today = [j for j in idx if j <= i]
        n15, n60 = max(3, 15 // self.tf), 60 // self.tf
        if len(today) < max(6, n15 + 1) or x.v <= 0:
            return []
        out: list[Sig] = []
        rng = x.h - x.l
        if rng <= 0:
            return []
        prev20 = [b[j].v for j in range(max(0, i - 20), i)]
        avg_v = sum(prev20) / len(prev20) if prev20 else 0.0
        us_open, _, _ = us_hours(d)

        # VWAP_BOUNCE
        for side, sg in (("LONG", 1), ("SHORT", -1)):
            before = [b[j] for j in today[-(n15 + 1):-1]]
            if len(before) == n15 and all(sg * (y.c - y.vwap) > 0 for y in before) and sg * (x.ema - self.e20[i]) > 0:
                touched = x.l <= x.vwap if sg > 0 else x.h >= x.vwap
                wick = (min(x.o, x.c) - x.l) if sg > 0 else (x.h - max(x.o, x.c))
                pos = (x.c - x.l) / rng if sg > 0 else (x.h - x.c) / rng
                if touched and sg * (x.c - x.vwap) > 0 and wick >= 0.5 * rng and pos >= 0.6:
                    out.append(Sig("VWAP_BOUNCE", side, i, (x.l - 2 * TICK) if sg > 0 else (x.h + 2 * TICK), 0.0,
                                   f"pin bar off VWAP {x.vwap:.0f}, EMA9 {x.ema:.0f} vs EMA20 {self.e20[i]:.0f}"))
        # LEVEL_MOMENTUM: yesterday's high/low or a round 50
        if avg_v > 0 and x.v >= 2.0 * avg_v:
            p = b[i - 1]
            levels = []
            if d in self.prev_hl:
                levels += [("yesterday high", self.prev_hl[d][0], "LONG"), ("yesterday low", self.prev_hl[d][1], "SHORT")]
            r50 = 50 * round(x.c / 50)
            levels += [(f"round {r50}", float(r50), "LONG"), (f"round {r50}", float(r50), "SHORT")]
            for name, lv, side in levels:
                sg = 1 if side == "LONG" else -1
                pos = (x.c - x.l) / rng if sg > 0 else (x.h - x.c) / rng
                if sg * (x.c - lv) > 0 and sg * (p.c - lv) <= 0 and pos >= 0.7:
                    out.append(Sig("LEVEL_MOMENTUM", side, i, lv - sg * 3 * TICK, 0.0,
                                   f"closed {x.c:.0f} through {name} {lv:.0f} on {x.v / avg_v:.1f}x volume"))
                    break
        # NODE_BREAKOUT: the last hour's value area
        hour = [b[j] for j in today[-(n60 + 1):-1]]
        if len(hour) == n60 and avg_v > 0 and x.v >= 1.5 * avg_v:
            va = profile(hour)
            if va:
                val, _, vah = va
                if x.c > vah and b[i - 1].c <= vah and (x.c - x.l) / rng >= 0.6:
                    out.append(Sig("NODE_BREAKOUT", "LONG", i, vah - 3 * TICK, 0.0,
                                   f"broke the last hour's value area {val:.0f}-{vah:.0f} on {x.v / avg_v:.1f}x volume"))
                elif x.c < val and b[i - 1].c >= val and (x.h - x.c) / rng >= 0.6:
                    out.append(Sig("NODE_BREAKOUT", "SHORT", i, val + 3 * TICK, 0.0,
                                   f"broke the last hour's value area {val:.0f}-{vah:.0f} on {x.v / avg_v:.1f}x volume"))
        # RANGE_REJECTION: low volatility only
        med = self.atr_med.get(d)
        if med and x.atr < med and len(today) >= n60 // 2:
            past = [b[j] for j in today[:-1]]
            hi, lo = max(y.h for y in past), min(y.l for y in past)
            mid = (hi + lo) / 2
            i_hi = max(k for k, y in enumerate(past) if y.h == hi)
            i_lo = max(k for k, y in enumerate(past) if y.l == lo)
            if len(past) - i_hi >= n15 and hi - 3 <= x.h and x.c <= hi and (x.c - x.l) / rng <= 0.5:
                out.append(Sig("RANGE_REJECTION", "SHORT", i, max(hi, x.h) + 3 * TICK, x.c - mid,
                               f"second failure at the day high {hi:.0f}, ATR {x.atr:.1f} < 10-day median {med:.1f}"))
            elif len(past) - i_lo >= n15 and x.l <= lo + 3 and x.c >= lo and (x.h - x.c) / rng <= 0.5:
                out.append(Sig("RANGE_REJECTION", "LONG", i, min(lo, x.l) - 3 * TICK, mid - x.c,
                               f"second failure at the day low {lo:.0f}, ATR {x.atr:.1f} < 10-day median {med:.1f}"))
        # VALUE_AREA_80: US-session open outside yesterday's value area, two 30-min periods back inside
        va = self.prev_va.get(d)
        if va and x.end.time() > us_open:
            val, poc, vah = va
            us = [j for j in today if b[j].t.time() >= us_open]
            if us:
                o = b[us[0]].o
                start = b[us[0]].t
                mins = (x.end - start).total_seconds() / 60
                if (o > vah or o < val) and mins >= 60 and mins % 30 == 0:
                    closes = [b[j].c for j in us if ((b[j].end - start).total_seconds() / 60) % 30 == 0]
                    inside = [val <= c <= vah for c in closes]
                    if len(inside) >= 2 and inside[-1] and inside[-2] and not (len(inside) > 2 and inside[-3]):
                        side = "SHORT" if o > vah else "LONG"
                        stop = vah + 3 * TICK if side == "SHORT" else val - 3 * TICK
                        tgt = (x.c - val) if side == "SHORT" else (vah - x.c)
                        out.append(Sig("VALUE_AREA_80", side, i, stop, tgt,
                                       f"US open {o:.0f} outside yesterday's value area {val:.0f}-{vah:.0f}; "
                                       f"two 30-min closes back inside"))
        return out


def simulate(m: Market, days: list[date], *, setup: str, target: Any, window: str, scale_out: bool,
             log: list[str] | None = None) -> list[dict[str, Any]]:
    mult = float(get_multiplier(SYMBOL))
    trades: list[dict[str, Any]] = []
    for d in days:
        idx = m.day_idx.get(d, [])
        us_open, last_entry, flat = us_hours(d)
        last = (datetime.combine(d, us_open) + timedelta(minutes=150)).time() if window == "morning" else last_entry
        pos: dict[str, Any] | None = None

        def close(px: float, x: Bar5, why: str, lots: int) -> None:
            sg = 1 if pos["side"] == "LONG" else -1
            pts = sg * (px - pos["e"])
            inr = pts * mult * lots - round_trip_cost_inr(side=pos["side"], entry=pos["e"], exit=px, multiplier=mult,
                                                          lots=lots)
            trades.append({"day": str(d), "setup": pos["setup"], "side": pos["side"], "opened": pos["at"],
                           "closed": f"{x.end:%H:%M}", "entry": pos["e"], "exit": round(px, 1), "lots": lots,
                           "pts": round(pts, 1), "net_inr": round(inr), "why": why})
            if log is not None:
                log.append(f"    {x.end:%H:%M} EXIT {lots} lot {why} at {px:.0f}: {pts:+.0f} pts, Rs {inr:+,.0f}")

        for i in idx:
            x = m.b[i]
            if pos is not None:
                sg = 1 if pos["side"] == "LONG" else -1
                if sg * (x.o - pos["stop"]) <= 0:
                    close(x.o - sg * SLIP, x, "stop (gap)", pos["lots"]); pos = None
                elif (sg > 0 and x.l <= pos["stop"]) or (sg < 0 and x.h >= pos["stop"]):
                    close(pos["stop"] - sg * SLIP, x, "breakeven" if pos["moved"] else "stop", pos["lots"]); pos = None
                elif not pos["moved"] and ((sg > 0 and x.h >= pos["t1"]) or (sg < 0 and x.l <= pos["t1"])):
                    if scale_out:
                        close(pos["t1"], x, "target 1", 1)
                        pos["lots"], pos["moved"], pos["stop"] = 1, True, pos["e"] + sg * 1
                    else:
                        close(pos["t1"], x, "target", 1); pos = None
                elif pos["moved"] and ((sg > 0 and x.h >= pos["t2"]) or (sg < 0 and x.l <= pos["t2"])):
                    close(pos["t2"], x, "target 2", 1); pos = None
                elif x.end.time() >= flat or eia_near(x.end, before=10, after=0):
                    close(x.c - sg * SLIP, x, "flat (session end)" if x.end.time() >= flat else "EIA pre-close",
                          pos["lots"]); pos = None
            if pos is not None or not (us_open < x.end.time() <= last) or eia_near(x.end):
                continue
            for s in m.signals(i):
                if s.setup != setup:
                    continue
                sg = 1 if s.side == "LONG" else -1
                e = x.c + sg * SLIP
                risk = sg * (e - s.stop)
                tgt = s.guide if target in ("mid", "edge") else float(target)
                if risk <= 0 or risk > MAX_STOP:
                    if log is not None:
                        log.append(f"  {x.end:%H:%M} {s.setup} {s.side} SKIPPED: stop {s.stop:.0f} is {risk:.0f} pts "
                                   f"away (max {MAX_STOP:g}) - {s.why}")
                    continue
                if tgt < 5:
                    if log is not None:
                        log.append(f"  {x.end:%H:%M} {s.setup} {s.side} SKIPPED: only {tgt:.0f} pts to the target - {s.why}")
                    continue
                pos = {"setup": s.setup, "side": s.side, "e": e, "stop": s.stop, "t1": e + sg * tgt,
                       "t2": e + sg * 2 * tgt, "lots": 2 if scale_out else 1, "moved": False, "at": f"{x.end:%H:%M}"}
                if log is not None:
                    log.append(f"  {x.end:%H:%M} ENTER {s.setup} {s.side} {pos['lots']} lot at {e:.0f}, stop {s.stop:.0f} "
                               f"({risk:.0f} pts), target {pos['t1']:.0f} (+{tgt:.0f}) - {s.why}")
                break
    return trades


def stats(tr: list[dict[str, Any]]) -> dict[str, Any]:
    by: dict[tuple[str, str], float] = {}
    for t in tr:
        by[(t["day"], t["opened"])] = by.get((t["day"], t["opened"]), 0.0) + t["net_inr"]
    pnl = list(by.values())
    if not pnl:
        return {"trades": 0}
    s = bt.stats([t["pts"] for t in tr], [t["net_inr"] for t in tr])
    s.update(trades=len(pnl), win_pct=round(100 * sum(p > 0 for p in pnl) / len(pnl)), net_inr=round(sum(pnl)),
             avg_inr=round(sum(pnl) / len(pnl)))
    return s


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--day")
    ap.add_argument("--start", default="2026-10-01")
    ap.add_argument("--end")
    ap.add_argument("--out", default="research/results/scalp_article.json")
    ap.add_argument("--tf", type=int, default=5, choices=[1, 5], help="1 = Kite 1-minute files in --hist")
    a = ap.parse_args(argv)
    suffix = "_1minute" if a.tf == 1 else ""
    nov = bt.load5(f"{a.hist}/CRUDEOIL26NOVFUT{suffix}.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOIL26DECFUT{suffix}.parquet")
    m = Market(stitched_rows(nov, dec), a.tf)
    combos = [(s, t, w, so) for s in SETUPS for t in TARGETS[s] for w in ("us", "morning") for so in (False, True)]
    if a.day:
        d = date.fromisoformat(a.day)
        idx = m.day_idx[d]
        us_open, last, flat = us_hours(d)
        b = [m.b[j] for j in idx]
        print(f"{d} REAL MCX CRUDEOIL ({a.tf}m): open {b[0].o:.0f}, high {max(x.h for x in b):.0f}, low {min(x.l for x in b):.0f}, "
              f"close {b[-1].c:.0f}; US session from {us_open:%H:%M} IST, last entry {last:%H:%M}, flat {flat:%H:%M}; "
              f"EIA: {ver_rules.eia_time(d) or 'not today'}")
        us = [x for x in b if x.t.time() >= us_open]
        if us:
            print(f"  US session: open {us[0].o:.0f}, high {max(x.h for x in us):.0f}, low {min(x.l for x in us):.0f}, "
                  f"close {us[-1].c:.0f}; ATR(5m) {us[0].atr:.1f}, 10-day median {m.atr_med.get(d) or 0:.1f}; "
                  f"yesterday's value area {m.prev_va.get(d)}")
        print("\nEvery setup that fired during the session (any time), before the session/stop/target checks:")
        for j in idx:
            for s in m.signals(j):
                print(f"  {m.b[j].end:%H:%M} {s.setup:15s} {s.side:5s} close {m.b[j].c:.0f} stop {s.stop:.0f} - {s.why}")
        for s, t, w, so in combos:
            if w != "us" or so:
                continue
            log: list[str] = []
            tr = simulate(m, [d], setup=s, target=t, window=w, scale_out=so, log=log)
            st = stats(tr)
            print(f"\n{s} target {t}, US session, 1 lot: {st.get('trades', 0)} trades, net Rs {st.get('net_inr', 0):+,}")
            print("\n".join(log) if log else "  no trade")
        return 0
    start = date.fromisoformat(a.start)
    end = date.fromisoformat(a.end) if a.end else m.days[-1]
    days = [d for d in m.days if start <= d <= end]
    mid = days[len(days) // 2]
    print(f"REAL MCX CRUDEOIL {a.tf}m, {days[0]}..{days[-1]}: {len(days)} sessions, halves split {mid}; 1 lot (2 with scale-out); "
          f"costs + 1 pt slippage; stop first when stop and target share a bar")
    res = []
    for s, t, w, so in combos:
        tr = simulate(m, days, setup=s, target=t, window=w, scale_out=so)
        h1, h2 = [x for x in tr if x["day"] < str(mid)], [x for x in tr if x["day"] >= str(mid)]
        res.append({"setup": s, "target": t, "window": w, "scale_out": so, "full": stats(tr), "h1": stats(h1),
                    "h2": stats(h2), "trades": tr})
        f = stats(tr)
        print(f"  {s:15s} T{str(t):5s} {w:7s} {'scale-out' if so else '1 lot    '} | {f.get('trades', 0):3d} tr "
              f"{f.get('win_pct', 0):3d}% wins, Rs {f.get('net_inr', 0):+8,} (avg {f.get('avg_inr', 0):+5,}) | "
              f"halves Rs {stats(h1).get('net_inr', 0):+7,} / {stats(h2).get('net_inr', 0):+7,} | "
              f"DD {f.get('max_drawdown_inr', 0):+,}")
    with open(a.out, "w") as fh:
        json.dump({"period": [str(days[0]), str(days[-1])], "split": str(mid), "results": res}, fh, default=str)
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
