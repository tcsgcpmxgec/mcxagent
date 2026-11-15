"""Scheduled-event blackout windows, computed from the clock (no manual flag needed).

EIA weekly petroleum status report: Wednesdays 10:30 America/New_York (DST handled by zoneinfo),
which is ~20:00/21:00 IST. Crude whipsaws around it, so new entries are blocked in a window.

Limitations (stated, not hidden): the release moves to Thursday after some US holidays; set
EXTRA_EVENT_BLACKOUTS="2026-11-26T20:30/2026-11-26T22:30" (ISO, IST if naive, comma separated)
to add those or any other event (OPEC+, Fed) by hand.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
import os
from typing import Final
from zoneinfo import ZoneInfo

from core.freshness import IST_TZ, parse_timestamp

NY: Final[ZoneInfo] = ZoneInfo("America/New_York")
EIA_RELEASE_NY: Final[time] = time(10, 30)
# ASSUMPTIONS: stay out from 15 min before to 30 min after the release.
EIA_BEFORE_MIN: Final[int] = int(os.getenv("EIA_BLACKOUT_BEFORE_MIN", "15"))
EIA_AFTER_MIN: Final[int] = int(os.getenv("EIA_BLACKOUT_AFTER_MIN", "30"))


def eia_blackout(now: datetime) -> str | None:
    """Reason string if `now` is inside the EIA window, else None."""
    ny_now = now.astimezone(NY)
    for day_offset in (0, -1, 1):  # guard against date rollover between zones
        d = (ny_now + timedelta(days=day_offset)).date()
        if d.weekday() != 2:  # Wednesday
            continue
        release = datetime.combine(d, EIA_RELEASE_NY, tzinfo=NY)
        if release - timedelta(minutes=EIA_BEFORE_MIN) <= ny_now <= release + timedelta(minutes=EIA_AFTER_MIN):
            return f"EIA inventory release {release.astimezone(IST_TZ):%H:%M} IST (window -{EIA_BEFORE_MIN}/+{EIA_AFTER_MIN} min)"
    return None


def extra_blackout(now: datetime) -> str | None:
    raw = os.getenv("EXTRA_EVENT_BLACKOUTS", "").strip()
    for part in filter(None, (p.strip() for p in raw.split(","))):
        try:
            start_s, end_s = part.split("/")
        except ValueError:
            continue
        start, end = parse_timestamp(start_s), parse_timestamp(end_s)
        if start and end and start <= now <= end:
            return f"manual event blackout {part}"
    return None


def event_blackout(now: datetime) -> str | None:
    return eia_blackout(now) or extra_blackout(now)
