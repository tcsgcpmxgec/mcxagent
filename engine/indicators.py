"""Technical and behavioral indicators for MCX Crude Oil 5-minute OHLCV analysis.

Uses pandas and pandas-ta when available, with a seamless pure-Python vectorized fallback
to compute:
- Central Pivot Range (CPR) levels and compression state
- Average True Range (ATR)
- Volume Profile Point of Control (POC) and Value Area (VAH/VAL)
- Behavioral Rejection Wicks (bullish/bearish liquidity sweep rejections)
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Final, Sequence

try:
    import numpy as np
    import pandas as pd
except ImportError:  # pragma: no cover - fallback when pandas/numpy are not installed in environment
    np = None  # type: ignore[assignment]
    pd = None  # type: ignore[assignment]

try:
    import pandas_ta as ta
except ImportError:  # pragma: no cover - fallback to Wilder RMA ATR when pandas_ta is absent
    ta = None  # type: ignore[assignment]

REQUIRED_OHLCV_COLUMNS: Final[tuple[str, ...]] = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True, slots=True)
class CPRMetrics:
    """Central Pivot Range (CPR) levels and compression diagnostics."""

    pivot: float
    bc: float
    tc: float
    cpr_top: float
    cpr_bottom: float
    width: float
    width_pct: float
    width_atr_ratio: float
    is_compressed: bool


@dataclass(frozen=True, slots=True)
class VolumeProfileMetrics:
    """Volume Profile Point of Control (POC) and Value Area bounds."""

    poc_price: float
    poc_volume: float
    value_area_high: float
    value_area_low: float
    total_volume: float


@dataclass(frozen=True, slots=True)
class RejectionWickMetrics:
    """Behavioral rejection wick summary for the latest candle."""

    upper_wick: float
    lower_wick: float
    body_size: float
    candle_range: float
    upper_wick_ratio: float
    lower_wick_ratio: float
    bullish_rejection: bool
    bearish_rejection: bool
    rejection_score: float


def _extract_ohlcv_rows(data: Any) -> list[dict[str, float]]:
    """Normalize a pandas DataFrame, list of dicts, or 2D sequence into validated OHLCV row dicts."""
    if data is None:
        raise ValueError("OHLCV input must be non-empty.")

    if pd is not None and isinstance(data, pd.DataFrame):
        if data.empty:
            raise ValueError("OHLCV DataFrame must be non-empty.")
        df = data.copy()
        df.columns = [str(c).strip().lower() for c in df.columns]
        missing = [c for c in REQUIRED_OHLCV_COLUMNS if c not in df.columns]
        if missing:
            raise ValueError(f"OHLCV DataFrame is missing required columns: {', '.join(missing)}")
        rows: list[dict[str, float]] = []
        for _, row in df.iterrows():
            rows.append({col: float(row[col]) for col in REQUIRED_OHLCV_COLUMNS})
        if not rows:
            raise ValueError("OHLCV DataFrame contains no valid numeric rows.")
        return rows

    if isinstance(data, Sequence) and len(data) > 0:
        rows = []
        for item in data:
            if isinstance(item, dict):
                lowered = {str(k).strip().lower(): v for k, v in item.items()}
                missing = [c for c in REQUIRED_OHLCV_COLUMNS if c not in lowered]
                if missing:
                    raise ValueError(f"OHLCV row is missing required keys: {', '.join(missing)}")
                rows.append({col: float(lowered[col]) for col in REQUIRED_OHLCV_COLUMNS})
            elif isinstance(item, Sequence) and len(item) >= 5:
                rows.append(
                    {
                        "open": float(item[0]),
                        "high": float(item[1]),
                        "low": float(item[2]),
                        "close": float(item[3]),
                        "volume": float(item[4]),
                    }
                )
            else:
                raise ValueError(f"Unsupported OHLCV candle item format: {item!r}")
        return rows

    raise ValueError("OHLCV input must be a non-empty DataFrame or sequence of candles.")


def validate_ohlcv_dataframe(df: Any) -> Any:
    """Normalize and validate an OHLCV DataFrame or candle sequence."""
    rows = _extract_ohlcv_rows(df)
    if pd is not None:
        return pd.DataFrame(rows)
    return rows


def _compute_atr_list(rows: list[dict[str, float]], length: int = 14) -> list[float]:
    """Compute Wilder's RMA Average True Range (ATR) across normalized OHLCV rows."""
    if length <= 0:
        raise ValueError(f"ATR length must be positive, got {length}.")

    if pd is not None and ta is not None and hasattr(ta, "atr"):
        df = pd.DataFrame(rows)
        atr_series = ta.atr(high=df["high"], low=df["low"], close=df["close"], length=length)
        if atr_series is not None and not atr_series.dropna().empty:
            return [float(x) for x in atr_series.bfill().tolist()]

    alpha = 1.0 / float(length)
    atr_values: list[float] = []
    prev_close: float | None = None
    running_atr: float | None = None

    for row in rows:
        h = row["high"]
        l = row["low"]
        c = row["close"]
        if prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        running_atr = tr if running_atr is None else (alpha * tr + (1.0 - alpha) * running_atr)
        atr_values.append(running_atr)
        prev_close = c

    return atr_values


def compute_atr(df: Any, length: int = 14) -> Any:
    """Compute Average True Range (ATR) using pandas-ta with a native Wilder RMA fallback."""
    rows = _extract_ohlcv_rows(df)
    atr_list = _compute_atr_list(rows, length=length)
    if pd is not None:
        return pd.Series(atr_list, name=f"ATRr_{length}")
    return atr_list


def compute_cpr_compression(
    df: Any,
    *,
    reference_high: float | None = None,
    reference_low: float | None = None,
    reference_close: float | None = None,
    compression_threshold_pct: float = 0.25,
    compression_atr_threshold: float = 0.65,
    atr_length: int = 14,
) -> CPRMetrics:
    """Compute Central Pivot Range (CPR) levels and evaluate compression state.

    Formulas:
        Pivot (P) = (H + L + C) / 3
        Bottom Central (BC) = (H + L) / 2
        Top Central (TC) = 2 * P - BC
        Width = |TC - BC|
    """
    rows = _extract_ohlcv_rows(df)
    prior_rows = rows[:-1] if len(rows) > 1 else rows

    ref_h = float(
        reference_high if reference_high is not None else max(r["high"] for r in prior_rows)
    )
    ref_l = float(
        reference_low if reference_low is not None else min(r["low"] for r in prior_rows)
    )
    ref_c = float(
        reference_close if reference_close is not None else prior_rows[-1]["close"]
    )

    pivot = (ref_h + ref_l + ref_c) / 3.0
    bc = (ref_h + ref_l) / 2.0
    tc = (2.0 * pivot) - bc

    cpr_top = max(tc, bc)
    cpr_bottom = min(tc, bc)
    width = abs(tc - bc)
    width_pct = (width / pivot) * 100.0 if pivot > 0 else 0.0

    atr_list = _compute_atr_list(rows, length=atr_length)
    latest_atr = float(atr_list[-1]) if atr_list else 0.0
    width_atr_ratio = (width / latest_atr) if latest_atr > 0 else float("inf")

    is_compressed = bool(
        width_pct <= compression_threshold_pct
        or width_atr_ratio <= compression_atr_threshold
    )

    return CPRMetrics(
        pivot=round(pivot, 4),
        bc=round(bc, 4),
        tc=round(tc, 4),
        cpr_top=round(cpr_top, 4),
        cpr_bottom=round(cpr_bottom, 4),
        width=round(width, 4),
        width_pct=round(width_pct, 4),
        width_atr_ratio=round(width_atr_ratio, 4),
        is_compressed=is_compressed,
    )


def compute_volume_profile_poc(
    df: Any,
    *,
    num_bins: int = 24,
    value_area_pct: float = 0.70,
    lookback: int | None = None,
) -> VolumeProfileMetrics:
    """Compute Volume Profile Point of Control (POC) and Value Area (VAH/VAL)."""
    if num_bins < 2:
        raise ValueError(f"num_bins must be at least 2, got {num_bins}.")
    if not (0.0 < value_area_pct <= 1.0):
        raise ValueError(f"value_area_pct must be in (0, 1], got {value_area_pct}.")

    rows = _extract_ohlcv_rows(df)
    if lookback is not None and lookback > 0:
        rows = rows[-lookback:]

    total_volume = sum(max(r["volume"], 0.0) for r in rows)
    price_min = min(r["low"] for r in rows)
    price_max = max(r["high"] for r in rows)

    if math.isclose(price_min, price_max, rel_tol=1e-9, abs_tol=1e-9) or total_volume <= 0.0:
        mid_price = round((price_min + price_max) / 2.0, 4)
        return VolumeProfileMetrics(
            poc_price=mid_price,
            poc_volume=round(total_volume, 4),
            value_area_high=round(price_max, 4),
            value_area_low=round(price_min, 4),
            total_volume=round(total_volume, 4),
        )

    step = (price_max - price_min) / float(num_bins)
    bin_edges = [price_min + i * step for i in range(num_bins + 1)]
    bin_centers = [(bin_edges[i] + bin_edges[i + 1]) / 2.0 for i in range(num_bins)]
    vol_by_bin = [0.0] * num_bins

    for r in rows:
        tp = (r["high"] + r["low"] + r["close"]) / 3.0
        vol = max(r["volume"], 0.0)
        idx = int((tp - price_min) / step)
        idx = max(0, min(num_bins - 1, idx))
        vol_by_bin[idx] += vol

    poc_idx = max(range(num_bins), key=lambda i: vol_by_bin[i])
    poc_price = bin_centers[poc_idx]
    poc_volume = vol_by_bin[poc_idx]

    target_volume = total_volume * value_area_pct
    accumulated_volume = poc_volume
    low_idx = poc_idx
    high_idx = poc_idx

    while accumulated_volume < target_volume and (low_idx > 0 or high_idx < num_bins - 1):
        next_low_vol = vol_by_bin[low_idx - 1] if low_idx > 0 else -1.0
        next_high_vol = vol_by_bin[high_idx + 1] if high_idx < num_bins - 1 else -1.0

        if next_high_vol >= next_low_vol:
            high_idx += 1
            accumulated_volume += vol_by_bin[high_idx]
        else:
            low_idx -= 1
            accumulated_volume += vol_by_bin[low_idx]

    return VolumeProfileMetrics(
        poc_price=round(poc_price, 4),
        poc_volume=round(poc_volume, 4),
        value_area_high=round(bin_edges[high_idx + 1], 4),
        value_area_low=round(bin_edges[low_idx], 4),
        total_volume=round(total_volume, 4),
    )


def compute_behavioral_rejection_wicks(
    df: Any,
    *,
    wick_to_range_threshold: float = 0.45,
    wick_to_body_threshold: float = 1.5,
    min_atr_fraction: float = 0.35,
    atr_length: int = 14,
) -> tuple[Any, RejectionWickMetrics]:
    """Compute candle-by-candle behavioral rejection wicks and latest candle summary."""
    rows = _extract_ohlcv_rows(df)
    atr_list = _compute_atr_list(rows, length=atr_length)
    enriched_rows: list[dict[str, Any]] = []

    for row, atr_val in zip(rows, atr_list):
        o = row["open"]
        h = row["high"]
        l = row["low"]
        c = row["close"]

        body_top = max(o, c)
        body_bottom = min(o, c)
        upper_wick = max(h - body_top, 0.0)
        lower_wick = max(body_bottom - l, 0.0)
        body_size = abs(c - o)
        candle_range = max(h - l, 0.0)

        safe_range = candle_range if candle_range > 0.0 else 0.0
        safe_body = body_size if body_size > 0.0 else 1e-6

        upper_wick_ratio = (upper_wick / safe_range) if safe_range > 0.0 else 0.0
        lower_wick_ratio = (lower_wick / safe_range) if safe_range > 0.0 else 0.0
        meaningful_range = candle_range >= (atr_val * min_atr_fraction)

        bull_rej = bool(
            meaningful_range
            and lower_wick_ratio >= wick_to_range_threshold
            and (lower_wick / safe_body) >= wick_to_body_threshold
            and lower_wick > upper_wick * 1.25
        )
        bear_rej = bool(
            meaningful_range
            and upper_wick_ratio >= wick_to_range_threshold
            and (upper_wick / safe_body) >= wick_to_body_threshold
            and upper_wick > lower_wick * 1.25
        )
        rejection_score = max(-1.0, min(1.0, lower_wick_ratio - upper_wick_ratio))

        enriched_row = {
            **row,
            "atr": atr_val,
            "upper_wick": upper_wick,
            "lower_wick": lower_wick,
            "body_size": body_size,
            "candle_range": candle_range,
            "upper_wick_ratio": upper_wick_ratio,
            "lower_wick_ratio": lower_wick_ratio,
            "bullish_rejection": bull_rej,
            "bearish_rejection": bear_rej,
            "rejection_score": rejection_score,
        }
        enriched_rows.append(enriched_row)

    last = enriched_rows[-1]
    latest_metrics = RejectionWickMetrics(
        upper_wick=round(float(last["upper_wick"]), 4),
        lower_wick=round(float(last["lower_wick"]), 4),
        body_size=round(float(last["body_size"]), 4),
        candle_range=round(float(last["candle_range"]), 4),
        upper_wick_ratio=round(float(last["upper_wick_ratio"]), 4),
        lower_wick_ratio=round(float(last["lower_wick_ratio"]), 4),
        bullish_rejection=bool(last["bullish_rejection"]),
        bearish_rejection=bool(last["bearish_rejection"]),
        rejection_score=round(float(last["rejection_score"]), 4),
    )

    if pd is not None:
        return pd.DataFrame(enriched_rows), latest_metrics
    return enriched_rows, latest_metrics


def compute_all_indicators(
    df: Any,
    *,
    atr_length: int = 14,
    num_profile_bins: int = 24,
) -> dict[str, object]:
    """Compute ATR, CPR compression, Volume Profile POC, and Behavioral Rejection Wicks in one pass."""
    rows = _extract_ohlcv_rows(df)
    atr_list = _compute_atr_list(rows, length=atr_length)
    enriched_df, wick_metrics = compute_behavioral_rejection_wicks(
        rows, atr_length=atr_length
    )
    cpr_metrics = compute_cpr_compression(rows, atr_length=atr_length)
    vp_metrics = compute_volume_profile_poc(rows, num_bins=num_profile_bins)

    return {
        "dataframe": enriched_df,
        "latest_atr": round(float(atr_list[-1]), 4),
        "cpr": cpr_metrics,
        "volume_profile": vp_metrics,
        "rejection_wick": wick_metrics,
    }
