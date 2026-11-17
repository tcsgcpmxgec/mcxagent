"""VWAP + RSI evening pullback strategy for MCX crude (owner's spec, 2026-11-17). Research only; separate from CMV.

Rules FIXED before the first run (from the owner's text):
  VWAP     session VWAP anchored at 09:00 IST from typical price x volume. The PROXY has no volume, so there it is the
           time-weighted average price (TWAP) and is labelled so. RSI = 14-period Wilder RSI.
  window   entries only from START (18:30 or 19:30) to 22:30 IST; flat at 23:15
  EIA      Wednesday release 20:00 IST (US daylight time) / 21:00 IST (standard time): no entries from 30 min before to
           30 min after; any open trade is closed 15 min before the release
  bias     LONG if the last two completed 15m closes are above VWAP and the last 15m RSI > 50 (SHORT mirrored)
  setup    on the entry timeframe (5m or 15m): a bar touches VWAP (low <= VWAP for LONG) with RSI in 40-55 (SHORT: high
           >= VWAP, RSI 45-60); then within the next 3 bars a strong confirmation candle: body >= 50% of its range,
           green and closing above VWAP for LONG (red and below for SHORT) -> enter at its close + 1 pt slippage
  stop     beyond min(VWAP, lowest low of the last 6 bars) by 0.25 ATR (entry timeframe ATR14), at least 1 ATR from entry
  exits    "target2R": stop, or the 1:2 target | "vwap_trail": stop, or a candle closing on the other side of VWAP;
           both: EIA pre-close and the 23:15 flatten. One position at a time. Costs: core.costs, 1 CRUDEOILM lot.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from core.contracts import get_multiplier
from core.costs import round_trip_cost_inr

NY: Final[ZoneInfo] = ZoneInfo("America/New_York")
SLIP: Final[float] = 1.0
FLATTEN: Final[time] = time(23, 15)
LAST_ENTRY: Final[time] = time(22, 30)


@dataclass
class B:
    t: datetime   # bar start, IST
    o: float
    h: float
    l: float
    c: float
    v: float
    vwap: float = 0.0
    rsi: float = 50.0
    atr: float = 0.0


def eia_time(d: Any) -> time | None:
    """Wednesday EIA crude inventory release in IST (10:30 New York)."""
    if d.weekday() != 2:
        return None
    return time(20, 0) if datetime(d.year, d.month, d.day, 12, tzinfo=NY).dst() else time(21, 0)


def bars_from_rows(rows5: list[dict[str, Any]], minutes: int) -> list[B]:
    """5m rows (IST datetimes) -> `minutes` bars anchored at 09:00, with session VWAP (TWAP if volume is all zero)."""
    out: list[B] = []
    cur: B | None = None
    for r in rows5:
        t = r["timestamp"]
        anchor = t.replace(hour=9, minute=0, second=0, microsecond=0)
        k = int((t - anchor) // timedelta(minutes=minutes))
        start = anchor + timedelta(minutes=minutes * k)
        if cur is None or cur.t != start:
            if cur is not None:
                out.append(cur)
            cur = B(start, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r.get("volume") or 0))
        else:
            cur.h, cur.l, cur.c = max(cur.h, float(r["high"])), min(cur.l, float(r["low"])), float(r["close"])
            cur.v += float(r.get("volume") or 0)
    if cur is not None:
        out.append(cur)
    day, pv, vv, n, tw = None, 0.0, 0.0, 0, 0.0
    for b in out:  # session VWAP up to and including this bar
        if b.t.date() != day:
            day, pv, vv, n, tw = b.t.date(), 0.0, 0.0, 0, 0.0
        tp = (b.h + b.l + b.c) / 3
        pv, vv, n, tw = pv + tp * b.v, vv + b.v, n + 1, tw + tp
        b.vwap = pv / vv if vv > 0 else tw / n
    gains = losses = 0.0
    trs: list[float] = []
    for i, b in enumerate(out):  # Wilder RSI14 and ATR14 (simple mean of true range)
        if i == 0:
            continue
        ch = b.c - out[i - 1].c
        g, lo = max(ch, 0.0), max(-ch, 0.0)
        if i <= 14:
            gains += g / 14
            losses += lo / 14
        else:
            gains = (gains * 13 + g) / 14
            losses = (losses * 13 + lo) / 14
        b.rsi = 100.0 if losses == 0 else 100 - 100 / (1 + gains / losses)
        trs.append(max(b.h - b.l, abs(b.h - out[i - 1].c), abs(b.l - out[i - 1].c)))
        b.atr = sum(trs[-14:]) / min(len(trs), 14)
    return out


def run(rows5: list[dict[str, Any]], *, entry_tf: int, start: time, exit_mode: str, symbol: str = "CRUDEOILM",
        first_day: Any = None, last_day: Any = None, slip: float = SLIP) -> list[dict[str, Any]]:
    b15 = bars_from_rows(rows5, 15)
    be = b15 if entry_tf == 15 else bars_from_rows(rows5, entry_tf)
    end15 = [x.t + timedelta(minutes=15) for x in b15]
    mult = float(get_multiplier(symbol))
    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    setup: dict[str, Any] | None = None
    j = 0  # pointer into b15 (completed bars only)
    for i, b in enumerate(be):
        d, close_t = b.t.date(), b.t + timedelta(minutes=entry_tf)
        if first_day and d < first_day or last_day and d > last_day:
            continue
        while j < len(b15) and end15[j] <= close_t:
            j += 1
        eia = eia_time(d)
        eia_dt = datetime.combine(d, eia, tzinfo=b.t.tzinfo) if eia else None
        # ---- manage an open trade on this bar (stop/target inside the bar, adverse first)
        if pos is not None:
            sgn, px, why = pos["sgn"], None, ""
            if (b.l <= pos["stop"]) if sgn > 0 else (b.h >= pos["stop"]):
                px, why = pos["stop"] - sgn * slip, "stop"
            elif exit_mode == "target2R" and ((b.h >= pos["target"]) if sgn > 0 else (b.l <= pos["target"])):
                px, why = pos["target"], "target 2R"
            elif exit_mode == "vwap_trail" and ((b.c < b.vwap) if sgn > 0 else (b.c > b.vwap)):
                px, why = b.c - sgn * slip, "closed across VWAP"
            elif eia_dt and eia_dt - timedelta(minutes=15) <= close_t < eia_dt + timedelta(minutes=entry_tf):
                px, why = b.c - sgn * slip, "EIA pre-close"
            elif close_t.time() >= FLATTEN or b.t.date() != pos["day"]:
                px, why = b.c - sgn * slip, "23:15 flatten"
            if px is not None:
                pts = sgn * (px - pos["entry"])
                cost = round_trip_cost_inr(side=pos["side"], entry=pos["entry"], exit=px, multiplier=mult, lots=1)
                trades.append({"day": str(pos["day"]), "opened": pos["opened"], "closed": close_t.strftime("%Y-%m-%dT%H:%M"),
                               "side": pos["side"], "entry": pos["entry"], "exit": round(px, 2), "pts": round(pts, 1),
                               "risk_pts": round(pos["risk"], 1), "net_inr": round(pts * mult - cost), "exit_reason": why,
                               "lots": 1})
                pos = None
            continue
        # ---- look for setups / entries
        t = close_t.time()
        in_window = start <= t <= LAST_ENTRY
        blackout = eia_dt is not None and eia_dt - timedelta(minutes=30) <= close_t <= eia_dt + timedelta(minutes=30)
        if not in_window or blackout or j < 2 or b15[j - 1].t.date() != d or b15[j - 2].t.date() != d:
            setup = None
            continue
        last, prev = b15[j - 1], b15[j - 2]
        bias = ("LONG" if last.c > last.vwap and prev.c > prev.vwap and last.rsi > 50 else
                "SHORT" if last.c < last.vwap and prev.c < prev.vwap and last.rsi < 50 else None)
        if setup is not None and (setup["side"] != bias or i - setup["i"] > 3):
            setup = None
        if setup is not None and b.atr > 0:
            rng = b.h - b.l
            strong = rng > 0 and abs(b.c - b.o) >= 0.5 * rng
            ok = strong and ((b.c > b.o and b.c > b.vwap) if setup["side"] == "LONG" else (b.c < b.o and b.c < b.vwap))
            if ok:
                sgn = 1.0 if setup["side"] == "LONG" else -1.0
                entry = b.c + sgn * slip
                swing = [x for x in be[max(0, i - 5):i + 1]]
                ref = min(b.vwap, min(x.l for x in swing)) if sgn > 0 else max(b.vwap, max(x.h for x in swing))
                stop = ref - sgn * 0.25 * b.atr
                if sgn * (entry - stop) < b.atr:
                    stop = entry - sgn * b.atr
                risk = sgn * (entry - stop)
                pos = {"side": setup["side"], "sgn": sgn, "entry": entry, "stop": stop, "risk": risk,
                       "target": entry + sgn * 2 * risk, "day": d, "opened": close_t.strftime("%Y-%m-%dT%H:%M")}
                setup = None
                continue
        if bias == "LONG" and b.l <= b.vwap and 40 <= b.rsi <= 55:
            setup = {"side": "LONG", "i": i}
        elif bias == "SHORT" and b.h >= b.vwap and 45 <= b.rsi <= 60:
            setup = {"side": "SHORT", "i": i}
    return trades


def stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"trades": 0}
    pts = [t["pts"] for t in trades]
    w = [p for p in pts if p > 0]
    lo = [p for p in pts if p <= 0]
    eq = peak = dd = 0.0
    for t in trades:
        eq += t["net_inr"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {"trades": len(trades), "win_pct": round(100 * len(w) / len(pts)),
            "avg_win_pts": round(sum(w) / len(w), 1) if w else 0.0, "avg_loss_pts": round(sum(lo) / len(lo), 1) if lo else 0.0,
            "profit_factor": round(sum(w) / -sum(lo), 2) if lo and sum(lo) < 0 else None,
            "pts_per_trade": round(sum(pts) / len(pts), 1), "net_inr": round(sum(t["net_inr"] for t in trades)),
            "max_drawdown_inr": round(dd)}
