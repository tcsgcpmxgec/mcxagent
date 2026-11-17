"""Day-level rule (owner, 17 Nov 2026: "our engine is not looking at day range levels"). Research only.

Levels each day: prior day high/low/close (PDH/PDL/PDC) and the opening range high/low (09:00-10:00, ORH/ORL).
Signals on 15m candles, entries 10:00-22:30 IST, one position, each level traded at most once a day per mode:
  break   a candle CLOSES beyond a level by >= 0.1 ATR, the previous close was on the other side -> trade that way
  reject  a candle's wick goes beyond a level by >= 0.1 ATR but it closes back on the near side, wick >= 30% of the
          candle's range -> trade back away from the level
Stop: stop=day -> today's high (short) / low (long) so far -/+ 1 pt, skipped if more than S ATR away; stop=level -> the level -/+ S x ATR (break) or the wick extreme -/+ 1 pt (reject); stop=candle -> the signal
candle's far extreme -/+ 1 pt. Target: next level in the trade's direction (tgt=next, falls back to 2 ATR when none
is within 4 ATR), a fixed 2 ATR (tgt=2atr), or none (exit 23:15). 1 lot CRUDEOILM, 1 pt slippage, costs.
"""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, time

from cmv.bars import resample
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research.rule_variants import stitched_rows
from research.structure_rule import MULT, SLIP, atr_series, summ


def run(rows, modes=("break", "reject"), use=("pd", "or"), stop_mode="level", S=0.5, tgt="next",
        start: date | None = None, end: date | None = None, log=None):
    bars = resample(rows, 15)
    A = atr_series(bars)
    days: dict[date, list[int]] = {}
    for i, b in enumerate(bars):
        days.setdefault(b.start.date(), []).append(i)
    dl = sorted(days)
    trades, pos = [], None

    def close(px, t, why):
        nonlocal pos
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["entry"])
        inr = pts * MULT - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=MULT, lots=1)
        trades.append({"opened": f"{pos['t']:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": pos["side"],
                       "entry": pos["entry"], "exit": round(px, 1), "pts": round(pts, 1), "net_inr": round(inr),
                       "why": why, "signal": pos["sig"], "stop": round(pos["stop0"], 1),
                       "target": round(pos["tgt"], 1) if pos["tgt"] else None})
        pos = None

    for k, d in enumerate(dl):
        if k == 0 or (start and d < start) or (end and d > end):
            continue
        pidx = days[dl[k - 1]]
        lv = {}
        if "pd" in use:
            lv.update(PDH=max(bars[i].h for i in pidx), PDL=min(bars[i].l for i in pidx), PDC=bars[pidx[-1]].c)
        idx = days[d]
        orb = [bars[i] for i in idx if bars[i].start.time() < time(10, 0)]
        used = set()
        dhi = dlo = None
        for i in idx:
            b, a, t = bars[i], A[i], bars[i].end
            dhi = b.h if dhi is None else max(dhi, b.h)
            dlo = b.l if dlo is None else min(dlo, b.l)
            if "or" in use and b.start.time() >= time(10, 0) and "ORH" not in lv and orb:
                lv.update(ORH=max(x.h for x in orb), ORL=min(x.l for x in orb))
            if pos:
                sg = 1 if pos["side"] == "LONG" else -1
                if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                    close((min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])) - sg * SLIP, t, "stop")
                elif pos["tgt"] and ((sg > 0 and b.h >= pos["tgt"]) or (sg < 0 and b.l <= pos["tgt"])):
                    close(pos["tgt"] - sg * SLIP, t, "target")
                elif t.time() >= time(23, 15):
                    close(b.c - sg * SLIP, t, "flatten")
            if pos or not (time(10, 0) < t.time() <= time(22, 30)) or a <= 0:
                continue
            pc = bars[i - 1].c
            rng = b.h - b.l
            for name, L in sorted(lv.items(), key=lambda x: abs(x[1] - b.c)):
                sig = None
                if "break" in modes and (name, "break") not in used:
                    if pc <= L and b.c >= L + 0.1 * a:
                        sig = ("LONG", "break")
                    elif pc >= L and b.c <= L - 0.1 * a:
                        sig = ("SHORT", "break")
                if not sig and "reject" in modes and (name, "reject") not in used and rng > 0:
                    if b.h >= L + 0.1 * a and b.c < L and pc < L and (b.h - max(b.o, b.c)) >= 0.3 * rng:
                        sig = ("SHORT", "reject")
                    elif b.l <= L - 0.1 * a and b.c > L and pc > L and (min(b.o, b.c) - b.l) >= 0.3 * rng:
                        sig = ("LONG", "reject")
                if not sig:
                    continue
                side, mode = sig
                sg = 1 if side == "LONG" else -1
                entry = b.c + sg * SLIP
                if stop_mode == "day":  # today's extreme so far (owner, 17 Nov: "the stoploss was today's high")
                    stop = (dlo - 1) if sg > 0 else (dhi + 1)
                    if abs(entry - stop) > S * a:  # too far: skip (S = max stop in ATR for this mode)
                        continue
                elif stop_mode == "candle":
                    stop = (b.l - 1) if sg > 0 else (b.h + 1)
                elif mode == "break":
                    stop = L - sg * S * a
                else:
                    stop = (b.l - 1) if sg > 0 else (b.h + 1)
                if sg * (entry - stop) <= 0:
                    continue
                tp = None
                if tgt == "2atr":
                    tp = entry + sg * 2 * a
                elif tgt == "opp":  # the day's opposite extreme so far, else 2 ATR
                    v = dhi if sg > 0 else dlo
                    tp = v if sg * (v - entry) > 0.5 * a else entry + sg * 2 * a
                elif isinstance(tgt, float):  # R multiple of the risk
                    tp = entry + sg * tgt * abs(entry - stop)
                elif tgt == "next":
                    ahead = [v for v in lv.values() if sg * (v - entry) > 0.5 * a]
                    nxt = min(ahead, key=lambda v: abs(v - entry)) if ahead else None
                    tp = nxt if nxt is not None and abs(nxt - entry) <= 4 * a else entry + sg * 2 * a
                pos = {"side": side, "entry": entry, "stop": stop, "stop0": stop, "t": t, "tgt": tp,
                       "sig": f"{mode} {name} {L:.0f}"}
                used.add((name, mode))
                break
        if pos:  # flatten any leftover at the day's last candle
            close(bars[idx[-1]].c - (1 if pos["side"] == "LONG" else -1) * SLIP, bars[idx[-1]].end, "flatten")
    return trades


GRID = {
    "modes": [("break",), ("reject",), ("break", "reject")],
    "use": [("pd",), ("or",), ("pd", "or")],
    "stop": [("level", 0.5), ("level", 1.0), ("candle", 0)],
    "tgt": ["next", "2atr", None],
}


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    sessions = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(sessions[len(sessions) // 2])
    out = {}
    for m, u, (sm, S), tg in itertools.product(GRID["modes"], GRID["use"], GRID["stop"], GRID["tgt"]):
        tr = run(rows, m, u, sm, S, tg, start, end)
        s = summ(tr)
        h = [summ([x for x in tr if x["opened"][:10] < mid]).get("net_inr", 0), summ([x for x in tr if x["opened"][:10] >= mid]).get("net_inr", 0)]
        mon = {}
        for x in tr:
            mon[x["opened"][:7]] = mon.get(x["opened"][:7], 0) + x["net_inr"]
        name = f"{'+'.join(m)} | {'+'.join(u)} | stop {sm}{S if sm == 'level' else ''} | tgt {tg}"
        d17 = [x for x in tr if x["opened"].startswith("2026-11-17")]
        out[name] = {"full": s, "halves": h, "months": mon, "day": d17}
    rank = sorted(out.items(), key=lambda kv: -kv[1]["full"].get("net_inr", -1e9))
    both = sum(1 for _, v in out.items() if v["halves"][0] > 0 and v["halves"][1] > 0)
    print(f"{len(out)} settings; {both} positive in both halves. Top 15 by net (1 lot):")
    for k, v in rank[:15]:
        s = v["full"]
        print(f"  {k:52s} tr {s.get('trades', 0):3d} win {s.get('win_pct', 0):3d}% net {s.get('net_inr', 0):+7,.0f} DD {s.get('max_drawdown_inr', 0):+7,.0f} "
              f"halves {v['halves'][0]:+6,.0f}/{v['halves'][1]:+6,.0f} months {' '.join(f'{x:+,}' for _, x in sorted(v['months'].items()))} | 17Nov "
              + "; ".join(f"{x['opened'][11:]} {x['side'][0]} {x['signal']} {x['entry']:.0f}->{x['exit']:.0f} {x['net_inr']:+}" for x in v["day"]))
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
