"""Zerodha Kite Order Manager for MCX Crude Oil (`CRUDEOIL` / `CRUDEOILM`) with 1-to-1 Paper Mirror.

Two explicit execution modes controlled ONLY by deployment environment variables:
  * **PAPER_MIRROR (default: `LIVE_TRADING_ENABLED=false`)**:
    Runs the EXACT same order lifecycle, contract/lot validation (`CRUDEOIL` max 1 lot; `CRUDEOILM`
    1..10 lots), `MARKET` / `LIMIT` orders, `SL-M` protective stops, `LIMIT` targets, mid-trade stop
    tightening (`modify_stop`), manual `CLOSE LIVE ORDER NOW`, 22:50 IST EOD flatten, and Order Status
    table against a simulated paper broker state using live Kite LTP ticks — **zero real broker orders**.
  * **LIVE (`LIVE_TRADING_ENABLED=true` or `TRADING_MODE=LIVE`)**:
    Executes real MCX orders via Zerodha KiteConnect with strict fail-closed guardrails:
      1. Per-contract lot caps (`CRUDEOIL` = 1 lot max; `CRUDEOILM` = 1..`LIVE_MAX_MINI_LOTS`).
      2. Static IP verification against `KITE_STATIC_IP` before submitting any order.
      3. Broker reconciliation via `kite.positions()` & `kite.orders()` (never doubles a position).
      4. Polls `kite.order_history()` for real `COMPLETE` / `REJECTED` status (no phantom fills).
      5. Automatic broker-side `SL-M` protective stop + mid-trade `kite.modify_order()` tightening
         + cancel-SL-before-flatten on Manual Close or 22:50 IST EOD flatten.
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
from core.contracts import get_multiplier, normalize_base_symbol
from core.costs import round_trip_cost_inr
from core.freshness import IST_TZ

logger = logging.getLogger("mcxagent.live_orders")

MAX_LIVE_LOTS: Final[int] = 1          # hard cap for standard CRUDEOIL (100 bbl = Rs 100/pt)
DEFAULT_MAX_MINI_LOTS: Final[int] = 10  # default cap for CRUDEOILM (10 bbl = Rs 10/pt; 10 mini = 1 standard)
ALLOWED_SYMBOLS: Final[frozenset[str]] = frozenset({"CRUDEOIL", "CRUDEOILM"})
AUTO_ALL_ENGINES: Final[tuple[str, ...]] = ("SES", "STR", "REJ", "CTB")
AUTO_ALL_5_ENGINES: Final[tuple[str, ...]] = ("SES", "STR", "REJ", "CTB", "CMV")
ALLOWED_AUTO_ENGINES: Final[frozenset[str]] = frozenset({"NONE", "AUTO_ALL", "AUTO_ALL_5", "CMV", "REJ", "SES", "STR", "CTB"})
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
PAPER_SLIPPAGE_PTS: Final[float] = 1.0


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
    """Manages MCX crude orders in LIVE (Zerodha Kite) or PAPER_MIRROR (1-to-1 simulated broker) mode."""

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

        # Double-lock env check: defaults to PAPER_MIRROR unless explicitly enabled in deployment env
        trading_mode = os.getenv("TRADING_MODE", "PAPER").strip().upper()
        self.live_env_enabled: bool = _env_bool("LIVE_TRADING_ENABLED", False) or trading_mode == "LIVE"
        raw_sym = normalize_base_symbol(os.getenv("LIVE_SYMBOL", "CRUDEOILM"))
        self.symbol: str = raw_sym if raw_sym in ALLOWED_SYMBOLS else "CRUDEOILM"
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
        self._active_owner_engine: str | None = None

        # Paper Mirror broker state (used ONLY when live_env_enabled is False)
        self._sim_seq: int = 0
        self._sim_ltp: dict[str, float] = {}
        self._sim_pos: dict[str, Any] | None = None
        self._sim_orders: list[dict[str, Any]] = []
        self._sim_realized_inr: float = 0.0
        self._sim_day: Any = None

    def max_lots_for(self, symbol: str) -> int:
        """Hard cap per contract: CRUDEOIL (100 bbl) = 1 lot max; CRUDEOILM (10 bbl) = up to max_mini_lots."""
        sym = normalize_base_symbol(symbol)
        return MAX_LIVE_LOTS if sym == "CRUDEOIL" else self.max_mini_lots

    @staticmethod
    def _owner_from_source(source: str) -> str:
        s = (source or "MANUAL").strip().upper()
        if s.startswith("AUTO_"):
            return s[5:] or "MANUAL"
        return s or "MANUAL"

    def accepts_entry(self, engine: str) -> bool:
        """Return True if `engine` is allowed to open a live/paper-mirror trade under `auto_engine`."""
        eng = (engine or "").strip().upper()
        if not eng or self.auto_engine == "NONE":
            return False
        if self.auto_engine == "AUTO_ALL":
            return eng in AUTO_ALL_ENGINES
        if self.auto_engine == "AUTO_ALL_5":
            return eng in AUTO_ALL_5_ENGINES
        return self.auto_engine == eng

    def owns_active_position(self, engine: str) -> bool:
        """Return True iff `engine` owns the active 1-slot trade (so other engines never alter its SL/exit)."""
        eng = (engine or "").strip().upper()
        if not self.accepts_entry(eng):
            return False
        owner = self._active_owner_engine
        if owner is not None:
            return owner == eng
        # Single-engine mode fallback across restarts before owner tag is re-synced
        return self.auto_engine == eng

    def _has_active_position_or_entry(self) -> bool:
        if not self.live_env_enabled:
            with self._lock:
                if self._sim_pos is not None and self._sim_pos.get("quantity", 0) != 0:
                    return True
                return any(
                    o["status"] in OPEN_ORDER_STATUSES and o["order_type"] == "LIMIT" and not str(o.get("tag", "")).startswith("tp_")
                    for o in self._sim_orders
                )
        if not self.data_feed.session.is_active or self.data_feed.kite is None:
            return False
        try:
            kite = self._kite()
            has_open = any(p["quantity"] != 0 for p in self._broker_positions(kite))
            if not has_open:
                self._active_owner_engine = None
            return has_open
        except Exception:  # noqa: BLE001
            return False

    def try_auto_entry(
        self,
        engine: str,
        *,
        side: str,
        stop_loss: float | None = None,
        target: float | None = None,
        tag: str | None = None,
        ltp_hint: float | None = None,
    ) -> dict[str, Any] | None:
        """1-slot auto-entry router: opens if accepted & flat, else logs LIVE_SLOT_BUSY cleanly."""
        eng = (engine or "").strip().upper()
        if not self.accepts_entry(eng):
            return None
        if self._has_active_position_or_entry():
            self.journal.record({
                "event": "LIVE_SLOT_BUSY",
                "mode": "LIVE" if self.live_env_enabled else "PAPER_MIRROR",
                "auto_engine": self.auto_engine,
                "requesting_engine": eng,
                "owner_engine": self._active_owner_engine,
                "side": side,
                "symbol": self.symbol,
                "tag": tag,
            })
            return None
        return self.place_order(
            side=side,
            lots=None,
            stop_loss=stop_loss,
            target=target,
            source=f"AUTO_{eng}",
            tag=tag,
            ltp_hint=ltp_hint,
        )

    def try_auto_modify_stop(self, engine: str, new_stop: float, *, reason: str = "TRAIL") -> dict[str, Any] | None:
        """Tighten SL-M only if `engine` owns the currently active 1-slot trade."""
        if not self.owns_active_position(engine):
            return None
        return self.modify_stop(new_stop, reason=reason)

    def try_auto_close(self, engine: str, *, reason: str, ltp_hint: float | None = None) -> dict[str, Any] | None:
        """Close the active 1-slot trade only if `engine` opened it."""
        if not self.owns_active_position(engine):
            return None
        return self.close_position(reason=reason, ltp_hint=ltp_hint)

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
                else f"MISMATCH: outbound IP {ip} != KITE_STATIC_IP {expected} (live orders blocked)"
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
            "mode": "LIVE" if self.live_env_enabled else "PAPER_MIRROR",
            "symbol": self.symbol,
            "lots": self.lots,
            "product": self.product,
            "auto_engine": self.auto_engine,
            "max_lots": self.max_lots_for(self.symbol),
        })
        return {
            "live_env_enabled": self.live_env_enabled,
            "mode": "LIVE" if self.live_env_enabled else "PAPER_MIRROR",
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
        try:
            contract = self.data_feed.resolve_active_mcx_contract(sym)
            tsym = str(contract.get("tradingsymbol") or "").strip().upper()
            if tsym:
                return tsym
        except Exception:
            if self.live_env_enabled:
                raise
        return f"{sym}-PAPER"

    def _live_ltp_for(self, sym: str) -> float:
        base = normalize_base_symbol(sym)
        if base in self._sim_ltp and self._sim_ltp[base] > 0:
            return self._sim_ltp[base]
        # CRUDEOIL and CRUDEOILM track the same MCX crude price closely for paper fallback
        for k in ("CRUDEOILM", "CRUDEOIL"):
            if k in self._sim_ltp and self._sim_ltp[k] > 0:
                return self._sim_ltp[k]
        try:
            tick = self.data_feed.fetch_live_tick(base)
            px = float(getattr(tick, "ltp", 0.0) or 0.0)
            if px > 0:
                self._sim_ltp[base] = px
                return px
        except Exception:
            pass
        return 0.0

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
            if not tradingsymbol and not tsym.startswith("CRUDEOIL"):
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

    # ------------------------------------------------------------------ paper mirror helpers
    def _next_sim_id(self) -> str:
        self._sim_seq += 1
        return f"PAPER-{self._clock().strftime('%H%M%S')}-{self._sim_seq:03d}"

    def _sim_reset_if_new_day(self, now: datetime) -> None:
        d = now.astimezone(IST_TZ).date()
        if self._sim_day is not None and d != self._sim_day and self._sim_pos is None:
            self._sim_orders = [o for o in self._sim_orders if o["status"] in OPEN_ORDER_STATUSES]
            self._sim_realized_inr = 0.0
        self._sim_day = d

    def _sim_open_orders(self) -> list[dict[str, Any]]:
        return [o for o in self._sim_orders if o["status"] in OPEN_ORDER_STATUSES]

    def _sim_place_brackets(self, pos: dict[str, Any], stop_loss: float | None, target: float | None, order_tag: str) -> tuple[str | None, str | None, str | None]:
        opp_txn = "SELL" if pos["side"] == "LONG" else "BUY"
        avg_px = float(pos["average_price"])
        sl_id = tgt_id = sl_err = None
        if stop_loss is not None and stop_loss > 0:
            valid_sl = (pos["side"] == "LONG" and stop_loss < avg_px) or (pos["side"] == "SHORT" and stop_loss > avg_px)
            if valid_sl:
                sl_id = self._next_sim_id()
                self._sim_orders.insert(0, {
                    "order_id": sl_id, "variety": "regular", "tradingsymbol": pos["tradingsymbol"],
                    "transaction_type": opp_txn, "order_type": "SL-M", "product": pos["product"],
                    "quantity": abs(pos["quantity"]), "filled_quantity": 0, "price": 0.0,
                    "average_price": 0.0, "trigger_price": round(float(stop_loss)),
                    "status": "TRIGGER PENDING", "status_message": "Paper mirror protective SL-M",
                    "order_timestamp": self._clock().isoformat(), "tag": f"sl_{order_tag}"[:20],
                })
            else:
                sl_err = f"Stop {stop_loss} is on wrong side of fill {avg_px}"
        if target is not None and target > 0:
            valid_tgt = (pos["side"] == "LONG" and target > avg_px) or (pos["side"] == "SHORT" and target < avg_px)
            if valid_tgt:
                tgt_id = self._next_sim_id()
                self._sim_orders.insert(0, {
                    "order_id": tgt_id, "variety": "regular", "tradingsymbol": pos["tradingsymbol"],
                    "transaction_type": opp_txn, "order_type": "LIMIT", "product": pos["product"],
                    "quantity": abs(pos["quantity"]), "filled_quantity": 0, "price": round(float(target)),
                    "average_price": 0.0, "trigger_price": 0.0,
                    "status": "OPEN", "status_message": "Paper mirror target LIMIT",
                    "order_timestamp": self._clock().isoformat(), "tag": f"tp_{order_tag}"[:20],
                })
        return sl_id, tgt_id, sl_err

    def _sim_close_locked(self, exit_px: float, reason: str, triggered_order_id: str | None = None) -> dict[str, Any]:
        cancelled: list[str] = []
        for o in self._sim_orders:
            if o["status"] in OPEN_ORDER_STATUSES and o["order_id"] != triggered_order_id:
                o["status"] = "CANCELLED"
                o["status_message"] = f"Cancelled on {reason}"
                cancelled.append(o["order_id"])
        closed: list[dict[str, Any]] = []
        if self._sim_pos is not None and self._sim_pos["quantity"] != 0:
            p = self._sim_pos
            sg = 1.0 if p["side"] == "LONG" else -1.0
            fill = round(float(exit_px) - sg * PAPER_SLIPPAGE_PTS, 2)
            lots = abs(int(p["quantity"]))
            mult = float(get_multiplier(p["symbol"]))
            pts = sg * (fill - float(p["average_price"]))
            net = round(pts * mult * lots - round_trip_cost_inr(side=p["side"], entry=p["average_price"], exit=fill, multiplier=mult, lots=lots), 2)
            self._sim_realized_inr = round(self._sim_realized_inr + net, 2)
            if triggered_order_id:
                exit_id = triggered_order_id
                for o in self._sim_orders:
                    if o["order_id"] == triggered_order_id:
                        o["status"] = "COMPLETE"
                        o["average_price"] = fill
                        o["filled_quantity"] = lots
                        o["status_message"] = f"Paper mirror {reason} (net Rs {net:+.0f})"
            else:
                exit_id = self._next_sim_id()
                self._sim_orders.insert(0, {
                    "order_id": exit_id, "variety": "regular", "tradingsymbol": p["tradingsymbol"],
                    "transaction_type": "SELL" if p["side"] == "LONG" else "BUY", "order_type": "MARKET",
                    "product": p["product"], "quantity": lots, "filled_quantity": lots, "price": 0.0,
                    "average_price": fill, "trigger_price": 0.0, "status": "COMPLETE",
                    "status_message": f"Paper mirror {reason} (net Rs {net:+.0f})",
                    "order_timestamp": self._clock().isoformat(), "tag": f"cls_{reason[:10].lower()}"[:20],
                })
            closed.append({
                "tradingsymbol": p["tradingsymbol"], "closed_side": p["side"], "quantity": lots,
                "order_id": exit_id, "status": "COMPLETE", "average_price": fill,
                "net_inr": net, "owner_engine": p.get("owner_engine"), "message": f"Paper mirror {reason}",
            })
            self._sim_pos = None
        self._active_owner_engine = None
        self._sim_orders = self._sim_orders[:30]
        rec = {
            "time": self._clock().isoformat(),
            "mode": "PAPER_MIRROR",
            "action": "CLOSED" if closed else ("ORDERS_CANCELLED" if cancelled else "ALREADY_FLAT"),
            "reason": reason,
            "cancelled_order_ids": cancelled,
            "cancel_errors": [],
            "closed_positions": closed,
        }
        self._record_action(rec)
        self.journal.record({"event": "LIVE_ORDER_CLOSED", **rec})
        return rec

    def on_tick(self, symbol: str, ltp: float, now: datetime) -> None:
        """Observe every 5s live price: simulate fills/SL-M/targets in PAPER_MIRROR and enforce 22:50 flatten."""
        if ltp <= 0:
            return
        base = normalize_base_symbol(symbol)
        with self._lock:
            self._sim_ltp[base] = float(ltp)
            if not self.live_env_enabled:
                self._sim_reset_if_new_day(now)
                # 1. Fill resting PAPER LIMIT entry orders when LTP reaches limit price
                if self._sim_pos is None:
                    for o in list(self._sim_orders):
                        if o["status"] == "OPEN" and o["order_type"] == "LIMIT" and not o["tag"].startswith("tp_"):
                            side = "LONG" if o["transaction_type"] == "BUY" else "SHORT"
                            lim = float(o["price"])
                            hit = (side == "LONG" and ltp <= lim) or (side == "SHORT" and ltp >= lim)
                            if hit:
                                o["status"] = "COMPLETE"
                                o["average_price"] = lim
                                o["filled_quantity"] = o["quantity"]
                                o["status_message"] = "Paper mirror LIMIT filled"
                                qty_s = o["quantity"] if side == "LONG" else -o["quantity"]
                                owner_eng = o.get("_owner_engine", "MANUAL")
                                self._active_owner_engine = owner_eng
                                self._sim_pos = {
                                    "symbol": o.get("_symbol", self.symbol), "tradingsymbol": o["tradingsymbol"],
                                    "exchange": "MCX", "product": o["product"], "quantity": qty_s,
                                    "side": side, "average_price": lim, "last_price": ltp, "pnl": 0.0,
                                    "owner_engine": owner_eng,
                                }
                                self._sim_place_brackets(self._sim_pos, o.get("_stop_loss"), o.get("_target"), o["tag"])
                                break
                # 2. Update live MTM and trigger simulated SL-M / Target LIMIT
                if self._sim_pos is not None:
                    p = self._sim_pos
                    sg = 1.0 if p["side"] == "LONG" else -1.0
                    mult = float(get_multiplier(p["symbol"]))
                    p["last_price"] = float(ltp)
                    p["pnl"] = round(sg * (ltp - float(p["average_price"])) * mult * abs(int(p["quantity"])), 2)
                    # Check SL-M first (conservative)
                    sl_hit = next(
                        (o for o in self._sim_orders if o["status"] == "TRIGGER PENDING" and o["order_type"] == "SL-M"
                         and ((p["side"] == "LONG" and ltp <= o["trigger_price"]) or (p["side"] == "SHORT" and ltp >= o["trigger_price"]))),
                        None,
                    )
                    if sl_hit is not None:
                        self._sim_close_locked(float(sl_hit["trigger_price"]), "SLM_STOP", triggered_order_id=sl_hit["order_id"])
                        return
                    tp_hit = next(
                        (o for o in self._sim_orders if o["status"] == "OPEN" and o["order_type"] == "LIMIT" and o["tag"].startswith("tp_")
                         and ((p["side"] == "LONG" and ltp >= o["price"]) or (p["side"] == "SHORT" and ltp <= o["price"]))),
                        None,
                    )
                    if tp_hit is not None:
                        self._sim_close_locked(float(tp_hit["price"]), "TARGET_LIMIT", triggered_order_id=tp_hit["order_id"])
                        return
                    if now.astimezone(IST_TZ).time() >= _hm(self.flatten_at):
                        self._sim_close_locked(float(ltp), "EOD_FLATTEN")
                        return
        if self.live_env_enabled:
            self.check_eod_flatten(now)

    # ------------------------------------------------------------------ safety gates
    def _ensure_live_armed(self) -> None:
        if risk_limits.kill_switch_on():
            raise RuntimeError("TRADING_KILL_SWITCH is active; orders are blocked.")
        if self.live_env_enabled and self.expected_static_ip:
            ip_info = self.check_outbound_ip()
            if ip_info["static_ip_verified"] is not True:
                raise RuntimeError(
                    f"Static IP check failed: outbound={ip_info['outbound_ip']} expected={self.expected_static_ip}"
                )

    # ------------------------------------------------------------------ place order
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
        ltp_hint: float | None = None,
    ) -> dict[str, Any]:
        """Place a live Kite MCX order (when LIVE) or 1-to-1 simulated broker order (when PAPER_MIRROR)."""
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
            order_tag = (tag or f"mcx_{source[:6].lower()}_{self._clock().strftime('%H%M%S')}")[:20]

            # -------------------- PAPER MIRROR PATH (zero real broker calls!)
            if not self.live_env_enabled:
                self._sim_reset_if_new_day(self._clock())
                if self._sim_pos is not None and self._sim_pos["quantity"] != 0:
                    raise RuntimeError(
                        f"Refusing new entry: paper mirror position already open ({self._sim_pos['tradingsymbol']} "
                        f"qty={self._sim_pos['quantity']}). Close it first."
                    )
                if tag and any(o["tag"] == order_tag and o["status"] not in TERMINAL_FAIL_STATUSES for o in self._sim_orders):
                    raise RuntimeError(f"Duplicate order prevented: tag {order_tag!r} already exists today.")
                tsym = self._active_tradingsymbol(sym)
                ref_ltp = float(ltp_hint or 0.0) or self._live_ltp_for(sym)
                if otype == "MARKET" and ref_ltp <= 0:
                    raise RuntimeError("No live LTP available yet for paper market fill (use LIMIT or wait for Kite tick).")
                entry_id = self._next_sim_id()
                sg = 1.0 if norm_side == "LONG" else -1.0
                owner_eng = self._owner_from_source(source)
                if otype == "MARKET":
                    avg_px = round(ref_ltp + sg * PAPER_SLIPPAGE_PTS, 2)
                    self._sim_orders.insert(0, {
                        "order_id": entry_id, "variety": "regular", "tradingsymbol": tsym,
                        "transaction_type": txn, "order_type": "MARKET", "product": prod,
                        "quantity": qty_lots, "filled_quantity": qty_lots, "price": 0.0,
                        "average_price": avg_px, "trigger_price": 0.0, "status": "COMPLETE",
                        "status_message": f"Paper mirror {source}",
                        "order_timestamp": self._clock().isoformat(), "tag": order_tag,
                    })
                    self._active_owner_engine = owner_eng
                    self._sim_pos = {
                        "symbol": sym, "tradingsymbol": tsym, "exchange": "MCX", "product": prod,
                        "quantity": qty_lots if norm_side == "LONG" else -qty_lots,
                        "side": norm_side, "average_price": avg_px, "last_price": ref_ltp, "pnl": 0.0,
                        "owner_engine": owner_eng,
                    }
                    sl_id, tgt_id, sl_err = self._sim_place_brackets(self._sim_pos, stop_loss, target, order_tag)
                    st_val, act_val = "COMPLETE", "OPENED"
                else:
                    lim = round(float(limit_price), 2)
                    self._sim_orders.insert(0, {
                        "order_id": entry_id, "variety": "regular", "tradingsymbol": tsym,
                        "transaction_type": txn, "order_type": "LIMIT", "product": prod,
                        "quantity": qty_lots, "filled_quantity": 0, "price": lim,
                        "average_price": 0.0, "trigger_price": 0.0, "status": "OPEN",
                        "status_message": f"Paper mirror LIMIT resting @ {lim}",
                        "order_timestamp": self._clock().isoformat(), "tag": order_tag,
                        "_symbol": sym, "_stop_loss": stop_loss, "_target": target,
                        "_owner_engine": owner_eng,
                    })
                    avg_px, sl_id, tgt_id = 0.0, None, None
                    sl_err = "LIMIT entry OPEN; SL-M arms automatically on fill" if stop_loss else None
                    st_val, act_val = "OPEN", "PLACED_OPEN"

                self._sim_orders = self._sim_orders[:30]
                rec = {
                    "time": self._clock().isoformat(), "mode": "PAPER_MIRROR", "action": act_val, "status": st_val,
                    "source": source, "symbol": sym, "tradingsymbol": tsym, "side": norm_side, "lots": qty_lots,
                    "order_type": otype, "limit_price": round(float(limit_price), 2) if limit_price else None,
                    "product": prod, "order_id": entry_id, "average_price": avg_px,
                    "stop_loss": round(float(stop_loss), 2) if stop_loss else None,
                    "target": round(float(target), 2) if target else None,
                    "sl_order_id": sl_id, "target_order_id": tgt_id, "sl_error": sl_err, "tag": order_tag,
                }
                self._record_action(rec)
                self.journal.record({"event": "LIVE_ORDER_OPENED", **rec})
                return rec

            # -------------------- REAL ZERODHA KITE LIVE PATH
            kite = self._kite()
            tsym = self._active_tradingsymbol(sym)

            positions = self._broker_positions(kite)
            open_pos = [p for p in positions if p["quantity"] != 0]
            if open_pos:
                raise RuntimeError(
                    f"Refusing new entry: live position already open ({open_pos[0]['tradingsymbol']} "
                    f"qty={open_pos[0]['quantity']}). Close it first."
                )

            day_pnl = sum(float(p["pnl"]) for p in positions)
            if self.max_daily_loss_inr > 0 and day_pnl <= -self.max_daily_loss_inr:
                raise RuntimeError(
                    f"Live daily loss cap hit: broker P&L Rs {day_pnl:,.0f} <= -Rs {self.max_daily_loss_inr:,.0f}"
                )

            existing = kite.orders() or []
            if tag and any(
                str(o.get("tag") or "") == order_tag
                and str(o.get("status") or "").upper() not in TERMINAL_FAIL_STATUSES
                for o in existing
            ):
                raise RuntimeError(f"Duplicate order prevented: tag {order_tag!r} already exists today.")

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

            fill = self._poll_order(kite, entry_id, timeout_s=2.0 if otype == "LIMIT" else 6.0)
            if fill["status"] in TERMINAL_FAIL_STATUSES or (otype == "MARKET" and fill["status"] != "COMPLETE"):
                rec = {
                    "time": self._clock().isoformat(), "mode": "LIVE", "action": "PLACE_FAILED",
                    "source": source, "symbol": sym, "tradingsymbol": tsym, "side": norm_side, "lots": qty_lots,
                    "order_type": otype, "order_id": entry_id, "status": fill["status"],
                    "message": fill.get("status_message") or "Order did not complete",
                }
                self._record_action(rec)
                self.journal.record({"event": "LIVE_ORDER_FAILED", **rec})
                raise RuntimeError(f"Kite order {entry_id} status={fill['status']}: {rec['message']}")

            avg_px = float(fill["average_price"])
            sl_order_id: str | None = None
            sl_error: str | None = None
            target_order_id: str | None = None
            if fill["status"] == "COMPLETE":
                if stop_loss is not None and stop_loss > 0:
                    valid_sl = (norm_side == "LONG" and stop_loss < avg_px) or (norm_side == "SHORT" and stop_loss > avg_px)
                    if valid_sl:
                        try:
                            sl_order_id = str(kite.place_order(
                                variety=getattr(kite, "VARIETY_REGULAR", "regular"),
                                exchange=getattr(kite, "EXCHANGE_MCX", "MCX"),
                                tradingsymbol=tsym,
                                transaction_type=opp_txn,
                                quantity=qty_lots,
                                product=prod,
                                order_type=getattr(kite, "ORDER_TYPE_SLM", "SL-M"),
                                trigger_price=round(float(stop_loss)),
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

            self._active_owner_engine = self._owner_from_source(source)
            rec = {
                "time": self._clock().isoformat(), "mode": "LIVE",
                "action": "OPENED" if fill["status"] == "COMPLETE" else "PLACED_OPEN",
                "status": fill["status"], "source": source, "owner_engine": self._active_owner_engine,
                "symbol": sym, "tradingsymbol": tsym,
                "side": norm_side, "lots": qty_lots, "order_type": otype,
                "limit_price": round(float(limit_price), 2) if limit_price else None,
                "product": prod, "order_id": entry_id, "average_price": avg_px,
                "stop_loss": round(float(stop_loss), 2) if stop_loss else None,
                "target": round(float(target), 2) if target else None,
                "sl_order_id": sl_order_id, "target_order_id": target_order_id,
                "sl_error": sl_error, "tag": order_tag,
            }
            self._record_action(rec)
            self.journal.record({"event": "LIVE_ORDER_OPENED", **rec})
            return rec

    # ------------------------------------------------------------------ mid-trade SL tighten (#1)
    def modify_stop(self, new_stop: float, *, reason: str = "TRAIL") -> dict[str, Any] | None:
        """Tighten the active protective SL-M stop (never loosens) in LIVE or PAPER_MIRROR mode."""
        trig = round(float(new_stop))
        if trig <= 0:
            return None
        with self._lock:
            if not self.live_env_enabled:
                if self._sim_pos is None:
                    return None
                side = self._sim_pos["side"]
                sl = next((o for o in self._sim_orders if o["status"] == "TRIGGER PENDING" and o["order_type"] == "SL-M"), None)
                if sl is None:
                    return None
                old = float(sl["trigger_price"])
                tighter = (side == "LONG" and trig > old) or (side == "SHORT" and trig < old)
                if not tighter:
                    return None
                sl["trigger_price"] = trig
                sl["status_message"] = f"Paper SL-M tightened {old:.0f} -> {trig:.0f} ({reason})"
                rec = {"time": self._clock().isoformat(), "mode": "PAPER_MIRROR", "action": "SL_MODIFIED",
                       "order_id": sl["order_id"], "old_stop": old, "new_stop": trig, "reason": reason}
                self._record_action(rec)
                self.journal.record({"event": "LIVE_SL_MODIFIED", **rec})
                return rec

            if not self.data_feed.session.is_active:
                return None
            kite = self._kite()
            positions = [p for p in self._broker_positions(kite) if p["quantity"] != 0]
            if not positions:
                return None
            pos = positions[0]
            sl = next(
                (o for o in self._open_broker_orders(kite, pos["tradingsymbol"]) if o["order_type"] in ("SL-M", "SL")),
                None,
            )
            if sl is None:
                return None
            old = float(sl["trigger_price"])
            tighter = (pos["side"] == "LONG" and trig > old) or (pos["side"] == "SHORT" and trig < old)
            if not tighter:
                return None
            kite.modify_order(variety=sl["variety"] or "regular", order_id=sl["order_id"], trigger_price=trig)
            rec = {"time": self._clock().isoformat(), "mode": "LIVE", "action": "SL_MODIFIED",
                   "order_id": sl["order_id"], "old_stop": old, "new_stop": trig, "reason": reason}
            self._record_action(rec)
            self.journal.record({"event": "LIVE_SL_MODIFIED", **rec})
            return rec

    # ------------------------------------------------------------------ manual & auto close
    def close_position(self, *, symbol: str | None = None, reason: str = "MANUAL_CLOSE", ltp_hint: float | None = None) -> dict[str, Any]:
        """Cancel all pending orders (including SL-M) and close any open position at market."""
        with self._lock:
            if not self.live_env_enabled:
                ref_ltp = float(ltp_hint or 0.0) or (
                    self._live_ltp_for(self._sim_pos["symbol"]) if self._sim_pos else self._live_ltp_for(self.symbol)
                )
                if self._sim_pos is not None and ref_ltp <= 0:
                    ref_ltp = float(self._sim_pos["average_price"])
                return self._sim_close_locked(ref_ltp, reason)

            kite = self._kite()
            sym = normalize_base_symbol(symbol) if symbol else None
            tsym_filter = self._active_tradingsymbol(sym) if sym else None

            cancelled: list[str] = []
            cancel_errors: list[str] = []
            for o in self._open_broker_orders(kite, tsym_filter):
                try:
                    kite.cancel_order(variety=o["variety"] or "regular", order_id=o["order_id"])
                    cancelled.append(o["order_id"])
                except Exception as exc:  # noqa: BLE001
                    cancel_errors.append(f"{o['order_id']}: {exc}")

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

            self._active_owner_engine = None
            rec = {
                "time": self._clock().isoformat(),
                "mode": "LIVE",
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
        """Auto-flatten any open position at/after `flatten_at` (default 22:50 IST)."""
        if now.astimezone(IST_TZ).time() < _hm(self.flatten_at):
            return None
        if not self.live_env_enabled:
            with self._lock:
                if self._sim_pos is not None or self._sim_open_orders():
                    px = self._live_ltp_for(self._sim_pos["symbol"]) if self._sim_pos else 0.0
                    if self._sim_pos and px <= 0:
                        px = float(self._sim_pos["average_price"])
                    return self._sim_close_locked(px, "EOD_FLATTEN")
            return None
        if not self.data_feed.session.is_active:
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
            "mode": "LIVE" if self.live_env_enabled else "PAPER_MIRROR",
            "lots": self.lots,
            "max_lots": self.max_lots_for(self.symbol),
            "max_lots_by_symbol": {"CRUDEOIL": MAX_LIVE_LOTS, "CRUDEOILM": self.max_mini_lots},
            "symbol": self.symbol,
            "product": self.product,
            "auto_engine": self.auto_engine,
            "active_owner_engine": self._active_owner_engine,
            "flatten_at": self.flatten_at,
            "max_daily_loss_inr": self.max_daily_loss_inr,
            "kill_switch": risk_limits.kill_switch_on(),
            "kite_session_active": bool(self.data_feed.session.is_active),
            "tradingsymbol": None,
            "positions": [],
            "open_orders": [],
            "broker_orders": [],
            "paper_realized_inr": self._sim_realized_inr if not self.live_env_enabled else None,
            "broker_error": None,
            "last_action": self._last_action,
            "recent_actions": self._recent_actions[:10],
            **ip_info,
        }
        try:
            out["tradingsymbol"] = self._active_tradingsymbol(self.symbol)
        except Exception as exc:  # noqa: BLE001
            out["broker_error"] = f"contract: {exc}"

        if not self.live_env_enabled:
            with self._lock:
                out["positions"] = [dict(self._sim_pos)] if self._sim_pos is not None else []
                clean_orders = [{k: v for k, v in o.items() if not k.startswith("_")} for o in self._sim_orders]
                out["broker_orders"] = clean_orders
                out["open_orders"] = [o for o in clean_orders if o["status"] in OPEN_ORDER_STATUSES]
            return out

        if self.data_feed.session.is_active and self.data_feed.kite is not None:
            try:
                kite = self.data_feed.kite
                out["positions"] = self._broker_positions(kite)
                if not any(p["quantity"] != 0 for p in out["positions"]):
                    self._active_owner_engine = None
                    out["active_owner_engine"] = None
                all_orders = self._all_broker_orders(kite)
                out["broker_orders"] = all_orders
                out["open_orders"] = [o for o in all_orders if o["status"] in OPEN_ORDER_STATUSES]
            except Exception as exc:  # noqa: BLE001
                out["broker_error"] = f"broker sync: {type(exc).__name__}: {exc}"[:180]
        return out
