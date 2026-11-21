"""Standalone live paper-trading runner for *The Candlestick Trading Bible* (CTB) engine.

Runs in its own isolated Redis paper book (``mcx:paper:ctb:*``, capital ``CTB_CAPITAL_INR`` default 40000)
next to CMV, VER, and RuleBooks. Default OFF (``CTB_ENABLED=false``); when disabled it allocates no
Redis keys and performs zero Kite requests. Errors here never affect CMV (the caller catches them).

Every engine cycle (~5 s) with the live M1 price CMV already fetched:
  * open CTB position -> live MTM, daily-loss limit, 23:15 IST flatten, live stop/target/breakeven via ``ctb.decision.on_price``
  * closed 15m bar -> Kite 15m candles (+ cached closed daily bars) -> ``ctb.decision.on_bar`` -> paper trade -> journal ``CTB_DECISION``
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import logging
from typing import Any, Final

from cmv.bars import Bar, closed, from_rows
from core import paper_trader, risk_limits
from core.freshness import IST_TZ, parse_timestamp
from ctb import decision as dec_mod
from ctb.config import CtbConfig

logger = logging.getLogger("mcxagent.ctb")

BOOK: Final[str] = "ctb"
CAPITAL_ENV: Final[str] = "CTB_CAPITAL_INR"
SETTLE_S: Final[float] = 5.0
GIVE_UP_S: Final[float] = 120.0
CANDLE_DAYS: Final[int] = 10


def _bar_end(now: datetime, minutes: int) -> datetime:
    ist = now.astimezone(IST_TZ)
    anchor = ist.replace(hour=9, minute=0, second=0, microsecond=0)
    k = int((ist - anchor) // timedelta(minutes=minutes))
    return anchor + timedelta(minutes=minutes * k)


class CtbRunner:
    def __init__(self, owner: Any, cfg: CtbConfig | None = None) -> None:
        self.o = owner                     # LiveEngineRunner: journal, redis_client, _candles, _daily_bars, _clock
        self.cfg = cfg or CtbConfig.from_env()
        self.enabled = self.cfg.enabled
        self.book: Any | None = None
        self._last_bar: dict[str, datetime] = {}
        self._bars: dict[str, list[Bar]] = {}
        self._last_exit_bar: dict[str, datetime] = {}
        self.report: dict[str, dict[str, Any]] = {}
        if self.enabled:
            rc = owner.redis_client.book_client(BOOK, initial_capital_inr=self.cfg.capital_inr, capital_env=CAPITAL_ENV)
            rc.initialize_paper_ledger(force_reset=False)
            self.book = rc

    def positions(self, sym: str) -> list[Any]:
        if self.book is None:
            return []
        return self.book.list_open_positions(symbol=sym)

    def _to_open_trade(self, pos: Any) -> dec_mod.OpenTrade:
        entry = float(pos.entry_price)
        stop = float(pos.stop_loss)
        target = float(pos.target_price or 0.0)
        if abs(target - entry) >= paper_trader.NO_TARGET_POINTS * 0.5:
            target = 0.0
        parts = str(getattr(pos, "strategy_tag", "") or "").split("|")
        pattern = parts[1] if len(parts) > 1 else "CTB"
        risk_pts = abs(entry - stop)
        peak = float(getattr(pos, "peak_price", None) or entry)
        be_moved = "BE_MOVED" in str(getattr(pos, "management_log", "") or "")
        return dec_mod.OpenTrade(
            side=pos.side,
            entry=entry,
            stop=stop,
            target=target,
            lots=int(pos.lots),
            atr=float(getattr(pos, "atr_at_entry", None) or 0.0),
            pattern=pattern,
            risk_points=risk_pts,
            peak=peak,
            be_moved=be_moved,
        )

    def _trades_today_by_side(self, sym: str, today: date) -> dict[str, int]:
        counts: dict[str, int] = {"LONG": 0, "SHORT": 0}
        if self.book is None:
            return counts
        for p in self.book.list_open_positions(symbol=sym):
            ts = parse_timestamp(str(p.opened_at))
            if ts and ts.astimezone(IST_TZ).date() == today and p.side in counts:
                counts[p.side] += 1
        for t in self.book.list_closed_trades(limit=100):
            ts = parse_timestamp(t.get("opened_at"))
            if ts and ts.astimezone(IST_TZ).date() == today and t.get("symbol") in (sym, None):
                sd = str(t.get("side") or "")
                if sd in counts:
                    counts[sd] += 1
        return counts

    def _daily_loss(self, sym: str, now: datetime) -> str:
        if self.book is None:
            return ""
        summary = self.book.get_portfolio_summary()
        unreal = sum(float(p.unrealized_pnl_inr) for p in self.book.list_open_positions(symbol=sym))
        return risk_limits.daily_loss_hit(
            closed_trades=self.book.list_closed_trades(limit=200),
            unrealized_inr=unreal,
            baseline_capital_inr=float(summary.get("baseline_capital_inr", self.cfg.capital_inr)),
            now=now,
        )

    def on_cycle(self, sym: str, pair: Any, ltp: float, now: datetime) -> dict[str, Any]:
        if not self.enabled or self.book is None:
            return {}
        rep = self.report.setdefault(sym, {})
        self.book.update_mark_to_market(symbol=sym, current_price=ltp)
        self._manage(sym, ltp, now, rep)

        bar_end = _bar_end(now, self.cfg.timeframe_min)
        ist_end = bar_end.astimezone(IST_TZ)
        due = (
            self._last_bar.get(sym) != bar_end
            and (now - bar_end).total_seconds() >= SETTLE_S
            and (ist_end.hour * 60 + ist_end.minute) > 9 * 60
        )
        if due:
            rows = self.o._candles(sym, pair.m1.instrument_token, f"{self.cfg.timeframe_min}minute", CANDLE_DAYS)
            bars = closed(from_rows(rows, self.cfg.timeframe_min), now)
            if not bars or bars[-1].end < bar_end:
                if (now - bar_end).total_seconds() >= GIVE_UP_S:
                    self._last_bar[sym] = bar_end
                return rep
            self._last_bar[sym] = bar_end
            self._bars[sym] = bars
            self._decide(sym, pair, bars, ltp, now, rep)

        pos = self.positions(sym)
        rep.update({
            "enabled": True,
            "ltp": ltp,
            "position": (
                {
                    "side": pos[0].side,
                    "entry": float(pos[0].entry_price),
                    "lots": int(pos[0].lots),
                    "stop": float(pos[0].stop_loss),
                    "target": float(pos[0].target_price),
                    "tag": pos[0].strategy_tag,
                    "opened_at": pos[0].opened_at,
                }
                if pos
                else None
            ),
        })
        return rep

    def _manage(self, sym: str, ltp: float, now: datetime, rep: dict[str, Any]) -> None:
        pos_list = self.positions(sym)
        if not pos_list or self.book is None:
            return
        loss = self._daily_loss(sym, now)
        flatten_hit = now.astimezone(IST_TZ).time() >= dec_mod._hm(self.cfg.flatten_at)

        for p in pos_list:
            why = loss or (f"{self.cfg.flatten_at} flatten" if flatten_hit else "")
            exit_reason = "DAILY_LOSS_LIMIT" if loss else "END_OF_DAY_FLATTEN" if flatten_hit else "CTB_EXIT"
            if not why:
                ot = self._to_open_trade(p)
                hit, mwhy, new_stop = dec_mod.on_price(ot, ltp, self.cfg)
                if hit:
                    why = mwhy
                    exit_reason = "CTB_TARGET" if "target" in mwhy else "CTB_STOP"
                elif new_stop is not None:
                    tag = "BE_MOVED" if abs(new_stop - ot.entry) < 1e-6 else "TRAIL"
                    paper_trader.move_stop(
                        redis_client=self.book,
                        journal=self.o.journal,
                        pos=p,
                        new_stop=new_stop,
                        ltp=ltp,
                        reason=tag,
                    )
                    lo = getattr(self.o, "live_orders", None)
                    if lo is not None:
                        try:
                            lo.try_auto_modify_stop("CTB", new_stop, reason=f"CTB_{tag}")
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Live/paper mirror SL modify (CTB) failed: %s", exc)
            if why:
                paper_trader.close_position(
                    redis_client=self.book,
                    journal=self.o.journal,
                    pos=p,
                    ltp=ltp,
                    exit_reason=exit_reason,
                    detail=f"CTB book: {why}",
                )
                lo = getattr(self.o, "live_orders", None)
                if lo is not None:
                    try:
                        lo.try_auto_close("CTB", reason=f"AUTO_CTB_{exit_reason}", ltp_hint=ltp)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Live/paper mirror close (CTB) failed: %s", exc)
                self._last_exit_bar[sym] = _bar_end(now, self.cfg.timeframe_min)
                self.o.journal.record({
                    "event": "CTB_DECISION",
                    "symbol": sym,
                    "action": "EXIT",
                    "side": p.side,
                    "reason": why,
                    "ltp": ltp,
                    "engine": "CTB",
                })
                rep["last_decision"] = {
                    "action": "EXIT",
                    "side": p.side,
                    "reason": why,
                    "time": now.astimezone(IST_TZ).strftime("%H:%M:%S"),
                }

    def _decide(self, sym: str, pair: Any, bars: list[Bar], ltp: float, now: datetime, rep: dict[str, Any]) -> None:
        if self.book is None:
            return
        ist = now.astimezone(IST_TZ)
        daily_bars: list[Bar] = []
        try:
            daily_bars = self.o._daily_bars(sym, pair.m1.instrument_token, ist.date())
        except Exception as exc:  # noqa: BLE001 - daily history optional; 1H HTF still works
            logger.debug("CTB daily bars unavailable for %s: %s", sym, exc)

        open_list = self.positions(sym)
        ot = self._to_open_trade(open_list[0]) if open_list else None
        summary = self.book.get_portfolio_summary()
        equity = float(summary.get("equity_inr", self.cfg.capital_inr))
        last_ex = self._last_exit_bar.get(sym)
        bars_since = (
            max(0, int((bars[-1].end - last_ex).total_seconds() // (self.cfg.timeframe_min * 60)))
            if last_ex is not None
            else 999
        )

        dec = dec_mod.on_bar(
            bars,
            daily_bars,
            ot,
            now,
            self.cfg,
            symbol=sym,
            capital=equity,
            trades_today_by_side=self._trades_today_by_side(sym, ist.date()),
            bars_since_last_exit=bars_since,
            daily_loss_reason=self._daily_loss(sym, now),
            kill_switch=risk_limits.kill_switch_on(),
        )

        self.o.journal.record({
            "event": "CTB_DECISION",
            "symbol": sym,
            "bar_start": bars[-1].start.isoformat(),
            "action": dec.action,
            "side": dec.side,
            "pattern": dec.pattern,
            "regime": dec.regime,
            "stage": dec.stage,
            "htf_bias": dec.htf_bias,
            "confluence": list(dec.confluence),
            "entry": dec.entry,
            "stop": dec.stop,
            "target": dec.target,
            "rr": dec.rr,
            "lots": dec.lots,
            "atr": dec.atr,
            "reason": dec.reason,
            "engine": "CTB",
        })
        rep.update({
            "bar": f"{bars[-1].start:%H:%M}",
            "action": dec.action,
            "side": dec.side,
            "pattern": dec.pattern,
            "regime": dec.regime,
            "stage": dec.stage,
            "htf_bias": dec.htf_bias,
            "confluence": list(dec.confluence),
            "reason": dec.reason,
        })

        if dec.action == "EXIT" and open_list:
            for p in open_list:
                paper_trader.close_position(
                    redis_client=self.book,
                    journal=self.o.journal,
                    pos=p,
                    ltp=ltp,
                    exit_reason="CTB_SWEEP_EXIT",
                    detail=f"CTB book: {dec.reason}",
                )
                lo = getattr(self.o, "live_orders", None)
                if lo is not None:
                    try:
                        lo.try_auto_close("CTB", reason="AUTO_CTB_SWEEP_EXIT", ltp_hint=ltp)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Live/paper mirror close (CTB sweep_exit) failed: %s", exc)
            self._last_exit_bar[sym] = _bar_end(now, self.cfg.timeframe_min)
            rep["last_decision"] = {
                "action": "EXIT",
                "side": dec.side,
                "pattern": dec.pattern,
                "reason": dec.reason,
                "time": ist.strftime("%H:%M:%S"),
            }
            return

        if dec.action == "HOLD" and open_list and dec.stop > 0:
            for p in open_list:
                cur_sl = float(p.stop_loss)
                sgn = 1.0 if p.side == "LONG" else -1.0
                if sgn * (dec.stop - cur_sl) > 0:
                    paper_trader.move_stop(
                        redis_client=self.book,
                        journal=self.o.journal,
                        pos=p,
                        new_stop=dec.stop,
                        ltp=ltp,
                        reason=f"SWEEP_TIGHTEN: {dec.reason}",
                    )
                    lo = getattr(self.o, "live_orders", None)
                    if lo is not None:
                        try:
                            lo.try_auto_modify_stop("CTB", dec.stop, reason="CTB_SWEEP_TIGHTEN")
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Live/paper mirror SL modify (CTB sweep_tighten) failed: %s", exc)
            return

        if dec.action == "ENTER" and not open_list:
            pos = paper_trader.open_position(
                redis_client=self.book,
                journal=self.o.journal,
                symbol=sym,
                side=dec.side,
                ltp=ltp,
                stop_points=dec.risk_points,
                lots=dec.lots,
                atr=dec.atr,
                bar_ts=bars[-1].start.isoformat(),
                reason=dec.reason,
                context={
                    "pattern": dec.pattern,
                    "regime": dec.regime,
                    "stage": dec.stage,
                    "htf_bias": dec.htf_bias,
                    "confluence": list(dec.confluence),
                    "rr": dec.rr,
                    "target": dec.target,
                },
                strategy_tag=f"ctb|{dec.pattern}|{dec.side}",
            )
            # Store exact book target price on the position so on_price enforces it on live ticks
            if dec.target > 0:
                sgn = 1.0 if dec.side == "LONG" else -1.0
                actual_entry = float(pos.entry_price)
                tgt = dec.target if sgn * (dec.target - actual_entry) > 0 else round(actual_entry + sgn * dec.rr * dec.risk_points, 2)
                self.book.update_position(pos, target_price=Decimal(str(round(tgt, 2))))
            rep["last_decision"] = {
                "action": "ENTER",
                "side": dec.side,
                "pattern": dec.pattern,
                "reason": dec.reason,
                "time": ist.strftime("%H:%M:%S"),
            }
            lo = getattr(self.o, "live_orders", None)
            if lo is not None:
                try:
                    lo.try_auto_entry(
                        "CTB", side=dec.side, stop_loss=dec.stop, target=dec.target,
                        tag=f"ctb_{bars[-1].end:%H%M}", ltp_hint=ltp,
                    )
                except Exception as exc:  # noqa: BLE001 - never stop CTB paper book
                    logger.warning("Live/paper mirror auto-order (CTB) failed: %s", exc)

    def status(self) -> dict[str, Any]:
        if not self.enabled or self.book is None:
            return {"enabled": False, "capital_inr": self.cfg.capital_inr}
        summary = self.book.get_portfolio_summary()
        return {
            "enabled": True,
            "book": BOOK,
            "capital_inr": self.cfg.capital_inr,
            "summary": summary,
            "open_positions": [p.to_dict() for p in self.book.list_open_positions()],
            "recent_trades": self.book.list_closed_trades(limit=25),
            "symbols": self.report,
        }
