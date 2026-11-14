"""Asynchronous Telegram Alerting and Trade Control Module (`telegram_webhook.py`).

Provides:
1. `dispatch_council_alert(audit_decision, metrics)`:
   - Uses `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (from environment or GCP Secret Manager)
     to send formatted Markdown compliance audit summaries (`quant_audit`, `risk_audit`,
     `macro_audit`, `execution_audit`, `consensus`) and quantitative metrics to the Telegram channel.
   - Includes interactive inline action buttons:
       [ "✅ Execute via Broker" ]  |  [ "❌ Dismiss" ]
2. FastAPI webhook route (`POST /api/telegram/webhook`):
   - Securely validates and processes user button interactions (`callback_query`) to execute
     approved MCX Crude Oil (`CRUDEOIL` / `CRUDEOILM`) trades or dismiss alerts.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
import hmac
import json
import logging
import os
from typing import Any, Final, Literal
from urllib import request as urllib_request
import uuid

from fastapi import APIRouter, Header, HTTPException, Request, status

from core.config import get_config
from core.contracts import CRUDEOIL, CRUDEOILM, get_contract_specs, normalize_base_symbol
from services.redis_client import KEY_PREFIX, MemorystoreRedisClient, PaperPosition

logger = logging.getLogger("mcxagent.telegram_webhook")

EXECUTE_BROKER_BUTTON_TEXT: Final[str] = "✅ Execute via Broker"
DISMISS_BUTTON_TEXT: Final[str] = "❌ Dismiss"
PENDING_COUNCIL_ALERTS_HASH_KEY: Final[str] = f"{KEY_PREFIX}:paper:pending_signals"

router = APIRouter(tags=["telegram-webhook"])


@dataclass(frozen=True, slots=True)
class StagedCouncilAlert:
    """Staged council compliance audit alert awaiting operator button interaction."""

    signal_id: str
    symbol: str
    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    decision: str
    unanimous_consensus: bool
    votes_for_approve: int
    total_agents: int
    entry_price: float
    entry_range_low: float
    entry_range_high: float
    stop_loss: float
    target_t1: float
    target_t2: float
    target_t3: float
    lots: int
    expectancy_r: float
    atr_14: float
    cpr_width_pct: float
    poc_price: float
    total_risk_inr: float
    summary_rationale: str
    status: Literal["PENDING", "EXECUTED", "APPROVED", "DISMISSED"]
    created_at: str
    executed_order_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StagedCouncilAlert:
        direction_raw = str(data.get("direction", "LONG")).upper()
        direction: Literal["LONG", "SHORT", "NO_TRADE"] = (
            direction_raw if direction_raw in ("LONG", "SHORT", "NO_TRADE") else "LONG"  # type: ignore[assignment]
        )
        return cls(
            signal_id=str(data["signal_id"]),
            symbol=str(data.get("symbol", "CRUDEOIL")),
            direction=direction,
            decision=str(data.get("decision", "APPROVE")),
            unanimous_consensus=bool(data.get("unanimous_consensus", True)),
            votes_for_approve=int(data.get("votes_for_approve", 4)),
            total_agents=int(data.get("total_agents", 4)),
            entry_price=float(data.get("entry_price", 0.0)),
            entry_range_low=float(data.get("entry_range_low", data.get("entry_price", 0.0))),
            entry_range_high=float(data.get("entry_range_high", data.get("entry_price", 0.0))),
            stop_loss=float(data.get("stop_loss", 0.0)),
            target_t1=float(data.get("target_t1", data.get("target_price", 0.0))),
            target_t2=float(data.get("target_t2", data.get("target_price", 0.0))),
            target_t3=float(data.get("target_t3", data.get("target_price", 0.0))),
            lots=int(data.get("lots", 1)),
            expectancy_r=float(data.get("expectancy_r", 0.0)),
            atr_14=float(data.get("atr_14", 0.0)),
            cpr_width_pct=float(data.get("cpr_width_pct", 0.0)),
            poc_price=float(data.get("poc_price", 0.0)),
            total_risk_inr=float(data.get("total_risk_inr", 0.0)),
            summary_rationale=str(data.get("summary_rationale", data.get("rationale", ""))),
            status=data.get("status", "PENDING"),
            created_at=str(data.get("created_at", datetime.now(timezone.utc).isoformat())),
            executed_order_id=data.get("executed_order_id") or data.get("committed_trade_id"),
        )


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, dict):
        return dict(obj)
    raise TypeError(f"Unsupported object type for dictionary conversion: {type(obj)!r}")


def _resolve_telegram_credentials(
    bot_token: str | None = None,
    chat_id: str | None = None,
) -> tuple[str, str]:
    """Resolve `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from arguments, environment, or Secret Manager."""
    resolved_token = bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
    resolved_chat = chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")

    if not resolved_token or not resolved_chat:
        try:
            cfg = get_config(allow_env_fallback=True)
            resolved_token = resolved_token or cfg.telegram_bot_token
            resolved_chat = resolved_chat or cfg.telegram_chat_id
        except Exception:
            pass

    return resolved_token, resolved_chat


def build_council_inline_keyboard(signal_id: str) -> dict[str, Any]:
    """Build Telegram InlineKeyboardMarkup with ('✅ Execute via Broker', '❌ Dismiss')."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": EXECUTE_BROKER_BUTTON_TEXT,
                    "callback_data": f"execute_broker:{signal_id}",
                },
                {
                    "text": DISMISS_BUTTON_TEXT,
                    "callback_data": f"dismiss:{signal_id}",
                },
            ]
        ]
    }


def format_council_audit_markdown(
    audit_dict: dict[str, Any],
    metrics_dict: dict[str, Any],
    staged: StagedCouncilAlert,
) -> str:
    """Format a zero-hallucination Markdown compliance audit summary for Telegram."""
    spec = get_contract_specs(staged.symbol)
    consensus = audit_dict.get("consensus") or audit_dict
    quant_audit = audit_dict.get("quant_audit") or {}
    risk_audit = audit_dict.get("risk_audit") or {}
    macro_audit = audit_dict.get("macro_audit") or {}
    exec_audit = audit_dict.get("execution_audit") or {}

    dir_icon = "🟢" if staged.direction == "LONG" else ("🔴" if staged.direction == "SHORT" else "⚪")
    cpr_comp_flag = "YES (Narrow Breakout)" if metrics_dict.get("cpr_is_compressed") else "NO (Standard)"

    lines = [
        f"{dir_icon} *MCX ZERO-HALLUCINATION COMPLIANCE AUDIT*",
        f"*Signal ID:* `{staged.signal_id}`",
        f"*Contract:* `{spec.symbol}` ({spec.lot_size} BBL | ₹{spec.point_multiplier}/pt)",
        f"*Consensus:* *{staged.decision}* (`{staged.votes_for_approve}/{staged.total_agents}` Unanimous={staged.unanimous_consensus})",
        f"*Direction:* *{staged.direction}* | *Expectancy:* `{staged.expectancy_r:.3f}R` (Gate `>= 0.35R`)",
        "",
        "📐 *PRE-CALCULATED QUANT METRICS*",
        f"• *14-Period ATR:* `{staged.atr_14:.2f} pts`",
        f"• *CPR Width:* `{staged.cpr_width_pct:.4f}%` | *Compressed:* `{cpr_comp_flag}`",
        f"• *Volume Profile POC:* `₹{staged.poc_price:.2f}`",
        "",
        "🎯 *EXECUTION SPECIALIST LEVELS (1 LOT)*",
        f"• *Entry Price:* `₹{staged.entry_price:.2f}` (Band `₹{staged.entry_range_low:.2f} – ₹{staged.entry_range_high:.2f}`)",
        f"• *Stop Loss (1.2x ATR):* `₹{staged.stop_loss:.2f}` (Risk: `-₹{staged.total_risk_inr:,.2f}` on ₹20,000 baseline)",
        f"• *Take Profit T1 / T2 / T3:* `₹{staged.target_t1:.2f}` / `₹{staged.target_t2:.2f}` / `₹{staged.target_t3:.2f}`",
        "",
        "🛡 *4-AGENT COMPLIANCE VOTES*",
        f"• *Quant Analyst:* `{quant_audit.get('vote', 'APPROVE')}`",
        f"• *Risk Manager:* `{risk_audit.get('vote', 'APPROVE')}`",
        f"• *Macro & RAG Strategist:* `{macro_audit.get('vote', 'APPROVE')}`",
        f"• *Execution Specialist:* `{exec_audit.get('vote', 'APPROVE')}`",
        "",
        f"📋 *Summary:* _{consensus.get('summary_rationale', staged.summary_rationale)}_",
    ]
    return "\n".join(lines)


class TelegramControlService:
    """Asynchronous Telegram alerting and webhook trade execution controller."""

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
        webhook_secret: str | None = None,
        redis_client: MemorystoreRedisClient | None = None,
        http_sender: Any | None = None,
    ) -> None:
        resolved_token, resolved_chat = _resolve_telegram_credentials(bot_token, chat_id)
        self.bot_token = resolved_token
        self.chat_id = resolved_chat
        self.webhook_secret = (
            webhook_secret
            if webhook_secret is not None
            else os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
        )
        self.redis_client = redis_client
        self._http_sender = http_sender
        self._local_alerts: dict[str, str] = {}

    def _ensure_redis(self) -> MemorystoreRedisClient:
        if self.redis_client is None:
            self.redis_client = MemorystoreRedisClient()
            self.redis_client.initialize_paper_ledger(force_reset=False)
        return self.redis_client

    def save_staged_alert(self, alert: StagedCouncilAlert) -> None:
        serialized = json.dumps(alert.to_dict(), separators=(",", ":"))
        self._local_alerts[alert.signal_id] = serialized
        try:
            redis_client = self._ensure_redis()
            redis_client.client.hset(
                PENDING_COUNCIL_ALERTS_HASH_KEY,
                alert.signal_id,
                serialized,
            )
        except Exception as exc:
            logger.debug("Redis save_staged_alert fell back to local dict: %s", exc)

    def get_staged_alert(self, signal_id: str) -> StagedCouncilAlert | None:
        raw: str | None = None
        try:
            redis_client = self._ensure_redis()
            raw = redis_client.client.hget(PENDING_COUNCIL_ALERTS_HASH_KEY, signal_id)
        except Exception as exc:
            logger.debug("Redis get_staged_alert fell back to local dict: %s", exc)
        if not raw:
            raw = self._local_alerts.get(signal_id)
        return StagedCouncilAlert.from_dict(json.loads(raw)) if raw else None

    def _call_telegram_api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._http_sender is not None:
            return self._http_sender(method, payload)

        token, _ = _resolve_telegram_credentials(self.bot_token, self.chat_id)
        if not token:
            logger.info(
                "TELEGRAM_BOT_TOKEN not set; returning simulated response for method=%s.",
                method,
            )
            return {"ok": True, "simulated": True, "method": method, "payload": payload}

        url = f"https://api.telegram.org/bot{token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib_request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    async def dispatch_council_alert(
        self,
        audit_decision: dict[str, Any] | Any,
        metrics: dict[str, Any] | Any | None = None,
        *,
        chat_id: str | None = None,
        signal_id: str | None = None,
    ) -> dict[str, Any]:
        """Format and send a Markdown compliance audit summary with inline action buttons to Telegram."""
        audit_dict = _to_plain_dict(audit_decision)
        metrics_dict = _to_plain_dict(metrics) if metrics is not None else dict(audit_dict.get("quant_metrics") or {})

        raw_symbol = str(
            audit_dict.get("symbol")
            or metrics_dict.get("symbol")
            or (audit_dict.get("consensus") or {}).get("symbol")
            or "CRUDEOIL"
        )
        base_symbol = normalize_base_symbol(raw_symbol)
        spec = get_contract_specs(base_symbol)
        multiplier = float(spec["pnl_multiplier"])

        exec_plan = audit_dict.get("execution_plan") or (audit_dict.get("execution_audit") or {}).get("metrics_evaluated") or {}
        consensus = audit_dict.get("consensus") or audit_dict

        direction_raw = str(
            consensus.get("direction")
            or audit_dict.get("direction")
            or exec_plan.get("direction")
            or metrics_dict.get("signal")
            or "LONG"
        ).upper()
        direction: Literal["LONG", "SHORT", "NO_TRADE"] = (
            direction_raw if direction_raw in ("LONG", "SHORT", "NO_TRADE") else "LONG"  # type: ignore[assignment]
        )

        entry_price = round(float(exec_plan.get("entry_price", metrics_dict.get("entry_price", metrics_dict.get("latest_close", 0.0)))), 2)
        stop_loss = round(float(exec_plan.get("stop_loss", metrics_dict.get("stop_loss", 0.0))), 2)
        risk_pts = max(abs(entry_price - stop_loss), 1.0)
        band_half = max(round(risk_pts * 0.10, 2), 1.0)

        entry_low = round(float(exec_plan.get("entry_range_low", entry_price - band_half)), 2)
        entry_high = round(float(exec_plan.get("entry_range_high", entry_price + band_half)), 2)

        primary_target = float(exec_plan.get("take_profit_t2", metrics_dict.get("target_price", entry_price + risk_pts * 2.4)))
        reward_pts = max(abs(primary_target - entry_price), risk_pts * 1.5)
        sign = 1.0 if direction != "SHORT" else -1.0

        t1 = round(float(exec_plan.get("take_profit_t1", entry_price + sign * max(risk_pts, reward_pts * 0.5))), 2)
        t2 = round(float(exec_plan.get("take_profit_t2", entry_price + sign * reward_pts)), 2)
        t3 = round(float(exec_plan.get("take_profit_t3", entry_price + sign * (reward_pts * 1.5))), 2)

        lots = max(int(exec_plan.get("lots", 1) or 1), 1)
        total_risk_inr = round(float(exec_plan.get("total_risk_inr", risk_pts * multiplier * lots)), 2)

        resolved_signal_id = signal_id or f"sig_{uuid.uuid4().hex[:10]}"
        staged = StagedCouncilAlert(
            signal_id=resolved_signal_id,
            symbol=base_symbol,
            direction=direction,
            decision=str(consensus.get("decision", audit_dict.get("decision", "APPROVE"))),
            unanimous_consensus=bool(consensus.get("unanimous_consensus", audit_dict.get("unanimous_consensus", True))),
            votes_for_approve=int(consensus.get("votes_for_approve", audit_dict.get("votes_for_approve", 4))),
            total_agents=int(consensus.get("total_agents", audit_dict.get("total_agents", 4))),
            entry_price=entry_price,
            entry_range_low=entry_low,
            entry_range_high=entry_high,
            stop_loss=stop_loss,
            target_t1=t1,
            target_t2=t2,
            target_t3=t3,
            lots=lots,
            expectancy_r=round(float(consensus.get("expectancy_r", metrics_dict.get("expectancy_r", 0.0))), 4),
            atr_14=round(float(metrics_dict.get("atr_14", 0.0)), 4),
            cpr_width_pct=round(float(metrics_dict.get("cpr_width_pct", 0.0)), 4),
            poc_price=round(float(metrics_dict.get("poc_price", 0.0)), 4),
            total_risk_inr=total_risk_inr,
            summary_rationale=str(consensus.get("summary_rationale", audit_dict.get("summary_rationale", ""))),
            status="PENDING",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self.save_staged_alert(staged)

        markdown_text = format_council_audit_markdown(audit_dict, metrics_dict, staged)
        reply_markup = build_council_inline_keyboard(resolved_signal_id)
        _, resolved_chat = _resolve_telegram_credentials(self.bot_token, chat_id or self.chat_id)

        api_payload = {
            "chat_id": resolved_chat,
            "text": markdown_text,
            "parse_mode": "Markdown",
            "reply_markup": reply_markup,
        }
        telegram_response = await asyncio.to_thread(
            self._call_telegram_api,
            "sendMessage",
            api_payload,
        )

        return {
            "signal_id": resolved_signal_id,
            "symbol": base_symbol,
            "status": "DISPATCHED",
            "chat_id": resolved_chat,
            "markdown_summary": markdown_text,
            "reply_markup": reply_markup,
            "staged_alert": staged.to_dict(),
            "telegram_response": telegram_response,
        }

    def verify_webhook_secret(self, header_secret: str | None) -> bool:
        """Constant-time verification of `X-Telegram-Bot-Api-Secret-Token` when configured."""
        expected = self.webhook_secret or os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
        if not expected:
            return True
        if not header_secret:
            return False
        return hmac.compare_digest(expected.encode("utf-8"), header_secret.encode("utf-8"))

    async def process_webhook_update(
        self,
        update: dict[str, Any],
        *,
        secret_token_header: str | None = None,
    ) -> dict[str, Any]:
        """Securely process incoming Telegram webhook updates (`callback_query` or `message`)."""
        if not self.verify_webhook_secret(secret_token_header):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid Telegram webhook secret token.",
            )

        if "callback_query" in update and update["callback_query"]:
            return await self._process_callback_query(update["callback_query"])

        if "message" in update and update["message"]:
            msg = update["message"]
            text = str(msg.get("text", "")).strip()
            chat_id = str(msg.get("chat", {}).get("id", self.chat_id))
            if text.startswith("/portfolio") or text.startswith("/status"):
                redis_client = self._ensure_redis()
                summary = redis_client.get_portfolio_summary()
                reply_text = (
                    "📊 *MCX ₹20,000 Paper Ledger Summary*\n"
                    f"• *Effective Equity:* `₹{summary.get('effective_equity_inr', 20000.0):,.2f}`\n"
                    f"• *Realized PnL:* `₹{summary.get('realized_pnl_inr', 0.0):,.2f}`\n"
                    f"• *Unrealized PnL:* `₹{summary.get('unrealized_pnl_inr', 0.0):,.2f}`\n"
                    f"• *Open Positions:* `{summary.get('open_positions_count', 0)}`"
                )
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "sendMessage",
                    {"chat_id": chat_id, "text": reply_text, "parse_mode": "Markdown"},
                )
                return {"status": "COMMAND_HANDLED", "command": text, "portfolio": summary}

        return {"status": "IGNORED"}

    async def _process_callback_query(self, callback_query: dict[str, Any]) -> dict[str, Any]:
        """Process operator clicks on '✅ Execute via Broker' or '❌ Dismiss'."""
        callback_id = str(callback_query.get("id", ""))
        data = str(callback_query.get("data", ""))
        message = callback_query.get("message") or {}
        chat_id = str(message.get("chat", {}).get("id", self.chat_id))
        message_id = message.get("message_id")

        # Validate chat_id authorization if TELEGRAM_CHAT_ID is explicitly configured
        _, configured_chat_id = _resolve_telegram_credentials(self.bot_token, self.chat_id)
        if configured_chat_id and chat_id and str(chat_id) != str(configured_chat_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Unauthorized Telegram chat_id: {chat_id}",
            )

        if ":" not in data:
            return {"status": "INVALID_CALLBACK_DATA", "data": data}

        action_raw, signal_id = data.split(":", 1)
        action = action_raw.strip().lower()
        staged = self.get_staged_alert(signal_id)
        if staged is None:
            if callback_id:
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "answerCallbackQuery",
                    {"callback_query_id": callback_id, "text": f"Signal {signal_id} not found."},
                )
            return {"status": "SIGNAL_NOT_FOUND", "signal_id": signal_id}

        if staged.status != "PENDING":
            if callback_id:
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "answerCallbackQuery",
                    {"callback_query_id": callback_id, "text": f"Signal {signal_id} already {staged.status}."},
                )
            return {
                "status": f"ALREADY_{staged.status}",
                "signal_id": signal_id,
                "executed_order_id": staged.executed_order_id,
            }

        if action in ("execute_broker", "approve_1lot", "execute"):
            redis_client = self._ensure_redis()
            exec_side: Literal["LONG", "SHORT"] = "SHORT" if staged.direction == "SHORT" else "LONG"
            position: PaperPosition = redis_client.open_paper_position(
                symbol=staged.symbol,
                side=exec_side,
                entry_price=staged.entry_price,
                stop_loss=staged.stop_loss,
                target_price=staged.target_t2,
                lots=staged.lots,
                expectancy_r=staged.expectancy_r,
                strategy_tag="telegram_execute_via_broker",
            )

            updated_alert = StagedCouncilAlert(
                **{
                    **staged.to_dict(),
                    "status": "EXECUTED",
                    "executed_order_id": position.trade_id,
                }
            )
            self.save_staged_alert(updated_alert)

            if callback_id:
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback_id,
                        "text": f"✅ Executed via Broker: {staged.direction} {staged.lots} lot {staged.symbol} ({position.trade_id})",
                    },
                )
            if chat_id and message_id is not None:
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "editMessageReplyMarkup",
                    {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
                )

            return {
                "status": "EXECUTED_VIA_BROKER",
                "action": EXECUTE_BROKER_BUTTON_TEXT,
                "signal_id": signal_id,
                "symbol": staged.symbol,
                "direction": exec_side,
                "lots": staged.lots,
                "order_id": position.trade_id,
                "position": position.to_dict(),
            }

        if action in ("dismiss", "reject", "cancel"):
            updated_alert = StagedCouncilAlert(
                **{
                    **staged.to_dict(),
                    "status": "DISMISSED",
                }
            )
            self.save_staged_alert(updated_alert)

            if callback_id:
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback_id,
                        "text": f"❌ Signal {signal_id} dismissed.",
                    },
                )
            if chat_id and message_id is not None:
                await asyncio.to_thread(
                    self._call_telegram_api,
                    "editMessageReplyMarkup",
                    {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
                )

            return {
                "status": "SIGNAL_DISMISSED",
                "action": DISMISS_BUTTON_TEXT,
                "signal_id": signal_id,
                "symbol": staged.symbol,
            }

        return {"status": "UNKNOWN_ACTION", "action": action_raw, "signal_id": signal_id}


_DEFAULT_TELEGRAM_CONTROLLER: TelegramControlService | None = None


def get_telegram_controller(
    *,
    redis_client: MemorystoreRedisClient | None = None,
) -> TelegramControlService:
    """Return the singleton `TelegramControlService` instance."""
    global _DEFAULT_TELEGRAM_CONTROLLER
    if _DEFAULT_TELEGRAM_CONTROLLER is None:
        _DEFAULT_TELEGRAM_CONTROLLER = TelegramControlService(redis_client=redis_client)
    elif redis_client is not None and _DEFAULT_TELEGRAM_CONTROLLER.redis_client is None:
        _DEFAULT_TELEGRAM_CONTROLLER.redis_client = redis_client
    return _DEFAULT_TELEGRAM_CONTROLLER


async def dispatch_council_alert(
    audit_decision: dict[str, Any] | Any,
    metrics: dict[str, Any] | Any | None = None,
    *,
    chat_id: str | None = None,
    signal_id: str | None = None,
    redis_client: MemorystoreRedisClient | None = None,
) -> dict[str, Any]:
    """Module-level async dispatcher sending formatted Markdown council audit summaries to Telegram.

    Uses `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` and attaches inline buttons:
    - "✅ Execute via Broker"
    - "❌ Dismiss"
    """
    controller = get_telegram_controller(redis_client=redis_client)
    return await controller.dispatch_council_alert(
        audit_decision,
        metrics,
        chat_id=chat_id,
        signal_id=signal_id,
    )


@router.post("/api/telegram/webhook", status_code=status.HTTP_200_OK)
async def telegram_webhook_route(
    update: dict[str, Any],
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """FastAPI webhook route (`/api/telegram/webhook`) to securely process user button interactions."""
    controller = get_telegram_controller()
    return await controller.process_webhook_update(
        update,
        secret_token_header=x_telegram_bot_api_secret_token,
    )
