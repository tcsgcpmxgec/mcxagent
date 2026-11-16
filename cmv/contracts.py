"""M1 / M2 / M3 selection and rollover from the Kite instruments dump. Pure; never a hard-coded expiry.

The engine trades M1 and reads the curve as M1 - M2. `roll_trading_days` (default 5) trading days before M1's expiry
the engine moves on: the next contract becomes M1 and the one after it M2. Trading days are weekdays; MCX holidays
are not in the instruments dump, so a holiday in that window makes the roll one day early (the safe side).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable


@dataclass(frozen=True, slots=True)
class Contract:
    tradingsymbol: str
    expiry: date
    instrument_token: int
    lot_size: int = 1


@dataclass(frozen=True, slots=True)
class CurvePair:
    m1: Contract
    m2: Contract | None
    rolled: bool          # True when the nearest listed contract was skipped because of the roll rule
    roll_date: date       # first day M1 here is the traded contract's replacement (for marking the stored series)

    @property
    def days_between(self) -> int | None:
        return (self.m2.expiry - self.m1.expiry).days if self.m2 else None


def trading_days_between(start: date, end: date) -> int:
    """Weekdays strictly after `start` up to and including `end` (0 if end <= start)."""
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def roll_date(expiry: date, roll_trading_days: int) -> date:
    """The date from which a contract expiring on `expiry` is no longer M1."""
    d, n = expiry, 0
    while n < roll_trading_days:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return d


def futures_from_dump(rows: Iterable[dict[str, Any]], base: str) -> list[Contract]:
    """Monthly futures of `base` (e.g. CRUDEOILM) from `kite.instruments("MCX")`, nearest expiry first."""
    out = []
    for r in rows:
        if r.get("name") != base or r.get("instrument_type") != "FUT" or not r.get("expiry"):
            continue
        exp = r["expiry"]
        exp = exp if isinstance(exp, date) else date.fromisoformat(str(exp)[:10])
        out.append(Contract(str(r["tradingsymbol"]), exp, int(r["instrument_token"]), int(r.get("lot_size") or 1)))
    return sorted(out, key=lambda c: c.expiry)


def select(contracts: list[Contract], today: date, roll_trading_days: int) -> CurvePair:
    """M1 is the nearest contract whose roll date has not been reached; M2 is the next one (None if not listed)."""
    live = [c for c in contracts if c.expiry >= today]
    if not live:
        raise ValueError("no unexpired futures in the instruments dump")
    rolled = False
    i = 0
    while i < len(live) - 1 and today >= roll_date(live[i].expiry, roll_trading_days):
        i += 1
        rolled = True
    m1 = live[i]
    m2 = live[i + 1] if i + 1 < len(live) else None
    prev = live[i - 1] if i > 0 else None
    start = roll_date(prev.expiry, roll_trading_days) if prev else today
    return CurvePair(m1, m2, rolled, start)
