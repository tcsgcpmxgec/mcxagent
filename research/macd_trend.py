"""MACD trend rule (owner's spec, 2026-11-17), research only, separate from CMV and VER.

  bars     4-hour bars from 5m rows, anchored at 09:00 IST (09-13, 13-17, 17-21, 21-close), or daily bars
  trend    UP when MACD(12,26,9) > signal (histogram positive) AND close > EMA50; DOWN mirrored; else NONE
  signal   LONG when MACD crosses above its signal on a closed bar (histogram flips positive) and close > EMA50;
           SHORT mirrored.
  uses     (a) trend filter for VER: VER trades only in the direction of the last completed 4H trend
           (b) standalone POSITIONAL system (holds overnight): enter at the signal bar close, exit on the opposite
               MACD cross or a 2 x ATR14 stop (ATR of the same timeframe); 1 CRUDEOILM lot, costs from core.costs
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research.intraday_engine import ema, macd


class TF:
    def __init__(self, t: datetime, end: datetime, o: float, h: float, l: float, c: float):
        self.t, self.end, self.o, self.h, self.l, self.c = t, end, o, h, l, c


def bars(rows5: list[dict[str, Any]], hours: int | None) -> list[TF]:
    """hours=4 -> 4H bars anchored 09:00 IST; hours=None -> daily bars."""
    out: list[TF] = []
    for r in rows5:
        t = r["timestamp"]
        if hours is None:
            start = t.replace(hour=9, minute=0, second=0, microsecond=0)
        else:
            anchor = t.replace(hour=9, minute=0, second=0, microsecond=0)
            start = anchor + timedelta(hours=hours * int((t - anchor) // timedelta(hours=hours)))
        end_t = t + timedelta(minutes=5)
        if out and out[-1].t == start:
            b = out[-1]
            b.h, b.l, b.c, b.end = max(b.h, float(r["high"])), min(b.l, float(r["low"])), float(r["close"]), end_t
        else:
            out.append(TF(start, end_t, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])))
    return out


def indicators(bs: list[TF]) -> tuple[list[float], list[float], list[float], list[float]]:
    c = [b.c for b in bs]
    m, s = macd(c)
    e50 = ema(c, 50)
    trs = [0.0] + [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(bs[:-1], bs[1:])]
    atr = [sum(trs[max(1, i - 13):i + 1]) / max(1, len(trs[max(1, i - 13):i + 1])) for i in range(len(bs))]
    return m, s, e50, atr


def trend_filter(rows5: list[dict[str, Any]], hours: int = 4):
    """allow(side, time) for VER: the last COMPLETED bar's trend must match the side."""
    bs = bars(rows5, hours)
    m, s, e50, _ = indicators(bs)
    ends = [b.end for b in bs]
    import bisect

    def allow(side: str, t: datetime) -> bool:
        i = bisect.bisect_right(ends, t) - 1
        while i >= 0 and bs[i].end > t:
            i -= 1
        if i < 60:
            return False
        up = m[i] > s[i] and bs[i].c > e50[i]
        down = m[i] < s[i] and bs[i].c < e50[i]
        return up if side == "LONG" else down
    return allow


def run_positional(rows5: list[dict[str, Any]], hours: int | None, first_day: Any, last_day: Any,
                   stop_atr: float = 2.0, slip: float = 1.0, symbol: str = "CRUDEOILM") -> list[dict[str, Any]]:
    bs = bars(rows5, hours)
    m, s, e50, atr = indicators(bs)
    mult = float(get_multiplier(symbol))
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    # walk 5m rows for stops (overnight gaps included); signals on closed TF bars
    k = 0
    for i, b in enumerate(bs):
        if i < 60:
            continue
        d = b.t.date()
        # stop check inside this bar using its own extremes (adverse first)
        if pos is not None:
            sg = pos["sgn"]
            if (b.o <= pos["stop"]) if sg > 0 else (b.o >= pos["stop"]):
                px, why = b.o - sg * slip, "stop (gap)"
            elif (b.l <= pos["stop"]) if sg > 0 else (b.h >= pos["stop"]):
                px, why = pos["stop"] - sg * slip, "ATR stop"
            elif sg * (m[i] - s[i]) < 0:
                px, why = b.c - sg * slip, "opposite MACD cross"
            else:
                px = None
            if px is not None:
                pts = sg * (px - pos["entry"])
                cost = round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=mult, lots=1)
                trades.append({"day": str(d), "opened": pos["opened"], "closed": b.end.strftime("%Y-%m-%dT%H:%M"),
                               "side": pos["side"], "entry": pos["entry"], "exit": round(px, 2), "pts": round(pts, 1),
                               "net_inr": round(pts * mult - cost), "exit_reason": why, "lots": 1,
                               "days_held": (b.end.date() - datetime.fromisoformat(pos["opened"]).date()).days})
                pos = None
        if pos is not None or d < first_day or d > last_day:
            continue
        up_x = m[i - 1] <= s[i - 1] and m[i] > s[i] and b.c > e50[i]
        dn_x = m[i - 1] >= s[i - 1] and m[i] < s[i] and b.c < e50[i]
        if up_x or dn_x:
            sg = 1.0 if up_x else -1.0
            e = b.c + sg * slip
            pos = {"side": "LONG" if up_x else "SHORT", "sgn": sg, "entry": e, "stop": e - sg * stop_atr * atr[i],
                   "opened": b.end.strftime("%Y-%m-%dT%H:%M")}
    return trades
