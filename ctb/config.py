"""Configuration for the Candlestick Trading Bible (CTB) engine.

All defaults match the book's core rules (21/8 EMA, 50-61.8% Fib, >= 2:1 R:R, <= 2% risk/trade,
no trading in chop or mid-range) and can be overridden via ``CTB_*`` environment variables.
Live execution defaults to OFF (``CTB_ENABLED=false``) until validated and explicitly enabled.
"""

from __future__ import annotations

from dataclasses import dataclass
import os


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


@dataclass(frozen=True, slots=True)
class CtbConfig:
    enabled: bool = False
    capital_inr: float = 40000.0
    max_risk_fraction: float = 0.02        # book p.135: risk <= 2% per trade
    max_lots: int = 2
    vol_sizing: bool = True

    timeframe_min: int = 15
    atr_period: int = 14
    ema_fast: int = 8                      # book p.96, 117: 8 & 21 MA
    ema_slow: int = 21                     # book p.89-91, 96, 117-118: 21 MA dynamic S&R
    swing_k: int = 2                       # confirmed swing pivots (strictly k bars delayed)

    # Key levels & wick clusters
    level_lookback_bars: int = 96          # ~1.5-2 MCX sessions of 15m bars
    cluster_tol_atr: float = 0.35          # wick cluster tolerance (~10 pts when ATR ~30)
    cluster_min_touches: int = 2           # book p.63, 103: >= 2 touches define S&R
    level_proximity_atr: float = 0.50      # max distance from level/EMA/Fib to qualify

    # Pattern geometry (book p.16-44, 81-155)
    pin_wick_ratio: float = 0.55           # rejection tail >= 55% of total bar range
    pin_body_max_ratio: float = 0.35       # real body <= 35% of range
    pin_tail_to_body: float = 2.0          # book p.37: shadow >= 2x real body
    pin_nose_max_ratio: float = 0.25       # opposing shadow <= 25% of range
    pin_min_range_atr: float = 0.50
    engulf_min_body_ratio: float = 0.50
    engulf_min_range_atr: float = 0.60
    inside_mother_min_atr: float = 0.70

    # Context, confluence & risk/reward (book p.68-75, 96-98, 133-135, 160-165)
    min_confluence: int = 2
    min_rr: float = 2.0                    # book p.133, 163: minimum 2:1 reward-to-risk
    default_rr: float = 2.5                # target multiple when no closer opposing level
    stop_buffer_pts: float = 1.0           # stop placed beyond tail/pattern extreme
    min_stop_atr: float = 0.50
    max_stop_atr: float = 2.50
    breakeven_r: float = 0.0               # 0 = set-and-forget (book p.135); >0 = move to BE at kR
    trail_atr: float = 0.0                 # 0 = fixed target/stop (book p.135); >0 = ATR trail after 1R

    # Pattern & mode toggles
    allow_pin_bar: bool = True
    pin_confirm: bool = True               # require next-bar handover close past pin bar (15m noise filter)
    allow_engulfing: bool = True
    allow_inside_break: bool = True
    allow_inside_fakey: bool = True
    allow_range_trades: bool = True
    require_htf_align: bool = True
    block_opposing_cluster: bool = True
    block_counter_day: bool = False        # block entries opposing today's Day Trend (VWAP + 1H slope + PDC)

    # Session window (IST)
    entry_start: str = "09:30"
    entry_end: str = "22:30"
    flatten_at: str = "23:15"
    max_trades_per_side_per_day: int = 2
    reentry_cooldown_bars: int = 2

    @classmethod
    def from_env(cls) -> "CtbConfig":
        return cls(
            enabled=_bool("CTB_ENABLED", False),
            capital_inr=_float("CTB_CAPITAL_INR", 40000.0),
            max_risk_fraction=_float("CTB_RISK_FRACTION", 0.02),
            max_lots=max(1, _int("CTB_MAX_LOTS", 2)),
            vol_sizing=_bool("CTB_VOL_SIZING", True),
            timeframe_min=_int("CTB_TIMEFRAME_MIN", 15),
            min_confluence=max(1, _int("CTB_MIN_CONFLUENCE", 2)),
            min_rr=_float("CTB_MIN_RR", 2.0),
            default_rr=_float("CTB_DEFAULT_RR", 2.5),
            stop_buffer_pts=_float("CTB_STOP_BUFFER_PTS", 1.0),
            min_stop_atr=_float("CTB_MIN_STOP_ATR", 0.50),
            max_stop_atr=_float("CTB_MAX_STOP_ATR", 2.50),
            breakeven_r=_float("CTB_BREAKEVEN_R", 0.0),
            trail_atr=_float("CTB_TRAIL_ATR", 0.0),
            allow_pin_bar=_bool("CTB_ALLOW_PIN_BAR", True),
            pin_confirm=_bool("CTB_PIN_CONFIRM", True),
            allow_engulfing=_bool("CTB_ALLOW_ENGULFING", True),
            allow_inside_break=_bool("CTB_ALLOW_INSIDE_BREAK", True),
            allow_inside_fakey=_bool("CTB_ALLOW_INSIDE_FAKEY", True),
            allow_range_trades=_bool("CTB_ALLOW_RANGE_TRADES", True),
            require_htf_align=_bool("CTB_REQUIRE_HTF_ALIGN", True),
            block_opposing_cluster=_bool("CTB_BLOCK_OPPOSING_CLUSTER", True),
            block_counter_day=_bool("CTB_BLOCK_COUNTER_DAY", False),
            entry_start=os.getenv("CTB_ENTRY_START", "09:30").strip(),
            entry_end=os.getenv("CTB_ENTRY_END", "22:30").strip(),
            flatten_at=os.getenv("CTB_FLATTEN_AT", "23:15").strip(),
            max_trades_per_side_per_day=max(1, _int("CTB_MAX_TRADES_SIDE", 2)),
            reentry_cooldown_bars=max(0, _int("CTB_COOLDOWN_BARS", 2)),
        )
