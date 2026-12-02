"""Live M1 / M2 prices: Kite WebSocket (KiteTicker, LTP mode) with a REST quote fallback. Fails closed.

The ticker runs in its own thread (threaded=True) and only writes the latest price per instrument token into a
small cache. `prices()` returns the cached WebSocket price when it is fresh, otherwise ONE REST quote call for both
contracts; if neither is fresh it raises NoLiveDataError, so the engine never decides on an old price.
KiteTicker's reactor cannot be restarted inside one process, so if the WebSocket drops for good (or the daily login
changes the access token) the engine keeps running on REST quotes and reports the source.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
import logging
import threading
from typing import Any, Callable, Final

from core import order_flow
from core.freshness import IST_TZ, parse_timestamp
from data_feed import NoLiveDataError

logger = logging.getLogger("mcxagent.cmv.ticks")

WS_MAX_AGE_S: Final[float] = 10.0     # a WebSocket price older than this is not used
KITE_LAG_S: Final[float] = 10.0      # ticks this recent may not be in Kite's in-progress candle yet
QUOTE_MAX_AGE_S: Final[float] = 90.0  # an exchange timestamp older than this fails closed


class PriceStream:
    def __init__(self, data_feed: Any, *, clock: Callable[[], datetime] | None = None) -> None:
        self.feed = data_feed
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, datetime]] = {}
        self._recent: dict[int, deque[tuple[datetime, float]]] = {}
        self._tick_bar: dict[int, dict[str, Any]] = {}  # display only: the 15m candle in progress from every tick
        self._ticker: Any = None
        self._tokens: list[int] = []
        self._ws_token: str = ""
        self.ws_state: str = "NOT_STARTED"
        # order flow recording (ORDER_FLOW, off by default): FULL-mode ticks carry the book, volume and OI as well as the last price
        self.flow: Any = None
        if order_flow.enabled():
            self.flow = order_flow.FlowSet()
            self.flow.clock = self._clock

    # ---------------------------------------------------------------- WebSocket
    def reset_for_new_session(self) -> None:
        """Clear stale cached ticks after a fresh login so the next cycle reconnects cleanly."""
        with self._lock:
            self._cache.clear()
        if self._ticker is not None:
            try:
                if hasattr(self._ticker, "stop_retry"):
                    self._ticker.stop_retry()
                if hasattr(self._ticker, "close"):
                    self._ticker.close()
            except Exception as exc:  # noqa: BLE001 - best-effort close of old socket
                logger.debug("Closing previous KiteTicker socket failed: %s", exc)

    def _connect_ticker(self, kws: Any, *, is_reconnect: bool) -> None:
        """Connect ``kws`` either on a fresh reactor thread or on the already-running Twisted reactor."""
        if not is_reconnect:
            kws.connect(threaded=True)
            return
        from twisted.internet import reactor

        if getattr(reactor, "running", False):
            # Reactor is already running in its daemon thread from the prior session: schedule the new
            # KiteTicker connection onto it instead of calling reactor.run() again (which raises ReactorNotRestartable).
            if hasattr(kws, "_create_connection"):
                reactor.callFromThread(kws._create_connection, kws.socket_url)
            else:
                kws.connect(threaded=True)
        else:
            kws.connect(threaded=True)

    def ensure_subscribed(self, tokens: list[int]) -> None:
        """Start (or reconnect on a new daily login) the ticker and subscribe to `tokens`. Never raises."""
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
                    self._ticker.set_mode(self._ticker.MODE_FULL if self.flow else self._ticker.MODE_LTP, tokens)
                    self._tokens = list(tokens)
                return
            is_reconnect = self._ticker is not None
            if is_reconnect:
                self.reset_for_new_session()
            from kiteconnect import KiteTicker

            kws = KiteTicker(api_key, access, reconnect=True)
            self._tokens = list(tokens)

            def on_connect(ws: Any, response: Any) -> None:
                ws.subscribe(self._tokens)
                ws.set_mode(ws.MODE_FULL if self.flow else ws.MODE_LTP, self._tokens)
                self.ws_state = "CONNECTED"

            def on_ticks(ws: Any, ticks: list[dict[str, Any]]) -> None:
                now = self._clock()
                with self._lock:
                    for t in ticks:
                        if t.get("last_price"):
                            self._cache[int(t["instrument_token"])] = (float(t["last_price"]), now)
                            self._add_tick(int(t["instrument_token"]), float(t["last_price"]), now)
                if self.flow is not None:      # after the price is stored; never raises
                    self.flow.on_ticks(ticks, now)

            def on_close(ws: Any, code: Any, reason: Any) -> None:
                self.ws_state = f"CLOSED ({code})"

            def on_error(ws: Any, code: Any, reason: Any) -> None:
                self.ws_state = f"ERROR ({code})"

            kws.on_connect, kws.on_ticks, kws.on_close, kws.on_error = on_connect, on_ticks, on_close, on_error
            self._connect_ticker(kws, is_reconnect=is_reconnect)
            self._ticker, self._ws_token = kws, access
            self.ws_state = "CONNECTING"
        except Exception as exc:  # noqa: BLE001 - the WebSocket is an optimisation; REST is the fallback
            self.ws_state = f"REST_ONLY ({type(exc).__name__})"
            logger.warning("KiteTicker unavailable, using REST quotes: %s", exc)

    def _add_tick(self, token: int, px: float, now: datetime) -> None:
        start = int(now.timestamp()) // 900 * 900
        self._recent.setdefault(token, deque(maxlen=200)).append((now, px))
        b = self._tick_bar.get(token)
        if not b or b["t"] != start:
            self._tick_bar[token] = {"t": start, "o": px, "h": px, "l": px, "c": px, "kite": False}
        else:
            b.update(h=max(b["h"], px), l=min(b["l"], px), c=px)

    def set_kite_bar(self, token: int, bar: dict[str, Any], asked_at: datetime) -> None:
        """Display only: replace the candle in progress with Kite's own (true open, every trade's high and low), then put back
        the ticks Kite may not have included yet (the last seconds before the request and everything after it)."""
        with self._lock:
            cur = self._tick_bar.get(token)
            if cur and cur["t"] > bar["t"]:
                return                                   # a new candle has started meanwhile
            b = {"t": bar["t"], "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"], "kite": True}
            since = asked_at - timedelta(seconds=KITE_LAG_S)
            for at, px in self._recent.get(token, ()):
                # a tick in the first 2 s may belong to the previous candle: Kite's own bar decides about those
                if at >= since and bar["t"] + 2 <= at.timestamp() < bar["t"] + 900:
                    b.update(h=max(b["h"], px), l=min(b["l"], px), c=px)
            self._tick_bar[token] = b

    def tick_bar(self, token: int) -> dict[str, Any] | None:
        with self._lock:
            b = self._tick_bar.get(token)
            return dict(b) if b else None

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
