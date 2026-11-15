"""Decision journal: one JSON line per engine cycle, so live behaviour can be reviewed and replayed.

Entries are buffered and flushed to GCS objects `journal/YYYY-MM-DD/<HHMMSS>_<n>.jsonl` (IST date).
Writing never blocks or breaks the engine: a failed flush is logged as a WARNING and retried with the
next batch (bounded buffer, oldest entries dropped first and counted).
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import threading
from typing import Any, Callable, Final

from core.freshness import IST_TZ

logger = logging.getLogger("mcxagent.journal")

MAX_BUFFER: Final[int] = 5000
FLUSH_EVERY: Final[int] = 20  # entries; also flushed on demand


def _default(obj: Any) -> Any:
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)


class DecisionJournal:
    def __init__(
        self,
        *,
        writer: Callable[[str, str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        flush_every: int = FLUSH_EVERY,
    ) -> None:
        self._writer = writer
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._flush_every = flush_every
        self._lock = threading.Lock()
        self._buffer: list[str] = []
        self._seq = 0
        self.dropped = 0
        self.enabled = writer is not None
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        """Called with every entry, even when no bucket writer is configured. A listener may never break the engine."""
        self._listeners.append(fn)

    @classmethod
    def for_bucket(cls, bucket: str, project_id: str | None = None) -> "DecisionJournal":
        state: dict[str, Any] = {}

        def write(key: str, body: str) -> None:
            if "bucket" not in state:
                from google.cloud import storage

                state["bucket"] = storage.Client(project=project_id).bucket(bucket)
            state["bucket"].blob(key).upload_from_string(body, content_type="application/x-ndjson")

        return cls(writer=write)

    def record(self, entry: dict[str, Any]) -> None:
        entry = {"journal_ts": self._clock().isoformat(), **entry}
        for fn in self._listeners:
            try:
                fn(entry)
            except Exception as exc:  # noqa: BLE001 - a feed bug must not stop trading
                logger.warning("Journal listener failed (%s)", type(exc).__name__)
        if not self.enabled:
            return
        line = json.dumps(entry, default=_default, separators=(",", ":"))
        with self._lock:
            self._buffer.append(line)
            if len(self._buffer) > MAX_BUFFER:
                overflow = len(self._buffer) - MAX_BUFFER
                del self._buffer[:overflow]
                self.dropped += overflow
            should_flush = len(self._buffer) >= self._flush_every
        if should_flush:
            self.flush()

    def flush(self) -> int:
        """Write buffered entries. Returns the number written; on failure the entries stay buffered."""
        if not self.enabled:
            return 0
        with self._lock:
            batch, self._buffer = self._buffer, []
        if not batch:
            return 0
        now = self._clock()
        with self._lock:
            self._seq += 1
            seq = self._seq
        key = f"journal/{now.date().isoformat()}/{now.strftime('%H%M%S')}_{seq:05d}.jsonl"
        try:
            self._writer("%s" % key, "\n".join(batch) + "\n")  # type: ignore[misc]
            return len(batch)
        except Exception as exc:
            logger.warning("Decision journal flush failed (%s); %d entries kept for retry.", type(exc).__name__, len(batch))
            with self._lock:
                self._buffer = batch + self._buffer
            return 0
