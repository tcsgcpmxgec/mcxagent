"""Chart patterns, prior-day vs live-session CPR and long / short trade plans for the Rule books chart.

Research branch, display only: nothing here places, sizes or exits a trade, and no engine reads it.
Pure functions on candles (cmv.bars.Bar); the caller fetches the candles (Kite) and passes them in.

Swings    2-candle fractals (k=2) on CLOSED candles, labelled HH / LH / HL / LL against the previous swing of the same kind.
          The forming candle never confirms a swing (no repainting); it only gives the live price.
Patterns  found on the alternating swing list (high, low, high, ...), every size measured in the candle size's ATR(14):
          double top / bottom, head & shoulders and inverse, V-bottom, bull / bear flag, ascending / descending /
          symmetrical triangle, rising / falling wedge, cup & handle.
          status FORMING -> BREAKOUT_CONFIRMED (a candle CLOSES past the neckline / boundary) -> TARGET_REACHED
          (T1 touched); INVALIDATED when a candle closes past the invalidation price.
          Measured targets: T1 = breakout level +/- 1.0 x pattern height, T2 = +/- 1.618 x height.
CPR       prior session CPR (from the previous trading day's H/L/C) and live session CPR (from the running H/L/C of the
          day shown; at the close it is the next session's CPR). Width NARROW / NORMAL / WIDE against the median width of
          up to 10 earlier sessions; price ABOVE / INSIDE / BELOW each CPR.
Plans     LONG: a candle close above the immediate resistance (or a forming bullish pattern's neckline) -> entry;
          SHORT mirror. Stop / targets from the pattern when one is used, else from the levels, else 1R / 2R.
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
MIN_GAP_ATR = 0.5     # plan stop / targets at least 0.5 ATR from the entry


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
            "_last_i": max(i for i, _ in verts), "_up": up}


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
                    up_l, lo_l, st, last = f
                    conf = 0.4 + 0.3 * min(1, pole / (6 * at)) + 0.2 * min(1, (last - t.i) / 6)
                    inv = t.price - 0.5 * pole if bull else t.price + 0.5 * pole
                    out.append(_pattern(bars, "Bull Flag" if bull else "Bear Flag", "BULLISH" if bull else "BEARISH", conf,
                                        [(o.i, o.price), (t.i, t.price)], st, up_l if bull else lo_l, t.i,
                                        lo_l if bull else up_l, pole, inv, end))
    # ---- triangles and wedges on the last 4..6 alternating swings ending at each swing
    for q in range(3, len(P)):
        best = None
        for w in (6, 5, 4):
            if q - w + 1 < 0:
                continue
            r = _converging(bars, P[q - w + 1:q + 1], atrs, end)
            if r:
                best = r
                break
        if best:
            out.append(best)
    return out


def _flag(bars: Sequence[Bar], ti: int, end: int, bull: bool, pole: float, at: float):
    """The flag channel after the pole top `ti`; returns (upper, lower, state, last index of the channel) or None."""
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
            return up_l, lo_l, st, e
        best = (up_l, lo_l, {"status": "FORMING", "break_i": None, "up": bull}, e)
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


def active_patterns(found: Sequence[dict[str, Any]], end: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The latest pattern of each name inside the recent window (patterns, invalidated)."""
    latest: dict[str, dict[str, Any]] = {}
    for p in found:
        if p["_last_i"] < end - RECENT:
            continue
        old = latest.get(p["pattern_name"])
        if old is None or p["_last_i"] > old["_last_i"] or (p["_last_i"] == old["_last_i"] and p["confidence"] > old["confidence"]):
            latest[p["pattern_name"]] = p
    rank = {"BREAKOUT_CONFIRMED": 0, "FORMING": 1, "TARGET_REACHED": 2, "INVALIDATED": 3}
    keep = sorted(latest.values(), key=lambda p: (rank[p["status"]], -p["confidence"], -p["_last_i"]))
    return [p for p in keep if p["status"] != "INVALIDATED"], [p for p in keep if p["status"] == "INVALIDATED"]


# ---------------------------------------------------------------- CPR
def cpr(h: float, l: float, c: float) -> dict[str, float]:
    pp, bc = (h + l + c) / 3, (h + l) / 2
    tc = 2 * pp - bc
    tc, bc = max(tc, bc), min(tc, bc)
    return {"tc": tc, "pp": pp, "bc": bc, "ph": h, "pl": l, "width": tc - bc, "width_pct": (tc - bc) / pp * 100 if pp else 0.0}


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
    if today:
        c = cpr(today["h"], today["l"], today["c"])
        out.update({f"live_{k}": round(c[k], 1) for k in ("tc", "pp", "bc", "ph", "pl")})
        out.update(live_from_day=today["day"].isoformat(), live_width_pct=round(c["width_pct"], 3),
                   live_width_class=_width_class(c["width_pct"], widths + ([out["prev_width_pct"]] if before else [])),
                   live_position=_where(ltp, c))
    return out


# ---------------------------------------------------------------- trade plans
def _levels(bars: Sequence[Bar], end: int, day: date, cp: dict[str, Any], basis: str, piv: Sequence[Pivot],
            pats: Sequence[dict[str, Any]], at: float) -> list[tuple[float, str]]:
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
                pats: Sequence[dict[str, Any]], piv: Sequence[Pivot], basis: str = "PRIOR_DAY") -> dict[str, Any]:
    if basis == "PRIOR_DAY" and cp.get("prev_pp") is None:
        basis = "SESSION"
    at = atrs[end] or 1.0
    lv = _levels(bars, end, day, cp, basis, piv, pats, at)
    above = [x for x in lv if x[0] > ltp]
    below = [x for x in lv if x[0] < ltp][::-1]
    imm_r, imm_s = (above[0] if above else None), (below[0] if below else None)

    def plan(up: bool) -> dict[str, Any]:
        cand = [p for p in pats if p["status"] == "FORMING" and p["_up"] is up and p["neckline_or_boundary"] is not None
                and ((p["neckline_or_boundary"] > ltp) if up else (p["neckline_or_boundary"] < ltp))
                and abs(p["neckline_or_boundary"] - ltp) <= 3 * at]
        cand.sort(key=lambda p: -p["confidence"])
        out: dict[str, Any] = {"side": "LONG" if up else "SHORT", "immediate_support": imm_s and imm_s[0],
                               "immediate_resistance": imm_r and imm_r[0],
                               "immediate_support_name": imm_s and imm_s[1], "immediate_resistance_name": imm_r and imm_r[1]}
        if up:
            out["resistances"] = [{"price": p, "name": n} for p, n in above[:5]]
        else:
            out["supports"] = [{"price": p, "name": n} for p, n in below[:5]]
        if cand:
            p = cand[0]
            entry, t1, t2, stop = p["neckline_or_boundary"], p["measured_target_1"], p["measured_target_2"], p["invalidation_price"]
            src = p["pattern_name"]
            if (up and stop >= entry) or (not up and stop <= entry):
                stop = (entry - at) if up else (entry + at)
            ts = "pattern"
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
            nxt = [x[0] for x in (above if up else below) if (x[0] >= entry + gap if up else x[0] <= entry - gap)]
            risk = abs(entry - stop)
            t1 = nxt[0] if nxt else entry + (1 if up else -1) * risk
            t2 = nxt[1] if len(nxt) > 1 else t1 + (1 if up else -1) * risk
            ts = "levels" if len(nxt) > 1 else ("levels + R" if nxt else "1R / 2R")
        risk = abs(entry - stop)
        out.update(entry=_r(entry), target_1=_r(t1), target_2=_r(t2), stop_loss=_r(stop), source=src, target_source=ts,
                   trigger=f"{'close above' if up else 'close below'} {entry:,.0f}",
                   risk_pts=_r(risk), rr_t1=round(abs(t1 - entry) / risk, 2) if risk else None)
        return out

    return {"basis": basis, "basis_label": "Prior-day CPR" if basis == "PRIOR_DAY" else "Recalculated session CPR",
            "ltp": _r(ltp), "atr": _r(at), "levels": [{"price": p, "name": n} for p, n in lv],
            "long": plan(True), "short": plan(False)}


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
    plans = trade_plans(bars, atrs, end, day, px, cp, pats, piv, basis)
    return {"patterns": pats, "invalidated": dead[:5], "cpr": cp, "plans": plans, "_found": found}


def _track_step(s: dict[str, Any], b: Bar, plan: dict[str, Any], up: bool, events: list) -> None:
    """One closed candle for one side. s: {status, entry, stop, t1, t2, since}; plan: the plan made on the candle before."""
    side = "LONG" if up else "SHORT"
    st = s["status"]
    if st in ("STOPPED_OUT", "T2_HIT"):
        s.clear(); s["status"] = "WAITING_TRIGGER"; st = "WAITING_TRIGGER"
    if st == "WAITING_TRIGGER":
        e = plan.get("entry")
        if e is not None and plan.get("stop_loss") is not None and ((b.c > e) if up else (b.c < e)):
            if (b.c >= plan["target_1"]) if up else (b.c <= plan["target_1"]):  # the close is already past T1: too late
                events.append({"t": _iso(b), "side": side, "event": "MISSED", "price": b.c, "entry": e})
                return
            s.update(status=f"{side}_ACTIVE", entry=e, stop=plan["stop_loss"], t1=plan["target_1"], t2=plan["target_2"],
                     since=_iso(b), source=plan.get("source"))
            events.append({"t": _iso(b), "side": side, "event": f"{side}_ACTIVE", "price": b.c, "entry": e})
        return
    hit_stop = (b.l <= s["stop"]) if up else (b.h >= s["stop"])
    hit1 = (b.h >= s["t1"]) if up else (b.l <= s["t1"])
    hit2 = (b.h >= s["t2"]) if up else (b.l <= s["t2"])
    if hit_stop:  # stop first when one candle touches both
        s["status"] = "STOPPED_OUT"
        events.append({"t": _iso(b), "side": side, "event": "STOPPED_OUT", "price": s["stop"]})
    elif hit2:
        if st != "T1_HIT":
            events.append({"t": _iso(b), "side": side, "event": "T1_HIT", "price": s["t1"]})
        s["status"] = "T2_HIT"
        events.append({"t": _iso(b), "side": side, "event": "T2_HIT", "price": s["t2"]})
    elif hit1 and st != "T1_HIT":
        s["status"] = "T1_HIT"
        events.append({"t": _iso(b), "side": side, "event": "T1_HIT", "price": s["t1"]})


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
    for j in idx:
        if j == 0:
            continue
        prev = analyze(bars, day, j - 1, None, basis, atrs, [p for p in piv if p.i + K <= j - 1])["plans"]
        _track_step(states["long"], bars[j], prev["long"], True, events)
        _track_step(states["short"], bars[j], prev["short"], False, events)
    last = analyze(bars, day, len(bars) - 1, ltp, basis, atrs, piv)
    lo_i = max(0, len(bars) - 1 - LOOKBACK)
    return {"patterns": [_public(p) for p in last["patterns"]], "invalidated": [_public(p) for p in last["invalidated"]],
            "cpr": last["cpr"], "plans": last["plans"], "track": {"long": states["long"], "short": states["short"], "events": events},
            "swings": [{"t": _iso(bars[p.i]), "kind": "high" if p.kind == "H" else "low", "label": p.label, "price": p.price}
                       for p in piv if p.i >= lo_i]}
