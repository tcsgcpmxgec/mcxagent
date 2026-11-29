"""The owner's way of reading a day (28 Nov), run over stored history to see how it does. Research only; nothing
live uses it, and it is not wired into the dashboard.

Before the open: the prior day's high / low / close, its POC / VAH / VAL, the CPR, the week's high / low and PP.
During the day: value = the candles since the last BOS / CHoCH (their volume profile). A BOS / CHoCH that closes
outside that value area sets the direction. Entry:
  - at that close when the break candle also went through a level known before the open, else
  - on the first failed retest of that value's POC within RETEST_WINDOW candles (the candle reaches the POC and closes
    back away from it in the trade's direction).
Stop: 1 point beyond the value area and the last swing. Targets: the levels known before the open (T1 the nearest at
least 30 points away, T2 the next). Half off at T1; the rest at T2, on a CHoCH against, or at FLAT_AT. One trade at a
time; entries until LAST_ENTRY. Points per lot; COST_PTS per trade.

Usage: python3 research/value_structure.py --nov ~/hist_big/CRUDEOILM26NOVFUT.parquet --dec dec5.json [--tf 15]
"""

from __future__ import annotations

import argparse
import json
from datetime import date, time
from typing import Any, Sequence

from cmv.bars import Bar
from research.patterns_eval import WARMUP_SESSIONS, _bars5, full_days, load_dec, load_nov, resample_v
from rulebooks import patterns as pt
from rulebooks.signals import atr_series

COST_PTS = 8.0
RETEST_WINDOW = 8
MIN_VALUE_CANDLES = 4
LAST_ENTRY, FLAT_AT = time(22, 30), time(23, 15)
PRE_NAMES = ("PDH", "PDL", "PDC", "prior POC", "prior VAH", "prior VAL", "week high", "week low", "weekly PP", "PWH", "PWL")
PRIOR_DAY = ("PDH", "PDL", "PDC", "prior POC", "prior VAH", "prior VAL")
CONFIRM = False  # owner 29 Nov: the BOS / CHoCH must also pass candle + volume + delta (patterns.confirm_entry on the move)
MODE = "A"   # A: break-through entries and POC retests, stop beyond value and swing, all levels; B: retests only, stop beyond value, prior-day levels and CPR only


def _t(b: Bar) -> time:
    return b.start.astimezone(pt.IST_TZ).time()


def run_day(bars: Sequence[Bar], day: date) -> list[dict[str, Any]]:
    """The trades of one day (bars: earlier sessions for the levels, then the day)."""
    atrs = atr_series(bars)
    piv = pt.fractal_swings(bars)
    sev = pt.structure_events(bars, piv)
    idx = [i for i, b in enumerate(bars) if pt._day(b) == day]
    if not idx or idx[0] < 2:
        return []
    first, last = idx[0], idx[-1]
    kl = pt.key_levels(bars, first - 1, day, atrs, [p for p in piv if p.i + pt.K <= first - 1], bars[first - 1].c)
    cp = pt.cpr_levels(bars[:first], day, None)
    pre = [(x["price"], x["name"]) for x in kl if x["name"] in (PRIOR_DAY if MODE == "B" else PRE_NAMES)]
    pre += [(cp[k], n) for k, n in (("prev_tc", "CPR TC"), ("prev_pp", "CPR PP"), ("prev_bc", "CPR BC")) if cp.get(k) is not None]
    pre_px = [p for p, _ in pre]
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    cut = first
    for j in idx:
        b = bars[j]
        evs = [e for e in sev if e["i"] == j]
        # ---- manage the open trade on this candle
        if pos:
            up, sg = pos["up"], (1 if pos["up"] else -1)
            done = None
            if (b.l <= pos["stop"]) if up else (b.h >= pos["stop"]):
                done = (pos["stop"], "stop")
            else:
                if not pos["t1_hit"] and ((b.h >= pos["t1"]) if up else (b.l <= pos["t1"])):
                    pos["t1_hit"] = True
                if (b.h >= pos["t2"]) if up else (b.l <= pos["t2"]):
                    done = (pos["t2"], "T2")
                elif any(e["kind"] == "CHoCH" and e["dir"] == ("DOWN" if up else "UP") for e in evs):
                    done = (b.c, "CHoCH against")
                elif _t(b) >= FLAT_AT or j == last:
                    done = (b.c, "day end")
            if done:
                rest = (done[0] - pos["fill"]) * sg
                pts = 0.5 * (pos["t1"] - pos["fill"]) * sg + 0.5 * rest if pos["t1_hit"] else rest
                trades.append({**{k: pos[k] for k in ("side", "in_t", "fill", "stop", "t1", "t2", "t1_hit", "how", "value_poc")},
                               "out_t": b.start.isoformat(), "out_px": round(done[0], 1), "exit": done[1], "pts": round(pts, 1)})
                pos = None
        # ---- a BOS / CHoCH out of the value built since the last one
        for e in evs:
            seg = bars[cut:j]
            cut = j
            if len(seg) < MIN_VALUE_CANDLES:
                continue
            prof = pt.volume_profile(seg)
            if not prof:
                continue
            up = e["dir"] == "UP"
            if not ((b.c > prof["vah"]) if up else (b.c < prof["val"])):
                continue
            if CONFIRM and not pt.confirm_entry(bars, j, up, None, sev, "levels", piv)["ok"]:
                continue
            through = [n for p, n in pre if ((bars[j - 1].c < p < b.c) if up else (b.c < p < bars[j - 1].c))]
            pending = {"up": up, "poc": prof["poc"], "vah": prof["vah"], "val": prof["val"], "j": j, "through": through}
            if MODE == "A" and through and pos is None and _t(b) <= LAST_ENTRY:
                pos = _open(bars, j, pending, piv, pre_px, "break through " + "/".join(through))
                pending = None
        if pos is None and pending and j > pending["j"]:
            up, poc = pending["up"], pending["poc"]
            if j - pending["j"] > RETEST_WINDOW or ((b.c > pending["vah"]) if not up else (b.c < pending["val"])):
                pending = None  # too late, or price went back inside the old value: no trade
            elif _t(b) <= LAST_ENTRY and ((b.h >= poc and b.c < poc and b.c < b.o) if not up else (b.l <= poc and b.c > poc and b.c > b.o)):
                pos = _open(bars, j, pending, piv, pre_px, "failed POC retest")
                pending = None
    return trades


def _open(bars: Sequence[Bar], j: int, v: dict[str, Any], piv: Sequence[pt.Pivot], pre_px: Sequence[float], how: str) -> dict[str, Any] | None:
    up = v["up"]
    b = bars[j]
    sw = [p for p in piv if p.kind == ("L" if up else "H") and p.i + pt.K <= j] if MODE == "A" else []
    if up:
        stop = min(v["val"], sw[-1].price if sw else v["val"]) - 1
    else:
        stop = max(v["vah"], sw[-1].price if sw else v["vah"]) + 1
    if (stop >= b.c) if up else (stop <= b.c):
        return None
    t1, t2, _ = pt.t1_t2(b.c, up, pre_px)
    return {"up": up, "side": "LONG" if up else "SHORT", "in_t": b.start.isoformat(), "fill": b.c, "stop": round(stop, 1),
            "t1": round(t1, 1), "t2": round(t2, 1), "t1_hit": False, "how": how, "value_poc": round(v["poc"], 1)}


def run(nov: str, dec: str | None, tf: int, start: date, nov_end: date = date(2026, 11, 17)) -> dict[str, Any]:
    nov_rows = load_nov(nov, date(2026, 6, 1), nov_end)
    segs = [(nov_rows, sorted(d for d in full_days(nov_rows) if d >= start))]
    if dec:
        dec_rows = load_dec(dec)
        segs.append((dec_rows, sorted(d for d in full_days(dec_rows, 80) if d > nov_end)))
    out: list[dict[str, Any]] = []
    days_run = 0
    for rows, days in segs:
        bars = _bars5(rows) if tf == 5 else resample_v(rows, tf)
        starts: dict[date, int] = {}
        for i, b in enumerate(bars):
            starts.setdefault(pt._day(b), i)
        order = sorted(starts)
        for day in days:
            if day not in starts:
                continue
            k = order.index(day)
            lo = starts[order[max(0, k - WARMUP_SESSIONS)]]
            hi = starts[order[k + 1]] if k + 1 < len(order) else len(bars)
            for t in run_day(bars[lo:hi], day):
                out.append(dict(t, day=str(day)))
            days_run += 1
    return {"tf": tf, "days": days_run, "trades": out}


def summary(trades: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0}
    p = [t["pts"] for t in trades]
    return {"n": len(p), "win": round(sum(1 for x in p if x > 0) / len(p) * 100, 1), "gross": round(sum(p), 1),
            "net": round(sum(p) - COST_PTS * len(p), 1), "avg_net": round(sum(p) / len(p) - COST_PTS, 1)}


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--nov", required=True)
    ap.add_argument("--dec", default="")
    ap.add_argument("--nov-end", default="2026-11-17")
    ap.add_argument("--tf", type=int, default=15)
    ap.add_argument("--start", default="2026-08-03")
    ap.add_argument("--out", default="value_structure.json")
    a = ap.parse_args(argv)
    r = run(a.nov, a.dec or None, a.tf, date.fromisoformat(a.start), date.fromisoformat(a.nov_end))
    tr = r["trades"]
    r["summary"] = {"all": summary(tr), "long": summary([t for t in tr if t["side"] == "LONG"]), "short": summary([t for t in tr if t["side"] == "SHORT"]),
                    "first_half": summary([t for t in tr if t["day"] < "2026-09-22"]), "second_half": summary([t for t in tr if t["day"] >= "2026-09-22"]),
                    "by_month": {m: summary([t for t in tr if t["day"][:7] == m]) for m in sorted({t["day"][:7] for t in tr})},
                    "break_through": summary([t for t in tr if t["how"].startswith("break")]), "poc_retest": summary([t for t in tr if t["how"] == "failed POC retest"])}
    json.dump(r, open(a.out, "w"), indent=1)
    print(json.dumps({"tf": a.tf, "days": r["days"], **r["summary"]}, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
