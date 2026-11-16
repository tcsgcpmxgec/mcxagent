"""VER live runner: the VWAP + 9 EMA + RSI engine, running next to CMV in the same service, fully separate.

Its positions carry the strategy tag "ver|..." and only it manages them; CMV only manages "cmv|..." positions.
Called once per engine cycle (about every 5 s) with the M1 live price the CMV loop already fetched:
  * open VER position -> exit check on the live price (ver.rules.live_exit), daily-loss hard stop, flatten
  * a 5-minute bar has closed -> Kite 5minute candles for M1 -> entry signal -> paper trade (1 lot) -> journal
The rule has no stop; the paper ledger needs one, so a far placeholder is stored and the daily-loss limit
(MAX_DAILY_LOSS_FRACTION) is the hard safety. Errors here never stop CMV (the caller catches them).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Final

from core import paper_trader, risk_limits
from core.freshness import IST_TZ
from ver import rules
from ver.rules import VerConfig

logger = logging.getLogger("mcxagent.ver")

TAG: Final[str] = "ver"
NO_STOP_POINTS: Final[float] = 1000.0   # placeholder only: the rule exits by VWAP/RSI, the daily-loss limit is the hard stop
SETTLE_S: Final[float] = 5.0
GIVE_UP_S: Final[float] = 120.0
CANDLE_DAYS: Final[int] = 4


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
            self._decide(sym, bars, ltp, now, rep)
        pos = self.positions(sym)
        rep.update({"ltp": ltp, "position": ({"side": pos[0].side, "entry": float(pos[0].entry_price), "lots": pos[0].lots,
                                               "opened_at": pos[0].opened_at} if pos else None),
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

    def _decide(self, sym: str, bars: list[rules.Bar5], ltp: float, now: datetime, rep: dict[str, Any]) -> None:
        side, why, ctx = rules.entry_signal(bars, self.cfg)
        rep.update({"bias": ctx.get("bias"), "vwap": ctx.get("vwap"), "ema": ctx.get("ema"), "rsi": ctx.get("rsi"),
                    "bar": ctx.get("bar"), "reason": why})
        action = "NONE"
        if side and not self.positions(sym):
            rc = self.o.redis_client
            summary = rc.get_portfolio_summary()
            block = risk_limits.entry_block(
                closed_trades=rc.list_closed_trades(limit=200), open_positions=0,
                unrealized_inr=sum(float(p.unrealized_pnl_inr) for p in rc.list_open_positions(symbol=sym)),
                baseline_capital_inr=float(summary.get("baseline_capital_inr", 20000.0)), now=now)
            if block:
                action, why = "BLOCK", block
            else:
                pos = paper_trader.open_position(
                    redis_client=rc, journal=self.o.journal, symbol=sym, side=side, ltp=ltp, stop_points=NO_STOP_POINTS,
                    lots=self.cfg.lots, atr=0.0, bar_ts=bars[-1].t.isoformat(), reason=f"VER: {why}",
                    context={**ctx, "engine": "VER"}, strategy_tag=f"{TAG}|5m|{side}|{ctx.get('session')}")
                action = "ENTER"
                rep["last_decision"] = {"action": "ENTER", "side": side, "reason": why, "time": now.astimezone(IST_TZ).strftime("%H:%M:%S"),
                                        "trade_id": pos.trade_id}
        elif side:
            why = f"signal {side} ignored: a VER position is already open"
        self.o.journal.record({"event": "VER_DECISION", "symbol": sym, "action": action, "side": side, "reason": why,
                               "ltp": ltp, "engine": "VER", **ctx})
        rep["action"] = action
