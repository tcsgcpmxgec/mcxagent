"""What the engine is looking for right now: entry trigger, stop, exits and target, for the dashboard and the feeds.

Pure. Computed from the same closed bars, momentum, curve and settings that cmv.decision uses at the same bar close,
so it never says something the rules would not do. It describes the NEXT working-bar close.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from cmv import sizing as sizing_mod
from cmv.bars import Bar
from cmv.config import CmvConfig
from cmv.curve import CurveState
from cmv.momentum import Momentum, _sma


def _side(kind: str, *, ready_trend: bool, trigger: float, ma_fast: float, ma_slow: float, daily: str, cur: CurveState,
          a: float, cfg: CmvConfig, lots: int, sizing_reason: str) -> dict[str, Any]:
    buy = kind == "BUY"
    want_daily = "UP" if buy else "DOWN"
    needs: list[str] = []
    if buy and not ma_fast > ma_slow:
        needs.append(f"MA{cfg.ma_fast} {ma_fast:.0f} to be above MA{cfg.ma_slow} {ma_slow:.0f}")
    if not buy and not ma_fast < ma_slow:
        needs.append(f"MA{cfg.ma_fast} {ma_fast:.0f} to be below MA{cfg.ma_slow} {ma_slow:.0f}")
    if cfg.daily_bias and daily != want_daily:
        needs.append(f"daily trend {want_daily} (now {daily})")
    supports = cur.supports_long if buy else cur.supports_short
    against = (cur.supports_short if buy else cur.supports_long) or cur.signal == "MIXED"
    curve_ok = True
    if cfg.curve_filter:
        if cfg.curve_mode == "require" and not supports:
            curve_ok = False
            needs.append(f"curve {'TIGHT/TIGHTENING' if buy else 'LOOSE/LOOSENING'} (now {cur.signal})")
        elif cfg.curve_mode == "veto" and against:
            curve_ok = False
            needs.append(f"curve not {'LOOSE/LOOSENING' if buy else 'TIGHT/TIGHTENING'} (now {cur.signal})")
    if lots < 1:
        needs.append(sizing_reason)
    sgn = 1.0 if buy else -1.0
    stop = trigger - sgn * cfg.stop_atr * a
    return {
        "ready": not needs,
        "trigger": round(trigger, 2),
        "condition": f"a {cfg.timeframe_min}m close {'above' if buy else 'below'} {trigger:.0f}",
        "stop": round(stop, 2),
        "risk_pts": round(cfg.stop_atr * a, 1),
        "lots": lots,
        "needs": needs,
        "curve_role": ("curve agrees" if supports else "momentum only (curve neutral)") if curve_ok else "blocked by curve",
        "trend_now": ready_trend,
    }


def decision_targets(position: Any, cfg: CmvConfig) -> list[float]:
    """Staged target prices of an open position (same formula as cmv.decision.target_prices)."""
    atr_ = float(getattr(position, "atr", 0) or 0)
    if atr_ <= 0:
        return []
    sgn = 1.0 if position.side == "LONG" else -1.0
    return [round(position.entry + sgn * k * atr_, 2) for k in cfg.target_levels()]


def watch(*, bars: list[Bar], mom: Momentum, cur: CurveState, a: float, cfg: CmvConfig, position: Any | None,
          capital: float, max_risk_fraction: float) -> dict[str, Any]:
    if len(bars) < max(cfg.ma_slow, cfg.breakout_n) or a <= 0:
        return {"summary": mom.reason, "next_check": None}
    last = bars[-1]
    nxt = (last.end + timedelta(minutes=cfg.timeframe_min)).strftime("%H:%M")
    window = bars[-cfg.breakout_n:]  # the range the NEXT bar must break
    hi, lo = max(b.h for b in window), min(b.l for b in window)
    closes = [b.c for b in bars]
    f, s = _sma(closes, cfg.ma_fast), _sma(closes, cfg.ma_slow)
    base = {"next_check": nxt, "atr": round(a, 1), "stop_pts": round(cfg.stop_atr * a, 1),
            "trail_pts": round(cfg.trail_atr * a, 1), "range_high": hi, "range_low": lo,
            "ma_fast": round(f, 2), "ma_slow": round(s, 2),
            "target": (", ".join(f"T{i + 1} {k:g} ATR ({k * a:.0f} pts)" for i, k in enumerate(cfg.target_levels()))
                       + f" from entry, each closing a share of the lots; the {cfg.trail_atr:g} ATR trail still runs"
                       if cfg.target_levels() else
                       f"none: a {cfg.trail_atr:g} ATR trailing stop ({cfg.trail_atr * a:.0f} pts) decides the exit")}
    if position is not None:
        side = position.side
        sgn = 1.0 if side == "LONG" else -1.0
        tps = decision_targets(position, cfg)
        exits = [f"price touches the stop {position.stop:.0f} (checked every live price)",
                 *([f"targets {', '.join(f'T{i + 1} {p:.0f}' for i, p in enumerate(tps))} "
                    f"({getattr(position, 'targets_hit', 0)} taken)"] if tps else []),
                 f"the trail moves the stop {cfg.trail_atr * position.atr:.0f} pts behind the best price ({position.best:.0f})",
                 f"a {cfg.timeframe_min}m close turns the trend {'DOWN' if sgn > 0 else 'UP'} "
                 f"(close {'below' if sgn > 0 else 'above'} MA{cfg.ma_fast} {f:.0f} with MA{cfg.ma_fast} "
                 f"{'below' if sgn > 0 else 'above'} MA{cfg.ma_slow} {s:.0f})"]
        if cfg.curve_filter:
            exits.append(f"the curve turns {'LOOSE/LOOSENING' if sgn > 0 else 'TIGHT/TIGHTENING'} (now {cur.signal})")
        exits.append("the 23:15 flatten or the daily loss limit")
        return {**base, "position": {"side": side, "entry": position.entry, "stop": position.stop, "lots": position.lots,
                                     "best": position.best, "exits": exits},
                "summary": f"In a {side}: stop {position.stop:.0f}; exits: " + "; ".join(exits[:3])}
    trigger_buy, trigger_sell = max(hi, f), min(lo, f)
    sz_b = sizing_mod.size(symbol=cfg.symbol, capital=capital, max_risk_fraction=max_risk_fraction, atr_points=a,
                           stop_atr=cfg.stop_atr, price=trigger_buy, vol_sizing=cfg.vol_sizing)
    sz_s = sizing_mod.size(symbol=cfg.symbol, capital=capital, max_risk_fraction=max_risk_fraction, atr_points=a,
                           stop_atr=cfg.stop_atr, price=trigger_sell, vol_sizing=cfg.vol_sizing)
    buy = _side("BUY", ready_trend=mom.trend == "UP", trigger=trigger_buy, ma_fast=f, ma_slow=s, daily=mom.daily,
                cur=cur, a=a, cfg=cfg, lots=sz_b.lots, sizing_reason=sz_b.reason)
    sell = _side("SELL", ready_trend=mom.trend == "DOWN", trigger=trigger_sell, ma_fast=f, ma_slow=s, daily=mom.daily,
                 cur=cur, a=a, cfg=cfg, lots=sz_s.lots, sizing_reason=sz_s.reason)
    parts = []
    for name, x in (("BUY", buy), ("SELL", sell)):
        if x["ready"]:
            parts.append(f"{name} on {x['condition']} at {nxt}, stop {x['stop']:.0f} ({x['risk_pts']:.0f} pts), "
                         f"{x['lots']} lot(s), {x['curve_role']}")
    summary = ("Looking for: " + " | ".join(parts)) if parts else (
        "Not ready: BUY needs " + ", ".join(buy["needs"]) + "; SELL needs " + ", ".join(sell["needs"]))
    return {**base, "buy": buy, "sell": sell, "position": None, "summary": summary}
