"""Scheduled-event blackout windows, computed from the clock (no manual flag needed).

EIA weekly petroleum status report: Wednesdays 10:30 America/New_York (DST handled by zoneinfo),
which is ~20:00/21:00 IST. The release is a scalping opportunity: trading continues at reduced size
with faster management. Only a short dead zone around the print blocks new entries.

Limitations (stated, not hidden): the release moves to Thursday after some US holidays; set
EXTRA_EVENT_BLACKOUTS="2026-11-26T20:30/2026-11-26T22:30" (ISO, IST if naive, comma separated)
to add those or any other event (OPEC+, Fed) by hand.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
import os
from typing import Final
from zoneinfo import ZoneInfo

from core.freshness import IST_TZ, parse_timestamp

NY: Final[ZoneInfo] = ZoneInfo("America/New_York")
EIA_RELEASE_NY: Final[time] = time(10, 30)
# ASSUMPTIONS (named, fixed in advance). The EIA release is an OPPORTUNITY for scalping, not a no-trade
# zone. Only the few minutes around the print are a dead zone, because quotes gap and fills are unreliable.
DEAD_BEFORE_MIN: Final[int] = int(os.getenv("EIA_DEAD_BEFORE_MIN", "3"))
DEAD_AFTER_MIN: Final[int] = int(os.getenv("EIA_DEAD_AFTER_MIN", "2"))
SCALP_UNTIL_MIN: Final[int] = int(os.getenv("EIA_SCALP_UNTIL_MIN", "30"))
# Event-scalp mode trades smaller and assumes worse fills.
EVENT_RISK_SCALE: Final[float] = float(os.getenv("EVENT_RISK_SCALE", "0.5"))
EVENT_SLIPPAGE_POINTS: Final[float] = float(os.getenv("EVENT_SLIPPAGE_POINTS", "3.0"))

MODE_NORMAL: Final[str] = "NORMAL"
MODE_DEAD_ZONE: Final[str] = "EVENT_DEAD_ZONE"   # no NEW entries; open trades are protected, not closed
MODE_SCALP: Final[str] = "EVENT_SCALP"           # entries allowed at reduced size, faster management


@dataclass(frozen=True, slots=True)
class EventState:
    mode: str
    reason: str = ""
    minutes_from_release: float | None = None


def eia_state(now: datetime) -> EventState:
    ny_now = now.astimezone(NY)
    for day_offset in (0, -1, 1):  # guard against date rollover between zones
        d = (ny_now + timedelta(days=day_offset)).date()
        if d.weekday() != 2:  # Wednesday
            continue
        release = datetime.combine(d, EIA_RELEASE_NY, tzinfo=NY)
        m = (ny_now - release).total_seconds() / 60.0
        label = f"EIA inventory release {release.astimezone(IST_TZ):%H:%M} IST"
        if -DEAD_BEFORE_MIN <= m <= DEAD_AFTER_MIN:
            return EventState(MODE_DEAD_ZONE, f"{label} (dead zone {m:+.1f} min)", m)
        if DEAD_AFTER_MIN < m <= SCALP_UNTIL_MIN:
            return EventState(MODE_SCALP, f"{label} (scalp window {m:+.1f} min)", m)
    return EventState(MODE_NORMAL)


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


def event_state(now: datetime) -> EventState:
    """Current event mode. A manual blackout is treated as a dead zone (no new entries)."""
    manual = extra_blackout(now)
    if manual:
        return EventState(MODE_DEAD_ZONE, manual)
    return eia_state(now)


def event_blackout(now: datetime) -> str | None:
    """Reason string only while NEW entries must not be opened (dead zone); scalp window returns None."""
    st = event_state(now)
    return st.reason if st.mode == MODE_DEAD_ZONE else None
