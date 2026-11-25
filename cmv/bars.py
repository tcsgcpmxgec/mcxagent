"""Closed OHLC bars. Live bars come from Kite (historical_data at the working interval); the backtest builds the same
bars from stored 5-minute candles, anchored at the 09:00 IST session open. Only complete bars are ever used."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from core.freshness import IST_TZ, parse_timestamp


@dataclass(frozen=True, slots=True)
class Bar:
    start: datetime
    o: float
    h: float
    l: float
    c: float
    minutes: int
    v: float = field(default=0.0, compare=False)  # volume, for the chart only

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.minutes)


def _ts(r: dict[str, Any]) -> datetime:
    t = r.get("timestamp", r.get("date"))
    if isinstance(t, datetime):
        return (t if t.tzinfo else t.replace(tzinfo=IST_TZ)).astimezone(IST_TZ)
    parsed = parse_timestamp(t)
    if parsed is None:
        raise ValueError(f"bad timestamp {t!r}")
    return parsed.astimezone(IST_TZ)


def from_rows(rows: Iterable[dict[str, Any]], minutes: int) -> list[Bar]:
    """Rows already at the working interval (e.g. Kite 15minute candles)."""
    return [Bar(_ts(r), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), minutes,
                float(r.get("volume") or 0)) for r in rows]


def closed(bars: list[Bar], now: datetime) -> list[Bar]:
    """Drop the bar that is still forming (Kite returns it)."""
    return [b for b in bars if b.end <= now]


def resample(rows5: Iterable[dict[str, Any]], minutes: int) -> list[Bar]:
    """5-minute rows (several sessions) -> `minutes` bars anchored at 09:00 each day; incomplete last bar dropped."""
    buckets: dict[datetime, list[tuple[datetime, dict[str, Any]]]] = {}
    for r in rows5:
        t = _ts(r)
        anchor = t.replace(hour=9, minute=0, second=0, microsecond=0)
        k = int((t - anchor) // timedelta(minutes=minutes))
        if k < 0:
            continue
        buckets.setdefault(anchor + timedelta(minutes=minutes * k), []).append((t, r))
    out = []
    keys = sorted(buckets)
    for i, start in enumerate(keys):
        g = sorted(buckets[start], key=lambda x: x[0])
        complete = g[-1][0] + timedelta(minutes=5) >= start + timedelta(minutes=minutes) or (
            i < len(keys) - 1 and keys[i + 1].date() == start.date())
        if not complete:
            continue
        rs = [r for _, r in g]
        out.append(Bar(start, float(rs[0]["open"]), max(float(r["high"]) for r in rs), min(float(r["low"]) for r in rs),
                       float(rs[-1]["close"]), minutes))
    return out


def daily(rows5: Iterable[dict[str, Any]]) -> list[Bar]:
    """One bar per session from 5-minute rows (used by the backtest; live uses Kite day candles)."""
    days: dict[Any, list[tuple[datetime, dict[str, Any]]]] = {}
    for r in rows5:
        t = _ts(r)
        days.setdefault(t.date(), []).append((t, r))
    out = []
    for d in sorted(days):
        g = sorted(days[d], key=lambda x: x[0])
        rs = [r for _, r in g]
        start = g[0][0].replace(hour=9, minute=0, second=0, microsecond=0)
        out.append(Bar(start, float(rs[0]["open"]), max(float(r["high"]) for r in rs), min(float(r["low"]) for r in rs),
                       float(rs[-1]["close"]), 24 * 60))
    return out


def atr(bars: list[Bar], n: int) -> float:
    """Average true range of the last `n` bars (simple mean). 0 when there are not enough bars."""
    if len(bars) < n + 1:
        return 0.0
    w = bars[-(n + 1):]
    trs = [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(w[:-1], w[1:])]
    return sum(trs) / len(trs)
