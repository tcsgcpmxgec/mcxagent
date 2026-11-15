"""Backfill 5-minute candles from Kite into the history store. Idempotent, resumable, incremental.

Re-running only fetches from shortly before the newest stored bar and merges by timestamp, so
duplicates cannot appear. The store is written after every chunk, so an interrupted run keeps
what it already fetched. Every row carries provenance (source, fetched_at, contract, continuous).
"""

from __future__ import annotations

from core import kite_retry

from datetime import datetime, timedelta
import logging
import time
from typing import Any, Callable, Final

import pandas as pd

from core.freshness import IST_TZ
from core.history_quality import quality_report
from core.history_store import HistoryStore, history_key
from core.kite_session import is_token_error

logger = logging.getLogger("mcxagent.history_loader")

CHUNK_DAYS: Final[int] = 100  # Kite's documented cap for 5-minute candles per request
REQUEST_SPACING_SECONDS: Final[float] = 0.4  # Kite allows ~3 historical requests per second
OVERLAP_DAYS: Final[int] = 1  # re-fetch the last day on incremental runs so partial bars get replaced
SOURCE: Final[str] = "KITE_HISTORICAL"
COLUMNS: Final[list[str]] = [
    "timestamp", "open", "high", "low", "close", "volume", "oi", "source", "fetched_at", "contract", "continuous",
]


def records_to_frame(
    records: list[dict[str, Any]], *, contract: str, continuous: bool, fetched_at: datetime
) -> pd.DataFrame:
    if not records:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.DataFrame(records)
    raw = df["date"] if "date" in df else df["timestamp"]
    # Naive times from Kite are IST wall-clock; normalise every value before converting (mixed tz objects are legal).
    aware = [t if getattr(t, "tzinfo", None) else pd.Timestamp(t).tz_localize(IST_TZ) for t in raw]
    stamp = pd.to_datetime(pd.Series(aware), utc=True).dt.tz_convert(IST_TZ)
    out = pd.DataFrame(
        {
            "timestamp": stamp,
            "open": df["open"].astype(float),
            "high": df["high"].astype(float),
            "low": df["low"].astype(float),
            "close": df["close"].astype(float),
            "volume": df.get("volume", 0).astype(float),
            "oi": df.get("oi", 0).astype(float),
        }
    )
    out["source"] = SOURCE
    out["fetched_at"] = fetched_at.isoformat()
    out["contract"] = contract
    out["continuous"] = continuous
    return out[COLUMNS]


def merge_frames(old: pd.DataFrame | None, new: pd.DataFrame) -> pd.DataFrame:
    """Union by timestamp; the newer fetch wins for a repeated timestamp. Sorted ascending."""
    if old is None or old.empty:
        merged = new
    elif new.empty:
        merged = old
    else:
        merged = pd.concat([old, new], ignore_index=True)
    if merged.empty:
        return merged
    merged = merged.assign(timestamp=pd.to_datetime(merged["timestamp"], utc=True).dt.tz_convert(IST_TZ))
    return merged.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)


def backfill(
    kite: Any,
    store: HistoryStore,
    *,
    symbol: str,
    contract: dict[str, Any],
    continuous: bool,
    now: datetime | None = None,
    lookback_days: int = 1095,
    interval: str = "5minute",
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    now = (now or datetime.now(IST_TZ)).astimezone(IST_TZ)
    tradingsymbol = str(contract.get("tradingsymbol") or symbol)
    key = history_key(symbol, "continuous", interval) if continuous else history_key(symbol, "contract", tradingsymbol)
    existing = store.read(key)

    floor = now - timedelta(days=lookback_days)
    start = floor
    if existing is not None and not existing.empty:
        last = pd.to_datetime(existing["timestamp"]).max().to_pydatetime()
        start = max(floor, last - timedelta(days=OVERLAP_DAYS))

    chunks: list[dict[str, Any]] = []
    merged = existing
    rows_before = 0 if existing is None else len(existing)
    aborted: str | None = None
    window_end = now
    windows: list[tuple[datetime, datetime]] = []
    while window_end > start:
        window_start = max(window_end - timedelta(days=CHUNK_DAYS), start)
        windows.append((window_start, window_end))
        window_end = window_start

    for w_start, w_end in reversed(windows):  # oldest first, so a partial run leaves a contiguous block
        entry: dict[str, Any] = {"from": w_start.date().isoformat(), "to": w_end.date().isoformat()}
        try:
            records = kite_retry.call(
                kite.historical_data,
                instrument_token=int(contract["instrument_token"]),
                from_date=w_start,
                to_date=w_end,
                interval=interval,
                continuous=continuous,
                oi=True,
            ) or []
            frame = records_to_frame(records, contract=tradingsymbol, continuous=continuous, fetched_at=now)
            entry["rows"] = len(frame)
            if not frame.empty:
                merged = merge_frames(merged, frame)
                store.write(key, merged)
        except Exception as exc:
            entry["rows"] = 0
            entry["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            logger.warning("History chunk failed for %s %s: %s", symbol, entry["from"], entry["error"])
            if is_token_error(exc):
                aborted = "Kite rejected the access token; log in again and re-run (progress is kept)."
                chunks.append(entry)
                break
        chunks.append(entry)
        sleep(REQUEST_SPACING_SECONDS)

    total = 0 if merged is None else len(merged)
    return {
        "symbol": symbol,
        "mode": "continuous" if continuous else "contract",
        "contract": tradingsymbol,
        "store_key": key,
        "rows_added": total - rows_before,
        "total_rows": total,
        "chunks": chunks,
        "aborted": aborted,
        "quality": quality_report(merged),
    }


def stored_report(store: HistoryStore) -> dict[str, Any]:
    """Quality report for everything already stored. Returns statistics only, never candles."""
    out: dict[str, Any] = {"location": store.location, "files": {}}
    for key in store.list_keys():
        out["files"][key] = quality_report(store.read(key))
    return out
