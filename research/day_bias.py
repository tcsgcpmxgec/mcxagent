"""One shared 'day bias' that every rule checks before entering (owner, 17 Nov 2026: running the rules side by side
lets them trade against each other; combine them with the day-type logic). The bias uses only what is known when the
signal candle closes (bars that closed at or before the fill time). Gates tested:
  open      : LONG only if the last close > today's open, SHORT only if below
  prevclose : same against yesterday's close
  both      : open AND yesterday's close agree
  india     : before 13:30 no bias (allowed); after, LONG only above the India range mid, SHORT only below
  breakout  : once the India range (09:00-13:30) has been broken by a 15m close, only that direction; before, allowed
  brk_or_open: breakout direction if known, else the open gate
  daily     : daily 5/20 MA trend (CMV's filter) for every rule
Rules at their final exits: CMV candidate, rejection (hold), session breakout (extended 1x). Research only."""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta

from cmv.bars import resample
from research import cmv_backtest as bt
from research import exit_variants as ev
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.plan_backtest import CAND, book
from research.points_by_daytype import day_types
from research.rule_variants import stitched_rows

GATES = ["none", "open", "prevclose", "both", "india", "breakout", "brk_or_open", "daily"]


def day_info(bars):
    by = {}
    for b in bars:
        by.setdefault(b.start.date(), []).append(b)
    days = sorted(by)
    info, closes = {}, []
    for i, d in enumerate(days):
        B = by[d]
        prev = by[days[i - 1]][-1].c if i else None
        ind = [b for b in B if b.start.strftime("%H:%M") < "13:30"]
        hi = max(b.h for b in ind) if ind else None
        lo = min(b.l for b in ind) if ind else None
        brk = None  # (time the breakout candle closed, side)
        for b in B:
            t = b.start.strftime("%H:%M")
            if hi is None or t < "13:30" or t >= "18:30":
                continue
            if b.c > hi:
                brk = (b.start.replace(tzinfo=None) + timedelta(minutes=15), "LONG"); break
            if b.c < lo:
                brk = (b.start.replace(tzinfo=None) + timedelta(minutes=15), "SHORT"); break
        f5 = sum(closes[-5:]) / 5 if len(closes) >= 20 else None
        s20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else None
        daily = None if f5 is None else ("LONG" if f5 > s20 else "SHORT")
        info[str(d)] = {"bars": B, "open": B[0].o, "prev": prev, "ihi": hi, "ilo": lo, "brk": brk, "daily": daily}
        closes.append(B[-1].c)
    return info


def allowed(gate, t, info):
    if gate == "none":
        return True
    d = info.get(t["opened"][:10])
    if not d:
        return True
    o = datetime.strptime(t["opened"], "%Y-%m-%d %H:%M")
    done = [b for b in d["bars"] if b.start.replace(tzinfo=None) + timedelta(minutes=15) <= o]
    if not done:
        return True
    last = done[-1].c
    up = t["side"] == "LONG"
    ok_open = (last > d["open"]) if up else (last < d["open"])
    ok_prev = True if d["prev"] is None else ((last > d["prev"]) if up else (last < d["prev"]))
    brk = d["brk"] if d["brk"] and d["brk"][0] <= o else None
    if gate == "open":
        return ok_open
    if gate == "prevclose":
        return ok_prev
    if gate == "both":
        return ok_open and ok_prev
    if gate == "india":
        if o.strftime("%H:%M") < "13:30" or d["ihi"] is None:
            return True
        mid = (d["ihi"] + d["ilo"]) / 2
        return (last > mid) if up else (last < mid)
    if gate == "breakout":
        return brk is None or brk[1] == t["side"]
    if gate == "brk_or_open":
        return brk[1] == t["side"] if brk else ok_open
    if gate == "daily":
        return d["daily"] is None or d["daily"] == t["side"]
    raise ValueError(gate)


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    bt.CAPITAL = 40000.0
    nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
    dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
    rows = stitched_rows(nov, dec)
    bars = resample(rows, 15)
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    info = day_info(bars)
    dt = day_types(bars)
    runs = {
        "CMV": ev.run(CAND, {}, bt.Series(nov, 15), bt.Series(dec, 15), start, end)["trade_list"],
        "REJ": rj.run(rows, 2.0, 0.3, None, start, end),
        "SES": sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0),
    }
    out = {}
    print(f"{'gate':12s} | {'CMV':>16s} | {'REJECTION':>16s} | {'SESSION':>16s} | {'ALL THREE':>9s} {'DD':>7s} {'half1':>7s} {'half2':>7s} "
          f"{'win%':>4s} | counter-trend kept | 17 Nov")
    for g in GATES:
        cells, alltr = [], []
        for k, tr in runs.items():
            kept = [t for t in tr if allowed(g, t, info)]
            alltr += kept
            w = sum(t["net_inr"] > 0 for t in kept)
            cells.append(f"{len(kept):3d} {100 * w / max(len(kept), 1):3.0f}% {sum(t['net_inr'] for t in kept):+7,.0f}")
        s = book(alltr)
        h = [sum(t["net_inr"] for t in alltr if t["closed"][:10] < mid), sum(t["net_inr"] for t in alltr if t["closed"][:10] >= mid)]
        ct = sum(1 for t in alltr if (dt.get(t["opened"][:10], ("",))[0], t["side"]) in
                 {("Trend up", "SHORT"), ("Trend down", "LONG"), ("Reversal up", "SHORT"), ("Reversal down", "LONG")})
        rg = sum(1 for t in alltr if dt.get(t["opened"][:10], ("",))[0] == "Range")
        d17 = sum(t["net_inr"] for t in alltr if t["opened"].startswith("2026-11-17"))
        print(f"{g:12s} | {' | '.join(cells)} | {s['net']:+9,} {s['max_dd']:+7,} {h[0]:+7,.0f} {h[1]:+7,.0f} {s['win_pct']:3d}% | "
              f"against {ct:2d}, range {rg:2d} | {d17:+,.0f}")
        out[g] = {"net": s["net"], "dd": s["max_dd"], "halves": h, "win": s["win_pct"], "months": s["months"],
                  "cells": cells, "counter": ct, "range": rg, "d17": d17}
    # per-day-type view for the best gates
    for g in ("none", "breakout", "brk_or_open"):
        print(f"\nwin% / net by day type, gate {g}")
        for ty in ["Trend up", "Trend down", "Reversal up", "Reversal down", "Range", "Mixed"]:
            line = []
            for k, tr in runs.items():
                kept = [t for t in tr if allowed(g, t, info) and dt.get(t["opened"][:10], ("",))[0] == ty]
                w = sum(t["net_inr"] > 0 for t in kept)
                line.append(f"{k} {len(kept):2d} {100 * w / max(len(kept), 1):3.0f}% {sum(t['net_inr'] for t in kept):+7,.0f}")
            print(f"  {ty:14s} " + " | ".join(line))
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
