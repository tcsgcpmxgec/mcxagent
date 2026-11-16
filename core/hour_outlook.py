"""Expected range for the next hour, measured from the bars in hand (volatility, not direction).

Every rolling 12-bar (one hour) high-low range in the window is measured; the median is the typical
hour and the 80th percentile a wide hour. The band is centred on the last hour's average close, so
its edges are where price usually turns inside a typical hour. This is a measured estimate from
recent history, not a forecast, and it says nothing about which way the hour will break.
"""

from __future__ import annotations

from typing import Any, Final

BARS_PER_HOUR: Final[int] = 12
MIN_WINDOWS: Final[int] = 40


def hour_outlook(records: list[dict[str, Any]], close: float) -> dict[str, Any] | None:
    n = len(records)
    if n < BARS_PER_HOUR + MIN_WINDOWS:
        return None
    ranges: list[float] = []
    for i in range(BARS_PER_HOUR, n + 1):
        w = records[i - BARS_PER_HOUR:i]
        ranges.append(max(float(r["high"]) for r in w) - min(float(r["low"]) for r in w))
    ranges.sort()
    median = ranges[len(ranges) // 2]
    p80 = ranges[int(len(ranges) * 0.8)]
    last = records[-BARS_PER_HOUR:]
    centre = sum(float(r["close"]) for r in last) / len(last)
    low, high = centre - median / 2.0, centre + median / 2.0
    pos = (close - low) / (high - low) if high > low else 0.5
    return {"low": round(low, 2), "high": round(high, 2), "median_range": round(median, 1),
            "wide_range": round(p80, 1), "position": round(pos, 2)}


def describe(o: dict[str, Any] | None) -> str:
    if not o:
        return ""
    where = "lower part" if o["position"] <= 0.3 else "upper part" if o["position"] >= 0.7 else "middle"
    return (f"next hour usually spans ~{o['median_range']:.0f} pts (wide {o['wide_range']:.0f}): "
            f"{o['low']:.0f}-{o['high']:.0f}; price is in the {where}")
