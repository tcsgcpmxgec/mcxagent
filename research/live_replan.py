"""Live re-plan test (owner 29 Nov): the plan from the close is tracked on new candles and replaced when the market
changes. Research only. Entry, stop, targets and exits are the tested rule of rulebooks/day_plan.py.

Modes
  fixed     the two plans from the previous close only (= rulebooks/day_plan.track; 58 trades, +489 on 27 Jul - 27 Nov)
  roll      a side gets a new trigger when its plan is used up: after a trade closes, after a confirmed entry is skipped
            (stop too far) or when its break window runs out; the new trigger = the nearest level at least GAP points
            beyond the current close (same level set as the morning plan)
  pattern   roll + a 15m pattern that is FORMING moves that side's trigger to its neckline when the neckline is nearer to
            price than the level (bullish pattern -> long trigger, bearish -> short)
Points per lot after COST_PTS; one trade open at a time; entries until 22:30.

Usage: python3 -m research.live_replan --m5 dec5.parquet --mode pattern
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date
import json
from typing import Any, Sequence

from research.patterns_eval import full_days, load_nov, resample_v
from rulebooks import day_plan as dp
from rulebooks import patterns as pt
from rulebooks.signals import atr_series

COST_PTS = 8.0


def _nearest(levels: Sequence[tuple[float, str]], px: float, up: bool) -> tuple[float, str] | None:
    c = [x for x in levels if (x[0] >= px + dp.GAP if up else x[0] <= px - dp.GAP)]
    if not c:
        return None
    return min(c, key=lambda x: x[0]) if up else max(c, key=lambda x: x[0])


def run_day(plan: dict[str, Any], bars: Sequence, j0: int, j1: int, mode: str, ev_at: dict, atrs: Sequence[float],
            piv: Sequence) -> list[dict[str, Any]]:
    levels = [(l["price"], l["name"]) for l in plan["levels"]]
    trig = {"short": plan["short"] and (plan["short"]["level"], plan["short"]["name"]),
            "long": plan["long"] and (plan["long"]["level"], plan["long"]["name"])}
    broke: dict[str, Any] = {"short": None, "long": None}
    done = {"short": False, "long": False}
    pos: dict[str, Any] | None = None
    out: list[dict[str, Any]] = []

    def rearm(side: str, px: float) -> None:
        if mode == "fixed":
            done[side] = True
            return
        trig[side] = _nearest(levels, px, side == "long")
        broke[side] = None
        done[side] = trig[side] is None

    for j in range(j0, j1 + 1):
        b = bars[j]
        if pos:
            up = pos["side"] == "long"
            if (b.l <= pos["stop"]) if up else (b.h >= pos["stop"]):
                pos["legs"].append((pos["stop"], pos["size"])); pos["size"] = 0; pos["exit"] = "stop"
            else:
                if not pos["t1_hit"] and ((b.h >= pos["t1"]) if up else (b.l <= pos["t1"])):
                    pos["legs"].append((pos["t1"], 0.5)); pos["size"] = 0.5; pos["t1_hit"] = True; pos["stop"] = pos["entry"]
                if pos["t1_hit"] and ((b.h >= pos["t2"]) if up else (b.l <= pos["t2"])):
                    pos["legs"].append((pos["t2"], pos["size"])); pos["size"] = 0; pos["exit"] = "T2"
                elif any(e["kind"] == "CHoCH" and e["dir"] == ("DOWN" if up else "UP") for e in ev_at.get(j, [])):
                    pos["legs"].append((b.c, pos["size"])); pos["size"] = 0; pos["exit"] = "CHoCH against"
                elif dp._t(b) >= dp.FLAT_AT or j == j1:
                    pos["legs"].append((b.c, pos["size"])); pos["size"] = 0; pos["exit"] = "time"
            if pos["size"] == 0:
                sg = 1 if up else -1
                pts = sum(sg * (px - pos["entry"]) * w for px, w in pos["legs"]) - COST_PTS
                out.append({k: pos[k] for k in ("day", "side", "trigger", "why", "entry_t", "entry", "stop0", "t1", "t2", "exit")} | {"pts": round(pts, 1)})
                closed_side = pos["side"]
                pos = None
                rearm(closed_side, b.c)  # the plan on this side is used up: a new one from here
            continue
        if dp._t(b) > dp.LAST_ENTRY:
            continue
        if mode == "pattern" and j % 2 == 0:  # forming patterns move a trigger to their neckline
            found = pt.detect_patterns(bars, atrs, j, [p for p in piv if p.i + pt.K <= j])
            act, _ = pt.active_patterns(found, j)
            for p in act:
                if p["status"] != "FORMING" or p["_up"] is None or p["neckline_or_boundary"] is None:
                    continue
                side = "long" if p["_up"] else "short"
                nk = p["neckline_or_boundary"]
                if done[side] or broke[side] is not None:
                    continue
                ok = nk >= b.c + dp.GAP if side == "long" else nk <= b.c - dp.GAP
                cur = trig[side]
                if ok and (cur is None or (nk < cur[0] if side == "long" else nk > cur[0])):
                    trig[side] = (round(nk, 1), p["pattern_name"] + " neckline")
        for side in ("short", "long"):
            if done[side] or pos or trig[side] is None:
                continue
            up = side == "long"
            lvl, name = trig[side]
            past = (b.c > lvl) if up else (b.c < lvl)
            br = broke[side]
            if br is None:
                if not past:
                    continue
                br = broke[side] = {"j": j - 1, "ext": b.l if up else b.h}
            else:
                br["ext"] = min(br["ext"], b.l) if up else max(br["ext"], b.h)
                if j - br["j"] > dp.BREAK_WINDOW:
                    if mode == "fixed":
                        broke[side] = {"j": j, "ext": b.l if up else b.h} if past else None
                    else:
                        rearm(side, b.c)
                    continue
                if not past:
                    broke[side] = None
                    continue
            body = (b.c > b.o) if up else (b.c < b.o)
            if not (body and (dp._fvg(bars, j, up) or dp._fvg(bars, j - 1, up))):
                continue
            stop = (min(br["ext"], b.l) - dp.STOP_BUF) if up else (max(br["ext"], b.h) + dp.STOP_BUF)
            if abs(b.c - stop) > dp.MAX_RISK:
                rearm(side, b.c)
                continue
            t1, t2 = dp.targets_from(b.c, up, plan["targets"])
            pos = {"day": str(dp._day(b)), "side": side, "trigger": lvl, "why": name, "entry_t": dp._hm(b), "entry": b.c, "stop": stop,
                   "stop0": round(stop, 1), "t1": t1, "t2": t2, "t1_hit": False, "size": 1.0, "legs": [], "exit": None}
    return out


def summary(tr: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not tr:
        return {"n": 0, "net": 0}
    return {"n": len(tr), "net": round(sum(t["pts"] for t in tr), 1), "win": round(100 * sum(t["pts"] > 0 for t in tr) / len(tr))}


def run(m5: str, mode: str, start: date, end: date) -> dict[str, Any]:
    rows = load_nov(m5, date(2026, 5, 1), end)
    bars = resample_v(rows, 15)
    atrs = atr_series(bars)
    piv = pt.fractal_swings(bars)
    ev_at: dict[int, list] = defaultdict(list)
    for e in pt.structure_events(bars, piv):
        ev_at[e["i"]].append(e)
    idx = defaultdict(list)
    for i, b in enumerate(bars):
        idx[dp._day(b)].append(i)
    good, days, tr = full_days(rows, 150), sorted(idx), []
    for k, d in enumerate(days):
        if k == 0 or not (start <= d <= end) or d not in good:
            continue
        plan = dp.build_plan(bars[:idx[d][0]], d)
        if plan:
            tr += run_day(plan, bars, idx[d][0], idx[d][-1], mode, ev_at, atrs, piv)
    S = lambda f: summary([t for t in tr if f(t)])  # noqa: E731
    cut = "2026-09-30"
    return {"mode": mode, "all": summary(tr), "short": S(lambda t: t["side"] == "short"), "long": S(lambda t: t["side"] == "long"),
            "first_half": S(lambda t: t["day"] < cut), "second_half": S(lambda t: t["day"] >= cut),
            "by_month": {m: S(lambda t, m=m: t["day"][:7] == m) for m in sorted({t["day"][:7] for t in tr})},
            "pattern_triggers": S(lambda t: "neckline" in t["why"]), "level_triggers": S(lambda t: "neckline" not in t["why"]),
            "trades": tr}


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--m5", required=True)
    ap.add_argument("--mode", default="pattern", choices=("fixed", "roll", "pattern"))
    ap.add_argument("--start", default="2026-07-27")
    ap.add_argument("--end", default="2026-11-27")
    ap.add_argument("--out", default="live_replan.json")
    a = ap.parse_args(argv)
    r = run(a.m5, a.mode, date.fromisoformat(a.start), date.fromisoformat(a.end))
    json.dump(r, open(a.out, "w"), indent=1, default=str)
    print(json.dumps({k: v for k, v in r.items() if k != "trades"}, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
