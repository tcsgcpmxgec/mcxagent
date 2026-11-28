"""Memory zones (owner 28 Nov): price areas where the market already fought (several BOS / CHoCH, swing highs / lows,
high volume) reverse unless a trend is built through them. Research backtest only; nothing live uses it.

Zones, from the previous LOOKBACK sessions of 15-minute candles: 10-point bands with >= 3 structure breaks + swing
points and volume above the bottom quarter of bands; neighbouring bands join into one zone.
When a candle reaches a zone from below (above):
  breakout  if >= 2 BOS in that direction in the last 12 candles and two closes in a row beyond the zone's far edge:
            enter at the second close; stop 10 points back inside past the zone's near edge.
  reversal  otherwise, for up to WATCH candles while price has not broken through: a CHoCH / BOS away from the zone
            that closes back outside it on the side it came from, with the merged-move candle and volume checks
            (rulebooks.patterns.confirm_entry). ENTRY = "choch": at that close; "retest": on the first candle within 8
            that comes back to the zone and closes away from it again.
            Stop 10 points beyond the zone and the extreme reached in it.
Targets: the next zones (T1 >= 30 points, T2 the next). Half at T1; the rest at T2, the stop, a CHoCH against, or 23:15.
One trade at a time, entries 09:15-22:30, points per lot after COST_PTS.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, time
from typing import Any, Sequence

from cmv.bars import Bar
from research.patterns_eval import full_days, load_dec, load_nov, resample_v
from rulebooks import patterns as pt
from rulebooks.signals import atr_series

COST_PTS, BAND, LOOKBACK, WATCH, BUF = 8.0, 10.0, 10, 24, 10.0
FIRST_ENTRY, LAST_ENTRY, FLAT_AT = time(9, 15), time(22, 30), time(23, 15)
ENTRY = "retest"
EXIT = "targets"
# EXIT "adaptive" (owner 28 Nov): at entry, CHOP14 > 61.8 on the candles = chop -> all out at the far edge of the
# fixed-range volume profile of the last 24 candles (VAH for a long, VAL for a short; the next zone if that is < 10
# points away), stop unchanged; otherwise trend -> the "levels" stop below.
# EXIT "levels" (owner 28 Nov): no targets; the stop sits 1 point past the nearest zone behind the close (below a long,
# above a short) and moves each time a candle closes past the next zone; out at that stop or 23:15.   # targets: half at T1, rest at T2 / stop / CHoCH / 23:15; structure: no targets, the stop trails each new
                   # lower high (short) / higher low (long), out on the stop, a CHoCH against, or 23:15; hybrid: half at T1, the rest trails


def zones_from(hist: Sequence[Bar]) -> list[dict[str, Any]]:
    piv = pt.fractal_swings(hist)
    sev = pt.structure_events(hist, piv)
    lo, hi = min(b.l for b in hist), max(b.h for b in hist)
    nb = int((hi - lo) // BAND) + 1
    vol, marks = [0.0] * nb, [0] * nb
    for b in hist:
        r = b.h - b.l
        a, z = int((b.l - lo) // BAND), int((b.h - lo) // BAND)
        for k in range(a, z + 1):
            vol[k] += b.v / (z - a + 1) if r > 0 else b.v
    for e in sev:
        marks[int((e["level"] - lo) // BAND)] += 1
    for p in piv:
        marks[int((p.price - lo) // BAND)] += 1
    q1 = sorted(vol)[len(vol) // 4]   # volume not in the bottom quarter of bands (an old fight away from where most trading was still counts)
    keep = [k for k in range(nb) if marks[k] >= 3 and vol[k] > q1]
    out: list[dict[str, Any]] = []
    for k in keep:
        if out and k - out[-1]["k"] <= 1:
            out[-1].update(hi=lo + (k + 1) * BAND, k=k, marks=out[-1]["marks"] + marks[k])
        else:
            out.append({"lo": lo + k * BAND, "hi": lo + (k + 1) * BAND, "k": k, "marks": marks[k]})
    for z in out:
        z["mid"] = (z["lo"] + z["hi"]) / 2
    return out


def run_day(hist: Sequence[Bar], day_bars: Sequence[Bar], zones: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bars = list(hist) + list(day_bars)
    off = len(hist)
    sw = pt.fractal_swings(bars)
    sev = pt.structure_events(bars, sw)
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    watch: list[dict[str, Any]] = []
    for n, b in enumerate(day_bars):
        j = off + n
        tm = b.start.astimezone(pt.IST_TZ).time()
        evs = [e for e in sev if e["i"] == j]
        if pos:
            up, sg = pos["up"], (1 if pos["up"] else -1)
            done = None
            if (b.l <= pos["stop"]) if up else (b.h >= pos["stop"]):
                done = (pos["stop"], "stop" if not pos.get("trailed") else "trailing stop")
            else:
                if EXIT not in ("structure", "levels", "adaptive") and not pos["t1_hit"] and ((b.h >= pos["t1"]) if up else (b.l <= pos["t1"])):
                    pos["t1_hit"] = True
                if EXIT == "targets" and ((b.h >= pos["t2"]) if up else (b.l <= pos["t2"])):
                    done = (pos["t2"], "T2")
                elif EXIT == "adaptive" and pos.get("mode") == "chop" and ((b.h >= pos["chop_target"]) if up else (b.l <= pos["chop_target"])):
                    done = (pos["chop_target"], "range edge (chop)")
                elif EXIT not in ("levels", "adaptive") and any(e["kind"] == "CHoCH" and e["dir"] == ("DOWN" if up else "UP") for e in evs):
                    done = (b.c, "CHoCH against")
                elif tm >= FLAT_AT or n == len(day_bars) - 1:
                    done = (b.c, "day end")
            if not done and (EXIT == "levels" or (EXIT == "adaptive" and pos.get("mode") == "trend")):  # the stop follows the zone just behind the close
                behind = [x for x in zones if ((x["hi"] < b.c) if up else (x["lo"] > b.c))]
                if behind:
                    zb = max(behind, key=lambda x: x["hi"]) if up else min(behind, key=lambda x: x["lo"])
                    ns = zb["lo"] - 1 if up else zb["hi"] + 1
                    if (ns > pos["stop"]) if up else (ns < pos["stop"]):
                        pos["stop"], pos["trailed"] = round(ns, 1), True
            if not done and EXIT in ("structure", "hybrid"):  # structure: trail the stop to each new swing confirmed on this candle
                for p in sw:
                    if p.i + pt.K == j and p.i > pos["_j"] and p.kind == ("L" if up else "H"):
                        ns = p.price - 1 if up else p.price + 1
                        if (ns > pos["stop"]) if up else (ns < pos["stop"]):
                            pos["stop"], pos["trailed"] = round(ns, 1), True
            if done:
                rest = (done[0] - pos["fill"]) * sg
                pts = 0.5 * (pos["t1"] - pos["fill"]) * sg + 0.5 * rest if pos["t1_hit"] else rest
                trades.append({**{k: v for k, v in pos.items() if k not in ("up", "_j")}, "out_t": b.start.isoformat(), "out_px": round(done[0], 1),
                               "exit": done[1], "pts": round(pts, 1)})
                pos = None
        prev = bars[j - 1]
        for z in zones:  # a new arrival at a zone
            if any(w["z"] is z for w in watch):
                continue
            if prev.c < z["lo"] and b.h >= z["lo"]:
                watch.append({"z": z, "n": n, "from": "below", "ext": b.h, "beyond": 0, "phase": "watch"})
            elif prev.c > z["hi"] and b.l <= z["hi"]:
                watch.append({"z": z, "n": n, "from": "above", "ext": b.l, "beyond": 0, "phase": "watch"})
        for w in list(watch):
            z, below = w["z"], w["from"] == "below"
            w["ext"] = max(w["ext"], b.h) if below else min(w["ext"], b.l)
            w["beyond"] = w["beyond"] + 1 if ((b.c > z["hi"]) if below else (b.c < z["lo"])) else 0
            if n - w["n"] > WATCH:
                watch.remove(w)
                continue
            if pos or not (FIRST_ENTRY <= tm <= LAST_ENTRY):
                continue
            built = sum(1 for e in sev if j - 12 <= e["i"] <= j and e["kind"] == "BOS" and e["dir"] == ("UP" if below else "DOWN")) >= 2
            if w["beyond"] >= 2:  # through the zone
                watch.remove(w)
                if built:
                    up = below
                    stop = (z["lo"] - BUF) if up else (z["hi"] + BUF)
                    pos = _open(b, up, stop, zones, "breakout", z)
                    if pos:
                        pos["_j"] = j
                        if EXIT == "adaptive":
                            _mode(bars, j, pos, zones)
                continue
            if w["phase"] == "watch":
                away = any(e["dir"] == ("DOWN" if below else "UP") for e in evs) and ((b.c < z["lo"]) if below else (b.c > z["hi"]))
                if not away:
                    continue
                ce = pt.confirm_entry(bars, j, not below, z["lo"] if below else z["hi"], sev, None, [p for p in sw if p.i + pt.K <= j])
                if not ce["ok"]:
                    continue
                if ENTRY == "choch":
                    up = not below
                    pos = _open(b, up, (w["ext"] + BUF) if below else (w["ext"] - BUF), zones, "reversal", z)
                    if pos:
                        pos["_j"] = j
                        if EXIT == "adaptive":
                            _mode(bars, j, pos, zones)
                    watch.remove(w)
                else:
                    w.update(phase="retest", rn=n)
                continue
            if w["phase"] == "retest":
                if n - w["rn"] > 8:
                    watch.remove(w)
                    continue
                back = (b.h >= z["lo"] and b.c < z["lo"] and b.c < b.o) if below else (b.l <= z["hi"] and b.c > z["hi"] and b.c > b.o)
                if back:
                    up = not below
                    pos = _open(b, up, (max(w["ext"], z["hi"]) + BUF) if below else (min(w["ext"], z["lo"]) - BUF), zones, "reversal", z)
                    if pos:
                        pos["_j"] = j
                        if EXIT == "adaptive":
                            _mode(bars, j, pos, zones)
                    watch.remove(w)
    return trades


def chop14(bars: Sequence[Bar], j: int, n: int = 14) -> float | None:
    """Choppiness index: 100 x log10(sum of true ranges / (highest high - lowest low)) / log10(n). > 61.8 = chop."""
    import math
    if j < n:
        return None
    seg = bars[j - n + 1:j + 1]
    tr = sum(max(b.h - b.l, abs(b.h - bars[j - n + k].c), abs(b.l - bars[j - n + k].c)) for k, b in enumerate(seg))
    rng = max(b.h for b in seg) - min(b.l for b in seg)
    return 100 * math.log10(tr / rng) / math.log10(n) if rng > 0 else None


def _mode(bars: Sequence[Bar], j: int, pos: dict[str, Any], zones: list[dict[str, Any]]) -> None:
    """Adaptive exit: decide chop or trend once, at the entry candle."""
    ch = chop14(bars, j)
    pos["chop"] = None if ch is None else round(ch, 1)
    if ch is None or ch <= 61.8:
        pos["mode"] = "trend"
        return
    prof = pt.volume_profile(bars[max(0, j - 23):j + 1])
    up, c = pos["up"], pos["fill"]
    tgt = None
    if prof:
        edge = prof["vah"] if up else prof["val"]
        if (edge - c) * (1 if up else -1) >= 10:
            tgt = edge
    if tgt is None:
        ahead = [x["mid"] for x in zones if ((x["lo"] > c) if up else (x["hi"] < c))]
        tgt = (min(ahead) if up else max(ahead)) if ahead else c + (30 if up else -30)
    pos["mode"], pos["chop_target"] = "chop", round(tgt, 1)


def _open(b: Bar, up: bool, stop: float, zones: list[dict[str, Any]], setup: str, z: dict[str, Any]) -> dict[str, Any] | None:
    if (stop >= b.c) if up else (stop <= b.c):
        return None
    ahead = [x["mid"] for x in zones if ((x["lo"] > b.c) if up else (x["hi"] < b.c))]
    t1, t2, _ = pt.t1_t2(b.c, up, ahead)
    return {"up": up, "side": "LONG" if up else "SHORT", "setup": setup, "zone": f"{z['lo']:.0f}-{z['hi']:.0f}", "zone_marks": z["marks"],
            "in_t": b.start.isoformat(), "fill": b.c, "stop": round(stop, 1), "t1": round(t1, 1), "t2": round(t2, 1), "t1_hit": False}


def run_rows(rows: list[dict[str, Any]], days: Sequence[date], tf: int = 15) -> list[dict[str, Any]]:
    bars = resample_v(rows, tf)
    by = defaultdict(list)
    for b in bars:
        by[pt._day(b)].append(b)
    order = sorted(by)
    out: list[dict[str, Any]] = []
    for d in days:
        if d not in by:
            continue
        k = order.index(d)
        hist = [b for x in order[max(0, k - LOOKBACK):k] for b in by[x]]
        if len(hist) < 100:
            continue
        zones = zones_from(hist)
        for t in run_day(hist, by[d], zones):
            out.append(dict(t, day=str(d)))
    return out


def summary(tr: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not tr:
        return {"n": 0}
    p = [t["pts"] - COST_PTS for t in tr]
    return {"n": len(p), "win": round(sum(1 for x in p if x > 0) / len(p) * 100), "gross": round(sum(t["pts"] for t in tr)), "net": round(sum(p)),
            "stops": round(sum(1 for t in tr if t["exit"] == "stop") / len(tr) * 100)}


def main(argv=None) -> int:  # pragma: no cover
    global ENTRY, EXIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--exit", default="targets")
    ap.add_argument("--nov", default="")
    ap.add_argument("--dec", default="")
    ap.add_argument("--start", default="2026-07-25")
    ap.add_argument("--end", default="2026-11-27")
    ap.add_argument("--entry", default="retest")
    ap.add_argument("--out", default="memory_zones.json")
    a = ap.parse_args(argv)
    ENTRY, EXIT = a.entry, a.exit
    s, e = date.fromisoformat(a.start), date.fromisoformat(a.end)
    tr: list[dict[str, Any]] = []
    if a.nov:
        rows = load_nov(a.nov, date(2026, 6, 1), date(2026, 11, 19))
        tr += run_rows(rows, [d for d in sorted(full_days(rows, 150)) if s <= d <= min(e, date(2026, 11, 19))])
    if a.dec:
        rows = load_dec(a.dec)
        tr += run_rows(rows, [d for d in sorted(full_days(rows, 80)) if max(s, date(2026, 11, 20)) <= d <= e] if a.nov else
                       [d for d in sorted(full_days(rows, 80)) if s <= d <= e])
    S = lambda f: summary([t for t in tr if f(t)])  # noqa: E731
    rep = {"all": summary(tr), "long": S(lambda t: t["side"] == "LONG"), "short": S(lambda t: t["side"] == "SHORT"),
           "reversal": S(lambda t: t["setup"] == "reversal"), "breakout": S(lambda t: t["setup"] == "breakout"),
           "by_month": {m: S(lambda t, m=m: t["day"][:7] == m) for m in sorted({t["day"][:7] for t in tr})}}
    json.dump({"summary": rep, "trades": tr}, open(a.out, "w"), indent=1)
    print(json.dumps(rep, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
