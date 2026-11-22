"""Shared market read for every book (owner 22 Nov 2026): one place that says what the market is doing on the last
closed 15m bar, and which book entries the switches allow. Backtested in the 22 Nov research (real MCX 10 Aug - 20 Nov,
WTI x USDINR proxy year; reports/TA Lib for MCX engines.md and reports/Range and mixed day fixes.md).

Reads (closed 15m bars only, IST sessions):
  AMD      Asia/India box 09:00-13:30, London 13:30-18:30 against it -> expected bias LONG | SHORT | CHOP_EDGES |
           BOTH_BREAKOUT | NEUTRAL (same rules as research/region_amd.py).
  CHOP14   TA-Lib Choppiness Index; above 61.8 = choppy.
  NATR14   TA-Lib normalised ATR, against its median over the previous ~1000 bars (about 20 sessions).
  ADR use  today's range so far / average day range of the previous 14 sessions (needs >= 10).

Switches (env, all OFF by default):
  REJ_AMD=true        REJ: no entry against the AMD bias.
  STR_NATR_GATE=true  STR 15m entries only when NATR14 >= its median.
  CTB_AMD_CHOP=true   CTB: no entry against the AMD bias or on CHOP_EDGES, and none when CHOP14 > 61.8.
  VER_AMD_CHOP=true   VER: same as CTB.
  NY_ADR_GATE=0.8     trend books (SES, STR, CTB, VER) open no new trade from 18:30 IST once the day has used >= this
                      fraction of its average day range (0 = off).
Uses TA-Lib when installed; otherwise the same formulas in plain numpy (tests/test_market_state.py checks both agree).
"""
from __future__ import annotations

import logging
import math
import os
from datetime import datetime, time
from statistics import median
from typing import Any, Sequence

from cmv.bars import Bar, closed, from_rows
from core.freshness import IST_TZ

logger = logging.getLogger(__name__)

try:  # pragma: no cover - depends on the image
    import numpy as _np
    import talib as _talib
except Exception:  # noqa: BLE001
    _talib = None

ASIA_END = time(13, 30)
LONDON_END = time(18, 30)
NY_START = time(18, 30)
HISTORY_DAYS = 45          # 15m history for the NATR median (1000 bars) and the 14-session ADR
NATR_MED_BARS, NATR_MED_MIN = 1000, 200
CHOP_MAX = 61.8
TREND_BOOKS = ("ses", "str", "ctb", "ver", "cmv")


def _on(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes", "on")


def ny_adr_gate() -> float:
    try:
        return max(0.0, float(os.getenv("NY_ADR_GATE", "0") or 0))
    except ValueError:
        return 0.0


def switches() -> dict[str, Any]:
    return {"REJ_AMD": _on("REJ_AMD"), "STR_NATR_GATE": _on("STR_NATR_GATE"), "CTB_AMD_CHOP": _on("CTB_AMD_CHOP"),
            "VER_AMD_CHOP": _on("VER_AMD_CHOP"), "NY_ADR_GATE": ny_adr_gate()}


def _ist(b: Bar) -> datetime:
    return b.start.astimezone(IST_TZ) if b.start.tzinfo else b.start


# ---------------------------------------------------------------- TA-Lib formulas (numpy fallback = same algorithm)
def _tr(h: Sequence[float], l: Sequence[float], c: Sequence[float]) -> list[float]:
    out = [float("nan")]
    for i in range(1, len(c)):
        out.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    return out


def natr(h: Sequence[float], l: Sequence[float], c: Sequence[float], n: int = 14) -> list[float]:
    """TA-Lib NATR: Wilder ATR (seeded with the mean of the first n true ranges, from bar 1) / close * 100."""
    if _talib is not None:
        return [float(x) for x in _talib.NATR(_np.asarray(h, float), _np.asarray(l, float), _np.asarray(c, float), n)]
    tr = _tr(h, l, c); out = [float("nan")] * len(c)
    if len(c) <= n:
        return out
    a = sum(tr[1:n + 1]) / n
    out[n] = a / c[n] * 100 if c[n] else float("nan")
    for i in range(n + 1, len(c)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a / c[i] * 100 if c[i] else float("nan")
    return out


def chop(h: Sequence[float], l: Sequence[float], c: Sequence[float], n: int = 14) -> list[float]:
    """TA-Lib CHOP: 100 * log10(sum of n true ranges / (highest high - lowest low over n)) / log10(n)."""
    if _talib is not None:
        return [float(x) for x in _talib.CHOP(_np.asarray(h, float), _np.asarray(l, float), _np.asarray(c, float), n)]
    tr = _tr(h, l, c); out = [float("nan")] * len(c)
    for i in range(n, len(c)):
        rng = max(h[i - n + 1:i + 1]) - min(l[i - n + 1:i + 1])
        s = sum(tr[i - n + 1:i + 1])
        out[i] = 100 * math.log10(s / rng) / math.log10(n) if rng > 0 and s > 0 else float("nan")
    return out


# ---------------------------------------------------------------- AMD (research/region_amd.py rules)
def amd_state(today: Sequence[Bar]) -> dict[str, Any]:
    asia = [b for b in today if _ist(b).time() < ASIA_END]
    london = [b for b in today if ASIA_END <= _ist(b).time() < LONDON_END]
    cur = _ist(today[-1]).time() if today else time(0, 0)
    session = "ASIA" if cur < ASIA_END else ("LONDON" if cur < LONDON_END else "NY")
    out: dict[str, Any] = {"session": session, "asia_high": None, "asia_low": None, "london_state": "WAITING",
                           "bias": "NEUTRAL", "note": "Asia building range; watch 13:30 London open"}
    if not asia:
        return out
    a_hi, a_lo = max(b.h for b in asia), min(b.l for b in asia)
    out.update(asia_high=a_hi, asia_low=a_lo)
    if not london:
        return out
    swept_hi = any(b.h > a_hi for b in london); swept_lo = any(b.l < a_lo for b in london)
    closed_hi = any(b.c > a_hi for b in london); closed_lo = any(b.c < a_lo for b in london)
    l_end = london[-1].c
    first_hi = next((i for i, b in enumerate(london) if b.h > a_hi), 999)
    first_lo = next((i for i, b in enumerate(london) if b.l < a_lo), 999)
    if swept_hi and swept_lo:
        if first_lo < first_hi and l_end > a_hi:
            st, bias, note = "MANIP_DN_REV_UP", "LONG", f"London swept Asia low {a_lo:.0f}, reversed and broke Asia high {a_hi:.0f}"
        elif first_hi < first_lo and l_end < a_lo:
            st, bias, note = "MANIP_UP_REV_DN", "SHORT", f"London swept Asia high {a_hi:.0f}, reversed and broke Asia low {a_lo:.0f}"
        else:
            st, bias, note = "BOTH_SIDES_SWEEP", "CHOP_EDGES", f"London swept both Asia high {a_hi:.0f} and low {a_lo:.0f}: range edges only"
    elif swept_hi and l_end <= a_hi:
        st, bias, note = "MANIP_UP", "SHORT", f"London went above Asia high {a_hi:.0f} and closed back inside"
    elif swept_lo and l_end >= a_lo:
        st, bias, note = "MANIP_DN", "LONG", f"London went below Asia low {a_lo:.0f} and closed back inside"
    elif closed_hi and l_end > a_hi:
        st, bias, note = "BREAK_UP_HOLD", "LONG", f"London broke and held above Asia high {a_hi:.0f}"
    elif closed_lo and l_end < a_lo:
        st, bias, note = "BREAK_DN_HOLD", "SHORT", f"London broke and held below Asia low {a_lo:.0f}"
    else:
        st, bias, note = "INSIDE_COIL", "BOTH_BREAKOUT", f"London stayed inside the Asia box {a_lo:.0f}-{a_hi:.0f}"
    out.update(london_state=st, bias=bias, note=note)
    return out


# ---------------------------------------------------------------- higher-timeframe view (display + journal only)
def _atr_last(h: Sequence[float], l: Sequence[float], c: Sequence[float], n: int = 14) -> float:
    """simple mean of the last n true ranges (the books' own ATR)"""
    tr = _tr(h, l, c)[-n:]
    tr = [x for x in tr if x == x]
    return sum(tr) / len(tr) if tr else 0.0


def levels_view(by: dict[Any, list[Bar]], days: list[Any], price: float, atr: float) -> dict[str, Any]:
    """Previous day / week / month highs-lows, this week and month so far, month open; where price sits and the nearest
    level above / below in ATR. VIEW ONLY: no book uses it to trade (owner 22 Nov: show and log first, decide on evidence;
    research: walls blocked winners, month direction helped the WTI proxy but not MCX)."""
    d = days[-1]
    prior = days[:-1]
    hl = lambda ks: (max(b.h for k in ks for b in by[k]), min(b.l for k in ks for b in by[k])) if ks else None
    y, w, _ = d.isocalendar()
    from datetime import date as _date, timedelta as _td
    ws = _date.fromisocalendar(y, w, 1)
    m0 = d.replace(day=1); pm0 = (m0 - _td(days=1)).replace(day=1)
    L: dict[str, float] = {}
    for name, ks in (("PD", prior[-1:]), ("PW", [k for k in prior if ws - _td(days=7) <= k < ws]), ("W", [k for k in days if k >= ws]),
                     ("PM", [k for k in prior if pm0 <= k < m0]), ("M", [k for k in days if k >= m0])):
        r = hl(ks)
        if r:
            L[name + "H"], L[name + "L"] = round(r[0], 1), round(r[1], 1)
    month_days = [k for k in days if k >= m0]
    month_open = by[month_days[0]][0].o if month_days else None
    above = sorted((v - price, k, v) for k, v in L.items() if v > price)
    below = sorted((price - v, k, v) for k, v in L.items() if v < price)
    near_up = {"level": above[0][1], "price": above[0][2], "atr": round(above[0][0] / atr, 2) if atr else None} if above else None
    near_dn = {"level": below[0][1], "price": below[0][2], "atr": round(below[0][0] / atr, 2) if atr else None} if below else None
    pw = (L.get("PWH"), L.get("PWL"))
    pos_pw = None if None in pw else ("ABOVE" if price > pw[0] else "BELOW" if price < pw[1] else "INSIDE")
    # shadow range idea: price within 0.25 ATR of a prior-week / prior-month / prior-day extreme -> the fade a range trader
    # would take there (never traded; logged so its outcome can be checked)
    idea = None
    for k in ("PMH", "PML", "PWH", "PWL", "PDH", "PDL"):
        v = L.get(k)
        if v is None or not atr:
            continue
        if abs(price - v) <= 0.25 * atr:
            side = "SHORT" if k.endswith("H") else "LONG"
            mid = (L[k[:-1] + "H"] + L[k[:-1] + "L"]) / 2
            stop = v + atr * 0.5 if side == "SHORT" else v - atr * 0.5
            idea = {"side": side, "at": k, "level": v, "stop": round(stop, 1), "target": round(mid, 1),
                    "note": f"price {price:.0f} at {k} {v:.0f}: a range trade would {'SELL' if side == 'SHORT' else 'BUY'} here, "
                            f"stop {stop:.0f}, target {k[:-1]} middle {mid:.0f} (shadow only, not traded)"}
            break
    return {"levels": L, "month_open": round(month_open, 1) if month_open else None,
            "month_dir": None if month_open is None else ("UP" if price > month_open else "DOWN"),
            "vs_prev_week": pos_pw, "near_above": near_up, "near_below": near_dn, "range_idea": idea}


# ---------------------------------------------------------------- snapshot on a list of closed 15m bars
def snapshot(bars: Sequence[Bar]) -> dict[str, Any]:
    """Market read on the LAST bar of `bars` (all closed, oldest first)."""
    if not bars:
        return {"ok": False, "reason": "no closed 15m bars"}
    h = [b.h for b in bars]; l = [b.l for b in bars]; c = [b.c for b in bars]
    nt = natr(h, l, c, 14); ch = chop(h, l, c, 14)
    prev = [x for x in nt[max(0, len(nt) - 1 - NATR_MED_BARS):len(nt) - 1] if x == x]
    nmed = median(prev) if len(prev) >= NATR_MED_MIN else None
    by: dict[Any, list[Bar]] = {}
    for b in bars:
        by.setdefault(_ist(b).date(), []).append(b)
    days = sorted(by); d = days[-1]; today = by[d]
    prior = [max(x.h for x in by[k]) - min(x.l for x in by[k]) for k in days[:-1]]
    adr = sum(prior[-14:]) / len(prior[-14:]) if len(prior) >= 10 else None
    used = (max(b.h for b in today) - min(b.l for b in today)) / adr if adr else None
    amd = amd_state(today)
    last = bars[-1]
    ctx = levels_view(by, days, last.c, _atr_last(h, l, c))
    if ctx.get("range_idea"):   # research 22 Nov: only ideas WITH the day's direction so far were positive (MCX +62/day, proxy +19)
        up = last.c > today[0].o
        ctx["range_idea"]["with_day"] = (ctx["range_idea"]["side"] == "LONG") == up
        ctx["range_idea"]["note"] += " | with the day's direction" if ctx["range_idea"]["with_day"] else " | against the day's direction (tested negative)"
    return {"ok": True, "bar_end": last.end.isoformat(), "close": last.c, **amd, **ctx,
            "chop14": round(ch[-1], 1) if ch[-1] == ch[-1] else None,
            "natr14": round(nt[-1], 4) if nt[-1] == nt[-1] else None, "natr_median": round(nmed, 4) if nmed else None,
            "adr14": round(adr, 1) if adr else None, "day_range": round(max(b.h for b in today) - min(b.l for b in today), 1),
            "adr_used": round(used, 2) if used is not None else None, "talib": _talib is not None}


def check(book: str, side: str, snap: dict[str, Any] | None, now: datetime, *, chart: str = "15m") -> tuple[bool, str]:
    """(allowed, reason). Fails OPEN on missing data (the book's own rules stay as they were) and says so."""
    book = book.lower()
    sw = switches()
    if not snap or not snap.get("ok"):
        return True, "market read unavailable: book rules only"
    bias = snap.get("bias", "NEUTRAL")
    against = bias in ("LONG", "SHORT") and bias != side
    ch = snap.get("chop14")
    t = now.astimezone(IST_TZ).time()
    if book == "rej" and sw["REJ_AMD"] and against:
        return False, f"REJ_AMD: AMD bias {bias} ({snap.get('london_state')}) is against {side}"
    if book == "str" and sw["STR_NATR_GATE"] and chart == "15m":
        n, m = snap.get("natr14"), snap.get("natr_median")
        if n is not None and m is not None and n < m:
            return False, f"STR_NATR_GATE: NATR14 {n:.3f} below its 20-session median {m:.3f} (quiet tape)"
    if (book == "ctb" and sw["CTB_AMD_CHOP"]) or (book == "ver" and sw["VER_AMD_CHOP"]):
        tag = "CTB_AMD_CHOP" if book == "ctb" else "VER_AMD_CHOP"
        if against or bias == "CHOP_EDGES":
            return False, f"{tag}: AMD bias {bias} ({snap.get('london_state')}) blocks {side}"
        if ch is not None and ch > CHOP_MAX:
            return False, f"{tag}: CHOP14 {ch:.1f} > {CHOP_MAX} (choppy)"
    x = sw["NY_ADR_GATE"]
    if x > 0 and book in TREND_BOOKS and t >= NY_START and chart != "5m":
        u = snap.get("adr_used")
        if u is not None and u >= x:
            return False, f"NY_ADR_GATE: day used {u:.2f}x its average range (>= {x:g}) before this NY entry"
    return True, "allowed"


class MarketState:
    """One cached read per closed 15m bar, shared by all books on the LiveEngineRunner."""

    def __init__(self, owner: Any) -> None:
        self.o = owner
        self._cache: dict[str, tuple[Any, dict[str, Any]]] = {}
        self.skips: list[dict[str, Any]] = []   # entries a market switch skipped (dashboard: chart + cards)

    def get(self, sym: str, pair: Any, now: datetime) -> dict[str, Any] | None:
        try:
            rows = self.o._candles(sym, pair.m1.instrument_token, "15minute", HISTORY_DAYS)
            bars = closed(from_rows(rows, 15), now)
            if not bars:
                return None
            key = bars[-1].end
            hit = self._cache.get(sym)
            if hit and hit[0] == key:
                return hit[1]
            snap = snapshot(bars)
            self._cache[sym] = (key, snap)
            if snap.get("range_idea"):
                try:
                    self.o.journal.record({"event": "SHADOW_RANGE_IDEA", "symbol": sym, "bar_end": snap.get("bar_end"),
                                           **snap["range_idea"], "bias": snap.get("bias"), "adr_used": snap.get("adr_used")})
                except Exception:  # noqa: BLE001
                    pass
            return snap
        except Exception as exc:  # noqa: BLE001 - the market read must never stop a book
            logger.warning("market state failed: %s", exc)
            return None

    def gate(self, book: str, sym: str, pair: Any, side: str, now: datetime, *, chart: str = "15m") -> tuple[bool, str]:
        snap = self.get(sym, pair, now)
        if not any(v for v in switches().values()):
            ok, why = True, "no market switches on"
        else:
            ok, why = check(book, side, snap, now, chart=chart)
        if ok and snap and snap.get("ok"):   # view only: tag the entry with the higher-timeframe context (for later review)
            md = snap.get("month_dir")
            try:
                self.o.journal.record({"event": "MARKET_CONTEXT", "book": book.upper(), "symbol": sym, "side": side, "chart": chart,
                                       "month_dir": md, "vs_month": None if md is None else ("WITH" if (md == "UP") == (side == "LONG") else "AGAINST"),
                                       "vs_prev_week": snap.get("vs_prev_week"), "near_above": snap.get("near_above"),
                                       "near_below": snap.get("near_below"), "bias": snap.get("bias"), "adr_used": snap.get("adr_used")})
            except Exception:  # noqa: BLE001
                pass
        if not ok:
            ist = now.astimezone(IST_TZ)
            key = (book.lower(), side, (snap or {}).get("bar_end"), chart)
            if not any(k.get("_key") == key for k in self.skips[-50:]):
                self.skips.append({"_key": key, "day": ist.date().isoformat(), "t": ist.isoformat(), "book": book.upper(),
                                   "side": side, "chart": chart, "reason": why})
                self.skips = self.skips[-300:]
            try:
                self.o.journal.record({"event": "MARKET_GATE", "book": book.upper(), "symbol": sym, "side": side,
                                       "reason": why, "snapshot": snap})
            except Exception:  # noqa: BLE001
                pass
        return ok, why


def now_matrix(snap: dict[str, Any] | None, now: datetime) -> dict[str, dict[str, Any]]:
    """For the dashboard: would each book be allowed to enter LONG / SHORT right now?"""
    out: dict[str, dict[str, Any]] = {}
    for b in ("rej", "ses", "str", "ctb", "ver"):
        out[b.upper()] = {sd: dict(zip(("ok", "why"), check(b, sd, snap, now))) for sd in ("LONG", "SHORT")}
    return out


def for_owner(owner: Any) -> MarketState:
    ms = getattr(owner, "market_state", None)
    if not isinstance(ms, MarketState):
        ms = MarketState(owner)
        try:
            owner.market_state = ms
        except Exception:  # noqa: BLE001
            pass
    return ms
