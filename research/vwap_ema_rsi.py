"""VWAP + 9 EMA + RSI(14) on 5-minute bars (owner's spec, 2026-11-17). Research only; separate from CMV.

Rules FIXED before the first run:
  bars     5-minute; session VWAP anchored 09:00 IST (PROXY: TWAP, it has no volume); EMA9 of closes; Wilder RSI14
  window   entries from START (19:00 as stated, or 18:00) to 22:30 IST; flat at 23:15
  EIA      Wednesday release: no entries 30 min either side; open trade closed 15 min before
  bias     close above VWAP -> longs only; below -> shorts only
  entry    LONG: bar low <= EMA9 < close (pullback to the 9 EMA, held), close > VWAP, RSI in [rsi_lo, rsi_hi] (40-60);
           enter at the close + 1 pt. SHORT mirrored (high >= EMA9 > close, close < VWAP)
  exit     a 5m close on the other side of VWAP, or RSI >= rsi_exit (75) for LONG / <= 100 - rsi_exit for SHORT, at the
           close; plus EIA pre-close and 23:15. Optional protective stop: stop_atr x ATR14(5m) from entry (None = off)
  sizing   1 CRUDEOILM lot, costs from core.costs, one position at a time
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Final

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research.intraday_engine import ema
from research.vwap_rsi import bars_from_rows, eia_time

FLATTEN: Final[time] = time(23, 15)
LAST_ENTRY: Final[time] = time(22, 30)


def run(rows5: list[dict[str, Any]], *, first_day: Any, last_day: Any, start: time = time(19, 0),
        stop_atr: float | None = None, ema_n: int = 9, rsi_lo: float = 40.0, rsi_hi: float = 60.0,
        rsi_exit: float = 75.0, slip: float = 1.0, symbol: str = "CRUDEOILM",
        allow: Any = None) -> list[dict[str, Any]]:
    """allow(side, close_time) -> bool: optional trend filter (e.g. 4H MACD + 50 EMA); None = no filter."""
    b = bars_from_rows(rows5, 5)
    e = ema([x.c for x in b], ema_n)
    mult = float(get_multiplier(symbol))
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    for i, x in enumerate(b):
        d = x.t.date()
        close_t = x.t + timedelta(minutes=5)
        if d < first_day or d > last_day or i < 30:
            continue
        eia = eia_time(d)
        eia_dt = datetime.combine(d, eia, tzinfo=x.t.tzinfo) if eia else None
        if pos is not None:
            sg, px, why = pos["sgn"], None, ""
            if pos["stop"] is not None and ((x.l <= pos["stop"]) if sg > 0 else (x.h >= pos["stop"])):
                px, why = pos["stop"] - sg * slip, "protective stop"
            elif sg * (x.c - x.vwap) < 0:
                px, why = x.c - sg * slip, "closed across VWAP"
            elif (x.rsi >= rsi_exit) if sg > 0 else (x.rsi <= 100 - rsi_exit):
                px, why = x.c - sg * slip, f"RSI {x.rsi:.0f}"
            elif eia_dt and eia_dt - timedelta(minutes=15) <= close_t < eia_dt + timedelta(minutes=5):
                px, why = x.c - sg * slip, "EIA pre-close"
            elif close_t.time() >= FLATTEN or d != pos["day"]:
                px, why = x.c - sg * slip, "23:15 flatten"
            if px is not None:
                pts = sg * (px - pos["entry"])
                cost = round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=mult, lots=1)
                trades.append({"day": str(d), "opened": pos["opened"], "closed": close_t.strftime("%Y-%m-%dT%H:%M"),
                               "side": pos["side"], "entry": pos["entry"], "exit": round(px, 2), "pts": round(pts, 1),
                               "risk_pts": round(pos["risk"], 1), "net_inr": round(pts * mult - cost),
                               "exit_reason": why, "lots": 1})
                pos = None
            continue
        if not (start <= close_t.time() <= LAST_ENTRY) or x.atr <= 0:
            continue
        if eia_dt and eia_dt - timedelta(minutes=30) <= close_t <= eia_dt + timedelta(minutes=30):
            continue
        rsi_ok = rsi_lo <= x.rsi <= rsi_hi
        if x.c > x.vwap and x.l <= e[i] < x.c and rsi_ok:
            sg, side = 1.0, "LONG"
        elif x.c < x.vwap and x.h >= e[i] > x.c and rsi_ok:
            sg, side = -1.0, "SHORT"
        else:
            continue
        if allow is not None and not allow(side, close_t):
            continue
        entry = x.c + sg * slip
        risk = (stop_atr or 1.5) * x.atr
        pos = {"side": side, "sgn": sg, "entry": entry, "risk": risk,
               "stop": entry - sg * stop_atr * x.atr if stop_atr else None,
               "day": d, "opened": close_t.strftime("%Y-%m-%dT%H:%M")}
    return trades
