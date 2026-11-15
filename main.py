"""Asynchronous FastAPI application optimized for GCP Cloud Run (asia-south1 / Mumbai).

Provides:
- Interactive Dark-Mode Web UI Console Dashboard (`GET /` & `GET /dashboard`)
- Live Dashboard Telemetry API (`GET /api/v1/dashboard/state`)
- Google Cloud Pub/Sub push subscriber endpoint (`POST /pubsub/candles`)
- Telegram Webhook endpoint (`POST /telegram/webhook`)
- Pre-Market (08:45 AM IST) & Post-Market (11:30 PM IST) Cloud Scheduler endpoints
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Final

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from agents.council_orchestrator import (
    DeterministicAuditCouncilOrchestrator,
    MultiAgentCouncilOrchestrator,
)
from broker_executor import BrokerExecutor, get_broker_executor
from core.config import AppConfig, get_config
from core.contracts import normalize_base_symbol
from core.telemetry import get_recent_telemetry_events, log_structured_event
from core.admin_auth import configured_admin_key, require_admin_key
from core.freshness import interval_minutes
from core.sessions import InsufficientHistoryError
from core.history_loader import backfill, stored_report
from core.history_probe import run_history_probe
from core import daily_jobs, global_markets
from core.freshness import IST_TZ
from core.history_store import HistoryStore, history_key
from data_feed import CandleFrame, KiteDataFeed, NoLiveDataError
from engine.advanced_analyzer import AdvancedMarketAnalyzer, TradeSetupEvaluation
from engine.ai_council import InstitutionalAICouncil, RiskVerificationPayload
from engine_runner import LiveEngineRunner
from quant_engine import QuantEngine
from rag_knowledge import MCXRAGKnowledgeBase, query_knowledge_base
from services.firestore_logger import FirestoreBigQueryLogger
from services.market_routines import MarketLifecycleRoutineService
from services.redis_client import MemorystoreRedisClient
from services.telegram_bot import TelegramSignalBot
from telegram_webhook import (
    dispatch_council_alert,
    get_telegram_controller,
    router as telegram_webhook_router,
)

logger = logging.getLogger("mcxagent.main")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

GCP_REGION: Final[str] = os.getenv("GCP_REGION", "asia-south1")
TEMPLATES_DIR: Final[Path] = Path(__file__).resolve().parent / "templates"


class PubSubMessage(BaseModel):
    """Google Cloud Pub/Sub push message payload."""

    data: str | None = Field(default=None, description="Base64-encoded JSON message body.")
    attributes: dict[str, str] = Field(default_factory=dict)
    messageId: str | None = None
    publishTime: str | None = None


class PubSubEnvelope(BaseModel):
    """Google Cloud Pub/Sub push request envelope."""

    message: PubSubMessage | None = None
    subscription: str | None = None
    symbol: str | None = None
    candles: list[dict[str, Any]] | list[list[float]] | None = None
    entry_price: float | None = None
    stop_loss: float | None = None
    target_price: float | None = None
    win_probability: float | None = None
    derivatives_context: dict[str, Any] | None = None
    macro_context: dict[str, Any] | None = None
    sentiment_context: dict[str, Any] | None = None


class RuntimeServices:
    """Container for initialized Cloud Run singleton clients and live UI telemetry."""

    def __init__(self) -> None:
        self.config: AppConfig | None = None
        self.redis_client: MemorystoreRedisClient | None = None
        self.telemetry_logger: FirestoreBigQueryLogger | None = None
        self.ai_council: InstitutionalAICouncil | None = None
        self.council_orchestrator: DeterministicAuditCouncilOrchestrator | None = None
        self.broker_executor: BrokerExecutor | None = None
        self.telegram_bot: TelegramSignalBot | None = None
        self.market_routines: MarketLifecycleRoutineService | None = None
        self.engine_runner: LiveEngineRunner | None = None
        self.analyzers: dict[str, AdvancedMarketAnalyzer] = {
            "CRUDEOIL": AdvancedMarketAnalyzer(symbol="CRUDEOIL"),
            "CRUDEOILM": AdvancedMarketAnalyzer(symbol="CRUDEOILM"),
        }
        self.recent_verdicts: deque[dict[str, Any]] = deque(maxlen=25)
        self.started_at: str = datetime.now(timezone.utc).isoformat()

    def get_analyzer(self, symbol: str) -> AdvancedMarketAnalyzer:
        base = normalize_base_symbol(symbol)
        if base not in self.analyzers:
            self.analyzers[base] = AdvancedMarketAnalyzer(symbol=base)
        return self.analyzers[base]


runtime = RuntimeServices()


def _initialize_cold_start_services() -> None:
    """Initialize Secret Manager config, Memorystore client, AI Council, BrokerExecutor, Telegram bot, and routines."""
    project_id = (
        os.getenv("GCP_PROJECT_ID")
        or os.getenv("GOOGLE_CLOUD_PROJECT")
        or "mcx01-514711"
    )
    try:
        runtime.config = get_config(project_id=project_id, allow_env_fallback=True)
        gemini_key = runtime.config.gemini_api_key
        tg_token = runtime.config.telegram_bot_token
        tg_chat_id = runtime.config.telegram_chat_id
    except Exception as exc:
        logger.warning(
            "Cold-start Secret Manager lookup skipped or fell back (%s); using environment variables.",
            exc,
        )
        gemini_key = os.getenv("GEMINI_API_KEY")
        tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "")

    runtime.redis_client = MemorystoreRedisClient()
    runtime.redis_client.initialize_paper_ledger(force_reset=False)
    runtime.telemetry_logger = FirestoreBigQueryLogger(project_id=project_id)
    runtime.broker_executor = get_broker_executor(redis_client=runtime.redis_client)
    runtime.ai_council = InstitutionalAICouncil(api_key=gemini_key)
    rag_kb = MCXRAGKnowledgeBase(project_id=project_id, location=GCP_REGION)
    runtime.council_orchestrator = DeterministicAuditCouncilOrchestrator(
        rag_knowledge=rag_kb,
        project_id=project_id,
        location=GCP_REGION,
        api_key=gemini_key,
    )
    runtime.telegram_bot = TelegramSignalBot(
        bot_token=tg_token,
        default_chat_id=tg_chat_id,
        redis_client=runtime.redis_client,
    )
    get_telegram_controller(
        redis_client=runtime.redis_client,
        broker_executor=runtime.broker_executor,
        telemetry_logger=runtime.telemetry_logger,
    )
    runtime.market_routines = MarketLifecycleRoutineService(
        redis_client=runtime.redis_client,
        telemetry_logger=runtime.telemetry_logger,
        config=runtime.config,
    )
    runtime.engine_runner = LiveEngineRunner(
        project_id=project_id,
        location=GCP_REGION,
        redis_client=runtime.redis_client,
        council_orchestrator=runtime.council_orchestrator,
    )
    _wire_kite_expiry_alert()


def _wire_kite_expiry_alert() -> None:
    """Send the one-time 'Kite session expired' alert through the Telegram bot."""
    runner, bot = runtime.engine_runner, runtime.telegram_bot
    if runner is None or bot is None or not getattr(bot, "default_chat_id", ""):
        return

    def _alert(message: str) -> None:
        bot._post_telegram_api("sendMessage", {"chat_id": bot.default_chat_id, "text": message})

    runner.data_feed.session.alert_fn = _alert


def _ensure_redis_client() -> MemorystoreRedisClient:
    if runtime.redis_client is None:
        runtime.redis_client = MemorystoreRedisClient()
        runtime.redis_client.initialize_paper_ledger(force_reset=False)
    if runtime.broker_executor is None:
        runtime.broker_executor = get_broker_executor(redis_client=runtime.redis_client)
    get_telegram_controller(
        redis_client=runtime.redis_client,
        broker_executor=runtime.broker_executor,
        telemetry_logger=runtime.telemetry_logger,
    )
    return runtime.redis_client


def _ensure_engine_runner() -> LiveEngineRunner:
    if runtime.engine_runner is None:
        redis_client = _ensure_redis_client()
        orchestrator = _get_council_orchestrator()
        runtime.engine_runner = LiveEngineRunner(
            location=GCP_REGION,
            redis_client=redis_client,
            council_orchestrator=orchestrator,
        )
        _wire_kite_expiry_alert()
    if not runtime.engine_runner.state.running:
        runtime.engine_runner.start_background_loop()
    return runtime.engine_runner


def _get_market_routines_service() -> MarketLifecycleRoutineService:
    """Ensure MarketLifecycleRoutineService is initialized even if lifespan was bypassed in tests."""
    if runtime.market_routines is None:
        redis_client = _ensure_redis_client()
        if runtime.telemetry_logger is None:
            runtime.telemetry_logger = FirestoreBigQueryLogger(project_id="mcx01-514711")
        runtime.market_routines = MarketLifecycleRoutineService(
            redis_client=redis_client,
            telemetry_logger=runtime.telemetry_logger,
            config=runtime.config,
        )
    return runtime.market_routines


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan managing cold-start initialization, background engine runner, and graceful flush."""
    _initialize_cold_start_services()
    if runtime.engine_runner is not None:
        runtime.engine_runner.start_background_loop()
    logger.info("MCX Agent initialized in region %s.", GCP_REGION)
    try:
        yield
    finally:
        if runtime.engine_runner is not None:
            await runtime.engine_runner.stop_background_loop()
        if runtime.telemetry_logger is not None:
            await runtime.telemetry_logger.flush()


app = FastAPI(
    title="MCX Crude Oil Institutional Quant & AI Council Engine",
    version="1.0.0",
    description=(
        "Cloud Run (asia-south1) Pub/Sub push subscriber for 5-minute Kite WebSocket "
        "candles with E >= 0.35R expectancy gating, Gemini 2.5 Flash LangGraph AI Council, "
        "and Institutional Dark-Mode Web UI Console."
    ),
    lifespan=lifespan,
)
app.include_router(telegram_webhook_router)


@app.on_event("startup")
async def _on_startup_hook() -> None:
    """Ensure cold-start services and LiveEngineRunner background loop start across all FastAPI versions."""
    if runtime.redis_client is None:
        _initialize_cold_start_services()
    runner = _ensure_engine_runner()
    runner.start_background_loop()


@app.on_event("shutdown")
async def _on_shutdown_hook() -> None:
    """Gracefully stop background engine runner and flush telemetry on shutdown."""
    if runtime.engine_runner is not None:
        await runtime.engine_runner.stop_background_loop()
    if runtime.telemetry_logger is not None:
        await runtime.telemetry_logger.flush()


def decode_pubsub_candle_payload(envelope: PubSubEnvelope) -> dict[str, Any]:
    """Decode a GCP Pub/Sub base64 push envelope or a direct candle payload dictionary."""
    if envelope.message and envelope.message.data:
        try:
            raw_bytes = base64.b64decode(envelope.message.data)
            decoded = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(decoded, dict):
                raise ValueError("Decoded Pub/Sub payload must be a JSON object.")
            if envelope.message.attributes:
                for k, v in envelope.message.attributes.items():
                    decoded.setdefault(k, v)
            return decoded
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid base64 Pub/Sub message payload: {exc}",
            ) from exc

    if envelope.candles is not None:
        if hasattr(envelope, "model_dump"):
            return envelope.model_dump(exclude_none=True)
        return envelope.dict(exclude_none=True)

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Payload must contain either a Pub/Sub `message.data` field or direct `candles`.",
    )


async def evaluate_closed_candle_flow(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute the sub-millisecond quantitative math filter followed by AI Council verification."""
    t_start = time.perf_counter()

    raw_symbol = str(payload.get("symbol", "CRUDEOILM"))
    try:
        base_symbol = normalize_base_symbol(raw_symbol)
    except (KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    candles = payload.get("candles")
    if not candles:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Closed candle payload must include a non-empty `candles` list (5m OHLCV matrix).",
        )

    analyzer = runtime.get_analyzer(base_symbol)

    # 1. Sub-millisecond Quantitative Structure & Expectancy Evaluation (E >= 0.35R)
    try:
        quant_eval: TradeSetupEvaluation = analyzer.analyze(
            candles,
            entry_price=payload.get("entry_price"),
            stop_loss=payload.get("stop_loss"),
            target_price=payload.get("target_price"),
            win_probability=payload.get("win_probability"),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    quant_latency_ms = round((time.perf_counter() - t_start) * 1000.0, 4)

    redis_client = _ensure_redis_client()
    try:
        redis_client.buffer_tick(
            symbol=base_symbol,
            ltp=quant_eval.structure.last_close,
        )
    except Exception as exc:
        logger.debug("Redis tick buffer skipped: %s", exc)

    # 2. Fast-Path Veto if Quantitative Expectancy < 0.35R or Structure is Neutral
    if not quant_eval.approved:
        veto_entry = {
            "symbol": base_symbol,
            "verdict": "REJECTED",
            "approved": False,
            "direction": "NO_TRADE",
            "entry_price": quant_eval.entry_price,
            "stop_loss": quant_eval.stop_loss,
            "target_price": quant_eval.target_price,
            "expectancy_r": quant_eval.expectancy.expectancy_r,
            "confidence_score": 0.0,
            "rationale": quant_eval.rationale,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        runtime.recent_verdicts.appendleft(veto_entry)

        if runtime.telemetry_logger is not None:
            await runtime.telemetry_logger.log_audit_trail(
                risk_verification=veto_entry,
                council_reports={"stage": "QUANT_PRE_FILTER_VETO"},
            )
        return {
            "status": "REJECTED_BY_QUANT_GATE",
            "region": GCP_REGION,
            "symbol": base_symbol,
            "signal": quant_eval.signal,
            "approved": False,
            "expectancy_r": quant_eval.expectancy.expectancy_r,
            "quant_latency_ms": quant_latency_ms,
            "rationale": quant_eval.rationale,
        }

    # 3. Multi-Agent LangGraph AI Council Verification (Quant, Derivatives, Macro, Sentiment -> Debate -> Risk Judge)
    if runtime.ai_council is None:
        runtime.ai_council = InstitutionalAICouncil()

    verification: RiskVerificationPayload = await asyncio.to_thread(
        runtime.ai_council.evaluate_trade_setup,
        quant_eval,
        symbol=base_symbol,
        derivatives_context=payload.get("derivatives_context"),
        macro_context=payload.get("macro_context"),
        sentiment_context=payload.get("sentiment_context"),
    )

    verdict_dict = verification.to_dict()
    verdict_dict["recorded_at"] = datetime.now(timezone.utc).isoformat()
    runtime.recent_verdicts.appendleft(verdict_dict)

    # 4. If Approved by Risk Judge, Stage Pending Signal & Send Interactive Telegram Alert for Manual Sign-Off
    telegram_dispatch: dict[str, Any] | None = None
    if verification.approved and verification.direction in ("LONG", "SHORT"):
        if runtime.telegram_bot is None:
            runtime.telegram_bot = TelegramSignalBot(redis_client=redis_client)
        telegram_dispatch = await runtime.telegram_bot.stage_and_send_signal_alert(
            symbol=base_symbol,
            direction=verification.direction,  # type: ignore[arg-type]
            entry_price=verification.entry_price,
            stop_loss=verification.stop_loss,
            target_price=verification.target_price,
            expectancy_r=verification.expectancy_r,
            confidence_score=verification.confidence_score,
            rationale=verification.rationale,
        )

    # 5. Non-blocking background audit trail persistence to Firestore & BigQuery
    if runtime.telemetry_logger is not None:
        await runtime.telemetry_logger.log_audit_trail(
            risk_verification=verdict_dict,
            council_reports={"quant_setup": asdict(quant_eval)},
        )

    total_latency_ms = round((time.perf_counter() - t_start) * 1000.0, 4)
    return {
        "status": "AWAITING_TELEGRAM_APPROVAL" if verification.approved else verification.verdict,
        "region": GCP_REGION,
        "symbol": base_symbol,
        "signal": verification.direction,
        "approved": verification.approved,
        "expectancy_r": verification.expectancy_r,
        "confidence_score": verification.confidence_score,
        "recommended_lots": verification.recommended_lots,
        "signal_id": telegram_dispatch["signal_id"] if telegram_dispatch else None,
        "quant_latency_ms": quant_latency_ms,
        "total_latency_ms": total_latency_ms,
        "risk_verification": verdict_dict,
    }


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
async def serve_dashboard_console(
    request_token: str | None = None,
    action: str | None = None,
    status_param: str | None = None,
) -> HTMLResponse:
    """Serve the responsive dark-mode Tailwind CSS dashboard (`templates/index.html`) at `/` and `/dashboard`.

    Also handles Zerodha Kite OAuth redirects directly on `/` when the Cloud Run `.app` root URL
    is configured as the Redirect URL (`https://<service>.run.app/?request_token=...&action=login&status=success`).
    """
    _ = (action, status_param)
    if request_token:
        try:
            runner = _ensure_engine_runner()
            await asyncio.to_thread(
                runner.data_feed.activate_session,
                request_token=request_token,
            )
            if runtime.broker_executor is not None:
                runtime.broker_executor.api_key = runner.data_feed.api_key
                runtime.broker_executor.access_token = runner.data_feed.access_token
                runtime.broker_executor._kite_client = None
            await runner.run_single_cycle(force_alert=False)
            logger.info("Activated live Zerodha Kite session from root /?request_token= redirect.")
        except Exception as exc:
            logger.warning("Root /?request_token= exchange skipped or failed: %s", exc)

    index_path = TEMPLATES_DIR / "index.html"
    fallback_path = TEMPLATES_DIR / "dashboard.html"
    target_path = index_path if index_path.exists() else fallback_path
    if not target_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dashboard template not found.",
        )
    return HTMLResponse(content=target_path.read_text(encoding="utf-8"))


def _compute_ledger_snapshot() -> dict[str, Any]:
    """Compute dynamic compounding equity (`Initial Baseline + Realized P&L + Unrealized MTM P&L`), compounded growth %, available margin, and margin utilization."""
    redis_client = _ensure_redis_client()
    portfolio = redis_client.get_portfolio_summary()
    open_positions = [pos.to_dict() for pos in redis_client.list_open_positions()]

    baseline_inr = float(portfolio.get("initial_baseline_inr", portfolio.get("baseline_capital_inr", 20000.0)))
    realized_pnl_inr = float(portfolio.get("realized_pnl_inr", 0.0))
    unrealized_pnl_inr = float(
        portfolio.get("unrealized_mtm_pnl_inr", portfolio.get("unrealized_pnl_inr", 0.0))
    )
    # Dynamic Compounding Equity: Current Equity = Initial Baseline (₹20,000) + Realized P&L + Unrealized MTM P&L
    current_equity_inr = round(baseline_inr + realized_pnl_inr + unrealized_pnl_inr, 2)
    compounded_growth_inr = round(current_equity_inr - baseline_inr, 2)
    compounded_growth_pct = (
        round((compounded_growth_inr / baseline_inr) * 100.0, 4)
        if baseline_inr > 0
        else 0.0
    )

    # Dynamic 2% Max Allowable Risk anchored to live current_equity_inr
    max_allowable_risk_pct = 2.0
    max_allowable_risk_inr = round(current_equity_inr * (max_allowable_risk_pct / 100.0), 2)

    # Estimated margin blocked: contract value x MARGIN_FRACTION (core.costs; set it from the Kite margin
    # calculator). It is an estimate, not the exchange figure, and the dashboard labels it as such.
    from core.costs import MARGIN_FRACTION

    active_margin_inr = 0.0
    for pos in open_positions:
        price = float(pos.get("current_price") or pos.get("entry_price") or 0.0)
        mult = float(pos.get("point_multiplier", 10.0))
        lots = int(pos.get("lots", 1))
        active_margin_inr += price * mult * lots * MARGIN_FRACTION

    active_margin_inr = round(active_margin_inr, 2)
    available_margin_inr = round(max(current_equity_inr - active_margin_inr, 0.0), 2)
    margin_utilization_pct = (
        round((active_margin_inr / current_equity_inr) * 100.0, 2)
        if current_equity_inr > 0
        else 0.0
    )

    return {
        "region": GCP_REGION,
        "currency": "INR",
        "initial_baseline_inr": round(baseline_inr, 2),
        "baseline_capital_inr": round(baseline_inr, 2),
        "realized_pnl_inr": round(realized_pnl_inr, 2),
        "unrealized_pnl_inr": round(unrealized_pnl_inr, 2),
        "unrealized_mtm_pnl_inr": round(unrealized_pnl_inr, 2),
        "current_equity": current_equity_inr,
        "current_equity_inr": current_equity_inr,
        "effective_equity_inr": current_equity_inr,
        "compounded_growth_inr": compounded_growth_inr,
        "compounded_growth_pct": compounded_growth_pct,
        "available_margin": available_margin_inr,
        "available_margin_inr": available_margin_inr,
        "active_margin_inr": active_margin_inr,
        "margin_is_estimate": True,
        "margin_fraction": MARGIN_FRACTION,
        "margin_utilization": margin_utilization_pct,
        "margin_utilization_pct": margin_utilization_pct,
        "max_allowable_risk_pct": max_allowable_risk_pct,
        "max_allowable_risk_inr": max_allowable_risk_inr,
        "open_positions_count": len(open_positions),
        "open_positions": open_positions,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/ledger", status_code=status.HTTP_200_OK)
@app.get("/api/v1/ledger", status_code=status.HTTP_200_OK)
@app.get("/portfolio", status_code=status.HTTP_200_OK)
async def get_paper_portfolio() -> dict[str, Any]:
    """Track the ₹20,000 capital baseline, active margin, available margin, and live P&L."""
    return _compute_ledger_snapshot()


@app.get("/api/analytics/live", status_code=status.HTTP_200_OK)
@app.get("/api/v1/analytics/live", status_code=status.HTTP_200_OK)
async def get_live_analytics_endpoint() -> dict[str, Any]:
    """Aggregate historical trade performance, win rates, profit factor, slippage, and structured telemetry from the dynamic compounding ledger."""
    redis_client = _ensure_redis_client()
    ledger = _compute_ledger_snapshot()
    analytics = redis_client.get_live_analytics()

    executor = runtime.broker_executor or get_broker_executor(redis_client=redis_client)
    executions = executor.list_executions()
    total_executions = len(executions)
    total_slippage_inr = round(sum(float(e.get("slippage_inr", 0.0)) for e in executions), 2)
    avg_slippage_pts = (
        round(sum(float(e.get("slippage_pts", 0.0)) for e in executions) / total_executions, 4)
        if total_executions > 0
        else 0.0
    )

    analytics.update(
        {
            "region": GCP_REGION,
            "active_margin_inr": ledger["active_margin_inr"],
            "available_margin": ledger["available_margin"],
            "available_margin_inr": ledger["available_margin_inr"],
            "margin_utilization": ledger["margin_utilization"],
            "margin_utilization_pct": ledger["margin_utilization_pct"],
            "total_executions": total_executions,
            "average_slippage_pts": avg_slippage_pts,
            "total_slippage_inr": total_slippage_inr,
            "recent_telemetry_events": get_recent_telemetry_events(limit=25),
        }
    )
    return analytics


@app.get("/api/engine/status", status_code=status.HTTP_200_OK)
async def get_engine_runner_status() -> dict[str, Any]:
    """Return the live status and cycle telemetry of the background `LiveEngineRunner`."""
    runner = _ensure_engine_runner()
    return runner.state.to_dict()


@app.post("/api/engine/run-cycle", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def trigger_engine_runner_cycle(force_alert: bool = False) -> dict[str, Any]:
    """Trigger an immediate monitoring cycle across CRUDEOIL and CRUDEOILM."""
    runner = _ensure_engine_runner()
    return await runner.run_single_cycle(force_alert=force_alert)


@app.get("/api/v1/dashboard/state")
async def get_dashboard_state() -> dict[str, Any]:
    """Return live portfolio, open positions, AI Council verdict feed, and system health telemetry."""
    ledger = _compute_ledger_snapshot()
    runner = _ensure_engine_runner()

    return {
        "region": GCP_REGION,
        "portfolio": ledger,
        "open_positions": ledger["open_positions"],
        "recent_verdicts": list(runtime.recent_verdicts),
        "engine_runner": runner.state.to_dict(),
        "system_health": await _measured_system_health(runner, ledger),
    }


async def _measured_system_health(runner: LiveEngineRunner, ledger: dict[str, Any]) -> dict[str, Any]:
    """Statuses are measured, or say plainly that the component is not used/monitored."""
    backend = "UNKNOWN"
    try:
        rc = _ensure_redis_client()
        rc.client.set("health:probe", "1", ex=30)
        redis_ok = rc.client.get("health:probe") == "1"
        backend = rc.backend
    except Exception:
        redis_ok = False
    snap = runner.data_feed.session.snapshot()
    return {
        "redis": {"status": ("CONNECTED" if backend == "MEMORYSTORE" else "IN_MEMORY_FALLBACK") if redis_ok else "DOWN",
                  "backend": backend, "baseline_capital_inr": ledger["baseline_capital_inr"]},
        "pubsub_webhook": {"status": "NOT_MONITORED", "endpoint": "/pubsub/candles"},
        "kite_ws_daemon": {
            "status": "REST_POLLING" if snap["session_state"] == "ACTIVE" else snap["session_state"],
            "contracts": ["CRUDEOIL", "CRUDEOILM"],
        },
    }


@app.get("/api/v1/feed")
async def get_live_feed(limit: int = 60, since: int = 0) -> dict[str, Any]:
    """What the engine sees and decides, newest first. `since` returns only items newer than that id."""
    runner = _ensure_engine_runner()
    return runner.feed.recent(limit=max(1, min(limit, 200)), since_id=max(0, since))


@app.get("/api/v1/drivers")
async def get_drivers() -> dict[str, Any]:
    """Outside drivers of crude (WTI, Brent, USDINR, dollar, VIX, US futures), measured, from the background monitor."""
    return _ensure_engine_runner().drivers.latest()


def _gather_admin_status(runner: LiveEngineRunner, rc: MemorystoreRedisClient, news_status: str) -> dict[str, Any]:
    """Blocking collection of everything the admin page shows. Run in a thread."""
    from datetime import timedelta

    from core import admin_status, costs, paper_trader, risk_limits
    from engine_runner import is_mcx_market_open

    now = datetime.now(timezone.utc)
    contracts = _active_contracts(runner)
    bucket_name = (os.getenv("GCS_HISTORICAL_BUCKET") or "").strip()

    history: dict[str, Any] = {"bucket": bucket_name or None, "files": 0, "missing": []}
    reports: dict[str, Any] = {"pre_today": False, "post_prev": False}
    if bucket_name:
        try:
            keys = set(_history_store().list_keys())
            history["files"] = len(keys)
            for sym, c in contracts.items():
                for ts in (c.get("tradingsymbol"), c.get("next_tradingsymbol")):
                    if ts and history_key(sym, "contract", ts) not in keys:
                        history["missing"].append(ts)
        except Exception as exc:  # noqa: BLE001
            history["missing"] = [f"history unreadable ({type(exc).__name__})"]
        try:
            bucket = _reports_bucket()
            today = daily_jobs.session_day(now)
            prev = today - timedelta(days=1)
            while prev.weekday() >= 5:
                prev -= timedelta(days=1)
            reports["pre_today"] = daily_jobs.read_report(bucket, "pre", today) is not None
            reports["post_prev"] = daily_jobs.read_report(bucket, "post", prev) is not None
        except Exception:  # noqa: BLE001
            pass

    summary = rc.get_portfolio_summary()
    return admin_status.build_status(
        now=now,
        trading_mode=os.getenv("TRADING_MODE", "PAPER"),
        kite=runner.data_feed.session.snapshot(),
        connection=runner.connection_status(),
        runner=runner.state.to_dict(),
        redis_backend=rc.backend,
        news_status=news_status,
        contracts=contracts,
        history=history,
        reports=reports,
        journal_enabled=bool(runner.journal.enabled),
        kill_switch=risk_limits.kill_switch_on(),
        limits={"max_trades": risk_limits.MAX_TRADES_PER_DAY, "max_loss_pct": risk_limits.MAX_DAILY_LOSS_FRACTION * 100,
                "max_losses": risk_limits.MAX_CONSECUTIVE_LOSSES, "cooldown_min": risk_limits.COOLDOWN_MINUTES_AFTER_LOSS,
                "max_open": risk_limits.MAX_OPEN_POSITIONS},
        costs={"brokerage": costs.BROKERAGE_PER_ORDER_INR, "ctt": costs.CTT_SELL_RATE, "margin": costs.MARGIN_FRACTION,
               "exit_slip": paper_trader.PAPER_EXIT_SLIPPAGE_POINTS},
        closed_trades=int(summary.get("total_trades", 0) or 0),
        admin_key_configured=bool(configured_admin_key()),
        plain_env_secrets=[k for k in ("BROKER_API_SECRET",) if os.getenv(k)],
        market_open=is_mcx_market_open(now),
    )


@app.get("/api/admin/status", status_code=status.HTTP_200_OK)
async def admin_status_endpoint() -> dict[str, Any]:
    """Technical status with the action required for each item. Admin key required."""
    runner = _ensure_engine_runner()
    rc = _ensure_redis_client()
    news = await asyncio.to_thread(runner.news_feed.context)
    return await asyncio.to_thread(_gather_admin_status, runner, rc, news.status)


@app.get("/admin", response_class=HTMLResponse)
async def serve_admin_page() -> HTMLResponse:
    """Static shell of the admin page. The data comes from /api/admin/status (read-only, no key). Only the action buttons need the admin key."""
    path = TEMPLATES_DIR / "admin.html"
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Admin template not found.")
    return HTMLResponse(content=path.read_text(encoding="utf-8"))


@app.get("/api/v1/today")
async def get_today_summary() -> dict[str, Any]:
    """Simple live summary for the dashboard: is it trading, why not, news, open trade, today's net result."""
    from core import today as today_mod
    from engine_runner import is_mcx_market_open

    runner = _ensure_engine_runner()
    rc = _ensure_redis_client()
    news = await asyncio.to_thread(runner.news_feed.context)
    summary = rc.get_portfolio_summary()
    return today_mod.build_today(
        now=datetime.now(timezone.utc),
        kite=runner.data_feed.session.snapshot(),
        redis_backend=rc.backend,
        news=news.to_journal(),
        open_positions=rc.list_open_positions(),
        closed_trades=rc.list_closed_trades(limit=200),
        baseline_capital_inr=float(summary.get("baseline_capital_inr", 20000.0)),
        market_open=is_mcx_market_open(),
        runner=runner.state.to_dict(),
        connection=runner.connection_status(),
    )


@app.get("/healthz")
async def health_check() -> dict[str, Any]:
    """Liveness probe. Always cheap and always 200 while the process is up."""
    return {"status": "ok", "service": "mcx-quant-council", "region": GCP_REGION}


@app.get("/api/health/deep", status_code=status.HTTP_200_OK)
async def deep_health() -> dict[str, Any]:
    """Measured component health (not hard-coded): Redis round trip, Kite session, journal, last cycle."""
    checks: dict[str, Any] = {}
    try:
        rc = _ensure_redis_client()
        t0 = time.perf_counter()
        rc.client.set("health:probe", "1", ex=30)
        ok = rc.client.get("health:probe") == "1"
        backend = rc.backend
        checks["redis"] = {
            "ok": bool(ok) and backend == "MEMORYSTORE", "backend": backend,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            **({"warning": "Not connected to Memorystore: paper ledger, open positions and risk-limit history are lost on restart"}
               if backend != "MEMORYSTORE" else {}),
        }
    except Exception as exc:
        checks["redis"] = {"ok": False, "error": type(exc).__name__}
    runner = runtime.engine_runner
    if runner is not None:
        snap = runner.data_feed.session.snapshot()
        checks["kite_session"] = {"ok": snap["session_state"] == "ACTIVE", **snap}
        last = runner.state.last_reports or {}
        checks["engine_loop"] = {
            "ok": runner.state.running,
            "last_cycle_symbols": list(last.keys()),
            "news": runner.news_feed.context().status,
        }
        checks["journal"] = {"enabled": bool(getattr(runner.journal, "enabled", True))}
    else:
        checks["engine_loop"] = {"ok": False, "error": "runner not started"}
    return {"status": "ok" if all(c.get("ok", True) for c in checks.values()) else "degraded", "checks": checks}


@app.get("/api/backtest/run", status_code=status.HTTP_200_OK)
@app.post("/api/backtest/run", status_code=status.HTTP_200_OK)
@app.post("/api/v1/backtest/run", status_code=status.HTTP_200_OK)
async def run_quantitative_backtest_endpoint(
    symbol: str = "CRUDEOIL",
    interval: str = "5minute",
    lookback_window: int = 5,
    lots: int = 1,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ingest historical intraday candles via `data_feed.py` and compute vectorized metrics & backtest via `quant_engine.py`."""
    req = payload or {}
    raw_symbol = str(req.get("symbol", symbol))
    resolved_interval = str(req.get("interval", interval))
    resolved_window = int(req.get("lookback_window", lookback_window))
    resolved_lots = int(req.get("lots", lots))
    csv_path = req.get("csv_path")

    try:
        base_symbol = normalize_base_symbol(raw_symbol)
    except (KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    feed = KiteDataFeed(
        project_id=config.project_id if (config := runtime.config) else None
    )
    try:
        candle_df = await asyncio.to_thread(
            feed.fetch_intraday_candles,
            base_symbol,
            interval=resolved_interval,
            csv_path=csv_path,
        )
    except NoLiveDataError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    quant = QuantEngine(symbol=base_symbol)
    enriched_df = quant.enrich_dataframe(candle_df)
    backtest_result = await asyncio.to_thread(
        quant.run_backtest_on_frame,
        enriched_df,
        symbol=base_symbol,
        lookback_window=resolved_window,
        lots=resolved_lots,
    )
    backtest_result["data_source"] = feed.last_data_source
    return backtest_result


def _get_council_orchestrator() -> DeterministicAuditCouncilOrchestrator:
    """Ensure DeterministicAuditCouncilOrchestrator is initialized even if lifespan was bypassed in tests."""
    if runtime.council_orchestrator is None:
        project_id = (
            (runtime.config.project_id if runtime.config else None)
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "mcx01-514711"
        )
        rag_kb = MCXRAGKnowledgeBase(project_id=project_id, location=GCP_REGION)
        runtime.council_orchestrator = DeterministicAuditCouncilOrchestrator(
            rag_knowledge=rag_kb,
            project_id=project_id,
            location=GCP_REGION,
        )
    return runtime.council_orchestrator


@app.get("/api/council/deliberate", status_code=status.HTTP_200_OK)
@app.post("/api/council/deliberate", status_code=status.HTTP_200_OK)
@app.post("/api/v1/council/deliberate", status_code=status.HTTP_200_OK)
@app.get("/api/council/audit", status_code=status.HTTP_200_OK)
@app.post("/api/council/audit", status_code=status.HTTP_200_OK)
async def council_deliberate_endpoint(
    symbol: str = "CRUDEOIL",
    interval: str = "5minute",
    inventory_event_active: bool = False,
    capital_inr: float | None = None,
    payload: dict[str, Any] | None = None,
    x_admin_key: str | None = Header(default=None),
) -> dict[str, Any]:
    """Run the council audit. Live mode obeys the same live-data gates as the engine loop.

    Supplying your own candles, a CSV path or numeric overrides is a SIMULATION: it needs the admin key,
    is labelled as such, and never sends a Telegram alert.
    """
    req = payload or {}
    override_keys = ("entry_price", "stop_loss", "target_price", "win_probability", "expectancy_r")
    simulation = bool(
        "candles" in req or req.get("csv_path") or any(req.get(k) is not None for k in override_keys)
    )
    if simulation:
        require_admin_key(x_admin_key)
    raw_symbol = str(req.get("symbol", symbol))
    resolved_interval = str(req.get("interval", interval))
    resolved_inventory_event = bool(
        req.get("inventory_event_active", inventory_event_active)
    )
    csv_path = req.get("csv_path")
    macro_notes = str(req.get("macro_notes", ""))

    try:
        base_symbol = normalize_base_symbol(raw_symbol)
    except (KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    runner = _ensure_engine_runner()
    feed = runner.data_feed

    has_explicit_candles = "candles" in req
    raw_candles = req.get("candles")
    feed_error: str | None = None
    candle_df: Any = None

    if has_explicit_candles:
        if not raw_candles or not isinstance(raw_candles, list):
            feed_error = "Missing or empty `candles` list in request payload."
            data_source = "missing_request_payload_candles"
        else:
            normalized_rows: list[dict[str, Any]] = []
            try:
                for idx, item in enumerate(raw_candles):
                    if isinstance(item, dict):
                        normalized_rows.append(
                            {
                                "timestamp": str(item.get("timestamp", item.get("date", f"bar_{idx}"))),
                                "open": float(item["open"]),
                                "high": float(item["high"]),
                                "low": float(item["low"]),
                                "close": float(item["close"]),
                                "volume": float(item.get("volume", 0.0)),
                            }
                        )
                    elif isinstance(item, (list, tuple)) and len(item) >= 5:
                        normalized_rows.append(
                            {
                                "timestamp": f"bar_{idx}",
                                "open": float(item[0]),
                                "high": float(item[1]),
                                "low": float(item[2]),
                                "close": float(item[3]),
                                "volume": float(item[4]),
                            }
                        )
                candle_df = feed._records_to_dataframe(normalized_rows)
                data_source = "request_payload_candles"
            except Exception as exc:
                feed_error = f"Malformed candle row in payload: {exc}"
                data_source = "malformed_request_payload_candles"
    elif csv_path:
        try:
            candle_df = await asyncio.to_thread(
                feed.fetch_intraday_candles, base_symbol, interval=resolved_interval, csv_path=csv_path
            )
            data_source = feed.last_data_source
        except Exception as exc:
            feed_error = f"Data feed ingestion error: {exc}"
            data_source = "failed_data_feed"
    else:
        live = await runner.acquire_live_data(base_symbol)
        if not live.ok:
            return {
                "symbol": base_symbol,
                "status": live.status,
                "decision": live.status,
                "approved": False,
                "mode": "LIVE",
                "reason": live.reason,
                "data_source": live.candle_source,
                "votes_for_approve": 0,
                "total_agents": 0,
            }
        candle_df = live.candle_df
        data_source = live.candle_source

    quant = QuantEngine(symbol=base_symbol)
    if feed_error is None and candle_df is not None:
        try:
            session_kwargs = (
                {} if simulation else {"now": runner._clock(), "interval_minutes": interval_minutes(runner.interval)}
            )
            quant_metrics_obj = await asyncio.to_thread(
                quant.evaluate_frame,
                candle_df,
                symbol=base_symbol,
                **session_kwargs,
            )
            quant_metrics = quant_metrics_obj.to_dict()
        except InsufficientHistoryError as exc:
            return {
                "symbol": base_symbol, "status": "INSUFFICIENT_HISTORY", "decision": "INSUFFICIENT_HISTORY",
                "approved": False, "mode": "LIVE", "reason": str(exc), "data_source": data_source,
                "votes_for_approve": 0, "total_agents": 0,
            }
        except Exception as exc:
            feed_error = str(exc)
            quant_metrics = {
                "symbol": base_symbol,
                "signal": "NO_TRADE",
                "regime": "MISSING_DATA_FEED",
                "trend_bias": "NEUTRAL",
                "expectancy_r": 0.0,
                "atr_14": 0.0,
                "cpr_width_pct": 0.0,
                "cpr_is_compressed": False,
                "poc_price": 0.0,
                "total_volume": 0.0,
                "entry_price": 0.0,
                "stop_loss": 0.0,
                "target_price": 0.0,
                "reward_to_risk_ratio": 0.0,
                "win_probability": 0.0,
                "passes_expectancy_gate": False,
                "feed_error": feed_error,
            }
    else:
        quant_metrics = {
            "symbol": base_symbol,
            "signal": "NO_TRADE",
            "regime": "MISSING_DATA_FEED",
            "trend_bias": "NEUTRAL",
            "expectancy_r": 0.0,
            "atr_14": 0.0,
            "cpr_width_pct": 0.0,
            "cpr_is_compressed": False,
            "poc_price": 0.0,
            "total_volume": 0.0,
            "entry_price": 0.0,
            "stop_loss": 0.0,
            "target_price": 0.0,
            "reward_to_risk_ratio": 0.0,
            "win_probability": 0.0,
            "passes_expectancy_gate": False,
            "feed_error": feed_error or "Missing candle frame",
        }

    for override_key in ("entry_price", "stop_loss", "target_price", "win_probability", "expectancy_r"):
        if req.get(override_key) is not None:
            quant_metrics[override_key] = float(req[override_key])

    redis_client = _ensure_redis_client()
    ledger_snapshot = _compute_ledger_snapshot()
    resolved_capital_inr = float(
        req.get(
            "current_equity_inr",
            req.get(
                "capital_inr",
                capital_inr
                if capital_inr is not None
                else ledger_snapshot.get("current_equity_inr", 20000.0),
            ),
        )
    )

    orchestrator = _get_council_orchestrator()
    result = await asyncio.to_thread(
        orchestrator.audit,
        quant_metrics,
        symbol=base_symbol,
        current_equity_inr=resolved_capital_inr,
        capital_inr=resolved_capital_inr,
        inventory_event_active=resolved_inventory_event,
        macro_notes=macro_notes,
    )
    result["data_source"] = data_source

    result["mode"] = "SIMULATION" if simulation else "LIVE"
    result["status"] = "OK"
    if not simulation and result.get("approved") and req.get("dispatch_telegram", True):
        bar_ts = str(quant_metrics.get("latest_timestamp", ""))
        direction = str(result.get("direction", ""))
        if redis_client.acquire_alert_dedup_lock(base_symbol, bar_ts, direction):
            result["telegram_alert"] = await dispatch_council_alert(
                result,
                quant_metrics,
                redis_client=redis_client,
            )
        else:
            result["telegram_alert"] = {"sent": False, "reason": "already alerted for this bar"}

    # Record in live dashboard telemetry feed
    exec_plan = result.get("execution_plan", {})
    runtime.recent_verdicts.appendleft(
        {
            "symbol": base_symbol,
            "verdict": result["decision"],
            "approved": result["approved"],
            "direction": result["direction"],
            "entry_price": exec_plan.get("entry_price", quant_metrics["entry_price"]),
            "stop_loss": exec_plan.get("stop_loss", quant_metrics["stop_loss"]),
            "target_price": exec_plan.get("take_profit_t2", quant_metrics["target_price"]),
            "expectancy_r": quant_metrics["expectancy_r"],
            "confidence_score": round(
                sum(v["confidence"] for v in result["agent_votes"])
                / max(len(result["agent_votes"]), 1),
                4,
            ),
            "rationale": result["summary_rationale"],
            "recorded_at": result["deliberated_at"],
        }
    )

    return result


@app.post("/routines/pre-market", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
@app.post("/api/v1/routines/pre-market", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def pre_market_routine_endpoint(
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Cloud Scheduler endpoint (08:45 AM IST): Validates broker tokens, verifies ₹20k Redis baseline, syncs parity, and computes CPR."""
    service = _get_market_routines_service()
    report = await service.run_pre_market_routine(payload)
    return report.to_dict()


@app.post("/routines/post-market", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
@app.post("/api/v1/routines/post-market", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def post_market_routine_endpoint(
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Cloud Scheduler endpoint (11:30 PM IST): Settles open positions, flushes to BigQuery, and runs Post-Market Critic Agent."""
    service = _get_market_routines_service()
    report = await service.run_post_market_routine(payload)
    return report.to_dict()


@app.post("/api/broker/execute", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def execute_broker_order_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    """Direct broker execution endpoint supporting CRUDEOIL (100 bbl) and CRUDEOILM (10 bbl) in PAPER or LIVE mode."""
    redis_client = _ensure_redis_client()
    executor = runtime.broker_executor or get_broker_executor(redis_client=redis_client)
    record = await asyncio.to_thread(executor.execute_order, payload)
    return record.to_dict()


@app.post("/telegram/webhook", status_code=status.HTTP_200_OK)
@app.post("/api/v1/telegram/webhook", status_code=status.HTTP_200_OK)
async def telegram_webhook_handler(update: dict[str, Any]) -> dict[str, Any]:
    """Telegram webhook endpoint handling manual operator approval ([ ✅ Execute via Broker ] / [ ❌ Dismiss ])."""
    redis_client = _ensure_redis_client()
    cb_data = str((update.get("callback_query") or {}).get("data", ""))
    if cb_data.startswith("execute_broker:") or cb_data.startswith("dismiss:"):
        controller = get_telegram_controller(
            redis_client=redis_client,
            broker_executor=runtime.broker_executor,
            telemetry_logger=runtime.telemetry_logger,
        )
        return await controller.process_webhook_update(update)
    if runtime.telegram_bot is None:
        runtime.telegram_bot = TelegramSignalBot(redis_client=redis_client)
    return await runtime.telegram_bot.handle_webhook_update(update)


@app.post("/api/admin/history-probe", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def history_probe_endpoint() -> dict[str, Any]:
    """Report what 5-minute history Kite returns (rows, first/last timestamp, errors). Admin key required."""
    runner = _ensure_engine_runner()
    feed = runner.data_feed
    kite_client = feed.kite
    if kite_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No active Kite session (state={feed.session.state.value}). Log in first.",
        )
    try:
        contracts = {
            sym: await asyncio.to_thread(feed.resolve_active_mcx_contract, sym) for sym in ("CRUDEOIL", "CRUDEOILM")
        }
    except NoLiveDataError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return await asyncio.to_thread(run_history_probe, kite_client, contracts)


def _history_store() -> HistoryStore:
    bucket = (os.getenv("GCS_HISTORICAL_BUCKET") or "").strip()
    if not bucket:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GCS_HISTORICAL_BUCKET is not set; create the bucket and redeploy.",
        )
    return HistoryStore(bucket=bucket, project_id=os.getenv("GCP_PROJECT_ID") or None)


@app.post("/api/admin/history-backfill", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def history_backfill_endpoint(lookback_days: int = 1095, continuous: bool = True) -> dict[str, Any]:
    """Pull 5-minute Kite history into the bucket (idempotent, resumable). Returns coverage and quality stats only."""
    if not 1 <= lookback_days <= 1095:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="lookback_days must be 1..1095.")
    store = _history_store()
    runner = _ensure_engine_runner()
    feed = runner.data_feed
    kite_client = feed.kite
    if kite_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No active Kite session (state={feed.session.state.value}). Log in first.",
        )
    results: list[dict[str, Any]] = []
    for sym in ("CRUDEOIL", "CRUDEOILM"):
        try:
            contract = await asyncio.to_thread(feed.resolve_active_mcx_contract, sym)
        except NoLiveDataError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        for use_continuous in ([False, True] if continuous else [False]):
            res = await asyncio.to_thread(
                backfill, kite_client, store, symbol=sym, contract=contract,
                continuous=use_continuous, lookback_days=lookback_days,
            )
            results.append(res)
            if res.get("aborted"):
                return {"store": store.location, "results": results, "aborted": res["aborted"]}
    return {"store": store.location, "results": results, "aborted": None}


@app.get("/api/admin/history-report", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def history_report_endpoint() -> dict[str, Any]:
    """Quality statistics for the stored history (no candles)."""
    return await asyncio.to_thread(stored_report, _history_store())


def _reports_bucket() -> Any:
    name = (os.getenv("GCS_HISTORICAL_BUCKET") or "").strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GCS_HISTORICAL_BUCKET is not set.")
    from google.cloud import storage

    return storage.Client(project=os.getenv("GCP_PROJECT_ID") or None).bucket(name)


def _active_contracts(runner: LiveEngineRunner) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sym in daily_jobs.SYMBOLS:
        try:
            c = runner.data_feed.resolve_active_mcx_contract(sym)
            out[sym] = {k: c.get(k) for k in ("tradingsymbol", "expiry", "days_to_expiry", "instrument_token")}
            try:
                nxt = runner.data_feed.next_mcx_contract(sym)
                out[sym]["next_tradingsymbol"] = nxt["tradingsymbol"] if nxt else None
            except Exception:
                out[sym]["next_tradingsymbol"] = None
        except Exception as exc:
            out[sym] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return out


@app.post("/api/admin/pre-market-report", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def pre_market_report_endpoint() -> dict[str, Any]:
    """Pre-market brief: session health, contracts, prior-session levels, news, events, limits. Stored in GCS."""
    runner = _ensure_engine_runner()
    now = datetime.now(IST_TZ)
    store, bucket = _history_store(), _reports_bucket()
    contracts = await asyncio.to_thread(_active_contracts, runner)
    levels: dict[str, Any] = {}
    for sym, c in contracts.items():
        tsym = c.get("tradingsymbol")
        df = store.read(history_key(sym, "contract", tsym)) if tsym else None
        levels[sym] = daily_jobs.prior_session_levels(df, now.date())
    news_ctx = await asyncio.to_thread(runner.news_feed.context)
    news = news_ctx.to_journal()
    ref_close = await asyncio.to_thread(daily_jobs.prior_mcx_close, store, contracts)
    overnight_news = daily_jobs.overnight_high_impact(list(news_ctx.headlines), ref_close)
    global_view = await asyncio.to_thread(global_markets.build_view, now.astimezone(timezone.utc), ref_close)
    report = daily_jobs.pre_market_brief(
        now=now, session=runner.data_feed.session.snapshot(), contracts=contracts, levels=levels, news=news,
        global_view=global_view, redis_backend=_ensure_redis_client().backend, overnight_news=overnight_news,
    )
    report["stored_at"] = await asyncio.to_thread(daily_jobs.write_report, bucket, "pre", now.date(), report)
    return report


@app.post("/api/admin/daily-close", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def daily_close_endpoint() -> dict[str, Any]:
    """End of day: flush the journal, append today's candles to the history, write the post-market analysis."""
    runner = _ensure_engine_runner()
    now = datetime.now(IST_TZ)
    day = daily_jobs.session_day(now)
    runner.journal.flush()
    store, bucket = _history_store(), _reports_bucket()
    kite = runner.data_feed.kite
    history: Any
    if kite is None:
        history = {"error": "no active Kite session; candles not appended (log in and call again)"}
        contracts_tsyms: dict[str, str] = {}
    else:
        history = await asyncio.to_thread(daily_jobs.append_daily_history, kite, runner.data_feed, store, now)
        contracts_tsyms = {h["symbol"]: h["contract"] for h in history if h.get("contract")}
    if not contracts_tsyms:  # fall back to the contracts we last stored, so the analysis still runs
        for sym in daily_jobs.SYMBOLS:
            keys = [k for k in store.list_keys() if f"/{sym}/contract/" in k]
            if keys:
                contracts_tsyms[sym] = sorted(keys)[-1].rsplit("/", 1)[-1].removesuffix(".parquet")
    analysis_report = await asyncio.to_thread(daily_jobs.post_market_analysis, bucket, store, contracts_tsyms, day)
    report = {"generated_at": now.isoformat(), "history_append": history, **analysis_report}
    report["stored_at"] = await asyncio.to_thread(daily_jobs.write_report, bucket, "post", day, report)
    return report


@app.get("/api/admin/report", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def get_report_endpoint(kind: str = "post", day: str | None = None) -> dict[str, Any]:
    if kind not in ("pre", "post"):
        raise HTTPException(status_code=422, detail="kind must be 'pre' or 'post'")
    d = datetime.fromisoformat(day).date() if day else daily_jobs.session_day(datetime.now(IST_TZ))
    rep = await asyncio.to_thread(daily_jobs.read_report, _reports_bucket(), kind, d)
    if rep is None:
        raise HTTPException(status_code=404, detail=f"No {kind} report for {d}")
    return rep


@app.get("/api/connection/status", status_code=status.HTTP_200_OK)
async def get_connection_status() -> dict[str, Any]:
    """Live-data health: session state, tick age, sources, active contract. No secrets, no network calls."""
    runner = _ensure_engine_runner()
    return runner.connection_status()


@app.get("/api/kite/status", status_code=status.HTTP_200_OK)
async def get_kite_session_status() -> dict[str, Any]:
    """Return live Zerodha Kite Connect credential & market feed status."""
    runner = _ensure_engine_runner()
    feed = runner.data_feed
    api_key = (os.environ.get("BROKER_API_KEY") or feed.api_key or "").strip()
    access_token = (os.environ.get("BROKER_ACCESS_TOKEN") or feed.access_token or "").strip()
    connected = bool(feed.kite is not None and api_key and access_token)

    tick_source, tick_ltp = "NO_LIVE_DATA", None
    try:
        tick = await asyncio.to_thread(feed.fetch_live_tick, "CRUDEOILM")
        tick_source, tick_ltp = tick.source, tick.ltp
    except NoLiveDataError as exc:
        logger.warning("Kite status: no live tick (%s)", exc)

    async def _contract(sym: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(feed.resolve_active_mcx_contract, sym)
        except NoLiveDataError as exc:
            return {"error": str(exc)}

    crude_contract = await _contract("CRUDEOIL")
    crude_mini_contract = await _contract("CRUDEOILM")

    return {
        "connected": connected,
        "api_key_configured": bool(api_key),
        "access_token_configured": bool(access_token),
        "api_key_masked": f"{api_key[:4]}***{api_key[-2:]}" if len(api_key) > 6 else ("SET" if api_key else ""),
        "login_url": feed.get_login_url(api_key) if api_key else "",
        "tick_source": tick_source,
        "latest_crudeoilm_ltp": tick_ltp,
        "contracts": {
            "CRUDEOIL": crude_contract,
            "CRUDEOILM": crude_mini_contract,
        },
    }


@app.get("/api/kite/login")
async def kite_oauth_login_endpoint(
    api_key: str | None = None,
    redirect: bool = False,
) -> Any:
    """Return or redirect to the Zerodha Kite Connect OAuth login page (`https://kite.zerodha.com/connect/login`)."""
    runner = _ensure_engine_runner()
    resolved_key = (api_key or os.environ.get("BROKER_API_KEY") or runner.data_feed.api_key or "").strip()
    if not resolved_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="BROKER_API_KEY is not set. Pass ?api_key=... or configure BROKER_API_KEY first.",
        )
    login_url = runner.data_feed.get_login_url(resolved_key)
    if redirect:
        return RedirectResponse(url=login_url, status_code=status.HTTP_302_FOUND)
    return {"login_url": login_url, "api_key_configured": True}


@app.get("/api/kite/callback")
async def kite_oauth_callback_endpoint(
    request_token: str | None = None,
    api_key: str | None = None,
    api_secret: str | None = None,
    format: str = "html",
) -> Any:
    """Zerodha Redirect URL handler: exchanges `request_token` + `BROKER_API_SECRET` for a live `access_token`."""
    if not request_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing `request_token` query parameter from Zerodha callback.",
        )
    runner = _ensure_engine_runner()
    try:
        session_info = await asyncio.to_thread(
            runner.data_feed.activate_session,
            api_key=api_key,
            api_secret=api_secret,
            request_token=request_token,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to exchange Zerodha request_token: {exc}",
        ) from exc

    if runtime.broker_executor is not None:
        runtime.broker_executor.api_key = runner.data_feed.api_key
        runtime.broker_executor.access_token = runner.data_feed.access_token
        runtime.broker_executor._kite_client = None

    await runner.run_single_cycle(force_alert=False)
    if format.lower() == "json":
        return session_info
    return RedirectResponse(url="/?kite_connected=1", status_code=status.HTTP_302_FOUND)


@app.post("/api/kite/session", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def activate_kite_session_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    """Activate live Zerodha Kite data at runtime using `api_key`, `api_secret`, and `request_token` or `access_token`."""
    runner = _ensure_engine_runner()
    try:
        session_info = await asyncio.to_thread(
            runner.data_feed.activate_session,
            api_key=payload.get("api_key"),
            api_secret=payload.get("api_secret"),
            request_token=payload.get("request_token"),
            access_token=payload.get("access_token"),
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    if runtime.broker_executor is not None:
        runtime.broker_executor.api_key = runner.data_feed.api_key
        runtime.broker_executor.access_token = runner.data_feed.access_token
        runtime.broker_executor._kite_client = None

    cycle = await runner.run_single_cycle(force_alert=False)
    session_info["initial_live_cycle"] = cycle
    return session_info


@app.post("/pubsub/candles", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
@app.post("/api/v1/pubsub/candles", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def pubsub_closed_candles_subscriber(
    envelope: PubSubEnvelope,
    request: Request,
) -> dict[str, Any]:
    """Pub/Sub push subscriber endpoint receiving 5-minute closed candles from Kite WebSocket daemon."""
    payload = decode_pubsub_candle_payload(envelope)
    return await evaluate_closed_candle_flow(payload)


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, workers=1)

