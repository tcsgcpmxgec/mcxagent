"""Persistent Kite Connect WebSocket daemon for CRUDEOIL and CRUDEOILM live tick streaming,
real-time 5-minute OHLCV candle aggregation, and sub-millisecond GCP Pub/Sub publishing.
"""

from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import os
import time
from typing import Any, Callable, Final
from urllib import request as urllib_request

from core.config import get_config
from core.contracts import CRUDEOIL, CRUDEOILM, normalize_base_symbol
from services.redis_client import MemorystoreRedisClient

try:
    from google.cloud import pubsub_v1
    from google.cloud.pubsub_v1.types import BatchSettings
except ImportError:  # pragma: no cover - optional at import time until publisher is initialized
    pubsub_v1 = None  # type: ignore[assignment]
    BatchSettings = None  # type: ignore[assignment]

try:
    from kiteconnect import KiteTicker
except ImportError:  # pragma: no cover - optional at import time until WebSocket connects
    KiteTicker = None  # type: ignore[assignment]

logger = logging.getLogger("mcxagent.daemon.ws_ingestion")

CANDLE_INTERVAL_SECONDS: Final[int] = 300  # 5-minute OHLCV bar interval
DEFAULT_HISTORY_WINDOW: Final[int] = 50
DEFAULT_PUBSUB_TOPIC: Final[str] = "mcx-closed-5m-candles"


@dataclass(slots=True)
class CandleBucket:
    """Mutable 5-minute OHLCV candle accumulator for a single MCX contract."""

    symbol: str
    bucket_start_epoch: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    open_interest: float = 0.0
    tick_count: int = 1

    @property
    def timestamp_iso(self) -> str:
        return datetime.fromtimestamp(self.bucket_start_epoch, tz=timezone.utc).isoformat()

    def update(self, price: float, delta_volume: float = 0.0, oi: float | None = None) -> None:
        """Update the in-flight 5-minute candle with a new market tick."""
        if price > self.high:
            self.high = price
        if price < self.low:
            self.low = price
        self.close = price
        if delta_volume > 0.0:
            self.volume += delta_volume
        if oi is not None:
            self.open_interest = oi
        self.tick_count += 1

    def to_ohlcv_dict(self) -> dict[str, Any]:
        """Serialize to standard 5-minute OHLCV candle dictionary."""
        return {
            "timestamp": self.timestamp_iso,
            "bucket_start_epoch": self.bucket_start_epoch,
            "open": round(self.open, 2),
            "high": round(self.high, 2),
            "low": round(self.low, 2),
            "close": round(self.close, 2),
            "volume": round(self.volume, 2),
            "open_interest": round(self.open_interest, 2),
            "tick_count": self.tick_count,
        }


class FiveMinuteCandleAggregator:
    """Aggregates real-time Kite ticks into 5-minute OHLCV candles for CRUDEOIL and CRUDEOILM."""

    def __init__(
        self,
        *,
        interval_seconds: int = CANDLE_INTERVAL_SECONDS,
        max_history: int = DEFAULT_HISTORY_WINDOW,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError(f"interval_seconds must be positive, got {interval_seconds}.")
        self.interval_seconds = interval_seconds
        self.max_history = max(max_history, 5)
        self._active_buckets: dict[str, CandleBucket] = {}
        self._last_cumulative_volume: dict[str, float] = {}
        self._closed_history: dict[str, deque[dict[str, Any]]] = {
            CRUDEOIL.symbol: deque(maxlen=self.max_history),
            CRUDEOILM.symbol: deque(maxlen=self.max_history),
        }

    def compute_bucket_epoch(self, timestamp_seconds: float) -> int:
        """Align a UNIX timestamp to its 5-minute candle boundary."""
        return (int(timestamp_seconds) // self.interval_seconds) * self.interval_seconds

    def ingest_tick(
        self,
        *,
        symbol: str,
        ltp: float,
        timestamp_seconds: float | None = None,
        volume_traded: float | None = None,
        tick_volume: float | None = None,
        open_interest: float | None = None,
    ) -> dict[str, Any] | None:
        """Process a live tick. Returns a closed 5-minute candle payload when a 5m boundary rolls over."""
        base_symbol = normalize_base_symbol(symbol)
        ts = float(timestamp_seconds if timestamp_seconds is not None else time.time())
        bucket_epoch = self.compute_bucket_epoch(ts)
        price = float(ltp)

        # Compute incremental volume from Kite's cumulative session `volume_traded` or explicit `tick_volume`
        if tick_volume is not None:
            delta_vol = max(float(tick_volume), 0.0)
        elif volume_traded is not None:
            cum_vol = float(volume_traded)
            prev_cum = self._last_cumulative_volume.get(base_symbol)
            delta_vol = max(cum_vol - prev_cum, 0.0) if prev_cum is not None else 0.0
            self._last_cumulative_volume[base_symbol] = cum_vol
        else:
            delta_vol = 0.0

        current_bucket = self._active_buckets.get(base_symbol)
        closed_payload: dict[str, Any] | None = None

        if current_bucket is None:
            self._active_buckets[base_symbol] = CandleBucket(
                symbol=base_symbol,
                bucket_start_epoch=bucket_epoch,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=delta_vol,
                open_interest=float(open_interest or 0.0),
            )
            return None

        if bucket_epoch > current_bucket.bucket_start_epoch:
            # Current 5-minute bar has closed; archive it and emit the closed candle matrix
            closed_bar = current_bucket.to_ohlcv_dict()
            history_queue = self._closed_history.setdefault(
                base_symbol, deque(maxlen=self.max_history)
            )
            history_queue.append(closed_bar)

            closed_payload = {
                "symbol": base_symbol,
                "interval": "5m",
                "closed_candle": closed_bar,
                "candles": list(history_queue),
                "published_at_epoch": time.time(),
            }

            # Initialize the new 5-minute bucket with the triggering tick
            self._active_buckets[base_symbol] = CandleBucket(
                symbol=base_symbol,
                bucket_start_epoch=bucket_epoch,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=delta_vol,
                open_interest=float(open_interest or current_bucket.open_interest),
            )
        elif bucket_epoch == current_bucket.bucket_start_epoch:
            current_bucket.update(price=price, delta_volume=delta_vol, oi=open_interest)

        return closed_payload

    def get_closed_candles(self, symbol: str) -> list[dict[str, Any]]:
        """Return the rolling closed 5-minute OHLCV candle matrix for `symbol`."""
        base_symbol = normalize_base_symbol(symbol)
        return list(self._closed_history.get(base_symbol, ()))


class PubSubCandlePublisher:
    """Asynchronous Google Cloud Pub/Sub publisher (`google.cloud.pubsub_v1`) with sub-ms batching."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        topic_id: str | None = None,
        publisher_client: Any | None = None,
        webhook_push_url: str | None = None,
    ) -> None:
        self.project_id = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "mcx-asia-south1"
        )
        self.topic_id = topic_id or os.getenv("PUBSUB_CANDLE_TOPIC", DEFAULT_PUBSUB_TOPIC)
        self._publisher_client = publisher_client
        self.webhook_push_url = webhook_push_url or os.getenv("FASTAPI_WEBHOOK_PUSH_URL")
        self._executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="mcx-pubsub-publisher",
        )

    @property
    def publisher_client(self) -> Any:
        """Lazily initialize `pubsub_v1.PublisherClient` with sub-millisecond batch settings."""
        if self._publisher_client is None:
            if pubsub_v1 is None:
                raise RuntimeError(
                    "google-cloud-pubsub is not installed. "
                    "Install it via `pip install google-cloud-pubsub`."
                )
            if BatchSettings is not None:
                batch_settings = BatchSettings(
                    max_messages=1,
                    max_latency=0.001,  # 1ms max batching latency for immediate dispatch
                )
                self._publisher_client = pubsub_v1.PublisherClient(batch_settings=batch_settings)
            else:
                self._publisher_client = pubsub_v1.PublisherClient()
        return self._publisher_client

    @property
    def topic_path(self) -> str:
        return f"projects/{self.project_id}/topics/{self.topic_id}"

    def _publish_sync(self, payload: dict[str, Any]) -> str:
        """Publish JSON payload to GCP Pub/Sub topic and optionally push directly to FastAPI webhook."""
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        symbol = str(payload.get("symbol", "CRUDEOIL"))

        if self._publisher_client is not None or pubsub_v1 is not None:
            future = self.publisher_client.publish(
                self.topic_path,
                data=encoded,
                symbol=symbol,
                interval=str(payload.get("interval", "5m")),
            )
            return str(future.result(timeout=5.0))

        if self.webhook_push_url:
            req = urllib_request.Request(
                self.webhook_push_url,
                data=encoded,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib_request.urlopen(req, timeout=5.0) as resp:
                resp.read()
            return "http_webhook_pushed"

        return "simulated_local_publish"

    async def publish_closed_candle(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Asynchronously publish a closed 5-minute candle payload without blocking tick ingestion."""
        t0 = time.perf_counter()
        loop = asyncio.get_running_loop()
        message_id = await loop.run_in_executor(self._executor, self._publish_sync, payload)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        return {
            "status": "PUBLISHED",
            "message_id": message_id,
            "topic": self.topic_path,
            "symbol": payload.get("symbol"),
            "publish_latency_ms": latency_ms,
        }


class KiteWebSocketIngestionDaemon:
    """Persistent Kite Connect WebSocket daemon streaming CRUDEOIL and CRUDEOILM ticks."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        access_token: str | None = None,
        token_to_symbol: dict[int, str] | None = None,
        redis_client: MemorystoreRedisClient | None = None,
        aggregator: FiveMinuteCandleAggregator | None = None,
        publisher: PubSubCandlePublisher | None = None,
        on_closed_candle_callback: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.api_key = api_key or os.getenv("BROKER_API_KEY", "")
        self.access_token = access_token or os.getenv("BROKER_ACCESS_TOKEN", "")

        # Default MCX instrument token mapping (can be overridden via env or constructor)
        default_map = {
            int(os.getenv("KITE_TOKEN_CRUDEOIL", "670001")): CRUDEOIL.symbol,
            int(os.getenv("KITE_TOKEN_CRUDEOILM", "670002")): CRUDEOILM.symbol,
        }
        raw_map = token_to_symbol or default_map
        self.token_to_symbol: dict[int, str] = {
            int(tok): normalize_base_symbol(sym) for tok, sym in raw_map.items()
        }

        self.redis_client = redis_client or MemorystoreRedisClient()
        self.aggregator = aggregator or FiveMinuteCandleAggregator()
        self.publisher = publisher or PubSubCandlePublisher()
        self.on_closed_candle_callback = on_closed_candle_callback
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._ticker: Any | None = None

    @classmethod
    def from_secret_manager(
        cls,
        *,
        project_id: str | None = None,
        token_to_symbol: dict[int, str] | None = None,
    ) -> KiteWebSocketIngestionDaemon:
        """Instantiate the WebSocket daemon using credentials loaded from GCP Secret Manager."""
        cfg = get_config(project_id=project_id, allow_env_fallback=True)
        return cls(
            api_key=cfg.broker_api_key,
            access_token=cfg.broker_access_token or "",
            token_to_symbol=token_to_symbol,
            publisher=PubSubCandlePublisher(project_id=cfg.project_id),
        )

    @staticmethod
    def _extract_tick_timestamp(tick: dict[str, Any]) -> float:
        ts = tick.get("exchange_timestamp") or tick.get("timestamp")
        if isinstance(ts, datetime):
            return ts.timestamp()
        if isinstance(ts, (int, float)):
            return float(ts)
        return time.time()

    def process_kite_ticks(self, ticks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Process a batch of raw Kite WebSocket ticks, buffer to Redis, and publish closed 5m bars."""
        closed_events: list[dict[str, Any]] = []

        for tick in ticks:
            instrument_token = int(tick.get("instrument_token", 0))
            symbol = tick.get("symbol") or self.token_to_symbol.get(instrument_token)
            if not symbol:
                continue

            base_symbol = normalize_base_symbol(str(symbol))
            ltp = float(tick.get("last_price") or tick.get("ltp") or 0.0)
            if ltp <= 0.0:
                continue

            ts = self._extract_tick_timestamp(tick)
            volume_traded = tick.get("volume_traded")
            tick_volume = tick.get("last_traded_quantity") or tick.get("volume")
            oi = tick.get("oi")

            # Extract top-of-book bid/ask from Kite MODE_FULL depth if available
            depth = tick.get("depth") or {}
            buy_depth = depth.get("buy") or []
            sell_depth = depth.get("sell") or []
            bid = float(buy_depth[0]["price"]) if buy_depth and buy_depth[0].get("price") else None
            ask = float(sell_depth[0]["price"]) if sell_depth and sell_depth[0].get("price") else None

            # 1. Sub-millisecond tick buffer & live MTM update in Cloud Memorystore (Redis)
            try:
                self.redis_client.buffer_tick(
                    symbol=base_symbol,
                    ltp=ltp,
                    volume=float(tick_volume or 0.0),
                    timestamp=ts,
                    bid=bid,
                    ask=ask,
                    open_interest=float(oi) if oi is not None else None,
                )
            except Exception as exc:
                logger.debug("Redis tick buffer warning: %s", exc)

            # 2. Aggregate into real-time 5-minute OHLCV candle
            closed_payload = self.aggregator.ingest_tick(
                symbol=base_symbol,
                ltp=ltp,
                timestamp_seconds=ts,
                volume_traded=float(volume_traded) if volume_traded is not None else None,
                tick_volume=float(tick_volume) if tick_volume is not None and volume_traded is None else None,
                open_interest=float(oi) if oi is not None else None,
            )

            if closed_payload is not None:
                closed_events.append(closed_payload)
                self._dispatch_closed_candle(closed_payload)

        return closed_events

    def _dispatch_closed_candle(self, closed_payload: dict[str, Any]) -> None:
        """Non-blockingly publish closed 5-minute candle payload to Google Cloud Pub/Sub."""
        if self.on_closed_candle_callback is not None:
            self.on_closed_candle_callback(closed_payload)

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self.publisher.publish_closed_candle(closed_payload))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        except RuntimeError:
            # Executed from KiteTicker's Twisted background thread when no asyncio loop is on that thread
            self.publisher._executor.submit(self.publisher._publish_sync, closed_payload)

    def start(self, *, threaded: bool = False) -> Any:
        """Start the persistent KiteTicker WebSocket connection with automatic reconnection."""
        if KiteTicker is None:
            raise RuntimeError(
                "kiteconnect is not installed. Install it via `pip install kiteconnect`."
            )
        if not self.api_key or not self.access_token:
            raise ValueError("Kite `api_key` and `access_token` are required to start WebSocket stream.")

        kws = KiteTicker(
            self.api_key,
            self.access_token,
            reconnect=True,
            reconnect_max_tries=50,
            reconnect_max_delay=60,
        )
        tokens = list(self.token_to_symbol.keys())

        def on_connect(ws: Any, response: Any) -> None:
            logger.info("Connected to Kite Connect WebSocket. Subscribing to tokens: %s", tokens)
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)

        def on_ticks(ws: Any, ticks: list[dict[str, Any]]) -> None:
            self.process_kite_ticks(ticks)

        def on_error(ws: Any, code: int, reason: str) -> None:
            logger.error("Kite WebSocket error (code=%s): %s", code, reason)

        def on_close(ws: Any, code: int, reason: str) -> None:
            logger.warning("Kite WebSocket closed (code=%s): %s", code, reason)

        kws.on_connect = on_connect
        kws.on_ticks = on_ticks
        kws.on_error = on_error
        kws.on_close = on_close

        self._ticker = kws
        kws.connect(threaded=threaded)
        return kws


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    daemon = KiteWebSocketIngestionDaemon.from_secret_manager()
    daemon.start(threaded=False)
