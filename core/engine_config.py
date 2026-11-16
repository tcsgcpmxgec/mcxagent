"""Engine settings in one place. Every value is a NAMED ASSUMPTION chosen before looking at results,
overridable by env (ENGINE_*), and can be overridden in code for the replay sweep with `use(cfg)`.

Switch any upgrade off without a rebuild, e.g. ENGINE_TREND_MODE=half, ENGINE_CANDLE_FILTER=off,
ENGINE_PROB_MODE=assumed, ENGINE_PLAN_MODE=levels, ENGINE_MIN_STOP_ATR=0.5.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Iterator

PLAN_MODES = ("levels", "points", "atr")
TREND_MODES = ("fast", "half")
PROB_MODES = ("measured", "assumed")
PA_MODES = ("off", "confirm")


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _s(name: str, default: str, allowed: tuple[str, ...]) -> str:
    v = (os.getenv(name, "") or default).strip().lower()
    return v if v in allowed else default


def _b(name: str, default: bool) -> bool:
    raw = (os.getenv(name, "") or "").strip().lower()
    return default if not raw else raw in ("1", "true", "yes", "on")


@dataclass(frozen=True, slots=True)
class EngineConfig:
    # Stop / target
    plan_mode: str = "levels"        # levels: beyond nearest level | points: fixed points | atr: volatility based
    stop_points: float = 50.0        # points mode
    target_points: float = 75.0      # points mode
    atr_stop_mult: float = 1.5       # atr mode: stop = mult * ATR
    atr_target_rr: float = 1.5       # atr mode: target = rr * stop
    min_stop_atr: float = 1.0        # levels mode floor (was 0.5, inside 5-minute noise)
    max_stop_atr: float = 2.5        # levels mode: farther structure is rejected
    min_stop_points: float = 0.0     # absolute floor in crude points, all modes (0 = off)
    max_stop_points: float = 0.0     # absolute cap in crude points, all modes (0 = off)
    min_rr: float = 1.5
    min_reward_points: float = 0.0   # levels mode: the immediate opposing zone must be at least this far (0 = off)
    # Trend / entry
    trend_mode: str = "fast"         # fast: swing structure + VWAP side/slope + opening range | half: old half-window test
    candle_filter: bool = True       # close position, wick rejection at the nearest level
    max_extension_atr: float = 2.0   # skip entries stretched more than this many ATR from VWAP (0 = off)
    price_action: str = "off"        # off: patterns are shown and logged only | confirm: an entry needs a confirming pattern
    pa_min_confirmations: int = 1
    level_mode: str = "raw"          # raw: every swing counts | zones: nearby levels merged, micro swings dropped
    # Range mode (trend NEUTRAL): bounce off the nearest significant level
    range_mode: str = "off"          # off | on
    range_near_atr: float = 0.5
    range_buffer_atr: float = 0.3
    range_target_points: float = 12.0
    range_min_stop_points: float = 8.0
    range_max_stop_points: float = 25.0
    range_min_rr: float = 0.6
    range_min_reward_points: float = 15.0   # ~2x the round-trip cost (7-8 pts): a smaller target cannot win net
    # Reversal (core.reversal): a fresh break of session structure against a lagging trend read
    reversal_mode: str = "off"       # off | on
    # Location (owner's rule, 2026-11-16): never sell into support or buy into resistance
    min_room_points: float = 0.0     # trend/reversal entry needs this much room to the next significant zone (0 = off)
    bounce_mode: str = "off"         # off | any: when the trend entry is not valid, trade the bounce at the level in ANY trend
    # Position handling
    flip_on_signal: bool = False     # a valid opposite signal closes the open trade (managed exit) and opens the new side
    cooldown_same_side: bool = False # the cooldown after a loss blocks only the side that lost
    # Strategy: classic = trend/levels engine above; mtf = multi-timeframe structure only (core.mtf), no fixed target
    strategy: str = "classic"
    # Probability
    prob_mode: str = "measured"      # measured: counted from paper trades | assumed: old guessed number
    min_trades_for_prob: int = 30
    # Risk
    max_risk_fraction: float = 0.02


def from_env() -> EngineConfig:
    return EngineConfig(
        plan_mode=_s("ENGINE_PLAN_MODE", "levels", PLAN_MODES),
        stop_points=_f("ENGINE_STOP_POINTS", 50.0),
        target_points=_f("ENGINE_TARGET_POINTS", 75.0),
        atr_stop_mult=_f("ENGINE_ATR_STOP_MULT", 1.5),
        atr_target_rr=_f("ENGINE_ATR_TARGET_RR", 1.5),
        min_stop_atr=_f("ENGINE_MIN_STOP_ATR", 1.0),
        max_stop_atr=_f("ENGINE_MAX_STOP_ATR", 2.5),
        min_stop_points=_f("ENGINE_MIN_STOP_POINTS", 0.0),
        max_stop_points=_f("ENGINE_MAX_STOP_POINTS", 0.0),
        min_rr=_f("ENGINE_MIN_RR", 1.5),
        min_reward_points=_f("ENGINE_MIN_REWARD_POINTS", 0.0),
        trend_mode=_s("ENGINE_TREND_MODE", "fast", TREND_MODES),
        candle_filter=_b("ENGINE_CANDLE_FILTER", True),
        max_extension_atr=_f("ENGINE_MAX_EXTENSION_ATR", 2.0),
        price_action=_s("ENGINE_PRICE_ACTION", "off", PA_MODES),
        pa_min_confirmations=int(_f("ENGINE_PA_MIN", 1)),
        level_mode=_s("ENGINE_LEVEL_MODE", "raw", ("raw", "zones")),
        range_mode=_s("ENGINE_RANGE_MODE", "off", ("off", "on")),
        range_near_atr=_f("ENGINE_RANGE_NEAR_ATR", 0.5),
        range_buffer_atr=_f("ENGINE_RANGE_BUFFER_ATR", 0.3),
        range_target_points=_f("ENGINE_RANGE_TARGET_POINTS", 12.0),
        range_min_stop_points=_f("ENGINE_RANGE_MIN_STOP_POINTS", 8.0),
        range_max_stop_points=_f("ENGINE_RANGE_MAX_STOP_POINTS", 25.0),
        range_min_rr=_f("ENGINE_RANGE_MIN_RR", 0.6),
        range_min_reward_points=_f("ENGINE_RANGE_MIN_REWARD_POINTS", 15.0),
        reversal_mode=_s("ENGINE_REVERSAL_MODE", "off", ("off", "on")),
        min_room_points=_f("ENGINE_MIN_ROOM_POINTS", 0.0),
        bounce_mode=_s("ENGINE_BOUNCE_MODE", "off", ("off", "any")),
        flip_on_signal=_b("ENGINE_FLIP_ON_SIGNAL", False),
        cooldown_same_side=_b("ENGINE_COOLDOWN_SAME_SIDE", False),
        strategy=_s("ENGINE_STRATEGY", "classic", ("classic", "mtf")),
        prob_mode=_s("ENGINE_PROB_MODE", "measured", PROB_MODES),
        min_trades_for_prob=int(_f("ENGINE_MIN_TRADES_FOR_PROB", 30)),
        max_risk_fraction=_f("MAX_RISK_FRACTION", 0.02),
    )


_override: EngineConfig | None = None


def get() -> EngineConfig:
    return _override if _override is not None else from_env()


@contextmanager
def use(cfg: EngineConfig) -> Iterator[EngineConfig]:
    """Run a block (the replay sweep) under an explicit config; restores the previous one afterwards."""
    global _override
    prev, _override = _override, cfg
    try:
        yield cfg
    finally:
        _override = prev


def legacy() -> EngineConfig:
    """The engine as it was before the upgrade, for comparison in the sweep."""
    return replace(EngineConfig(), trend_mode="half", candle_filter=False, max_extension_atr=0.0,
                   prob_mode="assumed", min_stop_atr=0.5, max_stop_atr=2.0)
