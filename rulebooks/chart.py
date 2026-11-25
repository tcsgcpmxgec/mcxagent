"""Day chart data for the dashboard's 'Rule books chart' (owner, 18 Nov 2026): the same reading as the 17 Nov chart
page, built from the closed 15m candles the rule books already fetch. Pure function; no Kite calls.

Per candle: OHLC, ATR, MA20/MA40, range, upper/lower wick (points, % of range), body, and what it said
  (new day high/low, wick rejection >= 30%, big body >= 0.8 ATR, close beyond the 2-hour high/low).
Levels:  prior day high/low/close, today's running high/low (per candle), the rolling immediate range per candle,\n         today's high/low, session ranges India 09:00-13:30, Europe 13:30-18:30,
         US 18:30-23:30 (each with its time span), the immediate range (last 8 closed candles = 2 hours).
Swings:  2-candle fractals labelled HH / LH (highs) and HL / LL (lows) against the previous swing of the same kind.
Signals: the rule books' own entry signals (rejection, session breakout) replayed candle by candle, and the
         session breakout's extended targets T1..T3 from the India range.
"""

from __future__ import annotations

from datetime import date, time
from typing import Any, Sequence

from cmv.bars import Bar
from core.freshness import IST_TZ
from rulebooks import signals as sg

SESSIONS = (("India", time(9, 0), time(13, 30)), ("Europe", time(13, 30), time(18, 30)), ("US", time(18, 30), time(23, 59)))


def _d(b: Bar) -> date:
    return b.start.astimezone(IST_TZ).date()


def _ma(vals: Sequence[float], i: int, n: int) -> float | None:
    return round(sum(vals[i - n + 1:i + 1]) / n, 1) if i + 1 >= n else None


def _trend(c: float, m20: float | None, m40: float | None) -> str:
    """15m close vs MA20 vs MA40, as on the chart page: UP / DOWN / none."""
    if m20 is None or m40 is None:
        return "none"
    return "UP" if c > m20 > m40 else ("DOWN" if c < m20 < m40 else "none")


def swings(day: Sequence[Bar], k: int = 2) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    last_h = last_l = None
    for i in range(k, len(day) - k):
        b = day[i]
        win = day[i - k:i + k + 1]
        if b.h == max(x.h for x in win) and all(x.h < b.h for j, x in enumerate(win) if j != k):
            lab = "H" if last_h is None else ("HH" if b.h > last_h else "LH")
            out.append({"t": b.start.isoformat(), "kind": "high", "label": lab, "price": b.h})
            last_h = b.h
        if b.l == min(x.l for x in win) and all(x.l > b.l for j, x in enumerate(win) if j != k):
            lab = "L" if last_l is None else ("HL" if b.l > last_l else "LL")
            out.append({"t": b.start.isoformat(), "kind": "low", "label": lab, "price": b.l})
            last_l = b.l
    return out


def plain_rows(bars: Sequence[Bar], day: date, earlier: bool = False) -> list[dict[str, Any]]:
    """The day's candles (or, with earlier, every candle before it) of any interval with the same per-candle numbers as day_chart, without levels or signals."""
    atrs, closes, out = sg.atr_series(bars), [b.c for b in bars], []
    for i, b in enumerate(bars):
        if (_d(b) >= day) if earlier else (_d(b) != day):
            continue
        rng, up_w, lo_w = b.h - b.l, b.h - max(b.o, b.c), min(b.o, b.c) - b.l
        m20, m40, m60 = (_ma(closes, i, n) for n in (20, 40, 60))
        out.append({"t": b.start.astimezone(IST_TZ).isoformat(), "o": b.o, "h": b.h, "l": b.l, "c": b.c, "v": b.v,
                    "atr": round(atrs[i], 1), "ma20": m20, "ma40": m40, "ma60": m60, "range": round(rng, 1),
                    "body": round(b.c - b.o, 1), "up_wick": round(up_w, 1), "lo_wick": round(lo_w, 1),
                    "up_pct": round(up_w / rng * 100) if rng else 0, "lo_pct": round(lo_w / rng * 100) if rng else 0,
                    "tags": [], "trend": _trend(b.c, m20, m40)})
    return out


def day_chart(bars: Sequence[Bar], day: date) -> dict[str, Any]:
    """bars: continuous closed 15m candles (several sessions, oldest first)."""
    atrs_all = sg.atr_series(bars)
    closes = [b.c for b in bars]
    idx = [i for i, b in enumerate(bars) if _d(b) == day]
    days = sorted({_d(b) for b in bars})
    if not idx:
        return {"day": day.isoformat(), "days": [d.isoformat() for d in days], "bars": []}
    prev_days = [d for d in days if d < day]
    prev = None
    if prev_days:
        pb = [b for b in bars if _d(b) == prev_days[-1]]
        prev = {"day": prev_days[-1].isoformat(), "h": max(b.h for b in pb), "l": min(b.l for b in pb), "c": pb[-1].c}
    day_bars = [bars[i] for i in idx]
    atrs = [atrs_all[i] for i in idx]
    rows: list[dict[str, Any]] = []
    dhi = dlo = None
    signals_out: list[dict[str, Any]] = []
    for k, i in enumerate(idx):
        b, a = bars[i], atrs_all[i]
        rng = b.h - b.l
        up_w, lo_w = b.h - max(b.o, b.c), min(b.o, b.c) - b.l
        newhi = dhi is not None and b.h > dhi
        newlo = dlo is not None and b.l < dlo
        dhi = b.h if dhi is None else max(dhi, b.h)
        dlo = b.l if dlo is None else min(dlo, b.l)
        prev8 = day_bars[max(0, k - 8):k]
        win8 = day_bars[max(0, k - 7):k + 1]
        tags = []
        if newhi:
            tags.append("new day high")
        if newlo:
            tags.append("new day low")
        # wick tags on any candle, as on the chart page: wick >= 30% of the range and >= 8 pts
        if rng > 0 and up_w >= 0.3 * rng and up_w >= 8:
            tags.append(f"upper-wick rejection {up_w / rng:.0%}" + (" at the day high" if newhi else ""))
        if rng > 0 and lo_w >= 0.3 * rng and lo_w >= 8:
            tags.append(f"lower-wick rejection {lo_w / rng:.0%}" + (" at the day low" if newlo else ""))
        if abs(b.c - b.o) >= 0.8 * a:
            tags.append(f"big {'green' if b.c > b.o else 'red'} body {b.c - b.o:+.0f}")
        # closes through the levels: session ranges once they are set, prior-day high / low / close
        pc = day_bars[k - 1].c if k else (prev["c"] if prev else b.o)
        tm = b.start.astimezone(IST_TZ).time()
        for name, t0, t1 in SESSIONS[:2]:
            if tm >= t1:
                sb = [x for x in day_bars if t0 <= x.start.astimezone(IST_TZ).time() < t1]
                if sb:
                    rh, rl = max(x.h for x in sb), min(x.l for x in sb)
                    if b.c > rh >= pc:
                        tags.append(f"close above {name} range high {rh:.0f}")
                    if b.c < rl <= pc:
                        tags.append(f"close below {name} range low {rl:.0f}")
        if prev:
            for lab, lv in (("prior high", prev["h"]), ("prior close", prev["c"]), ("prior low", prev["l"])):
                if b.c > lv >= pc:
                    tags.append(f"close above {lab} {lv:.0f}")
                if b.c < lv <= pc:
                    tags.append(f"close below {lab} {lv:.0f}")
        if prev8 and b.c > max(x.h for x in prev8):
            tags.append("close above 2h high")
        if prev8 and b.c < min(x.l for x in prev8):
            tags.append("close below 2h low")
        prefix, patr = day_bars[:k + 1], atrs[:k + 1]
        for s in sg.rejection_signals(prefix, patr)[:1]:
            if any(x["rule"] == "REJ" and x["side"] == s.side for x in signals_out):
                continue
            signals_out.append({"t": b.start.isoformat(), "fill_t": b.end.isoformat(), "rule": "REJ", "side": s.side,
                                "price": b.c, "stop": s.stop, "why": s.why})
        for s in sg.structure_signals(prefix, patr):
            if not any(x["rule"] == "STR" and x.get("key") == f"{s.key:%H%M}" for x in signals_out):
                signals_out.append({"t": b.start.isoformat(), "fill_t": b.end.isoformat(), "rule": "STR", "side": s.side,
                                    "price": b.c, "stop": round(s.stop, 1), "key": f"{s.key:%H%M}", "why": s.why})
        for s in sg.session_signals(prefix):
            if not any(x["rule"] == "SES" and x["side"] == s.side for x in signals_out):
                tg = [round(s.level + (1 if s.side == "LONG" else -1) * n * s.range_h, 1) for n in (1, 2, 3)]
                signals_out.append({"t": b.start.isoformat(), "fill_t": b.end.isoformat(), "rule": "SES", "side": s.side,
                                    "price": b.c, "stop": s.stop, "targets": tg, "why": s.why})
        rows.append({"t": b.start.isoformat(), "o": b.o, "h": b.h, "l": b.l, "c": b.c, "v": b.v, "atr": round(a, 1),
                     "ma20": _ma(closes, i, 20), "ma40": _ma(closes, i, 40), "ma60": _ma(closes, i, 60), "range": round(rng, 1),
                     "body": round(b.c - b.o, 1), "up_wick": round(up_w, 1), "lo_wick": round(lo_w, 1),
                     "up_pct": round(up_w / rng * 100) if rng else 0, "lo_pct": round(lo_w / rng * 100) if rng else 0,
                     "tags": tags, "imm_h": max(x.h for x in win8), "imm_l": min(x.l for x in win8),
                     "day_h": dhi, "day_l": dlo, "trend": _trend(b.c, _ma(closes, i, 20), _ma(closes, i, 40))})
    ranges = []
    for name, t0, t1 in SESSIONS:
        sb = [b for b in day_bars if t0 <= b.start.astimezone(IST_TZ).time() < t1]
        if sb:
            ranges.append({"name": name, "from": sb[0].start.isoformat(), "to": sb[-1].start.isoformat(),
                           "h": max(b.h for b in sb), "l": min(b.l for b in sb), "complete": sb[-1].end.time() >= t1
                           or t1 == time(23, 59) and sb[-1].end.time() >= time(23, 30)})
    imm = day_bars[-8:]
    hi_b = max(day_bars, key=lambda x: x.h)
    lo_b = min(day_bars, key=lambda x: x.l)
    opening = [b for b in day_bars if b.start.astimezone(IST_TZ).time() < time(10, 0)]
    stats = {"open": day_bars[0].o, "close": day_bars[-1].c, "high": hi_b.h, "high_t": hi_b.start.isoformat(),
             "low": lo_b.l, "low_t": lo_b.start.isoformat(), "range": round(hi_b.h - lo_b.l, 1),
             "atr_min": round(min(atrs), 1), "atr_max": round(max(atrs), 1)}
    return {
        "stats": stats,
        "day": day.isoformat(), "days": [d.isoformat() for d in days], "bars": rows,
        "levels": {"prev": prev, "day_high": max(b.h for b in day_bars), "day_low": min(b.l for b in day_bars),
                   "immediate": {"h": max(b.h for b in imm), "l": min(b.l for b in imm), "from": imm[0].start.isoformat(),
                                 "to": imm[-1].start.isoformat()},
                   "opening": ({"h": max(b.h for b in opening), "l": min(b.l for b in opening)} if opening else None)},
        "ranges": ranges, "swings": swings(day_bars), "signals": signals_out,
    }
