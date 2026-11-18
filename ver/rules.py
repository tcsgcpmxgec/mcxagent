"""VER engine rules: VWAP + 9 EMA + RSI(14) on 5-minute bars (owner's rule, 2026-11-17). Pure functions.

  bias   close above session VWAP -> longs only; below -> shorts only (VWAP anchored at 09:00 IST, real volume)
  entry  on a CLOSED 5m bar inside the window: LONG if low <= EMA9 < close (pullback to the 9 EMA, held), close > VWAP and
         RSI14 in 40-60; SHORT mirrored (high >= EMA9 > close, close < VWAP, RSI 40-60)
  stop   ATR does not create signals, it sizes them: protective stop = stop_atr (3) x ATR14 of 5m bars from the
         entry; lots = risk budget / (stop in Rs per lot), capped by free margin and max_lots
  exit   on EVERY live price (owner's choice, not backtested this way): LONG exits when the live price is below VWAP or
         RSI computed with the live price reaches 80 (SHORT: above VWAP, RSI <= 20); also EIA pre-close and the flatten
  The backtest (research/vwap_ema_rsi.py) checked exits on 5m closes; live exits on ticks are expected to be quicker.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from datetime import datetime, time, timedelta
import os
from typing import Any, Final
from zoneinfo import ZoneInfo

from core.freshness import IST_TZ, parse_timestamp

NY: Final[ZoneInfo] = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class VerConfig:
    enabled: bool = True
    start: str = "18:00"         # first entry (bar close time), IST
    last_entry: str = "22:30"
    flatten: str = "23:15"
    ema_n: int = 9
    rsi_lo: float = 40.0
    rsi_hi: float = 60.0
    rsi_exit: float = 80.0       # LONG exits at RSI >= this; SHORT at RSI <= 100 - this (80/20: crude stays "overbought"
                                 # in strong trends; real MCX Aug-Nov 2026: +832 pts vs +798 at 75/25)
    stop_atr: float = 3.0        # protective stop = 3 x ATR14 (5m) from entry: wide enough not to be wicked out
    max_lots: int = 1            # ATR sizing decides the lots, capped here (raise after live results)
    macd_filter: bool = True     # trade only with the 4H trend: MACD(12,26,9) above/below signal AND close above/below EMA50
    macd_hours: int = 4
    # owner 18 Nov 2026 (three shorts into rising lows on a flat VWAP): entry checks, real MCX 10 Aug-17 Nov at a 12:30
    # start: -9,379 (180 trades) -> +2,629 (41 trades), both halves positive
    vwap_slope_atr: float = 0.2  # VWAP must have moved >= this x ATR in the trade's direction over the last 6 bars (0 = off)
    structure_filter: bool = True  # no SHORT while the lows rise, no LONG while the highs fall (last 6 bars vs 6 before)

    @classmethod
    def from_env(cls) -> "VerConfig":
        base = cls()
        kw = {}
        for f in fields(cls):
            raw = os.getenv(f"VER_{f.name.upper()}")
            if raw is None or raw.strip() == "":
                continue
            d = getattr(base, f.name)
            kw[f.name] = raw.strip().lower() in ("1", "true", "yes", "on") if isinstance(d, bool) else type(d)(raw.strip())
        return replace(base, **kw)


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass
class Bar5:
    t: datetime          # bar start, IST
    o: float
    h: float
    l: float
    c: float
    v: float
    vwap: float = 0.0
    ema: float = 0.0
    rsi: float = 50.0
    avg_gain: float = 0.0
    avg_loss: float = 0.0
    atr: float = 0.0

    @property
    def end(self) -> datetime:
        return self.t + timedelta(minutes=5)


def build(rows: list[dict[str, Any]], ema_n: int = 9) -> list[Bar5]:
    """Closed 5-minute rows (several sessions, ascending) -> bars with session VWAP, EMA and Wilder RSI14."""
    out: list[Bar5] = []
    for r in rows:
        t = r.get("timestamp", r.get("date"))
        t = (t if isinstance(t, datetime) else parse_timestamp(t))
        t = (t if t.tzinfo else t.replace(tzinfo=IST_TZ)).astimezone(IST_TZ)
        out.append(Bar5(t, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r.get("volume") or 0)))
    k = 2 / (ema_n + 1)
    day, pv, vv, n, tw = None, 0.0, 0.0, 0, 0.0
    g = lo = 0.0
    trs: list[float] = []
    for i, b in enumerate(out):
        if b.t.date() != day:
            day, pv, vv, n, tw = b.t.date(), 0.0, 0.0, 0, 0.0
        tp = (b.h + b.l + b.c) / 3
        pv, vv, n, tw = pv + tp * b.v, vv + b.v, n + 1, tw + tp
        b.vwap = pv / vv if vv > 0 else tw / n
        b.ema = b.c if i == 0 else b.c * k + out[i - 1].ema * (1 - k)
        if i > 0:
            ch = b.c - out[i - 1].c
            gg, ll = max(ch, 0.0), max(-ch, 0.0)
            if i <= 14:
                g, lo = g + gg / 14, lo + ll / 14
            else:
                g, lo = (g * 13 + gg) / 14, (lo * 13 + ll) / 14
        b.avg_gain, b.avg_loss = g, lo
        if i > 0:
            p = out[i - 1]
            trs.append(max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)))
            b.atr = sum(trs[-14:]) / min(len(trs), 14)
        b.rsi = 100.0 if lo == 0 else 100 - 100 / (1 + g / lo)
    return out


def live_rsi(last: Bar5, price: float) -> float:
    """RSI14 if the forming bar closed at `price` (Wilder step from the last closed bar)."""
    ch = price - last.c
    g = (last.avg_gain * 13 + max(ch, 0.0)) / 14
    lo = (last.avg_loss * 13 + max(-ch, 0.0)) / 14
    return 100.0 if lo == 0 else 100 - 100 / (1 + g / lo)


def session_of(t: datetime) -> str:
    """LONDON 12:30-18:00 IST, US from 18:00 IST, else ASIA (label only; the window setting decides trading)."""
    m = t.astimezone(IST_TZ).hour * 60 + t.astimezone(IST_TZ).minute
    return "US" if m >= 18 * 60 else "LONDON" if m >= 12 * 60 + 30 else "ASIA"


def _ema(xs: list[float], n: int) -> list[float]:
    k, out = 2 / (n + 1), []
    for i, x in enumerate(xs):
        out.append(x if i == 0 else x * k + out[-1] * (1 - k))
    return out


def trend_htf(rows: list[dict[str, Any]], now: datetime, hours: int = 4) -> tuple[str, str]:
    """(UP/DOWN/NONE/UNAVAILABLE, reason) on the last COMPLETED `hours` bar (anchored 09:00 IST) built from 5m rows:
    UP = MACD(12,26,9) above its signal (histogram positive) AND close above EMA50; DOWN mirrored."""
    bars: list[list[Any]] = []   # [start, end, close]
    for r in rows:
        t = r.get("timestamp", r.get("date"))
        t = (t if isinstance(t, datetime) else parse_timestamp(t))
        t = (t if t.tzinfo else t.replace(tzinfo=IST_TZ)).astimezone(IST_TZ)
        anchor = t.replace(hour=9, minute=0, second=0, microsecond=0)
        start = anchor + timedelta(hours=hours * int((t - anchor) // timedelta(hours=hours)))
        end = t + timedelta(minutes=5)
        if bars and bars[-1][0] == start:
            bars[-1][1], bars[-1][2] = end, float(r["close"])
        else:
            bars.append([start, end, float(r["close"])])
    done = [b for b in bars if b[0] + timedelta(hours=hours) <= now or (b[1] <= now and b is not bars[-1])]
    if len(done) < 60:
        return "UNAVAILABLE", f"{hours}H trend: {len(done)} bars of history, need 60"
    c = [b[2] for b in done]
    m = [a - b for a, b in zip(_ema(c, 12), _ema(c, 26))]
    sig = _ema(m, 9)
    e50 = _ema(c, 50)
    up, down = m[-1] > sig[-1] and c[-1] > e50[-1], m[-1] < sig[-1] and c[-1] < e50[-1]
    st = "UP" if up else "DOWN" if down else "NONE"
    return st, (f"{hours}H trend {st}: MACD {m[-1]:+.1f} vs signal {sig[-1]:+.1f}, close {c[-1]:.0f} vs EMA50 {e50[-1]:.0f}")


def eia_time(d: Any) -> time | None:
    if d.weekday() != 2:
        return None
    return time(20, 0) if datetime(d.year, d.month, d.day, 12, tzinfo=NY).dst() else time(21, 0)


def entry_signal(bars: list[Bar5], cfg: VerConfig) -> tuple[str | None, str, dict[str, Any]]:
    """(LONG/SHORT/None, reason, context) for the newest closed bar."""
    if len(bars) < 30:
        return None, f"warming up ({len(bars)} bars)", {}
    x = bars[-1]
    end = x.end
    ctx = {"close": x.c, "vwap": round(x.vwap, 2), "ema": round(x.ema, 2), "rsi": round(x.rsi, 1), "atr": round(x.atr, 1),
           "bias": "LONG" if x.c > x.vwap else "SHORT" if x.c < x.vwap else "NONE", "bar": x.t.strftime("%H:%M"),
           "session": session_of(end)}
    if not (_hm(cfg.start) <= end.time() <= _hm(cfg.last_entry)):
        return None, f"outside the entry window {cfg.start}-{cfg.last_entry}", ctx
    eia = eia_time(end.date())
    if eia:
        e = datetime.combine(end.date(), eia, tzinfo=end.tzinfo)
        if e - timedelta(minutes=30) <= end <= e + timedelta(minutes=30):
            return None, "EIA window: no new entries", ctx
    rsi_ok = cfg.rsi_lo <= x.rsi <= cfg.rsi_hi
    side = None
    if x.c > x.vwap and x.l <= x.ema < x.c and rsi_ok:
        side, why = "LONG", (f"above VWAP {x.vwap:.0f}; pulled back to EMA{cfg.ema_n} {x.ema:.0f} and held (close {x.c:.0f}); "
                             f"RSI {x.rsi:.0f} in {cfg.rsi_lo:g}-{cfg.rsi_hi:g}")
    elif x.c < x.vwap and x.h >= x.ema > x.c and rsi_ok:
        side, why = "SHORT", (f"below VWAP {x.vwap:.0f}; pulled back to EMA{cfg.ema_n} {x.ema:.0f} and held (close {x.c:.0f}); "
                              f"RSI {x.rsi:.0f} in {cfg.rsi_lo:g}-{cfg.rsi_hi:g}")
    if side:
        block = entry_checks(bars, side, cfg)
        if block:
            return None, f"{side} setup skipped: {block}", ctx
        return side, why, ctx
    side = "longs" if x.c > x.vwap else "shorts"
    why = [] if (x.l <= x.ema < x.c or x.h >= x.ema > x.c) else [f"no pullback to EMA{cfg.ema_n} {x.ema:.0f}"]
    if not rsi_ok:
        why.append(f"RSI {x.rsi:.0f} outside {cfg.rsi_lo:g}-{cfg.rsi_hi:g}")
    return None, f"bias {side} (VWAP {x.vwap:.0f}); waiting: " + ("; ".join(why) or "pullback did not hold"), ctx


def entry_checks(bars: list[Bar5], side: str, cfg: VerConfig) -> str:
    """'' or why a VER setup is skipped. VWAP slope: VWAP moved >= vwap_slope_atr x ATR with the side over the last 6
    bars. Structure: no SHORT while the lows rise (lowest low of the last 6 bars above the lowest of the 6 before), no
    LONG while the highs fall (mirrored)."""
    if len(bars) < 12:
        return ""
    x, sg = bars[-1], (1 if side == "LONG" else -1)
    if cfg.vwap_slope_atr > 0:
        slope = x.vwap - bars[-7].vwap
        if sg * slope < cfg.vwap_slope_atr * x.atr:
            return (f"VWAP flat or against ({slope:+.1f} over 30 min, needs {'+' if sg > 0 else '-'}"
                    f"{cfg.vwap_slope_atr * x.atr:.1f} = {cfg.vwap_slope_atr:g} ATR)")
    if cfg.structure_filter:
        last6, prev6 = bars[-6:], bars[-12:-6]
        if sg < 0 and min(b.l for b in last6) > min(b.l for b in prev6):
            return f"lows rising ({min(b.l for b in last6):.0f} > {min(b.l for b in prev6):.0f}): no short"
        if sg > 0 and max(b.h for b in last6) < max(b.h for b in prev6):
            return f"highs falling ({max(b.h for b in last6):.0f} < {max(b.h for b in prev6):.0f}): no long"
    return ""


def live_exit(side: str, price: float, last: Bar5, now: datetime, cfg: VerConfig) -> tuple[bool, str]:
    """Exit check on a live price, against the last closed bar's VWAP and the RSI including the live price."""
    t = now.astimezone(IST_TZ)
    if t.time() >= _hm(cfg.flatten):
        return True, f"{cfg.flatten} flatten"
    eia = eia_time(t.date())
    if eia:
        e = datetime.combine(t.date(), eia, tzinfo=IST_TZ)
        if e - timedelta(minutes=15) <= t < e + timedelta(minutes=5):
            return True, "EIA pre-close"
    r = live_rsi(last, price)
    if side == "LONG":
        if price < last.vwap:
            return True, f"price {price:.0f} crossed below VWAP {last.vwap:.0f}"
        if r >= cfg.rsi_exit:
            return True, f"RSI {r:.0f} reached {cfg.rsi_exit:g}"
    else:
        if price > last.vwap:
            return True, f"price {price:.0f} crossed above VWAP {last.vwap:.0f}"
        if r <= 100 - cfg.rsi_exit:
            return True, f"RSI {r:.0f} reached {100 - cfg.rsi_exit:g}"
    return False, ""
