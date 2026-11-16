"""Multi-timeframe structure decision (ENGINE_STRATEGY=mtf). Pure functions on CLOSED 5-minute bars; no lookahead.

Same rules as research/mtf_study.py --confirm (fixed 2026-11-16, before its first run):
  * 15m / 1h / 2h / 3h candles from closed 5-minute bars, anchored at the 09:00 session open; only complete candles
  * structure per 1h/2h/3h: last two fractal swing highs AND lows rising = UP, falling = DOWN, else RANGE
  * bias UP if >= 2 of 1h/2h/3h UP and none DOWN; DOWN mirrored; else MIXED. BUY needs UP/MIXED, SELL DOWN/MIXED
  * zones: 1h/2h/3h swings, prior-day high/low/close, today's high/low and first hour high/low; merged within
    0.5 x ATR15 (14-period ATR of 15m candles)
  * SETUP candle (15m): tests the nearest support zone (low within 0.25 ATR15 of it) and closes above it in the upper
    half -> armed BUY (REJECTION, or BREAK_RETEST when a recent candle broke up through that zone); SELL mirrored
  * CONFIRM candle = the next 15m candle closes beyond the setup candle's high (BUY) / low (SELL) -> entry at its close
  * stop beyond the zone and the setup candle by 0.25 ATR15, at least 1 x ATR15; no trade if over 2.5 x ATR15
  * expected profit = the next zone in the trade direction (NOT a target); needs >= 1 x ATR15 of room or no zone
  * decisions between 10:00 and 23:00 IST (both setup and confirm candle closes)
Exits are not decided here: core.trade_manager (TRAIL_MODE=mtf) manages the open trade with no fixed target.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from core.freshness import IST_TZ, parse_timestamp

HTF: Final[tuple[int, ...]] = (60, 120, 180)
LOOKBACK: Final[int] = 30
NEAR_ATR: Final[float] = 0.25
MERGE_ATR: Final[float] = 0.5
STOP_BUF_ATR: Final[float] = 0.25
MIN_STOP_ATR: Final[float] = 1.0
MAX_STOP_ATR: Final[float] = 2.5
MIN_ROOM_ATR: Final[float] = 1.0
FIRST_DECISION: Final[time] = time(10, 0)
LAST_DECISION: Final[time] = time(23, 0)
SESSION_OPEN: Final[time] = time(9, 0)


@dataclass(frozen=True, slots=True)
class Candle:
    start: datetime
    end: datetime
    o: float
    h: float
    l: float
    c: float


@dataclass(frozen=True, slots=True)
class MtfDecision:
    side: str | None            # LONG / SHORT, or None
    reason: str                 # human-readable reason card (or why not)
    entry: float = 0.0
    stop: float = 0.0
    expected: float | None = None
    setup: str = ""
    bias: str = ""
    structure: str = ""         # "1h/2h/3h" states, e.g. "UP/RANGE/UP"
    atr15: float = 0.0
    zone: tuple[float, float] | None = None


def _ts(r: dict[str, Any]) -> datetime | None:
    t = r.get("timestamp", r.get("date"))
    if isinstance(t, datetime):
        return t if t.tzinfo else t.replace(tzinfo=IST_TZ)
    return parse_timestamp(t)


def candles(rows: list[dict[str, Any]], minutes: int, now: datetime | None = None) -> list[Candle]:
    """Candles of `minutes` from 5-minute rows of ONE session, anchored at 09:00. Only complete candles when `now`
    is given (a candle is complete once its end time has passed)."""
    if not rows:
        return []
    first = _ts(rows[0]).astimezone(IST_TZ)
    anchor = datetime.combine(first.date(), SESSION_OPEN, tzinfo=IST_TZ)
    buckets: dict[int, list[tuple[datetime, dict[str, Any]]]] = {}
    for r in rows:
        t = _ts(r).astimezone(IST_TZ)
        k = int((t - anchor) // timedelta(minutes=minutes))
        if k >= 0:
            buckets.setdefault(k, []).append((t, r))
    out = []
    for k in sorted(buckets):
        grp = buckets[k]
        start = anchor + timedelta(minutes=minutes * k)
        end = grp[-1][0] + timedelta(minutes=5)
        if now is not None and start + timedelta(minutes=minutes) > now:
            continue
        rs = [r for _, r in grp]
        out.append(Candle(start, end, float(rs[0]["open"]), max(float(r["high"]) for r in rs),
                          min(float(r["low"]) for r in rs), float(rs[-1]["close"])))
    return out


def swings(bars: list[Candle]) -> tuple[list[float], list[float]]:
    hs, ls = [], []
    for i in range(1, len(bars) - 1):
        if bars[i].h > bars[i - 1].h and bars[i].h >= bars[i + 1].h:
            hs.append(bars[i].h)
        if bars[i].l < bars[i - 1].l and bars[i].l <= bars[i + 1].l:
            ls.append(bars[i].l)
    return hs, ls


def structure(bars: list[Candle]) -> str:
    hs, ls = swings(bars[-LOOKBACK:])
    if len(hs) < 2 or len(ls) < 2:
        return "RANGE"
    if hs[-1] > hs[-2] and ls[-1] > ls[-2]:
        return "UP"
    if hs[-1] < hs[-2] and ls[-1] < ls[-2]:
        return "DOWN"
    return "RANGE"


def merge(prices: list[float], gap: float) -> list[tuple[float, float]]:
    zs: list[list[float]] = []
    for p in sorted(prices):
        if zs and p - zs[-1][0] <= gap:
            zs[-1].append(p)
        else:
            zs.append([p])
    return [(min(z), max(z)) for z in zs]


def atr(bars: list[Candle], n: int = 14) -> float:
    if len(bars) < n + 1:
        return 0.0
    trs = [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(bars[-n - 1:-1], bars[-n:])]
    return sum(trs) / len(trs)


@dataclass(frozen=True, slots=True)
class _Setup:
    setup: str
    side: str
    zone: tuple[float, float]
    candle: Candle
    atr15: float
    states: tuple[str, ...]
    bias: str
    expected: float | None


def _setup_at(k: int, b15: list[Candle], m15_before: list[Candle], htf_before: dict[int, list[Candle]],
              htf_today: dict[int, list[Candle]], prior_hlc: tuple[float, float, float]) -> _Setup | None:
    bar = b15[k]
    a = atr(m15_before + b15[: k + 1])
    if a <= 0:
        return None
    states, done = [], {}
    for m in HTF:
        d = htf_before[m] + [c for c in htf_today[m] if c.start + timedelta(minutes=m) <= bar.end]
        done[m] = d
        states.append(structure(d))
    ups, downs = states.count("UP"), states.count("DOWN")
    bias = "UP" if ups >= 2 and downs == 0 else ("DOWN" if downs >= 2 and ups == 0 else "MIXED")
    prices = list(prior_hlc)
    for m in HTF:
        hs, ls = swings(done[m][-LOOKBACK:])
        prices += hs + ls
    before = b15[:k]
    if before:
        prices += [max(b.h for b in before), min(b.l for b in before)]
        first_hour = [b for b in before if b.start < before[0].start + timedelta(hours=1)]
        prices += [max(b.h for b in first_hour), min(b.l for b in first_hour)]
    zones = merge(prices, MERGE_ATR * a)
    near = NEAR_ATR * a
    rng = bar.h - bar.l
    if rng <= 0:
        return None
    pos = (bar.c - bar.l) / rng
    sup = sorted((z for z in zones if z[1] < bar.c), key=lambda z: bar.c - z[1])
    res = sorted((z for z in zones if z[0] > bar.c), key=lambda z: z[0] - bar.c)
    prev4 = b15[max(0, k - 4): k]
    prevall = b15[max(0, k - 5): k]
    if bias in ("UP", "MIXED") and sup and pos >= 0.5 and bar.l <= sup[0][1] + near:
        z = sup[0]
        broke = any(prevall[j].c > z[1] and prevall[j - 1].c <= z[1] for j in range(1, len(prevall)))
        return _Setup("BREAK_RETEST" if broke and prev4 else "REJECTION", "LONG", z, bar, a, tuple(states), bias,
                      res[0][0] if res else None)
    if bias in ("DOWN", "MIXED") and res and pos <= 0.5 and bar.h >= res[0][0] - near:
        z = res[0]
        broke = any(prevall[j].c < z[0] and prevall[j - 1].c >= z[0] for j in range(1, len(prevall)))
        return _Setup("BREAK_RETEST" if broke and prev4 else "REJECTION", "SHORT", z, bar, a, tuple(states), bias,
                      sup[0][1] if sup else None)
    return None


def _in_window(t: datetime) -> bool:
    return FIRST_DECISION <= t.astimezone(IST_TZ).time() <= LAST_DECISION


def decide(rows: list[dict[str, Any]], now: datetime) -> MtfDecision:
    """Decision at `now` from closed 5-minute rows (several sessions, one contract, ascending).

    A signal exists only on the 5 minutes after a 15-minute candle closes, when that candle confirms a setup on the
    candle before it."""
    by_day: dict[date, list[dict[str, Any]]] = {}
    for r in rows:
        t = _ts(r)
        if t is not None and t + timedelta(minutes=5) <= now:
            by_day.setdefault(t.astimezone(IST_TZ).date(), []).append(r)
    days = sorted(by_day)
    if len(days) < 2:
        return MtfDecision(None, "mtf: needs a previous session")
    today_rows, prior_rows = by_day[days[-1]], by_day[days[-2]]
    prior_hlc = (max(float(r["high"]) for r in prior_rows), min(float(r["low"]) for r in prior_rows),
                 float(prior_rows[-1]["close"]))
    m15_before = [c for d in days[:-1] for c in candles(by_day[d], 15)]
    htf_before = {m: [c for d in days[:-1] for c in candles(by_day[d], m)] for m in HTF}
    b15 = candles(today_rows, 15, now)
    htf_today = {m: candles(today_rows, m, now) for m in HTF}
    if len(b15) < 2:
        return MtfDecision(None, "mtf: waiting for 15-minute candles")
    k = len(b15) - 1
    conf = b15[k]
    if now - conf.end >= timedelta(minutes=5) or conf.start + timedelta(minutes=15) > now:
        return MtfDecision(None, f"mtf: next decision at the {(conf.start + timedelta(minutes=30)).astimezone(IST_TZ):%H:%M} 15-minute close")
    if not (_in_window(conf.end) and _in_window(b15[k - 1].end)):
        return MtfDecision(None, "mtf: outside the 10:00-23:00 decision window")
    s = _setup_at(k - 1, b15, m15_before, htf_before, htf_today, prior_hlc)
    if s is None:
        return MtfDecision(None, "mtf: no setup on the previous 15-minute candle")
    zone_txt = f"{s.zone[0]:.0f}-{s.zone[1]:.0f}"
    base = (f"{'/'.join(s.states)} (1h/2h/3h) bias {s.bias}; {s.candle.start.astimezone(IST_TZ):%H:%M} 15m candle "
            f"{'held support' if s.side == 'LONG' else 'rejected resistance'} {zone_txt} ({s.setup})")
    ok = conf.c > s.candle.h if s.side == "LONG" else conf.c < s.candle.l
    if not ok:
        return MtfDecision(None, f"mtf: {base}; not confirmed (close {conf.c:.0f} vs "
                                 f"{'high ' + format(s.candle.h, '.0f') if s.side == 'LONG' else 'low ' + format(s.candle.l, '.0f')})")
    e, a = conf.c, s.atr15
    if s.side == "LONG":
        stop = min(min(s.zone[0], s.candle.l) - STOP_BUF_ATR * a, e - MIN_STOP_ATR * a)
    else:
        stop = max(max(s.zone[1], s.candle.h) + STOP_BUF_ATR * a, e + MIN_STOP_ATR * a)
    if abs(e - stop) > MAX_STOP_ATR * a:
        return MtfDecision(None, f"mtf: {base}; stop {abs(e - stop):.0f} pts is over {MAX_STOP_ATR:g} ATR15")
    sgn = 1.0 if s.side == "LONG" else -1.0
    if s.expected is not None and sgn * (s.expected - e) < MIN_ROOM_ATR * a:
        return MtfDecision(None, f"mtf: {base}; only {sgn * (s.expected - e):.0f} pts to the next zone")
    exp_txt = f"next zone {s.expected:.0f} ({sgn * (s.expected - e):+.0f} pts expected)" if s.expected else "no zone ahead"
    reason = (f"{'BUY' if s.side == 'LONG' else 'SELL'}: {base}; confirmed by the "
              f"{conf.start.astimezone(IST_TZ):%H:%M} candle close {e:.0f}; stop {stop:.0f} ({abs(e - stop):.0f} pts); {exp_txt}")
    return MtfDecision(s.side, reason, round(e, 2), round(stop, 2), round(s.expected, 2) if s.expected else None,
                       s.setup, s.bias, "/".join(s.states), round(a, 2), s.zone)
