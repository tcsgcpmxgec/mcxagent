"""Today's two plans and what to do now (owner 29 Nov 2026). Display only: nothing here places, sizes or exits a trade.

The rule tested on the live contract (research/eod_two_plans.py, break close + fair value gap, both plans:
58 trades +489 points after costs, 27 Jul - 27 Nov, every month positive):

Plan, fixed from the previous session's close
  levels   previous day and previous week CPR (TC / PP / BC), Camarilla R3 R4 S3 S4, high and low
  short    trigger = the nearest level at least GAP points below the close
  long     trigger = the nearest level at least GAP points above the close
  targets  the levels plus the edges of the memory zones of the last ZONE_SESSIONS sessions
Entry, 15-minute candles, a candle starting no later than 22:30
  a candle CLOSES past the trigger with its body the trade's way, and it (or the candle before it) leaves a 3-candle
  fair value gap the trade's way (long: the candle's low above the high of the candle two before it; short mirror)
  -> enter at that close. Watching lasts BREAK_WINDOW candles after the first close past the trigger; a close back
  through the trigger ends it. Stop STOP_BUF points past the extreme since that first close; no trade if more than
  MAX_RISK points away. T1 = the nearest target at least MIN_T1 points away, T2 the next.
Exit
  T1 touched: half off, stop to entry. The rest at T2, the stop, a 15m CHoCH against, or 23:15.
One trade at a time: while one plan's trade is open the other plan does not enter.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Sequence

from cmv.bars import Bar
from core.freshness import IST_TZ
from rulebooks import patterns as pt

GAP = 10.0
STOP_BUF = 5.0
MAX_RISK = 60.0
MIN_T1 = 30.0
BREAK_WINDOW = 8
ZONE_SESSIONS, BAND = 10, 10.0
LAST_ENTRY, FLAT_AT = time(22, 30), time(23, 15)


def _day(b: Bar) -> date:
    return b.start.astimezone(IST_TZ).date()


def _t(b: Bar) -> time:
    return b.start.astimezone(IST_TZ).time()


def _hm(b: Bar) -> str:
    return b.start.astimezone(IST_TZ).strftime("%H:%M")


def _hlc(bs: Sequence[Bar]) -> tuple[float, float, float]:
    return max(b.h for b in bs), min(b.l for b in bs), bs[-1].c


def _levels(tag: str, h: float, l: float, c: float) -> list[tuple[float, str]]:
    pp, bc = (h + l + c) / 3, (h + l) / 2
    tc = 2 * pp - bc
    r = h - l
    return [(max(tc, bc), tag + " TC"), (pp, tag + " PP"), (min(tc, bc), tag + " BC"),
            (c + 1.1 * r / 4, tag + " R3"), (c + 1.1 * r / 2, tag + " R4"), (c - 1.1 * r / 4, tag + " S3"), (c - 1.1 * r / 2, tag + " S4"),
            (h, tag + " H"), (l, tag + " L")]


def memory_zones(hist: Sequence[Bar]) -> list[dict[str, Any]]:
    """10-point bands with 3+ old swings / BOS / CHoCH and volume not in the bottom quarter (research/memory_zones.py)."""
    if len(hist) < 10:
        return []
    piv = pt.fractal_swings(hist)
    sev = pt.structure_events(hist, piv)
    lo, hi = min(b.l for b in hist), max(b.h for b in hist)
    nb = int((hi - lo) // BAND) + 1
    vol, marks = [0.0] * nb, [0] * nb
    for b in hist:
        a, z = int((b.l - lo) // BAND), int((b.h - lo) // BAND)
        for k in range(a, z + 1):
            vol[k] += b.v / (z - a + 1)
    for e in sev:
        marks[int((e["level"] - lo) // BAND)] += 1
    for p in piv:
        marks[int((p.price - lo) // BAND)] += 1
    q1 = sorted(vol)[len(vol) // 4]
    out: list[dict[str, Any]] = []
    for k in (k for k in range(nb) if marks[k] >= 3 and vol[k] > q1):
        if out and k - out[-1]["k"] <= 1:
            out[-1].update(hi=lo + (k + 1) * BAND, k=k, marks=out[-1]["marks"] + marks[k])
        else:
            out.append({"lo": lo + k * BAND, "hi": lo + (k + 1) * BAND, "k": k, "marks": marks[k]})
    return [{"lo": round(z["lo"], 1), "hi": round(z["hi"], 1), "marks": z["marks"]} for z in out]


def build_plan(before: Sequence[Bar], day: date) -> dict[str, Any] | None:
    """The two plans for `day` from the closed candles of the sessions before it (oldest first)."""
    days = sorted({_day(b) for b in before if _day(b) < day})
    if not days:
        return None
    prev = [b for b in before if _day(b) == days[-1]]
    wk = lambda d: tuple(d.isocalendar()[:2])  # noqa: E731
    pw = [d for d in days if wk(d) < wk(day)]
    week = [b for b in before if pw and wk(_day(b)) == wk(pw[-1])]
    lv = _levels("Day", *_hlc(prev)) + (_levels("Week", *_hlc(week)) if week else [])
    hist = [b for b in before if _day(b) in set(days[-ZONE_SESSIONS:])]
    zones = memory_zones(hist)
    c = prev[-1].c
    trig = sorted({round(p, 1): n for p, n in lv}.items())
    below = [x for x in trig if x[0] <= c - GAP]
    above = [x for x in trig if x[0] >= c + GAP]
    targets = sorted({p for p, _ in trig} | {z["lo"] for z in zones} | {z["hi"] for z in zones})
    return {"day": str(day), "from_day": str(days[-1]), "close": c,
            "short": {"level": below[-1][0], "name": below[-1][1]} if below else None,
            "long": {"level": above[0][0], "name": above[0][1]} if above else None,
            "levels": [{"price": p, "name": n} for p, n in trig], "zones": zones, "targets": targets}


def t3_from(entry: float, up: bool, targets: Sequence[float]) -> float:
    """T3 (owner 29 Nov): the next level after T2, shown for reading; the exit still books half at T1 and the rest at T2."""
    t1, t2 = targets_from(entry, up, targets)
    far = sorted(x for x in targets if (x - t2 if up else t2 - x) >= GAP)  # a level within GAP of T2 is the same place
    if not up:
        far = far[::-1]
    return far[0] if far else t2 + (MIN_T1 if up else -MIN_T1)


def targets_from(entry: float, up: bool, targets: Sequence[float]) -> tuple[float, float]:
    far = sorted(x for x in targets if (x - entry if up else entry - x) >= MIN_T1)
    if not up:
        far = far[::-1]
    t1 = far[0] if far else entry + (MIN_T1 if up else -MIN_T1)
    t2 = far[1] if len(far) > 1 else t1 + (MIN_T1 if up else -MIN_T1)
    return t1, t2


def _fvg(bars: Sequence[Bar], k: int, up: bool) -> bool:
    if k < 2:
        return False
    return bars[k].l > bars[k - 2].h if up else bars[k].h < bars[k - 2].l


def track(plan: dict[str, Any], before: Sequence[Bar], today: Sequence[Bar], forming: dict[str, Any] | None = None,
          ltp: float | None = None) -> dict[str, Any]:
    """Each plan's state after today's closed candles, plus what the candle in progress means. Pure."""
    bars = list(before) + list(today)
    n0 = len(before)
    piv = pt.fractal_swings(bars)
    sev = pt.structure_events(bars, piv)
    ev_at: dict[int, list] = {}
    for e in sev:
        ev_at.setdefault(e["i"], []).append(e)
    sides: dict[str, dict[str, Any]] = {}
    for side in ("short", "long"):
        lv = plan.get(side)
        sides[side] = {"side": side.upper(), "level": lv and lv["level"], "level_name": lv and lv["name"],
                       "state": "NO_PLAN" if not lv else "WAITING", "events": [], "broke": None}
    pos: dict[str, Any] | None = None
    for j in range(n0, len(bars)):
        b = bars[j]
        if pos:  # the open trade on this candle
            s, up = sides[pos["side"]], pos["side"] == "long"
            if (b.l <= pos["stop"]) if up else (b.h >= pos["stop"]):
                pos["legs"].append((pos["stop"], pos["size"])); pos["size"] = 0
                pos["exit"] = "breakeven stop" if pos["t1_hit"] else "stop"
            else:
                if not pos["t1_hit"] and ((b.h >= pos["t1"]) if up else (b.l <= pos["t1"])):
                    pos["legs"].append((pos["t1"], 0.5)); pos["size"] = 0.5; pos["t1_hit"] = True; pos["stop"] = pos["entry"]
                    s["state"] = "T1_HIT"
                    s["events"].append({"t": _hm(b), "text": f"T1 {pos['t1']:.0f} reached: half booked, stop to entry {pos['entry']:.0f}"})
                if pos["t1_hit"] and ((b.h >= pos["t2"]) if up else (b.l <= pos["t2"])):
                    pos["legs"].append((pos["t2"], pos["size"])); pos["size"] = 0; pos["exit"] = "T2"
                elif any(e["kind"] == "CHoCH" and e["dir"] == ("DOWN" if up else "UP") for e in ev_at.get(j, [])):
                    pos["legs"].append((b.c, pos["size"])); pos["size"] = 0; pos["exit"] = "CHoCH against"
                elif _t(b) >= FLAT_AT:
                    pos["legs"].append((b.c, pos["size"])); pos["size"] = 0; pos["exit"] = "23:15"
            if pos["size"] == 0:
                sg = 1 if up else -1
                pts = sum(sg * (px - pos["entry"]) * w for px, w in pos["legs"])
                s["state"], s["result_pts"], s["exit"] = "CLOSED", round(pts, 1), pos["exit"]
                s["events"].append({"t": _hm(b), "text": f"closed ({pos['exit']}): {pts:+.0f} points before costs"})
                pos = None
            continue
        if _t(b) > LAST_ENTRY:
            continue
        for side in ("short", "long"):
            s = sides[side]
            if s["state"] not in ("WAITING", "WATCHING") or pos:
                continue
            up, lvl = side == "long", s["level"]
            past = (b.c > lvl) if up else (b.c < lvl)
            br = s["broke"]
            if br is None:
                if not past:
                    continue
                br = s["broke"] = {"j": j - 1, "ext": b.l if up else b.h}
                s["state"] = "WATCHING"
            else:
                br["ext"] = min(br["ext"], b.l) if up else max(br["ext"], b.h)
                if j - br["j"] > BREAK_WINDOW:
                    s["broke"], s["state"] = None, "WAITING"
                    s["events"].append({"t": _hm(b), "text": "no confirmed close within 8 candles: watching for a fresh break"})
                    if past:
                        s["broke"], s["state"] = {"j": j, "ext": b.l if up else b.h}, "WATCHING"
                    continue
                if not past:
                    s["broke"], s["state"] = None, "WAITING"
                    s["events"].append({"t": _hm(b), "text": f"closed back {'below' if up else 'above'} {lvl:.0f}: break failed"})
                    continue
            body = (b.c > b.o) if up else (b.c < b.o)
            gap = _fvg(bars, j, up) or _fvg(bars, j - 1, up)
            if not (body and gap):
                why = "no fair value gap" if body else ("red body" if up else "green body")
                s["events"].append({"t": _hm(b), "text": f"closed {'above' if up else 'below'} {lvl:.0f} at {b.c:.0f} but {why}: not an entry"})
                continue
            stop = (min(br["ext"], b.l) - STOP_BUF) if up else (max(br["ext"], b.h) + STOP_BUF)
            if abs(b.c - stop) > MAX_RISK:
                s["state"] = "SKIPPED"
                s["events"].append({"t": _hm(b), "text": f"confirmed at {b.c:.0f} but the stop {stop:.0f} is {abs(b.c - stop):.0f} points away (> 60): no trade"})
                continue
            t1, t2 = targets_from(b.c, up, plan["targets"])
            pos = {"side": side, "entry": b.c, "stop": stop, "t1": t1, "t2": t2, "t1_hit": False, "size": 1.0, "legs": [], "exit": None}
            s.update(state="IN_TRADE", entry=b.c, entry_t=_hm(b), stop0=round(stop, 1), t1=round(t1, 1), t2=round(t2, 1),
                     t3=round(t3_from(b.c, up, plan["targets"]), 1))
            s["events"].append({"t": _hm(b), "text": f"CONFIRMED: {'BUY' if up else 'SELL'} at {b.c:.0f}, stop {stop:.0f}, T1 {t1:.0f}, T2 {t2:.0f}"})
    if pos:
        sides[pos["side"]]["stop_now"] = round(pos["stop"], 1)
    px = ltp if ltp is not None else (forming or {}).get("c", bars[-1].c if bars else None)
    last_entry_passed = bool(today) and _t(today[-1]) >= LAST_ENTRY
    for side, s in sides.items():
        s.pop("broke", None)
        s["todo"] = _todo(s, side == "long", bars, forming, px, pos, last_entry_passed)
        s["distance"] = None if s["level"] is None or px is None else round(px - s["level"], 1)
    reasons = reasons_for(plan, bars, px)
    for side in ("short", "long"):
        sides[side]["why"] = reasons[side]
        lv = plan.get(side)
        if lv:
            t1, t2 = targets_from(lv["level"], side == "long", plan["targets"])
            sides[side]["t1_plan"], sides[side]["t2_plan"] = round(t1, 1), round(t2, 1)
            sides[side]["t3_plan"] = round(t3_from(lv["level"], side == "long", plan["targets"]), 1)
    return {"plan": plan, "price": px, "market": market_now(plan, bars, px), "forming": forming_now(plan, sides, bars, today, px), "short": sides["short"], "long": sides["long"],
            "open_side": pos["side"].upper() if pos else None}


def _hour_bars(bars: Sequence[Bar]) -> list[Bar]:
    """1-hour candles from 15-minute ones (MCX hours start on the hour)."""
    out: list[Bar] = []
    for b in bars:
        st = b.start.replace(minute=0, second=0, microsecond=0)
        if out and out[-1].start == st:
            o = out[-1]
            out[-1] = Bar(o.start, o.o, max(o.h, b.h), min(o.l, b.l), b.c, 60, (o.v or 0) + (b.v or 0))
        else:
            out.append(Bar(st, b.o, b.h, b.l, b.c, 60, b.v or 0))
    if bars and out and bars[-1].start.minute != 45 and bars[-1].start.astimezone(IST_TZ).time() < time(23, 0):
        out.pop()  # the last hour is not finished yet: only complete hours count
    return out


def reasons_for(plan: dict[str, Any], bars: Sequence[Bar], px: float | None) -> dict[str, list[str]]:
    """Plain reasons for each side: what sits at the level, structure on 15m and 1h, where price is."""
    ev15 = pt.structure_events(bars, pt.fractal_swings(bars))
    h1 = _hour_bars(bars)
    ev60 = pt.structure_events(h1, pt.fractal_swings(h1))
    last15, last60 = (ev15[-1] if ev15 else None), (ev60[-1] if ev60 else None)
    out: dict[str, list[str]] = {}
    for side in ("short", "long"):
        lv, up = plan.get(side), side == "long"
        if not lv:
            out[side] = []
            continue
        x = lv["level"]
        near = [l["name"] for l in plan["levels"] if abs(l["price"] - x) <= 15 and l["name"] != lv["name"]]
        zone = [z for z in plan["zones"] if z["lo"] - 10 <= x <= z["hi"] + 10]
        r = [f"{lv['name']} {x:.0f}" + (f", with {', '.join(near)}" if near else "")
             + (f"; memory zone {zone[0]['lo']:.0f}-{zone[0]['hi']:.0f} ({zone[0]['marks']} marks)" if zone else "")]
        for tf, e in (("15m", last15), ("1h", last60)):
            if e:
                agree = (e["dir"] == "UP") == up
                r.append(f"{tf} structure: last {e['kind']} {e['dir'].lower()} at {e['level']:.0f} ({'with' if agree else 'against'} this side)")
        if px is not None:
            r.append(f"price {px:.0f} is {abs(px - x):.0f} points {'below' if px < x else 'above'} the trigger")
        out[side] = r
    return out


def forming_now(plan: dict[str, Any], sides: dict[str, dict[str, Any]], bars: Sequence[Bar], today: Sequence[Bar],
                px: float | None) -> dict[str, Any]:
    """For reading the market (not trade signals): latest structure, patterns forming on 15m and 1h, today's new levels,
    and a new plan for a side the old plan no longer covers (untested; the owner decides)."""
    out: dict[str, Any] = {"structure": [], "patterns": [], "levels": [], "new_plan": {}}
    if not bars or px is None:
        return out
    h1 = _hour_bars(bars)
    cand: dict[str, list[tuple[float, str]]] = {"long": [], "short": []}
    for tf, bs in (("15m", list(bars)), ("1h", h1)):
        piv = pt.fractal_swings(bs)
        ev = pt.structure_events(bs, piv)
        if ev:
            e = ev[-1]
            out["structure"].append(f"{tf}: last {e['kind']} {e['dir'].lower()} at {e['level']:.0f} ({datetime.fromisoformat(e['t']).strftime('%d %b %H:%M')})")
        atrs = pt.atr_series(bs)
        found = pt.detect_patterns(bs, atrs, len(bs) - 1, [p for p in piv if p.i + pt.K <= len(bs) - 1])
        act, _ = pt.active_patterns(found, len(bs) - 1)
        recent = bs[-1].start - timedelta(hours=2)
        for p in act[:3]:
            if p["status"] == "BREAKOUT_CONFIRMED" and not (p.get("breakout_t") and datetime.fromisoformat(p["breakout_t"]) >= recent):
                continue  # an old breakout is history, not something forming
            if p["status"] not in ("FORMING", "BREAKOUT_CONFIRMED"):
                continue
            nk = p["neckline_or_boundary"]
            out["patterns"].append(f"{tf} {p['pattern_name']} ({p['bias'].lower()}, {p['status'].replace('_', ' ').lower()})"
                                   + (f", neckline {nk:.0f}" if nk is not None else "")
                                   + (f", target {p['measured_target_1']:.0f}" if p.get("measured_target_1") else ""))
            if p["status"] == "FORMING" and nk is not None and p["_up"] is not None:
                cand["long" if p["_up"] else "short"].append((nk, f"{tf} {p['pattern_name']} neckline"))
        if tf == "15m":
            hs = [q for q in piv if q.kind == "H" and q.i + pt.K < len(bs)]
            ls = [q for q in piv if q.kind == "L" and q.i + pt.K < len(bs)]
            if hs:
                cand["long"].append((hs[-1].price, "last 15m swing high"))
            if ls:
                cand["short"].append((ls[-1].price, "last 15m swing low"))
    if today:
        hi, lo = max(b.h for b in today), min(b.l for b in today)
        out["levels"] = [f"today high {hi:.0f}, low {lo:.0f}"]
        cand["long"].append((hi, "today's high"))
        cand["short"].append((lo, "today's low"))
    for lvl in plan["levels"]:
        cand["long"].append((lvl["price"], lvl["name"]))
        cand["short"].append((lvl["price"], lvl["name"]))
    for side, s in sides.items():
        up, trg = side == "long", s.get("level")
        used = s["state"] in ("CLOSED", "SKIPPED", "NO_PLAN")
        passed = trg is not None and s["state"] == "WAITING" and ((px > trg + GAP) if up else (px < trg - GAP))
        if not (used or passed):
            continue
        c = [x for x in cand[side] if (x[0] >= px + GAP if up else x[0] <= px - GAP)]
        if not c:
            continue
        lv, name = min(c) if up else max(c)
        t1, t2 = targets_from(lv, up, plan["targets"])
        out["new_plan"][side] = {"level": round(lv, 1), "name": name, "t1": round(t1, 1), "t2": round(t2, 1),
                                 "why": "the morning plan is used up" if used else f"price already went past {trg:.0f}"}
    return out


def market_now(plan: dict[str, Any], bars: Sequence[Bar], px: float | None) -> str:
    """One line on who is in control: 15m and 1h structure and where price sits against the day CPR."""
    if not bars or px is None:
        return ""
    e15 = pt.structure_events(bars, pt.fractal_swings(bars))
    h1 = _hour_bars(bars)
    e60 = pt.structure_events(h1, pt.fractal_swings(h1))
    d15 = e15[-1]["dir"] if e15 else None
    d60 = e60[-1]["dir"] if e60 else None
    lv = {l["name"]: l["price"] for l in plan["levels"]}
    tc, bc = lv.get("Day TC"), lv.get("Day BC")
    where = "" if tc is None else ("above the day CPR" if px > tc else "below the day CPR" if px < bc else "inside the day CPR")
    word = lambda d: "up" if d == "UP" else "down" if d == "DOWN" else "unclear"  # noqa: E731
    if d15 == d60 == "DOWN" and px < (bc or px + 1):
        who = "sellers in control"
    elif d15 == d60 == "UP" and px > (tc or px - 1):
        who = "buyers in control"
    elif d15 != d60:
        who = "mixed: 15m and 1h disagree, expect chop"
    else:
        who = "no clear control"
    return f"15m {word(d15)}, 1h {word(d60)}, price {px:.0f} {where}: {who}"


def _todo(s: dict[str, Any], up: bool, bars: Sequence[Bar], forming: dict[str, Any] | None, px: float | None,
          pos: dict[str, Any] | None, late: bool) -> str:
    lvl, word = s["level"], "above" if up else "below"
    st = s["state"]
    if st == "NO_PLAN":
        return "No level on this side."
    if st == "IN_TRADE":
        return (f"In {'LONG' if up else 'SHORT'} from {s['entry']:.0f}. Stop {s['stop0']:.0f}. At T1 {s['t1']:.0f} book half and move "
                f"the stop to {s['entry']:.0f}; the rest to T2 {s['t2']:.0f}. Exit on a 15m CHoCH against or at 23:15.")
    if st == "T1_HIT":
        return f"Half booked. Stop now {s['entry']:.0f} (entry). Rest to T2 {s['t2']:.0f}; exit on a 15m CHoCH against or at 23:15."
    if st == "CLOSED":
        return f"Done for today: {s['result_pts']:+.0f} points ({s['exit']})."
    if st == "SKIPPED":
        return "Confirmed but the stop was too far: no trade on this side today."
    if late:
        return "No new entries after 22:30."
    if pos is not None:
        return "The other plan's trade is open: no entry on this side until it closes."
    if forming and px is not None and ((forming["c"] > lvl) if up else (forming["c"] < lvl)):
        k = len(bars) - 1  # the forming candle would be k + 1; its gap is against candle k - 1
        need = ""
        if k >= 1 and not _fvg(bars, k, up):
            g = bars[k - 1].h if up else bars[k - 1].l
            need = f" and its {'low' if up else 'high'} must stay {'above' if up else 'below'} {g:.0f} (fair value gap)"
        end = (datetime.fromisoformat(forming["t"]) + timedelta(minutes=15)).astimezone(IST_TZ).strftime("%H:%M")
        return (f"The 15m candle is {word} {lvl:.0f} now. Wait for its close at {end}: it must close {word} {lvl:.0f} "
                f"{'green' if up else 'red'}{need}. Then {'BUY' if up else 'SELL'} at the close.")
    if st == "WATCHING":
        return f"Closed {word} {lvl:.0f} without confirmation. Still valid: the next 15m close {word} {lvl:.0f} with a {'green' if up else 'red'} body and a gap is the entry."
    return f"Wait. {'BUY' if up else 'SELL'} only when a 15m candle closes {word} {lvl:.0f} with a {'green' if up else 'red'} body and leaves a fair value gap."
