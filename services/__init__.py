"""Services package for Cloud Memorystore (Redis) state and Firestore/BigQuery persistence."""

from services.firestore_logger import (
    AgentLearningRecord,
    AuditTrailRecord,
    FirestoreBigQueryLogger,
)
from services.market_routines import (
    GlobalParitySnapshot,
    MarketLifecycleRoutineService,
    PostMarketCriticAgent,
    PostMarketRoutineReport,
    PreMarketRoutineReport,
)
from services.redis_client import (
    INITIAL_PAPER_CAPITAL_INR,
    ClosedPaperTrade,
    MemorystoreRedisClient,
    PaperPosition,
    TickData,
)
from services.telegram_bot import (
    APPROVE_BUTTON_LABEL,
    DISMISS_BUTTON_LABEL,
    MultiContractTarget,
    PendingTradeSignal,
    TelegramSignalBot,
    build_inline_approval_keyboard,
    compute_entry_range_and_targets,
    format_signal_alert_message,
)

__all__ = [
    "APPROVE_BUTTON_LABEL",
    "AgentLearningRecord",
    "AuditTrailRecord",
    "ClosedPaperTrade",
    "DISMISS_BUTTON_LABEL",
    "FirestoreBigQueryLogger",
    "GlobalParitySnapshot",
    "INITIAL_PAPER_CAPITAL_INR",
    "MarketLifecycleRoutineService",
    "MemorystoreRedisClient",
    "MultiContractTarget",
    "PaperPosition",
    "PendingTradeSignal",
    "PostMarketCriticAgent",
    "PostMarketRoutineReport",
    "PreMarketRoutineReport",
    "TelegramSignalBot",
    "TickData",
    "build_inline_approval_keyboard",
    "compute_entry_range_and_targets",
    "format_signal_alert_message",
]
