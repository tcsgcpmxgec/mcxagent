"""One algorithm instead of three parallel books (owner, 17 Nov 2026: "make decisions for these rules instead of running
them in parallel ... it will not conflict"). Research only.

The three rules (CMV candidate, rejection, session breakout) only PROPOSE trades. One decision step owns ONE position:
  flat + signal            -> take it (simultaneous signals: higher priority rule first)
  in position, same side   -> ignore, or 'handover': keep the position (no new costs) and switch to the newer rule's exit
  in position, opposite    -> policy: ignore | close (go flat) | reverse | reverse only if the new rule's priority >= owner's
Each rule's own exit (stop, targets, 23:15) runs the position it owns. 1 lot CRUDEOILM; a cut trade closes at the
signal candle's close with 1 pt slippage; CMV's partial bookings are modelled by its average exit (a cut CMV trade
closes the whole lot at the cut price). Costs from core.costs."""
from __future__ import annotations

import argparse
import itertools
import json
from datetime import date

from cmv.bars import resample
from core.costs import round_trip_cost_inr
from research import cmv_backtest as bt
from research import exit_variants as ev
from research import rejection_rule as rj
from research import session_ranges as sr2
from research.plan_backtest import CAND, book
from research.points_by_daytype import day_types
from research.rule_variants import stitched_rows
from research.structure_rule import MULT, SLIP


def eff_exit(t):
    sg = 1 if t["side"] == "LONG" else -1
    return t["entry"] + sg * t["pts"]


def simulate(sigs, closes, opp="reverse", same="ignore", prio=None):
    """sigs: list of (rule, trade). closes: {'YYYY-MM-DD HH:MM' -> 15m close at that time}."""
    prio = prio or {"SES": 3, "REJ": 2, "CMV": 1}
    sigs = sorted(sigs, key=lambda x: (x[1]["opened"], -prio[x[0]]))
    out, pos, log = [], None, {"ignored_same": 0, "ignored_opp": 0, "closed_opp": 0, "reversed": 0, "handover": 0}

    def finish(px, t, why):
        nonlocal pos
        sg = 1 if pos["side"] == "LONG" else -1
        pts = sg * (px - pos["entry"])
        inr = pts * MULT - round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=MULT, lots=1)
        out.append({"opened": pos["opened"], "closed": t, "side": pos["side"], "entry": pos["entry"], "exit": round(px, 1),
                    "pts": round(pts, 1), "net_inr": round(inr), "rules": "+".join(pos["rules"]), "why": why})
        pos = None

    def open_(rule, t):
        nonlocal pos
        pos = {"side": t["side"], "entry": t["entry"], "opened": t["opened"], "path": t, "owner": rule, "rules": [rule]}

    for rule, t in sigs:
        if pos and pos["path"]["closed"] <= t["opened"]:
            finish(eff_exit(pos["path"]), pos["path"]["closed"], pos["owner"] + " exit")
        if not pos:
            open_(rule, t); continue
        if t["side"] == pos["side"]:
            if same == "handover" and t["closed"] > pos["path"]["closed"]:
                pos["path"], pos["owner"] = t, rule; pos["rules"].append(rule); log["handover"] += 1
            else:
                log["ignored_same"] += 1
            continue
        if opp == "ignore" or (opp == "prio" and prio[rule] < prio[pos["owner"]]):
            log["ignored_opp"] += 1; continue
        c = closes.get(t["opened"])
        if c is None:
            log["ignored_opp"] += 1; continue
        sg = 1 if pos["side"] == "LONG" else -1
        finish(c - sg * SLIP, t["opened"], f"{rule} opposite signal")
        if opp == "close":
            log["closed_opp"] += 1
        else:
            open_(rule, t); log["reversed"] += 1
    if pos:
        finish(eff_exit(pos["path"]), pos["path"]["closed"], pos["owner"] + " exit")
    return out, log


def simulate_stack(sigs, closes, opp="ignore", prio=None, max_lots=3):
    """Same side: each rule adds its own lot with its own exit (max_lots, one per rule). Opposite side never hedges:
    ignore | close (all lots, go flat) | reverse (close all, take the new one) | prio (reverse only if the new rule's
    priority >= the highest owner's, else ignore)."""
    prio = prio or {"SES": 3, "REJ": 2, "CMV": 1}
    sigs = sorted(sigs, key=lambda x: (x[1]["opened"], -prio[x[0]]))
    out, legs, log = [], [], {"stacked": 0, "ignored_opp": 0, "reversed": 0, "closed_opp": 0, "full": 0}

    def fin(leg, px, t, why):
        sg = 1 if leg["side"] == "LONG" else -1
        pts = sg * (px - leg["entry"])
        inr = pts * MULT - round_trip_cost_inr(side=leg["side"], entry=leg["entry"], exit=px, multiplier=MULT, lots=1)
        out.append({"opened": leg["opened"], "closed": t, "side": leg["side"], "entry": leg["entry"], "exit": round(px, 1),
                    "pts": round(pts, 1), "net_inr": round(inr), "rules": leg["rule"], "why": why})

    for rule, t in sigs:
        for leg in [l for l in legs if l["path"]["closed"] <= t["opened"]]:
            fin(leg, eff_exit(leg["path"]), leg["path"]["closed"], leg["rule"] + " exit"); legs.remove(leg)
        if not legs:
            legs.append({"rule": rule, "side": t["side"], "entry": t["entry"], "opened": t["opened"], "path": t}); continue
        if t["side"] == legs[0]["side"]:
            if len(legs) < max_lots and rule not in {l["rule"] for l in legs}:
                legs.append({"rule": rule, "side": t["side"], "entry": t["entry"], "opened": t["opened"], "path": t}); log["stacked"] += 1
            else:
                log["full"] += 1
            continue
        top = max(prio[l["rule"]] for l in legs)
        c = closes.get(t["opened"])
        if opp == "ignore" or c is None or (opp == "prio" and prio[rule] < top):
            log["ignored_opp"] += 1; continue
        for leg in legs:
            sg = 1 if leg["side"] == "LONG" else -1
            fin(leg, c - sg * SLIP, t["opened"], f"{rule} opposite signal")
        legs = []
        if opp == "close":
            log["closed_opp"] += 1
        else:
            legs.append({"rule": rule, "side": t["side"], "entry": t["entry"], "opened": t["opened"], "path": t}); log["reversed"] += 1
    for leg in legs:
        fin(leg, eff_exit(leg["path"]), leg["path"]["closed"], leg["rule"] + " exit")
    return out, log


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
    closes = {f"{b.end:%Y-%m-%d %H:%M}": b.c for b in bars}
    dt = day_types(bars)
    start, end = date(2026, 8, 10), rows[-1]["timestamp"].date()
    ss = sorted({r["timestamp"].date() for r in rows if start <= r["timestamp"].date() <= end})
    mid = str(ss[len(ss) // 2])
    cmv = ev.run(CAND, {}, bt.Series(nov, 15), bt.Series(dec, 15), start, end)["trade_list"]
    for t in cmv:  # 1 lot
        t["net_inr"] = round(t["pts"] * MULT - round_trip_cost_inr(side=t["side"], entry=t["entry"], exit=eff_exit(t), multiplier=MULT, lots=1))
    R = {"CMV": cmv, "REJ": rj.run(rows, 2.0, 0.3, None, start, end),
         "SES": sr2.run(rows, "13:30", "18:30", "day", None, start, end, (1,), ladder=1.0)}
    sigs = [(k, t) for k, v in R.items() for t in v]

    def rep(name, tr, log=None):
        s = book(tr)
        h = [sum(t["net_inr"] for t in tr if t["closed"][:10] < mid), sum(t["net_inr"] for t in tr if t["closed"][:10] >= mid)]
        ty = {}
        for t in tr:
            k = dt[t["opened"][:10]][0]
            x = ty.setdefault(k, [0, 0, 0]); x[0] += 1; x[1] += t["net_inr"] > 0; x[2] += t["net_inr"]
        d17 = sum(t["net_inr"] for t in tr if t["opened"].startswith("2026-11-17"))
        print(f"{name:58s} {s['trades']:3d} win {s['win_pct']:2d}% net {s['net']:+8,} DD {s['max_dd']:+7,} "
              f"halves {h[0]:+7,.0f}/{h[1]:+7,.0f} worst day {s['worst_day']:+6,} 17Nov {d17:+6,}")
        print(f"{'':6s}months {' '.join(f'{v:+,}' for v in s['months'].values())}" + (f"  | {log}" if log else ""))
        print(f"{'':6s}" + " | ".join(f"{k} {v[0]}t {100 * v[1] // max(v[0], 1)}% {v[2]:+,}" for k, v in sorted(ty.items())))
        return {"net": s["net"], "dd": s["max_dd"], "halves": h, "win": s["win_pct"], "trades": s["trades"],
                "months": s["months"], "types": ty, "d17": d17, "log": log}

    out = {}
    print("1 lot per position, after costs, 72 sessions\n")
    out["parallel"] = rep("PARALLEL (now): three books, 1 lot each", sum(R.values(), []))
    print()
    prios = {"SES>REJ>CMV": {"SES": 3, "REJ": 2, "CMV": 1}, "SES>CMV>REJ": {"SES": 3, "CMV": 2, "REJ": 1},
             "CMV>SES>REJ": {"CMV": 3, "SES": 2, "REJ": 1}, "REJ>SES>CMV": {"REJ": 3, "SES": 2, "CMV": 1}}
    for (pn, pr), opp, same in itertools.product(prios.items(), ("ignore", "close", "reverse", "prio"), ("ignore", "handover")):
        tr, log = simulate(sigs, closes, opp, same, pr)
        out[f"{pn} opp={opp} same={same}"] = rep(f"ONE: prio {pn}, opposite={opp}, same side={same}", tr, log)
    print("\nSTACKED: agreeing rules add a lot each (max 3), opposite signals never hedge")
    for (pn, pr), opp in itertools.product(prios.items(), ("ignore", "close", "reverse", "prio")):
        if opp in ("ignore", "close", "reverse") and pn != "SES>REJ>CMV":
            continue  # priority only matters for 'prio' (and simultaneous ordering)
        tr, log = simulate_stack(sigs, closes, opp, pr)
        out[f"STACK {pn} opp={opp}"] = rep(f"STACK: prio {pn}, opposite={opp}", tr, log)
    best = max((k for k in out if k.startswith("STACK")), key=lambda k: out[k]["net"])
    print(f"\nBest stacked algorithm: {best}")
    pn, opp = best[6:].split(" opp=")
    tr, _ = simulate_stack(sigs, closes, opp, prios[pn])
    print("17 Nov trades:")
    for t in tr:
        if t["opened"].startswith("2026-11-17"):
            print("  ", t)
    with open(a.out, "w") as fh:
        json.dump({"results": out, "best": best, "best_trades": tr}, fh, indent=1, default=str)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
