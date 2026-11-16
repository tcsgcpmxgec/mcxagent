"""The "Sensible Rule": ONE intraday rule combining the owner's indicator list with our volatility-regime indicator.
Research only, separate from CMV. Declared before the first run (2026-11-17); no parameter search.

  session   new trades 18:00-22:30 IST, flat 23:15; EIA Wednesday: no entries 30 min either side, flat 15 min before
  regime    our indicator: average session range of the last 5 sessions >= median of the last 60 sessions
  bias 1h   long only if the last completed 1h close > EMA50(1h) AND 1h MACD(12,26,9) > signal; short mirrored
  entry 15m MACD(12,26,9) crosses its signal in the bias direction on this bar, RSI14 in 50-70 (short 30-50),
            close above VWAP (short below). vwap_mode: "vwap" (real volume), "twap" (proxy stand-in), "off" (skipped)
  stop      1.5 x ATR14(15m); exit: trailing stop 2.5 x ATR behind the best close, EIA pre-close, 23:15. No target.
  limits    max 2 trades per day, 1 CRUDEOILM lot, costs from core.costs, 1 pt slippage per side
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from statistics import median
from typing import Any, Final

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research.intraday_engine import ema, macd
from research.vwap_rsi import bars_from_rows, eia_time

FLATTEN: Final[time] = time(23, 15)


def session_ranges(rows5: list[dict[str, Any]]) -> dict[Any, float]:
    hi: dict[Any, float] = {}
    lo: dict[Any, float] = {}
    for r in rows5:
        d = r["timestamp"].date()
        hi[d] = max(hi.get(d, -1e18), float(r["high"]))
        lo[d] = min(lo.get(d, 1e18), float(r["low"]))
    return {d: hi[d] - lo[d] for d in hi}


def run(rows5: list[dict[str, Any]], *, first_day: Any, last_day: Any, vwap_mode: str = "vwap",
        regime: bool = True, stop_atr: float = 1.5, trail_atr: float = 2.5, max_per_day: int = 2,
        start: time = time(18, 0), last_entry: time = time(22, 30), slip: float = 1.0,
        symbol: str = "CRUDEOILM") -> list[dict[str, Any]]:
    b = bars_from_rows(rows5, 15)
    h1 = bars_from_rows(rows5, 60)
    m15, s15 = macd([x.c for x in b])
    hc = [x.c for x in h1]
    e1h = ema(hc, 50)
    m1h, s1h = macd(hc)
    h_end = [x.t + timedelta(minutes=60) for x in h1]
    rng = session_ranges(rows5)
    days = sorted(rng)
    day_ix = {d: i for i, d in enumerate(days)}
    mult = float(get_multiplier(symbol))
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    per_day: dict[Any, int] = {}
    j = 0
    for i, x in enumerate(b):
        d = x.t.date()
        close_t = x.t + timedelta(minutes=15)
        while j < len(h1) and h_end[j] <= close_t:
            j += 1
        if d < first_day or d > last_day or i < 60:
            continue
        eia = eia_time(d)
        eia_dt = datetime.combine(d, eia, tzinfo=x.t.tzinfo) if eia else None
        if pos is not None:
            sg, px, why = pos["sgn"], None, ""
            if (x.l <= pos["stop"]) if sg > 0 else (x.h >= pos["stop"]):
                px, why = pos["stop"] - sg * slip, "stop/trail"
            elif eia_dt and eia_dt - timedelta(minutes=15) <= close_t < eia_dt + timedelta(minutes=15):
                px, why = x.c - sg * slip, "EIA pre-close"
            elif close_t.time() >= FLATTEN or d != pos["day"]:
                px, why = x.c - sg * slip, "23:15 flatten"
            if px is not None:
                pts = sg * (px - pos["entry"])
                cost = round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=mult, lots=1)
                trades.append({"day": str(d), "opened": pos["opened"], "closed": close_t.strftime("%Y-%m-%dT%H:%M"),
                               "side": pos["side"], "entry": pos["entry"], "exit": round(px, 2), "pts": round(pts, 1),
                               "risk_pts": round(pos["risk"], 1), "net_inr": round(pts * mult - cost), "exit_reason": why,
                               "lots": 1})
                pos = None
            else:
                pos["best"] = max(pos["best"], x.c) if sg > 0 else min(pos["best"], x.c)
                trail = pos["best"] - sg * trail_atr * x.atr
                if sg * (trail - pos["stop"]) > 0:
                    pos["stop"] = trail
            continue
        if not (start <= close_t.time() <= last_entry) or j < 30 or x.atr <= 0 or per_day.get(d, 0) >= max_per_day:
            continue
        if eia_dt and eia_dt - timedelta(minutes=30) <= close_t <= eia_dt + timedelta(minutes=30):
            continue
        if regime:
            k = day_ix.get(d, 0)
            if k < 60:
                continue
            past = [rng[days[q]] for q in range(k - 60, k)]
            if sum(past[-5:]) / 5 < median(past):
                continue
        hb = j - 1
        if h1[hb].c > e1h[hb] and m1h[hb] > s1h[hb]:
            sg, side = 1.0, "LONG"
        elif h1[hb].c < e1h[hb] and m1h[hb] < s1h[hb]:
            sg, side = -1.0, "SHORT"
        else:
            continue
        cross = sg * (m15[i - 1] - s15[i - 1]) <= 0 and sg * (m15[i] - s15[i]) > 0
        rsi_ok = (50 < x.rsi <= 70) if sg > 0 else (30 <= x.rsi < 50)
        vwap_ok = vwap_mode == "off" or sg * (x.c - x.vwap) > 0
        if not (cross and rsi_ok and vwap_ok):
            continue
        entry = x.c + sg * slip
        risk = stop_atr * x.atr
        pos = {"side": side, "sgn": sg, "entry": entry, "stop": entry - sg * risk, "risk": risk, "best": entry,
               "day": d, "opened": close_t.strftime("%Y-%m-%dT%H:%M")}
        per_day[d] = per_day.get(d, 0) + 1
    return trades
