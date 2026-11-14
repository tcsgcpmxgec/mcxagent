"""Phase 6: Live Zerodha Kite Broker Order Execution & Paper Fill Simulator (`broker_executor.py`).

Features:
1. Supports MCX Crude Oil standard (`CRUDEOIL`, 100 bbl, ₹100/pt) and mini (`CRUDEOILM`, 10 bbl, ₹10/pt)
   contracts via Zerodha KiteConnect (`kite.place_order(...)`).
2. Safety Toggle (`TRADING_MODE = "PAPER"` vs `"LIVE"`):
   - In `"PAPER"` mode (default unless `TRADING_MODE=LIVE`), fetches live tick quotes via `KiteDataFeed`
     and simulates realistic fills against the live tick price (`ltp`), computing exact slippage in points and INR.
   - In `"LIVE"` mode, places real `"MARKET"` or `"LIMIT"` orders on `"MCX"` via `kite.place_order(...)`
     and queries `kite.order_history(order_id)` for the verified exchange fill price (with fallback to live tick/entry).
3. Records full execution telemetry (`order_id`, `average_fill_price`, `requested_entry_price`,
   `slippage_pts`, `slippage_inr`, `timestamp`, `trading_mode`, `position_id`) and posts updates directly
   to the dynamic compounding ledger (`MemorystoreRedisClient`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import os
import time
from typing import Any, Final, Literal
import uuid

from core.config import get_config
from core.contracts import CRUDEOIL, CRUDEOILM, get_contract_specs, normalize_base_symbol
from core.telemetry import log_structured_event
from data_feed import KiteDataFeed
from services.redis_client import KEY_PREFIX, MemorystoreRedisClient, PaperPosition

try:
    from kiteconnect import KiteConnect
except ImportError:  # pragma: no cover
    KiteConnect = None  # type: ignore[assignment]

logger = logging.getLogger("mcxagent.broker_executor")

# Safety toggle: defaults to "PAPER" unless explicitly set to "LIVE" via environment or constructor
TRADING_MODE: Final[str] = os.getenv("TRADING_MODE", "PAPER").strip().upper()
BROKER_EXECUTIONS_HASH_KEY: Final[str] = f"{KEY_PREFIX}:broker:executions"
BROKER_AUDIT_TRAIL_LIST_KEY: Final[str] = f"{KEY_PREFIX}:broker:audit_trail"


@dataclass(frozen=True, slots=True)
class BrokerExecutionRecord:
    """Immutable execution record returned by `BrokerExecutor.execute_order(...)`."""

    order_id: str
    position_id: str
    signal_id: str | None
    trading_mode: Literal["PAPER", "LIVE"]
    exchange: str
    symbol: str
    tradingsymbol: str
    direction: Literal["LONG", "SHORT"]
    transaction_type: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT"]
    product: str
    lots: int
    lot_size_bbl: int
    quantity_bbl: int
    point_multiplier_inr: float
    requested_entry_price: float
    live_tick_ltp: float
    average_fill_price: float
    stop_loss: float
    target_price: float
    slippage_pts: float
    slippage_inr: float
    status: Literal["COMPLETE", "REJECTED", "SIMULATED_FILL"]
    executed_at: str
    ledger_snapshot: dict[str, Any]
    broker_raw_response: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BrokerExecutor:
    """Executes MCX `CRUDEOIL` (100 bbl) and `CRUDEOILM` (10 bbl) orders via KiteConnect or Paper Simulator."""

    def __init__(
        self,
        *,
        trading_mode: str | None = None,
        project_id: str | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
        access_token: str | None = None,
        kite_client: Any | None = None,
        data_feed: KiteDataFeed | None = None,
        redis_client: MemorystoreRedisClient | None = None,
        default_exchange: str = "MCX",
        default_product: str = "MIS",
    ) -> None:
        raw_mode = (trading_mode or os.getenv("TRADING_MODE") or TRADING_MODE or "PAPER").strip().upper()
        self.trading_mode: Literal["PAPER", "LIVE"] = "LIVE" if raw_mode == "LIVE" else "PAPER"
        self.project_id = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "mcx01-514711"
        )
        self.default_exchange = default_exchange
        self.default_product = default_product
        self._kite_client = kite_client
        self.data_feed = data_feed or KiteDataFeed(
            project_id=self.project_id,
            api_key=api_key,
            api_secret=api_secret,
            access_token=access_token,
            kite_client=kite_client,
        )
        self.redis_client = redis_client
        self.api_key = api_key or self.data_feed.api_key
        self.api_secret = api_secret or self.data_feed.api_secret
        self.access_token = access_token or self.data_feed.access_token
        self._local_executions: dict[str, dict[str, Any]] = {}
        self._local_audit_trail: list[dict[str, Any]] = []

    def _ensure_redis(self) -> MemorystoreRedisClient:
        if self.redis_client is None:
            self.redis_client = MemorystoreRedisClient()
            self.redis_client.initialize_paper_ledger(force_reset=False)
        return self.redis_client

    @property
    def kite(self) -> Any | None:
        """Return an authenticated KiteConnect client when available."""
        if self._kite_client is not None:
            return self._kite_client
        if self.data_feed.kite is not None:
            self._kite_client = self.data_feed.kite
            return self._kite_client
        if KiteConnect is not None and self.api_key and self.access_token:
            client = KiteConnect(api_key=self.api_key)
            client.set_access_token(self.access_token)
            self._kite_client = client
            return self._kite_client
        return None

    def resolve_mcx_tradingsymbol(self, symbol: str, explicit_tradingsymbol: str | None = None) -> tuple[str, str]:
        """Resolve canonical base symbol (`CRUDEOIL` or `CRUDEOILM`) and active MCX futures tradingsymbol."""
        base_symbol = normalize_base_symbol(symbol)
        if explicit_tradingsymbol:
            return base_symbol, explicit_tradingsymbol.strip().upper()
        env_override = os.getenv(f"KITE_TRADINGSYMBOL_{base_symbol}", "").strip().upper()
        if env_override:
            return base_symbol, env_override
        if hasattr(self, "data_feed") and self.data_feed is not None and hasattr(self.data_feed, "resolve_active_mcx_contract"):
            try:
                contract = self.data_feed.resolve_active_mcx_contract(base_symbol)
                tsym = str(contract.get("tradingsymbol", base_symbol)).strip().upper()
                if tsym:
                    return base_symbol, tsym
            except Exception:
                pass
        return base_symbol, base_symbol

    def _fetch_live_tick_price(self, base_symbol: str, fallback_price: float) -> tuple[float, str]:
        """Query live tick price (`ltp`) via `KiteDataFeed` with fallback to requested entry price."""
        try:
            raw_tick = self.data_feed.fetch_live_tick(base_symbol)
            tick_dict = (
                raw_tick.to_dict()
                if hasattr(raw_tick, "to_dict") and callable(raw_tick.to_dict)
                else dict(raw_tick)
            )
            ltp = float(tick_dict.get("ltp", tick_dict.get("last_price", 0.0)) or 0.0)
            source = str(tick_dict.get("source", "KITE_TICK"))
            if ltp > 0:
                return round(ltp, 2), source
        except Exception as exc:
            logger.debug("Live tick fetch in BrokerExecutor fell back to entry price: %s", exc)
        return round(float(fallback_price), 2), "REQUESTED_ENTRY_FALLBACK"

    def _persist_execution_record(self, record: BrokerExecutionRecord) -> None:
        payload = record.to_dict()
        self._local_executions[record.order_id] = payload
        self._local_audit_trail.append(
            {
                "event_type": "BROKER_ORDER_EXECUTED",
                "order_id": record.order_id,
                "signal_id": record.signal_id,
                "trading_mode": record.trading_mode,
                "symbol": record.symbol,
                "direction": record.direction,
                "lots": record.lots,
                "average_fill_price": record.average_fill_price,
                "slippage_pts": record.slippage_pts,
                "slippage_inr": record.slippage_inr,
                "timestamp": record.executed_at,
            }
        )
        try:
            redis_client = self._ensure_redis()
            serialized = json.dumps(payload, separators=(",", ":"))
            redis_client.client.hset(BROKER_EXECUTIONS_HASH_KEY, record.order_id, serialized)
            redis_client.client.lpush(BROKER_AUDIT_TRAIL_LIST_KEY, serialized)
        except Exception as exc:
            logger.debug("Redis execution persistence skipped: %s", exc)

    def record_audit_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Record an execution or dismissal event to the broker audit trail."""
        enriched = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "trading_mode": self.trading_mode,
            **event,
        }
        self._local_audit_trail.append(enriched)
        try:
            redis_client = self._ensure_redis()
            redis_client.client.lpush(
                BROKER_AUDIT_TRAIL_LIST_KEY,
                json.dumps(enriched, separators=(",", ":")),
            )
        except Exception as exc:
            logger.debug("Redis audit trail append skipped: %s", exc)
        return enriched

    def get_execution(self, order_id: str) -> dict[str, Any] | None:
        try:
            redis_client = self._ensure_redis()
            raw = redis_client.client.hget(BROKER_EXECUTIONS_HASH_KEY, order_id)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        return self._local_executions.get(order_id)

    def list_executions(self) -> list[dict[str, Any]]:
        """Return all recorded broker order executions from Redis or local memory."""
        try:
            redis_client = self._ensure_redis()
            raw_map = redis_client.client.hgetall(BROKER_EXECUTIONS_HASH_KEY)
            if raw_map:
                return [json.loads(v) for v in raw_map.values()]
        except Exception:
            pass
        return list(self._local_executions.values())

    def execute_order(
        self,
        trade_payload: dict[str, Any] | None = None,
        *,
        symbol: str | None = None,
        direction: str | None = None,
        lots: int | None = None,
        entry_price: float | None = None,
        stop_loss: float | None = None,
        target_price: float | None = None,
        order_type: Literal["MARKET", "LIMIT"] = "MARKET",
        product: str | None = None,
        signal_id: str | None = None,
        expectancy_r: float | None = None,
        trading_mode_override: str | None = None,
        tradingsymbol: str | None = None,
        enforce_margin_gate: bool = False,
    ) -> BrokerExecutionRecord:
        """Execute an MCX Crude Oil (`CRUDEOIL` 100 bbl or `CRUDEOILM` 10 bbl) order and update the dynamic ledger.

        - In `PAPER` mode: simulates fill against the live tick price (`KiteDataFeed.fetch_live_tick`),
          computes slippage vs `requested_entry_price`, opens the position in the dynamic compounding
          ledger, and marks the ledger to market at the live tick price.
        - In `LIVE` mode: calls `kite.place_order(...)` on exchange `"MCX"`, retrieves the live fill
          price from `kite.order_history(order_id)` (or live tick), and posts the position to the ledger.
        """
        t0 = time.perf_counter()
        payload = dict(trade_payload or {})
        raw_symbol = str(symbol or payload.get("symbol", "CRUDEOILM"))
        base_symbol, resolved_tradingsymbol = self.resolve_mcx_tradingsymbol(
            raw_symbol,
            explicit_tradingsymbol=tradingsymbol or payload.get("tradingsymbol"),
        )
        spec = get_contract_specs(base_symbol)
        lot_size_bbl = int(spec.lot_size)
        point_multiplier_inr = float(spec.point_multiplier)

        raw_dir = str(direction or payload.get("direction") or payload.get("side") or "LONG").strip().upper()
        resolved_direction: Literal["LONG", "SHORT"] = "SHORT" if raw_dir in ("SHORT", "SELL") else "LONG"
        transaction_type: Literal["BUY", "SELL"] = "BUY" if resolved_direction == "LONG" else "SELL"

        resolved_lots = max(int(lots if lots is not None else payload.get("lots", 1) or 1), 1)
        if enforce_margin_gate or bool(payload.get("enforce_margin_gate", False)):
            redis_pre = self._ensure_redis()
            pre_summary = redis_pre.get_portfolio_summary()
            avail_margin = float(pre_summary.get("available_margin_inr", 0.0))
            margin_per_lot = float(spec.initial_margin_inr)
            required_margin = margin_per_lot * resolved_lots
            if required_margin > avail_margin:
                raise ValueError(
                    f"Insufficient available margin for {base_symbol}: required ₹{required_margin:,.2f} "
                    f"({resolved_lots} lot(s) @ ₹{margin_per_lot:,.2f}/lot) exceeds available margin ₹{avail_margin:,.2f}."
                )
        quantity_bbl = resolved_lots * lot_size_bbl

        resolved_order_type: Literal["MARKET", "LIMIT"] = (
            "LIMIT"
            if str(payload.get("order_type", order_type)).strip().upper() == "LIMIT"
            else "MARKET"
        )
        resolved_product = str(product or payload.get("product") or self.default_product).strip().upper()
        resolved_signal_id = signal_id or payload.get("signal_id")

        requested_entry = float(
            entry_price
            if entry_price is not None
            else payload.get("entry_price", payload.get("price", 0.0)) or 0.0
        )

        # Fetch live tick price for realistic fill simulation and MTM valuation
        live_tick_ltp, tick_source = self._fetch_live_tick_price(
            base_symbol,
            fallback_price=requested_entry if requested_entry > 0 else 6200.0,
        )
        if requested_entry <= 0:
            requested_entry = live_tick_ltp

        resolved_stop = float(
            stop_loss
            if stop_loss is not None
            else payload.get("stop_loss", requested_entry - (20.0 if resolved_direction == "LONG" else -20.0))
        )
        resolved_target = float(
            target_price
            if target_price is not None
            else payload.get(
                "target_price",
                payload.get("target_t2", requested_entry + (45.0 if resolved_direction == "LONG" else -45.0)),
            )
        )
        resolved_expectancy_r = float(
            expectancy_r if expectancy_r is not None else payload.get("expectancy_r", 0.5)
        )

        effective_mode: Literal["PAPER", "LIVE"] = (
            "LIVE"
            if str(trading_mode_override or self.trading_mode).strip().upper() == "LIVE"
            else "PAPER"
        )

        order_id: str
        average_fill_price: float
        exec_status: Literal["COMPLETE", "REJECTED", "SIMULATED_FILL"]
        broker_raw_response: dict[str, Any]

        if effective_mode == "LIVE":
            kite_client = self.kite
            if kite_client is None:
                raise RuntimeError(
                    "TRADING_MODE='LIVE' requires an authenticated KiteConnect client "
                    "(BROKER_API_KEY and BROKER_ACCESS_TOKEN)."
                )

            order_params: dict[str, Any] = {
                "variety": getattr(kite_client, "VARIETY_REGULAR", "regular"),
                "exchange": getattr(kite_client, "EXCHANGE_MCX", self.default_exchange),
                "tradingsymbol": resolved_tradingsymbol,
                "transaction_type": (
                    getattr(kite_client, "TRANSACTION_TYPE_BUY", "BUY")
                    if transaction_type == "BUY"
                    else getattr(kite_client, "TRANSACTION_TYPE_SELL", "SELL")
                ),
                "quantity": resolved_lots,
                "product": resolved_product,
                "order_type": (
                    getattr(kite_client, "ORDER_TYPE_LIMIT", "LIMIT")
                    if resolved_order_type == "LIMIT"
                    else getattr(kite_client, "ORDER_TYPE_MARKET", "MARKET")
                ),
                "validity": getattr(kite_client, "VALIDITY_DAY", "DAY"),
                "tag": (resolved_signal_id or "mcx_council")[:20],
            }
            if resolved_order_type == "LIMIT":
                order_params["price"] = round(requested_entry, 2)

            raw_order_id = kite_client.place_order(**order_params)
            order_id = str(raw_order_id)

            # Query Kite order_history for verified average fill price if available
            fill_price = live_tick_ltp if resolved_order_type == "MARKET" else requested_entry
            history_records: list[dict[str, Any]] = []
            if hasattr(kite_client, "order_history") and callable(kite_client.order_history):
                try:
                    history_records = list(kite_client.order_history(order_id) or [])
                    for entry in reversed(history_records):
                        avg_px = float(entry.get("average_price") or 0.0)
                        if avg_px > 0:
                            fill_price = avg_px
                            break
                except Exception as exc:
                    logger.debug("kite.order_history lookup skipped for %s: %s", order_id, exc)

            average_fill_price = round(float(fill_price), 2)
            exec_status = "COMPLETE"
            broker_raw_response = {
                "provider": "ZERODHA_KITE_CONNECT",
                "trading_mode": "LIVE",
                "order_id": order_id,
                "order_params": order_params,
                "order_history_tail": history_records[-1] if history_records else None,
                "tick_source": tick_source,
            }
        else:
            # PAPER mode: simulate fill against live tick price (`live_tick_ltp`)
            order_id = f"PAPER-MCX-{uuid.uuid4().hex[:10].upper()}"
            average_fill_price = (
                round(requested_entry, 2)
                if resolved_order_type == "LIMIT" and requested_entry > 0
                else round(live_tick_ltp, 2)
            )
            exec_status = "SIMULATED_FILL"
            broker_raw_response = {
                "provider": "MCX_PAPER_SIMULATOR",
                "trading_mode": "PAPER",
                "order_id": order_id,
                "tick_source": tick_source,
                "live_tick_ltp": live_tick_ltp,
                "simulated_lot_size_bbl": lot_size_bbl,
                "simulated_quantity_bbl": quantity_bbl,
            }

        # Calculate slippage (positive slippage_pts = adverse slippage relative to requested entry)
        if resolved_direction == "LONG":
            slippage_pts = round(average_fill_price - requested_entry, 2)
        else:
            slippage_pts = round(requested_entry - average_fill_price, 2)
        slippage_inr = round(slippage_pts * point_multiplier_inr * resolved_lots, 2)

        executed_at = datetime.now(timezone.utc).isoformat()

        # Post executed position and live MTM update to the dynamic compounding ledger
        redis_client = self._ensure_redis()
        position: PaperPosition = redis_client.open_paper_position(
            symbol=base_symbol,
            side=resolved_direction,
            entry_price=average_fill_price,
            stop_loss=round(resolved_stop, 2),
            target_price=round(resolved_target, 2),
            lots=resolved_lots,
            expectancy_r=resolved_expectancy_r,
            strategy_tag=f"broker_{effective_mode.lower()}_{order_id}",
        )
        try:
            redis_client.buffer_tick(symbol=base_symbol, ltp=live_tick_ltp)
            redis_client.update_mark_to_market(symbol=base_symbol, current_price=live_tick_ltp)
        except Exception as exc:
            logger.debug("Post-fill MTM update skipped: %s", exc)

        ledger_summary = redis_client.get_portfolio_summary()
        execution_latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        broker_raw_response["execution_latency_ms"] = execution_latency_ms

        record = BrokerExecutionRecord(
            order_id=order_id,
            position_id=position.trade_id,
            signal_id=resolved_signal_id,
            trading_mode=effective_mode,
            exchange=self.default_exchange,
            symbol=base_symbol,
            tradingsymbol=resolved_tradingsymbol,
            direction=resolved_direction,
            transaction_type=transaction_type,
            order_type=resolved_order_type,
            product=resolved_product,
            lots=resolved_lots,
            lot_size_bbl=lot_size_bbl,
            quantity_bbl=quantity_bbl,
            point_multiplier_inr=point_multiplier_inr,
            requested_entry_price=round(requested_entry, 2),
            live_tick_ltp=round(live_tick_ltp, 2),
            average_fill_price=average_fill_price,
            stop_loss=round(resolved_stop, 2),
            target_price=round(resolved_target, 2),
            slippage_pts=slippage_pts,
            slippage_inr=slippage_inr,
            status=exec_status,
            executed_at=executed_at,
            ledger_snapshot=ledger_summary,
            broker_raw_response=broker_raw_response,
        )
        self._persist_execution_record(record)
        log_structured_event(
            "BROKER_ORDER_EXECUTED",
            component="broker_executor",
            latency_ms=execution_latency_ms,
            order_id=order_id,
            position_id=position.trade_id,
            signal_id=resolved_signal_id,
            trading_mode=effective_mode,
            symbol=base_symbol,
            direction=resolved_direction,
            lots=resolved_lots,
            quantity_bbl=quantity_bbl,
            requested_entry_price=round(requested_entry, 2),
            average_fill_price=average_fill_price,
            slippage_pts=slippage_pts,
            slippage_inr=slippage_inr,
            current_equity_inr=ledger_summary.get("current_equity_inr", 20000.0),
        )
        return record


_DEFAULT_BROKER_EXECUTOR: BrokerExecutor | None = None


def get_broker_executor(
    *,
    redis_client: MemorystoreRedisClient | None = None,
    trading_mode: str | None = None,
) -> BrokerExecutor:
    """Return the singleton `BrokerExecutor` instance."""
    global _DEFAULT_BROKER_EXECUTOR
    if _DEFAULT_BROKER_EXECUTOR is None:
        _DEFAULT_BROKER_EXECUTOR = BrokerExecutor(
            trading_mode=trading_mode,
            redis_client=redis_client,
        )
    else:
        if redis_client is not None and _DEFAULT_BROKER_EXECUTOR.redis_client is None:
            _DEFAULT_BROKER_EXECUTOR.redis_client = redis_client
        if trading_mode is not None:
            _DEFAULT_BROKER_EXECUTOR.trading_mode = (
                "LIVE" if trading_mode.strip().upper() == "LIVE" else "PAPER"
            )
    return _DEFAULT_BROKER_EXECUTOR
