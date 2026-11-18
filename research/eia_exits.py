"""EIA book: targets like the other books, or hold to 23:15? (owner, 19 Nov 2026: "this also should have the target like
others"; test targets in ATR and in R = the EIA stop distance). Research only: nothing here changes the live book.

Entry is the live rule (rulebooks.signals.eia_signals): Wednesdays, at the close of the half-hour after the EIA release,
follow its direction; stop at the half-hour's opposite extreme -/+ 1. Live today: 1 lot, no target, out at the stop or 23:15.

Exit variants (unit u = ATR15 at entry, or R = |entry - stop|):
  hold                 1 lot, no target (live)
  hold+lock            1 lot, PROFIT_LOCK 1/0.5 (core.book_exit.lock_stop, ATR)
  T n lots (u)         n = 1..3 lots, targets at 1..n u, one lot each; stop unchanged
  T+be n lots (u)      the same, the stop moves to entry once T1 is booked
  T+runner n lots (u)  n = 2..3: T1..T(n-1) one lot each, stop to entry after T1, the last lot has no target (23:15)
  T+trail n lots (u)   the same, the last lot trails 2 u behind the best price
Fills: entry at the signal close + 1 pt; inside each 5-minute candle the stop is checked on the adverse extreme FIRST,
then targets / trail on the favourable extreme (the conservative order); stops fill 1 pt worse; 23:15 at that candle's
open -/+ 1 (live flattens on the first tick after 23:15). Costs: core.costs per lot (unverified).

The sample is small: one EIA report a week, about 14 Wednesdays in the stored NOV/DEC history. Read it as a direction,
not proof; holiday weeks (report moved to Thursday) are not handled, the same as the live rule.

Run (Cloud Shell):
  mkdir -p ~/hist && gsutil -m cp "gs://mcx01-514711-mcx-history/history/CRUDEOILM/contract/*.parquet" ~/hist/
  python3 -m research.eia_exits --hist ~/hist --out research/results/eia_exits.json
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import json
from typing import Any

from cmv.bars import resample
from core import book_exit
from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from research.structure_rule import atr_series
from rulebooks import signals as sg_mod

SLIP = 1.0
FLAT = time(23, 15)


def variants() -> dict[str, dict[str, Any]]:
    v: dict[str, dict[str, Any]] = {"hold 1 lot (live)": {"lots": 1},
                                    "hold 1 lot + PROFIT_LOCK 1/0.5": {"lots": 1, "lock": (1.0, 0.5)}}
    for u in ("ATR", "R"):
        for n in (1, 2, 3):
            v[f"T 1..{n} {u}, {n} lot(s)"] = {"lots": n, "unit": u, "targets": list(range(1, n + 1))}
        for n in (2, 3):
            v[f"T+be 1..{n} {u}, {n} lots"] = {"lots": n, "unit": u, "targets": list(range(1, n + 1)), "be": True}
            v[f"T+runner {n} lots ({u})"] = {"lots": n, "unit": u, "targets": list(range(1, n)), "be": True}
            v[f"T+trail2 {n} lots ({u})"] = {"lots": n, "unit": u, "targets": list(range(1, n)), "be": True, "trail": 2.0}
    return v


def eia_entries(rows: list[dict[str, Any]], start: date, end: date) -> list[dict[str, Any]]:
    """Every EIA signal in the history: the same function as the live book, on that day's closed 15m candles."""
    bars = resample(rows, 15)
    atrs = atr_series(bars)
    out = []
    for i, b in enumerate(bars):
        d = b.start.date()
        if not (start <= d <= end) or sg_mod.eia_time(d) is None:
            continue
        day = [x for x in bars[: i + 1] if x.start.date() == d]
        for s in sg_mod.eia_signals(day):
            out.append({"day": d, "at": b.end, "side": s.side, "entry": b.c + (SLIP if s.side == "LONG" else -SLIP),
                        "stop": s.stop, "atr": atrs[i], "why": s.why})
    return out


def simulate(e: dict[str, Any], v: dict[str, Any], rows: list[dict[str, Any]], mult: float) -> dict[str, Any]:
    sg = 1 if e["side"] == "LONG" else -1
    entry, stop = e["entry"], e["stop"]
    unit = e["atr"] if v.get("unit", "ATR") == "ATR" else abs(entry - stop)
    tps = [entry + sg * k * unit for k in v.get("targets", [])]
    lots, hit, best = v["lots"], 0, entry
    fills: list[tuple[float, int, str]] = []          # (price, lots, why)
    for r in rows:
        t = r["timestamp"]
        if t < e["at"] or t.date() != e["day"]:
            continue
        if t.time() >= FLAT:
            fills.append((r["open"] - sg * SLIP, lots, "23:15"))
            lots = 0
            break
        adv, fav = (r["low"], r["high"]) if sg > 0 else (r["high"], r["low"])
        if sg * (r["open"] - stop) <= 0:
            fills.append((r["open"] - sg * SLIP, lots, "stop (gap)"))
            lots = 0
            break
        if sg * (adv - stop) <= 0:
            fills.append((stop - sg * SLIP, lots, "stop" if hit == 0 else "stop/trail after T1"))
            lots = 0
            break
        best = max(best, fav) if sg > 0 else min(best, fav)
        while hit < len(tps) and lots > 0 and sg * (fav - tps[hit]) >= 0:
            n = lots if hit == len(tps) - 1 and len(tps) == v["lots"] else 1
            fills.append(((max(tps[hit], r["open"]) if sg > 0 else min(tps[hit], r["open"])) - sg * SLIP, n, f"T{hit + 1}"))
            lots -= n
            hit += 1
            if hit == 1 and v.get("be") and sg * (entry - stop) > 0:
                stop = entry
        if lots <= 0:
            break
        if v.get("trail") and hit >= len(tps):
            tr = best - sg * v["trail"] * unit
            if sg * (tr - stop) > 0:
                stop = tr
        if v.get("lock"):
            lk = book_exit.lock_stop(e["side"], entry, best, stop, e["atr"], v["lock"])
            if lk is not None:
                stop = lk
    if lots > 0:  # no 23:15 candle stored (data gap): close at the last stored price
        fills.append((rows[-1]["close"], lots, "end of data"))
    pts = sum(sg * (px - entry) * n for px, n, _ in fills)
    inr = sum(sg * (px - entry) * mult * n - round_trip_cost_inr(side=e["side"], entry=entry, exit=px, multiplier=mult, lots=n)
              for px, n, _ in fills)
    return {"day": str(e["day"]), "side": e["side"], "entry": round(entry, 1), "stop0": e["stop"],
            "risk_pts": round(abs(entry - e["stop"]), 1), "atr": round(e["atr"], 1), "lots": v["lots"],
            "pts_total": round(pts, 1), "pts_per_lot": round(pts / v["lots"], 1), "net_inr": round(inr, 0),
            "best_pts": round(sg * (best - entry), 1), "exits": " + ".join(f"{w} {px:.0f}x{n}" for px, n, w in fills)}


def summary(tr: list[dict[str, Any]], lots: int) -> dict[str, Any]:
    if not tr:
        return {"trades": 0}
    inr = [t["net_inr"] for t in tr]
    eq = pk = dd = 0.0
    for x in inr:
        eq += x
        pk = max(pk, eq)
        dd = min(dd, eq - pk)
    w, lo = [x for x in inr if x > 0], [x for x in inr if x <= 0]
    return {"trades": len(tr), "win_pct": round(100 * len(w) / len(tr)), "net_inr": round(sum(inr), 0),
            "net_inr_per_lot": round(sum(inr) / lots, 0), "pts_per_lot": round(sum(t["pts_per_lot"] for t in tr), 1),
            "profit_factor": round(sum(w) / -sum(lo), 2) if lo and sum(lo) < 0 else None,
            "max_drawdown_inr": round(dd, 0), "worst_inr": min(inr)}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--start", default="2026-08-10")
    ap.add_argument("--end", default=None)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start = date.fromisoformat(a.start)
    end = date.fromisoformat(a.end) if a.end else rows[-1]["timestamp"].date()
    mult = float(get_multiplier("CRUDEOILM"))
    ents = eia_entries(rows, start, end)
    weds = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end and r["timestamp"].weekday() == 2})
    print(f"{start}..{end}: {len(weds)} Wednesdays, {len(ents)} EIA signals; CRUDEOILM 5m, costs included")
    for e in ents:
        print(f"  {e['day']} {e['at']:%H:%M} {e['side']:5s} entry {e['entry']:.0f} stop {e['stop']:.0f} "
              f"(R {abs(e['entry'] - e['stop']):.0f} pts, ATR {e['atr']:.0f})")
    print(f"\n{'variant':32s} {'tr':>3s} {'win%':>4s} {'PF':>5s} {'net Rs':>8s} {'Rs/lot':>7s} {'pts/lot':>7s} {'maxDD':>7s} {'worst':>7s}")
    out: dict[str, Any] = {"period": [str(start), str(end)], "wednesdays": len(weds), "signals": len(ents), "runs": {}}
    for name, v in variants().items():
        tr = [simulate(e, v, rows, mult) for e in ents]
        s = summary(tr, v["lots"])
        print(f"{name:32s} {s.get('trades', 0):3d} {s.get('win_pct', 0):4d} {str(s.get('profit_factor')):>5s} "
              f"{s.get('net_inr', 0):+8,.0f} {s.get('net_inr_per_lot', 0):+7,.0f} {s.get('pts_per_lot', 0):+7.0f} "
              f"{s.get('max_drawdown_inr', 0):+7,.0f} {s.get('worst_inr', 0):+7,.0f}", flush=True)
        out["runs"][name] = {"variant": {k: list(x) if isinstance(x, tuple) else x for k, x in v.items()},
                             "summary": s, "trades": tr}
    print("\nRs/lot and pts/lot compare variants with different lot counts; risk per trade grows with the lots.")
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print(f"Written {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
