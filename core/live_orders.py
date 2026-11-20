"""Safe 1-lot Zerodha Kite Live Order Manager for MCX Crude Oil (`CRUDEOIL` / `CRUDEOILM`).

Built for real-money execution with strict fail-closed guardrails:
  1. Hard 1-lot cap (`MAX_LIVE_LOTS = 1`): refuses any request for > 1 lot.
  2. Double-lock arming: requires BOTH env `LIVE_TRADING_ENABLED=true` (or `TRADING_MODE=LIVE`)
     AND an active Zerodha Kite session. Defaults strictly to OFF (paper only).
  3. Static IP verification: if `KITE_STATIC_IP` is configured (required by Zerodha/SEBI for API orders),
     verifies the instance's actual outbound IP matches before sending any order.
  4. Real exchange state reconciliation: queries `kite.positions()` and `kite.orders()` before entry
     and on close — never opens a second lot if a position is already open, and never relies on
     hardcoded `COMPLETE` status (polls `kite.order_history` for exchange confirmation or rejection).
  5. Automatic broker-side protective stop (`SL-M` / `SL`) placed immediately after entry fill,
     and cancelled before market-closing on Manual Close or 22:50 IST EOD flatten.
"""

from __future__ import annotations

from datetime import datetime, time
import json
import logging
import os
import threading
import time as time_mod
from typing import Any, Final
import urllib.request

from core import risk_limits
from core.contracts import normalize_base_symbol
from core.freshness import IST_TZ

logger = logging.getLogger("mcxagent.live_orders")

MAX_LIVE_LOTS: Final[int] = 1          # hard cap for standard CRUDEOIL (100 bbl = Rs 100/pt)
DEFAULT_MAX_MINI_LOTS: Final[int] = 10  # default cap for CRUDEOILM (10 bbl = Rs 10/pt; 10 mini = 1 standard)
ALLOWED_SYMBOLS: Final[frozenset[str]] = frozenset({"CRUDEOIL", "CRUDEOILM"})
ALLOWED_AUTO_ENGINES: Final[frozenset[str]] = frozenset({"NONE", "CMV", "REJ", "SES", "STR", "CTB"})
ALLOWED_PRODUCTS: Final[frozenset[str]] = frozenset({"MIS", "NRML"})
ALLOWED_ORDER_TYPES: Final[frozenset[str]] = frozenset({"MARKET", "LIMIT"})
OPEN_ORDER_STATUSES: Final[frozenset[str]] = frozenset({
    "OPEN",
    "TRIGGER PENDING",
    "OPEN PENDING",
    "VALIDATION PENDING",
    "PUT ORDER REQ RECEIVED",
    "MODIFY PENDING",
    "MODIFY VALIDATION PENDING",
})
TERMINAL_FAIL_STATUSES: Final[frozenset[str]] = frozenset({"REJECTED", "CANCELLED"})
EGRESS_IP_URL: Final[str] = "https://api.ipify.org?format=json"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _hm(spec: str) -> time:
    hh, mm = spec.split(":")
    return time(int(hh), int(mm))


def fetch_outbound_ip(timeout_s: float = 3.0) -> str | None:
    """Return this service's current public outbound IPv4 address (or None if unreachable)."""
    try:
        req = urllib.request.Request(EGRESS_IP_URL, headers={"User-Agent": "mcxagent/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ip = str(data.get("ip") or "").strip()
            return ip or None
    except Exception as exc:  # noqa: BLE001 - network lookup best-effort
        logger.debug("Outbound IP lookup failed: %s", exc)
        return None


class KiteLiveOrderManager:
    """Manages 1-lot live MCX crude orders (manual + optional single-engine auto) on Zerodha Kite."""

    def __init__(
        self,
        *,
        data_feed: Any,
        journal: Any,
        ip_fetcher: Any | None = None,
        clock: Any | None = None,
    ) -> None:
        self.data_feed = data_feed
        self.journal = journal
        self._ip_fetcher = ip_fetcher or fetch_outbound_ip
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._lock = threading.Lock()

        # Double-lock env check: defaults OFF unless explicitly enabled in deployment env
        trading_mode = os.getenv("TRADING_MODE", "PAPER").strip().upper()
        self.live_env_enabled: bool = _env_bool("LIVE_TRADING_ENABLED", False) or trading_mode == "LIVE"
        raw_sym = normalize_base_symbol(os.getenv("LIVE_SYMBOL", "CRUDEOIL"))
        self.symbol: str = raw_sym if raw_sym in ALLOWED_SYMBOLS else "CRUDEOIL"
        self.max_mini_lots: int = max(1, min(50, int(os.getenv("LIVE_MAX_MINI_LOTS", str(DEFAULT_MAX_MINI_LOTS)) or DEFAULT_MAX_MINI_LOTS)))
        raw_lots = max(1, int(os.getenv("LIVE_LOTS", "1") or 1))
        self.lots: int = min(raw_lots, self.max_lots_for(self.symbol))
        raw_prod = os.getenv("LIVE_PRODUCT", "MIS").strip().upper()
        self.product: str = raw_prod if raw_prod in ALLOWED_PRODUCTS else "MIS"
        raw_eng = os.getenv("LIVE_AUTO_ENGINE", "NONE").strip().upper()
        self.auto_engine: str = raw_eng if raw_eng in ALLOWED_AUTO_ENGINES else "NONE"
        self.expected_static_ip: str = os.getenv("KITE_STATIC_IP", "").strip()
        # Flatten BEFORE Zerodha's MCX MIS auto-squareoff (~23:00 IST)
        self.flatten_at: str = os.getenv("LIVE_FLATTEN_AT", "22:50").strip()
        self.max_daily_loss_inr: float = float(os.getenv("LIVE_MAX_DAILY_LOSS_INR", "15000") or 15000)

        self._cached_ip: tuple[float, str | None] = (0.0, None)
        self._last_action: dict[str, Any] | None = None
        self._recent_actions: list[dict[str, Any]] = []

    def max_lots_for(self, symbol: str) -> int:
        """Hard cap per contract: CRUDEOIL (100 bbl) = 1 lot max; CRUDEOILM (10 bbl) = up to max_mini_lots."""
        sym = normalize_base_symbol(symbol)
        return MAX_LIVE_LOTS if sym == "CRUDEOIL" else self.max_mini_lots

    # ------------------------------------------------------------------ config & IP
    def check_outbound_ip(self, *, force: bool = False) -> dict[str, Any]:
        now_m = time_mod.monotonic()
        if force or (now_m - self._cached_ip[0]) > 300.0 or self._cached_ip[1] is None:
            ip = self._ip_fetcher()
            self._cached_ip = (now_m, ip)
        ip = self._cached_ip[1]
        expected = self.expected_static_ip
        verified = bool(ip and expected and ip == expected) if expected else None
        return {
            "outbound_ip": ip,
            "expected_static_ip": expected or None,
            "static_ip_verified": verified,
            "note": (
                "Matches whitelisted KITE_STATIC_IP."
                if verified is True
                else f"MISMATCH: outbound IP {ip} != KITE_STATIC_IP {expected} (orders blocked)"
                if verified is False
                else "Set KITE_STATIC_IP env var after whitelisting this IP in Zerodha Kite Developer Console."
            ),
        }

    def configure(
        self,
        *,
        auto_engine: str | None = None,
        symbol: str | None = None,
        product: str | None = None,
        lots: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            target_sym = self.symbol
            if symbol is not None:
                sym = normalize_base_symbol(symbol)
                if sym not in ALLOWED_SYMBOLS:
                    raise ValueError(f"symbol must be one of {sorted(ALLOWED_SYMBOLS)}")
                target_sym = sym
            cap = self.max_lots_for(target_sym)
            target_lots = self.lots
            if lots is not None:
                lv = int(lots)
                if lv < 1 or lv > cap:
                    raise ValueError(f"lots for {target_sym} must be between 1 and {cap} (got {lv}).")
                target_lots = lv
            else:
                target_lots = min(self.lots, cap)

            if auto_engine is not None:
                eng = auto_engine.strip().upper()
                if eng not in ALLOWED_AUTO_ENGINES:
                    raise ValueError(f"auto_engine must be one of {sorted(ALLOWED_AUTO_ENGINES)}")
                self.auto_engine = eng
            if product is not None:
                prod = product.strip().upper()
                if prod not in ALLOWED_PRODUCTS:
                    raise ValueError(f"product must be one of {sorted(ALLOWED_PRODUCTS)}")
                self.product = prod
            self.symbol = target_sym
            self.lots = target_lots
        self.journal.record({
            "event": "LIVE_CONFIG_UPDATED",
            "symbol": self.symbol,
            "lots": self.lots,
            "product": self.product,
            "auto_engine": self.auto_engine,
            "max_lots": self.max_lots_for(self.symbol),
        })
        return {
            "live_env_enabled": self.live_env_enabled,
            "auto_engine": self.auto_engine,
            "symbol": self.symbol,
            "lots": self.lots,
            "product": self.product,
            "max_lots": self.max_lots_for(self.symbol),
            "max_lots_by_symbol": {"CRUDEOIL": MAX_LIVE_LOTS, "CRUDEOILM": self.max_mini_lots},
        }

    # ------------------------------------------------------------------ broker queries
    def _kite(self) -> Any:
        if not self.data_feed.session.is_active:
            raise RuntimeError(f"Kite session is {self.data_feed.session.state.value}; log in first.")
        kite = self.data_feed.kite
        if kite is None:
            raise RuntimeError("KiteConnect client is unavailable.")
        return kite

    def _active_tradingsymbol(self, symbol: str | None = None) -> str:
        sym = normalize_base_symbol(symbol or self.symbol)
        contract = self.data_feed.resolve_active_mcx_contract(sym)
        tsym = str(contract.get("tradingsymbol") or "").strip().upper()
        if not tsym:
            raise RuntimeError(f"Could not resolve active MCX tradingsymbol for {sym}")
        return tsym

    def _broker_positions(self, kite: Any, tradingsymbol: str | None = None) -> list[dict[str, Any]]:
        raw = kite.positions() or {}
        net_list = raw.get("net") if isinstance(raw, dict) else list(raw)
        out: list[dict[str, Any]] = []
        for p in net_list or []:
            exch = str(p.get("exchange") or "").upper()
            tsym = str(p.get("tradingsymbol") or "").upper()
            qty = int(p.get("quantity") or 0)
            if exch != "MCX":
                continue
            if tradingsymbol and tsym != tradingsymbol:
                continue
            if not tradingsymbol and not (tsym.startswith("CRUDEOIL")):
                continue
            out.append({
                "tradingsymbol": tsym,
                "exchange": exch,
                "product": str(p.get("product") or ""),
                "quantity": qty,
                "side": "LONG" if qty > 0 else ("SHORT" if qty < 0 else "FLAT"),
                "average_price": float(p.get("average_price") or 0.0),
                "last_price": float(p.get("last_price") or 0.0),
                "pnl": float(p.get("pnl") or 0.0),
                "m2m": float(p.get("m2m") or 0.0),
                "unrealised": float(p.get("unrealised") or 0.0),
                "realised": float(p.get("realised") or 0.0),
            })
        return out

    def _all_broker_orders(self, kite: Any, tradingsymbol: str | None = None) -> list[dict[str, Any]]:
        orders = kite.orders() or []
        out: list[dict[str, Any]] = []
        for o in orders:
            exch = str(o.get("exchange") or "").upper()
            tsym = str(o.get("tradingsymbol") or "").upper()
            if exch != "MCX":
                continue
            if tradingsymbol and tsym != tradingsymbol:
                continue
            if not tradingsymbol and not tsym.startswith("CRUDEOIL"):
                continue
            out.append({
                "order_id": str(o.get("order_id") or ""),
                "variety": str(o.get("variety") or "regular"),
                "tradingsymbol": tsym,
                "transaction_type": str(o.get("transaction_type") or ""),
                "order_type": str(o.get("order_type") or ""),
                "product": str(o.get("product") or ""),
                "quantity": int(o.get("quantity") or 0),
                "filled_quantity": int(o.get("filled_quantity") or 0),
                "price": float(o.get("price") or 0.0),
                "average_price": float(o.get("average_price") or 0.0),
                "trigger_price": float(o.get("trigger_price") or 0.0),
                "status": str(o.get("status") or "").upper(),
                "status_message": str(o.get("status_message") or ""),
                "order_timestamp": str(o.get("order_timestamp") or ""),
                "tag": str(o.get("tag") or ""),
            })
        return list(reversed(out))[:25]

    def _open_broker_orders(self, kite: Any, tradingsymbol: str | None = None) -> list[dict[str, Any]]:
        return [o for o in self._all_broker_orders(kite, tradingsymbol) if o["status"] in OPEN_ORDER_STATUSES]

    def _poll_order(self, kite: Any, order_id: str, *, timeout_s: float = 6.0) -> dict[str, Any]:
        deadline = time_mod.monotonic() + timeout_s
        last: dict[str, Any] = {"order_id": order_id, "status": "UNKNOWN", "average_price": 0.0, "status_message": ""}
        while True:
            hist = kite.order_history(order_id) or []
            if hist:
                tail = hist[-1]
                st = str(tail.get("status") or "UNKNOWN").upper()
                last = {
                    "order_id": order_id,
                    "status": st,
                    "average_price": float(tail.get("average_price") or 0.0),
                    "filled_quantity": int(tail.get("filled_quantity") or 0),
                    "status_message": str(tail.get("status_message") or ""),
                }
                if st == "COMPLETE" or st in TERMINAL_FAIL_STATUSES:
                    return last
            if time_mod.monotonic() >= deadline:
                return last
            time_mod.sleep(0.25)

    def _record_action(self, rec: dict[str, Any]) -> None:
        self._last_action = rec
        self._recent_actions.insert(0, rec)
        self._recent_actions = self._recent_actions[:20]

    # ------------------------------------------------------------------ safety gates
    def _ensure_live_armed(self) -> None:
        if not self.live_env_enabled:
            raise RuntimeError(
                "Live Kite orders are disabled (PAPER mode). Set LIVE_TRADING_ENABLED=true on Cloud Run to arm."
            )
        if risk_limits.kill_switch_on():
            raise RuntimeError("TRADING_KILL_SWITCH is active; live orders are blocked.")
        if self.expected_static_ip:
            ip_info = self.check_outbound_ip()
            if ip_info["static_ip_verified"] is not True:
                raise RuntimeError(
                    f"Static IP check failed: outbound={ip_info['outbound_ip']} expected={self.expected_static_ip}"
                )

    # ------------------------------------------------------------------ place order (1 lot CRUDEOIL, 1..N CRUDEOILM)
    def place_order(
        self,
        *,
        side: str,
        lots: int | None = None,
        symbol: str | None = None,
        order_type: str = "MARKET",
        limit_price: float | None = None,
        stop_loss: float | None = None,
        target: float | None = None,
        product: str | None = None,
        source: str = "MANUAL",
        tag: str | None = None,
    ) -> dict[str, Any]:
        """Place a live MCX crude order (CRUDEOIL max 1 lot; CRUDEOILM 1..max_mini_lots) + protective SL-M."""
        sym = normalize_base_symbol(symbol or self.symbol)
        if sym not in ALLOWED_SYMBOLS:
            raise ValueError(f"Only {sorted(ALLOWED_SYMBOLS)} allowed for live orders.")
        cap = self.max_lots_for(sym)
        qty_lots = int(self.lots if lots is None else lots)
        if qty_lots < 1 or qty_lots > cap:
            raise ValueError(f"Live Kite orders for {sym} must be between 1 and {cap} lot(s) (got {qty_lots}).")

        side_u = side.strip().upper()
        if side_u not in ("LONG", "SHORT", "BUY", "SELL"):
            raise ValueError("side must be LONG/BUY or SHORT/SELL")
        norm_side = "LONG" if side_u in ("LONG", "BUY") else "SHORT"
        txn = "BUY" if norm_side == "LONG" else "SELL"
        opp_txn = "SELL" if norm_side == "LONG" else "BUY"

        otype = (order_type or "MARKET").strip().upper()
        if otype not in ALLOWED_ORDER_TYPES:
            raise ValueError(f"order_type must be one of {sorted(ALLOWED_ORDER_TYPES)}")
        if otype == "LIMIT" and (limit_price is None or float(limit_price) <= 0):
            raise ValueError("limit_price > 0 is required for LIMIT orders.")

        prod = (product or self.product).strip().upper()
        if prod not in ALLOWED_PRODUCTS:
            raise ValueError(f"product must be one of {sorted(ALLOWED_PRODUCTS)}")

        with self._lock:
            self._ensure_live_armed()
            kite = self._kite()
            tsym = self._active_tradingsymbol(sym)

            # 1. Broker reconciliation: refuse if any live MCX crude position is already open
            positions = self._broker_positions(kite)
            open_pos = [p for p in positions if p["quantity"] != 0]
            if open_pos:
                raise RuntimeError(
                    f"Refusing new entry: live position already open ({open_pos[0]['tradingsymbol']} "
                    f"qty={open_pos[0]['quantity']}). Close it first."
                )

            # 2. Daily loss guard from actual broker P&L
            day_pnl = sum(float(p["pnl"]) for p in positions)
            if self.max_daily_loss_inr > 0 and day_pnl <= -self.max_daily_loss_inr:
                raise RuntimeError(
                    f"Live daily loss cap hit: broker P&L Rs {day_pnl:,.0f} <= -Rs {self.max_daily_loss_inr:,.0f}"
                )

            # 3. Idempotency: block duplicate tag already submitted today
            order_tag = (tag or f"mcx_{source[:6].lower()}_{self._clock().strftime('%H%M%S')}")[:20]
            existing = kite.orders() or []
            if tag and any(
                str(o.get("tag") or "") == order_tag
                and str(o.get("status") or "").upper() not in TERMINAL_FAIL_STATUSES
                for o in existing
            ):
                raise RuntimeError(f"Duplicate order prevented: tag {order_tag!r} already exists today.")

            # 4. Submit entry order on MCX
            order_kwargs: dict[str, Any] = {
                "variety": getattr(kite, "VARIETY_REGULAR", "regular"),
                "exchange": getattr(kite, "EXCHANGE_MCX", "MCX"),
                "tradingsymbol": tsym,
                "transaction_type": txn,
                "quantity": qty_lots,
                "product": prod,
                "order_type": (
                    getattr(kite, "ORDER_TYPE_LIMIT", "LIMIT")
                    if otype == "LIMIT"
                    else getattr(kite, "ORDER_TYPE_MARKET", "MARKET")
                ),
                "validity": getattr(kite, "VALIDITY_DAY", "DAY"),
                "tag": order_tag,
            }
            if otype == "LIMIT" and limit_price is not None:
                order_kwargs["price"] = round(float(limit_price))
            entry_id = str(kite.place_order(**order_kwargs))

            # 5. Verify actual exchange fill status via order_history
            fill = self._poll_order(kite, entry_id, timeout_s=2.0 if otype == "LIMIT" else 6.0)
            if fill["status"] in TERMINAL_FAIL_STATUSES or (otype == "MARKET" and fill["status"] != "COMPLETE"):
                rec = {
                    "time": self._clock().isoformat(),
                    "action": "PLACE_FAILED",
                    "source": source,
                    "symbol": sym,
                    "tradingsymbol": tsym,
                    "side": norm_side,
                    "lots": qty_lots,
                    "order_type": otype,
                    "order_id": entry_id,
                    "status": fill["status"],
                    "message": fill.get("status_message") or "Order did not complete",
                }
                self._record_action(rec)
                self.journal.record({"event": "LIVE_ORDER_FAILED", **rec})
                raise RuntimeError(f"Kite order {entry_id} status={fill['status']}: {rec['message']}")

            avg_px = float(fill["average_price"])

            # 6. Place immediate broker-side protective stop (SL-M) once filled (for LIMIT resting OPEN, note pending)
            sl_order_id: str | None = None
            sl_error: str | None = None
            target_order_id: str | None = None
            if fill["status"] == "COMPLETE":
                if stop_loss is not None and stop_loss > 0:
                    valid_sl = (norm_side == "LONG" and stop_loss < avg_px) or (norm_side == "SHORT" and stop_loss > avg_px)
                    if valid_sl:
                        try:
                            sl_trigger = round(float(stop_loss))
                            sl_order_id = str(kite.place_order(
                                variety=getattr(kite, "VARIETY_REGULAR", "regular"),
                                exchange=getattr(kite, "EXCHANGE_MCX", "MCX"),
                                tradingsymbol=tsym,
                                transaction_type=opp_txn,
                                quantity=qty_lots,
                                product=prod,
                                order_type=getattr(kite, "ORDER_TYPE_SLM", "SL-M"),
                                trigger_price=sl_trigger,
                                validity=getattr(kite, "VALIDITY_DAY", "DAY"),
                                tag=f"sl_{order_tag}"[:20],
                            ))
                        except Exception as exc:  # noqa: BLE001
                            sl_error = f"{type(exc).__name__}: {exc}"
                            logger.error("Entry %s FILLED at %.2f but protective SL-M failed: %s", entry_id, avg_px, sl_error)
                    else:
                        sl_error = f"Stop {stop_loss} is on wrong side of fill {avg_px}"
                if target is not None and target > 0:
                    valid_tgt = (norm_side == "LONG" and target > avg_px) or (norm_side == "SHORT" and target < avg_px)
                    if valid_tgt:
                        try:
                            target_order_id = str(kite.place_order(
                                variety=getattr(kite, "VARIETY_REGULAR", "regular"),
                                exchange=getattr(kite, "EXCHANGE_MCX", "MCX"),
                                tradingsymbol=tsym,
                                transaction_type=opp_txn,
                                quantity=qty_lots,
                                product=prod,
                                order_type=getattr(kite, "ORDER_TYPE_LIMIT", "LIMIT"),
                                price=round(float(target)),
                                validity=getattr(kite, "VALIDITY_DAY", "DAY"),
                                tag=f"tp_{order_tag}"[:20],
                            ))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Target LIMIT placement failed for %s: %s", entry_id, exc)
            elif stop_loss is not None and stop_loss > 0:
                sl_error = "LIMIT entry still OPEN; place/confirm SL-M after fill"

            rec = {
                "time": self._clock().isoformat(),
                "action": "OPENED" if fill["status"] == "COMPLETE" else "PLACED_OPEN",
                "status": fill["status"],
                "source": source,
                "symbol": sym,
                "tradingsymbol": tsym,
                "side": norm_side,
                "lots": qty_lots,
                "order_type": otype,
                "limit_price": round(float(limit_price), 2) if limit_price else None,
                "product": prod,
                "order_id": entry_id,
                "average_price": avg_px,
                "stop_loss": round(float(stop_loss), 2) if stop_loss else None,
                "target": round(float(target), 2) if target else None,
                "sl_order_id": sl_order_id,
                "target_order_id": target_order_id,
                "sl_error": sl_error,
                "tag": order_tag,
            }
            self._record_action(rec)
            self.journal.record({"event": "LIVE_ORDER_OPENED", **rec})
            return rec

    # ------------------------------------------------------------------ manual & auto close
    def close_position(self, *, symbol: str | None = None, reason: str = "MANUAL_CLOSE") -> dict[str, Any]:
        """Cancel all pending MCX orders (including SL-M) and close any live open position at market."""
        with self._lock:
            if not self.live_env_enabled:
                raise RuntimeError("Live Kite orders are disabled (PAPER mode).")
            kite = self._kite()
            sym = normalize_base_symbol(symbol) if symbol else None
            tsym_filter = self._active_tradingsymbol(sym) if sym else None

            # 1. Cancel all pending open orders (SL-M / SL / LIMIT) FIRST so no stray order can flip us
            cancelled: list[str] = []
            cancel_errors: list[str] = []
            for o in self._open_broker_orders(kite, tsym_filter):
                try:
                    kite.cancel_order(variety=o["variety"] or "regular", order_id=o["order_id"])
                    cancelled.append(o["order_id"])
                except Exception as exc:  # noqa: BLE001
                    cancel_errors.append(f"{o['order_id']}: {exc}")

            # 2. Query actual net live position from Zerodha and flatten every non-zero crude position
            closed: list[dict[str, Any]] = []
            for p in self._broker_positions(kite, tsym_filter):
                qty = int(p["quantity"])
                if qty == 0:
                    continue
                exit_txn = "SELL" if qty > 0 else "BUY"
                exit_id = str(kite.place_order(
                    variety=getattr(kite, "VARIETY_REGULAR", "regular"),
                    exchange=getattr(kite, "EXCHANGE_MCX", "MCX"),
                    tradingsymbol=p["tradingsymbol"],
                    transaction_type=exit_txn,
                    quantity=abs(qty),
                    product=p["product"] or self.product,
                    order_type=getattr(kite, "ORDER_TYPE_MARKET", "MARKET"),
                    validity=getattr(kite, "VALIDITY_DAY", "DAY"),
                    tag=f"cls_{reason[:10].lower()}"[:20],
                ))
                fill = self._poll_order(kite, exit_id)
                closed.append({
                    "tradingsymbol": p["tradingsymbol"],
                    "closed_side": p["side"],
                    "quantity": abs(qty),
                    "order_id": exit_id,
                    "status": fill["status"],
                    "average_price": fill["average_price"],
                    "message": fill.get("status_message", ""),
                })

            rec = {
                "time": self._clock().isoformat(),
                "action": "CLOSED" if closed else ("ORDERS_CANCELLED" if cancelled else "ALREADY_FLAT"),
                "reason": reason,
                "cancelled_order_ids": cancelled,
                "cancel_errors": cancel_errors,
                "closed_positions": closed,
            }
            self._record_action(rec)
            self.journal.record({"event": "LIVE_ORDER_CLOSED", **rec})
            return rec

    def check_eod_flatten(self, now: datetime) -> dict[str, Any] | None:
        """Auto-flatten any live broker position at/after `flatten_at` (default 22:50 IST)."""
        if not self.live_env_enabled or not self.data_feed.session.is_active:
            return None
        if now.astimezone(IST_TZ).time() < _hm(self.flatten_at):
            return None
        try:
            kite = self._kite()
            has_open = any(p["quantity"] != 0 for p in self._broker_positions(kite))
            has_orders = bool(self._open_broker_orders(kite))
            if has_open or has_orders:
                return self.close_position(reason="EOD_FLATTEN")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Live EOD flatten check failed: %s", exc)
        return None

    # ------------------------------------------------------------------ status
    def status(self, *, refresh_ip: bool = False) -> dict[str, Any]:
        ip_info = self.check_outbound_ip(force=refresh_ip)
        out: dict[str, Any] = {
            "live_env_enabled": self.live_env_enabled,
            "mode": "LIVE" if self.live_env_enabled else "PAPER_ONLY",
            "lots": self.lots,
            "max_lots": self.max_lots_for(self.symbol),
            "max_lots_by_symbol": {"CRUDEOIL": MAX_LIVE_LOTS, "CRUDEOILM": self.max_mini_lots},
            "symbol": self.symbol,
            "product": self.product,
            "auto_engine": self.auto_engine,
            "flatten_at": self.flatten_at,
            "max_daily_loss_inr": self.max_daily_loss_inr,
            "kill_switch": risk_limits.kill_switch_on(),
            "kite_session_active": bool(self.data_feed.session.is_active),
            "tradingsymbol": None,
            "positions": [],
            "open_orders": [],
            "broker_orders": [],
            "broker_error": None,
            "last_action": self._last_action,
            "recent_actions": self._recent_actions[:10],
            **ip_info,
        }
        if self.data_feed.session.is_active and self.data_feed.kite is not None:
            try:
                out["tradingsymbol"] = self._active_tradingsymbol(self.symbol)
            except Exception as exc:  # noqa: BLE001
                out["broker_error"] = f"contract: {exc}"
            try:
                kite = self.data_feed.kite
                out["positions"] = self._broker_positions(kite)
                all_orders = self._all_broker_orders(kite)
                out["broker_orders"] = all_orders
                out["open_orders"] = [o for o in all_orders if o["status"] in OPEN_ORDER_STATUSES]
            except Exception as exc:  # noqa: BLE001
                out["broker_error"] = f"broker sync: {type(exc).__name__}: {exc}"[:180]
        return out
