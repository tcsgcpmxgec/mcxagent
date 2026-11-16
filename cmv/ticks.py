"""Live M1 / M2 prices: Kite WebSocket (KiteTicker, LTP mode) with a REST quote fallback. Fails closed.

The ticker runs in its own thread (threaded=True) and only writes the latest price per instrument token into a
small cache. `prices()` returns the cached WebSocket price when it is fresh, otherwise ONE REST quote call for both
contracts; if neither is fresh it raises NoLiveDataError, so the engine never decides on an old price.
KiteTicker's reactor cannot be restarted inside one process, so if the WebSocket drops for good (or the daily login
changes the access token) the engine keeps running on REST quotes and reports the source.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import threading
from typing import Any, Callable, Final

from core.freshness import IST_TZ, parse_timestamp
from data_feed import NoLiveDataError

logger = logging.getLogger("mcxagent.cmv.ticks")

WS_MAX_AGE_S: Final[float] = 10.0     # a WebSocket price older than this is not used
QUOTE_MAX_AGE_S: Final[float] = 90.0  # an exchange timestamp older than this fails closed


class PriceStream:
    def __init__(self, data_feed: Any, *, clock: Callable[[], datetime] | None = None) -> None:
        self.feed = data_feed
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, datetime]] = {}
        self._ticker: Any = None
        self._tokens: list[int] = []
        self._ws_token: str = ""
        self.ws_state: str = "NOT_STARTED"

    # ---------------------------------------------------------------- WebSocket
    def ensure_subscribed(self, tokens: list[int]) -> None:
        """Start the ticker once per access token and (re)subscribe to `tokens`. Never raises."""
        try:
            access = str(getattr(self.feed, "access_token", "") or "")
            api_key = str(getattr(self.feed, "api_key", "") or "")
            if not access or not api_key:
                self.ws_state = "NO_SESSION"
                return
            if self._ticker is not None and access == self._ws_token:
                if sorted(tokens) != sorted(self._tokens):
                    old = [t for t in self._tokens if t not in tokens]
                    if old:
                        self._ticker.unsubscribe(old)
                    self._ticker.subscribe(tokens)
                    self._ticker.set_mode(self._ticker.MODE_LTP, tokens)
                    self._tokens = list(tokens)
                return
            if self._ticker is not None:  # a new login: the reactor cannot restart, stay on REST
                self.ws_state = "REST_ONLY (new login; WebSocket needs a restart)"
                return
            from kiteconnect import KiteTicker

            kws = KiteTicker(api_key, access, reconnect=True)
            self._tokens = list(tokens)

            def on_connect(ws: Any, response: Any) -> None:
                ws.subscribe(self._tokens)
                ws.set_mode(ws.MODE_LTP, self._tokens)
                self.ws_state = "CONNECTED"

            def on_ticks(ws: Any, ticks: list[dict[str, Any]]) -> None:
                now = self._clock()
                with self._lock:
                    for t in ticks:
                        if t.get("last_price"):
                            self._cache[int(t["instrument_token"])] = (float(t["last_price"]), now)

            def on_close(ws: Any, code: Any, reason: Any) -> None:
                self.ws_state = f"CLOSED ({code})"

            def on_error(ws: Any, code: Any, reason: Any) -> None:
                self.ws_state = f"ERROR ({code})"

            kws.on_connect, kws.on_ticks, kws.on_close, kws.on_error = on_connect, on_ticks, on_close, on_error
            kws.connect(threaded=True)
            self._ticker, self._ws_token = kws, access
            self.ws_state = "CONNECTING"
        except Exception as exc:  # noqa: BLE001 - the WebSocket is an optimisation; REST is the fallback
            self.ws_state = f"UNAVAILABLE ({type(exc).__name__})"
            logger.warning("KiteTicker unavailable, using REST quotes: %s", exc)

    # ---------------------------------------------------------------- prices
    def prices(self, contracts: list[tuple[str, int]]) -> tuple[dict[str, float], str]:
        """{tradingsymbol: ltp} for every contract, and the source. Raises NoLiveDataError if any price is stale."""
        now = self._clock()
        out: dict[str, float] = {}
        with self._lock:
            for tsym, tok in contracts:
                hit = self._cache.get(tok)
                if hit and (now - hit[1]).total_seconds() <= WS_MAX_AGE_S:
                    out[tsym] = hit[0]
        if len(out) == len(contracts):
            return out, "KITE_WEBSOCKET"
        quotes = self.feed.fetch_quotes([t for t, _ in contracts])
        for tsym, _ in contracts:
            q = quotes.get(tsym)
            if not q:
                raise NoLiveDataError(f"no live quote for {tsym}")
            ts = parse_timestamp(q.get("timestamp"))
            if ts is None or (now - ts.astimezone(IST_TZ)) > timedelta(seconds=QUOTE_MAX_AGE_S):
                raise NoLiveDataError(f"stale quote for {tsym} ({q.get('timestamp')})")
            out[tsym] = float(q["ltp"])
        return out, "KITE_REST_QUOTE"
