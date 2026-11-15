"""Rate limiting and bounded retries for Kite REST calls.

- Kite allows about 3 requests/second; a shared limiter keeps us under it (ASSUMPTION 0.35 s spacing).
- Transient failures (network errors, timeouts, 429/5xx) are retried a few times with backoff.
- Token errors are NEVER retried: they flip the session to EXPIRED (handled by the caller).
- A stale answer is never invented: after the last attempt the original error is raised.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Final, TypeVar

from core.kite_session import is_token_error

logger = logging.getLogger("mcxagent.kite_retry")
T = TypeVar("T")

MIN_SPACING_S: Final[float] = 0.35
MAX_ATTEMPTS: Final[int] = 3
BACKOFF_S: Final[tuple[float, ...]] = (0.5, 1.5)

_TRANSIENT_MARKERS: Final[tuple[str, ...]] = (
    "timed out", "timeout", "connection", "too many requests", "429", "502", "503", "504",
    "temporarily", "reset by peer", "networkexception", "read error",
)


class _Limiter:
    def __init__(self, spacing: float) -> None:
        self.spacing = spacing
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self, sleep: Callable[[float], None] | None = None) -> None:
        sleep = sleep or time.sleep
        with self._lock:
            gap = self.spacing - (time.monotonic() - self._last)
            if gap > 0:
                sleep(gap)
            self._last = time.monotonic()


_limiter = _Limiter(MIN_SPACING_S)


def is_transient(exc: BaseException) -> bool:
    if is_token_error(exc):
        return False
    text = f"{type(exc).__name__} {exc}".lower()
    return any(m in text for m in _TRANSIENT_MARKERS)


def call(fn: Callable[..., T], *args: Any, sleep: Callable[[float], None] | None = None, **kwargs: Any) -> T:
    sleep = sleep or time.sleep
    last: BaseException | None = None
    for attempt in range(MAX_ATTEMPTS):
        _limiter.wait(sleep)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            last = exc
            if not is_transient(exc) or attempt == MAX_ATTEMPTS - 1:
                raise
            delay = BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)]
            logger.warning("Kite call failed (%s); retry %d/%d in %.1fs", type(exc).__name__, attempt + 1, MAX_ATTEMPTS - 1, delay)
            sleep(delay)
    raise last  # pragma: no cover
