"""Chart patterns, prior-day vs live-session CPR and long / short trade plans for the Rule books chart.

Research branch, display only: nothing here places, sizes or exits a trade, and no engine reads it.
Pure functions on candles (cmv.bars.Bar); the caller fetches the candles (Kite) and passes them in.

Swings    2-candle fractals (k=2) on CLOSED candles, labelled HH / LH / HL / LL against the previous swing of the same kind.
          The forming candle never confirms a swing (no repainting); it only gives the live price.
Patterns  found on the alternating swing list (high, low, high, ...), every size measured in the candle size's ATR(14):
          double / triple top and bottom, head & shoulders and inverse, V-bottom / V-top, bull / bear flag and pennant,
          ascending / descending / symmetrical triangle, rising / falling wedge, rectangle, rising / falling channel,
          broadening formation, cup & handle, rounding top. Every live pattern is kept (one per name and time span).
          status FORMING -> BREAKOUT_CONFIRMED (a candle CLOSES past the neckline / boundary) -> TARGET_REACHED
          (T1 touched); INVALIDATED when a candle closes past the invalidation price.
          Measured targets: T1 = breakout level +/- 1.0 x pattern height, T2 = +/- 1.618 x height.
CPR       prior session CPR (from the previous trading day's H/L/C) and live session CPR (from the running H/L/C of the
          day shown; at the close it is the next session's CPR). Width NARROW / NORMAL / WIDE against the median width of
          up to 10 earlier sessions; price ABOVE / INSIDE / BELOW each CPR.
Levels    PDH / PDL / PDC, floor pivots R1 R2 S1 S2, previous week high / low and weekly CPR (when that week is in the
          candles), this week's high / low, virgin CPR, VWAP, prior-session POC / VAH / VAL, today's finished session
          ranges (India / Europe), round numbers (every 50), equal highs / lows; all join the plans' support / resistance.
Sweeps    liquidity sweep on high-value pools (PDH / PDL, week highs / lows, virgin CPR, major swings): through the
          level by more than a tick, a close back inside on that candle or the next, a 40 % rejection wick; kept with
          4+ of 5 signs, cooldowns 8 (level) / 4 (any); entry only when the next candle closes past the sweep candle's
          other extreme; stop 1 point past the sweep's extreme, T1 30-40 points, T2 PP / mid-range.
Plans     LONG: a candle close above the immediate resistance (or a forming bullish pattern's neckline) -> entry;
          SHORT mirror. Stop from the pattern or the levels. T1 = a level 30-40 points away (else 35 points), set again
          from the fill on the trigger; T2 = the next level at least 10 points past T1 (else twice T1's distance).
Tracking  replay of the day candle by candle: WAITING_TRIGGER -> LONG_ACTIVE / SHORT_ACTIVE (trigger close) ->
          T1_HIT -> T2_HIT, or STOPPED_OUT (stop first when a candle touches both). Levels freeze on the trigger.
          A trigger candle that already closes past T1 (a gap) is MISSED, not entered.

All thresholds are first choices, not backtested. Confidence is a 0..1 heuristic (shape fit + size + breakout),
not a probability.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from statistics import median
from typing import Any, Callable, Sequence

from cmv.bars import Bar
from core.freshness import IST_TZ
from rulebooks.signals import atr_series

K = 2                 # fractal half-width
LOOKBACK = 150        # candles the patterns are searched in
RECENT = 80           # a pattern's last swing must be inside the last RECENT candles
T1_X, T2_X = 1.0, 1.618
MIN_GAP_ATR = 0.5     # plan stop at least 0.5 ATR from the entry
T1_MIN_PTS, T1_MAX_PTS, T1_DEFAULT_PTS = 30.0, 40.0, 35.0   # T1: the nearest level >= 30 points (T1_MAX_PTS no longer used)
ROUND_STEP = 50


@dataclass(frozen=True, slots=True)
class Pivot:
    i: int
    t: datetime
    price: float
    kind: str      # "H" / "L"
    label: str     # HH / LH / HL / LL / H / L


def _day(b: Bar) -> date:
    return b.start.astimezone(IST_TZ).date()


def _iso(b: Bar) -> str:
    return b.start.astimezone(IST_TZ).isoformat()


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 1)


# ---------------------------------------------------------------- swings
def fractal_swings(bars: Sequence[Bar], k: int = K, upto: int | None = None) -> list[Pivot]:
    """Swing highs / lows confirmed by bar `upto` (default: the last bar): a swing at i needs k closed bars after it."""
    n = len(bars) if upto is None else upto + 1
    out: list[Pivot] = []
    last = {"H": None, "L": None}
    for i in range(k, n - k):
        win = bars[i - k:i + k + 1]
        b = bars[i]
        if all(x.h < b.h for j, x in enumerate(win) if j != k):
            p = last["H"]
            out.append(Pivot(i, b.start, b.h, "H", "H" if p is None else ("HH" if b.h > p else "LH")))
            last["H"] = b.h
        if all(x.l > b.l for j, x in enumerate(win) if j != k):
            p = last["L"]
            out.append(Pivot(i, b.start, b.l, "L", "L" if p is None else ("HL" if b.l > p else "LL")))
            last["L"] = b.l
    return out


def alternate(pivots: Sequence[Pivot]) -> list[Pivot]:
    """High, low, high, ...: of two swings of the same kind in a row, keep the more extreme one."""
    out: list[Pivot] = []
    for p in pivots:
        if out and out[-1].kind == p.kind:
            if (p.kind == "H" and p.price >= out[-1].price) or (p.kind == "L" and p.price <= out[-1].price):
                out[-1] = p
            continue
        out.append(p)
    return out


# ---------------------------------------------------------------- patterns
def _fit(pts: Sequence[tuple[int, float]]) -> tuple[float, float]:
    """Least-squares line price = a + b * index."""
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    b = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx if sxx else 0.0
    return my - b * mx, b


def _evaluate(bars: Sequence[Bar], start: int, end: int, up: bool | None, boundary: Callable[[int], float],
              lower: Callable[[int], float] | None, height: float, inval: Callable[[bool], float] | float) -> dict[str, Any]:
    """Walk the closed candles start..end. up=None: either side may break (symmetrical triangle)."""
    st: dict[str, Any] = {"status": "FORMING", "break_i": None, "up": up}
    for j in range(start, end + 1):
        c = bars[j].c
        if st["break_i"] is None:
            hi, lo = boundary(j), (lower(j) if lower else None)
            if up is not False and c > hi:
                st.update(break_i=j, up=True, level=hi)
            elif up is None and lo is not None and c < lo:
                st.update(break_i=j, up=False, level=lo)
            elif up is False and c < (lo if lo is not None else hi):
                st.update(break_i=j, up=False, level=lo if lo is not None else hi)
            else:
                if lo is None:  # one line (neckline / rim): the invalidation price kills it
                    iv = inval(up) if callable(inval) else inval
                    dead = (up is True and c < iv) or (up is False and c > iv)
                else:           # two lines: a close out of the wrong side kills it (never for symmetrical)
                    dead = (up is True and c < lo) or (up is False and c > hi)
                if dead:
                    st["status"] = "INVALIDATED"; st["end_i"] = j
                    return st
                continue
            sgn = 1 if st["up"] else -1
            st["t1"] = st["level"] + sgn * T1_X * height
            st["t2"] = st["level"] + sgn * T2_X * height
            st["inval"] = inval(st["up"]) if callable(inval) else inval
            st["status"] = "BREAKOUT_CONFIRMED"
            continue
        b = bars[j]
        if st["status"] == "BREAKOUT_CONFIRMED":
            if (st["up"] and b.h >= st["t1"]) or (not st["up"] and b.l <= st["t1"]):
                st["status"] = "TARGET_REACHED"; st["end_i"] = j
            elif (st["up"] and c < st["inval"]) or (not st["up"] and c > st["inval"]):
                st["status"] = "INVALIDATED"; st["end_i"] = j
                return st
        if st["status"] == "TARGET_REACHED":
            if (st["up"] and b.h >= st["t2"]) or (not st["up"] and b.l <= st["t2"]):
                st["t2_hit"] = True
    return st


def _pattern(bars: Sequence[Bar], name: str, bias: str, conf: float, verts: Sequence[tuple[int, float]], st: dict[str, Any],
             boundary: Callable[[int], float], bstart: int, lower: Callable[[int], float] | None, height: float,
             inval_now: float, end: int) -> dict[str, Any]:
    """The pattern as the chart and the plans read it. Before a breakout the targets are projected from the boundary now."""
    broke = st["break_i"] is not None
    if broke:
        up = st["up"]
        bias = "BULLISH" if up else "BEARISH"
        level, t1, t2, inv = st["level"], st["t1"], st["t2"], st["inval"]
        conf += 0.1
    else:
        up = None if bias == "NEUTRAL" else bias == "BULLISH"
        level = boundary(end) if up is not False else (lower(end) if lower else boundary(end))
        t1 = None if up is None else level + (1 if up else -1) * T1_X * height
        t2 = None if up is None else level + (1 if up else -1) * T2_X * height
        inv = inval_now
    stop_i = st.get("end_i") or end
    line = {"from": {"t": _iso(bars[bstart]), "price": _r(boundary(bstart))}, "to": {"t": _iso(bars[stop_i]), "price": _r(boundary(stop_i))}}
    low_line = None if lower is None else {"from": {"t": _iso(bars[bstart]), "price": _r(lower(bstart))},
                                            "to": {"t": _iso(bars[stop_i]), "price": _r(lower(stop_i))}}
    return {"pattern_name": name, "bias": bias, "status": st["status"], "confidence": round(max(0.0, min(1.0, conf)), 2),
            "neckline_or_boundary": _r(level), "measured_target_1": _r(t1), "measured_target_2": _r(t2),
            "invalidation_price": _r(inv), "height": _r(height),
            "vertices": [{"t": _iso(bars[i]), "price": _r(p)} for i, p in verts],
            "boundary_line": line, "lower_line": low_line,
            "breakout_t": _iso(bars[st["break_i"]]) if broke else None, "t2_hit": bool(st.get("t2_hit")),
            "breakout_volume_x": _vol_ratio(bars, st["break_i"]) if broke else None,
            "_last_i": max(i for i, _ in verts), "_first_i": min(i for i, _ in verts), "_up": up}


def _flat(v: float) -> Callable[[int], float]:
    return lambda _j: v


def _line(i1: int, p1: float, i2: int, p2: float) -> Callable[[int], float]:
    s = (p2 - p1) / (i2 - i1) if i2 != i1 else 0.0
    return lambda j: p1 + s * (j - i1)


def detect_patterns(bars: Sequence[Bar], atrs: Sequence[float], upto: int | None = None,
                    pivots: Sequence[Pivot] | None = None, horizon: int | None = None) -> list[dict[str, Any]]:
    """Every pattern found with the swings confirmed by `upto` (default: all candles). Each one's status is followed to
    `horizon` (default upto; research only: a later horizon scores what happened after)."""
    found_at = len(bars) - 1 if upto is None else upto
    lo_i = max(0, found_at - LOOKBACK)
    piv = [p for p in (pivots if pivots is not None else fractal_swings(bars, upto=found_at)) if lo_i <= p.i and p.i + K <= found_at]
    end = found_at if horizon is None else max(found_at, min(horizon, len(bars) - 1))
    P = alternate(piv)
    out: list[dict[str, Any]] = []
    A = lambda i: atrs[i] or 1.0  # noqa: E731

    for q in range(len(P)):
        p = P[q]
        # ---- three-swing shapes: double top / bottom, cup & handle
        if q >= 2:
            a, m, b = P[q - 2], P[q - 1], P[q]
            at = A(b.i)
            if a.kind == "H" and b.i - a.i >= 4:
                diff, depth = abs(a.price - b.price), min(a.price, b.price) - m.price
                if diff <= 0.5 * at and depth >= 1.5 * at and b.i - a.i <= 60:
                    h = (a.price + b.price) / 2 - m.price
                    st = _evaluate(bars, b.i + 1, end, False, _flat(m.price), None, h, max(a.price, b.price))
                    conf = 0.4 + 0.3 * (1 - diff / (0.5 * at)) + 0.2 * min(1, depth / (4 * at))
                    out.append(_pattern(bars, "Double Top", "BEARISH", conf, [(a.i, a.price), (m.i, m.price), (b.i, b.price)],
                                        st, _flat(m.price), a.i, None, h, max(a.price, b.price), end))
                span, cdepth = b.i - a.i, min(a.price, b.price) - m.price
                if diff <= 1.0 * at and cdepth >= 2.5 * at and span >= 12 and 0.25 <= (m.i - a.i) / span <= 0.75:
                    floor = m.price + 0.3 * cdepth
                    rounded = sum(1 for x in bars[a.i:b.i + 1] if x.l <= floor)
                    if rounded >= 3:
                        rim = max(a.price, b.price)
                        handle_floor = b.price - 0.5 * cdepth
                        st = _evaluate(bars, b.i + 1, end, True, _flat(rim), None, cdepth, handle_floor)
                        conf = 0.35 + 0.25 * (1 - diff / at) + 0.2 * min(1, rounded / 6) + 0.1 * min(1, cdepth / (5 * at))
                        out.append(_pattern(bars, "Cup & Handle", "BULLISH", conf, [(a.i, a.price), (m.i, m.price), (b.i, b.price)],
                                            st, _flat(rim), a.i, None, cdepth, handle_floor, end))
            if a.kind == "L":  # rounding top: the cup upside down, a slow rounded top between two similar lows
                span, rdepth, diff = b.i - a.i, m.price - max(a.price, b.price), abs(a.price - b.price)
                if diff <= 1.0 * at and rdepth >= 2.5 * at and span >= 12 and 0.25 <= (m.i - a.i) / span <= 0.75:
                    roof = m.price - 0.3 * rdepth
                    rounded = sum(1 for x in bars[a.i:b.i + 1] if x.h >= roof)
                    if rounded >= 3:
                        rim = min(a.price, b.price)
                        ceil = b.price + 0.5 * rdepth
                        st = _evaluate(bars, b.i + 1, end, False, _flat(rim), None, rdepth, ceil)
                        conf = 0.35 + 0.25 * (1 - diff / at) + 0.2 * min(1, rounded / 6) + 0.1 * min(1, rdepth / (5 * at))
                        out.append(_pattern(bars, "Rounding Top", "BEARISH", conf, [(a.i, a.price), (m.i, m.price), (b.i, b.price)],
                                            st, _flat(rim), a.i, None, rdepth, ceil, end))
            if a.kind == "L" and b.i - a.i >= 4:
                diff, depth = abs(a.price - b.price), m.price - max(a.price, b.price)
                if diff <= 0.5 * at and depth >= 1.5 * at and b.i - a.i <= 60:
                    h = m.price - (a.price + b.price) / 2
                    st = _evaluate(bars, b.i + 1, end, True, _flat(m.price), None, h, min(a.price, b.price))
                    conf = 0.4 + 0.3 * (1 - diff / (0.5 * at)) + 0.2 * min(1, depth / (4 * at))
                    out.append(_pattern(bars, "Double Bottom", "BULLISH", conf, [(a.i, a.price), (m.i, m.price), (b.i, b.price)],
                                        st, _flat(m.price), a.i, None, h, min(a.price, b.price), end))
        # ---- head & shoulders and inverse
        if q >= 4:
            s1, n1, hd, n2, s2 = P[q - 4:q + 1]
            at = A(s2.i)
            if s1.kind == "H" and hd.price - max(s1.price, s2.price) >= 0.5 * at and abs(s1.price - s2.price) <= 1.0 * at \
                    and abs(n1.price - n2.price) <= 1.5 * at:
                neck = _line(n1.i, n1.price, n2.i, n2.price)
                h = hd.price - neck(hd.i)
                if h >= 1.5 * at:
                    st = _evaluate(bars, s2.i + 1, end, False, neck, None, h, s2.price)
                    conf = 0.45 + 0.25 * (1 - abs(s1.price - s2.price) / at) + 0.2 * min(1, h / (4 * at))
                    out.append(_pattern(bars, "Head & Shoulders", "BEARISH", conf,
                                        [(x.i, x.price) for x in (s1, n1, hd, n2, s2)], st, neck, n1.i, None, h, s2.price, end))
            if s1.kind == "L" and min(s1.price, s2.price) - hd.price >= 0.5 * at and abs(s1.price - s2.price) <= 1.0 * at \
                    and abs(n1.price - n2.price) <= 1.5 * at:
                neck = _line(n1.i, n1.price, n2.i, n2.price)
                h = neck(hd.i) - hd.price
                if h >= 1.5 * at:
                    st = _evaluate(bars, s2.i + 1, end, True, neck, None, h, s2.price)
                    conf = 0.45 + 0.25 * (1 - abs(s1.price - s2.price) / at) + 0.2 * min(1, h / (4 * at))
                    out.append(_pattern(bars, "Inverse Head & Shoulders", "BULLISH", conf,
                                        [(x.i, x.price) for x in (s1, n1, hd, n2, s2)], st, neck, n1.i, None, h, s2.price, end))
        # ---- triple top / bottom: three highs (lows) within 0.5 ATR, the neckline at the lower (higher) of the two lows
        if q >= 4:
            w = P[q - 4:q + 1]
            at = A(w[4].i)
            tops = [w[0].price, w[2].price, w[4].price]
            if w[0].kind == "H" and max(tops) - min(tops) <= 0.5 * at:
                neck = min(w[1].price, w[3].price)
                h = sum(tops) / 3 - neck
                if h >= 1.5 * at:
                    st = _evaluate(bars, w[4].i + 1, end, False, _flat(neck), None, h, max(tops))
                    conf = 0.5 + 0.25 * (1 - (max(tops) - min(tops)) / (0.5 * at)) + 0.15 * min(1, h / (4 * at))
                    out.append(_pattern(bars, "Triple Top", "BEARISH", conf, [(x.i, x.price) for x in w], st, _flat(neck),
                                        w[0].i, None, h, max(tops), end))
            if w[0].kind == "L" and max(tops) - min(tops) <= 0.5 * at:
                neck = max(w[1].price, w[3].price)
                h = neck - sum(tops) / 3
                if h >= 1.5 * at:
                    st = _evaluate(bars, w[4].i + 1, end, True, _flat(neck), None, h, min(tops))
                    conf = 0.5 + 0.25 * (1 - (max(tops) - min(tops)) / (0.5 * at)) + 0.15 * min(1, h / (4 * at))
                    out.append(_pattern(bars, "Triple Bottom", "BULLISH", conf, [(x.i, x.price) for x in w], st, _flat(neck),
                                        w[0].i, None, h, min(tops), end))
        # ---- V-top: a fast rally of >= 3 ATR, then a fast drop back over 38.2 % of it (mirror of the V-bottom)
        if q >= 1 and P[q - 1].kind == "L" and p.kind == "H":
            l0, h1 = P[q - 1], p
            at, rise = A(h1.i), h1.price - l0.price
            if rise >= 3 * at and h1.i - l0.i <= 10:
                stop_j = min(end, h1.i + 10)
                if min(x.l for x in bars[h1.i:stop_j + 1]) <= h1.price - 0.382 * rise:
                    trig = h1.price - 0.618 * rise
                    st = _evaluate(bars, h1.i + 1, end, False, _flat(trig), None, 0.382 * rise / T1_X, h1.price)
                    conf = 0.4 + 0.3 * min(1, rise / (6 * at)) + 0.2 * (1 - (h1.i - l0.i) / 10)
                    out.append(_pattern(bars, "V-Top", "BEARISH", conf, [(l0.i, l0.price), (h1.i, h1.price)],
                                        st, _flat(trig), h1.i, None, 0.382 * rise / T1_X, h1.price, end))
        # ---- V-bottom: a fast drop of >= 3 ATR, then a fast rally back over 38.2 % of it
        if q >= 1 and P[q - 1].kind == "H" and p.kind == "L":
            h0, l1 = P[q - 1], p
            at, drop = A(l1.i), h0.price - l1.price
            if drop >= 3 * at and l1.i - h0.i <= 10:
                stop_j = min(end, l1.i + 10)
                if max(x.h for x in bars[l1.i:stop_j + 1]) >= l1.price + 0.382 * drop:
                    trig = l1.price + 0.618 * drop
                    st = _evaluate(bars, l1.i + 1, end, True, _flat(trig), None, 0.382 * drop / T1_X, l1.price)
                    conf = 0.4 + 0.3 * min(1, drop / (6 * at)) + 0.2 * (1 - (l1.i - h0.i) / 10)
                    out.append(_pattern(bars, "V-Bottom", "BULLISH", conf, [(h0.i, h0.price), (l1.i, l1.price)],
                                        st, _flat(trig), l1.i, None, 0.382 * drop / T1_X, l1.price, end))
        # ---- flags: a pole of >= 3 ATR in <= 10 candles, then a tight drift against it of >= 3 candles
        if q >= 1:
            o, t = P[q - 1], p
            at = A(t.i)
            pole = abs(t.price - o.price)
            bull = o.kind == "L" and t.kind == "H"
            if pole >= 3 * at and t.i - o.i <= 10:
                f = _flag(bars, t.i, end, bull, pole, at)
                if f:
                    up_l, lo_l, st, last, kind = f
                    conf = 0.4 + 0.3 * min(1, pole / (6 * at)) + 0.2 * min(1, (last - t.i) / 6)
                    inv = t.price - 0.5 * pole if bull else t.price + 0.5 * pole
                    out.append(_pattern(bars, ("Bull " if bull else "Bear ") + kind, "BULLISH" if bull else "BEARISH", conf,
                                        [(o.i, o.price), (t.i, t.price)], st, up_l if bull else lo_l, t.i,
                                        lo_l if bull else up_l, pole, inv, end))
    # ---- triangles and wedges on the last 4..6 alternating swings ending at each swing
    for q in range(3, len(P)):
        best = None
        for w in (6, 5, 4):
            if q - w + 1 < 0:
                continue
            r = _converging(bars, P[q - w + 1:q + 1], atrs, end) or _parallel(bars, P[q - w + 1:q + 1], atrs, end)
            if r:
                best = r
                break
        if best:
            out.append(best)
    return out


def _flag(bars: Sequence[Bar], ti: int, end: int, bull: bool, pole: float, at: float):
    """The flag channel after the pole top `ti`; returns (upper, lower, state, last index, "Flag" / "Pennant") or None.
    A pennant is the same drift with the two lines closing in (highs falling, lows rising)."""
    tip = bars[ti].h if bull else bars[ti].l
    best = None
    for e in range(ti + 3, min(end, ti + 20) + 1):
        win = bars[ti:e]
        a_h, s_h = _fit([(ti + j, x.h) for j, x in enumerate(win)])
        a_l, s_l = _fit([(ti + j, x.l) for j, x in enumerate(win)])
        up_l = lambda j, a=a_h, s=s_h: a + s * j  # noqa: E731
        lo_l = lambda j, a=a_l, s=s_l: a + s * j  # noqa: E731
        width = max(x.h for x in win) - min(x.l for x in win)
        drift_ok = s_h <= 0.05 * at if bull else s_l >= -0.05 * at
        kind = "Pennant" if s_h < -0.03 * at and s_l > 0.03 * at and len(win) >= 4 else "Flag"
        retrace = (tip - min(x.l for x in win)) if bull else (max(x.h for x in win) - tip)
        if not drift_ok or retrace > 0.5 * pole or width > 0.6 * pole:
            break
        c = bars[e].c
        if (bull and c > up_l(e)) or (not bull and c < lo_l(e)):
            lvl = up_l(e) if bull else lo_l(e)
            sgn = 1 if bull else -1
            inv = tip - 0.5 * pole if bull else tip + 0.5 * pole
            st = {"status": "BREAKOUT_CONFIRMED", "break_i": e, "up": bull, "level": lvl,
                  "t1": lvl + sgn * T1_X * pole, "t2": lvl + sgn * T2_X * pole, "inval": inv}
            for j in range(e + 1, end + 1):
                b = bars[j]
                if st["status"] == "BREAKOUT_CONFIRMED":
                    if (bull and b.h >= st["t1"]) or (not bull and b.l <= st["t1"]):
                        st["status"] = "TARGET_REACHED"; st["end_i"] = j
                    elif (bull and b.c < inv) or (not bull and b.c > inv):
                        st["status"] = "INVALIDATED"; st["end_i"] = j
                        break
                if st["status"] == "TARGET_REACHED" and ((bull and b.h >= st["t2"]) or (not bull and b.l <= st["t2"])):
                    st["t2_hit"] = True
            return up_l, lo_l, st, e, kind
        best = (up_l, lo_l, {"status": "FORMING", "break_i": None, "up": bull}, e, kind)
    if best and best[3] == end:   # still inside the channel on the last closed candle
        return best
    if best and end < best[3] + 1:
        return best
    return None


def _converging(bars: Sequence[Bar], piv: Sequence[Pivot], atrs: Sequence[float], end: int) -> dict[str, Any] | None:
    hs = [(p.i, p.price) for p in piv if p.kind == "H"]
    ls = [(p.i, p.price) for p in piv if p.kind == "L"]
    if len(hs) < 2 or len(ls) < 2:
        return None
    at = atrs[piv[-1].i] or 1.0
    a_h, s_h = _fit(hs)
    a_l, s_l = _fit(ls)
    up = lambda j: a_h + s_h * j  # noqa: E731
    lo = lambda j: a_l + s_l * j  # noqa: E731
    if any(abs(pr - up(i)) > 0.35 * at for i, pr in hs) or any(abs(pr - lo(i)) > 0.35 * at for i, pr in ls):
        return None
    i0, i1 = piv[0].i, piv[-1].i
    w0, w1 = up(i0) - lo(i0), up(i1) - lo(i1)
    if w0 <= 0 or w1 <= 0 or w1 > 0.8 * w0 or w0 < 1.5 * at:
        return None
    flat = 0.03 * at
    sh, sl = s_h, s_l
    if abs(sh) <= flat and sl > flat:
        name, bias = "Ascending Triangle", "BULLISH"
    elif sh < -flat and abs(sl) <= flat:
        name, bias = "Descending Triangle", "BEARISH"
    elif sh < -flat and sl > flat:
        name, bias = "Symmetrical Triangle", "NEUTRAL"
    elif sh > flat and sl > flat and sl > sh:
        name, bias = "Rising Wedge", "BEARISH"
    elif sh < -flat and sl < -flat and sh < sl:
        name, bias = "Falling Wedge", "BULLISH"
    else:
        return None
    direction = None if bias == "NEUTRAL" else bias == "BULLISH"
    # a bullish shape that closes under its lower line is invalidated (and the mirror); either side for symmetrical
    last_h, last_l = hs[-1][1], ls[-1][1]
    st = _evaluate(bars, i1 + 1, end, direction, up, lo, w0, lambda u: last_l if u else last_h)
    inval_now = last_l if bias != "BEARISH" else last_h
    touches = len(hs) + len(ls)
    conf = 0.35 + 0.1 * min(3, touches - 4) + 0.2 * (1 - w1 / w0) + 0.1 * min(1, w0 / (4 * at))
    return _pattern(bars, name, bias, conf, [(p.i, p.price) for p in piv], st, up, i0, lo, w0, inval_now, end)


def _parallel(bars: Sequence[Bar], piv: Sequence[Pivot], atrs: Sequence[float], end: int) -> dict[str, Any] | None:
    """Rectangle (both lines flat), rising / falling channel (parallel, both sloped), broadening (lines spreading)."""
    hs = [(p.i, p.price) for p in piv if p.kind == "H"]
    ls = [(p.i, p.price) for p in piv if p.kind == "L"]
    if len(hs) < 2 or len(ls) < 2:
        return None
    at = atrs[piv[-1].i] or 1.0
    a_h, s_h = _fit(hs)
    a_l, s_l = _fit(ls)
    up = lambda j: a_h + s_h * j  # noqa: E731
    lo = lambda j: a_l + s_l * j  # noqa: E731
    if any(abs(pr - up(i)) > 0.35 * at for i, pr in hs) or any(abs(pr - lo(i)) > 0.35 * at for i, pr in ls):
        return None
    i0, i1 = piv[0].i, piv[-1].i
    w0, w1 = up(i0) - lo(i0), up(i1) - lo(i1)
    if w0 <= 0 or w1 <= 0:
        return None
    flat = 0.03 * at
    if abs(s_h - s_l) <= 0.02 * at and 0.8 <= w1 / w0 <= 1.25 and min(w0, w1) >= 1.5 * at:
        if abs(s_h) <= flat and abs(s_l) <= flat:
            name = "Rectangle"
        elif s_h > flat and s_l > flat:
            name = "Rising Channel"
        elif s_h < -flat and s_l < -flat:
            name = "Falling Channel"
        else:
            return None
        h = (w0 + w1) / 2
    elif s_h > flat and s_l < -flat and w1 >= 1.25 * w0 and w1 >= 2 * at:
        name, h = "Broadening Formation", w1
    else:
        return None
    last_h, last_l = hs[-1][1], ls[-1][1]
    st = _evaluate(bars, i1 + 1, end, None, up, lo, h, lambda u: last_l if u else last_h)
    conf = 0.35 + 0.1 * min(3, len(hs) + len(ls) - 4) + 0.15 * min(1, h / (4 * at))
    return _pattern(bars, name, "NEUTRAL", conf, [(p.i, p.price) for p in piv], st, up, i0, lo, h, last_l, end)


def active_patterns(found: Sequence[dict[str, Any]], end: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every pattern inside the recent window; of two with the same name over overlapping candles the newer one
    (then the more confident) is kept (patterns, invalidated)."""
    cand = sorted((p for p in found if p["_last_i"] >= end - RECENT), key=lambda p: (-p["_last_i"], -p["confidence"]))
    kept: list[dict[str, Any]] = []
    for p in cand:
        if any(q["pattern_name"] == p["pattern_name"] and p["_first_i"] <= q["_last_i"] and q["_first_i"] <= p["_last_i"] for q in kept):
            continue
        kept.append(p)
    kept = resolve_conflicts([p for p in kept if p["status"] != "INVALIDATED"]) + [p for p in kept if p["status"] == "INVALIDATED"]
    rank = {"BREAKOUT_CONFIRMED": 0, "FORMING": 1, "TARGET_REACHED": 2, "INVALIDATED": 3}
    keep = sorted(kept, key=lambda p: (rank[p["status"]], -p["confidence"], -p["_last_i"]))
    return [p for p in keep if p["status"] != "INVALIDATED"], [p for p in keep if p["status"] == "INVALIDATED"]


# how specific a shape is: a head & shoulders or a triple top explains more than the double top inside it
_SPECIFIC = {"Head & Shoulders": 0, "Inverse Head & Shoulders": 0, "Triple Top": 1, "Triple Bottom": 1, "Cup & Handle": 2,
             "Rounding Top": 2, "Double Top": 3, "Double Bottom": 3, "V-Top": 4, "V-Bottom": 4, "Bull Flag": 5, "Bear Flag": 5,
             "Bull Pennant": 5, "Bear Pennant": 5}


def _conflict(p: dict[str, Any], q: dict[str, Any]) -> bool:
    """Two patterns drawn on the same swings (2+ shared points), or two still-live patterns over overlapping candles that
    point opposite ways. A finished pattern (target reached) never blocks a newer one."""
    shared = {v["t"] for v in p["vertices"]} & {v["t"] for v in q["vertices"]}
    if len(shared) >= 2:
        return True
    if p["_last_i"] < q["_first_i"] or q["_last_i"] < p["_first_i"]:
        return False
    live = ("FORMING", "BREAKOUT_CONFIRMED")
    return p["status"] in live and q["status"] in live and {p["bias"], q["bias"]} == {"BULLISH", "BEARISH"}


def resolve_conflicts(pats: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one of every pair of conflicting patterns: the one built on more swings (it explains more), then the one
    whose breakout happened, then the more specific shape, then the higher confidence."""
    broke = {"BREAKOUT_CONFIRMED": 0, "TARGET_REACHED": 0, "FORMING": 1, "INVALIDATED": 2}
    order = sorted(pats, key=lambda p: (-len(p["vertices"]), broke[p["status"]], _SPECIFIC.get(p["pattern_name"], 6), -p["confidence"], -p["_last_i"]))
    out: list[dict[str, Any]] = []
    for p in order:
        if not any(_conflict(p, q) for q in out):
            out.append(p)
    return out


# ---------------------------------------------------------------- CPR
def cpr(h: float, l: float, c: float) -> dict[str, float]:
    pp, bc = (h + l + c) / 3, (h + l) / 2
    tc = 2 * pp - bc
    tc, bc = max(tc, bc), min(tc, bc)
    return {"tc": tc, "pp": pp, "bc": bc, "ph": h, "pl": l, "width": tc - bc, "width_pct": (tc - bc) / pp * 100 if pp else 0.0}


def floor_pivots(h: float, l: float, c: float) -> dict[str, float]:
    p = (h + l + c) / 3
    return {"r1": 2 * p - l, "s1": 2 * p - h, "r2": p + (h - l), "s2": p - (h - l)}


def sessions(bars: Sequence[Bar]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in bars:
        d = _day(b)
        if not out or out[-1]["day"] != d:
            out.append({"day": d, "h": b.h, "l": b.l, "c": b.c})
        else:
            s = out[-1]
            s["h"], s["l"], s["c"] = max(s["h"], b.h), min(s["l"], b.l), b.c
    return out


def _width_class(w: float, hist: Sequence[float]) -> str:
    if len(hist) < 3:
        return "UNKNOWN"
    m = median(hist)
    return "NARROW" if w < 0.6 * m else ("WIDE" if w > 1.4 * m else "NORMAL")


def _where(px: float | None, c: dict[str, float]) -> str | None:
    if px is None:
        return None
    return "ABOVE" if px > c["tc"] else ("BELOW" if px < c["bc"] else "INSIDE")


def cpr_levels(bars: Sequence[Bar], day: date, ltp: float | None) -> dict[str, Any]:
    """Prior-session CPR vs live-session CPR for `day` (bars: closed candles of earlier days and of `day` so far)."""
    ss = [s for s in sessions(bars) if s["day"] <= day]
    today = ss[-1] if ss and ss[-1]["day"] == day else None
    before = [s for s in ss if s["day"] < day]
    widths = [cpr(a["h"], a["l"], a["c"])["width_pct"] for a in before[-11:-1]]  # each earlier session's own CPR width
    out: dict[str, Any] = {"day": day.isoformat(), "history_sessions": len(widths)}
    if before:
        p = before[-1]
        c = cpr(p["h"], p["l"], p["c"])
        out.update({f"prev_{k}": round(c[k], 1) for k in ("tc", "pp", "bc", "ph", "pl")})
        out.update(prev_from_day=p["day"].isoformat(), prev_width_pct=round(c["width_pct"], 3),
                   prev_width_class=_width_class(c["width_pct"], widths), prev_position=_where(ltp, c))
        fp = floor_pivots(p["h"], p["l"], p["c"])
        out.update({f"prev_{k}": round(v, 1) for k, v in fp.items()})
        if len(before) >= 2:  # today's CPR against yesterday's
            o = before[-2]
            oc = cpr(o["h"], o["l"], o["c"])
            out["cpr_relation"] = ("HIGHER VALUE" if c["bc"] > oc["tc"] else "LOWER VALUE" if c["tc"] < oc["bc"]
                                   else "OVERLAPPING HIGHER" if c["pp"] > oc["pp"] else "OVERLAPPING LOWER" if c["pp"] < oc["pp"] else "UNCHANGED")
            out["older_pp"] = round(oc["pp"], 1)
    if today:
        c = cpr(today["h"], today["l"], today["c"])
        out.update({f"live_{k}": round(c[k], 1) for k in ("tc", "pp", "bc", "ph", "pl")})
        out.update(live_from_day=today["day"].isoformat(), live_width_pct=round(c["width_pct"], 3),
                   live_width_class=_width_class(c["width_pct"], widths + ([out["prev_width_pct"]] if before else [])),
                   live_position=_where(ltp, c))
    return out



# ---------------------------------------------------------------- key levels
SESS = (("India", 9 * 60, 13 * 60 + 30), ("Europe", 13 * 60 + 30, 18 * 60 + 30), ("US", 18 * 60 + 30, 24 * 60))


def _mins(b: Bar) -> int:
    t = b.start.astimezone(IST_TZ)
    return t.hour * 60 + t.minute


def volume_profile(bs: Sequence[Bar], rows: int = 24, va: float = 0.70) -> dict[str, float] | None:
    """POC / VAH / VAL: each candle's volume spread evenly over its high-low (as the dashboard's volume profile)."""
    bs = [b for b in bs if b.v > 0]
    if not bs:
        return None
    hi, lo = max(b.h for b in bs), min(b.l for b in bs)
    if hi <= lo:
        return None
    step, vol = (hi - lo) / rows, [0.0] * rows
    for b in bs:
        r = b.h - b.l
        if r <= 0:
            vol[min(rows - 1, int((b.c - lo) / step))] += b.v
            continue
        for k in range(rows):
            o = min(b.h, lo + (k + 1) * step) - max(b.l, lo + k * step)
            if o > 0:
                vol[k] += b.v * o / r
    pk = max(range(rows), key=lambda k: vol[k])
    a = z = pk
    acc, tot = vol[pk], sum(vol)
    while acc < va * tot and (a > 0 or z < rows - 1):
        up = vol[z + 1] if z < rows - 1 else -1.0
        dn = vol[a - 1] if a > 0 else -1.0
        if up >= dn:
            z += 1; acc += up
        else:
            a -= 1; acc += dn
    return {"poc": lo + (pk + 0.5) * step, "vah": lo + (z + 1) * step, "val": lo + a * step}


def _equal_levels(bars: Sequence[Bar], piv: Sequence[Pivot], end: int, at: float) -> list[dict[str, Any]]:
    """Equal highs / lows: 2+ swing highs (lows) within max(3 pts, 0.15 ATR), not traded through since."""
    tol = max(3.0, 0.15 * at)
    recent = [x for x in piv if x.i + K <= end][-40:]
    out = []
    for kind, nm in (("H", "EQH"), ("L", "EQL")):
        pts = sorted((x for x in recent if x.kind == kind), key=lambda x: x.price)
        a = 0
        while a < len(pts):
            grp = [x for x in pts[a:] if x.price - pts[a].price <= tol]
            if len(grp) >= 2:
                lvl = max(g.price for g in grp) if kind == "H" else min(g.price for g in grp)
                li = max(g.i for g in grp)
                swept = any((b.h > lvl + tol) if kind == "H" else (b.l < lvl - tol) for b in bars[li + 1:end + 1])
                if not swept:
                    out.append({"price": round(lvl, 1), "name": f"{nm} x{len(grp)}", "htf": False, "group": "equal highs / lows"})
            a += len(grp)
    return out


def key_levels(bars: Sequence[Bar], end: int, day: date, atrs: Sequence[float], piv: Sequence[Pivot],
               ltp: float | None) -> list[dict[str, Any]]:
    """The levels a trader marks for `day`, from the candles closed up to `end`. htf = prior day / week / pivot zone."""
    at = atrs[end] or 1.0
    upto = bars[:end + 1]
    ss = sessions(upto)
    before = [x for x in ss if x["day"] < day]
    dayb = [b for b in upto if _day(b) == day]
    out: list[dict[str, Any]] = []

    def add(px: float | None, name: str, htf: bool, group: str) -> None:
        if px is not None:
            out.append({"price": round(px, 1), "name": name, "htf": htf, "group": group})
    if before:
        p = before[-1]
        add(p["h"], "PDH", True, "prior day"); add(p["l"], "PDL", True, "prior day"); add(p["c"], "PDC", True, "prior day")
        for k, v in floor_pivots(p["h"], p["l"], p["c"]).items():
            add(v, k.upper(), True, "pivots")
        pr = volume_profile([b for b in upto if _day(b) == p["day"]])
        if pr:
            add(pr["poc"], "prior POC", True, "volume"); add(pr["vah"], "prior VAH", False, "volume"); add(pr["val"], "prior VAL", False, "volume")
    wk = lambda d: tuple(d.isocalendar()[:2])  # noqa: E731
    this = wk(day)
    older = [x for x in before if wk(x["day"]) < this]
    if older:
        w = [x for x in older if wk(x["day"]) == wk(older[-1]["day"])]
        if len(w) >= 4:  # only when that week is (nearly) all in the candles
            h, l, c = max(x["h"] for x in w), min(x["l"] for x in w), w[-1]["c"]
            add(h, "PWH", True, "prior week"); add(l, "PWL", True, "prior week")
            wc = cpr(h, l, c)
            add(wc["tc"], "weekly TC", True, "weekly CPR"); add(wc["pp"], "weekly PP", True, "weekly CPR"); add(wc["bc"], "weekly BC", True, "weekly CPR")
    tw = [x for x in before if wk(x["day"]) == this]
    if tw:
        add(max(x["h"] for x in tw), "week high", True, "this week"); add(min(x["l"] for x in tw), "week low", True, "this week")
    for m in range(max(1, len(ss) - 7), len(ss)):  # virgin CPR: never traded into on its own day or since
        if ss[m]["day"] >= day:
            break
        c0 = cpr(ss[m - 1]["h"], ss[m - 1]["l"], ss[m - 1]["c"])
        if all(b.l > c0["tc"] or b.h < c0["bc"] for b in upto if _day(b) >= ss[m]["day"]):
            add(c0["pp"], f"virgin CPR {ss[m]['day']:%d %b}", True, "virgin CPR")
    if dayb:
        vv = sum(b.v for b in dayb)
        if vv > 0:
            add(sum((b.h + b.l + b.c) / 3 * b.v for b in dayb) / vv, "VWAP", False, "today")
        dp = volume_profile(dayb) if len(dayb) >= 4 else None
        if dp:
            add(dp["poc"], "developing POC", False, "today")
        last_m = _mins(dayb[-1]) + dayb[-1].minutes
        for nm, a, z in SESS[:2]:
            if last_m >= z:
                sb = [x for x in dayb if a <= _mins(x) < z]
                if sb:
                    add(max(x.h for x in sb), nm + " high", False, "session"); add(min(x.l for x in sb), nm + " low", False, "session")
    if ltp is not None:
        base = int(ltp // ROUND_STEP) * ROUND_STEP
        for k in range(-4, 6):
            v = base + k * ROUND_STEP
            if abs(v - ltp) <= 4 * at:
                add(v, f"round {v:,.0f}", v % 100 == 0, "round number")
    out += _equal_levels(bars, piv, end, at)
    return out


def t1_t2(entry: float, up: bool, cands: Sequence[float]) -> tuple[float, float, str]:
    """T1 = the nearest level at least 30 points away (owner 28 Nov: targets on levels, no cap); T2 = the next level
    10+ points past T1. Without a level: 35 points / twice T1's distance."""
    sg = 1 if up else -1
    d = lambda x: (x - entry) * sg  # noqa: E731
    c = sorted((x for x in cands if x is not None and d(x) > 0), key=d)
    far = [x for x in c if d(x) >= T1_MIN_PTS]
    t1, a = (far[0], "level") if far else (entry + sg * T1_DEFAULT_PTS, f"{T1_DEFAULT_PTS:.0f} pts")
    beyond = [x for x in c if d(x) >= d(t1) + 10]
    t2, b = (beyond[0], "level") if beyond else (entry + sg * 2 * d(t1), "2x T1")
    return t1, t2, f"T1 {a}, T2 {b}"

# ---------------------------------------------------------------- trade plans
def _levels(bars: Sequence[Bar], end: int, day: date, cp: dict[str, Any], basis: str, piv: Sequence[Pivot],
            pats: Sequence[dict[str, Any]], at: float, kl: Sequence[dict[str, Any]] = ()) -> list[tuple[float, str]]:
    pre = "prev_" if basis == "PRIOR_DAY" else "live_"
    lv: list[tuple[float, str, int]] = []
    for k, nm in (("ph", "PH"), ("tc", "TC"), ("pp", "PP"), ("bc", "BC"), ("pl", "PL")):
        if cp.get(pre + k) is not None:
            lv.append((cp[pre + k], ("prior " if basis == "PRIOR_DAY" else "session ") + nm, 1))
    dayb = [b for b in bars[:end + 1] if _day(b) == day]
    if dayb:
        lv += [(max(b.h for b in dayb), "day high", 2), (min(b.l for b in dayb), "day low", 2)]
    for p in [x for x in piv if x.i + K <= end][-8:]:
        lv.append((p.price, "swing " + p.label, 3))
    for p in pats:
        if p["status"] == "FORMING" and p["neckline_or_boundary"] is not None:
            lv.append((p["neckline_or_boundary"], p["pattern_name"] + " line", 0))
    for x in kl:
        lv.append((x["price"], x["name"], 1 if x["htf"] else (2 if x["group"] in ("today", "session") else 3)))
    lv.sort(key=lambda x: x[0])
    merged: list[tuple[float, str, int]] = []
    for x in lv:  # two levels within 0.25 ATR are one level; the higher priority (lower number) names it
        if merged and x[0] - merged[-1][0] <= 0.25 * at:
            if x[2] < merged[-1][2]:
                merged[-1] = x
            continue
        merged.append(x)
    return [(round(p, 1), n) for p, n, _ in merged]


def trade_plans(bars: Sequence[Bar], atrs: Sequence[float], end: int, day: date, ltp: float, cp: dict[str, Any],
                pats: Sequence[dict[str, Any]], piv: Sequence[Pivot], basis: str = "PRIOR_DAY",
                kl: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    if basis == "PRIOR_DAY" and cp.get("prev_pp") is None:
        basis = "SESSION"
    at = atrs[end] or 1.0
    lv = _levels(bars, end, day, cp, basis, piv, pats, at, kl)
    above = [x for x in lv if x[0] > ltp]
    below = [x for x in lv if x[0] < ltp][::-1]
    imm_r, imm_s = (above[0] if above else None), (below[0] if below else None)

    def plan(up: bool) -> dict[str, Any]:
        cand = [p for p in pats if p["status"] == "FORMING" and p["_up"] is up and p["neckline_or_boundary"] is not None
                and ((p["neckline_or_boundary"] >= ltp) if up else (p["neckline_or_boundary"] <= ltp))  # not yet closed past it (sitting on it counts)
                and abs(p["neckline_or_boundary"] - ltp) <= 3 * at]
        cand.sort(key=lambda p: -p["confidence"])
        out: dict[str, Any] = {"side": "LONG" if up else "SHORT", "immediate_support": imm_s and imm_s[0],
                               "immediate_resistance": imm_r and imm_r[0],
                               "immediate_support_name": imm_s and imm_s[1], "immediate_resistance_name": imm_r and imm_r[1]}
        out["cands"] = [x[0] for x in lv]
        if up:
            out["resistances"] = [{"price": p, "name": n} for p, n in above[:5]]
        else:
            out["supports"] = [{"price": p, "name": n} for p, n in below[:5]]
        if cand:
            p = cand[0]
            entry, stop = p["neckline_or_boundary"], p["invalidation_price"]
            src = p["pattern_name"]
            if (up and stop >= entry) or (not up and stop <= entry):
                stop = (entry - at) if up else (entry + at)
            t1, t2, ts = t1_t2(entry, up, [x[0] for x in lv] + [p["measured_target_1"], p["measured_target_2"]])
        else:
            src = "levels"
            ref = imm_r if up else imm_s
            if ref is None:
                out.update(entry=None, target_1=None, target_2=None, stop_loss=None, source="levels",
                           note="no level " + ("above: price at the highs" if up else "below: price at the lows"))
                return out
            entry = ref[0]
            gap = MIN_GAP_ATR * at  # stop and targets at least this far from the entry
            back = [x[0] for x in (lv[::-1] if up else lv) if (x[0] <= entry - gap if up else x[0] >= entry + gap)]
            stop = back[0] if back else (entry - at if up else entry + at)
            t1, t2, ts = t1_t2(entry, up, [x[0] for x in lv])
        risk = abs(entry - stop)
        out.update(entry=_r(entry), target_1=_r(t1), target_2=_r(t2), stop_loss=_r(stop), source=src, target_source=ts,
                   trigger=f"{'close above' if up else 'close below'} {entry:,.0f}",
                   risk_pts=_r(risk), rr_t1=round(abs(t1 - entry) / risk, 2) if risk else None)
        return out

    return {"basis": basis, "basis_label": "Prior-day CPR" if basis == "PRIOR_DAY" else "Recalculated session CPR",
            "ltp": _r(ltp), "atr": _r(at), "levels": [{"price": p, "name": n} for p, n in lv],
            "long": plan(True), "short": plan(False)}



# ---------------------------------------------------------------- failed breakout / liquidity sweep
SWEEP_K = 5               # a major swing: the extreme of 5 candles on each side
SWEEP_MIN_SCORE = 4       # only sweeps with 4 or 5 of the 5 signs are kept
SWEEP_COOLDOWN_LEVEL = 8  # candles before the same level can be swept again
SWEEP_COOLDOWN_ALL = 4    # candles between any two sweeps
SWEEP_WICK = 0.40         # rejection wick of the sweep candle, as a share of its range
TICK = 1.0                # CRUDEOILM tick, in points
SWEEP_SIGNS = ("wick rejection", "weak follow-through", "failed to hold the break", "momentum fading", "into a prior-day / week / pivot zone")
_POOL_SIDE = {"PDH": "high", "PWH": "high", "week high": "high", "PDL": "low", "PWL": "low", "week low": "low"}


def detect_sweeps(bars: Sequence[Bar], atrs: Sequence[float], day: date, end: int, piv: Sequence[Pivot],
                  basis_cpr: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Liquidity sweeps of `day` known by candle `end`, on high-value pools only: PDH / PDL, previous week and this
    week's high / low, virgin CPR, and major swings (SWEEP_K candles each side). Bearish sweep (bull trap, "HIGH"):
    a candle's high goes past the level by more than a tick, a close back below it on that candle or the next, and the
    sweep candle's upper wick is >= 40 % of its range (bullish sweep / bear trap, "LOW": the mirror). Kept only with
    >= 4 of 5 signs; 8-candle cooldown per level, 4 between any two. No entry on the wick: the trade starts only if
    the candle after the close back inside closes past the sweep candle's other extreme (below its low for a bearish
    sweep). Stop 1 point past the sweep's extreme, T1 30-40 points, T2 prior PP / mid-range / the day's other side."""
    idx = [i for i, b in enumerate(bars) if _day(b) == day and i <= end]
    if not idx or idx[0] < 4:
        return []
    last_day_i = max(i for i, b in enumerate(bars) if _day(b) == day)
    first = idx[0]
    kl0 = key_levels(bars, first - 1, day, atrs, [p for p in piv if p.i + K <= first - 1], bars[first - 1].c)
    pools = [dict(x, side=_POOL_SIDE[x["name"]]) for x in kl0 if x["name"] in _POOL_SIDE]
    pools += [dict(x, side="both") for x in kl0 if x["group"] == "virgin CPR"]
    cp = basis_cpr or cpr_levels(bars[:first], day, None)
    htf_px = [x["price"] for x in kl0 if x["htf"]] + [cp[k] for k in ("prev_tc", "prev_pp", "prev_bc") if cp.get(k) is not None]
    major = fractal_swings(bars, k=SWEEP_K, upto=end)
    out: list[dict[str, Any]] = []
    last_any = -10 ** 9
    for j in idx:
        if j - last_any < SWEEP_COOLDOWN_ALL:
            continue
        A = atrs[j - 1] or 1.0
        watch = list(pools) + [{"price": p.price, "name": "swing high" if p.kind == "H" else "swing low", "htf": False,
                                "group": "swing", "side": "high" if p.kind == "H" else "low"}
                               for p in major if p.i + SWEEP_K <= j - 1][-12:]
        b = bars[j]
        found = None
        for bear in (True, False):  # bear: a breach above a high (bearish sweep); else below a low
            rng = b.h - b.l
            if rng <= 0:
                continue
            wick = ((b.h - max(b.o, b.c)) if bear else (min(b.o, b.c) - b.l)) / rng
            if wick < SWEEP_WICK:
                continue
            hits = []
            for x in watch:
                L = x["price"]
                if x["side"] not in (("high", "both") if bear else ("low", "both")):
                    continue
                if not all((q.c < L) if bear else (q.c > L) for q in bars[j - 3:j]):  # approached from the right side
                    continue
                if not ((b.h > L + TICK) if bear else (b.l < L - TICK)):           # it must really go through
                    continue
                if any(o["level_key"] == round(L, 1) and j - o["_j"] < SWEEP_COOLDOWN_LEVEL for o in out):
                    continue
                hits.append(x)
            if not hits:
                continue
            hits.sort(key=lambda x: (x["group"] == "swing", -x["price"] if bear else x["price"]))
            lv = hits[0]
            L = lv["price"]
            k = next((m for m in (j, j + 1) if m <= end and ((bars[m].c < L) if bear else (bars[m].c > L))), None)
            if k is None:
                continue
            seg = bars[j:k + 1]
            ext = max(q.h for q in seg) if bear else min(q.l for q in seg)
            bodies = [abs(q.c - q.o) for q in bars[max(0, j - 5):j]]
            signs = {
                SWEEP_SIGNS[0]: True,
                SWEEP_SIGNS[1]: (max(q.c for q in seg) <= L + 0.3 * A) if bear else (min(q.c for q in seg) >= L - 0.3 * A),
                SWEEP_SIGNS[2]: k > j and ((b.c > L) if bear else (b.c < L)),
                SWEEP_SIGNS[3]: (bool(bodies) and abs(b.c - b.o) < 0.8 * sum(bodies) / len(bodies))
                                or ((b.c < (b.h + b.l) / 2) if bear else (b.c > (b.h + b.l) / 2)),
                SWEEP_SIGNS[4]: lv["htf"] or any(abs(h - ext) <= 0.3 * A for h in htf_px),
            }
            score = sum(1 for v in signs.values() if v)
            if score < SWEEP_MIN_SCORE:
                continue
            found = (bear, lv, L, k, ext, signs, score)
            break
        if not found:
            continue
        bear, lv, L, k, ext, signs, score = found
        last_any = j
        sg = -1 if bear else 1
        e_i = k + 1  # the entry candle: it must close past the sweep candle's other extreme
        rec: dict[str, Any] = {
            "kind": "BEARISH SWEEP" if bear else "BULLISH SWEEP", "label": "HIGH" if bear else "LOW",
            "badge": f"⚡ {lv['name'] if lv['group'] != 'swing' else ('swing high' if bear else 'swing low')} {score}/5",
            "side": "SHORT" if bear else "LONG", "level": round(L, 1), "level_key": round(L, 1), "level_name": lv["name"],
            "poke_t": _iso(b), "confirm_t": _iso(bars[k]), "extreme": round(ext, 1), "extreme_t": _iso(b),
            "signs": [n for n, v in signs.items() if v], "n_signs": score, "traded": False, "entry_t": None,
            "entry": None, "stop": None, "t1": None, "t2": None, "targets": None, "risk_pts": None,
            "status": "WAITING ENTRY" if e_i > end else "NO ENTRY", "t1_t": None, "t2_t": None, "out_t": None, "out_px": None,
            "pts_t1": None, "pts_t2": None, "_j": j}
        out.append(rec)
        if e_i > end or e_i > last_day_i:
            if e_i > last_day_i:
                rec["status"] = "NO ENTRY"
            continue
        q = bars[e_i]
        if not ((q.c < b.l) if bear else (q.c > b.h)):
            continue
        entry, stop = q.c, (ext + TICK if bear else ext - TICK)
        dk = bars[first:e_i + 1]
        mid = (max(x.h for x in dk) + min(x.l for x in dk)) / 2
        opp = min(x.l for x in dk) if bear else max(x.h for x in dk)
        t1, t2, ts = t1_t2(entry, not bear, [x["price"] for x in kl0] + [cp.get("prev_pp"), mid, opp])
        for mag in (cp.get("prev_pp"), mid, opp):  # T2: the magnet, PP / mid-range / the other side of the day
            if mag is not None and (mag - t1) * sg >= 10:
                t2, ts = mag, ts.split(",")[0] + ", T2 PP / mid-range / other side"
                break
        rec.update(traded=True, entry_t=_iso(q), entry=round(entry, 1), stop=round(stop, 1), t1=round(t1, 1), t2=round(t2, 1),
                   targets=ts, risk_pts=round(abs(stop - entry), 1), status="OPEN")
        for m in range(e_i + 1, min(end, last_day_i) + 1):
            x = bars[m]
            if (x.h >= stop) if bear else (x.l <= stop):
                rec.update(status="T1, then stop" if rec["t1_t"] else "STOP", out_t=_iso(x), out_px=stop)
                break
            if rec["t1_t"] is None and ((x.l <= t1) if bear else (x.h >= t1)):
                rec["t1_t"] = _iso(x)
            if (x.l <= t2) if bear else (x.h >= t2):
                rec.update(status="T2", t2_t=_iso(x), out_t=_iso(x), out_px=t2, t1_t=rec["t1_t"] or _iso(x))
                break
        if rec["status"] == "OPEN" and end >= last_day_i:
            rec.update(status="T1, then close" if rec["t1_t"] else "CLOSE", out_t=_iso(bars[last_day_i]), out_px=bars[last_day_i].c)
        if rec["t1_t"] and rec["status"] != "STOP":
            rec["pts_t1"] = round(abs(t1 - entry), 1)       # all out at T1
        elif rec["out_px"] is not None:
            rec["pts_t1"] = round((rec["out_px"] - entry) * sg, 1)
        if rec["out_px"] is not None:
            rec["pts_t2"] = round((rec["out_px"] - entry) * sg, 1)
    for o in out:
        o.pop("_j", None)
    return out



# ---------------------------------------------------------------- structure (BOS / CHoCH), volume, candle confirmation
VOL_N, VOL_X = 20, 1.2          # the trigger candle's volume vs the 20 candles before it
CONTROL_SHARE = 0.6             # buyers (sellers) in control of a candle: >= 60 % of its volume on their side
BODY_SHARE, OUTER = 0.5, 1 / 3  # a confirming candle: body >= half its range, close in the outer third
MOVE_VOL_X = 1.0                # the merged move: volume per candle at least the normal (20-candle) average


def _vol_ratio(bars: Sequence[Bar], j: int, n: int = VOL_N) -> float | None:
    prev = [b.v for b in bars[max(0, j - n):j]]
    avg = sum(prev) / len(prev) if prev else 0
    return round(bars[j].v / avg, 2) if avg > 0 else None


def buy_share(b: Bar) -> float:
    """Share of a candle's volume taken as buying: where the close sits in its range (1 = at the high)."""
    return (b.c - b.l) / (b.h - b.l) if b.h > b.l else 0.5


def volume_control(bars: Sequence[Bar], end: int, n: int = VOL_N) -> dict[str, Any]:
    """Who is in control over the last n candles: volume split by each close's place in its range."""
    seg = bars[max(0, end - n + 1):end + 1]
    tot = sum(b.v for b in seg)
    if tot <= 0:
        return {"control": "NO VOLUME", "buy_pct": None, "candles": len(seg)}
    sh = sum(b.v * buy_share(b) for b in seg) / tot
    return {"control": "BUYERS" if sh >= 0.55 else ("SELLERS" if sh <= 0.45 else "BALANCED"), "buy_pct": round(sh * 100), "candles": len(seg),
            "last_volume_x": _vol_ratio(bars, end)}


def structure_events(bars: Sequence[Bar], piv: Sequence[Pivot], end: int | None = None) -> list[dict[str, Any]]:
    """BOS / CHoCH on the confirmed swings: a close past the last swing high (low). The first break against the current
    structure is a CHoCH (change of character), a break with it a BOS (break of structure). A swing counts from the
    candle after the one that confirmed it, and each swing can be broken once."""
    end = len(bars) - 1 if end is None else end
    order = sorted(piv, key=lambda p: p.i)
    out: list[dict[str, Any]] = []
    trend, hi, lo, n = None, None, None, 0
    for j in range(end + 1):
        while n < len(order) and order[n].i + K <= j - 1:
            p = order[n]
            if p.kind == "H":
                hi = [p, False]
            else:
                lo = [p, False]
            n += 1
        c = bars[j].c
        if hi and not hi[1] and c > hi[0].price:
            out.append({"t": _iso(bars[j]), "i": j, "dir": "UP", "kind": "CHoCH" if trend == "DOWN" else "BOS",
                        "level": hi[0].price, "from_t": _iso(bars[hi[0].i])})
            trend, hi[1] = "UP", True
        if lo and not lo[1] and c < lo[0].price:
            out.append({"t": _iso(bars[j]), "i": j, "dir": "DOWN", "kind": "CHoCH" if trend == "UP" else "BOS",
                        "level": lo[0].price, "from_t": _iso(bars[lo[0].i])})
            trend, lo[1] = "DOWN", True
    return out


def merged_move(bars: Sequence[Bar], j: int, up: bool, piv: Sequence[Pivot]) -> dict[str, Any]:
    """The move into trigger candle j read as ONE candle: from the last swing low (for a long; swing high for a short)
    to j. Open = that swing's price, high / low = the move's extremes, close = j's close, volume = the move's total.
    At most VOL_N candles back."""
    src = [p for p in piv if p.kind == ("L" if up else "H") and p.i < j and p.i + K <= j]
    i0 = src[-1].i if src else j
    if j - i0 > VOL_N:
        i0 = j - VOL_N
    mv = bars[i0:j + 1]
    o = src[-1].price if src and i0 == src[-1].i else mv[0].o
    tot = sum(x.v for x in mv)
    prev = [x.v for x in bars[max(0, i0 - VOL_N):i0]]
    avg = sum(prev) / len(prev) if prev else 0
    prof = volume_profile(mv) if len(mv) >= 2 else None
    return {"from_t": _iso(bars[i0]), "candles": len(mv), "o": o, "h": max(x.h for x in mv), "l": min(x.l for x in mv),
            "poc": round(prof["poc"], 1) if prof else None,
            "c": bars[j].c, "v": tot, "volume_x": round(tot / len(mv) / avg, 2) if avg > 0 and tot > 0 else None,
            "buy_share": sum(x.v * buy_share(x) for x in mv) / tot if tot > 0 else 0.5}


def confirm_entry(bars: Sequence[Bar], j: int, up: bool, level: float | None, events: Sequence[dict[str, Any]],
                  source: str | None = None, piv: Sequence[Pivot] | None = None) -> dict[str, Any]:
    """The checklist on a trigger candle j. Pattern / level say where the plan came from; candle, volume and structure
    must all pass for the entry. With piv, candle and volume read the whole move since the last swing as one candle
    (owner 28 Nov: single candles are too noisy); without it, the trigger candle alone."""
    if piv is not None:
        mv = merged_move(bars, j, up, piv)
        o, h, l, c, vx, bs = mv["o"], mv["h"], mv["l"], mv["c"], mv["volume_x"], mv["buy_share"]
        vol_ok = vx is not None and vx >= MOVE_VOL_X
    else:
        mv = None
        b = bars[j]
        o, h, l, c, vx, bs = b.o, b.h, b.l, b.c, _vol_ratio(bars, j), buy_share(bars[j])
        vol_ok = vx is not None and vx >= VOL_X
    rng = h - l
    body_ok = rng > 0 and abs(c - o) >= BODY_SHARE * rng and ((c > o) if up else (c < o))
    outer_ok = rng > 0 and ((c >= h - OUTER * rng) if up else (c <= l + OUTER * rng))
    past = level is None or ((c > level) if up else (c < level))
    ctrl = (bs >= CONTROL_SHARE) if up else (bs <= 1 - CONTROL_SHARE)
    ev = [e for e in events if e["i"] <= j]
    last = ev[-1] if ev else None
    st_ok = bool(last and last["dir"] == ("UP" if up else "DOWN"))
    checks = {
        "pattern": bool(source and source != "levels"),
        "level": level is not None,
        "candle": bool(body_ok and outer_ok and past),
        "volume": bool(vol_ok and ctrl),
        "structure": st_ok,
    }
    return {**checks, "ok": checks["candle"] and checks["volume"] and checks["structure"], "volume_x": vx,
            "buy_pct": round(bs * 100), "structure_event": (last["kind"] + " " + ("up" if last["dir"] == "UP" else "down")) if last else None,
            "move": None if mv is None else {"from_t": mv["from_t"], "candles": mv["candles"], "o": round(mv["o"], 1), "h": mv["h"], "l": mv["l"], "c": mv["c"], "poc": mv["poc"],
                                              "body_pct": round(abs(c - o) / rng * 100) if rng > 0 else 0}}

# ---------------------------------------------------------------- the whole reading, and the day's replay
def _public(p: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in p.items() if not k.startswith("_")}


def analyze(bars: Sequence[Bar], day: date, upto: int | None = None, ltp: float | None = None, basis: str = "PRIOR_DAY",
            atrs: Sequence[float] | None = None, piv: Sequence[Pivot] | None = None) -> dict[str, Any]:
    end = len(bars) - 1 if upto is None else upto
    atrs = atrs if atrs is not None else atr_series(bars)
    piv = piv if piv is not None else fractal_swings(bars)
    px = bars[end].c if ltp is None else ltp
    found = detect_patterns(bars, atrs, end, piv)
    pats, dead = active_patterns(found, end)
    cp = cpr_levels(bars[:end + 1], day, px)
    kl = key_levels(bars, end, day, atrs, [p for p in piv if p.i + K <= end], px)
    plans = trade_plans(bars, atrs, end, day, px, cp, pats, piv, basis, kl)
    return {"patterns": pats, "invalidated": dead[:5], "cpr": cp, "plans": plans, "key_levels": kl, "_found": found}


FINAL = ("STOPPED_OUT", "T2_HIT", "STRUCTURE_EXIT", "VOLUME_EXIT")


def _track_step(s: dict[str, Any], b: Bar, plan: dict[str, Any], up: bool, events: list,
                confirm: Callable[[], dict[str, Any]] | None = None, struct_now: Sequence[dict[str, Any]] = ()) -> None:
    """One closed candle for one side. s: the side's state; plan: the plan made on the candle before; struct_now: the
    BOS / CHoCH events that happened on this candle. Entry on a confirmed trigger close; T1 / T2 = levels from the fill
    (t1_t2); half the position off at T1; the rest out at T2, at the stop, at the close of a candle that makes a CHoCH
    against the trade, or at the close of a candle back past the POC of the move that triggered it (the fixed-range
    volume check: the break failed). Stop first when one candle touches the stop and a target."""
    side = "LONG" if up else "SHORT"
    st = s["status"]
    if st in FINAL:
        s.clear(); s["status"] = "WAITING_TRIGGER"; st = "WAITING_TRIGGER"
    if st == "WAITING_TRIGGER":
        e = plan.get("entry")
        if e is not None and plan.get("stop_loss") is not None and ((b.c > e) if up else (b.c < e)):
            if (b.c >= plan["target_1"]) if up else (b.c <= plan["target_1"]):  # the close is already past T1: too late
                events.append({"t": _iso(b), "side": side, "event": "MISSED", "price": b.c, "entry": e})
                return
            cf = confirm() if confirm else None
            if cf is not None and not cf["ok"]:  # candle, volume and structure must all agree
                events.append({"t": _iso(b), "side": side, "event": "NOT_CONFIRMED", "price": b.c, "entry": e, "checks": cf})
                return
            stop = plan["stop_loss"]
            if (stop >= b.c) if up else (stop <= b.c):  # the fill is already past the planned stop: no trade
                events.append({"t": _iso(b), "side": side, "event": "MISSED", "price": b.c, "entry": e})
                return
            t1, t2, _ = t1_t2(b.c, up, list(plan.get("cands") or []) + [plan["target_1"], plan["target_2"]])
            poc = ((cf or {}).get("move") or {}).get("poc")
            s.update(status=f"{side}_ACTIVE", entry=e, fill=b.c, stop=stop, t1=round(t1, 1), t2=round(t2, 1),
                     since=_iso(b), source=plan.get("source"), move_poc=poc)
            events.append({"t": _iso(b), "side": side, "event": f"{side}_ACTIVE", "price": b.c, "entry": e, "t1": round(t1, 1), "t2": round(t2, 1),
                           "stop": stop, "move_poc": poc, "checks": cf})
            s["checks"] = cf
        return
    hit_stop = (b.l <= s["stop"]) if up else (b.h >= s["stop"])
    hit1 = (b.h >= s["t1"]) if up else (b.l <= s["t1"])
    hit2 = (b.h >= s["t2"]) if up else (b.l <= s["t2"])
    if hit_stop:
        s["status"] = "STOPPED_OUT"
        events.append({"t": _iso(b), "side": side, "event": "STOPPED_OUT", "price": s["stop"]})
        return
    if hit1 and st != "T1_HIT":
        s["status"] = st = "T1_HIT"
        events.append({"t": _iso(b), "side": side, "event": "T1_HIT", "price": s["t1"]})
    if hit2:
        s["status"] = "T2_HIT"
        events.append({"t": _iso(b), "side": side, "event": "T2_HIT", "price": s["t2"]})
        return
    if any(x["kind"] == "CHoCH" and x["dir"] == ("DOWN" if up else "UP") for x in struct_now):
        s["status"] = "STRUCTURE_EXIT"
        events.append({"t": _iso(b), "side": side, "event": "STRUCTURE_EXIT", "price": b.c, "why": "CHoCH " + ("down" if up else "up")})
        return
    poc = s.get("move_poc")
    if poc is not None and st != "T1_HIT" and ((b.c < poc) if up else (b.c > poc)):
        s["status"] = "VOLUME_EXIT"
        events.append({"t": _iso(b), "side": side, "event": "VOLUME_EXIT", "price": b.c, "why": f"close back past the move's POC {poc:,.0f}"})


def score_trade(active: dict[str, Any], later: Sequence[dict[str, Any]], day_close: float | None) -> dict[str, Any] | None:
    """Points of one plan trade: half at T1 when it was touched, the rest at the final exit (the day's last close if it
    never ended). None while it is still open and the day is not over."""
    up = active["event"] == "LONG_ACTIVE"
    sg = 1 if up else -1
    t1 = next((e for e in later if e["event"] == "T1_HIT"), None)
    fin = next((e for e in later if e["event"] in FINAL), None)
    if fin is None and day_close is None:
        return None
    out_px = fin["price"] if fin else day_close
    how = fin["event"] if fin else "DAY_CLOSE"
    rest = (out_px - active["price"]) * sg
    pts = (0.5 * (t1["price"] - active["price"]) * sg + 0.5 * rest) if t1 else rest
    return {"side": "LONG" if up else "SHORT", "in_t": active["t"], "fill": active["price"], "stop": active.get("stop"),
            "t1": active.get("t1"), "t2": active.get("t2"), "t1_hit": bool(t1), "exit": how, "out_t": fin["t"] if fin else None,
            "out_px": out_px, "pts": round(pts, 1)}


def replay(bars: Sequence[Bar], day: date, basis: str = "PRIOR_DAY", ltp: float | None = None) -> dict[str, Any]:
    """The reading on the last closed candle, plus the day's plan tracking replayed candle by candle (no look-ahead:
    the plan used on candle j was made with the candles closed up to j-1)."""
    if not bars:
        return {"patterns": [], "invalidated": [], "cpr": {}, "plans": None, "track": None, "swings": []}
    atrs = atr_series(bars)
    piv = fractal_swings(bars)
    idx = [i for i, b in enumerate(bars) if _day(b) == day]
    states = {"long": {"status": "WAITING_TRIGGER"}, "short": {"status": "WAITING_TRIGGER"}}
    events: list[dict[str, Any]] = []
    sev = structure_events(bars, piv)
    for j in idx:
        if j == 0:
            continue
        prev = analyze(bars, day, j - 1, None, basis, atrs, [p for p in piv if p.i + K <= j - 1])["plans"]
        for side, up in (("long", True), ("short", False)):
            pl = prev[side]
            _track_step(states[side], bars[j], pl, up, events,
                        lambda pl=pl, up=up, j=j: confirm_entry(bars, j, up, pl.get("entry"), sev, pl.get("source"),
                                                                [p for p in piv if p.i + K <= j]),
                        [e for e in sev if e["i"] == j])
    last = analyze(bars, day, len(bars) - 1, ltp, basis, atrs, piv)
    lo_i = max(0, len(bars) - 1 - LOOKBACK)
    sweeps = detect_sweeps(bars, atrs, day, len(bars) - 1, piv) if idx else []
    return {"patterns": [_public(p) for p in last["patterns"]], "invalidated": [_public(p) for p in last["invalidated"]],
            "cpr": last["cpr"], "plans": last["plans"], "key_levels": last["key_levels"], "sweeps": sweeps,
            "structure": [e for e in sev if e["i"] >= lo_i], "volume": volume_control(bars, len(bars) - 1),
            "track": {"long": states["long"], "short": states["short"], "events": events},
            "swings": [{"t": _iso(bars[p.i]), "kind": "high" if p.kind == "H" else "low", "label": p.label, "price": p.price}
                       for p in piv if p.i >= lo_i]}
