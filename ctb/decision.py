"""One rule set for *The Candlestick Trading Bible* (CTB) engine. Pure, deterministic.

Both the live standalone paper book (``ctb.live``) and the historical backtest
(``research.ctb_backtest``) call these exact ``on_bar`` and ``on_price`` functions.

Decision pipeline on every closed 15m bar:
  1. Hard gates: kill switch, daily loss limit, entry window (09:30-22:30 IST), flatten (23:15 IST), min bars.
  2. Top-down HTF analysis (prior sessions + completed 1H bars) and 15m Market Structure (regime + stage).
  3. Stage vetoes from the book:
       - CHOP -> stay away (p.68-69)
       - Mid-RANGE -> trade only at support/resistance edges (p.160)
       - EXHAUSTION in trade direction -> do not chase late moves (p.21, 55)
  4. Key levels built strictly from prior closed bars: Wick-Cluster S&R, Broken-Level Role Reversal,
     Supply/Demand zones, Swings, HTF levels, plus dynamic 8/21 EMA and 50-61.8% Fib retracement.
  5. Candlestick signal detection: Pin Bar, Engulfing Bar, Inside-Bar False Breakout (Fakey), Inside-Bar Breakout.
  6. Context + Top-Down HTF + Confluence scoring (>= ``min_confluence``) + opposing wick-cluster veto.
  7. Protective stop beyond tail/pattern extreme, target at next opposing level, minimum ``min_rr`` (2:1).
  8. Risk-based position sizing via ``cmv.sizing`` (capped by margin & ``max_lots``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Sequence

from cmv import sizing as sizing_mod
from cmv.bars import Bar, atr
from core.freshness import IST_TZ
from ctb.config import CtbConfig
from ctb.levels import (
    KeyLevel,
    build_levels,
    find_sweep_reclaims,
    matching_levels,
    next_target_level,
    opposing_cluster_ahead,
    pool_stop,
)
from ctb.patterns import PatternSignal, detect_all, sweep_signal
from ctb.structure import HtfContext, MarketStructure, analyze_structure, htf_bias

MIN_BARS = 30


@dataclass(frozen=True, slots=True)
class OpenTrade:
    side: str                  # LONG | SHORT
    entry: float
    stop: float
    target: float
    lots: int
    atr: float
    pattern: str
    risk_points: float
    peak: float
    be_moved: bool = False


@dataclass(frozen=True, slots=True)
class CtbDecision:
    action: str                # ENTER | HOLD | BLOCK | SKIP | NONE
    side: str                  # LONG | SHORT | ""
    pattern: str               # PIN_BAR | ENGULFING | INSIDE_FAKEY | INSIDE_BREAK | ""
    reason: str
    entry: float = 0.0
    stop: float = 0.0
    target: float = 0.0
    rr: float = 0.0
    lots: int = 0
    risk_points: float = 0.0
    regime: str = ""
    stage: str = ""
    htf_bias: str = ""
    confluence: tuple[str, ...] = ()
    atr: float = 0.0


def _hm(spec: str) -> time:
    hh, mm = spec.split(":")
    return time(int(hh), int(mm))


def on_price(trade: OpenTrade, ltp: float, cfg: CtbConfig) -> tuple[bool, str, float | None]:
    """Check protective stop, profit target, and optional breakeven/trail on every live price.

    Returns ``(exit_hit, reason, new_stop_or_None)``.
    Default book rule (p.135): set protective stop and profit target and let the market decide.
    """
    sgn = 1.0 if trade.side == "LONG" else -1.0
    if sgn * (ltp - trade.stop) <= 0:
        return True, f"stop {trade.stop:.1f} hit at {ltp:.1f}", None
    if trade.target > 0 and sgn * (ltp - trade.target) >= 0:
        return True, f"target {trade.target:.1f} reached at {ltp:.1f}", None

    new_stop: float | None = None
    best = max(trade.peak, ltp) if sgn > 0 else min(trade.peak, ltp)
    gain = sgn * (best - trade.entry)

    # Optional breakeven move after reaching breakeven_r * risk
    if cfg.breakeven_r > 0 and trade.risk_points > 0 and not trade.be_moved:
        if gain >= cfg.breakeven_r * trade.risk_points:
            be_px = round(trade.entry, 2)
            if sgn * (be_px - trade.stop) > 0:
                new_stop = be_px

    # Optional ATR trailing stop after 1R gain
    if cfg.trail_atr > 0 and trade.atr > 0 and trade.risk_points > 0 and gain >= trade.risk_points:
        cand = round(best - sgn * cfg.trail_atr * trade.atr, 2)
        base = new_stop if new_stop is not None else trade.stop
        if sgn * (cand - base) > 0:
            new_stop = cand

    return False, "", new_stop


def _evaluate_candidate(
    sig: PatternSignal,
    bar: Bar,
    atr_val: float,
    htf: HtfContext,
    struct: MarketStructure,
    levels: Sequence[KeyLevel],
    cfg: CtbConfig,
    sweep_sides: frozenset[str] = frozenset(),
) -> tuple[bool, str, tuple[str, ...], float, float, float, float]:
    """Validate one pattern candidate against structure, HTF, levels, confluence & R:R.

    Returns ``(ok, reason, confluence, stop, target, rr, risk_pts)``.
    """
    side = sig.side
    sgn = 1.0 if side == "LONG" else -1.0
    entry = bar.c
    factors: list[str] = []

    # 1. Stage-specific vetoes (book p.55, 68-69, 160)
    if struct.stage == "EXHAUSTION":
        if (struct.regime == "TREND_UP" and side == "LONG") or (struct.regime == "TREND_DOWN" and side == "SHORT"):
            return False, f"exhaustion in {side} direction", (), 0.0, 0.0, 0.0, 0.0
    if struct.stage == "IMPULSE":
        if (struct.regime == "TREND_UP" and side == "LONG") or (struct.regime == "TREND_DOWN" and side == "SHORT"):
            return False, "late in impulse — wait for retracement to a level", (), 0.0, 0.0, 0.0, 0.0

    # 2. Match static levels (wick clusters, role reversal, S&D, swings, HTF)
    hits = matching_levels(side, sig.zone_low, sig.zone_high, levels, atr_val, cfg)
    sources = {lv.source for lv in hits}
    has_htf_level = "HTF" in sources
    has_role_rev = any(lv.role_reversed or lv.source == "ROLE_REVERSAL" for lv in hits)
    has_wick_cluster = any(lv.source == "WICK_CLUSTER" and lv.touches >= cfg.cluster_min_touches for lv in hits)
    has_sd = "SUPPLY_DEMAND" in sources
    has_swing = "SWING" in sources

    if has_role_rev:
        factors.append("ROLE_REVERSAL")
    if has_wick_cluster:
        factors.append("WICK_CLUSTER")
    if has_htf_level:
        factors.append("HTF_LEVEL")
    if has_sd:
        factors.append("SUPPLY_DEMAND")
    if has_swing and not (has_role_rev or has_wick_cluster):
        factors.append("SWING_SR")

    # 3. Dynamic levels in trending markets: 21 EMA (and 8 EMA) + 50-61.8% Fib (book p.89-91, 96, 117-121, 154)
    prox = cfg.level_proximity_atr * atr_val
    in_trend_dir = (struct.regime == "TREND_UP" and side == "LONG") or (struct.regime == "TREND_DOWN" and side == "SHORT")
    counter_trend = (struct.regime == "TREND_UP" and side == "SHORT") or (struct.regime == "TREND_DOWN" and side == "LONG")

    if in_trend_dir:
        factors.append("TREND_ALIGN")
        if sig.zone_low - prox <= struct.ema21 <= sig.zone_high + prox:
            factors.append("EMA_21")
        elif sig.zone_low - 0.35 * atr_val <= struct.ema8 <= sig.zone_high + 0.35 * atr_val:
            factors.append("EMA_8")
        if struct.fib_50 is not None and struct.fib_618 is not None:
            f_lo, f_hi = min(struct.fib_50, struct.fib_618), max(struct.fib_50, struct.fib_618)
            if sig.zone_low - prox <= f_hi and sig.zone_high + prox >= f_lo:
                factors.append("FIB_50_618")

    # 4. Regime context rules
    if struct.regime == "RANGE":
        if not cfg.allow_range_trades:
            return False, "range trading disabled", (), 0.0, 0.0, 0.0, 0.0
        if struct.range_low is not None and struct.range_high is not None:
            r_h = struct.range_high - struct.range_low
            edge_band = max(prox, 0.25 * r_h)
            at_low = sig.zone_low <= struct.range_low + edge_band
            at_high = sig.zone_high >= struct.range_high - edge_band
            is_break_out = sig.pattern == "INSIDE_BREAK" and struct.stage == "BREAKOUT"
            if side == "LONG" and at_low:
                factors.append("RANGE_EDGE")
            elif side == "SHORT" and at_high:
                factors.append("RANGE_EDGE")
            elif is_break_out:
                factors.append("RANGE_BREAKOUT")
            else:
                return False, "inside range — trade only at support/resistance edges", (), 0.0, 0.0, 0.0, 0.0
        elif not hits:
            return False, "range trade without key S&R level", (), 0.0, 0.0, 0.0, 0.0

    elif counter_trend:
        # Book p.74-75: counter-trend requires a major HTF level or strong multi-touch extreme rejection
        if not (has_htf_level or (has_wick_cluster and struct.stage == "EXHAUSTION")):
            return False, f"counter-trend {side} against {struct.regime} without major HTF/exhaustion level", (), 0.0, 0.0, 0.0, 0.0
        factors.append("COUNTER_AT_MAJOR")

    # Must have at least ONE concrete price level (never trade a naked candlestick in mid-air, p.85, 146)
    level_tags = {"ROLE_REVERSAL", "WICK_CLUSTER", "HTF_LEVEL", "SUPPLY_DEMAND", "SWING_SR", "EMA_21", "EMA_8", "FIB_50_618", "RANGE_EDGE", "RANGE_BREAKOUT"}
    if not any(f in level_tags for f in factors):
        return False, f"{sig.pattern} not at any key level/EMA/Fib", (), 0.0, 0.0, 0.0, 0.0

    # 5. Top-Down HTF alignment (book p.70-75)
    htf_aligned = (htf.bias == "UP" and side == "LONG") or (htf.bias == "DOWN" and side == "SHORT")
    htf_opposed = (htf.bias == "UP" and side == "SHORT") or (htf.bias == "DOWN" and side == "LONG")
    if htf_aligned:
        factors.append("HTF_ALIGN")
    elif htf_opposed and cfg.require_htf_align:
        # Book p.74-75 allows counter-HTF only directly off a major HTF S&R level
        if not has_htf_level:
            return False, f"HTF {htf.bias} opposes {side} without HTF level", (), 0.0, 0.0, 0.0, 0.0

    if sig.strong_color and sig.pattern == "PIN_BAR":
        factors.append("STRONG_COLOR")
    # Research switch (default OFF): a fresh sweep-and-reclaim on this side counts as one more factor
    if cfg.sweep_confluence and side in sweep_sides and sig.pattern != "SWEEP_RECLAIM":
        factors.append("LIQ_SWEEP")

    # 6. Minimum confluence check (book p.96-97, 146-147, 155)
    need_conf = cfg.min_confluence + (1 if counter_trend else 0)
    if len(factors) < need_conf:
        return False, f"confluence {len(factors)} < {need_conf} ({','.join(factors)})", tuple(factors), 0.0, 0.0, 0.0, 0.0

    # 7. Protective stop beyond tail / pattern extreme + buffer (book p.93, 134, 165)
    stop = round(sig.stop_ref - sgn * cfg.stop_buffer_pts, 2)
    risk = sgn * (entry - stop)
    if risk <= 0:
        return False, "invalid stop side", tuple(factors), 0.0, 0.0, 0.0, 0.0
    if risk < cfg.min_stop_atr * atr_val:
        # Floor tiny noise stop to min_stop_atr
        stop = round(entry - sgn * cfg.min_stop_atr * atr_val, 2)
        risk = sgn * (entry - stop)
    # Research switch (default OFF): stop just inside a same-side wick cluster moves past it; width/R:R checks follow
    if cfg.sweep_stop:
        stop = pool_stop(side, stop, levels, atr_val, cfg)
        risk = sgn * (entry - stop)
    if risk > cfg.max_stop_atr * atr_val:
        return False, f"stop too wide ({risk:.1f} pts = {risk/atr_val:.2f} ATR > {cfg.max_stop_atr})", tuple(factors), stop, 0.0, 0.0, risk

    # 8. Opposing wick-cluster veto (2026-11-17_20_book_reading.md: never enter into an opposing cluster)
    if cfg.block_opposing_cluster:
        wall = opposing_cluster_ahead(side, entry, risk, levels)
        if wall is not None:
            return (
                False,
                f"blocked by opposing {wall.source} ({wall.touches} touches) at {wall.price:.1f}",
                tuple(factors),
                stop,
                0.0,
                0.0,
                risk,
            )

    # 9. Target at next opposing level & >= min_rr (book p.93, 133-134, 163)
    target, rr, tgt_src = next_target_level(side, entry, risk, levels, struct, cfg)
    if rr < cfg.min_rr:
        return (
            False,
            f"R:R {rr:.2f} < {cfg.min_rr:.1f} (target {target:.1f} via {tgt_src})",
            tuple(factors),
            stop,
            target,
            rr,
            risk,
        )

    return True, f"{sig.detail} | {tgt_src}", tuple(factors), stop, target, rr, risk


def on_bar(
    bars15: Sequence[Bar],
    daily_bars: Sequence[Bar],
    open_trade: OpenTrade | None,
    now: datetime,
    cfg: CtbConfig,
    *,
    symbol: str = "CRUDEOILM",
    capital: float | None = None,
    trades_today_by_side: dict[str, int] | None = None,
    bars_since_last_exit: int = 999,
    daily_loss_reason: str = "",
    kill_switch: bool = False,
) -> CtbDecision:
    """Evaluate one closed 15-minute bar using the Candlestick Trading Bible rules."""
    ist = now.astimezone(IST_TZ)
    t = ist.time()

    if len(bars15) < MIN_BARS:
        return CtbDecision("NONE", "", "", f"warming up ({len(bars15)}/{MIN_BARS} closed 15m bars)")

    atr_val = atr(list(bars15), cfg.atr_period)
    if atr_val <= 0:
        return CtbDecision("NONE", "", "", "ATR unavailable")

    htf = htf_bias(bars15, daily_bars, atr_val)
    struct = analyze_structure(bars15, atr_val, cfg)
    common = dict(regime=struct.regime, stage=struct.stage, htf_bias=htf.bias, atr=round(atr_val, 2))

    # Manage open position: book p.135 "set protective stop and profit target, hands off"
    # Optional research switches (default OFF): exit or tighten stop on an opposite wick-cluster sweep-reclaim
    if open_trade is not None:
        if cfg.sweep_exit or cfg.sweep_tighten:
            opp_side = "SHORT" if open_trade.side == "LONG" else "LONG"
            opp_sweeps = [s for s in find_sweep_reclaims(bars15, atr_val, cfg) if s.side == opp_side]
            if opp_sweeps:
                sw = opp_sweeps[0]
                lvl = sw.pool_hi if sw.side == "SHORT" else sw.pool_lo
                why = (f"opposite wick-cluster sweep reclaim ({sw.touches} touches @ {lvl:.1f}, "
                       f"ext {sw.extreme:.1f}, close {bars15[-1].c:.1f})")
                if cfg.sweep_exit:
                    return CtbDecision(
                        "EXIT", open_trade.side, open_trade.pattern, why,
                        entry=open_trade.entry, stop=open_trade.stop, target=open_trade.target,
                        lots=open_trade.lots, **common,
                    )
                sgn = 1.0 if open_trade.side == "LONG" else -1.0
                cand = round((bars15[-1].l - cfg.stop_buffer_pts) if sgn > 0 else (bars15[-1].h + cfg.stop_buffer_pts), 2)
                if sgn * (cand - open_trade.stop) > 0:
                    return CtbDecision(
                        "HOLD", open_trade.side, open_trade.pattern,
                        f"tightened stop to {cand:.2f} on {why}",
                        entry=open_trade.entry, stop=cand, target=open_trade.target,
                        lots=open_trade.lots, **common,
                    )
        return CtbDecision("HOLD", open_trade.side, open_trade.pattern, f"holding {open_trade.side} ({open_trade.pattern}); {struct.detail}", **common)

    # Hard risk & session gates
    if kill_switch:
        return CtbDecision("BLOCK", "", "", "TRADING_KILL_SWITCH active", **common)
    if daily_loss_reason:
        return CtbDecision("BLOCK", "", "", daily_loss_reason, **common)
    if t < _hm(cfg.entry_start) or t > _hm(cfg.entry_end):
        return CtbDecision("NONE", "", "", f"outside entry window {cfg.entry_start}-{cfg.entry_end}", **common)
    if bars_since_last_exit < cfg.reentry_cooldown_bars:
        return CtbDecision("NONE", "", "", f"cooldown ({bars_since_last_exit}/{cfg.reentry_cooldown_bars} bars)", **common)

    # Market structure veto: never trade choppy markets (book p.68-69)
    if struct.regime == "CHOP":
        return CtbDecision("NONE", "", "", f"choppy market — stay away ({struct.detail})", **common)

    # Detect candlestick patterns on the newly closed bar
    signals = detect_all(bars15, atr_val, cfg)
    # Research switches (default OFF): liquidity sweep of a wick cluster (research/ctb_sweep.py)
    sweeps = find_sweep_reclaims(bars15, atr_val, cfg) if (cfg.sweep_pattern or cfg.sweep_confluence) else []
    if cfg.sweep_pattern:
        signals = signals + [sweep_signal(s.side, s.pool_lo, s.pool_hi, s.touches, s.extreme, bars15[-1], atr_val, cfg)
                             for s in sweeps]
    sweep_sides = frozenset(s.side for s in sweeps)
    if not signals:
        return CtbDecision("NONE", "", "", f"no candlestick signal ({struct.detail})", **common)

    levels = build_levels(bars15, atr_val, htf, struct, cfg)
    day_tr = None
    if cfg.block_counter_day:
        from core.day_trend import evaluate_day_trend

        day_tr = evaluate_day_trend(bars15, atr_val, daily_bars)
    bar = bars15[-1]
    side_counts = trades_today_by_side or {}
    cap = cfg.capital_inr if capital is None else capital

    best_entry: tuple[int, CtbDecision] | None = None
    last_skip: CtbDecision | None = None

    for sig in signals:
        if side_counts.get(sig.side, 0) >= cfg.max_trades_per_side_per_day:
            last_skip = CtbDecision(
                "SKIP", sig.side, sig.pattern,
                f"max {cfg.max_trades_per_side_per_day} {sig.side} trades/day reached",
                **common,
            )
            continue

        if day_tr is not None and (
            (sig.side == "LONG" and day_tr.direction == "DOWN")
            or (sig.side == "SHORT" and day_tr.direction == "UP")
        ):
            last_skip = CtbDecision(
                "SKIP", sig.side, sig.pattern,
                f"CTB_BLOCK_COUNTER_DAY: {sig.side} opposes {day_tr.detail}",
                **common,
            )
            continue

        ok, why, conf, stop, target, rr, risk = _evaluate_candidate(sig, bar, atr_val, htf, struct, levels, cfg,
                                                                   sweep_sides)
        if not ok:
            last_skip = CtbDecision(
                "SKIP", sig.side, sig.pattern, why,
                entry=bar.c, stop=stop, target=target, rr=round(rr, 2),
                risk_points=round(risk, 2), confluence=conf, **common,
            )
            continue

        sz = sizing_mod.size(
            symbol=symbol,
            capital=cap,
            max_risk_fraction=cfg.max_risk_fraction,
            atr_points=risk,          # pass exact structural stop distance directly
            stop_atr=1.0,
            price=bar.c,
            vol_sizing=cfg.vol_sizing,
        )
        lots = min(sz.lots, cfg.max_lots)
        if lots < 1:
            last_skip = CtbDecision(
                "SKIP", sig.side, sig.pattern, sz.reason,
                entry=bar.c, stop=stop, target=target, rr=round(rr, 2),
                risk_points=round(risk, 2), confluence=conf, **common,
            )
            continue

        dec = CtbDecision(
            action="ENTER",
            side=sig.side,
            pattern=sig.pattern,
            reason=f"{why} | conf={','.join(conf)} | R:R={rr:.2f} | {sz.reason}",
            entry=round(bar.c, 2),
            stop=stop,
            target=target,
            rr=round(rr, 2),
            lots=lots,
            risk_points=round(risk, 2),
            confluence=conf,
            **common,
        )
        score = len(conf) * 10 + (2 if sig.pattern == "INSIDE_FAKEY" else 1 if sig.pattern == "PIN_BAR" else 0)
        if best_entry is None or score > best_entry[0]:
            best_entry = (score, dec)

    if best_entry is not None:
        return best_entry[1]
    if last_skip is not None:
        return last_skip
    return CtbDecision("NONE", "", "", f"no qualifying setup ({struct.detail})", **common)
