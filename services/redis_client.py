"""Google Cloud Memorystore (Redis) client for low-latency tick buffering and ₹20,000 paper-trade tracking."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
import time
import uuid
from typing import Any, Final, Generator, Literal

from core.contracts import get_contract_spec, get_multiplier, normalize_base_symbol
from core.telemetry import log_structured_event

try:
    import redis
except ImportError:  # pragma: no cover - optional at import time until connection is established
    redis = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Paper capital. PAPER_CAPITAL_INR (env) changes it; an existing ledger is topped up (or reduced) by the difference,
# keeping its trade history (see initialize_paper_ledger).
INITIAL_PAPER_CAPITAL_INR: Final[Decimal] = Decimal(os.getenv("PAPER_CAPITAL_INR", "20000.00")).quantize(Decimal("0.01"))
DEFAULT_TICK_BUFFER_SIZE: Final[int] = 1500
KEY_PREFIX: Final[str] = "mcx"

TradeSide = Literal["LONG", "SHORT"]


class _AwaitableDict(dict):
    """Dictionary that can also be awaited (`await client.initialize_paper_ledger(...)`)."""

    def __await__(self) -> Generator[Any, None, dict[str, Any]]:
        async def _coro() -> dict[str, Any]:
            return dict(self)
        return _coro().__await__()


class _InMemoryRedisStore:
    """In-memory Redis-compatible store used automatically when a live Redis server is unreachable."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def pipeline(self, transaction: bool = False) -> _InMemoryRedisStore:
        return self

    def execute(self) -> list[Any]:
        return []

    def rpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).append(value)

    def lpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).insert(0, value)

    def ltrim(self, key: str, start: int, end: int) -> None:
        lst = self.lists.get(key, [])
        self.lists[key] = lst[start:] if end == -1 else lst[start : end + 1]

    def lrange(self, key: str, start: int, end: int) -> list[str]:
        lst = self.lists.get(key, [])
        return lst[start:] if end == -1 else lst[start : end + 1]

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        _ = ex
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    def get(self, key: str) -> str | None:
        return self.kv.get(key)

    def exists(self, key: str) -> bool:
        return key in self.hashes or key in self.kv or key in self.lists

    def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        h = self.hashes.setdefault(key, {})
        if mapping:
            h.update({str(k): str(v) for k, v in mapping.items()})
        if field is not None and value is not None:
            h[str(field)] = str(value)

    def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(str(field))

    def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def hdel(self, key: str, field: str) -> None:
        self.hashes.get(key, {}).pop(str(field), None)

    def delete(self, key: str) -> None:
        self.hashes.pop(key, None)
        self.kv.pop(key, None)
        self.lists.pop(key, None)


@dataclass(frozen=True, slots=True)
class TickData:
    """Normalized low-latency market tick for an MCX Crude Oil contract."""

    symbol: str
    ltp: float
    volume: float
    timestamp: float
    bid: float | None = None
    ask: float | None = None
    open_interest: float | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, payload: str | bytes) -> TickData:
        raw = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
        return cls(**raw)


@dataclass(frozen=True, slots=True)
class PaperPosition:
    """Active paper-trade position tracked in Cloud Memorystore."""

    trade_id: str
    symbol: str
    side: TradeSide
    lots: int
    lot_size: int
    point_multiplier: Decimal
    entry_price: Decimal
    stop_loss: Decimal
    target_price: Decimal
    current_price: Decimal
    unrealized_pnl_inr: Decimal
    opened_at: str
    expectancy_r: float = 0.0
    strategy_tag: str = "ai_council"
    # Trade-management state: the stop may be tightened later, so R is measured against the ORIGINAL stop.
    initial_stop: Decimal | None = None
    peak_price: Decimal | None = None  # best price seen since entry (high for LONG, low for SHORT)
    atr_at_entry: Decimal | None = None
    management_log: str = ""
    targets_hit: int = 0      # staged targets already taken (cmv targets_atr)
    initial_lots: int = 0     # lots at entry; 0 on positions opened before staged targets existed

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key, value in data.items():
            if isinstance(value, Decimal):
                data[key] = str(value)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PaperPosition:
        return cls(
            trade_id=str(data["trade_id"]),
            symbol=str(data["symbol"]),
            side=data["side"],
            lots=int(data["lots"]),
            lot_size=int(data["lot_size"]),
            point_multiplier=Decimal(str(data["point_multiplier"])),
            entry_price=Decimal(str(data["entry_price"])),
            stop_loss=Decimal(str(data["stop_loss"])),
            target_price=Decimal(str(data["target_price"])),
            current_price=Decimal(str(data["current_price"])),
            unrealized_pnl_inr=Decimal(str(data["unrealized_pnl_inr"])),
            opened_at=str(data["opened_at"]),
            expectancy_r=float(data.get("expectancy_r", 0.0)),
            strategy_tag=str(data.get("strategy_tag", "ai_council")),
            initial_stop=Decimal(str(data["initial_stop"])) if data.get("initial_stop") not in (None, "None") else None,
            peak_price=Decimal(str(data["peak_price"])) if data.get("peak_price") not in (None, "None") else None,
            atr_at_entry=Decimal(str(data["atr_at_entry"])) if data.get("atr_at_entry") not in (None, "None") else None,
            management_log=str(data.get("management_log", "")),
            targets_hit=int(data.get("targets_hit", 0) or 0),
            initial_lots=int(data.get("initial_lots", 0) or 0),
        )

    def __str__(self) -> str:
        return self.trade_id

    def __await__(self) -> Generator[Any, None, PaperPosition]:
        async def _coro() -> PaperPosition:
            return self
        return _coro().__await__()


@dataclass(frozen=True, slots=True)
class ClosedPaperTrade:
    """Completed paper-trade record emitted when an active position is closed."""

    trade_id: str
    symbol: str
    side: TradeSide
    lots: int
    point_multiplier: Decimal
    entry_price: Decimal
    exit_price: Decimal
    stop_loss: Decimal
    target_price: Decimal
    realized_points: Decimal
    realized_pnl_inr: Decimal
    realized_r_multiple: float
    capital_before_inr: Decimal
    capital_after_inr: Decimal
    exit_reason: str
    opened_at: str
    closed_at: str
    expectancy_r: float
    gross_pnl_inr: Decimal = Decimal("0.00")
    costs_inr: Decimal = Decimal("0.00")
    setup: str = ""  # strategy tag of the position, e.g. auto_rule|TRENDING|LONG (used for measured win rates)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key, value in data.items():
            if isinstance(value, Decimal):
                data[key] = float(value)
        return data

    def __str__(self) -> str:
        return f"{self.realized_pnl_inr:,.2f}"

    def __await__(self) -> Generator[Any, None, ClosedPaperTrade]:
        async def _coro() -> ClosedPaperTrade:
            return self
        return _coro().__await__()


class MemorystoreRedisClient:
    """Google Cloud Memorystore (Redis) client for tick buffering and ₹20,000 paper-trade tracking."""

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        password: str | None = None,
        db: int = 0,
        redis_client: Any | None = None,
        initial_capital_inr: Decimal = INITIAL_PAPER_CAPITAL_INR,
        max_tick_buffer: int = DEFAULT_TICK_BUFFER_SIZE,
        book: str = "",
        capital_env: str = "PAPER_CAPITAL_INR",
    ) -> None:
        self.host = host or os.getenv("REDIS_HOST", "127.0.0.1")
        self.port = int(port or os.getenv("REDIS_PORT", "6379"))
        self.password = password or os.getenv("REDIS_PASSWORD")
        self.db = db
        self._client = redis_client
        self.initial_capital_inr = Decimal(str(initial_capital_inr)).quantize(Decimal("0.01"))
        self.max_tick_buffer = max_tick_buffer
        # A separate paper account in the same Redis: "" is the main (CMV/VER) book; e.g. "gem" keeps its own capital,
        # open positions and closed trades under mcx:paper:gem:*. Ticks are shared by every book.
        self.book = book.strip().lower()
        self.capital_env = capital_env

    def book_client(self, book: str, *, initial_capital_inr: Decimal | float, capital_env: str) -> "MemorystoreRedisClient":
        """Another paper book on the same Redis connection (or the same in-memory fallback store)."""
        return MemorystoreRedisClient(redis_client=self.client, initial_capital_inr=Decimal(str(initial_capital_inr)),
                                      max_tick_buffer=self.max_tick_buffer, book=book, capital_env=capital_env)

    @property
    def client(self) -> Any:
        """Lazily initialize the pooled Redis connection or fall back to in-memory store for dry runs."""
        if self._client is None:
            if redis is not None:
                try:
                    pool = redis.ConnectionPool(
                        host=self.host,
                        port=self.port,
                        password=self.password,
                        db=self.db,
                        decode_responses=True,
                        socket_timeout=1.0,
                        socket_connect_timeout=1.0,
                        health_check_interval=30,
                    )
                    candidate = redis.Redis(connection_pool=pool)
                    candidate.ping()
                    self._client = candidate
                except Exception:
                    self._client = _InMemoryRedisStore()
            else:
                self._client = _InMemoryRedisStore()
        return self._client

    @property
    def backend(self) -> str:
        """MEMORYSTORE when a real Redis answered PING, else IN_MEMORY_FALLBACK (state is lost on restart)."""
        return "IN_MEMORY_FALLBACK" if isinstance(self.client, _InMemoryRedisStore) else "MEMORYSTORE"

    @staticmethod
    def _tick_list_key(symbol: str) -> str:
        base = normalize_base_symbol(symbol)
        return f"{KEY_PREFIX}:ticks:{base}"

    @staticmethod
    def _latest_tick_key(symbol: str) -> str:
        base = normalize_base_symbol(symbol)
        return f"{KEY_PREFIX}:last_tick:{base}"

    def _capital_key(self) -> str:
        return f"{KEY_PREFIX}:paper{':' + self.book if self.book else ''}:capital_state"

    def _positions_hash_key(self) -> str:
        return f"{KEY_PREFIX}:paper{':' + self.book if self.book else ''}:open_positions"

    def _closed_trades_list_key(self) -> str:
        return f"{KEY_PREFIX}:paper{':' + self.book if self.book else ''}:closed_trades"

    def buffer_tick(
        self,
        symbol: str,
        ltp: float,
        volume: float = 0.0,
        *,
        timestamp: float | None = None,
        bid: float | None = None,
        ask: float | None = None,
        open_interest: float | None = None,
    ) -> TickData:
        """Buffer an incoming tick in Memorystore and update mark-to-market for active positions."""
        base_symbol = normalize_base_symbol(symbol)
        tick = TickData(
            symbol=base_symbol,
            ltp=float(ltp),
            volume=float(volume),
            timestamp=float(timestamp if timestamp is not None else time.time()),
            bid=float(bid) if bid is not None else None,
            ask=float(ask) if ask is not None else None,
            open_interest=float(open_interest) if open_interest is not None else None,
        )
        serialized = tick.to_json()
        list_key = self._tick_list_key(base_symbol)
        latest_key = self._latest_tick_key(base_symbol)

        pipe = self.client.pipeline(transaction=False)
        pipe.rpush(list_key, serialized)
        pipe.ltrim(list_key, -self.max_tick_buffer, -1)
        pipe.set(latest_key, serialized)
        pipe.execute()

        self.mark_to_market(base_symbol, Decimal(str(ltp)))
        return tick

    def get_buffered_ticks(self, symbol: str, limit: int = 300) -> list[TickData]:
        """Fetch the most recent buffered ticks for a symbol from Memorystore."""
        if limit <= 0:
            return []
        list_key = self._tick_list_key(symbol)
        raw_items = self.client.lrange(list_key, -limit, -1)
        return [TickData.from_json(item) for item in raw_items]

    def get_latest_tick(self, symbol: str) -> TickData | None:
        """Retrieve the latest cached tick for a symbol."""
        raw = self.client.get(self._latest_tick_key(symbol))
        return TickData.from_json(raw) if raw else None

    def initialize_paper_ledger(
        self,
        *,
        initial_capital: Decimal | float | None = None,
        force_reset: bool = False,
    ) -> _AwaitableDict:
        """Create the paper ledger if missing; if PAPER_CAPITAL_INR changed, adjust the existing baseline to it."""
        if initial_capital is not None:
            self.initial_capital_inr = Decimal(str(initial_capital)).quantize(Decimal("0.01"))
        cap_key = self._capital_key()
        if force_reset or not self.client.exists(cap_key):
            initial_state = {
                "baseline_capital_inr": str(self.initial_capital_inr),
                "realized_capital_inr": str(self.initial_capital_inr),
                "unrealized_pnl_inr": "0.00",
                "realized_pnl_inr": "0.00",
                "total_trades": "0",
                "winning_trades": "0",
                "losing_trades": "0",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self.client.hset(cap_key, mapping=initial_state)
            if force_reset:
                self.client.delete(self._positions_hash_key())
                self.client.delete(self._closed_trades_list_key())
        elif os.getenv(self.capital_env):
            # Configured capital differs from the stored baseline: add the difference to the baseline and to the
            # realized capital (a deposit or withdrawal), so past trades and their P&L are kept.
            raw = self.client.hgetall(cap_key)
            stored = Decimal(str(raw.get("baseline_capital_inr", self.initial_capital_inr)))
            diff = self.initial_capital_inr - stored
            if diff != 0:
                realized = Decimal(str(raw.get("realized_capital_inr", stored)))
                self.client.hset(cap_key, mapping={
                    "baseline_capital_inr": str(self.initial_capital_inr),
                    "realized_capital_inr": str((realized + diff).quantize(Decimal("0.01"))),
                    "last_capital_adjustment": f"{datetime.now(timezone.utc).isoformat()} {stored} -> {self.initial_capital_inr}",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
        return _AwaitableDict(self.get_portfolio_summary())

    def get_portfolio_summary(self) -> dict[str, Any]:
        """Return live compounding equity (`Initial Baseline + Realized P&L + Unrealized MTM P&L`), growth %, and 2% risk limit."""
        cap_key = self._capital_key()
        raw = self.client.hgetall(cap_key)
        if not raw:
            return dict(self.initialize_paper_ledger(force_reset=False))

        baseline = Decimal(str(raw.get("baseline_capital_inr", self.initial_capital_inr)))
        realized_cap = Decimal(str(raw.get("realized_capital_inr", self.initial_capital_inr)))
        realized_pnl = Decimal(str(raw.get("realized_pnl_inr", "0.00")))

        open_positions = self.list_open_positions()
        unrealized_pnl = sum(
            (pos.unrealized_pnl_inr for pos in open_positions), Decimal("0.00")
        )
        # Dynamic Compounding Equity: Current Equity = Initial Baseline + Realized P&L + Unrealized MTM P&L
        current_equity = (baseline + realized_pnl + unrealized_pnl).quantize(Decimal("0.01"))
        compounded_growth_inr = (current_equity - baseline).quantize(Decimal("0.01"))
        compounded_growth_pct = (
            round(float((compounded_growth_inr / baseline) * Decimal("100.0")), 4)
            if baseline > Decimal("0")
            else 0.0
        )
        max_allowable_risk_inr = round(float(current_equity) * 0.02, 2)

        return {
            "initial_baseline_inr": float(baseline),
            "baseline_capital_inr": float(baseline),
            "realized_capital_inr": float(realized_cap),
            "realized_pnl_inr": float(realized_pnl),
            "unrealized_pnl_inr": float(unrealized_pnl),
            "unrealized_mtm_pnl_inr": float(unrealized_pnl),
            "current_equity": float(current_equity),
            "current_equity_inr": float(current_equity),
            "effective_equity_inr": float(current_equity),
            "compounded_growth_inr": float(compounded_growth_inr),
            "compounded_growth_pct": compounded_growth_pct,
            "max_allowable_risk_pct": 2.0,
            "max_allowable_risk_inr": max_allowable_risk_inr,
            "open_positions_count": len(open_positions),
            "total_trades": int(raw.get("total_trades", 0)),
            "winning_trades": int(raw.get("winning_trades", 0)),
            "losing_trades": int(raw.get("losing_trades", 0)),
            "updated_at": str(raw.get("updated_at", "")),
        }

    def open_paper_position(
        self,
        *,
        symbol: str,
        entry_price: float | Decimal,
        stop_loss: float | Decimal,
        side: TradeSide | None = None,
        target_price: float | Decimal | None = None,
        lots: int = 1,
        multiplier: float | Decimal | None = None,
        expectancy_r: float = 0.35,
        strategy_tag: str = "ai_council",
        trade_id: str | None = None,
        atr: float | Decimal | None = None,
    ) -> PaperPosition:
        """Open and track a new paper position against the ₹20,000 capital baseline."""
        if lots <= 0:
            raise ValueError(f"lots must be positive, got {lots}.")

        self.initialize_paper_ledger(force_reset=False)
        spec = get_contract_spec(symbol)
        resolved_multiplier = (
            Decimal(str(multiplier)) if multiplier is not None else get_multiplier(symbol)
        )

        entry_dec = Decimal(str(entry_price)).quantize(Decimal("0.01"))
        stop_dec = Decimal(str(stop_loss)).quantize(Decimal("0.01"))

        resolved_side: TradeSide = (
            side if side is not None else ("LONG" if stop_dec < entry_dec else "SHORT")
        )
        if resolved_side not in ("LONG", "SHORT"):
            raise ValueError(f"side must be 'LONG' or 'SHORT', got {resolved_side!r}.")

        risk_points = abs(entry_dec - stop_dec)
        if risk_points <= Decimal("0"):
            raise ValueError("stop_loss cannot equal entry_price.")

        if target_price is not None:
            target_dec = Decimal(str(target_price)).quantize(Decimal("0.01"))
        else:
            target_dec = (
                entry_dec + (risk_points * Decimal("2.0"))
                if resolved_side == "LONG"
                else entry_dec - (risk_points * Decimal("2.0"))
            ).quantize(Decimal("0.01"))

        total_trade_risk_inr = risk_points * resolved_multiplier * Decimal(lots)
        summary = self.get_portfolio_summary()
        available_equity = Decimal(str(summary["effective_equity_inr"]))

        if available_equity <= Decimal("0") or total_trade_risk_inr > available_equity:
            raise ValueError(
                f"Insufficient paper capital: trade risk ₹{total_trade_risk_inr:.2f} exceeds "
                f"available equity ₹{available_equity:.2f} (baseline ₹{self.initial_capital_inr})."
            )

        position = PaperPosition(
            trade_id=trade_id or f"paper_{uuid.uuid4().hex[:12]}",
            symbol=spec.symbol,
            side=resolved_side,
            lots=lots,
            lot_size=spec.lot_size,
            point_multiplier=resolved_multiplier,
            entry_price=entry_dec,
            stop_loss=stop_dec,
            target_price=target_dec,
            current_price=entry_dec,
            unrealized_pnl_inr=Decimal("0.00"),
            opened_at=datetime.now(timezone.utc).isoformat(),
            expectancy_r=float(expectancy_r),
            strategy_tag=strategy_tag,
            initial_stop=stop_dec,
            peak_price=entry_dec,
            atr_at_entry=Decimal(str(atr)).quantize(Decimal("0.01")) if atr else None,
            initial_lots=lots,
        )

        self.client.hset(
            self._positions_hash_key(),
            position.trade_id,
            json.dumps(position.to_dict(), separators=(",", ":")),
        )
        return position

    def update_position(self, position: PaperPosition, **changes: Any) -> PaperPosition:
        """Persist changed fields (stop_loss, peak_price, management_log) of an open position."""
        from dataclasses import replace

        updated = replace(position, **changes)
        self.client.hset(
            self._positions_hash_key(), updated.trade_id,
            json.dumps(updated.to_dict(), separators=(",", ":")),
        )
        return updated

    def list_open_positions(self, symbol: str | None = None) -> list[PaperPosition]:
        """List all active paper-trade positions currently tracked in Memorystore."""
        raw_map = self.client.hgetall(self._positions_hash_key())
        positions: list[PaperPosition] = []
        target_base = normalize_base_symbol(symbol) if symbol else None

        for payload in raw_map.values():
            pos = PaperPosition.from_dict(json.loads(payload))
            if target_base is None or pos.symbol == target_base:
                positions.append(pos)
        return positions

    @staticmethod
    def _compute_signed_points(side: TradeSide, entry: Decimal, price: Decimal) -> Decimal:
        return (price - entry) if side == "LONG" else (entry - price)

    def mark_to_market(self, symbol: str, current_price: float | Decimal) -> list[PaperPosition]:
        """Update unrealized PnL across all open paper positions for `symbol`."""
        price_dec = Decimal(str(current_price)).quantize(Decimal("0.01"))
        positions = self.list_open_positions(symbol=symbol)
        if not positions:
            return []

        updated_positions: list[PaperPosition] = []
        for pos in positions:
            signed_pts = self._compute_signed_points(pos.side, pos.entry_price, price_dec)
            unrealized_inr = (
                signed_pts * pos.point_multiplier * Decimal(pos.lots)
            ).quantize(Decimal("0.01"))
            from dataclasses import replace

            peak = pos.peak_price if pos.peak_price is not None else pos.entry_price
            peak = max(peak, price_dec) if pos.side == "LONG" else min(peak, price_dec)
            updated = replace(pos, current_price=price_dec, unrealized_pnl_inr=unrealized_inr, peak_price=peak)
            self.client.hset(
                self._positions_hash_key(),
                updated.trade_id,
                json.dumps(updated.to_dict(), separators=(",", ":")),
            )
            updated_positions.append(updated)

        total_unrealized = sum(
            (p.unrealized_pnl_inr for p in self.list_open_positions()), Decimal("0.00")
        )
        self.client.hset(
            self._capital_key(),
            mapping={
                "unrealized_pnl_inr": str(total_unrealized.quantize(Decimal("0.01"))),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return updated_positions

    def update_mark_to_market(
        self,
        symbol: str,
        current_price: float | Decimal,
    ) -> list[PaperPosition]:
        """Alias for `mark_to_market` used by background monitoring loops."""
        return self.mark_to_market(symbol, current_price)

    def evaluate_and_close_triggered_positions(
        self,
        symbol: str,
        current_price: float | Decimal,
        *,
        exit_slippage_points: float = 0.0,
        apply_costs: bool = False,
    ) -> list[ClosedPaperTrade]:
        """Automatically close any open positions for `symbol` whose `stop_loss` or `target_price` was hit by `current_price`.

        Stops fill with `exit_slippage_points` against us (a stop is a market order); targets fill at the
        price seen (a limit order), so they get no slippage.
        """
        price_dec = Decimal(str(current_price)).quantize(Decimal("0.01"))
        open_positions = self.list_open_positions(symbol=symbol)
        closed_trades: list[ClosedPaperTrade] = []

        for pos in open_positions:
            exit_reason: str | None = None
            if pos.side == "LONG":
                if price_dec <= pos.stop_loss:
                    exit_reason = "STOP_LOSS"
                elif price_dec >= pos.target_price:
                    exit_reason = "TARGET_HIT"
            else:  # SHORT
                if price_dec >= pos.stop_loss:
                    exit_reason = "STOP_LOSS"
                elif price_dec <= pos.target_price:
                    exit_reason = "TARGET_HIT"

            if exit_reason is not None:
                closed = self.close_paper_position(
                    pos.trade_id,
                    price_dec,
                    exit_reason=exit_reason,
                    exit_slippage_points=exit_slippage_points if exit_reason == "STOP_LOSS" else 0.0,
                    apply_costs=apply_costs,
                )
                closed_trades.append(closed)

        return closed_trades

    def acquire_alert_dedup_lock(
        self,
        symbol: str,
        bar_timestamp: str,
        direction: str,
        *,
        ttl_seconds: int = 3600,
    ) -> bool:
        """Acquire a cross-instance Redis lock so multi-instance Cloud Run deployments never duplicate Telegram alerts."""
        base_symbol = normalize_base_symbol(symbol)
        lock_key = f"{KEY_PREFIX}:council:alert_lock:{base_symbol}:{bar_timestamp}:{direction}"
        try:
            acquired = self.client.set(
                lock_key,
                datetime.now(timezone.utc).isoformat(),
                nx=True,
                ex=ttl_seconds,
            )
            return bool(acquired)
        except Exception:
            return True

    def close_paper_position(
        self,
        trade_id: str | PaperPosition,
        exit_price: float | Decimal,
        *,
        exit_reason: str = "TARGET_OR_STOP",
        exit_slippage_points: float = 0.0,
        apply_costs: bool = False,
        lots: int | None = None,
        position_updates: dict[str, Any] | None = None,
    ) -> ClosedPaperTrade:
        """Close an active paper position, update the ₹20,000 capital ledger, and return the closed trade.

        `exit_slippage_points` fills the exit that many points worse than `exit_price`; `apply_costs`
        deducts brokerage/taxes/exchange charges (core.costs) from the realized P&L. Both default off.
        `lots` below the open lots closes only that many (a staged target): the closed part is recorded as its own
        closed trade and the rest stays open with `position_updates` applied.
        """
        resolved_id = trade_id.trade_id if isinstance(trade_id, PaperPosition) else str(trade_id)
        raw_pos = self.client.hget(self._positions_hash_key(), resolved_id)
        if not raw_pos:
            raise KeyError(f"Open paper position '{resolved_id}' not found in Memorystore.")

        pos = PaperPosition.from_dict(json.loads(raw_pos))
        from dataclasses import replace as _replace

        remaining: PaperPosition | None = None
        if lots is not None and 0 < lots < pos.lots:
            remaining = _replace(pos, lots=pos.lots - lots, initial_lots=pos.initial_lots or pos.lots,
                                 **(position_updates or {}))
            pos = _replace(pos, lots=lots)
        raw_exit = Decimal(str(exit_price))
        slip = Decimal(str(exit_slippage_points))
        raw_exit = raw_exit - slip if pos.side == "LONG" else raw_exit + slip
        exit_dec = raw_exit.quantize(Decimal("0.01"))

        signed_points = self._compute_signed_points(pos.side, pos.entry_price, exit_dec)
        gross_pnl_inr = (signed_points * pos.point_multiplier * Decimal(pos.lots)).quantize(Decimal("0.01"))
        costs_inr = Decimal("0.00")
        if apply_costs:
            from core.costs import round_trip_cost_inr

            costs_inr = Decimal(str(round_trip_cost_inr(
                side=pos.side, entry=float(pos.entry_price), exit=float(exit_dec),
                multiplier=float(pos.point_multiplier), lots=pos.lots,
            ))).quantize(Decimal("0.01"))
        realized_pnl_inr = (gross_pnl_inr - costs_inr).quantize(Decimal("0.01"))

        risk_points = abs(pos.entry_price - (pos.initial_stop or pos.stop_loss))
        risk_inr = risk_points * pos.point_multiplier * Decimal(pos.lots)
        realized_r = float(realized_pnl_inr / risk_inr) if risk_inr > 0 else 0.0

        cap_key = self._capital_key()
        cap_state = self.client.hgetall(cap_key)
        if not cap_state:
            self.initialize_paper_ledger(force_reset=False)
            cap_state = self.client.hgetall(cap_key)

        capital_before = Decimal(str(cap_state.get("realized_capital_inr", self.initial_capital_inr)))
        capital_after = (capital_before + realized_pnl_inr).quantize(Decimal("0.01"))
        cumulative_realized_pnl = (
            Decimal(str(cap_state.get("realized_pnl_inr", "0.00"))) + realized_pnl_inr
        ).quantize(Decimal("0.01"))

        total_trades = int(cap_state.get("total_trades", 0)) + 1
        winning_trades = int(cap_state.get("winning_trades", 0)) + (1 if realized_pnl_inr > 0 else 0)
        losing_trades = int(cap_state.get("losing_trades", 0)) + (1 if realized_pnl_inr <= 0 else 0)

        closed_at = datetime.now(timezone.utc).isoformat()
        closed_trade = ClosedPaperTrade(
            trade_id=pos.trade_id,
            symbol=pos.symbol,
            side=pos.side,
            lots=pos.lots,
            point_multiplier=pos.point_multiplier,
            entry_price=pos.entry_price,
            exit_price=exit_dec,
            stop_loss=pos.stop_loss,
            target_price=pos.target_price,
            realized_points=signed_points,
            realized_pnl_inr=realized_pnl_inr,
            realized_r_multiple=round(realized_r, 4),
            capital_before_inr=capital_before,
            capital_after_inr=capital_after,
            exit_reason=exit_reason,
            opened_at=pos.opened_at,
            closed_at=closed_at,
            expectancy_r=pos.expectancy_r,
            gross_pnl_inr=gross_pnl_inr,
            costs_inr=costs_inr,
            setup=str(pos.strategy_tag or ""),
        )

        if remaining is not None:
            px = Decimal(str(remaining.current_price))
            remaining = _replace(remaining, unrealized_pnl_inr=(
                self._compute_signed_points(remaining.side, remaining.entry_price, px)
                * remaining.point_multiplier * Decimal(remaining.lots)).quantize(Decimal("0.01")))
            self.client.hset(self._positions_hash_key(), resolved_id,
                             json.dumps(remaining.to_dict(), separators=(",", ":")))
        else:
            self.client.hdel(self._positions_hash_key(), resolved_id)
        remaining_unrealized = sum(
            (p.unrealized_pnl_inr for p in self.list_open_positions()), Decimal("0.00")
        )

        pipe = self.client.pipeline(transaction=True)
        pipe.hset(
            cap_key,
            mapping={
                "realized_capital_inr": str(capital_after),
                "realized_pnl_inr": str(cumulative_realized_pnl),
                "unrealized_pnl_inr": str(remaining_unrealized.quantize(Decimal("0.01"))),
                "total_trades": str(total_trades),
                "winning_trades": str(winning_trades),
                "losing_trades": str(losing_trades),
                "updated_at": closed_at,
            },
        )
        pipe.rpush(
            self._closed_trades_list_key(),
            json.dumps(closed_trade.to_dict(), separators=(",", ":")),
        )
        pipe.execute()

        log_structured_event(
            "LEDGER_PNL_ADJUSTMENT",
            component="redis_ledger",
            trade_id=pos.trade_id,
            symbol=pos.symbol,
            side=pos.side,
            lots=pos.lots,
            entry_price=float(pos.entry_price),
            exit_price=float(exit_dec),
            realized_pnl_inr=float(realized_pnl_inr),
            realized_r_multiple=round(realized_r, 4),
            cumulative_realized_pnl_inr=float(cumulative_realized_pnl),
            current_equity_inr=float(capital_after + remaining_unrealized),
            exit_reason=exit_reason,
        )

        return closed_trade

    def list_closed_trades(self, limit: int = 500) -> list[dict[str, Any]]:
        """Return historical closed trades recorded in the dynamic compounding ledger."""
        if limit <= 0:
            return []
        raw_items = self.client.lrange(self._closed_trades_list_key(), -limit, -1)
        out: list[dict[str, Any]] = []
        for raw in raw_items:
            try:
                out.append(json.loads(raw))
            except Exception:
                continue
        return out

    def get_live_analytics(self) -> dict[str, Any]:
        """Aggregate historical trade performance, win rates, profit factor, expectancy, and drawdown from the dynamic ledger."""
        summary = self.get_portfolio_summary()
        closed_trades = self.list_closed_trades(limit=1000)
        open_positions = [pos.to_dict() for pos in self.list_open_positions()]

        total_closed = len(closed_trades)
        wins = [t for t in closed_trades if float(t.get("realized_pnl_inr", 0.0)) > 0.0]
        losses = [t for t in closed_trades if float(t.get("realized_pnl_inr", 0.0)) <= 0.0]

        win_count = len(wins)
        loss_count = len(losses)
        win_rate = round(win_count / total_closed, 4) if total_closed > 0 else 0.0
        win_rate_pct = round(win_rate * 100.0, 2)

        gross_profit_inr = round(sum(float(t.get("realized_pnl_inr", 0.0)) for t in wins), 2)
        gross_loss_inr = round(abs(sum(float(t.get("realized_pnl_inr", 0.0)) for t in losses)), 2)

        if gross_loss_inr > 0.0:
            profit_factor = round(gross_profit_inr / gross_loss_inr, 4)
        elif gross_profit_inr > 0.0:
            profit_factor = 999.0
        else:
            profit_factor = 0.0

        avg_win_inr = round(gross_profit_inr / win_count, 2) if win_count > 0 else 0.0
        avg_loss_inr = round(gross_loss_inr / loss_count, 2) if loss_count > 0 else 0.0
        avg_r_multiple = (
            round(
                sum(float(t.get("realized_r_multiple", 0.0)) for t in closed_trades) / total_closed,
                4,
            )
            if total_closed > 0
            else 0.0
        )

        # Compute equity curve & maximum drawdown across closed trades + current MTM
        baseline_inr = float(summary.get("initial_baseline_inr", 20000.0))
        running_equity = baseline_inr
        peak_equity = baseline_inr
        max_drawdown_inr = 0.0
        max_drawdown_pct = 0.0

        for trade in closed_trades:
            running_equity = round(running_equity + float(trade.get("realized_pnl_inr", 0.0)), 2)
            if running_equity > peak_equity:
                peak_equity = running_equity
            dd_inr = round(peak_equity - running_equity, 2)
            dd_pct = round((dd_inr / peak_equity) * 100.0, 4) if peak_equity > 0 else 0.0
            if dd_inr > max_drawdown_inr:
                max_drawdown_inr = dd_inr
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct

        current_equity_inr = float(summary.get("current_equity_inr", running_equity))
        if current_equity_inr > peak_equity:
            peak_equity = current_equity_inr
        live_dd_inr = round(max(peak_equity - current_equity_inr, 0.0), 2)
        live_dd_pct = round((live_dd_inr / peak_equity) * 100.0, 4) if peak_equity > 0 else 0.0
        max_drawdown_inr = max(max_drawdown_inr, live_dd_inr)
        max_drawdown_pct = max(max_drawdown_pct, live_dd_pct)

        return {
            "initial_baseline_inr": baseline_inr,
            "current_equity_inr": current_equity_inr,
            "current_equity": current_equity_inr,
            "compounded_growth_inr": summary.get("compounded_growth_inr", 0.0),
            "compounded_growth_pct": summary.get("compounded_growth_pct", 0.0),
            "realized_pnl_inr": summary.get("realized_pnl_inr", 0.0),
            "unrealized_mtm_pnl_inr": summary.get("unrealized_mtm_pnl_inr", 0.0),
            "net_pnl_inr": round(
                float(summary.get("realized_pnl_inr", 0.0))
                + float(summary.get("unrealized_mtm_pnl_inr", 0.0)),
                2,
            ),
            "max_allowable_risk_pct": summary.get("max_allowable_risk_pct", 2.0),
            "max_allowable_risk_inr": summary.get("max_allowable_risk_inr", round(current_equity_inr * 0.02, 2)),
            "total_closed_trades": total_closed,
            "winning_trades": win_count,
            "losing_trades": loss_count,
            "win_rate": win_rate,
            "win_rate_pct": win_rate_pct,
            "gross_profit_inr": gross_profit_inr,
            "gross_loss_inr": gross_loss_inr,
            "profit_factor": profit_factor,
            "average_win_inr": avg_win_inr,
            "average_loss_inr": avg_loss_inr,
            "average_r_multiple": avg_r_multiple,
            "realized_expectancy_r": avg_r_multiple,
            "peak_equity_inr": round(peak_equity, 2),
            "max_drawdown_inr": round(max_drawdown_inr, 2),
            "max_drawdown_pct": round(max_drawdown_pct, 4),
            "open_positions_count": len(open_positions),
            "open_positions": open_positions,
            "closed_trades": closed_trades,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

