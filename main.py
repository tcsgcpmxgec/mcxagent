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
import re
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Final

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from broker_executor import BrokerExecutor, get_broker_executor
from core.config import AppConfig, get_config
from core.contracts import normalize_base_symbol
from core.telemetry import get_recent_telemetry_events, log_structured_event
from core.admin_auth import configured_admin_key, require_admin_key
from core.history_loader import backfill, stored_report
from core.history_probe import run_history_probe
from core import daily_jobs, global_markets
from core.freshness import IST_TZ
from core.history_store import HistoryStore, history_key
from data_feed import CandleFrame, KiteDataFeed, NoLiveDataError
from engine_runner import LiveEngineRunner
from services.firestore_logger import FirestoreBigQueryLogger
from services.market_routines import MarketLifecycleRoutineService
from services.redis_client import MemorystoreRedisClient
from services.telegram_bot import TelegramSignalBot
from telegram_webhook import get_telegram_controller, router as telegram_webhook_router

logger = logging.getLogger("mcxagent.main")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

GCP_REGION: Final[str] = os.getenv("GCP_REGION", "asia-south1")
TEMPLATES_DIR: Final[Path] = Path(__file__).resolve().parent / "templates"


class RuntimeServices:
    """Container for initialized Cloud Run singleton clients and live UI telemetry."""

    def __init__(self) -> None:
        self.config: AppConfig | None = None
        self.redis_client: MemorystoreRedisClient | None = None
        self.telemetry_logger: FirestoreBigQueryLogger | None = None
        self.broker_executor: BrokerExecutor | None = None
        self.telegram_bot: TelegramSignalBot | None = None
        self.market_routines: MarketLifecycleRoutineService | None = None
        self.engine_runner: LiveEngineRunner | None = None
        self.started_at: str = datetime.now(timezone.utc).isoformat()


runtime = RuntimeServices()


def _initialize_cold_start_services() -> None:
    """Initialize Secret Manager config, Memorystore client, BrokerExecutor, Telegram bot, routines and the cmv engine."""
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
    _ = gemini_key  # Gemini is used only by the advice-only ai/ layer (AI_SHADOW_ENABLED); never on the decision path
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
    )
    _wire_kite_expiry_alert()


def _wire_kite_expiry_alert() -> None:
    """Send the one-time 'Kite session expired' alert (with direct login link) through the Telegram bot."""
    runner, bot = runtime.engine_runner, runtime.telegram_bot
    if runner is None or bot is None or not getattr(bot, "default_chat_id", ""):
        return

    def _alert(message: str) -> None:
        login_url = runner.data_feed.get_login_url()
        text = f"{message}\nLogin: {login_url}" if login_url else message
        bot._post_telegram_api("sendMessage", {"chat_id": bot.default_chat_id, "text": text})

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
        runtime.engine_runner = LiveEngineRunner(location=GCP_REGION, redis_client=redis_client)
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
    title="MCX Crude Oil: Curve + Momentum + Volatility engine",
    version="2.0.0",
    description="Paper-trading engine: dual momentum on M1, M1-M2 term-structure filter, volatility-scaled sizing.",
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


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
async def serve_dashboard_console(
    request_token: str | None = None,
    action: str | None = None,
    status_param: str | None = None,
) -> Any:
    """Serve the dashboard (`templates/index.html`) at `/` and `/dashboard`.

    Also handles Zerodha Kite OAuth redirects directly on `/` when the Cloud Run `.app` root URL
    is configured as the Redirect URL (`https://<service>.run.app/?request_token=...&action=login&status=success`).
    """
    _ = (action, status_param)
    if request_token:
        from urllib.parse import quote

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
            runner.on_session_activated()
            await runner.run_single_cycle()
            logger.info("Activated live Zerodha Kite session from root /?request_token= redirect.")
            return RedirectResponse(url="/?kite_connected=1", status_code=status.HTTP_302_FOUND)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"[:140]
            logger.warning("Root /?request_token= exchange failed: %s", err_msg)
            return RedirectResponse(
                url=f"/?kite_error={quote(err_msg, safe='')}",
                status_code=status.HTTP_302_FOUND,
            )

    target_path = TEMPLATES_DIR / "index.html"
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
async def trigger_engine_runner_cycle() -> dict[str, Any]:
    """Trigger an immediate engine cycle (same rules as the background loop)."""
    runner = _ensure_engine_runner()
    return await runner.run_single_cycle()


@app.get("/api/v1/dashboard/state")
async def get_dashboard_state() -> dict[str, Any]:
    """Return live portfolio, open positions, the engine state and system health telemetry."""
    ledger = _compute_ledger_snapshot()
    runner = _ensure_engine_runner()

    return {
        "region": GCP_REGION,
        "portfolio": ledger,
        "open_positions": ledger["open_positions"],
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
            "status": runner.stream.ws_state if snap["session_state"] == "ACTIVE" else snap["session_state"],
            "contracts": list(runner.symbols),
        },
    }


_AI_PANEL_CACHE: dict[str, Any] = {"at": 0.0, "data": None}


@app.get("/api/v1/ai/panel")
async def get_ai_panel() -> dict[str, Any]:
    """Dashboard Gemini panel: live-check scorecard, the latest day review and the suggestion ledger (cached 60 s)."""
    import time as _time

    runner = _ensure_engine_runner()
    if _AI_PANEL_CACHE["data"] is None or _time.monotonic() - _AI_PANEL_CACHE["at"] > 60:
        from ai import ledger

        data: dict[str, Any] = {"suggestions": [], "latest_review": None, "error": ""}
        try:
            bucket = _reports_bucket()
            led = await asyncio.to_thread(ledger.load, bucket)
            data["suggestions"] = ledger.ranked(led)
            today = daily_jobs.session_day(datetime.now(IST_TZ))
            for back in range(0, 7):
                rep = await asyncio.to_thread(daily_jobs.read_report, bucket, "post", today - timedelta(days=back))
                if rep and rep.get("gemini_review"):
                    data["latest_review"] = rep["gemini_review"]
                    break
        except Exception as exc:  # noqa: BLE001 - the panel shows what it has
            data["error"] = f"{type(exc).__name__}: {exc}"[:200]
        _AI_PANEL_CACHE.update(at=_time.monotonic(), data=data)
    gem: dict[str, Any]
    try:
        gem = await asyncio.to_thread(runner.gem.status, runner.redis_client.list_closed_trades(limit=2000))
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        gem = {"enabled": runner.gem.enabled, "error": f"{type(exc).__name__}: {exc}"[:200]}
    return {"scorecard": runner.ai.status(), "gem": gem, **_AI_PANEL_CACHE["data"]}


@app.get("/api/v1/rulebooks/chart", status_code=status.HTTP_200_OK)
async def rulebooks_chart(symbol: str = "CRUDEOILM", day: str | None = None) -> dict[str, Any]:
    """Day chart for the dashboard: candles, levels, session ranges, swings, signals and every book's trades."""
    runner = _ensure_engine_runner()
    if day is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    try:
        return await asyncio.to_thread(runner.rules.chart, normalize_base_symbol(symbol), day)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"bars": [], "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/rulebooks/status", status_code=status.HTTP_200_OK)
async def rulebooks_status() -> dict[str, Any]:
    """Rejection and session-breakout paper books (read only)."""
    runner = _ensure_engine_runner()
    try:
        return await asyncio.to_thread(runner.rules.status)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"enabled": runner.rules.enabled, "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/ctb/status", status_code=status.HTTP_200_OK)
async def ctb_status() -> dict[str, Any]:
    """Candlestick Trading Bible standalone paper book (read only)."""
    runner = _ensure_engine_runner()
    try:
        return await asyncio.to_thread(runner.ctb.status)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"enabled": runner.ctb.enabled, "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/v1/rulebooks/candles", status_code=status.HTTP_200_OK)
async def rulebooks_candles(day: str, tf: int, symbol: str = "CRUDEOILM", earlier: bool = False) -> dict[str, Any]:
    """5m / 15m / 1h candles of one day, or of the days before it, for the Rule books chart (display only)."""
    runner = _ensure_engine_runner()
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD") from exc
    if tf not in (5, 15, 60) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(status_code=400, detail="tf must be 5, 15 or 60 and day YYYY-MM-DD")
    try:
        return await asyncio.to_thread(runner.rules.candles, normalize_base_symbol(symbol), day, tf, earlier)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"bars": [], "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/v1/rulebooks/analysis", status_code=status.HTTP_200_OK)
async def rulebooks_analysis(day: str, symbol: str = "CRUDEOILM") -> dict[str, Any]:
    """Analysis chart at the close of `day` and the next session's plan (display only; nothing trades)."""
    runner = _ensure_engine_runner()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD") from exc
    try:
        return await asyncio.to_thread(runner.rules.analysis, normalize_base_symbol(symbol), day)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"day": day, "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/v1/rulebooks/dayplan", status_code=status.HTTP_200_OK)
async def rulebooks_day_plan(day: str, symbol: str = "CRUDEOILM") -> dict[str, Any]:
    """Today's long and short plans, each one's live state and what to do now (display only; nothing trades)."""
    runner = _ensure_engine_runner()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD") from exc
    try:
        return await asyncio.to_thread(runner.rules.day_plan, normalize_base_symbol(symbol), day)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"day": day, "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/v1/rulebooks/patterns", status_code=status.HTTP_200_OK)
async def rulebooks_patterns(day: str, tf: int = 15, symbol: str = "CRUDEOILM", basis: str = "PRIOR_DAY") -> dict[str, Any]:
    """Chart patterns, prior vs live CPR and long / short trade plans for the Rule books chart (research, display only)."""
    runner = _ensure_engine_runner()
    if tf not in (5, 15, 60) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or basis not in ("PRIOR_DAY", "SESSION"):
        raise HTTPException(status_code=400, detail="tf must be 5, 15 or 60, day YYYY-MM-DD, basis PRIOR_DAY or SESSION")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD") from exc
    try:
        return await asyncio.to_thread(runner.rules.patterns, normalize_base_symbol(symbol), day, tf, basis)
    except Exception as exc:  # noqa: BLE001 - the panel shows what it has
        return {"patterns": [], "plans": None, "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/live/tick", status_code=status.HTTP_200_OK)
async def live_tick() -> dict[str, Any]:
    """Live price and the candle in progress for the charts (in memory, display only)."""
    return _ensure_engine_runner().manual.tick()


@app.get("/api/orderflow/live", status_code=status.HTTP_200_OK)
async def orderflow_live() -> dict[str, Any]:
    """Live FULL-mode order flow snapshot (15m + 1m delta, CVD, book, OI, lean & signal checks). View only."""
    from engine_runner import is_mcx_market_open

    runner = _ensure_engine_runner()
    market_open = is_mcx_market_open(runner._clock())
    ws_state = getattr(runner.stream, "ws_state", "")
    flow = getattr(runner.stream, "flow", None)
    if flow is None:
        return {
            "enabled": False, "ready": False, "reason": "ORDER_FLOW is off",
            "market_open": market_open, "websocket": ws_state,
            "series_15m": [], "series_1m": [], "recent_signals": [], "recent_calls": [],
            "trade_calls": {"active": None, "today": [], "status_note": "ORDER_FLOW is off",
                            "stats": {"total": 0, "wins": 0, "losses": 0, "be": 0, "net_pts": 0.0, "net_inr": 0.0}},
        }
    return {**flow.snapshot(), "market_open": market_open, "websocket": ws_state}


@app.get("/api/paper/trades", status_code=status.HTTP_200_OK)
async def paper_trades_status() -> dict[str, Any]:
    """Live price, every open paper trade (manual and auto) and today's manual trades (read only)."""
    runner = _ensure_engine_runner()
    return await asyncio.to_thread(runner.manual.status)


async def _paper_action(fn: Any, *args: Any) -> dict[str, Any]:
    runner = _ensure_engine_runner()
    try:
        async with runner.trade_lock:
            return await asyncio.to_thread(fn, *args)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except (RuntimeError, KeyError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.post("/api/paper/order", status_code=status.HTTP_200_OK)  # owner 29 Nov: paper only, no admin key
async def paper_manual_order(payload: dict[str, Any]) -> dict[str, Any]:
    """Manual PAPER trade at the live price: {"side": "BUY|SELL", "lots": 1}. Never a real order."""
    runner = _ensure_engine_runner()
    return await _paper_action(runner.manual.order, str(payload.get("side") or ""), payload.get("lots") or 1)


@app.post("/api/paper/exit", status_code=status.HTTP_200_OK)  # owner 29 Nov: paper only, no admin key
async def paper_manual_exit(payload: dict[str, Any]) -> dict[str, Any]:
    """Exit one open PAPER trade, manual or auto, at the live price: {"ledger": ..., "trade_id": ...}."""
    runner = _ensure_engine_runner()
    return await _paper_action(runner.manual.exit, str(payload.get("ledger") or ""), str(payload.get("trade_id") or ""))


@app.get("/api/live/status", status_code=status.HTTP_200_OK)
async def live_orders_status() -> dict[str, Any]:
    """Read-only status of the 1-lot live Kite order manager (positions, SL orders, static IP)."""
    runner = _ensure_engine_runner()
    try:
        return await asyncio.to_thread(runner.live_orders.status)
    except Exception as exc:  # noqa: BLE001
        return {"live_env_enabled": False, "error": f"{type(exc).__name__}: {exc}"[:200]}


@app.get("/api/live/egress-ip", status_code=status.HTTP_200_OK)
async def live_egress_ip() -> dict[str, Any]:
    """Check the instance's live outbound IPv4 address for Zerodha Kite static IP whitelisting."""
    runner = _ensure_engine_runner()
    return await asyncio.to_thread(runner.live_orders.check_outbound_ip, force=True)


@app.post("/api/live/config", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def update_live_order_config(payload: dict[str, Any]) -> dict[str, Any]:
    """Update live settings (auto_engine, symbol: CRUDEOIL|CRUDEOILM, lots, product: MIS|NRML)."""
    runner = _ensure_engine_runner()
    try:
        raw_lots = payload.get("lots")
        lots_val = int(raw_lots) if raw_lots not in (None, "") else None
        return runner.live_orders.configure(
            auto_engine=payload.get("auto_engine"),
            symbol=payload.get("symbol"),
            product=payload.get("product"),
            lots=lots_val,
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@app.post("/api/live/order", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def place_live_order_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    """Place a live MCX crude order (CRUDEOIL max 1 lot; CRUDEOILM 1..max_mini_lots) + broker SL-M via Zerodha Kite."""
    runner = _ensure_engine_runner()
    try:
        raw_sl = payload.get("stop_loss")
        sl_val = float(raw_sl) if raw_sl not in (None, "") else None
        raw_tgt = payload.get("target")
        tgt_val = float(raw_tgt) if raw_tgt not in (None, "") else None
        raw_lim = payload.get("limit_price")
        lim_val = float(raw_lim) if raw_lim not in (None, "") else None
        raw_lots = payload.get("lots")
        lots_val = int(raw_lots) if raw_lots not in (None, "") else None
        return await asyncio.to_thread(
            runner.live_orders.place_order,
            side=str(payload.get("side") or ""),
            lots=lots_val,
            symbol=payload.get("symbol"),
            order_type=str(payload.get("order_type") or "MARKET"),
            limit_price=lim_val,
            stop_loss=sl_val,
            target=tgt_val,
            product=payload.get("product"),
            source="MANUAL_UI",
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.post("/api/live/close", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin_key)])
async def close_live_order_endpoint(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Manual emergency close: cancel pending Kite SL/open orders and flatten any open MCX crude position."""
    runner = _ensure_engine_runner()
    body = payload or {}
    try:
        return await asyncio.to_thread(
            runner.live_orders.close_position,
            symbol=body.get("symbol"),
            reason=str(body.get("reason") or "MANUAL_CLOSE"),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.post("/api/admin/ai/suggestions/decision", dependencies=[Depends(require_admin_key)])
async def decide_ai_suggestion(payload: dict[str, Any]) -> dict[str, Any]:
    """Owner's decision on one suggestion: {"id": "stop_atr=2.5", "status": "APPROVED|REJECTED|TESTED", "note": "..."}.
    Records the decision only; the engine setting changes only when the owner sets CMV_* and redeploys."""
    from ai import ledger

    bucket = _reports_bucket()
    led = await asyncio.to_thread(ledger.load, bucket)
    try:
        e = ledger.decide(led, str(payload.get("id") or ""), str(payload.get("status") or ""), str(payload.get("note") or ""),
                          datetime.now(IST_TZ).isoformat())
    except KeyError:
        raise HTTPException(status_code=404, detail="no such suggestion")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await asyncio.to_thread(ledger.save, bucket, led)
    _AI_PANEL_CACHE["data"] = None
    flag = e["backtest_flag"].removeprefix("--set ")
    k, _, v = flag.partition("=")
    return {**e, "to_apply": f"--update-env-vars CMV_{k.upper()}={v}" if e["status"] == "APPROVED" else None}


@app.get("/api/v1/ai/scorecard")
async def get_ai_scorecard() -> dict[str, Any]:
    """AI live check: today's verdict counts and how its verdicts did on CMV trades that closed (shown, never acted on)."""
    runner = _ensure_engine_runner()
    return runner.ai.status()


@app.get("/api/v1/feed")
async def get_live_feed(limit: int = 60, since: int = 0) -> dict[str, Any]:
    """What the engine sees and decides, newest first. `since` returns only items newer than that id."""
    runner = _ensure_engine_runner()
    return runner.feed.recent(limit=max(1, min(limit, 200)), since_id=max(0, since))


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
        limits={"max_risk_pct": risk_limits.MAX_RISK_FRACTION * 100, "max_loss_pct": risk_limits.MAX_DAILY_LOSS_FRACTION * 100,
                "max_open": risk_limits.MAX_OPEN_POSITIONS},
        engine=runner.cfg.to_dict(),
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
        books={b.upper(): {"open": brc.list_open_positions(), "closed": brc.list_closed_trades(limit=200)}
               for b, brc in runner.rules.books.items()},
    )


@app.get("/healthz")
async def health_check() -> dict[str, Any]:
    """Liveness probe. Always cheap and always 200 while the process is up."""
    return {"status": "ok", "service": "mcx-cmv-engine", "region": GCP_REGION}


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


@app.get("/api/v1/backtest/report", status_code=status.HTTP_200_OK)
async def backtest_report_endpoint(trades: bool = False) -> dict[str, Any]:
    """The stored cmv backtest report (research/cmv_backtest.py --bucket). Trade lists only on request."""
    from cmv import report as cmv_report

    rep = await asyncio.to_thread(cmv_report.load_backtest, _reports_bucket())
    if rep is None:
        raise HTTPException(status_code=404, detail="No backtest report stored yet (run research/cmv_backtest.py --bucket).")
    if not trades:
        for r in rep.get("runs", {}).values():
            r.pop("trade_list", None)
    return rep


@app.get("/api/v1/cmv/chart", status_code=status.HTTP_200_OK)
async def cmv_chart_endpoint(symbol: str = "CRUDEOILM") -> dict[str, Any]:
    """Live CMV chart data: closed 15m bars of M1 with MA lines, breakout range, M1-M2 spread and curve value, the live
    price, today's trades and the open trade. Served from memory; refreshed by the engine at every bar close."""
    runner = _ensure_engine_runner()
    return await asyncio.to_thread(runner.chart, symbol)


@app.get("/api/v1/watchdog", status_code=status.HTTP_200_OK)
async def watchdog_endpoint() -> dict[str, Any]:
    """Live paper results of the cmv engine next to the backtest run that matches the live configuration."""
    from cmv import report as cmv_report

    runner = _ensure_engine_runner()
    rc = _ensure_redis_client()
    try:
        bt = await asyncio.to_thread(cmv_report.load_backtest, _reports_bucket())
    except HTTPException:
        bt = None
    return cmv_report.watchdog(rc.list_closed_trades(limit=1000), bt, runner.cfg)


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
    """Cloud Scheduler endpoint (11:30 PM IST): Settles open positions and flushes to BigQuery."""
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
    try:  # daily backup of the Rule books chart: candles + candle-by-candle tags, levels, signals, every book's trades
        report["rulebooks_backup"] = await asyncio.to_thread(runner.rules.save_day, "CRUDEOILM", day.isoformat(), bucket)
    except Exception as exc:  # noqa: BLE001 - the backup must never break the daily close
        report["rulebooks_backup"] = {"saved": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
    if runner.ai.enabled:  # Gemini end-of-day review: suggestions only, each one backtested before anything changes
        from ai import day_review

        try:
            entries = await asyncio.to_thread(daily_jobs.read_journal, bucket, [day])
            review = await asyncio.to_thread(day_review.review_day, entries, client=runner.ai.client,
                                             model=runner.ai.model, cfg=runner.cfg, day=day.isoformat())
        except Exception as exc:  # noqa: BLE001 - the review must never break the daily close
            review = {"event": "AI_DAY_REVIEW", "day": day.isoformat(), "status": "ERROR", "error": str(exc)[:300]}
        report["gemini_review"] = review
        runner.journal.record(review)
        runner.journal.flush()
        if review.get("status") == "OK" and review.get("suggestions"):
            from ai import ledger

            try:  # keep every suggestion across days; the backtest and the owner decide on them later
                led = await asyncio.to_thread(ledger.load, bucket)
                review["ledger_ids"] = ledger.add_review(led, review)
                await asyncio.to_thread(ledger.save, bucket, led)
            except Exception as exc:  # noqa: BLE001
                review["ledger_error"] = str(exc)[:200]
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
    snap = feed.session.snapshot()
    connected = bool(feed.session.is_active and feed.kite is not None and api_key and access_token)

    tick_source, tick_ltp = "NO_LIVE_DATA", None
    if connected:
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
        **snap,
        "ws_state": getattr(runner.stream, "ws_state", "UNKNOWN"),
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

    runner.on_session_activated()
    await runner.run_single_cycle()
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

    runner.on_session_activated()
    cycle = await runner.run_single_cycle()
    session_info["initial_live_cycle"] = cycle
    return session_info


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, workers=1)

