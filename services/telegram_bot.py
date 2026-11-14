"""Telegram Bot webhook handler and interactive institutional signal dispatcher.

Formats AI Council approved setups with:
- Exact Entry Range
- Stop Loss (price + risk in ₹ for CRUDEOILM and CRUDEOIL)
- Multi-Contract Targets (T1, T2, T3 with ₹ reward projections for CRUDEOILM ₹10/pt & CRUDEOIL ₹100/pt)
- Interactive inline keyboard buttons:
    [ ✅ APPROVE 1 LOT ]  |  [ ❌ DISMISS ]

Requires explicit manual operator sign-off before committing positions into the
Google Cloud Memorystore (Redis) ₹20,000 paper-trading ledger.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from typing import Any, Final, Literal
from urllib import request as urllib_request
import uuid

from core.contracts import CRUDEOIL, CRUDEOILM, get_contract_spec, normalize_base_symbol
from services.redis_client import KEY_PREFIX, MemorystoreRedisClient, PaperPosition

logger = logging.getLogger(__name__)

APPROVE_BUTTON_LABEL: Final[str] = "✅ APPROVE 1 LOT"
DISMISS_BUTTON_LABEL: Final[str] = "❌ DISMISS"
PENDING_SIGNALS_HASH_KEY: Final[str] = f"{KEY_PREFIX}:paper:pending_signals"


@dataclass(frozen=True, slots=True)
class MultiContractTarget:
    """Target level with point distance and INR valuation for CRUDEOILM (₹10/pt) and CRUDEOIL (₹100/pt)."""

    label: str
    price: float
    points: float
    r_multiple: float
    crudeoilm_inr: float
    crudeoil_inr: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PendingTradeSignal:
    """Staged trade signal awaiting manual operator approval via Telegram inline keyboard."""

    signal_id: str
    symbol: str
    direction: Literal["LONG", "SHORT"]
    entry_price: float
    entry_range_low: float
    entry_range_high: float
    stop_loss: float
    target_t1: float
    target_t2: float
    target_t3: float
    expectancy_r: float
    confidence_score: float
    rationale: str
    status: Literal["PENDING", "APPROVED", "DISMISSED"]
    created_at: str
    committed_trade_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingTradeSignal:
        return cls(
            signal_id=str(data["signal_id"]),
            symbol=str(data["symbol"]),
            direction=data["direction"],
            entry_price=float(data["entry_price"]),
            entry_range_low=float(data["entry_range_low"]),
            entry_range_high=float(data["entry_range_high"]),
            stop_loss=float(data["stop_loss"]),
            target_t1=float(data["target_t1"]),
            target_t2=float(data["target_t2"]),
            target_t3=float(data["target_t3"]),
            expectancy_r=float(data["expectancy_r"]),
            confidence_score=float(data["confidence_score"]),
            rationale=str(data.get("rationale", "")),
            status=data.get("status", "PENDING"),
            created_at=str(data["created_at"]),
            committed_trade_id=data.get("committed_trade_id"),
        )


def compute_entry_range_and_targets(
    *,
    direction: Literal["LONG", "SHORT"],
    entry_price: float,
    stop_loss: float,
    primary_target: float,
) -> tuple[tuple[float, float], list[MultiContractTarget]]:
    """Compute exact entry range and T1/T2/T3 multi-contract targets with ₹10/pt & ₹100/pt valuations."""
    risk_pts = max(abs(float(entry_price) - float(stop_loss)), 1.0)
    primary_reward_pts = max(abs(float(primary_target) - float(entry_price)), risk_pts * 1.5)

    # Entry band is +/- 10% of 1R (or minimum 1 tick = ₹1.00) around reference entry price
    band_half = max(round(risk_pts * 0.10, 2), 1.0)
    entry_low = round(entry_price - band_half, 2)
    entry_high = round(entry_price + band_half, 2)

    sign = 1.0 if direction == "LONG" else -1.0
    t1_pts = round(max(risk_pts * 1.0, primary_reward_pts * 0.5), 2)
    t2_pts = round(primary_reward_pts, 2)
    t3_pts = round(primary_reward_pts * 1.5, 2)

    mini_mult = float(CRUDEOILM.point_multiplier)  # ₹10/pt
    mega_mult = float(CRUDEOIL.point_multiplier)  # ₹100/pt

    targets = [
        MultiContractTarget(
            label="T1 (Conservative 1R / Scale-Out)",
            price=round(entry_price + sign * t1_pts, 2),
            points=t1_pts,
            r_multiple=round(t1_pts / risk_pts, 2),
            crudeoilm_inr=round(t1_pts * mini_mult, 2),
            crudeoil_inr=round(t1_pts * mega_mult, 2),
        ),
        MultiContractTarget(
            label="T2 (Primary Structural Target)",
            price=round(entry_price + sign * t2_pts, 2),
            points=t2_pts,
            r_multiple=round(t2_pts / risk_pts, 2),
            crudeoilm_inr=round(t2_pts * mini_mult, 2),
            crudeoil_inr=round(t2_pts * mega_mult, 2),
        ),
        MultiContractTarget(
            label="T3 (Runner Extension Target)",
            price=round(entry_price + sign * t3_pts, 2),
            points=t3_pts,
            r_multiple=round(t3_pts / risk_pts, 2),
            crudeoilm_inr=round(t3_pts * mini_mult, 2),
            crudeoil_inr=round(t3_pts * mega_mult, 2),
        ),
    ]
    return (entry_low, entry_high), targets


def build_inline_approval_keyboard(signal_id: str) -> dict[str, Any]:
    """Build Telegram InlineKeyboardMarkup with [ ✅ APPROVE 1 LOT ] and [ ❌ DISMISS ]."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"[ {APPROVE_BUTTON_LABEL} ]",
                    "callback_data": f"approve_1lot:{signal_id}",
                },
                {
                    "text": f"[ {DISMISS_BUTTON_LABEL} ]",
                    "callback_data": f"dismiss:{signal_id}",
                },
            ]
        ]
    }


def format_signal_alert_message(
    signal: PendingTradeSignal,
    targets: list[MultiContractTarget],
) -> str:
    """Format an institutional Telegram alert with Entry Range, Stop Loss, and Multi-Contract Targets."""
    spec = get_contract_spec(signal.symbol)
    risk_pts = round(abs(signal.entry_price - signal.stop_loss), 2)
    mini_risk_inr = round(risk_pts * float(CRUDEOILM.point_multiplier), 2)
    mega_risk_inr = round(risk_pts * float(CRUDEOIL.point_multiplier), 2)

    dir_emoji = "🟢" if signal.direction == "LONG" else "🔴"
    lines = [
        f"{dir_emoji} *MCX INSTITUTIONAL AI COUNCIL SIGNAL*",
        f"*Signal ID:* `{signal.signal_id}`",
        f"*Execution Contract:* `{spec.symbol}` ({spec.lot_size} BBL | ₹{spec.point_multiplier}/pt)",
        f"*Direction:* *{signal.direction}* | *Expectancy:* `{signal.expectancy_r:.2f}R` | *Confidence:* `{signal.confidence_score:.0%}`",
        "",
        "📍 *EXECUTION LEVELS*",
        f"• *Entry Range:* `₹{signal.entry_range_low:.2f} – ₹{signal.entry_range_high:.2f}` (Ref: `₹{signal.entry_price:.2f}`)",
        f"• *Stop Loss:* `₹{signal.stop_loss:.2f}` (`-{risk_pts:.2f} pts` | CRUDEOILM: `-₹{mini_risk_inr:,.0f}` | CRUDEOIL: `-₹{mega_risk_inr:,.0f}`)",
        "",
        "🎯 *MULTI-CONTRACT TARGETS (1 LOT)*",
    ]

    for tgt in targets:
        lines.append(
            f"• *{tgt.label}:* `₹{tgt.price:.2f}` (`+{tgt.points:.2f} pts` / `{tgt.r_multiple:.2f}R`)\n"
            f"   ↳ `CRUDEOILM (10 BBL)`: `+₹{tgt.crudeoilm_inr:,.0f}` | `CRUDEOIL (100 BBL)`: `+₹{tgt.crudeoil_inr:,.0f}`"
        )

    lines.extend(
        [
            "",
            f"🧠 *Risk Judge Rationale:* _{signal.rationale}_",
            "",
            "⚠️ *Manual Sign-Off Required:* Select an action below to commit 1 lot to the ₹20,000 Redis paper ledger.",
        ]
    )
    return "\n".join(lines)


class TelegramSignalBot:
    """Manages Telegram alert dispatch, staging pending signals, and handling manual approval webhooks."""

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        default_chat_id: str | None = None,
        redis_client: MemorystoreRedisClient | None = None,
        http_sender: Any | None = None,
    ) -> None:
        self.bot_token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.default_chat_id = default_chat_id or os.getenv("TELEGRAM_CHAT_ID", "")
        self.redis_client = redis_client
        self._http_sender = http_sender
        # Local fallback map if Redis is unreachable in unit tests
        self._local_pending: dict[str, str] = {}

    def _save_pending_signal(self, signal: PendingTradeSignal) -> None:
        serialized = json.dumps(signal.to_dict(), separators=(",", ":"))
        self._local_pending[signal.signal_id] = serialized
        if self.redis_client is not None:
            try:
                self.redis_client.client.hset(
                    PENDING_SIGNALS_HASH_KEY,
                    signal.signal_id,
                    serialized,
                )
            except Exception as exc:
                logger.debug("Redis pending signal save fell back to local memory: %s", exc)

    def get_pending_signal(self, signal_id: str) -> PendingTradeSignal | None:
        raw: str | None = None
        if self.redis_client is not None:
            try:
                raw = self.redis_client.client.hget(PENDING_SIGNALS_HASH_KEY, signal_id)
            except Exception as exc:
                logger.debug("Redis pending signal lookup fell back to local memory: %s", exc)
        if not raw:
            raw = self._local_pending.get(signal_id)
        return PendingTradeSignal.from_dict(json.loads(raw)) if raw else None

    def _post_telegram_api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Invoke Telegram Bot HTTP API (`sendMessage`, `answerCallbackQuery`, `editMessageText`)."""
        if self._http_sender is not None:
            return self._http_sender(method, payload)

        if not self.bot_token:
            logger.info(
                "Telegram bot token not configured; skipping live HTTP call for method=%s.",
                method,
            )
            return {"ok": True, "simulated": True, "method": method, "payload": payload}

        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib_request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    async def stage_and_send_signal_alert(
        self,
        *,
        symbol: str,
        direction: Literal["LONG", "SHORT"],
        entry_price: float,
        stop_loss: float,
        target_price: float,
        expectancy_r: float,
        confidence_score: float,
        rationale: str,
        chat_id: str | None = None,
        signal_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a verified trade setup in Redis and send an interactive approval alert to Telegram."""
        base_symbol = normalize_base_symbol(symbol)
        resolved_id = signal_id or f"sig_{uuid.uuid4().hex[:10]}"

        (entry_low, entry_high), targets = compute_entry_range_and_targets(
            direction=direction,
            entry_price=entry_price,
            stop_loss=stop_loss,
            primary_target=target_price,
        )

        pending = PendingTradeSignal(
            signal_id=resolved_id,
            symbol=base_symbol,
            direction=direction,
            entry_price=round(float(entry_price), 2),
            entry_range_low=entry_low,
            entry_range_high=entry_high,
            stop_loss=round(float(stop_loss), 2),
            target_t1=targets[0].price,
            target_t2=targets[1].price,
            target_t3=targets[2].price,
            expectancy_r=round(float(expectancy_r), 4),
            confidence_score=round(float(confidence_score), 4),
            rationale=rationale,
            status="PENDING",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self._save_pending_signal(pending)

        message_text = format_signal_alert_message(pending, targets)
        reply_markup = build_inline_approval_keyboard(resolved_id)
        target_chat = chat_id or self.default_chat_id

        api_payload = {
            "chat_id": target_chat,
            "text": message_text,
            "parse_mode": "Markdown",
            "reply_markup": reply_markup,
        }
        telegram_response = await asyncio.to_thread(
            self._post_telegram_api,
            "sendMessage",
            api_payload,
        )

        return {
            "signal_id": resolved_id,
            "status": "AWAITING_MANUAL_APPROVAL",
            "pending_signal": pending.to_dict(),
            "targets": [t.to_dict() for t in targets],
            "message_text": message_text,
            "reply_markup": reply_markup,
            "telegram_response": telegram_response,
        }

    async def handle_webhook_update(self, update: dict[str, Any]) -> dict[str, Any]:
        """Process an incoming Telegram webhook update (`callback_query` or command `message`)."""
        if "callback_query" in update and update["callback_query"]:
            return await self._handle_callback_query(update["callback_query"])

        if "message" in update and update["message"]:
            msg = update["message"]
            text = str(msg.get("text", "")).strip()
            chat_id = str(msg.get("chat", {}).get("id", self.default_chat_id))
            if text.startswith("/portfolio") or text.startswith("/status"):
                summary = (
                    self.redis_client.get_portfolio_summary()
                    if self.redis_client is not None
                    else {"baseline_capital_inr": 20000.0, "open_positions_count": 0}
                )
                reply_text = (
                    "📊 *MCX ₹20,000 Paper Ledger Summary*\n"
                    f"• *Effective Equity:* `₹{summary.get('effective_equity_inr', 20000.0):,.2f}`\n"
                    f"• *Realized PnL:* `₹{summary.get('realized_pnl_inr', 0.0):,.2f}`\n"
                    f"• *Unrealized PnL:* `₹{summary.get('unrealized_pnl_inr', 0.0):,.2f}`\n"
                    f"• *Open Positions:* `{summary.get('open_positions_count', 0)}`"
                )
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "sendMessage",
                    {"chat_id": chat_id, "text": reply_text, "parse_mode": "Markdown"},
                )
                return {"status": "COMMAND_HANDLED", "command": text, "portfolio": summary}

        return {"status": "IGNORED"}

    async def _handle_callback_query(self, callback_query: dict[str, Any]) -> dict[str, Any]:
        """Handle operator click on [ ✅ APPROVE 1 LOT ] or [ ❌ DISMISS ]."""
        callback_id = str(callback_query.get("id", ""))
        data = str(callback_query.get("data", ""))
        message = callback_query.get("message") or {}
        chat_id = str(message.get("chat", {}).get("id", self.default_chat_id))
        message_id = message.get("message_id")

        if ":" not in data:
            return {"status": "INVALID_CALLBACK_DATA", "data": data}

        action, signal_id = data.split(":", 1)
        pending = self.get_pending_signal(signal_id)
        if pending is None:
            if callback_id:
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "answerCallbackQuery",
                    {"callback_query_id": callback_id, "text": f"Signal {signal_id} not found."},
                )
            return {"status": "SIGNAL_NOT_FOUND", "signal_id": signal_id}

        if pending.status != "PENDING":
            if callback_id:
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback_id,
                        "text": f"Signal {signal_id} already {pending.status}.",
                    },
                )
            return {
                "status": f"ALREADY_{pending.status}",
                "signal_id": signal_id,
                "committed_trade_id": pending.committed_trade_id,
            }

        if action == "approve_1lot":
            if self.redis_client is None:
                raise RuntimeError("MemorystoreRedisClient is required to commit approved paper trades.")

            position: PaperPosition = self.redis_client.open_paper_position(
                symbol=pending.symbol,
                side=pending.direction,
                entry_price=pending.entry_price,
                stop_loss=pending.stop_loss,
                target_price=pending.target_t2,
                lots=1,
                expectancy_r=pending.expectancy_r,
                strategy_tag="telegram_approved_ai_council",
            )

            updated_signal = PendingTradeSignal(
                **{
                    **pending.to_dict(),
                    "status": "APPROVED",
                    "committed_trade_id": position.trade_id,
                }
            )
            self._save_pending_signal(updated_signal)

            if callback_id:
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback_id,
                        "text": f"✅ Approved 1 Lot {pending.symbol} ({position.trade_id})",
                    },
                )
            if chat_id and message_id is not None:
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "editMessageReplyMarkup",
                    {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
                )

            return {
                "status": "COMMITTED_TO_REDIS_LEDGER",
                "signal_id": signal_id,
                "lots": 1,
                "position": position.to_dict(),
            }

        if action == "dismiss":
            updated_signal = PendingTradeSignal(
                **{
                    **pending.to_dict(),
                    "status": "DISMISSED",
                }
            )
            self._save_pending_signal(updated_signal)

            if callback_id:
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback_id,
                        "text": f"❌ Signal {signal_id} dismissed.",
                    },
                )
            if chat_id and message_id is not None:
                await asyncio.to_thread(
                    self._post_telegram_api,
                    "editMessageReplyMarkup",
                    {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
                )

            return {
                "status": "SIGNAL_DISMISSED",
                "signal_id": signal_id,
            }

        return {"status": "UNKNOWN_ACTION", "action": action, "signal_id": signal_id}
