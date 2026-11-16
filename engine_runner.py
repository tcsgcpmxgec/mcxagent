"""Automated Live-Monitoring & Decision Support Engine Runner (`engine_runner.py`).

Implements an asynchronous background monitoring loop for Cloud Run (`asia-south1`)
anchored to the ₹20,000.00 capital baseline:
1. Periodically polls live ticks (`fetch_live_tick`) and 5-minute intraday candles
   (`fetch_intraday_candles`) from Zerodha Kite (`KiteDataFeed`). Live-only: no cached or seeded data.
   A freshness gate blocks every signal unless data is live Kite data and recent.
2. Updates Redis Memorystore tick buffers and marks open paper positions to market.
3. Computes vectorized quantitative metrics (`QuantEngine`: CPR compression, 14-period ATR,
   Volume Profile POC, and E >= 0.35R expectancy gate).
4. Invokes the Vertex AI RAG-grounded `DeterministicAuditCouncilOrchestrator`
   (`gemini-2.5-pro`, `temperature=0.0`, 4/4 unanimous consensus).
5. Dispatches interactive Telegram alerts (`dispatch_council_alert`) with
   ("✅ Execute via Broker", "❌ Dismiss") buttons when trade setups clear all gates.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import os
import time
from typing import Any, Final, Sequence

from agents.council_orchestrator import DeterministicAuditCouncilOrchestrator
from core.contracts import normalize_base_symbol
from core.feed import LiveFeed
from core.journal import DecisionJournal
from core.narrator import why_no_trade
from core.freshness import (
    STATUS_MARKET_CLOSED,
    STATUS_NO_LIVE_DATA,
    STATUS_OK,
    STATUS_SESSION_EXPIRED,
    check_freshness,
    interval_minutes,
    parse_timestamp,
)
from core import paper_trader
from core.events import MODE_NORMAL, event_state
from core.news import NewsFeed
from core.sessions import InsufficientHistoryError
from data_feed import KiteDataFeed, NoLiveDataError
from core import engine_config
from core.measured_prob import MeasuredRates
from quant_engine import QuantEngine
from rag_knowledge import MCXRAGKnowledgeBase
from services.redis_client import INITIAL_PAPER_CAPITAL_INR, MemorystoreRedisClient
from telegram_webhook import dispatch_council_alert

logger = logging.getLogger("mcxagent.engine_runner")

IST_TZ: Final[timezone] = timezone(timedelta(hours=5, minutes=30))
DEFAULT_MONITORED_SYMBOLS: Final[tuple[str, ...]] = ("CRUDEOIL", "CRUDEOILM")
DEFAULT_POLL_INTERVAL_SECONDS: Final[float] = float(
    os.getenv("ENGINE_POLL_INTERVAL_SECONDS", "60.0")
)


STATUS_INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
# ASSUMPTION: flatten paper positions at 23:15 IST (MCX closes 23:30 or 23:55 depending on US DST).
FLATTEN_AT_IST_MINUTES = int(os.getenv("FLATTEN_AT_IST_MINUTES", str(23 * 60 + 15)))
EVENT_POLL_SECONDS = float(os.getenv("EVENT_POLL_SECONDS", "15"))  # faster evaluation during EIA/event windows
POSITION_POLL_SECONDS = float(os.getenv("POSITION_POLL_SECONDS", "5"))
PAPER_AUTO_TRADE = os.getenv("PAPER_AUTO_TRADE", "true").strip().lower() in ("1", "true", "yes", "on")


def _default_journal() -> DecisionJournal:
    bucket = (os.getenv("GCS_HISTORICAL_BUCKET") or "").strip()
    if not bucket or os.getenv("APP_ENV", "production").lower() == "test":
        return DecisionJournal()  # disabled
    return DecisionJournal.for_bucket(bucket, os.getenv("GCP_PROJECT_ID") or None)


def is_mcx_market_open(now_utc: datetime | None = None) -> bool:
    """Return True if current IST time falls within MCX Crude Oil trading hours (Mon-Fri, 09:00-23:55 IST)."""
    dt_utc = now_utc or datetime.now(timezone.utc)
    dt_ist = dt_utc.astimezone(IST_TZ)
    if dt_ist.weekday() >= 5:  # Saturday (5) or Sunday (6)
        return False
    minutes_of_day = dt_ist.hour * 60 + dt_ist.minute
    return (9 * 60) <= minutes_of_day <= (23 * 60 + 55)


@dataclass(slots=True)
class LiveData:
    """Result of the live-data gates. `ok` is False whenever no signal may be produced."""

    ok: bool
    status: str
    reason: str = ""
    tick: dict[str, Any] | None = None
    ltp: float = 0.0
    tick_source: str = "NONE"
    tick_ts: Any = None
    candle_df: Any = None
    candle_source: str = "NONE"
    last_candle_ts: Any = None


VIEW_KEYS: Final[tuple[str, ...]] = (
    "regime", "trend_bias", "signal", "atr_14", "poc_price", "stop_loss", "target_price", "reward_to_risk_ratio",
    "win_probability", "expectancy_r", "passes_expectancy_gate", "nearest_support", "nearest_support_kind",
    "nearest_resistance", "nearest_resistance_kind", "volatility_state", "volatility_ratio", "plan_source", "plan_rejection",
    "trend_detail", "probability_basis", "candidate_plans", "candle_close_pos", "pa_bullish", "pa_bearish", "range_setup", "reversal_setup", "mtf_reason", "mtf_expected", "mtf_atr15", "hour_outlook",
)


@dataclass(slots=True)
class SymbolCycleReport:
    """Telemetry report for a single symbol evaluation in a monitoring cycle."""

    symbol: str
    timestamp: str
    ltp: float
    tick_source: str
    candle_source: str
    atr_14: float
    cpr_width_pct: float
    cpr_is_compressed: bool
    poc_price: float
    expectancy_r: float
    passes_quant_gate: bool
    council_decision: str
    unanimous_consensus: bool
    votes_for_approve: int
    total_agents: int
    direction: str
    telegram_dispatched: bool
    telegram_signal_id: str | None = None
    rationale: str = ""
    auto_closed_trades: list[str] = field(default_factory=list)
    status: str = "OK"
    status_reason: str = ""
    view: dict[str, Any] = field(default_factory=dict)  # what the engine sees now (levels, plan, why no trade)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def blocked(
        cls,
        symbol: str,
        status: str,
        reason: str,
        *,
        ltp: float = 0.0,
        tick_source: str = "NONE",
        candle_source: str = "NONE",
    ) -> "SymbolCycleReport":
        """A cycle that produced no signal because data was missing, stale or the market was closed."""
        return cls(
            symbol=symbol,
            timestamp=datetime.now(timezone.utc).isoformat(),
            ltp=ltp,
            tick_source=tick_source,
            candle_source=candle_source,
            atr_14=0.0,
            cpr_width_pct=0.0,
            cpr_is_compressed=False,
            poc_price=0.0,
            expectancy_r=0.0,
            passes_quant_gate=False,
            council_decision="NO_DECISION",
            unanimous_consensus=False,
            votes_for_approve=0,
            total_agents=0,
            direction="NO_TRADE",
            telegram_dispatched=False,
            rationale=reason,
            status=status,
            status_reason=reason,
        )


@dataclass(slots=True)
class EngineRunnerState:
    """Live state of the background `LiveEngineRunner` daemon."""

    running: bool = False
    cycle_count: int = 0
    started_at: str | None = None
    last_cycle_at: str | None = None
    last_cycle_duration_ms: float = 0.0
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    monitored_symbols: list[str] = field(
        default_factory=lambda: list(DEFAULT_MONITORED_SYMBOLS)
    )
    alerts_dispatched_count: int = 0
    last_reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LiveEngineRunner:
    """Asynchronous background monitoring loop orchestrating Kite feed, Quant, RAG Council, and Telegram."""

    def __init__(
        self,
        *,
        symbols: Sequence[str] = DEFAULT_MONITORED_SYMBOLS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        interval: str = "5minute",
        project_id: str | None = None,
        location: str = "asia-south1",
        data_feed: KiteDataFeed | None = None,
        redis_client: MemorystoreRedisClient | None = None,
        council_orchestrator: DeterministicAuditCouncilOrchestrator | None = None,
        dispatch_alerts: bool | None = None,
        journal: DecisionJournal | None = None,
        respect_market_hours: bool | None = None,
        clock: Any | None = None,
    ) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.project_id = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "mcx01-514711"
        )
        self.location = location
        self.symbols = [normalize_base_symbol(s) for s in symbols]
        self.poll_interval_seconds = max(float(poll_interval_seconds), 1.0)
        self.interval = interval
        # Telegram alerts stay OFF by default: win probability is still a fixed rule, not a measured value.
        # Set ENGINE_ALERTS_ENABLED=true to turn them on. Decisions are journaled either way.
        self.dispatch_alerts = (
            dispatch_alerts
            if dispatch_alerts is not None
            else os.getenv("ENGINE_ALERTS_ENABLED", "false").lower() in ("1", "true", "yes")
        )
        self.journal = journal or _default_journal()
        self.respect_market_hours = (
            respect_market_hours
            if respect_market_hours is not None
            else os.getenv("RESPECT_MCX_MARKET_HOURS", "true").lower() in ("1", "true", "yes")
        )

        self.data_feed = data_feed or KiteDataFeed(project_id=self.project_id)
        self.redis_client = redis_client or MemorystoreRedisClient()
        self.redis_client.initialize_paper_ledger(force_reset=False)

        if council_orchestrator is not None:
            self.council = council_orchestrator
        else:
            rag_kb = MCXRAGKnowledgeBase(
                project_id=self.project_id,
                location=self.location,
            )
            self.council = DeterministicAuditCouncilOrchestrator(
                rag_knowledge=rag_kb,
                project_id=self.project_id,
                location=self.location,
            )

        self.state = EngineRunnerState(
            running=False,
            poll_interval_seconds=self.poll_interval_seconds,
            monitored_symbols=list(self.symbols),
        )
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        # Deduplication key: symbol -> last alerted (latest_timestamp, direction)
        self._last_alerted_bar: dict[str, tuple[str, str]] = {}
        self._last_paper_bar: dict[str, str] = {}
        self.news_feed = NewsFeed()
        self.feed = LiveFeed(clock=lambda: self._clock().astimezone(IST_TZ))
        self.journal.add_listener(self.feed.on_journal)
        # Last observed connection facts per symbol (read by /api/connection/status; no network calls).
        self._connection: dict[str, dict[str, Any]] = {}

    def _record_blocked(
        self,
        symbol: str,
        status: str,
        reason: str,
        *,
        ltp: float = 0.0,
        tick_source: str = "NONE",
        candle_source: str = "NONE",
        tick_ts: Any = None,
        last_candle_ts: Any = None,
    ) -> SymbolCycleReport:
        """Record a no-signal cycle. WARNING for data problems; closed market is routine (INFO)."""
        level = logging.INFO if status == STATUS_MARKET_CLOSED else logging.WARNING
        logger.log(level, "No signal for %s: %s (%s)", symbol, status, reason)
        conn = self._connection.setdefault(symbol, {})
        conn.update(
            {
                "status": status,
                "status_reason": reason,
                "tick_source": tick_source,
                "candle_source": candle_source,
            }
        )
        if tick_ts is not None:
            conn["tick_ts"] = str(tick_ts)
        if last_candle_ts is not None:
            conn["last_candle_ts"] = str(last_candle_ts)
        report = SymbolCycleReport.blocked(
            symbol, status, reason, ltp=round(ltp, 2), tick_source=tick_source, candle_source=candle_source
        )
        self.state.last_reports[symbol] = report.to_dict()
        self.journal.record({"event": "CYCLE_BLOCKED", "symbol": symbol, "status": status, "reason": reason,
                             "ltp": round(ltp, 2), "tick_ts": tick_ts, "last_candle_ts": last_candle_ts})
        return report

    def connection_status(self) -> dict[str, Any]:
        """Connection health from the last cycle. Makes no network calls and exposes no secrets."""
        now = self._clock()
        symbols: dict[str, Any] = {}
        for sym in self.symbols:
            info = dict(self._connection.get(sym, {}))
            tick_dt = parse_timestamp(info.get("tick_ts"))
            info["tick_age_s"] = round((now - tick_dt).total_seconds(), 1) if tick_dt else None
            contract = (getattr(self.data_feed, "_cached_mcx_contracts", {}) or {}).get(sym)
            if contract:
                info["active_contract"] = contract.get("tradingsymbol")
                info["expiry"] = contract.get("expiry")
                info["days_to_expiry"] = contract.get("days_to_expiry")
            symbols[sym] = info
        return {
            **self.data_feed.session.snapshot(),
            "market_open": is_mcx_market_open(now),
            "respect_market_hours": self.respect_market_hours,
            "cycle_count": self.state.cycle_count,
            "symbols": symbols,
        }

    async def acquire_live_data(self, base_symbol: str) -> "LiveData":
        """Run every gate (market hours, session, live tick, live candles, freshness). Fails closed.

        Used by the engine loop AND the manual audit endpoint so both obey the same rules.
        """
        now = self._clock()
        if self.respect_market_hours and not is_mcx_market_open(now):
            return LiveData(False, STATUS_MARKET_CLOSED, "outside MCX trading hours")
        session = self.data_feed.session
        if not session.is_active:
            return LiveData(
                False,
                STATUS_SESSION_EXPIRED,
                f"Kite session is {session.state.value}; log in again to resume signals",
            )
        try:
            raw_tick = await asyncio.to_thread(self.data_feed.fetch_live_tick, base_symbol)
        except NoLiveDataError as exc:
            return LiveData(False, STATUS_NO_LIVE_DATA, str(exc))
        tick: dict[str, Any] = (
            raw_tick.to_dict() if hasattr(raw_tick, "to_dict") and callable(raw_tick.to_dict) else dict(raw_tick)
        )
        ltp = float(tick.get("ltp", tick.get("last_price", 0.0)))
        tick_source = str(tick.get("source", "UNKNOWN"))
        tick_ts = tick.get("timestamp")
        try:
            candle_df = await asyncio.to_thread(
                self.data_feed.fetch_intraday_candles, base_symbol, interval=self.interval
            )
        except NoLiveDataError as exc:
            return LiveData(
                False, STATUS_NO_LIVE_DATA, str(exc), tick=tick, ltp=ltp, tick_source=tick_source, tick_ts=tick_ts
            )
        candle_source = self.data_feed.last_data_source
        last_candle_ts = None
        if not candle_df.empty:
            last_candle_ts = candle_df.to_dict(orient="records")[-1].get("timestamp")
        fresh = check_freshness(
            tick_ts=tick_ts,
            tick_source=tick_source,
            last_candle_ts=last_candle_ts,
            candle_source=candle_source,
            interval=self.interval,
            now=now,
        )
        self._connection[base_symbol] = {
            "tick_source": tick_source,
            "candle_source": candle_source,
            "tick_ts": str(tick_ts) if tick_ts else None,
            "last_candle_ts": str(last_candle_ts) if last_candle_ts is not None else None,
            "status": fresh.status,
            "status_reason": fresh.reason,
        }
        return LiveData(
            fresh.ok,
            fresh.status,
            fresh.reason,
            tick=tick,
            ltp=ltp,
            tick_source=tick_source,
            tick_ts=tick_ts,
            candle_df=candle_df,
            candle_source=candle_source,
            last_candle_ts=last_candle_ts,
        )

    async def evaluate_symbol(
        self,
        symbol: str,
        *,
        force_alert: bool = False,
    ) -> SymbolCycleReport:
        """Poll live tick & intraday candles for `symbol`, run Quant + Council Audit, and alert on 4/4 approval."""
        base_symbol = normalize_base_symbol(symbol)

        live = await self.acquire_live_data(base_symbol)
        if not live.ok:
            return self._record_blocked(
                base_symbol,
                live.status,
                live.reason,
                ltp=live.ltp,
                tick_source=live.tick_source,
                candle_source=live.candle_source,
                tick_ts=live.tick_ts,
                last_candle_ts=live.last_candle_ts,
            )
        tick, ltp, tick_source, tick_ts = live.tick, live.ltp, live.tick_source, live.tick_ts
        candle_df, candle_source = live.candle_df, live.candle_source

        auto_closed_ids: list[str] = []
        try:
            self.redis_client.buffer_tick(
                symbol=base_symbol,
                ltp=ltp,
                volume=int(tick.get("volume", 0)),
                open_interest=int(tick.get("oi", 0)),
            )
            self.redis_client.update_mark_to_market(symbol=base_symbol, current_price=ltp)
            auto_closed_ids = paper_trader.close_triggered(
                redis_client=self.redis_client, journal=self.journal, symbol=base_symbol, ltp=ltp,
            )
            now_ist = self._clock().astimezone(IST_TZ)
            if now_ist.hour * 60 + now_ist.minute >= FLATTEN_AT_IST_MINUTES:
                auto_closed_ids += paper_trader.flatten_all(
                    redis_client=self.redis_client, journal=self.journal, symbol=base_symbol,
                    ltp=ltp, reason="END_OF_DAY_FLATTEN",
                )
        except Exception as exc:
            logger.warning("Redis tick/MTM update failed for %s: %s", base_symbol, exc)

        quant = QuantEngine(symbol=base_symbol)
        try:
            quant.rates = MeasuredRates.from_closed_trades(
                [t if isinstance(t, dict) else t.to_dict() for t in self.redis_client.list_closed_trades(limit=500)],
                min_trades=engine_config.get().min_trades_for_prob,
            )
        except Exception as exc:  # measured rates are optional; without them the gate uses pass/fail rules
            logger.warning("Could not load measured win rates: %s", exc)
        try:
            snapshot = await asyncio.to_thread(
                quant.evaluate_frame,
                candle_df,
                symbol=base_symbol,
                now=self._clock(),
                interval_minutes=interval_minutes(self.interval),
            )
        except InsufficientHistoryError as exc:
            return self._record_blocked(
                base_symbol, STATUS_INSUFFICIENT_HISTORY, str(exc),
                ltp=ltp, tick_source=tick_source, candle_source=candle_source, tick_ts=tick_ts,
            )
        quant_metrics = snapshot.to_dict()
        news = await asyncio.to_thread(self.news_feed.context)
        quant_metrics["news_status"] = news.status
        quant_metrics["news_veto_reason"] = news.veto_reason

        # 3. Query live compounding equity (Initial Baseline + Realized P&L + Unrealized MTM P&L) and run DeterministicAuditCouncilOrchestrator
        portfolio = self.redis_client.get_portfolio_summary()
        current_equity = float(
            portfolio.get("current_equity_inr", float(INITIAL_PAPER_CAPITAL_INR))
        )

        audit_result = await asyncio.to_thread(
            self.council.audit,
            quant_metrics,
            symbol=base_symbol,
            current_equity_inr=current_equity,
            capital_inr=current_equity,
        )

        approved = bool(audit_result.get("approved", False))
        unanimous = bool(audit_result.get("unanimous_consensus", False))
        decision = str(audit_result.get("decision", "REJECT"))
        direction = str(audit_result.get("direction", "NO_TRADE"))
        bar_ts = str(quant_metrics.get("latest_timestamp", ""))

        # 3b. Paper-trade every rule signal automatically (measurement); tag whether the council agreed.
        paper_note = ""
        if PAPER_AUTO_TRADE and self._last_paper_bar.get(base_symbol) != bar_ts:
            now_ist = self._clock().astimezone(IST_TZ)
            if now_ist.hour * 60 + now_ist.minute < FLATTEN_AT_IST_MINUTES - 5:
                try:
                    flipped = paper_trader.close_on_opposite_signal(
                        redis_client=self.redis_client, journal=self.journal, symbol=base_symbol,
                        quant=quant_metrics, ltp=ltp,
                    )
                    auto_closed_ids += flipped
                    pd_ = paper_trader.try_open(
                        redis_client=self.redis_client, journal=self.journal, quant=quant_metrics,
                        ltp=ltp, now=self._clock(), symbol=base_symbol, bar_ts=bar_ts, council=audit_result,
                    )
                    paper_note = pd_.reason
                    if pd_.opened:
                        self._last_paper_bar[base_symbol] = bar_ts
                except Exception as exc:
                    paper_note = f"paper trade error: {type(exc).__name__}"
                    logger.warning("Paper trade failed for %s: %s", base_symbol, exc)

        # 4. Dispatch Telegram alert if all gates pass (and bar has not already been alerted across instances)
        telegram_dispatched = False
        telegram_signal_id: str | None = None
        dedup_key = (bar_ts, direction)

        if (
            self.dispatch_alerts
            and approved
            and unanimous
            and decision == "APPROVE"
            and (
                force_alert
                or (
                    self._last_alerted_bar.get(base_symbol) != dedup_key
                    and self.redis_client.acquire_alert_dedup_lock(base_symbol, bar_ts, direction)
                )
            )
        ):
            alert_res = await dispatch_council_alert(
                audit_result,
                quant_metrics,
                redis_client=self.redis_client,
            )
            telegram_dispatched = True
            telegram_signal_id = str(alert_res.get("signal_id", ""))
            self._last_alerted_bar[base_symbol] = dedup_key
            self.state.alerts_dispatched_count += 1

        report = SymbolCycleReport(
            symbol=base_symbol,
            timestamp=bar_ts or datetime.now(timezone.utc).isoformat(),
            ltp=round(ltp, 2),
            tick_source=tick_source,
            candle_source=candle_source,
            atr_14=float(quant_metrics.get("atr_14", 0.0)),
            cpr_width_pct=float(quant_metrics.get("cpr_width_pct", 0.0)),
            cpr_is_compressed=bool(quant_metrics.get("cpr_is_compressed", False)),
            poc_price=float(quant_metrics.get("poc_price", 0.0)),
            expectancy_r=float(quant_metrics.get("expectancy_r", 0.0)),
            passes_quant_gate=bool(quant_metrics.get("passes_expectancy_gate", False)),
            council_decision=decision,
            unanimous_consensus=unanimous,
            votes_for_approve=int(audit_result.get("votes_for_approve", 0)),
            total_agents=int(audit_result.get("total_agents", 4)),
            direction=direction,
            telegram_dispatched=telegram_dispatched,
            telegram_signal_id=telegram_signal_id,
            rationale=str(audit_result.get("summary_rationale", "")),
            auto_closed_trades=auto_closed_ids,
        )
        report.view = {
            **{k: quant_metrics.get(k) for k in VIEW_KEYS},
            "paper_note": paper_note,
            "event_mode": event_state(self._clock()).mode,
            "news_flag": quant_metrics.get("news_veto_reason"),
        }
        self.state.last_reports[base_symbol] = report.to_dict()
        try:
            self.feed.observe(base_symbol, ltp=ltp, view=report.view,
                              why=why_no_trade(view=report.view, direction=direction))
        except Exception as exc:  # noqa: BLE001 - the feed must never stop trading
            logger.warning("Live feed observe failed for %s: %s", base_symbol, exc)
        self.journal.record(
            {
                "event": "CYCLE_EVALUATED",
                "symbol": base_symbol,
                "status": "OK",
                "ltp": round(ltp, 2),
                "tick_ts": tick_ts,
                "last_candle_ts": live.last_candle_ts,
                "bar_ts": bar_ts,
                "paper_note": paper_note,
                "event_mode": event_state(self._clock()).mode,
                "news": news.to_journal(),
                "quant": {
                    k: quant_metrics.get(k)
                    for k in (
                        "regime", "trend_bias", "signal", "atr_14", "cpr_width_pct", "cpr_is_compressed",
                        "poc_price", "entry_price", "stop_loss", "target_price", "reward_to_risk_ratio",
                        "win_probability", "expectancy_r", "passes_expectancy_gate",
                        "nearest_support", "nearest_support_kind", "nearest_resistance",
                        "nearest_resistance_kind", "volatility_state", "volatility_ratio",
                        "plan_source", "plan_rejection", "baseline_stop_loss",
                        "baseline_target_price", "baseline_reward_risk",
                        "trend_detail", "probability_basis", "candidate_plans",
                        "candle_close_pos", "candle_upper_wick_pct", "candle_lower_wick_pct", "pa_bullish", "pa_bearish", "range_setup", "reversal_setup", "mtf_reason", "mtf_expected", "mtf_atr15", "hour_outlook",
                    )
                },
                "agents": {
                    k: {"vote": (audit_result.get(k) or {}).get("vote"),
                        "rationale": str((audit_result.get(k) or {}).get("rationale", ""))[:240]}
                    for k in ("quant_audit", "risk_audit", "macro_audit", "execution_audit")
                },
                "council": {
                    "decision": decision,
                    "direction": direction,
                    "approved": approved,
                    "votes_for_approve": int(audit_result.get("votes_for_approve", 0)),
                    "rationale": str(audit_result.get("summary_rationale", ""))[:600],
                },
                "alert_sent": telegram_dispatched,
                "alerts_enabled": self.dispatch_alerts,
                "would_alert": bool(approved and unanimous and decision == "APPROVE"),
                "auto_closed_trades": auto_closed_ids,
            }
        )
        return report

    async def run_single_cycle(self, *, force_alert: bool = False) -> dict[str, Any]:
        """Execute one complete monitoring pass across all configured MCX Crude symbols."""
        t0 = time.perf_counter()
        reports: dict[str, dict[str, Any]] = {}

        for sym in self.symbols:
            try:
                rep = await self.evaluate_symbol(sym, force_alert=force_alert)
                reports[sym] = rep.to_dict()
            except Exception as exc:
                logger.exception("Engine cycle error for symbol %s: %s", sym, exc)
                self.state.last_error = f"{sym}: {exc}"
                reports[sym] = {"symbol": sym, "error": str(exc)}

        await asyncio.to_thread(self.journal.flush)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self.state.cycle_count += 1
        self.state.last_cycle_at = datetime.now(timezone.utc).isoformat()
        self.state.last_cycle_duration_ms = elapsed_ms

        return {
            "cycle_count": self.state.cycle_count,
            "executed_at": self.state.last_cycle_at,
            "duration_ms": elapsed_ms,
            "alerts_dispatched_count": self.state.alerts_dispatched_count,
            "reports": reports,
        }

    async def _monitoring_loop(self) -> None:
        """Continuous background monitoring loop."""
        logger.info(
            "LiveEngineRunner started (symbols=%s, poll_interval=%.1fs, respect_market_hours=%s).",
            self.symbols,
            self.poll_interval_seconds,
            self.respect_market_hours,
        )
        while not self._stop_event.is_set():
            if not self.respect_market_hours or is_mcx_market_open():
                await self.run_single_cycle(force_alert=False)
            else:
                logger.debug("Outside MCX trading hours (09:00-23:55 IST Mon-Fri); skipping background poll.")
            wait_s = self.poll_interval_seconds
            if event_state(self._clock()).mode != MODE_NORMAL:
                wait_s = min(wait_s, EVENT_POLL_SECONDS)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=wait_s,
                )
            except asyncio.TimeoutError:
                continue

        logger.info("LiveEngineRunner stopped cleanly.")

    async def monitor_open_positions(self) -> int:
        """Fast path: live price -> hard exits and trade management for open positions only (no candles)."""
        positions = self.redis_client.list_open_positions()
        if not positions:
            return 0
        if not self.data_feed.session.is_active:
            return 0
        now = self._clock()
        news = await asyncio.to_thread(self.news_feed.context)
        handled = 0
        for sym in sorted({p.symbol for p in positions}):
            try:
                raw = await asyncio.to_thread(self.data_feed.fetch_live_tick, sym)
            except NoLiveDataError as exc:
                self.journal.record({"event": "MONITOR_NO_TICK", "symbol": sym, "reason": str(exc)})
                continue
            tick = raw.to_dict() if hasattr(raw, "to_dict") and callable(raw.to_dict) else dict(raw)
            ltp = float(tick.get("ltp", tick.get("last_price", 0.0)))
            ts = parse_timestamp(tick.get("timestamp"))
            if ltp <= 0 or ts is None or (now - ts).total_seconds() > 90:
                self.journal.record({"event": "MONITOR_STALE_TICK", "symbol": sym, "ltp": ltp})
                continue
            paper_trader.manage_open(
                redis_client=self.redis_client, journal=self.journal, symbol=sym, ltp=ltp, now=now,
                news_veto_reason=news.veto_reason,
            )
            now_ist = now.astimezone(IST_TZ)
            if now_ist.hour * 60 + now_ist.minute >= FLATTEN_AT_IST_MINUTES:
                paper_trader.flatten_all(redis_client=self.redis_client, journal=self.journal,
                                         symbol=sym, ltp=ltp, reason="END_OF_DAY_FLATTEN")
            handled += 1
        return handled

    async def _position_monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if not self.respect_market_hours or is_mcx_market_open():
                    await self.monitor_open_positions()
            except Exception as exc:  # the monitor must never die
                logger.warning("Position monitor error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=POSITION_POLL_SECONDS)
            except asyncio.TimeoutError:
                continue

    def start_background_loop(self) -> asyncio.Task[None]:
        """Start the non-blocking background monitoring loop inside the running event loop."""
        if self._task is not None and not self._task.done():
            return self._task

        self._stop_event.clear()
        self.state.running = True
        self.state.started_at = datetime.now(timezone.utc).isoformat()
        self._task = asyncio.create_task(self._monitoring_loop(), name="mcx-live-engine-runner")
        self._monitor_task = asyncio.create_task(self._position_monitor_loop(), name="mcx-position-monitor")
        return self._task

    async def stop_background_loop(self) -> None:
        """Signal the background monitoring loop to stop and await completion."""
        self.state.running = False
        self._stop_event.set()
        mt = getattr(self, "_monitor_task", None)
        if mt is not None and not mt.done():
            mt.cancel()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None


async def _cli_main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(
        description="MCX Crude Oil Automated Live-Monitoring & Decision Support Engine Runner"
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=list(DEFAULT_MONITORED_SYMBOLS),
        help="MCX symbols to monitor (default: CRUDEOIL CRUDEOILM)",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help="Polling interval in seconds (default: 60)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single monitoring cycle and exit.",
    )
    args = parser.parse_args()

    runner = LiveEngineRunner(
        symbols=args.symbols,
        poll_interval_seconds=args.interval_seconds,
    )
    if args.once:
        summary = await runner.run_single_cycle(force_alert=True)
        import json

        print(json.dumps(summary, indent=2))
        return

    task = runner.start_background_loop()
    try:
        await task
    except KeyboardInterrupt:
        await runner.stop_background_loop()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(_cli_main())
