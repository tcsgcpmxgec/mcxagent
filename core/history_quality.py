"""Data-quality report for stored candles. Flags problems; never edits or repairs the data."""

from __future__ import annotations

from datetime import time
from typing import Any, Final

import pandas as pd

# ASSUMPTION: a close-to-close move above this percent in one 5-minute bar is flagged as a possible bad print.
SPIKE_PCT: Final[float] = 3.0
# ASSUMPTION: a gap longer than this inside one trading day is flagged as missing bars.
MAX_INTRADAY_GAP_MINUTES: Final[int] = 30
# ASSUMPTION: MCX crude session roughly 09:00-23:55 IST, Monday to Friday (exact sessions come in Phase 2).
SESSION_OPEN: Final[time] = time(9, 0)
SESSION_CLOSE: Final[time] = time(23, 59)
# ASSUMPTION: a normal full day has well over this many 5-minute bars; fewer means a short or damaged day.
MIN_BARS_FULL_DAY: Final[int] = 60


def quality_report(df: pd.DataFrame | None) -> dict[str, Any]:
    if df is None or df.empty:
        return {"rows": 0, "ok": False, "issues": ["no data"]}

    ts = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata")
    rows = len(df)
    sorted_ts = ts.sort_values()
    duplicates = int(ts.duplicated().sum())
    non_monotonic = int((ts.diff().dropna() <= pd.Timedelta(0)).sum())

    o, h, l, c = (df[x].astype(float) for x in ("open", "high", "low", "close"))
    nan_rows = int(df[["open", "high", "low", "close", "volume"]].isna().any(axis=1).sum())
    ohlc_invalid = int(((h < l) | (h < o) | (h < c) | (l > o) | (l > c) | (o <= 0) | (c <= 0)).sum())
    zero_volume = int((df["volume"].astype(float) == 0).sum())
    spikes = int((c.pct_change().abs() * 100 > SPIKE_PCT).sum())

    ordered = df.assign(_ts=ts).sort_values("_ts")
    local = ordered["_ts"]
    same_day = local.dt.date == local.shift().dt.date
    gap_min = (local.diff().dt.total_seconds() / 60).where(same_day)
    gaps = gap_min[gap_min > MAX_INTRADAY_GAP_MINUTES]

    tod = local.dt.time
    outside_session = int(((tod < SESSION_OPEN) | (tod > SESSION_CLOSE) | (local.dt.weekday >= 5)).sum())
    per_day = local.dt.date.value_counts()
    short_days = int((per_day < MIN_BARS_FULL_DAY).sum())

    issues = [
        f"{n} {name}"
        for name, n in (
            ("duplicate timestamps", duplicates),
            ("out-of-order timestamps", non_monotonic),
            ("rows with NaN", nan_rows),
            ("invalid OHLC rows", ohlc_invalid),
        )
        if n
    ]
    return {
        "rows": rows,
        "first_ts": sorted_ts.iloc[0].isoformat(),
        "last_ts": sorted_ts.iloc[-1].isoformat(),
        "trading_days": int(per_day.shape[0]),
        "avg_bars_per_day": round(float(per_day.mean()), 1),
        "short_days": short_days,
        "duplicates": duplicates,
        "non_monotonic": non_monotonic,
        "nan_rows": nan_rows,
        "ohlc_invalid": ohlc_invalid,
        "zero_volume_bars": zero_volume,
        "price_spikes": spikes,
        "intraday_gaps_over_limit": int(gaps.shape[0]),
        "largest_gap_minutes": float(gaps.max()) if not gaps.empty else 0.0,
        "bars_outside_session": outside_session,
        "ok": not issues,
        "issues": issues,
    }
