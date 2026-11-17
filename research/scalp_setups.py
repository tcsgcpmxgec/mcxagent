"""Gemini scalp book rules: four crude-oil scalp setups on CLOSED 5-minute bars, a +30 point target. Pure functions.

Source: the owner's CL/MCL scalping guide (17 Nov 2026), adapted to MCX CRUDEOILM (INR per barrel, Rs 10 a point a lot,
about 8 points of costs + slippage a round trip). NOT backtested; paper only. What the guide says and what we did:
  * US session (NYMEX 09:00-14:30 New York) has the liquidity  -> entries from 09:00 New York (19:30 IST in winter,
    18:30 in US summer) to 22:45 IST; flat at 23:15 IST
  * stand aside around the weekly EIA report (Wednesday 10:30 New York) -> no entries 30 min either side (ver.rules)
  * VWAP is the key level, with the 9 EMA                       -> VWAP_BOUNCE
  * range scalping: fade the intraday high/low after two failed attempts -> RANGE_REJECTION
  * momentum through key levels on volume                        -> LEVEL_BREAKOUT
  * the "80% rule" (re-entering the previous day's value area)   -> VALUE_AREA_80
  * order flow / DOM / tape reading                              -> NOT possible here (no order-book history; 5 s
    prices), left out
  * the guide's targets (5-20 CL ticks = about 5-17 MCX points) are below our ~8 points of costs, so the target is the
    owner's +30 points and every setup needs >= 30 points of room to the next level
  * stops just beyond the invalidation point (pin tail, double top, back inside the level), but only 8-25 points
    from the entry: a wider stop is skipped (risk), a tighter one is noise

Each setup returns a Setup or None. All prices are MCX points.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, time, timedelta
import os
from typing import Any, Final

from core.freshness import IST_TZ
from ver.rules import NY, Bar5, eia_time

SETUPS: Final[tuple[str, ...]] = ("VWAP_BOUNCE", "RANGE_REJECTION", "LEVEL_BREAKOUT", "VALUE_AREA_80")
# which Gemini regime each setup needs (the code's grounding; Gemini cannot override it)
FADES: Final[frozenset[str]] = frozenset({"RANGE_REJECTION", "VALUE_AREA_80"})


@dataclass(frozen=True, slots=True)
class ScalpConfig:
    enabled: bool = False
    capital_inr: float = 40000.0
    lots: int = 1
    target_pts: float = 30.0
    stop_min_pts: float = 8.0
    stop_max_pts: float = 25.0
    breakeven_at_pts: float = 15.0     # once +15 was reached the stop goes to entry + breakeven_lock_pts
    breakeven_lock_pts: float = 2.0
    time_stop_min: int = 30            # a scalp that has not worked in 30 minutes is closed
    min_room_pts: float = 30.0
    us_open_ny: str = "09:00"          # first entry: NYMEX pit open, New York time
    last_entry: str = "22:45"          # IST
    flatten: str = "23:15"             # IST
    eia_buffer_min: int = 30
    max_per_day: int = 6
    max_consecutive_losses: int = 3
    max_drift_pts: float = 6.0         # the live price may run at most this far past the setup close before entry
    max_answer_s: float = 90.0         # Gemini's answer must arrive within this many seconds of the bar close
    min_confidence: float = 0.6
    pin_wick: float = 0.5              # VWAP_BOUNCE: the rejection wick is >= half the bar
    touch_atr: float = 0.25            # a "touch" of a level: within max(5, 0.25 x ATR5)
    vol_mult: float = 1.5              # LEVEL_BREAKOUT: volume >= 1.5 x the last 20 bars' average
    value_area: float = 0.70
    va_tpo: bool = False               # value area from time at price (Market Profile TPO) instead of volume

    @classmethod
    def from_env(cls) -> "ScalpConfig":
        base, kw = cls(), {}
        for f in fields(cls):
            raw = os.getenv(f"GSC_{f.name.upper()}")
            if raw is None or raw.strip() == "":
                continue
            d = getattr(base, f.name)
            kw[f.name] = raw.strip().lower() in ("1", "true", "yes", "on") if isinstance(d, bool) else type(d)(raw.strip())
        return replace(base, **kw)


@dataclass
class Setup:
    name: str
    side: str
    ref: float                 # close of the setup bar
    stop: float                # absolute stop level
    room: float                # points to the first level in the trade direction
    why: str
    levels: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"setup": self.name, "side": self.side, "ref": self.ref, "stop": round(self.stop, 2),
                "room": round(self.room, 1), "why": self.why, "levels": {k: round(v, 2) for k, v in self.levels.items()}}


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def us_open_ist(d: date, cfg: ScalpConfig) -> time:
    """NYMEX pit open in IST for that day (19:30 in US winter, 18:30 in US summer)."""
    t = _hm(cfg.us_open_ny)
    return datetime(d.year, d.month, d.day, t.hour, t.minute, tzinfo=NY).astimezone(IST_TZ).time()


def window_block(end: datetime, cfg: ScalpConfig) -> str:
    """Why no new scalp may start at this bar close ('' = allowed)."""
    t = end.astimezone(IST_TZ)
    first = us_open_ist(t.date(), cfg)
    if not (first <= t.time() <= _hm(cfg.last_entry)):
        return f"outside the scalp window {first:%H:%M}-{cfg.last_entry} IST (US session)"
    eia = eia_time(t.date())
    if eia:
        e = datetime.combine(t.date(), eia, tzinfo=IST_TZ)
        if abs((t - e).total_seconds()) <= cfg.eia_buffer_min * 60:
            return f"EIA report at {eia:%H:%M} IST: no scalps {cfg.eia_buffer_min} min either side"
    return ""


def value_area(bars: list[Bar5], frac: float = 0.70, tpo: bool = False) -> tuple[float, float, float] | None:
    """(VAL, POC, VAH) of a session from 5m bars: each bar's volume (tpo=True: one unit of time, the original Market
    Profile definition; needed for data without volume) spread evenly over its 1-point price steps."""
    vol: dict[int, float] = {}
    for b in bars:
        lo, hi = int(round(b.l)), int(round(b.h))
        n = hi - lo + 1
        w = 1.0 if tpo else b.v
        if w <= 0 or n <= 0:
            continue
        for p in range(lo, hi + 1):
            vol[p] = vol.get(p, 0.0) + w / n
    if not vol:
        return None
    total = sum(vol.values())
    poc = max(vol, key=lambda p: (vol[p], -p))
    lo = hi = poc
    acc = vol[poc]
    while acc < frac * total:
        up, dn = vol.get(hi + 1, 0.0) + vol.get(hi + 2, 0.0), vol.get(lo - 1, 0.0) + vol.get(lo - 2, 0.0)
        if up == 0 and dn == 0 and (hi + 2 > max(vol) and lo - 2 < min(vol)):
            break
        if up >= dn:
            acc += up
            hi += 2
        else:
            acc += dn
            lo -= 2
    return float(lo), float(poc), float(hi)


def _tol(atr: float, cfg: ScalpConfig) -> float:
    return max(5.0, cfg.touch_atr * atr)


def _stop_ok(side: str, ref: float, stop: float, cfg: ScalpConfig) -> str:
    d = (ref - stop) if side == "LONG" else (stop - ref)
    if d < cfg.stop_min_pts:
        return f"stop {stop:.0f} only {d:.0f} pts away (min {cfg.stop_min_pts:g}: noise)"
    if d > cfg.stop_max_pts:
        return f"stop {stop:.0f} is {d:.0f} pts away (max {cfg.stop_max_pts:g})"
    return ""


def _room(side: str, ref: float, levels: dict[str, float]) -> tuple[float, str]:
    """Points to the nearest level in the trade direction (inf when there is none)."""
    ahead = [(v - ref if side == "LONG" else ref - v, k) for k, v in levels.items()
             if (v > ref if side == "LONG" else v < ref)]
    return min(ahead) if ahead else (float("inf"), "none")


def key_levels(today: list[Bar5], prev: list[Bar5]) -> dict[str, float]:
    """Levels a scalp must have room to: previous session H/L/C, today's first-30-min H/L, today's H/L before the last bar."""
    lv: dict[str, float] = {}
    if prev:
        lv.update(prev_high=max(b.h for b in prev), prev_low=min(b.l for b in prev), prev_close=prev[-1].c)
    first = [b for b in today if b.t < today[0].t + timedelta(minutes=30)] if today else []
    if first and len(today) > len(first):
        lv.update(or_high=max(b.h for b in first), or_low=min(b.l for b in first))
    if len(today) > 1:
        lv.update(day_high=max(b.h for b in today[:-1]), day_low=min(b.l for b in today[:-1]))
    return lv


def vwap_bounce(today: list[Bar5], prev: list[Bar5], cfg: ScalpConfig) -> Setup | None:
    """Price tested VWAP from one side and left a pin bar: low/high touched VWAP, close back on the trend side,
    rejection wick >= half the bar, close in the outer 40%, the 3 bars before closed on the same side, EMA9 on that side."""
    if len(today) < 5:
        return None
    x = today[-1]
    rng = x.h - x.l
    if rng <= 0:
        return None
    tol = 0.1 * x.atr
    lv = key_levels(today, prev)
    for side in ("LONG", "SHORT"):
        sg = 1 if side == "LONG" else -1
        before = today[-4:-1]
        if not all(sg * (b.c - b.vwap) > 0 for b in before) or sg * (x.ema - x.vwap) <= 0:
            continue
        touched = x.l <= x.vwap + tol if side == "LONG" else x.h >= x.vwap - tol
        wick = (min(x.o, x.c) - x.l) if side == "LONG" else (x.h - max(x.o, x.c))
        pos = (x.c - x.l) / rng if side == "LONG" else (x.h - x.c) / rng
        if touched and sg * (x.c - x.vwap) > 0 and wick >= cfg.pin_wick * rng and pos >= 0.6:
            stop = (x.l - 2) if side == "LONG" else (x.h + 2)
            room, at = _room(side, x.c, lv)
            return Setup("VWAP_BOUNCE", side, x.c, stop, room,
                         f"pin bar off VWAP {x.vwap:.0f} (wick {wick:.0f} of {rng:.0f}), EMA9 {x.ema:.0f}; room {room:.0f} to {at}",
                         {**lv, "vwap": x.vwap, "ema9": x.ema})
    return None


def range_rejection(today: list[Bar5], prev: list[Bar5], cfg: ScalpConfig) -> Setup | None:
    """The intraday high (low) was tested again and rejected: an earlier touch of the session high >= 3 bars back, this
    bar reached it again (within the touch tolerance, at most that far above), and closed in its lower half below its
    open. SHORT; the session low mirrored for LONG. Target side room = distance to the session range midpoint."""
    if len(today) < 8:
        return None
    x, past = today[-1], today[:-1]
    rng = x.h - x.l
    if rng <= 0:
        return None
    tol = _tol(x.atr, cfg)
    hi, lo = max(b.h for b in past), min(b.l for b in past)
    mid = (hi + lo) / 2
    lv = key_levels(today, prev)
    # SHORT at the high
    i_hi = max(i for i, b in enumerate(past) if b.h == hi)
    if len(past) - i_hi >= 3 and hi - tol <= x.h <= hi + tol and x.c < x.o and (x.c - x.l) / rng <= 0.5:
        top = max(hi, x.h)
        return Setup("RANGE_REJECTION", "SHORT", x.c, top + 3, x.c - mid,
                     f"second failure at the day high {hi:.0f} (this bar {x.h:.0f}, closed {x.c:.0f}); midpoint {mid:.0f}",
                     {**lv, "range_mid": mid})
    i_lo = max(i for i, b in enumerate(past) if b.l == lo)
    if len(past) - i_lo >= 3 and lo - tol <= x.l <= lo + tol and x.c > x.o and (x.h - x.c) / rng <= 0.5:
        bot = min(lo, x.l)
        return Setup("RANGE_REJECTION", "LONG", x.c, bot - 3, mid - x.c,
                     f"second failure at the day low {lo:.0f} (this bar {x.l:.0f}, closed {x.c:.0f}); midpoint {mid:.0f}",
                     {**lv, "range_mid": mid})
    return None


def level_breakout(today: list[Bar5], prev: list[Bar5], cfg: ScalpConfig) -> Setup | None:
    """Momentum through a key level (previous session high/low, opening-range high/low): this bar closed beyond it and
    the bar before did not, volume >= vol_mult x the 20-bar average, close in the outer 30% of the bar. Stop back inside
    the level (level -/+ the touch tolerance)."""
    if len(today) < 3:
        return None
    x, p = today[-1], today[-2]
    rng = x.h - x.l
    hist = (prev + today[:-1])[-20:]
    avg_v = sum(b.v for b in hist) / len(hist) if hist else 0.0
    if rng <= 0 or avg_v <= 0 or x.v < cfg.vol_mult * avg_v:
        return None
    lv = key_levels(today, prev)
    tol = _tol(x.atr, cfg)
    for name in ("prev_high", "or_high", "prev_low", "or_low"):
        if name not in lv:
            continue
        lvl = lv[name]
        side = "LONG" if name.endswith("high") else "SHORT"
        sg = 1 if side == "LONG" else -1
        pos = (x.c - x.l) / rng if side == "LONG" else (x.h - x.c) / rng
        if sg * (x.c - lvl) > 0 and sg * (p.c - lvl) <= 0 and pos >= 0.7:
            others = {k: v for k, v in lv.items() if k != name and sg * (v - lvl) > 0}
            room, at = _room(side, x.c, others)
            return Setup("LEVEL_BREAKOUT", side, x.c, lvl - sg * tol, room,
                         f"closed {x.c:.0f} through {name} {lvl:.0f} on {x.v / avg_v:.1f}x volume; room {room:.0f} to {at}",
                         {**lv, "level": lvl})
    return None


def value_area_80(today: list[Bar5], prev: list[Bar5], cfg: ScalpConfig) -> Setup | None:
    """The 80% rule: today opened outside the previous session's value area, then two consecutive 30-minute periods
    (anchored 09:00 IST) closed inside it -> trade toward the other edge. Fires only on the bar that completes the
    second period, once a day. Stop: back outside the edge it re-entered through (+/- the touch tolerance)."""
    if not prev or len(today) < 12:
        return None
    va = value_area(prev, cfg.value_area, cfg.va_tpo)
    if va is None:
        return None
    val, poc, vah = va
    x = today[-1]
    if x.end.minute not in (0, 30):
        return None
    opened = today[0].o
    side = "SHORT" if opened > vah else "LONG" if opened < val else None
    if side is None:
        return None
    closes: list[tuple[datetime, float]] = []          # close of each completed 30-min period, oldest first
    for b in today:
        if b.end.minute in (0, 30):
            closes.append((b.end, b.c))
    inside = [val <= c <= vah for _, c in closes]
    if len(inside) < 2 or not (inside[-1] and inside[-2]) or (len(inside) > 2 and inside[-3]):
        return None                                    # only the FIRST time two periods in a row hold inside
    tol = _tol(x.atr, cfg)
    stop = (vah + tol) if side == "SHORT" else (val - tol)
    room = (x.c - val) if side == "SHORT" else (vah - x.c)
    return Setup("VALUE_AREA_80", side, x.c, stop, room,
                 f"opened {opened:.0f} {'above' if side == 'SHORT' else 'below'} yesterday's value area {val:.0f}-{vah:.0f} "
                 f"(POC {poc:.0f}); two 30-min closes back inside -> toward {'VAL' if side == 'SHORT' else 'VAH'}",
                 {"val": val, "poc": poc, "vah": vah, **key_levels(today, prev)})


def find(today: list[Bar5], prev: list[Bar5], cfg: ScalpConfig) -> tuple[Setup | None, list[str]]:
    """First setup on the newest closed bar that also passes the stop and room checks; plus why others were dropped."""
    notes: list[str] = []
    for fn in (value_area_80, range_rejection, vwap_bounce, level_breakout):
        s = fn(today, prev, cfg)
        if s is None:
            continue
        bad = _stop_ok(s.side, s.ref, s.stop, cfg)
        if bad:
            notes.append(f"{s.name} {s.side}: {bad}")
            continue
        if s.room < cfg.min_room_pts:
            notes.append(f"{s.name} {s.side}: only {s.room:.0f} pts of room (need {cfg.min_room_pts:g})")
            continue
        return s, notes
    return None, notes


def regime_ok(setup: str, side: str, regime: str) -> bool:
    """Code's grounding of Gemini's market read: fades need RANGE (or a trend their way); VWAP bounces and breakouts need
    a trend their way."""
    trend_way = regime == ("TREND_UP" if side == "LONG" else "TREND_DOWN")
    return trend_way or (setup in FADES and regime == "RANGE")


def split_sessions(bars: list[Bar5], now: datetime) -> tuple[list[Bar5], list[Bar5]]:
    """(today's closed bars, the previous session's bars)."""
    d = now.astimezone(IST_TZ).date()
    today = [b for b in bars if b.t.date() == d and b.end <= now]
    older = sorted({b.t.date() for b in bars if b.t.date() < d})
    prev = [b for b in bars if older and b.t.date() == older[-1]]
    return today, prev
