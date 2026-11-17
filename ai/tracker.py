"""Live scoring of Gemini's predictions and stop advice from the prices the engine sees. Pure; no I/O; not thread-safe
(ai.shadow holds its lock around every call).

Predictions (bar next_hour, trade-watch next_30min):
  each is tracked from the price when it was made; the highest and lowest live price are recorded until the horizon,
  then checked: direction right? (actual net move: UP / DOWN beyond SIDEWAYS_ATR x ATR, else SIDEWAYS) and did the
  price stay inside the predicted high / low?
  Head to head (bar predictions): CMV's rule position after the same bar is its call (LONG = UP, SHORT = DOWN,
  FLAT = no call) and is scored on the same move, so the two can be compared bar by bar. If no price arrives within LATE_S after the horizon (session over,
  feed gap) the prediction is EXPIRED and not scored.
Stop advice (trade-watch TIGHTEN_STOP / EXIT_NOW, bar suggested_stop tighter than CMV's, bar stance FLAT while holding):
  the first advice that would have acted wins: EXIT_NOW exits at the price when it was given; a tightened stop exits at
  its level the first time a live price touches it. At the trade's close that exit is compared, in points per lot, with
  CMV's actual final exit. ASSUMPTIONS: fills at the stop level (no slippage), partial target exits not modelled,
  costs the same either way.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import count
from typing import Any, Final

SIDEWAYS_ATR: Final[float] = 0.25
LATE_S: Final[float] = 600.0

_ids = count(1)


@dataclass
class Prediction:
    symbol: str
    source: str              # "bar" or "trade_watch"
    made_at: datetime
    end: datetime
    p0: float
    atr: float
    direction: str
    exp_high: float
    exp_low: float
    ref: str = ""            # bar_start or trade_id
    cmv_stance: str = ""     # CMV's position after the same bar (LONG / SHORT / FLAT); "" = not compared
    hi: float = 0.0
    lo: float = 0.0
    id: int = field(default_factory=lambda: next(_ids))

    def __post_init__(self) -> None:
        self.hi = self.lo = self.p0


class Predictions:
    def __init__(self) -> None:
        self.pending: list[Prediction] = []

    def add(self, *, symbol: str, source: str, made_at: datetime, minutes: int, price: float, atr: float,
            pred: dict[str, Any] | None, ref: str = "", cmv_stance: str = "") -> bool:
        if not pred or not atr or atr <= 0:
            return False
        self.pending.append(Prediction(symbol, source, made_at, made_at + timedelta(minutes=minutes), float(price), float(atr),
                                       pred["direction"], float(pred["expected_high"]), float(pred["expected_low"]), ref,
                                       cmv_stance=cmv_stance))
        return True

    def on_price(self, symbol: str, price: float, now: datetime) -> list[dict[str, Any]]:
        done, keep = [], []
        for p in self.pending:
            if p.symbol != symbol:
                keep.append(p)
                continue
            if now < p.end:
                p.hi, p.lo = max(p.hi, price), min(p.lo, price)
                keep.append(p)
                continue
            late = (now - p.end).total_seconds()
            done.append(self._check(p, price if late <= LATE_S else None))
        self.pending = keep
        return done

    @staticmethod
    def _check(p: Prediction, p_end: float | None) -> dict[str, Any]:
        base = {"event": "AI_PREDICTION_CHECK", "symbol": p.symbol, "source": p.source, "ref": p.ref,
                "made_at": p.made_at.isoformat(), "horizon_end": p.end.isoformat(), "price_at_prediction": p.p0,
                "predicted": {"direction": p.direction, "expected_high": p.exp_high, "expected_low": p.exp_low}}
        if p_end is None:
            return {**base, "status": "EXPIRED", "reason": f"no live price within {LATE_S:.0f} s after the horizon"}
        move = p_end - p.p0
        thr = SIDEWAYS_ATR * p.atr
        actual = "UP" if move >= thr else "DOWN" if move <= -thr else "SIDEWAYS"
        out = {**base, "status": "OK", "price_at_end": p_end, "actual_high": p.hi, "actual_low": p.lo,
               "actual_direction": actual, "move_atr": round(move / p.atr, 2),
               "direction_right": actual == p.direction,
               "inside_range": p.hi <= p.exp_high and p.lo >= p.exp_low,
               "high_error": round(p.hi - p.exp_high, 2), "low_error": round(p.lo - p.exp_low, 2)}
        if p.cmv_stance:
            call = {"LONG": "UP", "SHORT": "DOWN"}.get(p.cmv_stance)
            out["cmv"] = {"stance": p.cmv_stance, "call": call, "right": (actual == call) if call else None,
                          "agreed_with_gemini": call == p.direction if call else None}
        return out


@dataclass
class Advice:
    kind: str                # EXIT_NOW or TIGHTEN
    at: datetime
    price: float
    level: float | None = None
    source: str = ""
    touched_at: datetime | None = None


@dataclass
class OpenTrade:
    trade_id: str
    symbol: str
    side: str
    entry: float
    advice: list[Advice] = field(default_factory=list)


class StopAdvice:
    def __init__(self) -> None:
        self.trades: dict[str, OpenTrade] = {}

    def open(self, *, trade_id: str, symbol: str, side: str, entry: float) -> OpenTrade:
        t = self.trades.get(trade_id)
        if t is None:
            t = self.trades[trade_id] = OpenTrade(trade_id, symbol, side, float(entry))
        return t

    def add(self, trade_id: str, *, kind: str, at: datetime, price: float, level: float | None = None, source: str = "") -> bool:
        t = self.trades.get(trade_id)
        if t is None or kind not in ("EXIT_NOW", "TIGHTEN"):
            return False
        t.advice.append(Advice(kind, at, float(price), level, source))
        return True

    def on_price(self, symbol: str, price: float, now: datetime) -> None:
        for t in self.trades.values():
            if t.symbol != symbol:
                continue
            for a in t.advice:
                if a.kind == "TIGHTEN" and a.touched_at is None and a.level is not None and now > a.at:
                    if (t.side == "LONG" and price <= a.level) or (t.side == "SHORT" and price >= a.level):
                        a.touched_at = now

    def close(self, trade_id: str, exit_price: float) -> dict[str, Any] | None:
        """Outcome of following Gemini's first acting advice vs CMV's exit; None if the trade was never tracked."""
        t = self.trades.pop(trade_id, None)
        if t is None:
            return None
        sgn = 1 if t.side == "LONG" else -1
        actual = round(sgn * (float(exit_price) - t.entry), 2)
        acting = [(a.at, a.price, a) for a in t.advice if a.kind == "EXIT_NOW"]
        acting += [(a.touched_at, a.level, a) for a in t.advice if a.kind == "TIGHTEN" and a.touched_at is not None]
        out = {"advice_given": len(t.advice), "cmv_exit": float(exit_price), "cmv_points": actual}
        if not acting:
            return {**out, "result": "NOT_TRIGGERED", "note": "no Gemini exit or stop advice was hit: same result as CMV"}
        when, px, a = min(acting, key=lambda x: x[0])
        cf = round(sgn * (float(px) - t.entry), 2)
        diff = round(cf - actual, 2)
        return {**out, "result": "BETTER" if diff > 0 else "WORSE" if diff < 0 else "SAME", "advice": a.kind,
                "advice_source": a.source, "advice_at": a.at.isoformat(), "gemini_exit": float(px),
                "gemini_points": cf, "points_diff": diff}
