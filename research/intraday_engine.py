"""Separate intraday engine (NOT CMV), research only. Owner's spec 2026-11-17: indicator families from the mudrex guide
(trend: 50 EMA / MACD, momentum: RSI, volatility: Bollinger / ATR, volume: VWAP), 15m chart with a 1h bias filter,
US session only.

FIXED before the first run:
  session  entries 18:00-22:30 IST, flat 23:15; Wednesday EIA (20:00 IST US daylight time / 21:00 standard): no
           entries from 30 min before to 30 min after, open trade closed 15 min before
  bias 1h  "ema": last COMPLETED 1h close above EMA50(1h) -> long only, below -> short only
           "macd": last completed 1h MACD(12,26,9) above its signal -> long only, below -> short only
  entry 15m (on the just-closed 15m bar, in the bias direction; SELL mirrored)
           E1 ema_pullback  close > EMA50(15m), RSI was < 45 within the last 4 bars and now crosses above 50
           E2 bb_breakout   close > upper Bollinger(20, 2) and RSI > 55
           E3 vwap_reclaim  previous close <= VWAP, this close > VWAP, RSI > 50   (PROXY: TWAP, no volume)
           E4 macd_cross    MACD(12,26,9) crosses above its signal on this bar and RSI > 50
  stop     1.5 x ATR14(15m) from entry; entry = close + 1 pt slippage
  exit     "target2R": stop or 2R target | "atr_trail": trailing stop 2 x ATR behind the best close; both: EIA, 23:15
  sizing   1 CRUDEOILM lot, costs from core.costs. Inside a 15m bar the adverse extreme is assumed first.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Final

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr
from research.vwap_rsi import B, bars_from_rows, eia_time

FLATTEN: Final[time] = time(23, 15)
LAST_ENTRY: Final[time] = time(22, 30)


def ema(xs: list[float], n: int) -> list[float]:
    k, out = 2 / (n + 1), []
    for i, x in enumerate(xs):
        out.append(x if i == 0 else x * k + out[-1] * (1 - k))
    return out


def macd(xs: list[float]) -> tuple[list[float], list[float]]:
    m = [a - b for a, b in zip(ema(xs, 12), ema(xs, 26))]
    return m, ema(m, 9)


def bollinger(xs: list[float], n: int = 20, k: float = 2.0) -> tuple[list[float | None], list[float | None]]:
    up, lo = [], []
    for i in range(len(xs)):
        if i + 1 < n:
            up.append(None)
            lo.append(None)
            continue
        w = xs[i + 1 - n:i + 1]
        m = sum(w) / n
        sd = (sum((x - m) ** 2 for x in w) / n) ** 0.5
        up.append(m + k * sd)
        lo.append(m - k * sd)
    return up, lo


def run(rows5: list[dict[str, Any]], *, entry: str, bias: str, exit_mode: str, first_day: Any, last_day: Any,
        session_start: time = time(18, 0), ema_n: int = 50, rsi_lo: float = 45.0, rsi_mid: float = 50.0,
        stop_atr: float = 1.5, slip: float = 1.0, symbol: str = "CRUDEOILM") -> list[dict[str, Any]]:
    b = bars_from_rows(rows5, 15)
    h1 = bars_from_rows(rows5, 60)
    closes = [x.c for x in b]
    e15 = ema(closes, ema_n)
    m15, s15 = macd(closes)
    bb_up, bb_lo = bollinger(closes)
    hc = [x.c for x in h1]
    e1h = ema(hc, 50)
    m1h, s1h = macd(hc)
    h_end = [x.t + timedelta(minutes=60) for x in h1]
    mult = float(get_multiplier(symbol))
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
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
            sgn, px, why = pos["sgn"], None, ""
            if (x.l <= pos["stop"]) if sgn > 0 else (x.h >= pos["stop"]):
                px, why = pos["stop"] - sgn * slip, "stop"
            elif exit_mode == "target2R" and ((x.h >= pos["target"]) if sgn > 0 else (x.l <= pos["target"])):
                px, why = pos["target"], "target 2R"
            elif eia_dt and eia_dt - timedelta(minutes=15) <= close_t < eia_dt + timedelta(minutes=15):
                px, why = x.c - sgn * slip, "EIA pre-close"
            elif close_t.time() >= FLATTEN or d != pos["day"]:
                px, why = x.c - sgn * slip, "23:15 flatten"
            if px is not None:
                pts = sgn * (px - pos["entry"])
                cost = round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=mult, lots=1)
                trades.append({"day": str(d), "opened": pos["opened"], "closed": close_t.strftime("%Y-%m-%dT%H:%M"),
                               "side": pos["side"], "entry": pos["entry"], "exit": round(px, 2), "pts": round(pts, 1),
                               "risk_pts": round(pos["risk"], 1), "net_inr": round(pts * mult - cost), "exit_reason": why,
                               "lots": 1})
                pos = None
            elif exit_mode == "atr_trail":
                pos["best"] = max(pos["best"], x.c) if sgn > 0 else min(pos["best"], x.c)
                trail = pos["best"] - sgn * 2.0 * x.atr
                if sgn * (trail - pos["stop"]) > 0:
                    pos["stop"] = trail
            continue
        t = close_t.time()
        if not (session_start <= t <= LAST_ENTRY) or j < 30 or x.atr <= 0:
            continue
        if eia_dt and eia_dt - timedelta(minutes=30) <= close_t <= eia_dt + timedelta(minutes=30):
            continue
        hb = j - 1
        if bias == "ema":
            side = "LONG" if h1[hb].c > e1h[hb] else "SHORT" if h1[hb].c < e1h[hb] else None
        else:
            side = "LONG" if m1h[hb] > s1h[hb] else "SHORT" if m1h[hb] < s1h[hb] else None
        if side is None:
            continue
        sg = 1.0 if side == "LONG" else -1.0
        r_now, r_prev = x.rsi, b[i - 1].rsi
        if entry == "ema_pullback":
            dipped = any((b[k].rsi < rsi_lo) if sg > 0 else (b[k].rsi > 100 - rsi_lo) for k in range(i - 4, i))
            sig = sg * (x.c - e15[i]) > 0 and dipped and (
                (r_prev <= rsi_mid < r_now) if sg > 0 else (r_prev >= 100 - rsi_mid > r_now))
        elif entry == "bb_breakout":
            band = bb_up[i] if sg > 0 else bb_lo[i]
            sig = band is not None and sg * (x.c - band) > 0 and (r_now > 55 if sg > 0 else r_now < 45)
        elif entry == "vwap_reclaim":
            p = b[i - 1]
            sig = p.t.date() == d and sg * (p.c - p.vwap) <= 0 and sg * (x.c - x.vwap) > 0 and (
                r_now > rsi_mid if sg > 0 else r_now < 100 - rsi_mid)
        else:  # macd_cross
            sig = sg * (m15[i - 1] - s15[i - 1]) <= 0 and sg * (m15[i] - s15[i]) > 0 and (
                r_now > rsi_mid if sg > 0 else r_now < 100 - rsi_mid)
        if not sig:
            continue
        e = x.c + sg * slip
        risk = stop_atr * x.atr
        pos = {"side": side, "sgn": sg, "entry": e, "stop": e - sg * risk, "risk": risk, "target": e + sg * 2 * risk,
               "best": e, "day": d, "opened": close_t.strftime("%Y-%m-%dT%H:%M")}
    return trades
