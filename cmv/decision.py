"""The single rule set of the Curve + Momentum + Volatility engine. Pure; the live runner and the backtest both call it.

On every CLOSED working bar (`on_bar`):
  open position -> EXIT on a trend flip (momentum now points the other way) or, with the curve filter on, when the
                   curve turns against the position; otherwise HOLD
  flat          -> outside first_entry..last_entry: NONE
                   no trend / no breakout: NONE (with the reason)
                   kill switch or daily-loss limit: BLOCK
                   curve filter on and the curve does not support the side: BLOCK (logged with the curve reason);
                   with curve_mode=veto only a curve AGAINST the side (or MIXED) blocks, a neutral/unavailable
                   curve lets momentum trade alone
                   sizing under 1 lot: SKIP
                   else ENTER, stop = entry -/+ stop_atr x ATR
On every live price (`on_price`): stop hit -> EXIT; else trail the stop trail_atr x ATR(at entry) behind the best price.
Optional staged targets (`on_target`, after on_price, only with targets_atr set): at T1/T2/T3 = entry +/- k x ATR(at entry)
close that target's share of the lots; the last target closes the rest. The stop, trail and signal exits are unchanged
and keep managing whatever lots remain.
Nothing else decides a trade.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any

from cmv import curve as curve_mod
from cmv import liquidity as liq_mod
from cmv import momentum as momentum_mod
from cmv import plan as plan_mod
from cmv import sizing as sizing_mod
from cmv.bars import Bar, atr
from cmv.config import CmvConfig
from core.freshness import IST_TZ


@dataclass
class OpenTrade:
    side: str
    entry: float
    stop: float
    best: float
    lots: int
    atr: float
    opened_at: datetime | None = None
    targets_hit: int = 0             # staged targets already taken
    initial_lots: int = 0            # lots at entry (0 = same as lots)


@dataclass(frozen=True, slots=True)
class Decision:
    action: str                      # ENTER / EXIT / HOLD / BLOCK / SKIP / NONE
    side: str = ""                   # LONG / SHORT for ENTER, EXIT and BLOCK
    reason: str = ""
    lots: int = 0
    stop: float = 0.0
    context: dict[str, Any] = field(default_factory=dict)


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def on_bar(*, now: datetime, bars: list[Bar], days: list[Bar], spreads: list[float], m1_closes: list[float],
           days_between: int | None, position: OpenTrade | None, daily_spreads: list[float] | None = None, capital: float, max_risk_fraction: float,
           blocked_by_limits: str = "", cfg: CmvConfig) -> Decision:
    mom = momentum_mod.evaluate(bars, days, cfg)
    a = atr(bars, cfg.atr_len)
    cur = curve_mod.evaluate(spreads, m1_closes, days_between, a, cfg, daily_spreads)
    ctx = {"trend": mom.trend, "breakout": mom.breakout, "strength": mom.strength, "daily": mom.daily,
           "spread": cur.spread, "curve": cur.signal, "curve_value": cur.value, "curve_change": cur.change,
           "spread_method": cfg.spread_method, "atr": round(a, 2), "price": bars[-1].c if bars else None,
           "momentum_reason": mom.reason, "curve_reason": cur.reason, "curve_mode": cfg.curve_mode}
    ctx["watch"] = plan_mod.watch(bars=bars, mom=mom, cur=cur, a=a, cfg=cfg, position=position, capital=capital,
                                  max_risk_fraction=max_risk_fraction)

    if position is not None:
        opp = "DOWN" if position.side == "LONG" else "UP"
        if mom.trend == opp:
            return Decision("EXIT", position.side, f"trend flip: {mom.reason}", context=ctx)
        against = cur.supports_short if position.side == "LONG" else cur.supports_long
        if cfg.curve_filter and against:
            return Decision("EXIT", position.side, f"curve turned against the {position.side}: {cur.reason}", context=ctx)
        if (cfg.liq_exit or cfg.liq_tighten) and a > 0:
            sr = liq_mod.opposite_sweep_reclaim(bars, days, a, position.side, reclaim_bars=cfg.liq_reclaim_bars)
            if sr is not None:
                ctx["liq_sweep"] = sr.reason
                if cfg.liq_exit:
                    return Decision("EXIT", position.side,
                                    f"liquidity sweep reclaim against {position.side}: {sr.reason}", context=ctx)
                new_stop = liq_mod.tightened_stop(position.side, position.stop, bars[-1])
                if new_stop is not None:
                    ctx["liq_tighten_stop"] = new_stop
                    return Decision("HOLD", position.side,
                                    f"tightened stop to {new_stop:.2f} on {sr.reason}", stop=new_stop, context=ctx)
        return Decision("HOLD", position.side, "trend and curve still with the position", context=ctx)

    t = now.astimezone(IST_TZ).time()
    if not (_hm(cfg.first_entry) <= t <= _hm(cfg.last_entry)):
        return Decision("NONE", reason=f"outside the entry window {cfg.first_entry}-{cfg.last_entry} IST", context=ctx)
    if mom.trend == "NONE":
        return Decision("NONE", reason=f"no trend: {mom.reason}", context=ctx)
    side = "LONG" if mom.trend == "UP" else "SHORT"
    if cfg.vol_filter_min > 0:
        rng = [d.h - d.l for d in days]
        if len(rng) < cfg.vol_long_days:
            return Decision("NONE", side, f"volatility filter: {len(rng)} sessions of history, need {cfg.vol_long_days}",
                            context=ctx)
        recent = sum(rng[-cfg.vol_short_days:]) / cfg.vol_short_days
        base_rng = sorted(rng[-cfg.vol_long_days:])[cfg.vol_long_days // 2]
        ratio = recent / base_rng if base_rng > 0 else 0.0
        ctx["vol_ratio"] = round(ratio, 2)
        if ratio < cfg.vol_filter_min:
            return Decision("NONE", side, f"volatility filter: {cfg.vol_short_days}-day range {recent:.0f} is "
                            f"{ratio:.2f}x the {cfg.vol_long_days}-day median (need {cfg.vol_filter_min:g}x)", context=ctx)
    if not mom.breakout:
        return Decision("NONE", side, f"trend {mom.trend}, waiting for a {cfg.breakout_n}-bar breakout: {mom.reason}",
                        context=ctx)
    if blocked_by_limits:
        return Decision("BLOCK", side, blocked_by_limits, context=ctx)
    if cfg.curve_filter:
        ok = cur.supports_long if side == "LONG" else cur.supports_short
        against = (cur.supports_short if side == "LONG" else cur.supports_long) or cur.signal == "MIXED"
        if cfg.curve_mode == "veto" and not ok and not against:
            ctx["curve_role"] = "momentum only (curve neutral/unavailable)"
        elif not ok:
            return Decision("BLOCK", side, f"trend {mom.trend} but {cur.reason}: trend and curve disagree, staying flat",
                            context=ctx)
        else:
            ctx["curve_role"] = "curve agrees"
    sz = sizing_mod.size(symbol=cfg.symbol, capital=capital, max_risk_fraction=max_risk_fraction, atr_points=a,
                         stop_atr=cfg.stop_atr, price=bars[-1].c, vol_sizing=cfg.vol_sizing)
    ctx["lots"] = sz.lots
    ctx["sizing_reason"] = sz.reason
    if sz.lots < 1:
        return Decision("SKIP", side, sz.reason, context=ctx)
    entry = bars[-1].c
    stop = entry - sz.stop_points if side == "LONG" else entry + sz.stop_points
    why = (f"{side}: {mom.reason}; " + (f"{cur.reason} [{ctx.get('curve_role')}]; " if cfg.curve_filter else "curve filter off; ")
           + sz.reason)
    return Decision("ENTER", side, why, sz.lots, round(stop, 2), ctx)


def on_price(position: OpenTrade, price: float, cfg: CmvConfig) -> tuple[bool, str, float | None]:
    """(exit?, reason, new_stop). Stop first; then the ATR trail moves the stop, never loosening it."""
    sgn = 1.0 if position.side == "LONG" else -1.0
    if sgn * (price - position.stop) <= 0:
        return True, f"stop {position.stop:.2f} hit at {price:.2f}", None
    position.best = max(position.best, price) if sgn > 0 else min(position.best, price)
    trail = position.best - sgn * cfg.trail_atr * position.atr
    if position.atr > 0 and sgn * (trail - position.stop) > 0:
        position.stop = round(trail, 2)
        return False, f"trail {cfg.trail_atr:g} ATR behind best {position.best:.2f}", position.stop
    return False, "", None


def target_lots(initial_lots: int, n_targets: int) -> list[int]:
    """Lots each target closes: an even split, the extra lots on the earliest (most reachable) targets.
    With fewer lots than targets the later targets get none, so 1 lot exits whole at T1."""
    q, r = divmod(max(initial_lots, 0), n_targets)
    return [q + (1 if i < r else 0) for i in range(n_targets)]


def target_prices(position: OpenTrade, cfg: CmvConfig) -> list[float]:
    sgn = 1.0 if position.side == "LONG" else -1.0
    return [round(position.entry + sgn * k * position.atr, 2) for k in cfg.target_levels()] if position.atr > 0 else []


def on_target(position: OpenTrade, price: float, cfg: CmvConfig) -> tuple[int, str]:
    """(lots to close now, reason). Call after on_price returned no exit. Takes every target the price has reached
    (a gap can pass more than one); the last target closes all remaining lots. Updates targets_hit."""
    prices = target_prices(position, cfg)
    if not prices or position.lots <= 0:
        return 0, ""
    sgn = 1.0 if position.side == "LONG" else -1.0
    plan = target_lots(position.initial_lots or position.lots, len(prices))
    close, hit = 0, []
    while position.targets_hit < len(prices) and sgn * (price - prices[position.targets_hit]) >= 0:
        i = position.targets_hit
        close += plan[i]
        hit.append(f"T{i + 1} {prices[i]:.2f}")
        position.targets_hit += 1
    if not hit:
        return 0, ""
    if position.targets_hit >= len(prices):
        close = position.lots
    close = min(close, position.lots)
    return close, f"target {', '.join(hit)} ({cfg.targets_atr} ATR) reached at {price:.2f}: close {close} lot(s)"
