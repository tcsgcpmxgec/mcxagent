"""Live loop of the Curve + Momentum + Volatility engine (cmv). The only thing that opens, sizes or closes a trade.

Every POLL seconds (default 5) for each symbol:
  1. gates: market hours, Kite session (fail closed, logged)
  2. contracts: M1 / M2 from today's Kite instruments dump with the roll rule (cmv.contracts); a roll is journaled
  3. live prices: M1 and M2 over the Kite WebSocket, REST quote fallback, never older than the freshness limits
  4. open position: daily-loss hard stop, 23:15 flatten, stop and ATR trail on the live price (cmv.decision.on_price)
  5. when a working bar (15 min) has closed: M1/M2 candles from Kite -> cmv.decision.on_bar -> ENTER / EXIT / HOLD /
     BLOCK / SKIP / NONE, journaled with the reason, trend, spread, curve, ATR and lots; the bar's M1, M2, spread and
     curve signal are journaled too (CURVE_BAR) for the pre- and post-market analysis
No LLM call is on this path. With AI_SHADOW_ENABLED=true, each CMV_DECISION is also handed to ai.shadow, which asks
Gemini for an opinion on a background thread and journals AI_OPINION; it never opens, sizes or closes a CMV trade.
With GEM_ENGINE_ENABLED=true, ai.gem_engine trades Gemini's own stance in a SEPARATE paper book (mcx:paper:gem:*);
CMV's book, limits and trades are unchanged.
With RULEBOOKS_ENABLED=true, rulebooks.live runs the rejection rule and the session breakout, each in its own paper book
(mcx:paper:rej:*, mcx:paper:ses:*); CMV's book is unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import logging
import os
import time
from typing import Any, Final, Sequence

from cmv import decision
from cmv.bars import Bar, closed, from_rows
from cmv.config import CmvConfig
from cmv.contracts import CurvePair, futures_from_dump, select
from cmv.ticks import PriceStream
from ver.live import VerRunner
from ai.gem_engine import GemEngine
from ai.shadow import AiShadow
from ctb.live import CtbRunner
from rulebooks.live import RuleBooks
from core import body_swing, book_exit, d5, paper_trader, risk_limits
from core.contracts import normalize_base_symbol
from core.feed import LiveFeed
from core.freshness import IST_TZ, parse_timestamp
from core.journal import DecisionJournal
from core.manual_paper import SYNC_EVERY_S, ManualPaper
from core.live_orders import KiteLiveOrderManager
from core.news import NewsFeed
from data_feed import KiteDataFeed, NoLiveDataError
from services.redis_client import INITIAL_PAPER_CAPITAL_INR, MemorystoreRedisClient

logger = logging.getLogger("mcxagent.engine_runner")

DEFAULT_MONITORED_SYMBOLS: Final[tuple[str, ...]] = tuple(
    s.strip() for s in os.getenv("ENGINE_SYMBOLS", "CRUDEOILM").split(",") if s.strip())
DEFAULT_POLL_INTERVAL_SECONDS: Final[float] = float(os.getenv("ENGINE_POLL_INTERVAL_SECONDS", "5"))
FLATTEN_AT_IST_MINUTES: Final[int] = int(os.getenv("FLATTEN_AT_IST_MINUTES", str(23 * 60 + 15)))
PAPER_AUTO_TRADE: Final[bool] = os.getenv("PAPER_AUTO_TRADE", "true").strip().lower() in ("1", "true", "yes", "on")
BAR_SETTLE_S: Final[float] = 5.0          # wait this long after a bar closes before asking Kite for it
BAR_GIVE_UP_S: Final[float] = 120.0       # if the closed bar is still missing after this, skip the bar (logged)
JOURNAL_FLUSH_S: Final[float] = 60.0
CMV_MAX_LOTS: Final[int] = int(os.getenv("CMV_MAX_LOTS", "0") or 0)   # 0 = no cap (owner 20 Nov: 2)
CANDLE_DAYS: Final[int] = 12              # working-bar history requested from Kite (MA60 on 15m needs ~2 sessions)
DAILY_DAYS: Final[int] = 90

STATUS_MARKET_CLOSED = "MARKET_CLOSED"
STATUS_SESSION_EXPIRED = "SESSION_EXPIRED"
STATUS_NO_LIVE_DATA = "NO_LIVE_DATA"


def _default_journal() -> DecisionJournal:
    bucket = (os.getenv("GCS_HISTORICAL_BUCKET") or "").strip()
    if not bucket or os.getenv("APP_ENV", "production").lower() == "test":
        return DecisionJournal()
    return DecisionJournal.for_bucket(bucket, os.getenv("GCP_PROJECT_ID") or None)


def is_mcx_market_open(now_utc: datetime | None = None) -> bool:
    """Mon-Fri, 09:00-23:55 IST."""
    ist = (now_utc or datetime.now(timezone.utc)).astimezone(IST_TZ)
    if ist.weekday() >= 5:
        return False
    m = ist.hour * 60 + ist.minute
    return 9 * 60 <= m <= 23 * 60 + 55


def last_bar_end(now: datetime, minutes: int) -> datetime:
    """End time of the newest working bar that has closed by `now` (bars anchored at 09:00 IST)."""
    ist = now.astimezone(IST_TZ)
    anchor = ist.replace(hour=9, minute=0, second=0, microsecond=0)
    k = int((ist - anchor) // timedelta(minutes=minutes))
    return anchor + timedelta(minutes=minutes * k)


@dataclass(slots=True)
class EngineRunnerState:
    running: bool = False
    cycle_count: int = 0
    started_at: str | None = None
    last_cycle_at: str | None = None
    last_cycle_duration_ms: float = 0.0
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    monitored_symbols: list[str] = field(default_factory=lambda: list(DEFAULT_MONITORED_SYMBOLS))
    last_reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_error: str | None = None
    engine: str = "cmv"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LiveEngineRunner:
    def __init__(
        self,
        *,
        symbols: Sequence[str] = DEFAULT_MONITORED_SYMBOLS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        project_id: str | None = None,
        location: str = "asia-south1",
        data_feed: KiteDataFeed | None = None,
        redis_client: MemorystoreRedisClient | None = None,
        journal: DecisionJournal | None = None,
        respect_market_hours: bool | None = None,
        clock: Any | None = None,
        cfg: CmvConfig | None = None,
    ) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.project_id = project_id or os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or "mcx01-514711"
        self.location = location
        self.cfg = cfg or CmvConfig.from_env()
        self.symbols = [normalize_base_symbol(s) for s in symbols]
        self.poll_interval_seconds = max(float(poll_interval_seconds), 1.0)
        self.journal = journal or _default_journal()
        self.respect_market_hours = (respect_market_hours if respect_market_hours is not None
                                     else os.getenv("RESPECT_MCX_MARKET_HOURS", "true").lower() in ("1", "true", "yes"))
        self.data_feed = data_feed or KiteDataFeed(project_id=self.project_id)
        self.redis_client = redis_client or MemorystoreRedisClient()
        self.redis_client.initialize_paper_ledger(force_reset=False)
        d5.REGISTRY.bind_redis(self.redis_client)
        self.state = EngineRunnerState(poll_interval_seconds=self.poll_interval_seconds, monitored_symbols=list(self.symbols))
        self.news_feed = NewsFeed()  # display only: news never opens, sizes or closes a trade
        self.feed = LiveFeed(clock=lambda: self._clock().astimezone(IST_TZ))
        self.journal.add_listener(self.feed.on_journal)
        self.stream = PriceStream(self.data_feed, clock=lambda: self._clock().astimezone(IST_TZ))
        if self.stream.flow is not None:
            self.stream.flow.attach(self.journal)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._pairs: dict[str, tuple[date, CurvePair]] = {}
        self._last_bar: dict[str, datetime] = {}
        self._daily: dict[tuple[str, date], list[Bar]] = {}
        self._connection: dict[str, dict[str, Any]] = {}
        self._last_blocked: dict[str, tuple[str, float]] = {}
        self._last_flush = 0.0
        self._chart: dict[str, dict[str, Any]] = {}
        self._forming: dict[str, dict[str, Any]] = {}  # display only: the current bar built from live prices
        self.ver = VerRunner(self)  # second, separate engine (VWAP + 9 EMA + RSI); VER_ENABLED=false turns it off
        self.ai = AiShadow(journal=self.journal, project_id=self.project_id,  # advice only; AI_SHADOW_ENABLED turns it on
                           clock=lambda: self._clock().astimezone(IST_TZ))
        if self.ai.enabled:
            self.journal.add_listener(self.ai.on_journal)  # live scorecard: AI verdict vs each closed CMV trade
        self.gem = GemEngine(self)  # Gemini paper book, separate account; GEM_ENGINE_ENABLED turns it on
        if self.gem.enabled:
            self.journal.add_listener(self.gem.on_journal)
        self.rules = RuleBooks(self)  # rejection + session breakout paper books; RULEBOOKS_ENABLED turns them on
        self.ctb = CtbRunner(self)    # Candlestick Trading Bible paper book; CTB_ENABLED=true turns it on
        self.trade_lock = asyncio.Lock()  # an engine cycle and a manual click never act on the books together
        self.manual = ManualPaper(self)   # manual paper trades from the dashboard (own book, never real orders)
        self.live_orders = KiteLiveOrderManager(
            data_feed=self.data_feed,
            journal=self.journal,
            clock=lambda: self._clock().astimezone(IST_TZ),
        )

    # ------------------------------------------------------------------ helpers
    def _blocked(self, sym: str, status: str, reason: str) -> dict[str, Any]:
        rep = {"symbol": sym, "status": status, "status_reason": reason, "timestamp": self._clock().isoformat()}
        self.state.last_reports[sym] = {**self.state.last_reports.get(sym, {}), **rep}
        self._connection.setdefault(sym, {}).update({"status": status, "status_reason": reason})
        prev = self._last_blocked.get(sym)
        if status != STATUS_MARKET_CLOSED and (prev is None or prev[0] != status or time.monotonic() - prev[1] > 300):
            self._last_blocked[sym] = (status, time.monotonic())
            self.journal.record({"event": "CYCLE_BLOCKED", "symbol": sym, "status": status, "reason": reason})
        return rep

    def _pair(self, sym: str, today: date) -> CurvePair:
        hit = self._pairs.get(sym)
        if hit and hit[0] == today:
            return hit[1]
        pair = select(futures_from_dump(self.data_feed.mcx_instruments(), sym), today, self.cfg.roll_trading_days)
        prev = hit[1] if hit else None
        if prev is None or prev.m1.tradingsymbol != pair.m1.tradingsymbol:
            self.journal.record({
                "event": "CURVE_ROLL" if prev is not None or pair.rolled else "CURVE_CONTRACTS", "symbol": sym,
                "m1": pair.m1.tradingsymbol, "m1_expiry": str(pair.m1.expiry),
                "m2": pair.m2.tradingsymbol if pair.m2 else None, "m2_expiry": str(pair.m2.expiry) if pair.m2 else None,
                "rolled": pair.rolled, "roll_trading_days": self.cfg.roll_trading_days,
                "previous_m1": prev.m1.tradingsymbol if prev else None})
        self._pairs[sym] = (today, pair)
        return pair

    def _candles(self, sym: str, token: int, interval: str, days: int) -> list[dict[str, Any]]:
        now = self._clock().astimezone(IST_TZ)
        df = self.data_feed.fetch_intraday_candles(sym, interval=interval, instrument_token=token,
                                                   from_date=now - timedelta(days=days), to_date=now)
        return df.to_dict(orient="records")

    def _daily_bars(self, sym: str, token: int, today: date) -> list[Bar]:
        key = (f"{sym}:{token}", today)
        if key not in self._daily:
            rows = self._candles(sym, token, "day", DAILY_DAYS)
            self._daily = {k: v for k, v in self._daily.items() if k[1] == today}
            self._daily[key] = [b for b in from_rows(rows, 24 * 60) if b.start.date() < today]  # closed sessions only
        return self._daily[key]

    def _flush(self, force: bool = False) -> None:
        if force or time.monotonic() - self._last_flush >= JOURNAL_FLUSH_S:
            self.journal.flush()
            self._last_flush = time.monotonic()

    def on_session_activated(self) -> None:
        """Clear stale contract/daily caches and reset WebSocket stream after a fresh Kite login."""
        self._pairs.clear()
        self._daily.clear()
        self._last_blocked.clear()
        self.stream.reset_for_new_session()

    # ------------------------------------------------------------------ one symbol
    async def evaluate_symbol(self, sym: str) -> dict[str, Any]:
        now = self._clock()
        ist = now.astimezone(IST_TZ)
        if self.respect_market_hours and not is_mcx_market_open(now):
            # Pre-market login check (Mon-Fri 08:15-09:00 IST): attempt Secret Manager reload
            # and trigger the one-time expiry alert 45 min before MCX opens so 09:00-09:30 bars are not missed.
            if ist.weekday() < 5 and (8 * 60 + 15) <= (ist.hour * 60 + ist.minute) < 9 * 60:
                if not self.data_feed.session.is_active:
                    reload_fn = getattr(self.data_feed, "try_reload_session", None)
                    reloaded = await asyncio.to_thread(reload_fn) if callable(reload_fn) else False
                    if reloaded:
                        self.on_session_activated()
                    else:
                        self.data_feed.session.check_expiry()
            return self._blocked(sym, STATUS_MARKET_CLOSED, "outside MCX trading hours")
        if not self.data_feed.session.is_active:
            reload_fn = getattr(self.data_feed, "try_reload_session", None)
            reloaded = await asyncio.to_thread(reload_fn) if callable(reload_fn) else False
            if reloaded:
                self.on_session_activated()
        if not self.data_feed.session.is_active:
            return self._blocked(sym, STATUS_SESSION_EXPIRED,
                                 f"Kite session is {self.data_feed.session.state.value}; log in to resume")
        try:
            pair = await asyncio.to_thread(self._pair, sym, ist.date())
            legs = [(pair.m1.tradingsymbol, pair.m1.instrument_token)]
            if pair.m2:
                legs.append((pair.m2.tradingsymbol, pair.m2.instrument_token))
            self.stream.ensure_subscribed([t for _, t in legs])
            if self.stream.flow is not None:     # record only: how each candle was made (ORDER_FLOW, off by default)
                try:
                    self.stream.flow.set_contracts(
                        pair.m1.instrument_token, pair.m1.tradingsymbol,
                        pair.m2.instrument_token if pair.m2 else None,
                        pair.m2.tradingsymbol if pair.m2 else None,
                    )
                    recorded = self.stream.flow.record(self.journal)
                    spoke = self.stream.flow.speak(self.journal, ist)   # the forming 15m candle's buy / sell lean, when it changes (max once a minute)
                    called = self.stream.flow.step_calls(self.journal, ist)  # shadow BUY/SELL calls from 15m + 1m flow agreement (view only)
                    if recorded or spoke or called:   # a flow candle closed, lean shifted, or call changed: save off the event loop
                        await asyncio.to_thread(self._flush, True)
                except Exception as exc:  # noqa: BLE001 - recording must never stop the engine
                    logger.warning("order flow record failed: %s", exc)
            prices, source = await asyncio.to_thread(self.stream.prices, legs)
        except (NoLiveDataError, ValueError) as exc:
            return self._blocked(sym, STATUS_NO_LIVE_DATA, str(exc))
        ltp = prices[pair.m1.tradingsymbol]
        m2_ltp = prices.get(pair.m2.tradingsymbol) if pair.m2 else None
        live_spread = round(ltp - m2_ltp, 2) if m2_ltp is not None else None
        self._track_forming(sym, ltp, now)
        if time.monotonic() - self.manual.last_sync >= SYNC_EVERY_S:  # chart candle vs Kite's own; runs aside, never delays a cycle
            self.manual.last_sync = time.monotonic()
            asyncio.get_running_loop().run_in_executor(None, self.manual.sync_candle, sym, pair.m1.instrument_token)
        try:
            await asyncio.to_thread(self.manual.mark, sym, ltp)  # P&L only; the manual book has no automatic exit
        except Exception as exc:  # noqa: BLE001 - the manual book must never stop the engines
            logger.warning("manual book mark failed: %s", exc)
        self._connection[sym] = {"status": "OK", "status_reason": "", "tick_source": source, "tick_ts": now.isoformat(),
                                 "ws_state": self.stream.ws_state, "active_contract": pair.m1.tradingsymbol,
                                 "expiry": str(pair.m1.expiry), "m2_contract": pair.m2.tradingsymbol if pair.m2 else None}
        closed_ids = self._manage(sym, ltp, now)
        if self.ai.enabled:  # Gemini: score predictions on this live price; watch the open trade (never acts on it)
            try:
                self.ai.on_price(sym, ltp, [self._ai_position(p) for p in self._cmv_positions(sym)])
            except Exception as exc:  # noqa: BLE001 - Gemini must never stop CMV
                logger.warning("Gemini on_price failed for %s: %s", sym, exc)
        try:
            ver_rep = await asyncio.to_thread(self.ver.on_cycle, sym, pair, ltp, now)
        except Exception as exc:  # noqa: BLE001 - the VER engine must never stop CMV
            logger.warning("VER engine error for %s: %s", sym, exc)
            ver_rep = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        gem_rep: dict[str, Any] = {}
        if self.gem.enabled:
            try:
                gem_rep = await asyncio.to_thread(self.gem.on_cycle, sym, ltp, now)
                if self.ai.enabled:  # trade watch on the Gemini book's own position (advice executed by self.gem)
                    gp = self.gem.position_facts(sym)
                    self.ai.on_price(sym, ltp, [gp] if gp else [], book="GEM")
            except Exception as exc:  # noqa: BLE001 - the Gemini book must never stop CMV
                logger.warning("Gemini book error for %s: %s", sym, exc)
                gem_rep = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        bar_end = last_bar_end(now, self.cfg.timeframe_min)
        due = self._last_bar.get(sym) != bar_end and (now - bar_end).total_seconds() >= BAR_SETTLE_S
        # Phase-1 D5 pre-registration (#4): register CMV's 15m momentum signal BEFORE RuleBooks runs so
        # simultaneous same-bar CMV + STR/SES breakouts see each other without execution-order bias.
        if due and d5.enabled() and bar_end.astimezone(IST_TZ).hour * 60 + bar_end.astimezone(IST_TZ).minute > 9 * 60:
            try:
                await asyncio.to_thread(self._pre_record_d5, sym, pair, now, bar_end)
            except Exception as exc:  # noqa: BLE001 - best-effort pre-record
                logger.debug("D5 pre-record skipped for %s: %s", sym, exc)
        rules_rep: dict[str, Any] = {}
        if self.rules.enabled:
            try:
                rules_rep = await asyncio.to_thread(self.rules.on_cycle, sym, pair, ltp, now)
            except Exception as exc:  # noqa: BLE001 - the rule books must never stop CMV
                logger.warning("rule books error for %s: %s", sym, exc)
                rules_rep = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        ctb_rep: dict[str, Any] = {}
        if self.ctb.enabled:
            try:
                ctb_rep = await asyncio.to_thread(self.ctb.on_cycle, sym, pair, ltp, now)
            except Exception as exc:  # noqa: BLE001 - the CTB book must never stop CMV
                logger.warning("CTB engine error for %s: %s", sym, exc)
                ctb_rep = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        try:
            await asyncio.to_thread(self.live_orders.on_tick, sym, ltp, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Live/paper mirror on_tick error: %s", exc)

        rep = self.state.last_reports.get(sym, {})
        if due and bar_end.astimezone(IST_TZ).hour * 60 + bar_end.astimezone(IST_TZ).minute > 9 * 60:
            try:
                rep = await asyncio.to_thread(self._decide_bar, sym, pair, ltp, now, bar_end)
            except NoLiveDataError as exc:
                if (now - bar_end).total_seconds() >= BAR_GIVE_UP_S:
                    self._last_bar[sym] = bar_end
                    self.journal.record({"event": "CMV_DECISION", "symbol": sym, "bar_end": bar_end.isoformat(),
                                         "action": "NONE", "reason": f"bar not available from Kite: {exc}"})
                return self._blocked(sym, STATUS_NO_LIVE_DATA, f"candles: {exc}")
        rep = {**rep, "symbol": sym, "status": "OK", "status_reason": "", "ltp": ltp, "m2_ltp": m2_ltp,
               "live_spread": live_spread, "price_source": source, "m1": pair.m1.tradingsymbol,
               "m2": pair.m2.tradingsymbol if pair.m2 else None, "timestamp": now.isoformat(),
               "auto_closed_trades": closed_ids, "ver": ver_rep, "gem": gem_rep, "rules": rules_rep, "ctb": ctb_rep}
        self.state.last_reports[sym] = rep
        try:
            self.feed.observe(sym, ltp=ltp, view=rep, why=str(rep.get("reason") or ""))
        except Exception as exc:  # noqa: BLE001 - the feed must never stop trading
            logger.warning("feed observe failed: %s", exc)
        return rep

    def _pre_record_d5(self, sym: str, pair: CurvePair, now: datetime, bar_end: datetime) -> None:
        """Register CMV's momentum breakout in D5 before RuleBooks runs on the same closed 15m bar."""
        from cmv import momentum as cmv_mom

        interval = f"{self.cfg.timeframe_min}minute"
        rows = self._candles(sym, pair.m1.instrument_token, interval, CANDLE_DAYS)
        bars = closed(from_rows(rows, self.cfg.timeframe_min), now)
        if not bars or bars[-1].end != bar_end:
            return
        days = self._daily_bars(sym, pair.m1.instrument_token, now.astimezone(IST_TZ).date())
        m = cmv_mom.evaluate(bars, days, self.cfg)
        if m.trend in ("UP", "DOWN") and m.breakout:
            d5.pre_record("CMV", sym, "LONG" if m.trend == "UP" else "SHORT", bar_end)

    def _cmv_positions(self, sym: str) -> list[Any]:
        """CMV manages and counts only its own positions (VER positions belong to the VER engine)."""
        return [p for p in self.redis_client.list_open_positions(symbol=sym)
                if str(getattr(p, "strategy_tag", "") or "").startswith(paper_trader.STRATEGY_TAG)]

    def _manage(self, sym: str, ltp: float, now: datetime) -> list[str]:
        """Every live price: MTM, daily-loss hard stop, flatten time, stop and ATR trail."""
        rc = self.redis_client
        rc.update_mark_to_market(symbol=sym, current_price=ltp)
        positions = self._cmv_positions(sym)
        if not positions:
            return []
        ist = now.astimezone(IST_TZ)
        summary = rc.get_portfolio_summary()
        unreal = sum(float(p.unrealized_pnl_inr) for p in positions)
        loss = risk_limits.daily_loss_hit(closed_trades=rc.list_closed_trades(limit=200), unrealized_inr=unreal,
                                          baseline_capital_inr=float(summary.get("baseline_capital_inr", INITIAL_PAPER_CAPITAL_INR)), now=now)
        if loss or ist.hour * 60 + ist.minute >= FLATTEN_AT_IST_MINUTES:
            reason = "DAILY_LOSS_LIMIT" if loss else "END_OF_DAY_FLATTEN"
            return [paper_trader.close_position(redis_client=rc, journal=self.journal, pos=p, ltp=ltp, exit_reason=reason).trade_id
                    for p in positions]
        out = []
        for p in positions:
            ot = decision.OpenTrade(p.side, float(p.entry_price), float(p.stop_loss),
                                    float(p.peak_price or p.entry_price), p.lots, float(p.atr_at_entry or 0.0),
                                    targets_hit=int(p.targets_hit), initial_lots=int(p.initial_lots or p.lots))
            body = body_swing.mode_on("CMV_EXIT")
            hit, why, new_stop = decision.on_price(ot, ltp, replace(self.cfg, trail_atr=1e9) if body else self.cfg)
            if not hit and not body:
                n, twhy = decision.on_target(ot, ltp, self.cfg)
                if n:
                    if new_stop is not None:  # the trail moved on this same price: keep it for the remaining lots
                        paper_trader.move_stop(redis_client=rc, journal=self.journal, pos=p, new_stop=new_stop, ltp=ltp,
                                               reason=why)
                        new_stop = None
                    c = paper_trader.take_target(redis_client=rc, journal=self.journal, pos=p, ltp=ltp, lots=n,
                                                 targets_hit=ot.targets_hit, detail=twhy)
                    out.append(c.trade_id)
                    if n >= p.lots:
                        continue
            if hit:
                moved = float(p.stop_loss) != float(p.initial_stop or p.stop_loss)
                c = paper_trader.close_position(redis_client=rc, journal=self.journal, pos=p, ltp=ltp,
                                                exit_reason="TRAILING_STOP" if moved else "STOP_LOSS", detail=why)
                out.append(c.trade_id)
            else:
                lk = book_exit.lock_stop(p.side, ot.entry, ot.best, ot.stop, ot.atr, book_exit.profit_lock())
                if lk is not None:  # PROFIT_LOCK (default off): keep a share of the best open profit
                    new_stop, why = lk, f"profit lock: best {ot.best:.1f} -> stop {lk:.1f}"
                if new_stop is not None:
                    paper_trader.move_stop(redis_client=rc, journal=self.journal, pos=p, new_stop=new_stop, ltp=ltp, reason=why)
                    try:
                        self.live_orders.try_auto_modify_stop("CMV", new_stop, reason="CMV_TRAIL")
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Live/paper mirror SL modify (CMV) failed: %s", exc)
        return out

    def _body_swing_exit(self, sym: str, bars: list[Bar], ltp: float) -> None:
        """CMV_EXIT=body_swing: close an open CMV trade when this closed 15m candle closes through its body-swing level."""
        from rulebooks.signals import atr_series

        atrs = atr_series(bars)
        for p in self._cmv_positions(sym):
            opened = parse_timestamp(str(p.opened_at))
            if opened is None:
                continue
            out, lvl = body_swing.check(p.side, float(p.entry_price), opened, bars, atrs)
            if out:
                paper_trader.close_position(redis_client=self.redis_client, journal=self.journal, pos=p, ltp=ltp,
                                            exit_reason="BODY_SWING_EXIT",
                                            detail=f"15m close {bars[-1].c:.1f} through the body swing {lvl:.1f}")
                try:
                    self.live_orders.try_auto_close("CMV", reason="AUTO_CMV_BODY_SWING", ltp_hint=ltp)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Live/paper mirror close (CMV body_swing) failed: %s", exc)

    def _decide_bar(self, sym: str, pair: CurvePair, ltp: float, now: datetime, bar_end: datetime) -> dict[str, Any]:
        cfg = self.cfg
        ist_today = now.astimezone(IST_TZ).date()
        interval = f"{cfg.timeframe_min}minute"
        m1_rows = self._candles(sym, pair.m1.instrument_token, interval, CANDLE_DAYS)
        bars = closed(from_rows(m1_rows, cfg.timeframe_min), now)
        if not bars or bars[-1].end != bar_end:
            raise NoLiveDataError(f"{pair.m1.tradingsymbol} {interval} bar ending {bar_end:%H:%M} not returned yet")
        days = self._daily_bars(sym, pair.m1.instrument_token, ist_today)
        spreads: list[float] = []
        m1c: list[float] = []
        dsp: list[float] = []
        m2_close = None
        spreads_by_start: dict[datetime, float] = {}
        if pair.m2:
            m2 = {b.start: b for b in closed(from_rows(self._candles(sym, pair.m2.instrument_token, interval, CANDLE_DAYS),
                                                         cfg.timeframe_min), now)}
            for b in bars:
                if b.start in m2:
                    spreads.append(b.c - m2[b.start].c)
                    m1c.append(b.c)
                    spreads_by_start[b.start] = b.c - m2[b.start].c
            m2_close = m2[bars[-1].start].c if bars[-1].start in m2 else None
            d2 = {x.start.date(): x.c for x in self._daily_bars(sym, pair.m2.instrument_token, ist_today)}
            dsp = [x.c - d2[x.start.date()] for x in days if x.start.date() in d2]
        rc = self.redis_client
        body = body_swing.mode_on("CMV_EXIT")
        if body:
            self._body_swing_exit(sym, bars, ltp)
        positions = self._cmv_positions(sym)
        summary = rc.get_portfolio_summary()
        baseline = float(summary.get("baseline_capital_inr", INITIAL_PAPER_CAPITAL_INR))
        equity = float(summary.get("current_equity_inr", baseline))
        closed_trades = rc.list_closed_trades(limit=200)
        unreal = sum(float(p.unrealized_pnl_inr) for p in rc.list_open_positions(symbol=sym))
        pos = None
        if positions:
            p = positions[0]
            pos = decision.OpenTrade(p.side, float(p.entry_price), float(p.stop_loss), float(p.peak_price or p.entry_price),
                                     p.lots, float(p.atr_at_entry or 0.0), targets_hit=int(p.targets_hit),
                                     initial_lots=int(p.initial_lots or p.lots))
        limits = "" if pos else risk_limits.entry_block(closed_trades=closed_trades, open_positions=len(positions),
                                                        unrealized_inr=unreal, baseline_capital_inr=baseline, now=now)
        if not PAPER_AUTO_TRADE and not limits:
            limits = "PAPER_AUTO_TRADE is off"
        dec = decision.on_bar(now=now, bars=bars, days=days, spreads=spreads, m1_closes=m1c,
                              days_between=pair.days_between, position=pos, daily_spreads=dsp, capital=equity,
                              max_risk_fraction=risk_limits.MAX_RISK_FRACTION, blocked_by_limits=limits, cfg=cfg)
        self._last_bar[sym] = bar_end
        self._chart[sym] = self._chart_series(bars, spreads_by_start, m1c, pair, dec, dsp)
        bar_ts = bars[-1].start.isoformat()
        self.journal.record({"event": "CURVE_BAR", "symbol": sym, "bar_start": bar_ts, "m1": pair.m1.tradingsymbol,
                             "m2": pair.m2.tradingsymbol if pair.m2 else None, "m1_close": bars[-1].c, "m2_close": m2_close,
                             "spread": round(bars[-1].c - m2_close, 2) if m2_close is not None else None,
                             "curve": dec.context.get("curve"), "curve_value": dec.context.get("curve_value"),
                             "spread_method": cfg.spread_method})
        note = ""
        if dec.action == "ENTER":
            ctb_block = ""
            if os.getenv("CMV_NO_CHOP_WICK", "false").strip().lower() in ("1", "true", "yes", "on"):
                from ctb.config import CtbConfig
                from ctb.levels import build_levels, opposing_cluster_ahead
                from ctb.structure import analyze_structure, htf_bias

                atr_v = float(dec.context.get("atr") or 0.0)
                if atr_v > 0 and len(bars) >= 30:
                    ctb_cfg = CtbConfig()
                    st = analyze_structure(bars[-140:], atr_v, ctb_cfg)
                    htf = htf_bias(bars[-140:], days, atr_v)
                    lvls = build_levels(bars[-140:], atr_v, htf, st, ctb_cfg)
                    risk_pts = abs(bars[-1].c - dec.stop)
                    wall = opposing_cluster_ahead(dec.side, bars[-1].c, risk_pts, lvls)
                    if st.regime == "CHOP":
                        ctb_block = f"CMV_NO_CHOP_WICK: market in CHOP ({st.detail})"
                    elif st.stage == "EXHAUSTION" and (
                        (st.regime == "TREND_UP" and dec.side == "LONG") or (st.regime == "TREND_DOWN" and dec.side == "SHORT")
                    ):
                        ctb_block = f"CMV_NO_CHOP_WICK: exhaustion in {dec.side} direction"
                    elif wall is not None:
                        ctb_block = f"CMV_NO_CHOP_WICK: opposing {wall.source} ({wall.touches} touches) at {wall.price:.1f}"
            if not ctb_block and os.getenv("CMV_DAY_TREND", "false").strip().lower() in ("1", "true", "yes", "on"):
                from core.day_trend import evaluate_day_trend

                atr_v = float(dec.context.get("atr") or 0.0)
                dt = evaluate_day_trend(bars, atr_v, days)
                expected = "UP" if dec.side == "LONG" else "DOWN"
                if dt.direction != expected:
                    ctb_block = f"CMV_DAY_TREND: {dec.side} requires DAY={expected} ({dt.detail})"
            if ctb_block:
                note = ctb_block
            else:
                allowed, d5_why = d5.gate("CMV", sym, dec.side, bar_end, self.journal)
                lots = min(dec.lots, CMV_MAX_LOTS) if CMV_MAX_LOTS > 0 else dec.lots
                if allowed:
                    stop_points = abs(bars[-1].c - dec.stop)
                    pos_ = paper_trader.open_position(redis_client=rc, journal=self.journal, symbol=sym, side=dec.side, ltp=ltp,
                                                      stop_points=stop_points, lots=lots, atr=float(dec.context["atr"]),
                                                      bar_ts=bar_ts, reason=dec.reason, context=dec.context,
                                                      target_atr=[] if body else cfg.target_levels())
                    note = f"opened {pos_.trade_id}" + (f" ({lots} of {dec.lots} lots: CMV_MAX_LOTS)" if lots < dec.lots else "")
                    try:
                        self.live_orders.try_auto_entry(
                            "CMV", side=dec.side, stop_loss=dec.stop,
                            tag=f"cmv_{bar_end:%H%M}", ltp_hint=ltp,
                        )
                    except Exception as exc:  # noqa: BLE001 - live/paper mirror error never stops paper book
                        logger.warning("Live/paper mirror auto-order (CMV) failed: %s", exc)
                else:
                    note = d5_why
        elif dec.action == "EXIT" and body:
            note = f"signal exit ignored (CMV_EXIT=body_swing): {dec.reason}"
        elif dec.action == "EXIT":
            for p in positions:
                paper_trader.close_position(redis_client=rc, journal=self.journal, pos=p, ltp=ltp, exit_reason="SIGNAL_EXIT",
                                            detail=dec.reason)
            try:
                self.live_orders.try_auto_close("CMV", reason="AUTO_CMV_EXIT", ltp_hint=ltp)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Live/paper mirror auto-close (CMV) failed: %s", exc)
            note = "closed"
        watch = dec.context.get("watch") or {}
        rec = {"event": "CMV_DECISION", "symbol": sym, "bar_start": bar_ts, "bar_end": bar_end.isoformat(),
               "action": dec.action, "side": dec.side, "reason": dec.reason, "lots": dec.lots, "stop": dec.stop,
               "ltp": ltp, "note": note, "looking_for": watch.get("summary"), **{k: dec.context.get(k) for k in (
                   "trend", "breakout", "strength", "daily", "spread", "curve", "curve_value", "curve_change",
                   "spread_method", "curve_mode", "atr", "sizing_reason")}}
        self.journal.record(rec)
        if self.ai.enabled:
            self.ai.submit(rec=rec, bars=bars, days=days, position=asdict(pos) if pos else None,
                           plan=self._ai_plan(dec, pos, bars[-1].c, watch), gem_position=self._gem_position(sym),
                           headlines=lambda: self.news_feed.context().to_journal().get("latest") or [])
        return {**rec, "watch": watch, "m1_expiry": str(pair.m1.expiry), "rolled": pair.rolled}

    def _gem_position(self, sym: str) -> dict[str, Any] | None:
        try:
            return self.gem.position_facts(sym)
        except Exception as exc:  # noqa: BLE001 - context only
            logger.warning("Gemini book position read failed: %s", exc)
            return None

    def _ai_position(self, p: Any) -> dict[str, Any]:
        side, entry, atr = p.side, float(p.entry_price), float(p.atr_at_entry or 0.0)
        sgn = 1 if side == "LONG" else -1
        targets = [round(entry + sgn * k * atr, 2) for k in self.cfg.target_levels()][int(p.targets_hit or 0):] if atr else []
        return {"trade_id": p.trade_id, "side": side, "entry": entry, "stop": float(p.stop_loss),
                "best": float(p.peak_price or entry), "lots": p.lots, "atr": atr, "targets": targets,
                "opened_at": str(p.opened_at)}

    def _ai_plan(self, dec: Any, pos: Any, close: float, watch: dict[str, Any]) -> dict[str, Any]:
        """CMV's own numbers for the AI to judge: stop and staged targets of a new or open trade, and the watch triggers."""
        plan: dict[str, Any] = {"looking_for": watch.get("summary"),
                                "buy_trigger": (watch.get("buy") or {}).get("trigger"),
                                "sell_trigger": (watch.get("sell") or {}).get("trigger")}
        if dec.action == "ENTER":
            sgn, entry, a = (1 if dec.side == "LONG" else -1), close, float(dec.context.get("atr") or 0)
            plan.update(entry=entry, stop=dec.stop, lots=dec.lots,
                        targets=[round(entry + sgn * k * a, 2) for k in self.cfg.target_levels()] if a else [])
        elif pos is not None:
            sgn = 1 if pos.side == "LONG" else -1
            plan.update(entry=pos.entry, stop=pos.stop, lots=pos.lots,
                        targets=[round(pos.entry + sgn * k * pos.atr, 2) for k in self.cfg.target_levels()][pos.targets_hit:]
                        if pos.atr else [])
        return plan

    def _chart_series(self, bars: list[Bar], spreads_by_start: dict[datetime, float], m1c: list[float], pair: CurvePair,
                      dec: Any, dsp: list[float]) -> dict[str, Any]:
        """Closed working bars with the momentum lines, the breakout range and the curve, for the dashboard chart."""
        from cmv import curve as curve_mod
        from cmv.bars import atr as atr_of

        cfg = self.cfg
        keep = 64
        closes = [b.c for b in bars]
        out_bars = []
        for i in range(max(0, len(bars) - keep), len(bars)):
            b = bars[i]
            ma_f = sum(closes[i - cfg.ma_fast + 1:i + 1]) / cfg.ma_fast if i + 1 >= cfg.ma_fast else None
            ma_s = sum(closes[i - cfg.ma_slow + 1:i + 1]) / cfg.ma_slow if i + 1 >= cfg.ma_slow else None
            prev = bars[max(0, i - cfg.breakout_n):i]
            out_bars.append({"t": int(b.start.timestamp()), "o": b.o, "h": b.h, "l": b.l, "c": b.c,
                             "ma_fast": round(ma_f, 2) if ma_f else None, "ma_slow": round(ma_s, 2) if ma_s else None,
                             "range_high": max(x.h for x in prev) if prev else None,
                             "range_low": min(x.l for x in prev) if prev else None,
                             "spread": spreads_by_start.get(b.start)})
        a = atr_of(bars, cfg.atr_len)
        sp = [spreads_by_start[b.start] for b in bars if b.start in spreads_by_start]
        vals = curve_mod.values(sp, m1c, pair.days_between, a, cfg, dsp) if sp else []
        val_by_start = dict(zip([b.start for b in bars if b.start in spreads_by_start], vals))
        for row, b in zip(out_bars, bars[max(0, len(bars) - keep):]):
            v = val_by_start.get(b.start)
            row["curve_value"] = round(v, 3) if v is not None else None
        level = cfg.z_level if cfg.spread_method == "zscore" else cfg.carry_band_atr
        return {"m1": pair.m1.tradingsymbol, "m2": pair.m2.tradingsymbol if pair.m2 else None,
                "timeframe_min": cfg.timeframe_min, "bars": out_bars, "curve_level": level,
                "spread_method": cfg.spread_method, "watch": dec.context.get("watch"), "decision": dec.action}

    def _track_forming(self, sym: str, ltp: float, now: datetime) -> None:
        """Display only (never used for decisions): OHLC of the bar in progress from the live prices this loop sees.
        The open is the first price seen in the bar, so after a restart mid-bar it is approximate."""
        step = self.cfg.timeframe_min * 60
        start = int(now.timestamp()) // step * step  # IST is UTC+5:30, a multiple of 15 min, so this matches Kite bars
        f = self._forming.get(sym)
        if not f or f["t"] != start:
            self._forming[sym] = {"t": start, "o": ltp, "h": ltp, "l": ltp, "c": ltp}
        else:
            f.update(h=max(f["h"], ltp), l=min(f["l"], ltp), c=ltp)

    def chart(self, sym: str) -> dict[str, Any]:
        """Chart data plus the live price/spread and today's trades (for markers). In memory; no Kite calls."""
        sym = normalize_base_symbol(sym)
        base = dict(self._chart.get(sym) or {})
        rep = self.state.last_reports.get(sym, {})
        base.update({"symbol": sym, "ltp": rep.get("ltp"), "live_spread": rep.get("live_spread"),
                     "updated_at": rep.get("timestamp"), "status": rep.get("status")})
        f = self._forming.get(sym)
        bars = base.get("bars") or []
        base["forming"] = dict(f) if f and (not bars or f["t"] > bars[-1]["t"]) else None
        rc = self.redis_client
        today = self._clock().astimezone(IST_TZ).date().isoformat()
        trades = []
        for t in rc.list_closed_trades(limit=50):
            if str(t.get("closed_at", "")).startswith(today) or str(t.get("opened_at", "")).startswith(today):
                trades.append({k: t.get(k) for k in ("side", "entry_price", "exit_price", "opened_at", "closed_at",
                                                     "exit_reason", "realized_pnl_inr")})
        base["trades"] = trades
        base["open"] = [{"side": p.side, "entry": float(p.entry_price), "stop": float(p.stop_loss),
                         "opened_at": p.opened_at, "lots": p.lots} for p in self._cmv_positions(sym)]
        return base

    # ------------------------------------------------------------------ loop
    async def run_single_cycle(self, *, force_alert: bool = False) -> dict[str, Any]:
        _ = force_alert  # kept for the API; the engine sends no alerts
        t0 = time.perf_counter()
        reports: dict[str, Any] = {}
        for sym in self.symbols:
            try:
                async with self.trade_lock:
                    reports[sym] = await self.evaluate_symbol(sym)
            except Exception as exc:  # noqa: BLE001
                logger.exception("cycle error for %s", sym)
                self.state.last_error = f"{sym}: {type(exc).__name__}: {exc}"
                reports[sym] = {"symbol": sym, "error": str(exc)}
        await asyncio.to_thread(self._flush)
        self.state.cycle_count += 1
        self.state.last_cycle_at = datetime.now(timezone.utc).isoformat()
        self.state.last_cycle_duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {"cycle_count": self.state.cycle_count, "executed_at": self.state.last_cycle_at,
                "duration_ms": self.state.last_cycle_duration_ms, "reports": reports}

    async def _monitoring_loop(self) -> None:
        logger.info("cmv engine started (symbols=%s, poll=%.1fs, config=%s)", self.symbols, self.poll_interval_seconds,
                    self.cfg.to_dict())
        self.journal.record({"event": "ENGINE_STARTED", "engine": "cmv", "config": self.cfg.to_dict(),
                             "max_risk_fraction": risk_limits.MAX_RISK_FRACTION,
                             "max_daily_loss_fraction": risk_limits.MAX_DAILY_LOSS_FRACTION})
        while not self._stop_event.is_set():
            await self.run_single_cycle()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_seconds)
            except asyncio.TimeoutError:
                continue
        await asyncio.to_thread(self._flush, True)

    def start_background_loop(self) -> asyncio.Task[None]:
        if self._task is not None and not self._task.done():
            return self._task
        self._stop_event = asyncio.Event()
        self.state.running = True
        self.state.started_at = datetime.now(timezone.utc).isoformat()
        self._task = asyncio.create_task(self._monitoring_loop(), name="mcx-cmv-engine")
        return self._task

    async def stop_background_loop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self.state.running = False

    def connection_status(self) -> dict[str, Any]:
        now = self._clock()
        return {**self.data_feed.session.snapshot(), "market_open": is_mcx_market_open(now),
                "respect_market_hours": self.respect_market_hours, "cycle_count": self.state.cycle_count,
                "websocket": self.stream.ws_state, "symbols": {s: self._symbol_connection(s, now) for s in self.symbols}}

    def _symbol_connection(self, sym: str, now: datetime) -> dict[str, Any]:
        """Per-symbol status plus tick_age_s, measured at read time so a stopped engine shows as stale.

        core/today.py and core/admin_status.py judge freshness from tick_age_s; without it they report
        "no fresh tick" even while live ticks arrive.
        """
        info = dict(self._connection.get(sym, {}))
        tick_dt = parse_timestamp(info.get("tick_ts"))
        info["tick_age_s"] = round((now - tick_dt).total_seconds(), 1) if tick_dt else None
        return info


async def _cli_main() -> None:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Run one cmv engine cycle")
    ap.parse_args()
    runner = LiveEngineRunner()
    print(await runner.run_single_cycle())


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(_cli_main())
