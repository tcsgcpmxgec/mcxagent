"""History probe: find out what Kite actually returns for 5-minute MCX crude futures history.

Run from the deployed app (it needs the live Kite session). Pulls the last 1095 days in chunks of
at most 100 days, for continuous=False and continuous=True, and reports per lookback window
(90 / 365 / 1095 days): rows, first and last timestamp, and any error. Never returns candles,
tokens or secrets.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import time
from typing import Any, Callable, Final

from core.freshness import IST_TZ, parse_timestamp
from core.kite_session import is_token_error

# Kite documents a 100-day cap per request for 5-minute candles.
CHUNK_DAYS: Final[int] = 100
LOOKBACK_DAYS: Final[tuple[int, ...]] = (90, 365, 1095)
# Kite allows about 3 historical requests per second; stay well under it.
REQUEST_SPACING_SECONDS: Final[float] = 0.4


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def probe_instrument(
    kite: Any,
    *,
    instrument_token: int,
    now: datetime,
    interval: str = "5minute",
    continuous: bool,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Probe one instrument/mode. Returns {lookbacks: {"90": {...}}, chunks: [...], aborted: str|None}."""
    longest = max(LOOKBACK_DAYS)
    windows: list[tuple[datetime, datetime]] = []
    end = now
    floor = now - timedelta(days=longest)
    while end > floor:
        start = max(end - timedelta(days=CHUNK_DAYS), floor)
        windows.append((start, end))
        end = start

    stamps: list[datetime] = []
    chunks: list[dict[str, Any]] = []
    aborted: str | None = None
    for start, end in windows:
        entry: dict[str, Any] = {"from": start.date().isoformat(), "to": end.date().isoformat()}
        try:
            records = kite.historical_data(
                instrument_token=instrument_token,
                from_date=start,
                to_date=end,
                interval=interval,
                continuous=continuous,
                oi=True,
            ) or []
            entry["rows"] = len(records)
            for rec in records:
                ts = parse_timestamp(rec.get("date") or rec.get("timestamp"))
                if ts is not None:
                    stamps.append(ts)
        except Exception as exc:
            entry["rows"] = 0
            entry["error"] = _error_text(exc)
            if is_token_error(exc):
                aborted = "Kite rejected the access token; log in again and re-run."
                chunks.append(entry)
                break
        chunks.append(entry)
        sleep(REQUEST_SPACING_SECONDS)

    lookbacks: dict[str, Any] = {}
    for days in LOOKBACK_DAYS:
        cutoff = now - timedelta(days=days)
        in_window = sorted(t for t in stamps if t >= cutoff)
        errors = sorted(
            {c["error"] for c in chunks if c.get("error") and datetime.fromisoformat(c["to"]).replace(tzinfo=IST_TZ) > cutoff}
        )
        lookbacks[str(days)] = {
            "rows": len(in_window),
            "first_ts": in_window[0].isoformat() if in_window else None,
            "last_ts": in_window[-1].isoformat() if in_window else None,
            "errors": errors,
        }
    return {"lookbacks": lookbacks, "chunks": chunks, "aborted": aborted}


def run_history_probe(
    kite: Any,
    contracts: dict[str, dict[str, Any]],
    *,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Probe every contract in both continuous modes. `contracts` maps symbol -> resolved contract dict."""
    now = (now or datetime.now(IST_TZ)).astimezone(IST_TZ)
    result: dict[str, Any] = {"as_of": now.isoformat(), "interval": "5minute", "symbols": {}}
    for symbol, contract in contracts.items():
        token = int(contract["instrument_token"])
        modes: dict[str, Any] = {}
        for continuous in (False, True):
            modes["continuous" if continuous else "contract_only"] = probe_instrument(
                kite, instrument_token=token, now=now, continuous=continuous, sleep=sleep
            )
        result["symbols"][symbol] = {
            "tradingsymbol": contract.get("tradingsymbol"),
            "expiry": contract.get("expiry"),
            "modes": modes,
        }
    return result
