"""One configuration for the Curve + Momentum + Volatility engine. Every value is env-overridable (CMV_*).

These are settings chosen in advance, not fitted. The backtest (research/cmv_backtest.py) reports how each
spread method and filter performed; change a value only on that evidence.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
import os
from typing import Any, Final

SPREAD_METHODS: Final[tuple[str, ...]] = ("zscore", "carry", "carrymom")


def _env(name: str, default: Any) -> Any:
    raw = os.getenv(f"CMV_{name.upper()}")
    if raw is None or raw.strip() == "":
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return type(default)(raw.strip())


@dataclass(frozen=True, slots=True)
class CmvConfig:
    # working timeframe and momentum (component A)
    timeframe_min: int = 15          # working candles, minutes
    ma_fast: int = 20                # bars of the working timeframe
    ma_slow: int = 60
    breakout_n: int = 8              # close beyond the high/low of the previous N bars
    entry_mode: str = "breakout"     # breakout | pullback (research): dip to MA fast within pullback_band x ATR, close back
    pullback_band: float = 0.25
    vol_filter_min: float = 0.0      # research, 0 = off: enter only if the avg range of the last vol_short_days sessions
    vol_short_days: int = 5          # is at least vol_filter_min x the median range of the last vol_long_days sessions
    vol_long_days: int = 60
    daily_bias: bool = True          # also require the daily trend (close vs fast/slow daily averages) to agree
    daily_fast: int = 5              # 5/20 chosen on 62 sessions (both halves positive, lowest drawdown); 20/60 lagged the
    daily_slow: int = 20             # November fall and blocked every short breakout
    # term structure (component B)
    curve_filter: bool = True
    curve_mode: str = "require"      # require: the curve must agree | veto: neutral/unavailable curve lets momentum trade,
                                     # only a curve against the trend (or MIXED) blocks
    spread_method: str = "carrymom"  # zscore | carry | carrymom (only ~17 sessions of M1+M2 data: weak evidence)
    carry_days: int = 10             # carrymom: current spread vs the mean of the last N daily closing spreads
    z_window: int = 40               # closed working bars in the rolling mean/std of the spread
    z_level: float = 0.5             # |z| at or beyond this = tight (+) / loose (-)
    trend_bars: int = 4              # "tightening"/"loosening" = change of the curve value over this many bars ...
    z_change: float = 0.5            # ... of at least this much (z units for zscore, ATR units for carry)
    carry_rate: float = 0.07         # annual cost-of-carry rate for the carry-adjusted method
    carry_band_atr: float = 0.5      # carry method: |spread + theoretical carry| beyond this many ATR = tight/loose
    roll_trading_days: int = 5       # switch M1 -> next contract this many trading days before expiry
    # volatility sizing and exits (component C)
    atr_len: int = 14
    stop_atr: float = 2.0            # initial stop distance
    trail_atr: float = 3.0           # trailing stop distance behind the best price
    targets_atr: str = ""            # staged profit targets in ATR(at entry) from entry, e.g. "1,2,3" or "1/2/3" = T1/T2/T3;
                                     # each closes a share of the lots, the last closes the rest. "" = off (trail only)
    vol_sizing: bool = True          # off = always 1 lot (still skipped if the 1-lot stop exceeds the risk cap)
    # optional equal-liquidity open-trade protection (research; all OFF = CMV unchanged, never alters entries)
    liq_exit: bool = False           # exit open trade if a closed bar completes an opposite equal-H/L sweep-reclaim
    liq_tighten: bool = False        # tighten stop behind the opposite sweep-reclaim bar (never loosens)
    liq_reclaim_bars: int = 2        # max bars after the sweep candle for the reclaim close
    # session
    first_entry: str = "09:30"       # IST
    last_entry: str = "22:45"        # IST; the paper executor flattens at 23:15
    symbol: str = "CRUDEOILM"

    @classmethod
    def from_env(cls) -> "CmvConfig":
        base = cls()
        cfg = replace(base, **{f.name: _env(f.name, getattr(base, f.name)) for f in fields(cls)})
        if cfg.curve_mode not in ("require", "veto"):
            raise ValueError(f"CMV_CURVE_MODE must be require or veto, got {cfg.curve_mode!r}")
        if cfg.spread_method not in SPREAD_METHODS:
            raise ValueError(f"CMV_SPREAD_METHOD must be one of {SPREAD_METHODS}, got {cfg.spread_method!r}")
        cfg.target_levels()  # validate CMV_TARGETS_ATR
        return cfg

    def target_levels(self) -> list[float]:
        """The staged targets in ATR units, ascending; [] when off."""
        if not self.targets_atr.strip():
            return []
        lv = [float(x) for x in self.targets_atr.replace("/", ",").replace(";", ",").split(",") if x.strip()]
        if any(x <= 0 for x in lv) or lv != sorted(lv) or len(set(lv)) != len(lv):
            raise ValueError(f"CMV_TARGETS_ATR must be positive and rising, got {self.targets_atr!r}")
        return lv

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}
