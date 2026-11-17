"""Session-range breakout (owner, 17 Nov 2026: "levels come with ranges, ranges come with sessions"). Research only.

MCX crude trades through three sessions (IST): India (09:00-b1), Europe (b1-b2), US (b2-23:30). In each session after
the first, a 15m candle that CLOSES beyond the previous session's high/low -> trade that way (one trade per side per
session, one position at a time; entries until 22:45). Stop: the other end of that range (far), its middle (mid) or
today's opposite extreme so far (day). Target: T x the range height (1, 2) or none (exit 23:15).
1 lot CRUDEOILM, 1 pt slippage a side, costs from core.costs (pass --gross to see points before costs).
17 Nov: India 7851-7920 -> 14:30 close 7928 above it -> long; Europe 7877-7991 -> 18:45 close 8022 above it.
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
from research.structure_rule import MULT, SLIP, summ


def hm(s):
    h, m = map(int, s.split(":"))
    return time(h, m)


def run(rows, b1="13:30", b2="18:30", stop_mode="mid", T=1.0, start=None, end=None, sessions=(1, 2), be=None, trail=None, trail_from=0.0, ladder=None, rej_exit=None, fail=None):
    from research.structure_rule import atr_series
    bars = resample(rows, 15)
    AT = {id(b): v for b, v in zip(bars, atr_series(bars))}
    B1, B2 = hm(b1), hm(b2)
    days: dict[date, list] = {}
    for b in bars:
        days.setdefault(b.start.date(), []).append(b)
    trades = []
    for d in sorted(days):
        if (start and d < start) or (end and d > end):
            continue
        sess = [[], [], []]
        pos, used, dhi, dlo = None, set(), None, None
        xarm = {}

        def close(px, t, why):
            nonlocal pos
            sg = 1 if pos["side"] == "LONG" else -1
            pts = sg * (px - pos["entry"])
            inr = pts * MULT - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=MULT, lots=1)
            trades.append({"opened": f"{pos['t']:%Y-%m-%d %H:%M}", "closed": f"{t:%Y-%m-%d %H:%M}", "side": pos["side"],
                           "entry": pos["entry"], "exit": round(px, 1), "pts": round(pts, 1), "net_inr": round(inr),
                           "why": why, "signal": pos["sig"], "stop": round(pos["stop"], 1),
                           "target": round(pos["tgt"], 1) if pos["tgt"] else None})
            pos = None

        for b in days[d]:
            st = b.start.time()
            k = 0 if st < B1 else 1 if st < B2 else 2
            t = b.end
            newhi, newlo = dhi is not None and b.h > dhi, dlo is not None and b.l < dlo
            dhi = b.h if dhi is None else max(dhi, b.h)
            dlo = b.l if dlo is None else min(dlo, b.l)
            rg = b.h - b.l
            if rej_exit and rg > 0 and newhi and (b.h - max(b.o, b.c)) >= rej_exit * rg:
                xarm["XLONG"] = (len(sess[0]) + len(sess[1]) + len(sess[2]), b.l)
            if rej_exit and rg > 0 and newlo and (min(b.o, b.c) - b.l) >= rej_exit * rg:
                xarm["XSHORT"] = (len(sess[0]) + len(sess[1]) + len(sess[2]), b.h)
            if pos and rej_exit:
                sgp = 1 if pos["side"] == "LONG" else -1
                key = "XLONG" if sgp > 0 else "XSHORT"
                n_now = len(sess[0]) + len(sess[1]) + len(sess[2])
                if key in xarm and 0 < n_now - xarm[key][0] <= 4 and ((sgp > 0 and b.c < xarm[key][1]) or (sgp < 0 and b.c > xarm[key][1])):
                    close(b.c - sgp * SLIP, t, "opposite rejection")
            if pos and fail:  # failed breakout: a 15m close back inside the broken range (past the level, or its middle)
                sgf = 1 if pos["side"] == "LONG" else -1
                back = pos["lvl"] if fail == "level" else pos["lvl"] - sgf * pos["h"] / 2
                if sgf * (b.c - back) < 0 and not ((sgf > 0 and b.l <= pos["stop"]) or (sgf < 0 and b.h >= pos["stop"])):
                    close(b.c - sgf * SLIP, t, "failed breakout")
            if pos:
                sg = 1 if pos["side"] == "LONG" else -1
                if (sg > 0 and b.l <= pos["stop"]) or (sg < 0 and b.h >= pos["stop"]):
                    close((min(b.o, pos["stop"]) if sg > 0 else max(b.o, pos["stop"])) - sg * SLIP, t, "stop")
                elif pos["tgt"] and ((sg > 0 and b.h >= pos["tgt"]) or (sg < 0 and b.l <= pos["tgt"])):
                    close(pos["tgt"] - sg * SLIP, t, "target")
                elif t.time() >= time(23, 15):
                    close(b.c - sg * SLIP, t, "flatten")
                elif be and pos.get("be_px") and ((sg > 0 and b.h >= pos["be_px"]) or (sg < 0 and b.l <= pos["be_px"])):
                    pos["stop"] = max(pos["stop"], pos["entry"]) if sg > 0 else min(pos["stop"], pos["entry"])
                if pos and ladder:  # extended target from the broken level: T(n) = level + n x ladder x range; stop -> T(n-1)
                    pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                    n = int(sg * (pos["best"] - pos["lvl"]) // (ladder * pos["h"]))
                    if n >= 1:
                        lock = pos["entry"] if n == 1 else pos["lvl"] + sg * (n - 1) * ladder * pos["h"]
                        pos["stop"] = max(pos["stop"], lock) if sg > 0 else min(pos["stop"], lock)
                if pos and trail:
                    pos["best"] = max(pos["best"], b.h) if sg > 0 else min(pos["best"], b.l)
                    if sg * (pos["best"] - pos["lvl"]) >= trail_from * pos["h"]:
                        ts = pos["best"] - sg * trail * pos["atr"]
                        pos["stop"] = max(pos["stop"], ts) if sg > 0 else min(pos["stop"], ts)
            if k >= 1 and k in sessions and not pos and t.time() <= time(22, 45) and sess[k - 1]:
                ph, pl = max(x.h for x in sess[k - 1]), min(x.l for x in sess[k - 1])
                h = ph - pl
                for side, cond in (("LONG", b.c > ph), ("SHORT", b.c < pl)):
                    if cond and (k, side) not in used and h > 0:
                        sg = 1 if side == "LONG" else -1
                        entry = b.c + sg * SLIP
                        stop = {"far": pl - 1 if sg > 0 else ph + 1, "mid": (ph + pl) / 2 - sg,
                                "day": dlo - 1 if sg > 0 else dhi + 1}[stop_mode]
                        if sg * (entry - stop) <= 0:
                            continue
                        lvl = ph if sg > 0 else pl
                        pos = {"side": side, "entry": entry, "stop": stop, "t": t,
                               "tgt": lvl + sg * T * h if T else None, "be_px": lvl + sg * be * h if be else None,
                               "best": entry, "lvl": lvl, "h": h, "atr": AT[id(b)],
                               "sig": f"{['India', 'Europe', 'US'][k]} breaks {['India', 'Europe'][k - 1]} range {pl:.0f}-{ph:.0f}"}
                        used.add((k, side))
                        break
            sess[k].append(b)
        if pos:
            close(days[d][-1].c - (1 if pos["side"] == "LONG" else -1) * SLIP, days[d][-1].end, "flatten")
    return trades


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = stitched_rows(bt.load5(f"{a.hist}/CRUDEOILM26NOVFUT.parquet"), bt.load5(f"{a.hist}/CRUDEOILM26DECFUT.parquet"))
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    out = {}
    for (b1, b2), sm, T, sessions in itertools.product((("13:30", "18:30"), ("14:00", "19:00"), ("15:00", "19:30"), ("12:00", "17:30")),
                                                       ("far", "mid", "day"), (1.0, 2.0, None), ((1, 2), (1,), (2,))):
        tr = run(rows, b1, b2, sm, T, start, end, sessions)
        s = summ(tr)
        h = [sum(x["net_inr"] for x in tr if x["opened"][:10] < mid), sum(x["net_inr"] for x in tr if x["opened"][:10] >= mid)]
        gross = sum(x["pts"] for x in tr) * MULT
        mon = {}
        for x in tr:
            mon[x["opened"][:7]] = mon.get(x["opened"][:7], 0) + x["net_inr"]
        d17 = [x for x in tr if x["opened"].startswith("2026-11-17")]
        name = f"sessions {b1}/{b2} trade {'+'.join({1: 'EU', 2: 'US'}[k] for k in sessions):5s} stop {sm:4s} tgt {T or '-'}"
        out[name] = {"full": s, "halves": h, "gross_inr": gross, "months": mon, "day": d17}
    rank = sorted(out.items(), key=lambda kv: -kv[1]["full"].get("net_inr", -1e9))
    print(f"{len(out)} settings, {sum(1 for v in out.values() if v['halves'][0] > 0 and v['halves'][1] > 0)} positive in both halves. Top 15 (1 lot, after costs):")
    for k, v in rank[:15]:
        s = v["full"]
        print(f"  {k:52s} tr {s.get('trades', 0):3d} win {s.get('win_pct', 0):3d}% net {s.get('net_inr', 0):+7,.0f} gross {v['gross_inr']:+7,.0f} "
              f"DD {s.get('max_drawdown_inr', 0):+7,.0f} halves {v['halves'][0]:+6,.0f}/{v['halves'][1]:+6,.0f} "
              f"months {' '.join(f'{x:+,}' for _, x in sorted(v['months'].items()))}")
        for x in v["day"]:
            print(f"      17 Nov: {x['opened'][11:]} {x['side']} {x['entry']:.0f} -> {x['exit']:.0f} ({x['why']}, stop {x['stop']}, tgt {x['target']}) "
                  f"{x['pts']:+.0f} pts gross Rs {x['pts'] * MULT:+,.0f} | {x['signal']}")
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
