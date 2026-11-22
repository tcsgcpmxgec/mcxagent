"""VER live runner: the VWAP + 9 EMA + RSI engine, running next to CMV in the same service, fully separate.

Its positions carry the strategy tag "ver|..." and only it manages them; CMV only manages "cmv|..." positions.
Called once per engine cycle (about every 5 s) with the M1 live price the CMV loop already fetched:
  * open VER position -> exit check on the live price (ver.rules.live_exit), daily-loss hard stop, flatten
  * a 5-minute bar has closed -> Kite 5minute candles for M1 -> entry signal -> paper trade (1 lot) -> journal
Protective stop = 3 x ATR14 (5m) from entry (ATR sizes the trade; it never creates a signal); lots from the ATR stop
and the risk budget, capped by free margin (CMV's open positions use margin too) and VER_MAX_LOTS. Errors here never stop CMV (the caller catches them).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Final

from core import market_state
from cmv import sizing as sizing_mod
from core import book_exit, d5, paper_trader, risk_limits
from core.contracts import get_multiplier
from core.costs import MARGIN_FRACTION, MAX_MARGIN_UTILISATION
from core.freshness import IST_TZ
from ver import rules
from ver.rules import VerConfig

logger = logging.getLogger("mcxagent.ver")

TAG: Final[str] = "ver"
SETTLE_S: Final[float] = 5.0
GIVE_UP_S: Final[float] = 120.0
CANDLE_DAYS: Final[int] = 4
HTF_DAYS: Final[int] = 30          # 5m history for the 4H MACD/EMA50 trend (needs ~60 completed 4H bars)


def is_ver(pos: Any) -> bool:
    return str(getattr(pos, "strategy_tag", "") or "").startswith(TAG)


def last_bar_end(now: datetime) -> datetime:
    ist = now.astimezone(IST_TZ)
    anchor = ist.replace(hour=9, minute=0, second=0, microsecond=0)
    return anchor + timedelta(minutes=5 * int((ist - anchor) // timedelta(minutes=5)))


class VerRunner:
    def __init__(self, owner: Any, cfg: VerConfig | None = None) -> None:
        self.o = owner                    # the LiveEngineRunner: journal, redis_client, _candles, _clock
        self.cfg = cfg or VerConfig.from_env()
        self._bars: dict[str, list[rules.Bar5]] = {}
        self._last_bar: dict[str, datetime] = {}
        self.report: dict[str, dict[str, Any]] = {}
        self._htf: dict[str, tuple[datetime, str, str]] = {}   # sym -> (computed for 4H bar end, state, reason)

    def positions(self, sym: str) -> list[Any]:
        return [p for p in self.o.redis_client.list_open_positions(symbol=sym) if is_ver(p)]

    def on_cycle(self, sym: str, pair: Any, ltp: float, now: datetime) -> dict[str, Any]:
        if not self.cfg.enabled:
            return {}
        rep = self.report.setdefault(sym, {})
        self._manage(sym, ltp, now, rep)
        bar_end = last_bar_end(now)
        if self._last_bar.get(sym) != bar_end and (now - bar_end).total_seconds() >= SETTLE_S and \
                bar_end.astimezone(IST_TZ).hour * 60 + bar_end.astimezone(IST_TZ).minute > 9 * 60:
            rows = self.o._candles(sym, pair.m1.instrument_token, "5minute", CANDLE_DAYS)
            bars = [b for b in rules.build(rows, self.cfg.ema_n) if b.end <= now]
            if not bars or bars[-1].end != bar_end:
                if (now - bar_end).total_seconds() >= GIVE_UP_S:
                    self._last_bar[sym] = bar_end
                return rep
            self._last_bar[sym] = bar_end
            self._bars[sym] = bars
            self._decide(sym, bars, ltp, now, rep, pair)
        pos = self.positions(sym)
        rep.update({"ltp": ltp, "position": ({"side": pos[0].side, "entry": float(pos[0].entry_price), "lots": pos[0].lots,
                                               "stop": float(pos[0].stop_loss), "opened_at": pos[0].opened_at} if pos else None),
                    "window": f"{self.cfg.start}-{self.cfg.last_entry}"})
        return rep

    def _manage(self, sym: str, ltp: float, now: datetime, rep: dict[str, Any]) -> None:
        pos = self.positions(sym)
        if not pos:
            return
        rc = self.o.redis_client
        bars = self._bars.get(sym)
        unreal = sum(float(p.unrealized_pnl_inr) for p in rc.list_open_positions(symbol=sym))
        summary = rc.get_portfolio_summary()
        loss = risk_limits.daily_loss_hit(closed_trades=rc.list_closed_trades(limit=200), unrealized_inr=unreal,
                                          baseline_capital_inr=float(summary.get("baseline_capital_inr", 20000.0)), now=now)
        for p in pos:
            why = loss
            sg = 1.0 if p.side == "LONG" else -1.0
            cmv_x, lock = book_exit.cmv_exit_on(), book_exit.profit_lock()
            if not why and (cmv_x or lock):
                closed_all, mwhy = book_exit.manage(redis_client=rc, journal=self.o.journal, pos=p, ltp=ltp,
                                                    cfg=book_exit.cfg_of(self.o), label="VER", cmv_exit=cmv_x, lock=lock)
                if mwhy:
                    rep["last_decision"] = {"action": "EXIT" if closed_all else "MANAGE", "side": p.side, "reason": mwhy,
                                            "time": now.astimezone(IST_TZ).strftime("%H:%M:%S")}
                if closed_all:
                    self.o.journal.record({"event": "VER_DECISION", "symbol": sym, "action": "EXIT", "side": p.side,
                                           "reason": mwhy, "ltp": ltp, "engine": "VER"})
                    continue
                p = next((q for q in rc.list_open_positions(symbol=sym) if q.trade_id == p.trade_id), None)
                if p is None:
                    continue
            if not why and sg * (ltp - float(p.stop_loss)) <= 0:
                why = f"ATR stop {float(p.stop_loss):.0f} hit at {ltp:.0f}"
            if not why and bars:
                hit, why = rules.live_exit(p.side, ltp, bars[-1], now, self.cfg)
                why = why if hit else ""
            elif not why and now.astimezone(IST_TZ).time() >= rules._hm(self.cfg.flatten):
                why = f"{self.cfg.flatten} flatten"
            if why:
                paper_trader.close_position(redis_client=rc, journal=self.o.journal, pos=p, ltp=ltp,
                                            exit_reason="VER_EXIT", detail=why)
                self.o.journal.record({"event": "VER_DECISION", "symbol": sym, "action": "EXIT", "side": p.side,
                                       "reason": why, "ltp": ltp, "engine": "VER"})
                rep["last_decision"] = {"action": "EXIT", "side": p.side, "reason": why, "time": now.astimezone(IST_TZ).strftime("%H:%M:%S")}

    def _atr15(self, sym: str, pair: Any) -> float | None:
        """CMV's ATR (14 x 15m candles) for the shared exits; None if the candles are not available."""
        try:
            from cmv.bars import atr as atr_fn, closed, from_rows
            bars = closed(from_rows(self.o._candles(sym, pair.m1.instrument_token, "15minute", CANDLE_DAYS), 15), self.o._clock())
            v = atr_fn(bars, book_exit.cfg_of(self.o).atr_len) if bars else None
            return float(v) if v else None
        except Exception:  # noqa: BLE001 - fall back to VER's own 5m ATR
            return None

    def _trend(self, sym: str, pair: Any, now: datetime) -> tuple[str, str]:
        """4H MACD/EMA50 trend, recomputed only when a new 4H bar has completed."""
        ist = now.astimezone(IST_TZ)
        anchor = ist.replace(hour=9, minute=0, second=0, microsecond=0)
        key = anchor + timedelta(hours=self.cfg.macd_hours * int((ist - anchor) // timedelta(hours=self.cfg.macd_hours)))
        hit = self._htf.get(sym)
        if hit and hit[0] == key:
            return hit[1], hit[2]
        rows = self.o._candles(sym, pair.m1.instrument_token, "5minute", HTF_DAYS)
        st, why = rules.trend_htf(rows, now, self.cfg.macd_hours)
        self._htf[sym] = (key, st, why)
        return st, why

    def _decide(self, sym: str, bars: list[rules.Bar5], ltp: float, now: datetime, rep: dict[str, Any],
                pair: Any = None) -> None:
        side, why, ctx = rules.entry_signal(bars, self.cfg)
        ctx["lag_s"] = round((now - bars[-1].end).total_seconds(), 1)   # bar close -> this decision
        if self.cfg.macd_filter and pair is not None:
            st, twhy = self._trend(sym, pair, now)
            ctx["trend_4h"], ctx["trend_4h_reason"] = st, twhy
            if side and st != ("UP" if side == "LONG" else "DOWN"):
                why = f"{side} setup skipped: {twhy} (trade only with the 4H trend)"
                side = None
        if side and not self.positions(sym) and pair is not None:   # shared market read (switch VER_AMD_CHOP / NY_ADR_GATE)
            ok, mwhy = market_state.for_owner(self.o).gate("ver", sym, pair, side, now)
            if not ok:
                why, side = f"{side} setup skipped: {mwhy}", None
        if side and not self.positions(sym):   # D5: VER enters only when another engine confirms (default off)
            allowed, d5_why = d5.gate("VER", sym, side, bars[-1].end, self.o.journal)
            if not allowed:
                why, side = f"{side} setup skipped: {d5_why}", None
        rep.update({"trend_4h": ctx.get("trend_4h"), "trend_4h_reason": ctx.get("trend_4h_reason"), "lag_s": ctx.get("lag_s"),
                    "bias": ctx.get("bias"), "vwap": ctx.get("vwap"), "ema": ctx.get("ema"), "rsi": ctx.get("rsi"),
                    "atr": ctx.get("atr"), "stop_pts": round(self.cfg.stop_atr * (ctx.get("atr") or 0), 1),
                    "bar": ctx.get("bar"), "reason": why})
        action = "NONE"
        if side and not self.positions(sym):
            rc = self.o.redis_client
            summary = rc.get_portfolio_summary()
            block = risk_limits.entry_block(
                closed_trades=rc.list_closed_trades(limit=200), open_positions=0,
                unrealized_inr=sum(float(p.unrealized_pnl_inr) for p in rc.list_open_positions(symbol=sym)),
                baseline_capital_inr=float(summary.get("baseline_capital_inr", 20000.0)), now=now)
            atr = bars[-1].atr
            equity = float(summary.get("current_equity_inr", summary.get("baseline_capital_inr", 20000.0)))
            sz = sizing_mod.size(symbol=sym, capital=equity, max_risk_fraction=risk_limits.MAX_RISK_FRACTION,
                                 atr_points=atr, stop_atr=self.cfg.stop_atr, price=ltp)
            mult = float(get_multiplier(sym))
            used = sum(float(p.entry_price) * mult * MARGIN_FRACTION * p.lots for p in rc.list_open_positions())
            free_lots = int(max(0.0, equity * MAX_MARGIN_UTILISATION - used) // (ltp * mult * MARGIN_FRACTION))
            lots = min(sz.lots, free_lots, self.cfg.max_lots)
            if risk_limits.no_limits():  # paper, no capital limits: never skip for margin
                lots = max(1, min(sz.lots, self.cfg.max_lots))
            ctx.update({"stop_pts": round(sz.stop_points, 1), "atr_lots": sz.lots, "free_margin_lots": free_lots, "lots": lots})
            if block:
                action, why = "BLOCK", block
            elif lots < 1:
                action, why = "SKIP", (f"no lot fits: ATR size {sz.lots} ({sz.reason}), free-margin lots {free_lots}")
            else:
                atr_x = self._atr15(sym, pair) if book_exit.cmv_exit_on() or book_exit.profit_lock() else None
                pos = paper_trader.open_position(
                    redis_client=rc, journal=self.o.journal, symbol=sym, side=side, ltp=ltp, stop_points=sz.stop_points,
                    lots=lots, atr=atr_x or atr, bar_ts=bars[-1].t.isoformat(),
                    reason=f"VER: {why}; stop {self.cfg.stop_atr:g} x ATR {atr:.1f} = {sz.stop_points:.0f} pts; "
                           f"{lots} lot(s) (ATR size {sz.lots}, free margin {free_lots}, cap {self.cfg.max_lots})",
                    context={**ctx, "engine": "VER"}, strategy_tag=f"{TAG}|5m|{side}|{ctx.get('session')}")
                action = "ENTER"
                rep["last_decision"] = {"action": "ENTER", "side": side, "reason": why, "time": now.astimezone(IST_TZ).strftime("%H:%M:%S"),
                                        "trade_id": pos.trade_id}
        elif side:
            why = f"signal {side} ignored: a VER position is already open"
        self.o.journal.record({"event": "VER_DECISION", "symbol": sym, "action": action, "side": side, "reason": why,
                               "ltp": ltp, "engine": "VER", **ctx})
        rep["action"] = action
