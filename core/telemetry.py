"""Phase 7: Structured JSON Telemetry & Cloud Logging Integration (`core/telemetry.py`).

Provides:
- `log_structured_event(...)`: Emits single-line structured JSON logs formatted for
  Google Cloud Logging (`severity`, `event`, `component`, `timestamp`, `latency_ms`,
  `symbol`, `decision`, `expectancy_r`, `slippage_pts`, `slippage_inr`, `realized_pnl_inr`,
  `current_equity_inr`, etc.) using `structlog` (when installed) or Python's standard
  `logging` module.
- `get_recent_telemetry_events(...)`: Returns the in-memory ring buffer of structured
  telemetry events for live inspection via `/api/analytics/live`.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
from typing import Any, Final

try:
    import structlog
except ImportError:  # pragma: no cover
    structlog = None  # type: ignore[assignment]

TELEMETRY_LOGGER_NAME: Final[str] = "mcxagent.telemetry"
_telemetry_logger = logging.getLogger(TELEMETRY_LOGGER_NAME)
_RECENT_TELEMETRY_EVENTS: deque[dict[str, Any]] = deque(maxlen=200)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    return str(obj)


def log_structured_event(
    event: str,
    *,
    severity: str = "INFO",
    component: str = "mcx-quant-council",
    latency_ms: float | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Emit a structured JSON log entry compatible with Google Cloud Logging."""
    payload: dict[str, Any] = {
        "severity": severity.upper(),
        "event": event,
        "component": component,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if latency_ms is not None:
        payload["latency_ms"] = round(float(latency_ms), 4)
    for k, v in fields.items():
        if isinstance(v, Decimal):
            payload[k] = float(v)
        else:
            payload[k] = v

    serialized = json.dumps(payload, default=_json_default, separators=(",", ":"))
    _RECENT_TELEMETRY_EVENTS.appendleft(json.loads(serialized))

    if structlog is not None:
        try:
            s_log = structlog.get_logger(TELEMETRY_LOGGER_NAME)
            s_log.msg(event, **payload)
            return payload
        except Exception:
            pass

    level = getattr(logging, severity.upper(), logging.INFO)
    _telemetry_logger.log(level, serialized)
    return payload


def get_recent_telemetry_events(limit: int = 50) -> list[dict[str, Any]]:
    """Return the most recent structured JSON telemetry events."""
    if limit <= 0:
        return []
    return list(_RECENT_TELEMETRY_EVENTS)[:limit]
