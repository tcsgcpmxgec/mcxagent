"""Vectorized NumPy/Pandas Quantitative Engine (`quant_engine.py`).

Accepts the exact DataFrame structure returned by `data_feed.py`
(`["timestamp", "open", "high", "low", "close", "volume", "oi"]`) and executes
vectorized calculations for:
1. Central Pivot Range (CPR) levels and compression state
2. 14-period Wilder's Average True Range (`atr_14`)
3. Volume Profile Point of Control (`POC`) and 70% Value Area (`VAH`, `VAL`)
4. Institutional Risk-Reward Expectancy ($E \ge 0.35R$) and backtest simulation
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
import logging
import math
import time
from typing import Any, Final

from core.contracts import get_contract_specs, normalize_base_symbol
from core import engine_config, features
from core.candles import candle_features, check_entry
from core.levels import Level, build_levels, nearest_levels, session_vwap
from core.measured_prob import MeasuredRates, setup_key
from core.hour_outlook import describe as describe_outlook, hour_outlook
from core.range_mode import range_setup, significant_zones, zone_levels
from core.reversal import structure_shift
from core import mtf as mtf_rules
from core.price_action import confirmation_block, price_action_read
from core.trend import fast_trend
from core.sessions import InsufficientHistoryError, prepare_session_window, session_date
from core.trade_plan import PlanRejection, plan_fixed, plan_trade
from core.volatility import volatility_state
from data_feed import CANONICAL_COLUMNS, CandleFrame, build_candle_dataframe

logger = logging.getLogger(__name__)

try:
    import numpy as np
    import pandas as pd
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]
    pd = None  # type: ignore[assignment]

ATR_DEFAULT_PERIOD: Final[int] = 14
MIN_EXPECTANCY_R: Final[float] = 0.35


@dataclass(frozen=True, slots=True)
class VectorizedQuantSnapshot:
    """Computed quantitative metrics for a 5-minute OHLCV+OI candle frame."""

    symbol: str
    bar_count: int
    latest_timestamp: str
    latest_close: float
    atr_14: float
    cpr_pivot: float
    cpr_bc: float
    cpr_tc: float
    cpr_top: float
    cpr_bottom: float
    cpr_width: float
    cpr_width_pct: float
    cpr_atr_ratio: float
    cpr_is_compressed: bool
    poc_price: float
    poc_volume: float
    value_area_high: float
    value_area_low: float
    total_volume: float
    trend_bias: str
    regime: str
    signal: str
    entry_price: float
    stop_loss: float
    target_price: float
    reward_to_risk_ratio: float
    win_probability: float
    expectancy_r: float
    passes_expectancy_gate: bool
    # Session-aware extras (empty/zero in the legacy path)
    nearest_support: float | None = None
    nearest_support_kind: str = ""
    nearest_resistance: float | None = None
    nearest_resistance_kind: str = ""
    volatility_state: str = ""
    volatility_ratio: float = 0.0
    plan_source: str = "FIXED_ATR"
    plan_rejection: str = ""
    baseline_stop_loss: float = 0.0
    baseline_target_price: float = 0.0
    baseline_reward_risk: float = 0.0
    trend_detail: str = ""
    candle_close_pos: float | None = None
    candle_upper_wick_pct: float | None = None
    candle_lower_wick_pct: float | None = None
    probability_basis: str = "assumed"
    hour_outlook: str = ""   # measured typical 1-hour range and where price sits in it
    range_setup: str = ""   # range-mode verdict (bounce plan or why not)
    reversal_setup: str = ""   # structure-shift verdict (core.reversal), when ENGINE_REVERSAL_MODE=on
    mtf_reason: str = ""       # ENGINE_STRATEGY=mtf: the reason card (or why no trade)
    mtf_expected: float | None = None  # expected-profit zone (not a target)
    mtf_atr15: float | None = None
    pa_bullish: list[str] | None = None   # price-action patterns on the latest closed bar
    pa_bearish: list[str] | None = None
    candidate_plans: dict[str, Any] | None = None  # what a LONG / SHORT would look like now, taken or not

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def ensure_canonical_frame(df: Any) -> Any:
    """Validate that `df` conforms to the exact structure returned by `data_feed.py`."""
    if df is None:
        raise ValueError("Input candle frame cannot be None.")

    if pd is not None and isinstance(df, pd.DataFrame):
        if df.empty:
            raise ValueError("Input DataFrame is empty.")
        missing = [c for c in ("open", "high", "low", "close", "volume") if c not in df.columns]
        if missing:
            raise ValueError(f"DataFrame missing required columns: {', '.join(missing)}")
        return df

    if isinstance(df, CandleFrame):
        if df.empty:
            raise ValueError("Input CandleFrame is empty.")
        return df

    if isinstance(df, list):
        if not df:
            raise ValueError("Input candle list is empty.")
        return build_candle_dataframe(df)

    raise TypeError(f"Unsupported candle frame type: {type(df)!r}")


def compute_vectorized_atr(df: Any, period: int = ATR_DEFAULT_PERIOD) -> list[float]:
    """Compute vectorized 14-period Wilder's Average True Range (ATR)."""
    if period <= 0:
        raise ValueError(f"ATR period must be positive, got {period}.")

    frame = ensure_canonical_frame(df)

    if pd is not None and isinstance(frame, pd.DataFrame) and np is not None:
        high = frame["high"].to_numpy(dtype=float)
        low = frame["low"].to_numpy(dtype=float)
        close = frame["close"].to_numpy(dtype=float)

        prev_close = np.roll(close, 1)
        prev_close[0] = close[0]

        tr = np.maximum(
            high - low,
            np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)),
        )
        tr_series = pd.Series(tr, index=frame.index)
        atr_series = tr_series.ewm(alpha=1.0 / float(period), min_periods=1, adjust=False).mean()
        return [round(float(x), 4) for x in atr_series.to_numpy()]

    high_s = frame["high"]
    low_s = frame["low"]
    close_s = frame["close"]
    prev_close_s = close_s.shift(1)

    tr_1 = high_s - low_s
    tr_2 = abs(high_s - prev_close_s)
    tr_3 = abs(low_s - prev_close_s)
    tr_vals = [max(a, b, c) for a, b, c in zip(tr_1, tr_2, tr_3)]

    alpha = 1.0 / float(period)
    atr_out: list[float] = []
    running: float | None = None
    for tr_val in tr_vals:
        running = tr_val if running is None else (alpha * tr_val + (1.0 - alpha) * running)
        atr_out.append(round(running, 4))
    return atr_out


def compute_vectorized_cpr(
    df: Any,
    *,
    atr_14: float | None = None,
    compression_threshold_pct: float = 0.25,
    compression_atr_threshold: float = 0.65,
    ref_hlc: tuple[float, float, float] | None = None,
) -> dict[str, Any]:
    """Compute vectorized Central Pivot Range (CPR) levels and compression status.

    `ref_hlc` is the previous session's (high, low, close). When omitted the legacy behaviour is used
    (high/low over all bars but the last; kept only for old callers and unit tests).
    """
    frame = ensure_canonical_frame(df)
    records = frame.to_dict(orient="records")
    ref_records = records[:-1] if len(records) > 1 else records

    if ref_hlc is not None:
        ref_h, ref_l, ref_c = float(ref_hlc[0]), float(ref_hlc[1]), float(ref_hlc[2])
    elif np is not None:
        highs = np.asarray([float(r["high"]) for r in ref_records], dtype=float)
        lows = np.asarray([float(r["low"]) for r in ref_records], dtype=float)
        ref_h = float(np.max(highs))
        ref_l = float(np.min(lows))
    else:
        ref_h = max(float(r["high"]) for r in ref_records)
        ref_l = min(float(r["low"]) for r in ref_records)

    if ref_hlc is None:
        ref_c = float(ref_records[-1]["close"])

    pivot = (ref_h + ref_l + ref_c) / 3.0
    bc = (ref_h + ref_l) / 2.0
    tc = (2.0 * pivot) - bc

    cpr_top = max(tc, bc)
    cpr_bottom = min(tc, bc)
    width = abs(tc - bc)
    width_pct = (width / pivot) * 100.0 if pivot > 0 else 0.0

    resolved_atr = atr_14 if atr_14 is not None else compute_vectorized_atr(frame)[-1]
    width_atr_ratio = (width / resolved_atr) if resolved_atr > 0 else float("inf")

    is_compressed = bool(
        width_pct <= compression_threshold_pct
        or width_atr_ratio <= compression_atr_threshold
    )

    return {
        "pivot": round(pivot, 4),
        "bc": round(bc, 4),
        "tc": round(tc, 4),
        "cpr_top": round(cpr_top, 4),
        "cpr_bottom": round(cpr_bottom, 4),
        "width": round(width, 4),
        "width_pct": round(width_pct, 4),
        "width_atr_ratio": round(width_atr_ratio, 4),
        "is_compressed": is_compressed,
    }


def compute_vectorized_volume_profile_poc(
    df: Any,
    *,
    num_bins: int = 24,
    value_area_pct: float = 0.70,
) -> dict[str, float]:
    """Compute vectorized Volume Profile Point of Control (POC) and 70% Value Area (VAH/VAL)."""
    if num_bins < 2:
        raise ValueError(f"num_bins must be >= 2, got {num_bins}.")

    frame = ensure_canonical_frame(df)

    if pd is not None and isinstance(frame, pd.DataFrame) and np is not None:
        high = frame["high"].to_numpy(dtype=float)
        low = frame["low"].to_numpy(dtype=float)
        close = frame["close"].to_numpy(dtype=float)
        volume = np.clip(frame["volume"].to_numpy(dtype=float), 0.0, None)

        typical_price = (high + low + close) / 3.0
        price_min = float(np.min(low))
        price_max = float(np.max(high))
        total_vol = float(np.sum(volume))

        if math.isclose(price_min, price_max, rel_tol=1e-9, abs_tol=1e-9) or total_vol <= 0.0:
            mid = round((price_min + price_max) / 2.0, 4)
            return {
                "poc_price": mid,
                "poc_volume": round(total_vol, 4),
                "value_area_high": round(price_max, 4),
                "value_area_low": round(price_min, 4),
                "total_volume": round(total_vol, 4),
            }

        vol_by_bin, bin_edges = np.histogram(
            typical_price,
            bins=num_bins,
            range=(price_min, price_max),
            weights=volume,
        )
        bin_centers = (bin_edges[:-1] + bin_edges[1:]) / 2.0
        poc_idx = int(np.argmax(vol_by_bin))
        vol_list = [float(v) for v in vol_by_bin.tolist()]
        edges_list = [float(e) for e in bin_edges.tolist()]
        poc_price = float(bin_centers[poc_idx])
    else:
        records = frame.to_dict(orient="records")
        price_min = min(float(r["low"]) for r in records)
        price_max = max(float(r["high"]) for r in records)
        total_vol = sum(max(float(r["volume"]), 0.0) for r in records)

        if math.isclose(price_min, price_max, rel_tol=1e-9, abs_tol=1e-9) or total_vol <= 0.0:
            mid = round((price_min + price_max) / 2.0, 4)
            return {
                "poc_price": mid,
                "poc_volume": round(total_vol, 4),
                "value_area_high": round(price_max, 4),
                "value_area_low": round(price_min, 4),
                "total_volume": round(total_vol, 4),
            }

        step = (price_max - price_min) / float(num_bins)
        edges_list = [price_min + i * step for i in range(num_bins + 1)]
        centers_list = [(edges_list[i] + edges_list[i + 1]) / 2.0 for i in range(num_bins)]
        vol_list = [0.0] * num_bins

        for r in records:
            tp = (float(r["high"]) + float(r["low"]) + float(r["close"])) / 3.0
            vol = max(float(r["volume"]), 0.0)
            idx = max(0, min(num_bins - 1, int((tp - price_min) / step)))
            vol_list[idx] += vol

        poc_idx = max(range(num_bins), key=lambda i: vol_list[i])
        poc_price = centers_list[poc_idx]

    poc_volume = vol_list[poc_idx]
    target_vol = total_vol * value_area_pct
    acc_vol = poc_volume
    low_idx = poc_idx
    high_idx = poc_idx

    while acc_vol < target_vol and (low_idx > 0 or high_idx < num_bins - 1):
        next_low = vol_list[low_idx - 1] if low_idx > 0 else -1.0
        next_high = vol_list[high_idx + 1] if high_idx < num_bins - 1 else -1.0
        if next_high >= next_low:
            high_idx += 1
            acc_vol += vol_list[high_idx]
        else:
            low_idx -= 1
            acc_vol += vol_list[low_idx]

    return {
        "poc_price": round(poc_price, 4),
        "poc_volume": round(poc_volume, 4),
        "value_area_high": round(edges_list[high_idx + 1], 4),
        "value_area_low": round(edges_list[low_idx], 4),
        "total_volume": round(total_vol, 4),
    }


def _row_session(rec: dict[str, Any]) -> Any:
    from core.freshness import parse_timestamp

    ts = parse_timestamp(rec.get("timestamp", rec.get("date")))
    return session_date(ts) if ts is not None else None


def _build_plan(cfg: Any, direction: str, price: float, atr: float, levels: list[Any]) -> Any:
    """Stop and target by the configured mode: levels (beyond the nearest level), points, or ATR."""
    if cfg.plan_mode == "points":
        return plan_fixed(direction, price, cfg.stop_points, cfg.target_points, min_rr=cfg.min_rr, label="FIXED_POINTS")
    if cfg.plan_mode == "atr":
        risk = cfg.atr_stop_mult * atr
        if cfg.min_stop_points > 0:
            risk = max(risk, cfg.min_stop_points)
        if cfg.max_stop_points > 0:
            risk = min(risk, cfg.max_stop_points)
        return plan_fixed(direction, price, risk, risk * cfg.atr_target_rr, min_rr=cfg.min_rr, label="VOLATILITY")
    return plan_trade(
        direction, price, atr, levels, min_stop_atr=cfg.min_stop_atr, max_stop_atr=cfg.max_stop_atr, min_rr=cfg.min_rr,
        min_stop_points=cfg.min_stop_points, max_stop_points=cfg.max_stop_points, min_reward_points=cfg.min_reward_points,
    )


MTF_FAR_TARGET_POINTS: Final[float] = 1000.0  # placeholder; mtf trades have no fixed target
_PLAN_SOURCE: Final[dict[str, str]] = {"levels": "STRUCTURE", "points": "FIXED_POINTS", "atr": "VOLATILITY"}


class QuantEngine:
    """Vectorized Quantitative Engine operating on `data_feed.py` candle frames."""

    def __init__(
        self,
        *,
        symbol: str = "CRUDEOIL",
        atr_period: int = ATR_DEFAULT_PERIOD,
        num_profile_bins: int = 24,
        min_expectancy_r: float = MIN_EXPECTANCY_R,
    ) -> None:
        self.symbol = normalize_base_symbol(symbol)
        self.contract_spec = get_contract_specs(self.symbol)
        self.atr_period = atr_period
        self.num_profile_bins = num_profile_bins
        self.min_expectancy_r = min_expectancy_r
        self.rates: MeasuredRates | None = None  # set by the caller (live runner / replay) for measured probability

    def enrich_dataframe(self, df: Any) -> Any:
        """Append vectorized `atr_14`, `cpr_pivot`, `cpr_tc`, `cpr_bc`, and `poc_price` columns to `df`."""
        frame = ensure_canonical_frame(df).copy()
        atr_vals = compute_vectorized_atr(frame, period=self.atr_period)
        cpr = compute_vectorized_cpr(frame, atr_14=atr_vals[-1])
        vp = compute_vectorized_volume_profile_poc(frame, num_bins=self.num_profile_bins)

        frame["atr_14"] = atr_vals
        frame["cpr_pivot"] = cpr["pivot"]
        frame["cpr_bc"] = cpr["bc"]
        frame["cpr_tc"] = cpr["tc"]
        frame["cpr_width_pct"] = cpr["width_pct"]
        frame["poc_price"] = vp["poc_price"]
        return frame

    def evaluate_frame(
        self,
        df: Any,
        *,
        symbol: str | None = None,
        now: Any | None = None,
        interval_minutes: int = 5,
    ) -> VectorizedQuantSnapshot:
        """Compute CPR compression, 14-period ATR, Volume Profile POC, and Expectancy metrics.

        With `now` given (live runner and backtest) the engine is session-aware: it decides only on
        closed candles, takes the CPR from the previous session's high/low/close, and uses only the
        current and previous session for ATR, volume profile and trend. Without `now` the legacy
        whole-frame behaviour is kept for old callers.
        """
        active_symbol = normalize_base_symbol(symbol) if symbol else self.symbol
        frame = ensure_canonical_frame(df)
        records = frame.to_dict(orient="records")
        all_rows = records  # several sessions; the mtf strategy needs 1h/2h/3h structure over days
        cpr_ref: tuple[float, float, float] | None = None
        window = None
        if now is not None:
            window = prepare_session_window(records, now=now, interval_minutes=interval_minutes)
            records = window.records
            frame = ensure_canonical_frame(records)
            cpr_ref = window.prior_hlc
        if len(records) < 3:
            raise ValueError(f"At least 3 candles are required, got {len(records)}.")

        atr_list = compute_vectorized_atr(frame, period=self.atr_period)
        latest_atr = max(float(atr_list[-1]), 1e-4)
        cpr = compute_vectorized_cpr(frame, atr_14=latest_atr, ref_hlc=cpr_ref)
        vp = compute_vectorized_volume_profile_poc(frame, num_bins=self.num_profile_bins)

        last_bar = records[-1]
        latest_close = float(last_bar["close"])
        latest_vol = float(last_bar.get("volume", 0.0))
        latest_ts = str(last_bar.get("timestamp", ""))

        zero_volume_fail_safe = bool(vp["total_volume"] <= 0.0 or latest_vol <= 0.0)
        atr_pct_of_price = (latest_atr / max(latest_close, 1.0)) * 100.0
        extreme_volatility_fail_safe = bool(atr_pct_of_price > 1.50)

        half = max(len(records) // 2, 1)
        first_half = records[:half]
        second_half = records[half:]
        first_mean = sum(float(r["close"]) for r in first_half) / len(first_half)

        hh_hl = (
            max(float(r["high"]) for r in second_half) >= max(float(r["high"]) for r in first_half)
            and min(float(r["low"]) for r in second_half) >= min(float(r["low"]) for r in first_half)
            and latest_close > first_mean
        )
        lh_ll = (
            max(float(r["high"]) for r in second_half) <= max(float(r["high"]) for r in first_half)
            and min(float(r["low"]) for r in second_half) <= min(float(r["low"]) for r in first_half)
            and latest_close < first_mean
        )

        above_cpr = latest_close > cpr["cpr_top"]
        below_cpr = latest_close < cpr["cpr_bottom"]
        above_poc = latest_close >= vp["poc_price"]

        if zero_volume_fail_safe:
            trend_bias = "NEUTRAL"
        elif hh_hl and above_cpr:
            trend_bias = "BULLISH"
        elif lh_ll and below_cpr:
            trend_bias = "BEARISH"
        elif above_cpr and above_poc:
            trend_bias = "BULLISH"
        elif below_cpr and not above_poc:
            trend_bias = "BEARISH"
        else:
            trend_bias = "NEUTRAL"

        cfg = engine_config.get()
        trend_detail = ""
        current_rows: list[dict[str, Any]] = []
        if window is not None:
            current_rows = [r for r in records if _row_session(r) == window.current_date]
        if cfg.trend_mode == "fast" and window is not None and not zero_volume_fail_safe:
            trend_bias, trend_detail = fast_trend(records, current_rows, latest_close)

        if zero_volume_fail_safe:
            regime = "ZERO_VOLUME_ILLIQUID"
        elif extreme_volatility_fail_safe:
            regime = "EXTREME_VOLATILITY_SHOCK"
        elif cpr["is_compressed"] and (above_cpr or below_cpr):
            regime = "BREAKOUT_EXPANSION"
        elif trend_bias != "NEUTRAL":
            regime = "TRENDING"
        else:
            regime = "ROTATIONAL_CHOP"

        direction = "SHORT" if trend_bias == "BEARISH" else "LONG"
        risk_distance = round(1.2 * latest_atr, 4)
        rr_ratio = 2.4 if regime in ("BREAKOUT_EXPANSION", "TRENDING") else 1.5
        reward_distance = round(risk_distance * rr_ratio, 4)

        if direction == "LONG":
            stop_loss = round(latest_close - risk_distance, 4)
            target_price = round(latest_close + reward_distance, 4)
        else:
            stop_loss = round(latest_close + risk_distance, 4)
            target_price = round(latest_close - reward_distance, 4)

        baseline_stop, baseline_target, baseline_rr = stop_loss, target_price, rr_ratio
        extras: dict[str, Any] = {}
        plan_rejection = ""
        range_ok = False
        reversal_ok = False
        plan_source = "FIXED_ATR"
        if window is not None:
            prior_rows = [r for r in records if _row_session(r) == window.prior_date]
            levels = build_levels(
                prior_hlc=window.prior_hlc,
                window=records,
                current_session=current_rows,
                poc=vp["poc_price"],
                vah=vp["value_area_high"],
                val=vp["value_area_low"],
            )
            support, resistance = nearest_levels(latest_close, levels)
            plan_levels = zone_levels(levels, current_rows, latest_atr) if cfg.level_mode == "zones" else levels
            if not plan_levels:
                plan_levels = levels
            vol = volatility_state(atr=latest_atr, prior_session_records=prior_rows, window_records=records)
            extras = {
                "nearest_support": round(support.price, 4) if support else None,
                "nearest_support_kind": support.kind if support else "",
                "nearest_resistance": round(resistance.price, 4) if resistance else None,
                "nearest_resistance_kind": resistance.kind if resistance else "",
                "volatility_state": vol.state,
                "volatility_ratio": vol.expansion_ratio,
            }
            if features.structure_plan() and trend_bias != "NEUTRAL":
                plan = _build_plan(cfg, direction, latest_close, latest_atr, plan_levels)
                if isinstance(plan, PlanRejection):
                    plan_rejection = plan.reason
                    plan_source = f"{_PLAN_SOURCE.get(cfg.plan_mode, 'STRUCTURE')}_REJECTED"
                else:
                    stop_loss, target_price, rr_ratio = plan.stop, plan.target, plan.reward_risk
                    plan_source = _PLAN_SOURCE.get(cfg.plan_mode, "STRUCTURE")
            try:
                pa = price_action_read(records, levels, latest_atr)
            except Exception as exc:  # patterns are advisory; never break a cycle
                logger.warning("price_action_read failed: %s", exc)
                pa = {"bullish": [], "bearish": []}
            extras["pa_bullish"], extras["pa_bearish"] = pa["bullish"], pa["bearish"]
            candidates: dict[str, Any] = {}
            for side in ("LONG", "SHORT"):
                cp = _build_plan(cfg, side, latest_close, latest_atr, plan_levels)
                if isinstance(cp, PlanRejection):
                    candidates[side] = {"blocked": cp.reason}
                    continue
                note = ""
                if trend_bias == "NEUTRAL":
                    note = "trend is neutral"
                elif (side == "LONG") != (trend_bias == "BULLISH"):
                    note = f"trend is {trend_bias.lower()}"
                if not note and cfg.candle_filter:
                    ok_c, why_c, _ = check_entry(
                        side, last_bar, atr=latest_atr, support=support.price if support else None,
                        resistance=resistance.price if resistance else None, vwap=session_vwap(current_rows),
                        max_extension_atr=cfg.max_extension_atr,
                    )
                    if not ok_c:
                        note = f"candle filter: {why_c}"
                if not note and cfg.price_action == "confirm":
                    pa_why = confirmation_block(side, pa, cfg.pa_min_confirmations)
                    if pa_why:
                        note = f"price action: {pa_why}"
                candidates[side] = {"entry": cp.entry, "stop": cp.stop, "target": cp.target, "reward_risk": cp.reward_risk,
                                    "risk_points": cp.risk, "blocked": note,
                                    "patterns": list(pa["bullish"] if side == "LONG" else pa["bearish"])}
            extras["candidate_plans"] = candidates
            cf = candle_features(last_bar)
            extras.update({"candle_close_pos": cf["close_pos"], "candle_upper_wick_pct": cf["upper_wick_pct"],
                           "candle_lower_wick_pct": cf["lower_wick_pct"]})
            outlook = hour_outlook(records, latest_close)
            extras["hour_outlook"] = describe_outlook(outlook)
            if outlook is not None and cfg.range_mode == "on":
                levels = levels + [Level(outlook["low"], "HOUR_BAND_LOW"), Level(outlook["high"], "HOUR_BAND_HIGH")]
            if (cfg.range_mode == "on" and trend_bias == "NEUTRAL" and not zero_volume_fail_safe
                    and not extreme_volatility_fail_safe):
                r_side, r_plan, r_why = range_setup(
                    latest_close, last_bar, latest_atr, levels, current_rows, vwap=session_vwap(current_rows),
                    near_atr=cfg.range_near_atr, buffer_atr=cfg.range_buffer_atr,
                    target_points=cfg.range_target_points, min_stop_points=cfg.range_min_stop_points,
                    max_stop_points=cfg.range_max_stop_points, min_rr=cfg.range_min_rr,
                    min_reward_points=cfg.range_min_reward_points,
                    max_extension_atr=cfg.max_extension_atr,
                )
                if r_plan is not None:
                    range_ok, direction = True, r_side
                    stop_loss, target_price, rr_ratio = r_plan.stop, r_plan.target, r_plan.reward_risk
                    plan_source, plan_rejection = "RANGE_BOUNCE", ""
                    extras["range_setup"] = f"{r_side} bounce, risk {r_plan.risk:.0f} pts, target {r_plan.reward:.0f} pts"
                else:
                    extras["range_setup"] = r_why
            if (cfg.reversal_mode == "on" and not range_ok and not zero_volume_fail_safe
                    and not extreme_volatility_fail_safe):
                # A fresh break of session structure against the trend read takes precedence over the trend trade.
                rv_side, rv_why = structure_shift(current_rows, trend_bias, latest_atr)
                if rv_side is not None:
                    rv_plan = _build_plan(cfg, rv_side, latest_close, latest_atr, plan_levels)
                    if isinstance(rv_plan, PlanRejection):
                        extras["reversal_setup"] = f"{rv_side} {rv_why}; plan rejected: {rv_plan.reason}"
                    else:
                        reversal_ok, direction = True, rv_side
                        stop_loss, target_price, rr_ratio = rv_plan.stop, rv_plan.target, rv_plan.reward_risk
                        plan_source, plan_rejection = "REVERSAL", ""
                        extras["reversal_setup"] = f"{rv_side}: {rv_why}"
                else:
                    extras["reversal_setup"] = rv_why
            if cfg.candle_filter and (trend_bias != "NEUTRAL" or reversal_ok) and not plan_rejection:
                ok, why, _ = check_entry(
                    direction, last_bar, atr=latest_atr, support=support.price if support else None,
                    resistance=resistance.price if resistance else None, vwap=session_vwap(current_rows),
                    max_extension_atr=cfg.max_extension_atr,
                )
                if not ok:
                    plan_rejection = f"candle filter: {why}"
            if cfg.price_action == "confirm" and (trend_bias != "NEUTRAL" or reversal_ok) and not plan_rejection:
                pa_why = confirmation_block(direction, pa, cfg.pa_min_confirmations)
                if pa_why:
                    plan_rejection = f"price action: {pa_why}"
            if (cfg.min_room_points > 0 and (trend_bias != "NEUTRAL" or reversal_ok) and not range_ok
                    and not plan_rejection):
                # Location: a sell needs room to the next support zone, a buy to the next resistance zone.
                zs = significant_zones(levels, current_rows, latest_atr)
                if direction == "SHORT":
                    ahead = [z for z in zs if z.high < latest_close]
                    room = latest_close - max(z.high for z in ahead) if ahead else None
                else:
                    ahead = [z for z in zs if z.low > latest_close]
                    room = min(z.low for z in ahead) - latest_close if ahead else None
                if room is not None and room < cfg.min_room_points:
                    kind = "support" if direction == "SHORT" else "resistance"
                    plan_rejection = f"no room: {kind} zone {room:.0f} pts away (min {cfg.min_room_points:.0f})"
            if (cfg.bounce_mode == "any" and trend_bias != "NEUTRAL" and plan_rejection.startswith("no room")
                    and not reversal_ok
                    and not zero_volume_fail_safe and not extreme_volatility_fail_safe):
                # The trend entry is not valid here; trade the level instead (buy support / sell resistance on a
                # confirming candle), whatever the trend label says.
                b_side, b_plan, b_why = range_setup(
                    latest_close, last_bar, latest_atr, levels, current_rows, vwap=session_vwap(current_rows),
                    near_atr=cfg.range_near_atr, buffer_atr=cfg.range_buffer_atr,
                    target_points=cfg.range_target_points, min_stop_points=cfg.range_min_stop_points,
                    max_stop_points=cfg.range_max_stop_points, min_rr=cfg.range_min_rr,
                    min_reward_points=cfg.range_min_reward_points, max_extension_atr=cfg.max_extension_atr,
                )
                if b_plan is not None:
                    range_ok, direction = True, b_side
                    stop_loss, target_price, rr_ratio = b_plan.stop, b_plan.target, b_plan.reward_risk
                    extras["range_setup"] = (f"{b_side} level bounce ({plan_rejection}), risk {b_plan.risk:.0f} pts, "
                                             f"target {b_plan.reward:.0f} pts")
                    plan_source, plan_rejection = "LEVEL_BOUNCE", ""
                else:
                    extras["range_setup"] = b_why

        win_prob = 0.45
        if trend_bias != "NEUTRAL":
            win_prob += 0.05
        if cpr["is_compressed"] and (above_cpr or below_cpr):
            win_prob += 0.05
        if (direction == "LONG" and above_poc) or (direction == "SHORT" and not above_poc):
            win_prob += 0.03
        if regime in ("ROTATIONAL_CHOP", "ZERO_VOLUME_ILLIQUID", "EXTREME_VOLATILITY_SHOCK"):
            win_prob -= 0.12
        win_prob = round(max(0.20, min(0.75, win_prob)), 4)
        prob_basis = "assumed"
        rule_only = False
        if cfg.prob_mode == "measured":
            rate = self.rates.get(setup_key(regime, direction)) if self.rates is not None else None
            if rate is not None:
                win_prob = round(max(0.05, min(0.95, rate[0])), 4)
                prob_basis = f"measured on {rate[1]} trades"
            else:
                seen = self.rates.count(setup_key(regime, direction)) if self.rates is not None else 0
                prob_basis = f"unmeasured ({seen}/{cfg.min_trades_for_prob} trades): pass/fail rules only"
                win_prob = 0.0
                rule_only = True

        if zero_volume_fail_safe or rule_only:
            expectancy_r = 0.0
        else:
            expectancy_r = round((win_prob * rr_ratio) - ((1.0 - win_prob) * 1.0), 4)

        passes_gate = bool(
            not zero_volume_fail_safe
            and not extreme_volatility_fail_safe
            and (rule_only or expectancy_r >= self.min_expectancy_r)
            and (trend_bias != "NEUTRAL" or range_ok or reversal_ok)
            and not plan_rejection
        )
        if cfg.strategy == "mtf" and now is not None:
            # Only the multi-timeframe structure decides; the classic entries above are shown but never traded.
            rows = all_rows
            if any("contract" in r for r in rows):
                newest = rows[-1].get("contract")
                rows = [r for r in rows if r.get("contract") == newest]
            md = mtf_rules.decide(rows, now)
            extras["mtf_reason"], extras["mtf_expected"], extras["mtf_atr15"] = md.reason, md.expected, md.atr15 or None
            if md.side is not None and not zero_volume_fail_safe and not extreme_volatility_fail_safe:
                direction = md.side
                sgn = 1.0 if md.side == "LONG" else -1.0
                stop_loss = md.stop
                # No fixed target: a far placeholder keeps the order geometry valid; the trade manager exits.
                target_price = round(md.entry + sgn * MTF_FAR_TARGET_POINTS, 4)
                rr_ratio = round(MTF_FAR_TARGET_POINTS / max(abs(md.entry - md.stop), 1e-4), 4)
                plan_source, plan_rejection = f"MTF_{md.setup}", ""
                passes_gate = True
            else:
                plan_source = "MTF"
                plan_rejection = md.reason
                passes_gate = False
        signal = direction if passes_gate else "NO_TRADE"

        return VectorizedQuantSnapshot(
            symbol=active_symbol,
            bar_count=len(records),
            latest_timestamp=latest_ts,
            latest_close=round(latest_close, 4),
            atr_14=round(latest_atr, 4),
            cpr_pivot=cpr["pivot"],
            cpr_bc=cpr["bc"],
            cpr_tc=cpr["tc"],
            cpr_top=cpr["cpr_top"],
            cpr_bottom=cpr["cpr_bottom"],
            cpr_width=cpr["width"],
            cpr_width_pct=cpr["width_pct"],
            cpr_atr_ratio=cpr["width_atr_ratio"],
            cpr_is_compressed=cpr["is_compressed"],
            poc_price=vp["poc_price"],
            poc_volume=vp["poc_volume"],
            value_area_high=vp["value_area_high"],
            value_area_low=vp["value_area_low"],
            total_volume=vp["total_volume"],
            trend_bias=trend_bias,
            regime=regime,
            signal=signal,
            entry_price=round(latest_close, 4),
            stop_loss=stop_loss,
            target_price=target_price,
            reward_to_risk_ratio=round(rr_ratio, 4),
            win_probability=win_prob,
            expectancy_r=expectancy_r,
            passes_expectancy_gate=passes_gate,
            plan_source=plan_source,
            plan_rejection=plan_rejection,
            baseline_stop_loss=baseline_stop,
            baseline_target_price=baseline_target,
            baseline_reward_risk=round(baseline_rr, 4),
            trend_detail=trend_detail,
            probability_basis=prob_basis,
            **extras,
        )

    def run_backtest_on_frame(
        self,
        df: Any,
        *,
        symbol: str | None = None,
        lookback_window: int = 5,
        initial_capital_inr: float = 20000.0,
        lots: int = 1,
    ) -> dict[str, Any]:
        """Execute a bar-by-bar quantitative backtest over the ingested candle frame."""
        t0 = time.perf_counter()
        active_symbol = normalize_base_symbol(symbol) if symbol else self.symbol
        spec = get_contract_specs(active_symbol)
        multiplier = float(spec["pnl_multiplier"])

        frame = ensure_canonical_frame(df)
        records = frame.to_dict(orient="records")
        full_snapshot = self.evaluate_frame(frame, symbol=active_symbol)

        capital = float(initial_capital_inr)
        peak_equity = capital
        max_drawdown_inr = 0.0
        max_drawdown_pct = 0.0

        active_trade: dict[str, Any] | None = None
        closed_trades: list[dict[str, Any]] = []
        quant_signals_generated = 0

        for idx in range(len(records)):
            bar = records[idx]
            high_px = float(bar["high"])
            low_px = float(bar["low"])
            close_px = float(bar["close"])
            ts = str(bar.get("timestamp", ""))

            if active_trade is not None:
                side = active_trade["side"]
                stop_px = active_trade["stop_loss"]
                target_px = active_trade["target_price"]
                entry_px = active_trade["entry_price"]

                exit_px: float | None = None
                exit_reason = ""

                if side == "LONG":
                    if low_px <= stop_px:
                        exit_px = stop_px
                        exit_reason = "STOP_LOSS_HIT"
                    elif high_px >= target_px:
                        exit_px = target_px
                        exit_reason = "TARGET_HIT"
                else:
                    if high_px >= stop_px:
                        exit_px = stop_px
                        exit_reason = "STOP_LOSS_HIT"
                    elif low_px <= target_px:
                        exit_px = target_px
                        exit_reason = "TARGET_HIT"

                if exit_px is not None:
                    pts = (exit_px - entry_px) if side == "LONG" else (entry_px - exit_px)
                    pnl_inr = round(pts * multiplier * lots, 2)
                    risk_pts = abs(entry_px - stop_px)
                    r_mult = round(pts / risk_pts, 4) if risk_pts > 0 else 0.0
                    capital = round(capital + pnl_inr, 2)

                    closed_trades.append(
                        {
                            "trade_index": len(closed_trades) + 1,
                            "symbol": active_symbol,
                            "side": side,
                            "lots": lots,
                            "entry_timestamp": active_trade["entry_timestamp"],
                            "exit_timestamp": ts,
                            "entry_price": entry_px,
                            "exit_price": round(exit_px, 4),
                            "stop_loss": stop_px,
                            "target_price": target_px,
                            "realized_points": round(pts, 4),
                            "realized_pnl_inr": pnl_inr,
                            "realized_r_multiple": r_mult,
                            "exit_reason": exit_reason,
                            "capital_after_inr": capital,
                        }
                    )
                    active_trade = None
                else:
                    # Track intrabar mark-to-market equity drawdown
                    mtm_pts = (close_px - entry_px) if side == "LONG" else (entry_px - close_px)
                    eff_eq = capital + (mtm_pts * multiplier * lots)
                    if eff_eq > peak_equity:
                        peak_equity = eff_eq
                    dd = peak_equity - eff_eq
                    dd_pct = (dd / peak_equity) * 100.0 if peak_equity > 0 else 0.0
                    max_drawdown_inr = max(max_drawdown_inr, dd)
                    max_drawdown_pct = max(max_drawdown_pct, dd_pct)
                continue

            if idx + 1 < max(lookback_window, 3):
                continue

            window_rows = records[idx + 1 - lookback_window : idx + 1]
            snap = self.evaluate_frame(window_rows, symbol=active_symbol)
            if snap.passes_expectancy_gate and snap.signal in ("LONG", "SHORT"):
                quant_signals_generated += 1
                active_trade = {
                    "side": snap.signal,
                    "entry_timestamp": ts,
                    "entry_price": snap.entry_price,
                    "stop_loss": snap.stop_loss,
                    "target_price": snap.target_price,
                    "expectancy_r": snap.expectancy_r,
                }

        # Settle any open trade at the end of the candle series
        if active_trade is not None:
            final_bar = records[-1]
            exit_px = float(final_bar["close"])
            side = active_trade["side"]
            entry_px = active_trade["entry_price"]
            stop_px = active_trade["stop_loss"]
            pts = (exit_px - entry_px) if side == "LONG" else (entry_px - exit_px)
            pnl_inr = round(pts * multiplier * lots, 2)
            risk_pts = abs(entry_px - stop_px)
            r_mult = round(pts / risk_pts, 4) if risk_pts > 0 else 0.0
            capital = round(capital + pnl_inr, 2)
            closed_trades.append(
                {
                    "trade_index": len(closed_trades) + 1,
                    "symbol": active_symbol,
                    "side": side,
                    "lots": lots,
                    "entry_timestamp": active_trade["entry_timestamp"],
                    "exit_timestamp": str(final_bar.get("timestamp", "")),
                    "entry_price": entry_px,
                    "exit_price": round(exit_px, 4),
                    "stop_loss": stop_px,
                    "target_price": active_trade["target_price"],
                    "realized_points": round(pts, 4),
                    "realized_pnl_inr": pnl_inr,
                    "realized_r_multiple": r_mult,
                    "exit_reason": "END_OF_SERIES_SETTLEMENT",
                    "capital_after_inr": capital,
                }
            )

        if capital > peak_equity:
            peak_equity = capital

        wins = [t for t in closed_trades if t["realized_pnl_inr"] > 0]
        losses = [t for t in closed_trades if t["realized_pnl_inr"] <= 0]
        total_trades = len(closed_trades)
        win_rate_pct = round((len(wins) / total_trades) * 100.0, 2) if total_trades > 0 else 0.0
        net_pnl_inr = round(capital - float(initial_capital_inr), 2)
        return_pct = round((net_pnl_inr / float(initial_capital_inr)) * 100.0, 2)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        return {
            "status": "COMPLETED",
            "symbol": active_symbol,
            "contract_lot_size": spec.lot_size,
            "point_multiplier_inr": multiplier,
            "candles_ingested": len(records),
            "quant_metrics": full_snapshot.to_dict(),
            "performance": {
                "initial_capital_inr": round(float(initial_capital_inr), 2),
                "ending_capital_inr": capital,
                "net_realized_pnl_inr": net_pnl_inr,
                "return_pct": return_pct,
                "peak_equity_inr": round(peak_equity, 2),
                "max_drawdown_inr": round(max_drawdown_inr, 2),
                "max_drawdown_pct": round(max_drawdown_pct, 2),
                "quant_signals_generated": quant_signals_generated,
                "total_closed_trades": total_trades,
                "winning_trades": len(wins),
                "losing_trades": len(losses),
                "win_rate_pct": win_rate_pct,
                "execution_time_ms": elapsed_ms,
            },
            "closed_trades": closed_trades,
        }
