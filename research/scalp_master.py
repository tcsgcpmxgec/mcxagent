"""Backtest of the crude-oil scalping playbook (research.scalp_setups: the owner's CL/MCL guide adapted to MCX), every combination.

Real stored MCX CRUDEOILM 5-minute history (M1 stitched at the roll), 1 lot, costs (core.costs) + 1 pt slippage on
entries and stops; targets are limit fills at the target. 5-minute bars cannot show the order inside a bar, so when the
stop and the target are both inside one bar the STOP is taken first (pessimistic). Entry at the setup bar's close + 1 pt
(no Gemini latency). EIA window always respected; max 6 scalps a day; Rs 1,600 daily loss stop; flat 23:15.

Combinations
  setup     VWAP_BOUNCE / RANGE_REJECTION / LEVEL_BREAKOUT / VALUE_AREA_80 / ANY (first one found)
  window    us (NYMEX open 09:00 New York -> 22:45 IST) / late (20:30-22:45 IST) / all (09:30-22:45 IST)
  target    20 / 30 / 40 pts, or "guide" (range midpoint, other value-area edge, 15 for VWAP, 20 for breakouts)
  stop      "struct" (the guide's invalidation point, kept only when 8-25 pts away) or a fixed 15 / 20 / 25 pts
  breakeven none / +15 (stop to entry + 2)
  time stop none / 6 bars (30 min) / 12 bars (60 min)
  filter    none / t15 (15m trend agrees) / room (>= target distance to the next level)
Selection is honest: ranked on the FIRST half only; the second half is unseen; a rule set must be positive in both.

Run:  python3 -m research.scalp_master --hist ~/hist --out research/results/scalp_master.json
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import itertools
import json
from typing import Any, Final

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from research.scalp_rules import features
from research import scalp_setups as rules
from research.scalp_setups import ScalpConfig, Setup
from ver import rules as ver_rules

SLIP: Final[float] = 1.0
LOTS: list[int] = [1]          # set by --lots; P&L, costs and the daily loss stop scale with it
SYMBOL: list[str] = ["CRUDEOILM"]  # --symbol CRUDEOIL = 100 barrels a lot (Rs 100 a point)
MAX_PER_DAY: Final[int] = 6
DAILY_LOSS_INR: Final[float] = 1600.0
FLAT: Final[time] = time(23, 15)
LAST: Final[time] = time(22, 45)
FNS: Final[dict[str, Any]] = {"VALUE_AREA_80": rules.value_area_80, "RANGE_REJECTION": rules.range_rejection,
                              "VWAP_BOUNCE": rules.vwap_bounce, "LEVEL_BREAKOUT": rules.level_breakout}
SETUPS: Final[list[str]] = list(FNS) + ["ANY"]
WINDOWS: Final[list[str]] = ["us", "late", "all"]
TARGETS: Final[list[Any]] = [20.0, 30.0, 40.0, "guide"]
STOPS: Final[list[Any]] = ["struct", 15.0, 20.0, 25.0]
BES: Final[list[float | None]] = [None, 15.0]
TSTOPS: Final[list[int | None]] = [None, 6, 12]
FILTERS: Final[list[str]] = ["none", "t15", "room"]


def raw_signals(bars: list[ver_rules.Bar5], cfg: ScalpConfig) -> dict[int, dict[str, Setup]]:
    """bar index -> {setup name: Setup} for every setup that fires on that closed bar (no stop/room checks yet)."""
    out: dict[int, dict[str, Setup]] = {}
    by_day: dict[date, list[int]] = {}
    for i, b in enumerate(bars):
        by_day.setdefault(b.t.date(), []).append(i)
    days = sorted(by_day)
    for k, d in enumerate(days):
        prev = [bars[j] for j in by_day[days[k - 1]]] if k > 0 else []
        idx = by_day[d]
        for n in range(len(idx)):
            today = [bars[j] for j in idx[:n + 1]]
            hit = {}
            for name, fn in FNS.items():
                s = fn(today, prev, cfg)
                if s is not None:
                    hit[name] = s
            if hit:
                out[idx[n]] = hit
    return out


def guide_target(s: Setup) -> float:
    if s.name == "RANGE_REJECTION":
        return abs(s.ref - s.levels["range_mid"])
    if s.name == "VALUE_AREA_80":
        return abs(s.ref - (s.levels["val"] if s.side == "SHORT" else s.levels["vah"]))
    return 15.0 if s.name == "VWAP_BOUNCE" else 20.0


def in_window(end: datetime, window: str) -> bool:
    t = end.astimezone(IST_TZ).time()
    if window == "all":
        return time(9, 30) <= t <= LAST
    if window == "late":
        return time(20, 30) <= t <= LAST
    return rules.us_open_ist(end.date(), ScalpConfig()) <= t <= LAST


def eia_block(end: datetime) -> bool:
    e = ver_rules.eia_time(end.date())
    return bool(e) and abs((end - datetime.combine(end.date(), e, tzinfo=end.tzinfo)).total_seconds()) <= 30 * 60


def simulate(bars: list[ver_rules.Bar5], t15: list[str], sig: dict[int, dict[str, Setup]], start: date, end: date, *,
             setup: str, window: str, target: Any, stop: Any, be: float | None, tstop: int | None,
             flt: str) -> list[dict[str, Any]]:
    mult = float(get_multiplier(SYMBOL[0]))
    loss_cap = DAILY_LOSS_INR * LOTS[0] * mult / 10.0
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    day, n_day, pnl_day = None, 0, 0.0

    def close(px: float, x: ver_rules.Bar5, why: str) -> None:
        nonlocal pos, pnl_day
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["e"])
        inr = pts * mult * LOTS[0] - round_trip_cost_inr(side=pos["side"], entry=pos["e"], exit=px, multiplier=mult,
                                                         lots=LOTS[0])
        trades.append({"day": str(x.t.date()), "opened": pos["at"], "closed": f"{x.end:%H:%M}", "setup": pos["setup"],
                       "side": pos["side"], "entry": pos["e"], "exit": round(px, 1), "pts": round(pts, 1),
                       "net_inr": round(inr, 0), "why": why})
        pnl_day += inr
        pos = None

    for i in range(1, len(bars)):
        x = bars[i]
        d = x.t.date()
        if d < start or d > end:
            continue
        if d != day:
            if pos is not None:
                p = bars[i - 1]
                close(p.c - (1 if pos["side"] == "LONG" else -1) * SLIP, p, "session end")
            day, n_day, pnl_day = d, 0, 0.0
        if pos is not None:
            sg = 1 if pos["side"] == "LONG" else -1
            if sg * (x.o - pos["stop"]) <= 0:
                close(x.o - sg * SLIP, x, "stop (gap)")
            elif (sg > 0 and x.l <= pos["stop"]) or (sg < 0 and x.h >= pos["stop"]):
                close(pos["stop"] - sg * SLIP, x, "breakeven" if pos["be"] else "stop")
            elif (sg > 0 and x.h >= pos["tgt"]) or (sg < 0 and x.l <= pos["tgt"]):
                close(pos["tgt"], x, "target")
            else:
                pos["bars"] += 1
                if be is not None and not pos["be"] and sg * ((x.h if sg > 0 else x.l) - pos["e"]) >= be:
                    pos["stop"], pos["be"] = pos["e"] + sg * 2, True
                if x.end.time() >= FLAT:
                    close(x.c - sg * SLIP, x, "23:15 flatten")
                elif tstop is not None and pos["bars"] >= tstop:
                    close(x.c - sg * SLIP, x, "time stop")
        if pos is not None or x.end.time() >= FLAT or i not in sig:
            continue
        if not in_window(x.end, window) or eia_block(x.end) or n_day >= MAX_PER_DAY or pnl_day <= -loss_cap:
            continue
        cands = [sig[i][setup]] if setup != "ANY" and setup in sig[i] else \
            [sig[i][k] for k in FNS if k in sig[i]] if setup == "ANY" else []
        for s in cands:
            sg = 1 if s.side == "LONG" else -1
            e = x.c + sg * SLIP
            tgt_pts = guide_target(s) if target == "guide" else float(target)
            if tgt_pts < 8:
                continue
            if stop == "struct":
                dist = sg * (e - s.stop)
                if not (8 <= dist <= 25):
                    continue
            else:
                dist = float(stop)
            if flt == "t15" and t15[i] != ("UP" if sg > 0 else "DOWN"):
                continue
            if flt == "room" and s.room < tgt_pts:
                continue
            pos = {"side": s.side, "e": e, "stop": e - sg * dist, "tgt": e + sg * tgt_pts, "at": f"{x.end:%H:%M}",
                   "bars": 0, "be": False, "setup": s.name}
            n_day += 1
            break
    return trades


def summary(tr: list[dict[str, Any]]) -> dict[str, Any]:
    s = bt.stats([t["pts"] for t in tr], [t["net_inr"] for t in tr])
    if tr:
        s["targets_hit_pct"] = round(100 * sum(t["why"] == "target" for t in tr) / len(tr))
        s["avg_pts"] = round(sum(t["pts"] for t in tr) / len(tr), 1)
    return s


_G: dict[str, Any] = {}


def _one(combo: tuple[Any, ...]) -> dict[str, Any]:
    setup, win, tgt, stp, be, ts, flt = combo
    g = _G
    tr = simulate(g["bars"], g["t15"], g["sig"], g["start"], g["end"], setup=setup, window=win, target=tgt, stop=stp,
                  be=be, tstop=ts, flt=flt)
    h1 = [t for t in tr if t["day"] < g["mid"]]
    h2 = [t for t in tr if t["day"] >= g["mid"]]
    years: dict[str, list[dict[str, Any]]] = {}
    for t in tr:
        years.setdefault(t["day"][:4], []).append(t)
    return {"rule": {"setup": setup, "window": win, "target": tgt, "stop": stp, "breakeven_at": be,
                     "time_stop_bars": ts, "filter": flt},
            "in_sample": summary(h1), "out_of_sample": summary(h2), "full": summary(tr),
            "years": {y: round(sum(t["net_inr"] for t in v)) for y, v in sorted(years.items())}, "trades": tr}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs stored history
    from concurrent.futures import ProcessPoolExecutor

    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", help="dir with CRUDEOILM26NOVFUT / 26DECFUT parquet (real MCX)")
    ap.add_argument("--proxy", help="PROXY_WTI_INR_5minute.parquet (6 years, NOT MCX, no volume: use --va tpo)")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--lots", type=int, default=1)
    ap.add_argument("--symbol", default="CRUDEOILM", choices=["CRUDEOILM", "CRUDEOIL"])
    ap.add_argument("--va", default="volume", choices=["volume", "tpo"])
    ap.add_argument("--setups", default=",".join(SETUPS))
    ap.add_argument("--windows", default=",".join(WINDOWS))
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args(argv)
    LOTS[0], SYMBOL[0] = a.lots, a.symbol
    if a.proxy:
        rows = [r for r in bt.load5(a.proxy)]
        label = "PROXY (Dukascopy WTI x USD/INR, not MCX)"
    else:
        nov = bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet")
        dec = bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet")
        rows = stitched_rows(nov, dec)
        label = "real MCX CRUDEOILM"
    start = date.fromisoformat(a.start) if a.start else rows[0]["timestamp"].date()
    end = date.fromisoformat(a.end) if a.end else rows[-1]["timestamp"].date()
    rows = [r for r in rows if start - timedelta(days=10) <= r["timestamp"].date() <= end]
    bars = ver_rules.build(rows, 9)
    fs = features(rows)
    assert len(fs) == len(bars)
    cfg = replace(ScalpConfig(), va_tpo=a.va == "tpo")
    sig = raw_signals(bars, cfg)
    sessions = sorted({b.t.date() for b in bars if start <= b.t.date() <= end})
    mid = sessions[len(sessions) // 2]
    fired: dict[str, int] = {}
    for hits in sig.values():
        for k in hits:
            fired[k] = fired.get(k, 0) + 1
    _G.update(bars=bars, t15=[f.t15 for f in fs], sig=sig, start=start, end=end, mid=str(mid))
    print(f"{label}; {a.symbol} x {a.lots} lot(s); value area by {a.va}; {start}..{end}: {len(sessions)} sessions, "
          f"split {mid}; setups fired: {fired}", flush=True)
    combos = list(itertools.product(a.setups.split(","), a.windows.split(","), TARGETS, STOPS, BES, TSTOPS, FILTERS))
    with ProcessPoolExecutor(a.workers) as ex:     # fork: workers share _G
        res = list(ex.map(_one, combos, chunksize=8))

    def name(r: dict[str, Any]) -> str:
        u = r["rule"]
        return (f"{u['setup']:15s} {u['window']:4s} T{str(u['target']):5s} S{str(u['stop']):6s} "
                f"BE{('+%g' % u['breakeven_at']) if u['breakeven_at'] else '-':3s} TS{str(u['time_stop_bars'] or '-'):2s} "
                f"{u['filter']:4s}")

    def cell(s: dict[str, Any]) -> str:
        return (f"{s.get('trades', 0):4d}tr {s.get('win_pct', 0):3d}% {s.get('avg_pts', 0):+5.1f}p "
                f"Rs{s.get('net_inr', 0):+9,.0f}")

    min_tr = 10 if len(sessions) < 200 else 60
    ok = [r for r in res if r["in_sample"].get("trades", 0) >= min_tr]
    ok.sort(key=lambda r: r["in_sample"].get("net_inr", 0), reverse=True)
    print(f"\nTOP {a.top} BY FIRST HALF (>= {min_tr} trades)        first half (chosen)         | second half (unseen)        | full")
    for r in ok[:a.top]:
        print(f"  {name(r)} | {cell(r['in_sample'])} | {cell(r['out_of_sample'])} | {cell(r['full'])}")
    both = [r for r in ok if r["out_of_sample"].get("net_inr", 0) > 0 and r["in_sample"].get("net_inr", 0) > 0
            and r["out_of_sample"].get("trades", 0) >= min_tr * 0.8]
    both.sort(key=lambda r: min(r["in_sample"]["net_inr"], r["out_of_sample"]["net_inr"]), reverse=True)
    print(f"\n{len(both)} of {len(ok)} rule sets positive in BOTH halves. Best by the weaker half (net by year):")
    for r in both[:a.top]:
        print(f"  {name(r)} | {cell(r['in_sample'])} | {cell(r['out_of_sample'])} | {cell(r['full'])}")
        if len(r["years"]) > 1:
            print(f"      years: {r['years']}")
    print("\nEach setup over all its combinations (full period): positive / total, median net, best full net")
    for st in a.setups.split(","):
        v = [r["full"].get("net_inr", 0) for r in res if r["rule"]["setup"] == st and r["full"].get("trades", 0) >= min_tr]
        if v:
            print(f"  {st:15s} {sum(x > 0 for x in v):4d} / {len(v):4d}  median Rs {sorted(v)[len(v) // 2]:+9,.0f}  "
                  f"best Rs {max(v):+9,.0f}")
    print("\nGross edge before costs (avg points per trade, full period): top 10")
    g = sorted([r for r in res if r["full"].get("trades", 0) >= 2 * min_tr], key=lambda r: r["full"].get("avg_pts", -99),
               reverse=True)
    for r in g[:10]:
        print(f"  {name(r)} | {cell(r['full'])}  years {r['years'] if len(r['years']) > 1 else ''}")
    with open(a.out, "w") as fh:
        json.dump({"data": label, "symbol": a.symbol, "lots": a.lots, "va": a.va, "period": [str(start), str(end)],
                   "split": str(mid), "setups_fired": fired,
                   "results": [{k: v for k, v in r.items() if k != "trades"} for r in res],
                   "trades_of_best_both_halves": [{"rule": r["rule"], "trades": r["trades"]} for r in both[:5]]},
                  fh, default=str)
    print(f"\nWritten {a.out} ({len(res)} rule sets)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
