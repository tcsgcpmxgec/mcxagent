"""Signals of the two candle rules, as pure functions of today's CLOSED 15-minute bars (owner, 17 Nov 2026).
They mirror research/rejection_rule.py (X2 W0.3, no target) and research/session_ranges.py (India range, day-extreme
stop, extended targets every 1x range) plus research/candle_exits.py ('lowc' after 3 ATR) bar for bar; a parity check
(research/rulebooks_parity.py) replays all stored sessions through both and compares every trade.

REJECTION  price has moved >= 2 ATR (today's high - low); a candle makes a NEW day low with a lower wick >= 30% of its
           range (LONG setup; SHORT: new day high, upper wick); within the next 4 candles a candle CLOSES above that
           candle's high (SHORT: below its low) -> enter at that close. Entries on candles ending 11:00-22:30.
           Stop: today's low - 1 - REJ_STOP_BUFFER_ATR x ATR (SHORT mirrored). No target: the stop or the 23:15 flatten.
SESSION    India range = high/low of the candles starting before 13:30. The first candle starting 13:30-18:29 that
           CLOSES above the range high -> LONG (below the low -> SHORT), one per side per day.
           Stop: today's low - 1 (SHORT: high + 1), the breakout candle included.
           Extended targets: T(n) = range edge + n x range height. Each time the best price since entry reaches T(n),
           the stop goes to T(n-1) (T(0) = the entry). Exit at the stop or 23:15.
           Candle exit, once the trade has run >= 3 ATR: within 2 candles after a candle made a new day high (SHORT: low),
           a candle closes below the previous candle's low (SHORT: above its high) -> exit at that close.
STRUCTURE  (owner, 18 Nov 2026; book "str") today's swings on 15m candles (a swing high/low = the highest/lowest of
           the 2 candles either side, known 2 candles later). LONG setup: the latest LOWER LOW (a swing low below the
           swing low before it, or the first swing low of the day) and the swing high before it (the lower high). The
           first candle that CLOSES above that lower high (the previous close was not above it) -> LONG at that close.
           SHORT mirrored (latest higher high, a close below the higher low before it). One trade per setup.
           Entries on candles ending 09:30-22:30, not on the day's first candle. Exits (live.py): stop entry -/+ 1.5 ATR;
           T1 = 1 ATR, T2 = the next swing level / day extreme beyond T1 (else 2 ATR), one lot each like CMV; the last
           lot is the runner on CMV's 3 ATR trail; 23:15 flatten. Research: research scratch e1_fasttrail (18 Nov).
           5-MINUTE ADD-ON (owner 18 Nov: the 7936 -> 7848 top was 4 five-minute candles): the same structure rule on
           today's 5m candles, used only when the 15m setup on that side exists and its level is more than
           STR_5M_STRETCH_ATR (3) x ATR15 from the close (a one-way move with no 15m swing near). Late trigger: when the
           setup is confirmed on this close and price is already beyond its level, take it now. Exits as above (ATR15).
           TREND (owner 18 Nov "fix where the rule fails"; failure audit: 24 'wrong way' losers): a 15m entry only with
           CMV's 15m trend, MA20 above MA60 for LONG / below for SHORT. 72 sessions: -2,854 -> +17,519, both halves +;
           MA15/60, 20/80, 30/90 also positive (MA x/40 negative). The 5m add-on is not filtered.
EIA        NOT backtested on MCX. From published crude research (Wen, Indriawan, Lien, Xu, Energy Journal 2023: on EIA
           days the half-hour of the release predicts the later return). EIA report: Wednesday 10:30 New York = 20:00 IST
           in US summer time, 21:00 IST in winter. On the candle that completes the half-hour after the release (two
           15m candles): close above the release candle's open -> LONG, below -> SHORT. Stop: the opposite extreme of
           that half-hour -/+ 1. No target: exit at the stop or 23:15. One per side per day. Holiday weeks are not handled.
ATR = the 14-candle average true range over the continuous 15m series (the same as the research code).
REJ_STOP_BUFFER_ATR (env, default 0.75; owner 18 Nov: more room, REJ trades rarely): the rejection stop sits this many
ATR beyond the day extreme (0 = the original backtested stop, day extreme -/+ 1). 18 Nov: 0.75 survives the 7738 sweep.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from cmv.bars import Bar

REJ_MOVE_ATR = 2.0
REJ_WICK = 0.3
REJ_CONFIRM_BARS = 4
REJ_FIRST, REJ_LAST = time(11, 0), time(22, 30)
SES_B1, SES_B2 = time(13, 30), time(18, 30)
SES_LAST = time(22, 45)
CANDLE_EXIT_ATR = 3.0
NEW_YORK = ZoneInfo("America/New_York")

STR_K = 2
STR_FIRST, STR_LAST = time(9, 30), time(22, 30)
STR_STOP_ATR = 1.5
STR_TRAIL_ATR = 3.0
STR_5M_STRETCH_ATR = 3.0
STR_TREND_FAST, STR_TREND_SLOW = 20, 60   # CMV's 15m trend (MA20 vs MA60 of the continuous 15m closes)


def rej_filter_ok(side: str, day_open: float, dhi: float, dlo: float, close: float, stop: float, atr: float) -> bool:
    """REJ_FILTER=true (owner 20 Nov 2026; default off): take a rejection only when the day has moved REJ_FILTER_MIN_ATR
    (2) to REJ_FILTER_MAX_ATR (4) x ATR AGAINST the trade from today's open (a LONG after a fall of 2-4 ATR from the
    open, a SHORT after a rise of 2-4 ATR) and the stop is at least REJ_FILTER_MIN_RISK_ATR (1) x ATR from the entry
    close. Research scratch, 20 Nov: real MCX 74 sessions +982 -> +919 pts/lot on 38 instead of 72 trades (+24 vs +14
    per trade); PROXY 6 months -65 -> +1,054; PROXY 2021-2026 -7,957 -> -199."""
    if os.getenv("REJ_FILTER", "false").strip().lower() not in ("1", "true", "yes", "on"):
        return True
    if atr <= 0:
        return False
    try:
        lo_k = float(os.getenv("REJ_FILTER_MIN_ATR", "2"))
        hi_k = float(os.getenv("REJ_FILTER_MAX_ATR", "4"))
        risk_k = float(os.getenv("REJ_FILTER_MIN_RISK_ATR", "1"))
    except ValueError:
        lo_k, hi_k, risk_k = 2.0, 4.0, 1.0
    against = ((day_open - dlo) if side == "LONG" else (dhi - day_open)) / atr
    risk = abs(close - stop) / atr
    return lo_k <= against < hi_k and risk >= risk_k


def rej_buffer() -> float:
    try:
        return max(0.0, float(os.getenv("REJ_STOP_BUFFER_ATR", "0.75") or 0))
    except ValueError:
        return 0.0


def rej_breakeven_r() -> float:
    """REJ_BREAKEVEN_R (owner 22 Nov 2026; default 0 = off): once the live price is this many R (R = |entry - first
    stop|) in profit, the REJ stop moves to the entry. Research ~/mcx-research/2026-11-22/rej_exits (33 trades, 10 Aug -
    20 Nov, 1 lot): hold +1,261 pts -> +1,290 at 1R, max drawdown -3,324 -> -2,321 Rs, both halves positive."""
    try:
        return max(0.0, float(os.getenv("REJ_BREAKEVEN_R", "0") or 0))
    except ValueError:
        return 0.0


def breakeven_stop(side: str, entry: float, first_stop: float, stop: float, ltp: float, r: float) -> float | None:
    """The entry as the new stop when the price is >= r x R in profit and the stop is still short of the entry; else None."""
    sg = 1 if side == "LONG" else -1
    risk = abs(entry - first_stop)
    if r <= 0 or risk <= 0 or sg * (entry - stop) <= 0:
        return None
    return entry if sg * (ltp - entry) >= r * risk else None


def atr_series(bars: Sequence[Bar], n: int = 14) -> list[float]:
    out: list[float] = []
    trs: list[float] = []
    for i, b in enumerate(bars):
        pc = bars[i - 1].c if i else b.c
        trs.append(max(b.h - b.l, abs(b.h - pc), abs(b.l - pc)))
        out.append(sum(trs[-n:]) / min(len(trs), n))
    return out


@dataclass(frozen=True, slots=True)
class Signal:
    side: str          # LONG / SHORT
    stop: float        # absolute stop level
    level: float       # the level the close went through
    why: str
    range_h: float = 0.0   # session breakout: the India range height (target step)
    key: Any = None        # structure: start of the swing candle that made the setup (one trade per setup)
    extreme: float = 0.0   # structure: the lower low (LONG) / higher high (SHORT) of the setup


def _ist_time(b: Bar):
    return b.end.time()


def rejection_signals(day: Sequence[Bar], atrs: Sequence[float]) -> list[Signal]:
    """Entry signals on the LAST bar of `day` (today's closed bars, oldest first; atrs aligned with day).
    Order SHORT then LONG, as in the research code; the caller takes the first allowed one."""
    if not day:
        return []
    armed: dict[str, tuple[int, float, str]] = {}
    dhi = dlo = 0.0
    out: list[Signal] = []
    for i, b in enumerate(day):
        if i == 0:
            dhi, dlo = b.h, b.l
        newhi, newlo = b.h > dhi, b.l < dlo
        dhi, dlo = max(dhi, b.h), min(dlo, b.l)
        a, rng = atrs[i], b.h - b.l
        if rng > 0 and newhi and (dhi - dlo) >= REJ_MOVE_ATR * a and (b.h - max(b.o, b.c)) >= REJ_WICK * rng:
            armed["SHORT"] = (i, b.l, f"{b.start:%H:%M} new day high {b.h:.0f}, upper wick {b.h - max(b.o, b.c):.0f} "
                                       f"({(b.h - max(b.o, b.c)) / rng:.0%})")
        if rng > 0 and newlo and (dhi - dlo) >= REJ_MOVE_ATR * a and (min(b.o, b.c) - b.l) >= REJ_WICK * rng:
            armed["LONG"] = (i, b.h, f"{b.start:%H:%M} new day low {b.l:.0f}, lower wick {min(b.o, b.c) - b.l:.0f} "
                                      f"({(min(b.o, b.c) - b.l) / rng:.0%})")
        if newhi and not (armed.get("SHORT") and armed["SHORT"][0] == i):
            armed.pop("SHORT", None)
        if newlo and not (armed.get("LONG") and armed["LONG"][0] == i):
            armed.pop("LONG", None)
        if i != len(day) - 1 or not (REJ_FIRST <= _ist_time(b) <= REJ_LAST):
            continue
        for side in ("SHORT", "LONG"):
            if side in armed and 0 < i - armed[side][0] <= REJ_CONFIRM_BARS:
                lvl = armed[side][1]
                if (side == "SHORT" and b.c < lvl) or (side == "LONG" and b.c > lvl):
                    buf = rej_buffer() * atrs[i]
                    stop = (dlo - 1 - buf) if side == "LONG" else (dhi + 1 + buf)
                    if not rej_filter_ok(side, day[0].o, dhi, dlo, b.c, stop, atrs[i]):
                        continue
                    out.append(Signal(side, stop, lvl, f"rejection: {armed[side][2]}; {b.start:%H:%M} closed {b.c:.0f} "
                                                       f"{'above' if side == 'LONG' else 'below'} {lvl:.0f}"))
    return out


def india_range(day: Sequence[Bar]) -> tuple[float, float] | None:
    ind = [b for b in day if b.start.time() < SES_B1]
    return (max(b.h for b in ind), min(b.l for b in ind)) if ind else None


def session_signals(day: Sequence[Bar]) -> list[Signal]:
    """Breakout signal on the LAST bar of `day`. Order LONG then SHORT, as in the research code."""
    if not day:
        return []
    b = day[-1]
    if not (SES_B1 <= b.start.time() < SES_B2) or _ist_time(b) > SES_LAST:
        return []
    r = india_range(day)
    if r is None:
        return []
    hi, lo = r
    h = hi - lo
    if h <= 0:
        return []
    dhi, dlo = max(x.h for x in day), min(x.l for x in day)
    out = []
    if b.c > hi:
        out.append(Signal("LONG", dlo - 1, hi, f"session breakout: {b.start:%H:%M} closed {b.c:.0f} above the India range "
                                               f"{lo:.0f}-{hi:.0f}", h))
    if b.c < lo:
        out.append(Signal("SHORT", dhi + 1, lo, f"session breakout: {b.start:%H:%M} closed {b.c:.0f} below the India range "
                                                f"{lo:.0f}-{hi:.0f}", h))
    return out


def eia_time(d: date) -> time | None:
    """EIA weekly petroleum report in IST: Wednesday 10:30 New York (20:00 IST in US summer time, 21:00 in winter)."""
    if d.weekday() != 2:
        return None
    return time(20, 0) if datetime(d.year, d.month, d.day, 12, tzinfo=NEW_YORK).dst() else time(21, 0)


def eia_signals(day: Sequence[Bar]) -> list[Signal]:
    """EIA follow-through signal on the LAST bar of `day`: only the candle that completes the half-hour after the release."""
    if not day:
        return []
    b = day[-1]
    d = b.start.date()
    et = eia_time(d)
    if et is None:
        return []
    rel = datetime.combine(d, et, tzinfo=b.start.tzinfo)
    if b.end != rel + timedelta(minutes=30) or _ist_time(b) > SES_LAST:
        return []
    win = [x for x in day if x.start >= rel and x.end <= rel + timedelta(minutes=30)]
    if len(win) != 2:
        return []
    move = b.c - win[0].o
    hi, lo = max(x.h for x in win), min(x.l for x in win)
    head = f"EIA {et:%H:%M}: first half-hour {win[0].o:.0f} -> {b.c:.0f} ({move:+.0f})"
    if move > 0:
        return [Signal("LONG", lo - 1, win[0].o, f"{head}; follow it, stop under the half-hour low {lo:.0f}")]
    if move < 0:
        return [Signal("SHORT", hi + 1, win[0].o, f"{head}; follow it, stop over the half-hour high {hi:.0f}")]
    return []


def ladder_stop(side: str, entry: float, level: float, step: float, best: float, stop: float) -> tuple[float, int]:
    """Extended targets: (new stop, targets reached). Never loosens the stop."""
    sg = 1 if side == "LONG" else -1
    if step <= 0:
        return stop, 0
    n = int(sg * (best - level) // step)
    if n < 1:
        return stop, 0
    lock = entry if n == 1 else level + sg * (n - 1) * step
    return (max(stop, lock) if sg > 0 else min(stop, lock)), n


def candle_exit(day: Sequence[Bar], atrs: Sequence[float], side: str, entry: float, opened_bar_start) -> str:
    """'' or the reason to exit at the LAST bar's close. Bars that start before `opened_bar_start` only count for the
    day-extreme history (as in research/candle_exits.py)."""
    if not day:
        return ""
    sg = 1 if side == "LONG" else -1
    dext = None
    new_at = -9
    best = entry
    for i, b in enumerate(day):
        ext = b.h if sg > 0 else b.l
        isnew = dext is None or sg * (ext - dext) > 0
        dext = ext if dext is None else (max(dext, ext) if sg > 0 else min(dext, ext))
        if isnew:
            new_at = i
        if b.start >= opened_bar_start:
            best = max(best, b.h) if sg > 0 else min(best, b.l)
    i = len(day) - 1
    b = day[-1]
    if b.start < opened_bar_start or sg * (best - entry) < CANDLE_EXIT_ATR * atrs[i]:
        return ""
    if i > 0 and i - new_at <= 2 and i != new_at and (b.c < day[i - 1].l if sg > 0 else b.c > day[i - 1].h):
        return (f"candle exit: new day {'high' if sg > 0 else 'low'} at {day[new_at].start:%H:%M}, then {b.start:%H:%M} "
                f"closed {b.c:.0f} {'below' if sg > 0 else 'above'} the previous candle's "
                f"{'low' if sg > 0 else 'high'} {(day[i - 1].l if sg > 0 else day[i - 1].h):.0f} "
                f"(trade ran {sg * (best - entry):.0f} pts >= {CANDLE_EXIT_ATR:g} ATR)")
    return ""


def rejection_armed(day: Sequence[Bar], atrs: Sequence[float]) -> dict[str, dict]:
    """Rejection setups still waiting for their confirming close after the LAST bar of `day` (same rules as
    rejection_signals): side -> {"level", "candles_left", "why"}."""
    armed: dict[str, tuple[int, float, str]] = {}
    dhi = dlo = 0.0
    for i, b in enumerate(day):
        if i == 0:
            dhi, dlo = b.h, b.l
        newhi, newlo = b.h > dhi, b.l < dlo
        dhi, dlo = max(dhi, b.h), min(dlo, b.l)
        a, rng = atrs[i], b.h - b.l
        if rng > 0 and newhi and (dhi - dlo) >= REJ_MOVE_ATR * a and (b.h - max(b.o, b.c)) >= REJ_WICK * rng:
            armed["SHORT"] = (i, b.l, f"{b.start:%H:%M} new day high {b.h:.0f} with a {b.h - max(b.o, b.c):.0f}-pt upper wick")
        if rng > 0 and newlo and (dhi - dlo) >= REJ_MOVE_ATR * a and (min(b.o, b.c) - b.l) >= REJ_WICK * rng:
            armed["LONG"] = (i, b.h, f"{b.start:%H:%M} new day low {b.l:.0f} with a {min(b.o, b.c) - b.l:.0f}-pt lower wick")
        if newhi and not (armed.get("SHORT") and armed["SHORT"][0] == i):
            armed.pop("SHORT", None)
        if newlo and not (armed.get("LONG") and armed["LONG"][0] == i):
            armed.pop("LONG", None)
    n = len(day) - 1
    out = {}
    for side, (i, lvl, why) in armed.items():
        left = REJ_CONFIRM_BARS - (n - i)
        if left > 0:
            out[side] = {"level": lvl, "candles_left": left, "why": why}
    return out


# ---------------------------------------------------------------- structure break (book "str")
def swings_k(day: Sequence[Bar], k: int = STR_K) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Confirmed swing highs and lows of today's closed candles: (index, price), oldest first."""
    hs, ls = [], []
    for j in range(k, len(day) - k):
        w = day[j - k:j + k + 1]
        if day[j].h == max(x.h for x in w):
            hs.append((j, day[j].h))
        if day[j].l == min(x.l for x in w):
            ls.append((j, day[j].l))
    return hs, ls


def structure_setups(day: Sequence[Bar]) -> dict[str, dict[str, Any]]:
    """The setups waiting now: side -> {level (the close must cross it), extreme, key (swing candle start), why}."""
    hs, ls = swings_k(day)
    out: dict[str, dict[str, Any]] = {}
    if ls:
        j, low = ls[-1]
        lh = [h for h in hs if h[0] < j]
        if (len(ls) == 1 or low < ls[-2][1]) and lh:
            out["LONG"] = {"level": lh[-1][1], "extreme": low, "key": day[j].start,
                           "why": f"lower low {low:.0f} ({day[j].start:%H:%M}) after lower high {lh[-1][1]:.0f} "
                                  f"({day[lh[-1][0]].start:%H:%M})"}
    if hs:
        j, high = hs[-1]
        hl = [x for x in ls if x[0] < j]
        if (len(hs) == 1 or high > hs[-2][1]) and hl:
            out["SHORT"] = {"level": hl[-1][1], "extreme": high, "key": day[j].start,
                            "why": f"higher high {high:.0f} ({day[j].start:%H:%M}) after higher low {hl[-1][1]:.0f} "
                                   f"({day[hl[-1][0]].start:%H:%M})"}
    return out


def structure_signals(day: Sequence[Bar], atrs: Sequence[float], late: bool = False) -> list[Signal]:
    """Entry signals on the LAST bar of `day`: LONG first, then SHORT (as the research code). Signal.stop is the
    1.5 ATR stop from this close; live.py recomputes it from the fill."""
    if len(day) < 2:
        return []
    b, pc, a = day[-1], day[-2].c, atrs[-1]
    if not (STR_FIRST <= _ist_time(b) <= STR_LAST):
        return []
    out = []
    n = len(day) - 1
    for side, st in structure_setups(day).items():
        lvl = st["level"]
        fresh = late and day[n - STR_K].start == st["key"]          # the setup's swing was confirmed on this close
        if (side == "LONG" and b.c > lvl and (pc <= lvl or fresh)) or (side == "SHORT" and b.c < lvl and (pc >= lvl or fresh)):
            sg = 1 if side == "LONG" else -1
            out.append(Signal(side, b.c - sg * STR_STOP_ATR * a, lvl,
                              f"structure break: {st['why']}; {b.start:%H:%M} closed {b.c:.0f} "
                              f"{'above' if sg > 0 else 'below'} {lvl:.0f}", key=st["key"], extreme=st["extreme"]))
    return sorted(out, key=lambda x: 0 if x.side == "LONG" else 1)


def structure_targets(day: Sequence[Bar], side: str, entry: float, atr: float) -> tuple[float, float]:
    """T1 = entry +/- 1 ATR; T2 = the nearest of today's swing highs (LONG) / lows (SHORT) or the day extreme beyond T1,
    else entry +/- 2 ATR (CMV's T2)."""
    sg = 1 if side == "LONG" else -1
    hs, ls = swings_k(day)
    t1 = entry + sg * atr
    if sg > 0:
        lv = sorted({h for _, h in hs} | {max(x.h for x in day)})
        beyond = [x for x in lv if x > t1]
        t2 = beyond[0] if beyond else entry + 2 * atr
    else:
        lv = sorted({x for _, x in ls} | {min(x.l for x in day)}, reverse=True)
        beyond = [x for x in lv if x < t1]
        t2 = beyond[0] if beyond else entry - 2 * atr
    return round(t1, 1), round(t2, 1)


def structure_signals_5m(day5: Sequence[Bar], day15: Sequence[Bar], atr15: float,
                         stretch: float = STR_5M_STRETCH_ATR) -> list[Signal]:
    """5-minute structure breaks on the LAST 5m candle, kept only when the 15m setup on that side exists and its level is
    more than `stretch` x ATR15 from the close (a stretched one-way move). Late trigger on."""
    if len(day5) < 2 or len(day15) < 2 or atr15 <= 0:
        return []
    st15 = structure_setups(day15)
    c = day5[-1].c
    out = []
    for s in structure_signals(day5, [atr15] * len(day5), late=True):
        lv = st15.get(s.side)
        if lv is not None and abs(c - lv["level"]) > stretch * atr15:
            out.append(replace(s, why=f"5m {s.why} (15m level {lv['level']:.0f} is {abs(c - lv['level']) / atr15:.1f} ATR away)"))
    return out


def structure_trend(
    bars: Sequence[Bar],
    fast: int = STR_TREND_FAST,
    slow: int = STR_TREND_SLOW,
    *,
    close_align: bool | None = None,
) -> str | None:
    """'UP' / 'DOWN' from MA fast vs MA slow of the continuous 15m closes (CMV's trend); None without enough history.

    When ``STR_CLOSE_ALIGN=true`` (or ``close_align=True``), also requires the latest close to sit on the trend side
    of MA fast (``close > MA20 > MA60`` for UP, ``close < MA20 < MA60`` for DOWN), eliminating stale-crossover entries.
    """
    if len(bars) < slow:
        return None
    cl = [b.c for b in bars[-slow:]]
    f, s_ = sum(cl[-fast:]) / fast, sum(cl) / slow
    req_close = (
        os.getenv("STR_CLOSE_ALIGN", "false").strip().lower() in ("1", "true", "yes", "on")
        if close_align is None
        else bool(close_align)
    )
    if req_close:
        c = cl[-1]
        return "UP" if c > f > s_ else "DOWN" if c < f < s_ else None
    return "UP" if f > s_ else "DOWN" if f < s_ else None


def structure_5m_booking(day5: Sequence[Bar], day15: Sequence[Bar], side: str, entry: float, extreme: float,
                         atr15: float) -> tuple[float, float, float]:
    """(T1, T2, stop) for a 5-minute str trade (owner 18 Nov: moves in this zone are short and reverse fast).
    T1 = the immediate level in the trade's direction (lowest low / highest high of the last 2 hours of 5m candles,
    the signal candle excluded) when it is >= 0.3 x ATR5 away, else entry -/+ 1 ATR5. T2 = the next 15m level beyond
    T1 (structure_targets), else T1 -/+ 1 ATR5. Stop = 1 pt beyond the 5m swing that made the setup."""
    sg = 1 if side == "LONG" else -1
    a5 = atr_series(list(day5))[-1] if len(day5) > 1 else atr15 / 2
    w = list(day5[-25:-1])
    imm = (max(b.h for b in w) if sg > 0 else min(b.l for b in w)) if w else None
    t1 = imm if imm is not None and sg * (imm - entry) >= 0.3 * a5 else entry + sg * a5
    t2c = [v for v in structure_targets(day15, side, entry, atr15)[1:] if sg * (v - t1) > 0]
    t2 = t2c[0] if t2c else t1 + sg * a5
    return round(t1, 1), round(t2, 1), round(extreme - sg * 1, 1)
