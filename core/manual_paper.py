"""Manual paper trading from the dashboard (owner, 25 Nov 2026): buy / sell / exit by hand, and exit a running auto trade.

PAPER ONLY: nothing here talks to the broker's order API. Every fill uses a Kite price read at the click (PriceStream, which
raises on a stale price); with the market closed, Kite logged out or no fresh price the request is refused. Manual trades
live in their own ledger (mcx:paper:man:*), survive a restart, and have no automatic stop, target or end-of-day exit.
Callers hold LiveEngineRunner.trade_lock, so a click and an engine cycle never close the same trade twice.
"""

from __future__ import annotations

from datetime import datetime
import logging
import os
import threading
from typing import Any, Final

from core import paper_trader, risk_limits
from core.freshness import IST_TZ, parse_timestamp

logger = logging.getLogger("mcxagent.manual_paper")

SYNC_EVERY_S: Final[float] = 10.0
BOOK: Final[str] = "MAN"
MAX_LOTS: Final[int] = 10
DISPLAY_MAX_AGE_S: Final[float] = 15.0
STOP_PLACEHOLDER_POINTS: Final[float] = 1.0   # the ledger needs a stop value; the manual book never acts on it


class ManualPaper:
    def __init__(self, owner: Any) -> None:
        self.o = owner
        self.book = owner.redis_client.book_client(
            "man", initial_capital_inr=float(os.getenv("MANUAL_PAPER_CAPITAL_INR", "40000")), capital_env="MANUAL_PAPER_CAPITAL_INR")
        self.book.initialize_paper_ledger(force_reset=False)
        self._sync_lock = threading.Lock()
        self.last_sync = 0.0

    # ------------------------------------------------------------------ live price
    def symbol(self) -> str:
        return self.o.symbols[0]

    def live_price(self, sym: str) -> tuple[float, str, str]:
        """(price, source, contract) read now; raises RuntimeError when it is not a fresh live Kite price."""
        from engine_runner import is_mcx_market_open

        now = self.o._clock()
        if not is_mcx_market_open(now):
            raise RuntimeError("Market is closed: no live price, order refused.")
        if not self.o.data_feed.session.is_active:
            raise RuntimeError("Kite is not logged in: no live price, order refused.")
        try:
            pair = self.o._pair(sym, now.astimezone(IST_TZ).date())
            tsym = pair.m1.tradingsymbol
            prices, source = self.o.stream.prices([(tsym, pair.m1.instrument_token)])
            ltp = float(prices[tsym])
        except Exception as exc:  # noqa: BLE001 - fail closed on any price problem
            raise RuntimeError(f"No fresh live price, order refused: {exc}") from exc
        if ltp <= 0:
            raise RuntimeError("No fresh live price, order refused.")
        return ltp, source, tsym

    def _display_price(self, sym: str) -> dict[str, Any]:
        """Price for the panel, from the engine's own live feed (no extra Kite calls). Orders never use this one."""
        from engine_runner import is_mcx_market_open

        now = self.o._clock()
        if not is_mcx_market_open(now):
            return {"ok": False, "price": None, "reason": "market closed"}
        if not self.o.data_feed.session.is_active:
            return {"ok": False, "price": None, "reason": "Kite is not logged in"}
        rep = (self.o.state.last_reports or {}).get(sym, {})
        ts = parse_timestamp(rep.get("timestamp"))
        tsym = rep.get("m1") or sym
        pair = self.o._pairs.get(sym)
        if pair:
            m1 = pair[1].m1
            with self.o.stream._lock:
                hit = self.o.stream._cache.get(m1.instrument_token)
            if hit and (now - hit[1]).total_seconds() <= DISPLAY_MAX_AGE_S:
                return {"ok": True, "price": float(hit[0]), "source": "KITE_WEBSOCKET", "contract": m1.tradingsymbol}
        if rep.get("status") == "OK" and ts and (now - ts).total_seconds() <= DISPLAY_MAX_AGE_S and rep.get("ltp"):
            return {"ok": True, "price": float(rep["ltp"]), "source": rep.get("price_source"), "contract": tsym}
        return {"ok": False, "price": None, "reason": f"no live price ({rep.get('status_reason') or 'waiting for the feed'})"}

    def tick(self) -> dict[str, Any]:
        """Chart tick (display only): the live price and the 15m candle in progress. In memory, no Kite calls."""
        sym = self.symbol()
        live = self._display_price(sym)
        bar = None
        if live["ok"]:
            px, start = live["price"], int(self.o._clock().timestamp()) // 900 * 900
            polled = getattr(self.o, "_forming", {}).get(sym)     # the engine's 5 s samples
            pair = self.o._pairs.get(sym)
            ticked = self.o.stream.tick_bar(pair[1].m1.instrument_token) if pair else None
            # Kite's own candle (plus newer ticks) when we have it; else ticks and the engine's samples
            src = (ticked,) if ticked and ticked["t"] == start and ticked.get("kite") else (polled, ticked)
            parts = [b for b in src if b and b["t"] == start]
            bar = {"t": start, "o": parts[0]["o"] if parts else px, "h": max([b["h"] for b in parts] + [px]),
                   "l": min([b["l"] for b in parts] + [px]), "c": px,
                   "checked": bool(parts and parts[0].get("kite"))}
        return {**live, "symbol": sym, "bar": bar, "now": int(self.o._clock().timestamp()), "websocket": getattr(self.o.stream, "ws_state", "")}

    def sync_candle(self, sym: str, token: int) -> None:
        """Read Kite's own in-progress 15m candle and correct the chart's live candle with it. Display only; never raises."""
        if not self._sync_lock.acquire(blocking=False):
            return
        try:
            now = self.o._clock().astimezone(IST_TZ)
            start = int(now.timestamp()) // 900 * 900
            kite = self.o.data_feed.kite
            rows = kite.historical_data(instrument_token=token, from_date=datetime.fromtimestamp(start, IST_TZ),
                                        to_date=now, interval="15minute") if kite is not None else []
            for r in rows or []:
                ts = parse_timestamp(r.get("date"))
                if ts and int(ts.timestamp()) == start and all(float(r[k]) > 0 for k in ("open", "high", "low", "close")):
                    self.o.stream.set_kite_bar(token, {"t": start, "o": float(r["open"]), "h": float(r["high"]),
                                                       "l": float(r["low"]), "c": float(r["close"])}, now)
        except Exception as exc:  # noqa: BLE001 - the chart keeps its ticks
            logger.debug("live candle sync failed: %s", exc)
        finally:
            self._sync_lock.release()

    # ------------------------------------------------------------------ ledgers
    def ledgers(self) -> dict[str, Any]:
        out: dict[str, Any] = {BOOK: self.book, "MAIN": self.o.redis_client}
        rules = getattr(self.o, "rules", None)
        out.update({b.upper(): rc for b, rc in (getattr(rules, "books", None) or {}).items()})
        ctb = getattr(self.o, "ctb", None)
        if ctb is not None and getattr(ctb, "book", None) is not None:
            out["CTB"] = ctb.book
        return out

    @staticmethod
    def _name(ledger: str, p: Any) -> str:
        if ledger != "MAIN":
            return ledger
        return str(p.strategy_tag or "").split("|")[0].upper() or "MAIN"

    def open_trades(self) -> list[dict[str, Any]]:
        out = []
        for led, rc in self.ledgers().items():
            for p in rc.list_open_positions():
                out.append({"ledger": led, "book": self._name(led, p), "trade_id": p.trade_id, "symbol": p.symbol,
                            "side": p.side, "lots": p.lots, "entry": float(p.entry_price),
                            "stop": None if led == BOOK else float(p.stop_loss), "price": float(p.current_price),
                            "pnl_inr": float(p.unrealized_pnl_inr), "opened_at": str(p.opened_at), "manual": led == BOOK})
        return sorted(out, key=lambda t: t["opened_at"])

    def mark(self, sym: str, ltp: float) -> None:
        self.book.mark_to_market(sym, ltp)

    # ------------------------------------------------------------------ actions
    def order(self, side: str, lots: int = 1) -> dict[str, Any]:
        s = {"BUY": "LONG", "SELL": "SHORT"}.get(str(side).strip().upper())
        if s is None:
            raise ValueError("side must be BUY or SELL")
        lots = int(lots)
        if not 1 <= lots <= MAX_LOTS:
            raise ValueError(f"lots must be 1 to {MAX_LOTS}")
        if risk_limits.kill_switch_on():
            raise RuntimeError("TRADING_KILL_SWITCH is on: new trades refused.")
        if self.book.list_open_positions():
            raise RuntimeError("A manual trade is already open: exit it first.")
        sym = self.symbol()
        ltp, source, tsym = self.live_price(sym)
        pos = paper_trader.open_position(
            redis_client=self.book, journal=self.o.journal, symbol=sym, side=s, ltp=ltp, stop_points=STOP_PLACEHOLDER_POINTS,
            lots=lots, atr=0.0, bar_ts=self.o._clock().isoformat(), reason="manual trade from the dashboard",
            context={"contract": tsym, "price_source": source, "no_stop": True}, strategy_tag=f"man|{s}")
        return {"action": "OPENED", "side": side.upper(), "lots": lots, "contract": tsym, "live_price": ltp,
                "entry": float(pos.entry_price), "price_source": source, "trade_id": pos.trade_id}

    def exit(self, ledger: str, trade_id: str) -> dict[str, Any]:
        led = str(ledger).strip().upper()
        rc = self.ledgers().get(led)
        if rc is None:
            raise ValueError(f"unknown book {led!r}")
        p = next((q for q in rc.list_open_positions() if q.trade_id == trade_id), None)
        if p is None:
            raise RuntimeError("This trade is already closed.")
        ltp, source, tsym = self.live_price(p.symbol)
        name = self._name(led, p)
        c = paper_trader.close_position(redis_client=rc, journal=self.o.journal, pos=p, ltp=ltp, exit_reason="MANUAL_EXIT",
                                        detail=f"{name} trade closed by hand from the dashboard at {ltp:.1f}")
        if led == "CTB":   # same bookkeeping as the engine's own exit: no new entry on this bar
            from ctb.live import _bar_end

            self.o.ctb._last_exit_bar[p.symbol] = _bar_end(self.o._clock(), self.o.ctb.cfg.timeframe_min)
        lo = getattr(self.o, "live_orders", None)
        if led != BOOK and lo is not None and not lo.live_env_enabled:   # paper mirror only, never a real order
            try:
                lo.try_auto_close(name, reason="MANUAL_EXIT", ltp_hint=ltp)
            except Exception:  # noqa: BLE001 - the ledger is already closed; the mirror is display only
                pass
        return {"action": "CLOSED", "book": name, "side": p.side, "lots": p.lots, "contract": tsym, "live_price": ltp,
                "exit": float(c.exit_price), "pts": float(c.realized_points), "pnl_inr": float(c.realized_pnl_inr),
                "price_source": source}

    # ------------------------------------------------------------------ dashboard
    def status(self) -> dict[str, Any]:
        sym = self.symbol()
        live = self._display_price(sym)
        today = self.o._clock().astimezone(IST_TZ).date()
        tdy = []
        for t in self.book.list_closed_trades(limit=200):
            ts = parse_timestamp(t.get("closed_at"))
            if ts and ts.astimezone(IST_TZ).date() == today:
                tdy.append({k: t.get(k) for k in ("side", "lots", "entry_price", "exit_price", "realized_points",
                                                  "realized_pnl_inr", "opened_at", "closed_at")})
        return {"paper": True, "symbol": sym, "live": live, "open": self.open_trades(), "manual_today": tdy,
                "manual_today_inr": round(sum(float(t["realized_pnl_inr"] or 0) for t in tdy), 2), "max_lots": MAX_LOTS}
