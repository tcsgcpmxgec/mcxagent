"""Non-blocking asynchronous persistence service streaming closed trades, audit trails,
and agent learnings to Google Cloud Firestore (Native Mode) and Google Cloud BigQuery.

All persistence calls dispatch strictly to background workers (`asyncio.create_task` and
a dedicated `ThreadPoolExecutor`) so that logging never blocks or adds latency to the
sub-millisecond Redis and quantitative engine hot path.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
import threading
import uuid
from typing import Any, Final

from services.redis_client import ClosedPaperTrade

try:
    from google.cloud import firestore
except ImportError:  # pragma: no cover - optional at import time until Firestore client is initialized
    firestore = None  # type: ignore[assignment]

try:
    from google.cloud import bigquery
except ImportError:  # pragma: no cover - optional at import time until BigQuery client is initialized
    bigquery = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_FIRESTORE_TRADES_COLLECTION: Final[str] = "mcx_closed_trades"
DEFAULT_FIRESTORE_AUDIT_COLLECTION: Final[str] = "mcx_audit_trails"
DEFAULT_FIRESTORE_LEARNINGS_COLLECTION: Final[str] = "mcx_agent_learnings"

DEFAULT_BQ_DATASET: Final[str] = "mcx_quant_analytics"
DEFAULT_BQ_TRADES_TABLE: Final[str] = "closed_trades"
DEFAULT_BQ_AUDIT_TABLE: Final[str] = "audit_trails"
DEFAULT_BQ_LEARNINGS_TABLE: Final[str] = "agent_learnings"


def _normalize_payload(payload: Any) -> dict[str, Any]:
    """Convert a dataclass or mapping into a JSON- and Firestore/BigQuery-compatible dict."""
    if is_dataclass(payload) and not isinstance(payload, type):
        raw = asdict(payload)
    elif isinstance(payload, dict):
        raw = dict(payload)
    else:
        raise TypeError(f"Unsupported payload type for serialization: {type(payload)!r}")

    def _default_serializer(obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return float(obj)
        return str(obj)

    return json.loads(json.dumps(raw, default=_default_serializer))


@dataclass(frozen=True, slots=True)
class AuditTrailRecord:
    """Immutable audit trail capturing AI Council reasoning, debate, and Risk Judge verdict."""

    audit_id: str
    symbol: str
    verdict: str
    approved: bool
    direction: str
    expectancy_r: float
    confidence_score: float
    risk_verification: dict[str, Any]
    council_reports: dict[str, Any]
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return _normalize_payload(self)


@dataclass(frozen=True, slots=True)
class AgentLearningRecord:
    """Post-trade reflection and quantitative parameter learning record."""

    learning_id: str
    trade_id: str
    symbol: str
    outcome: str
    realized_r_multiple: float
    expected_r_multiple: float
    regime: str
    lesson_summary: str
    parameter_adjustments: dict[str, Any]
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return _normalize_payload(self)


class FirestoreBigQueryLogger:
    """Non-blocking background logger for GCP Firestore (Native Mode) and BigQuery.

    Uses `asyncio.create_task` and a dedicated background `ThreadPoolExecutor` so that
    logging calls return immediately on the hot path without awaiting network I/O.
    """

    def __init__(
        self,
        *,
        project_id: str | None = None,
        firestore_database: str = "(default)",
        bq_dataset: str | None = None,
        firestore_client: Any | None = None,
        bigquery_client: Any | None = None,
        trades_collection: str = DEFAULT_FIRESTORE_TRADES_COLLECTION,
        audit_collection: str = DEFAULT_FIRESTORE_AUDIT_COLLECTION,
        learnings_collection: str = DEFAULT_FIRESTORE_LEARNINGS_COLLECTION,
        bq_trades_table: str = DEFAULT_BQ_TRADES_TABLE,
        bq_audit_table: str = DEFAULT_BQ_AUDIT_TABLE,
        bq_learnings_table: str = DEFAULT_BQ_LEARNINGS_TABLE,
        max_workers: int = 4,
    ) -> None:
        self.project_id = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or os.getenv("GCLOUD_PROJECT")
        )
        self.firestore_database = firestore_database
        self.bq_dataset = bq_dataset or os.getenv("BQ_DATASET", DEFAULT_BQ_DATASET)

        self._firestore_client = firestore_client
        self._bigquery_client = bigquery_client

        self.trades_collection = trades_collection
        self.audit_collection = audit_collection
        self.learnings_collection = learnings_collection

        self.bq_trades_table = bq_trades_table
        self.bq_audit_table = bq_audit_table
        self.bq_learnings_table = bq_learnings_table

        # Dedicated background thread pool & tracked asyncio tasks so hot-path callers never block
        self._executor = ThreadPoolExecutor(
            max_workers=max(max_workers, 2),
            thread_name_prefix="mcx-telemetry-worker",
        )
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._background_futures: set[Future[Any]] = set()
        self._lock = threading.Lock()

    @property
    def firestore_client(self) -> Any:
        """Lazily initialize the GCP Firestore Native Mode client."""
        if self._firestore_client is None:
            if firestore is None:
                raise RuntimeError(
                    "google-cloud-firestore is not installed. "
                    "Install it via `pip install google-cloud-firestore`."
                )
            self._firestore_client = firestore.Client(
                project=self.project_id,
                database=self.firestore_database,
            )
        return self._firestore_client

    @property
    def bigquery_client(self) -> Any:
        """Lazily initialize the Google Cloud BigQuery client."""
        if self._bigquery_client is None:
            if bigquery is None:
                raise RuntimeError(
                    "google-cloud-bigquery is not installed. "
                    "Install it via `pip install google-cloud-bigquery`."
                )
            self._bigquery_client = bigquery.Client(project=self.project_id)
        return self._bigquery_client

    def _bq_table_id(self, table_name: str) -> str:
        project = self.project_id or getattr(self.bigquery_client, "project", None)
        if not project:
            raise ValueError("GCP project_id is required to resolve BigQuery table reference.")
        return f"{project}.{self.bq_dataset}.{table_name}"

    def _write_firestore_document(
        self,
        collection_name: str,
        document_id: str,
        data: dict[str, Any],
    ) -> str:
        """Write a document to Firestore Native Mode inside a background thread."""
        doc_ref = self.firestore_client.collection(collection_name).document(document_id)
        doc_ref.set(data, merge=True)
        return document_id

    def _stream_bigquery_row(
        self,
        table_name: str,
        row: dict[str, Any],
        *,
        row_id: str | None = None,
    ) -> None:
        """Stream a JSON row into BigQuery via `insert_rows_json` inside a background thread."""
        table_ref = self._bq_table_id(table_name)
        serialized_row: dict[str, Any] = {}
        for key, value in row.items():
            if isinstance(value, (dict, list)):
                serialized_row[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            else:
                serialized_row[key] = value

        row_ids = [row_id] if row_id else None
        errors = self.bigquery_client.insert_rows_json(
            table_ref,
            [serialized_row],
            row_ids=row_ids,
        )
        if errors:
            raise RuntimeError(f"BigQuery streaming insert errors for {table_ref}: {errors}")

    def _execute_dual_sink_sync(
        self,
        firestore_collection: str,
        bq_table: str,
        document_id: str,
        payload: dict[str, Any],
    ) -> None:
        """Execute both Firestore and BigQuery writes on the background worker thread pool."""
        try:
            self._write_firestore_document(firestore_collection, document_id, payload)
        except Exception as exc:
            logger.debug(
                "Background Firestore write skipped/unavailable (collection=%s, id=%s): %s",
                firestore_collection,
                document_id,
                exc,
            )

        try:
            self._stream_bigquery_row(bq_table, payload, row_id=document_id)
        except Exception as exc:
            logger.debug(
                "Background BigQuery stream skipped/unavailable (table=%s, id=%s): %s",
                bq_table,
                document_id,
                exc,
            )

    async def _persist_dual_sink_worker(
        self,
        *,
        firestore_collection: str,
        bq_table: str,
        document_id: str,
        payload: dict[str, Any],
    ) -> None:
        """Background coroutine worker offloading Firestore and BigQuery I/O to the thread pool."""
        loop = asyncio.get_running_loop()
        fs_future = loop.run_in_executor(
            self._executor,
            self._write_firestore_document,
            firestore_collection,
            document_id,
            payload,
        )
        bq_future = loop.run_in_executor(
            self._executor,
            lambda: self._stream_bigquery_row(bq_table, payload, row_id=document_id),
        )
        results = await asyncio.gather(fs_future, bq_future, return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                logger.error(
                    "Background persistence error for document '%s': %s",
                    document_id,
                    res,
                )

    def _dispatch_non_blocking(
        self,
        *,
        firestore_collection: str,
        bq_table: str,
        document_id: str,
        payload: dict[str, Any],
    ) -> dict[str, str]:
        """Schedule dual-sink persistence via `asyncio.create_task` or background thread without blocking."""
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(
                self._persist_dual_sink_worker(
                    firestore_collection=firestore_collection,
                    bq_table=bq_table,
                    document_id=document_id,
                    payload=payload,
                ),
                name=f"persist_{firestore_collection}_{document_id}",
            )
            with self._lock:
                self._background_tasks.add(task)
            task.add_done_callback(self._on_task_done)
            dispatch_mode = "asyncio_task"
        except RuntimeError:
            # No running event loop on this thread; dispatch directly to background ThreadPoolExecutor
            future = self._executor.submit(
                self._execute_dual_sink_sync,
                firestore_collection,
                bq_table,
                document_id,
                payload,
            )
            with self._lock:
                self._background_futures.add(future)
            future.add_done_callback(self._on_future_done)
            dispatch_mode = "background_thread"

        return {
            "document_id": document_id,
            "firestore_collection": firestore_collection,
            "bigquery_table": f"{self.project_id or 'default'}.{self.bq_dataset}.{bq_table}",
            "dispatch_mode": dispatch_mode,
            "status": "QUEUED_BACKGROUND",
        }

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._background_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.error("Unhandled exception in background persistence task: %s", exc)

    def _on_future_done(self, future: Future[Any]) -> None:
        with self._lock:
            self._background_futures.discard(future)
        if not future.cancelled():
            exc = future.exception()
            if exc is not None:
                logger.error("Unhandled exception in background persistence thread: %s", exc)

    async def flush(self) -> None:
        """Wait for all currently queued background persistence tasks and threads to finish."""
        with self._lock:
            pending_tasks = list(self._background_tasks)
            pending_futures = list(self._background_futures)

        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

        if pending_futures:
            loop = asyncio.get_running_loop()
            await asyncio.gather(
                *(loop.run_in_executor(None, fut.result) for fut in pending_futures),
                return_exceptions=True,
            )

    async def log_closed_trade(
        self,
        trade: ClosedPaperTrade | dict[str, Any],
    ) -> dict[str, str]:
        """Non-blockingly enqueue a closed trade for background Firestore and BigQuery persistence."""
        normalized = _normalize_payload(trade)
        trade_id = str(normalized.get("trade_id") or f"trade_{uuid.uuid4().hex[:12]}")
        normalized["trade_id"] = trade_id
        normalized.setdefault("closed_at", datetime.now(timezone.utc).isoformat())

        return self._dispatch_non_blocking(
            firestore_collection=self.trades_collection,
            bq_table=self.bq_trades_table,
            document_id=trade_id,
            payload=normalized,
        )

    async def log_audit_trail(
        self,
        *,
        risk_verification: Any,
        council_reports: dict[str, Any] | None = None,
        audit_id: str | None = None,
    ) -> dict[str, str]:
        """Non-blockingly enqueue an AI Council audit trail for background Firestore and BigQuery persistence."""
        rv_dict = _normalize_payload(risk_verification)
        resolved_id = audit_id or f"audit_{uuid.uuid4().hex[:12]}"

        record = AuditTrailRecord(
            audit_id=resolved_id,
            symbol=str(rv_dict.get("symbol", "CRUDEOIL")),
            verdict=str(rv_dict.get("verdict", "REJECTED")),
            approved=bool(rv_dict.get("approved", False)),
            direction=str(rv_dict.get("direction", "NO_TRADE")),
            expectancy_r=float(rv_dict.get("expectancy_r", 0.0)),
            confidence_score=float(rv_dict.get("confidence_score", 0.0)),
            risk_verification=rv_dict,
            council_reports=_normalize_payload(council_reports or {}),
            recorded_at=datetime.now(timezone.utc).isoformat(),
        )

        return self._dispatch_non_blocking(
            firestore_collection=self.audit_collection,
            bq_table=self.bq_audit_table,
            document_id=resolved_id,
            payload=record.to_dict(),
        )

    async def log_agent_learning(
        self,
        *,
        trade_id: str,
        symbol: str,
        realized_r_multiple: float,
        expected_r_multiple: float,
        regime: str,
        lesson_summary: str,
        parameter_adjustments: dict[str, Any] | None = None,
        learning_id: str | None = None,
    ) -> dict[str, str]:
        """Non-blockingly enqueue post-trade agent learnings for background Firestore and BigQuery persistence."""
        resolved_id = learning_id or f"learn_{uuid.uuid4().hex[:12]}"
        outcome = (
            "WIN"
            if realized_r_multiple > 0
            else ("LOSS" if realized_r_multiple < 0 else "BREAKEVEN")
        )

        record = AgentLearningRecord(
            learning_id=resolved_id,
            trade_id=trade_id,
            symbol=symbol,
            outcome=outcome,
            realized_r_multiple=round(float(realized_r_multiple), 4),
            expected_r_multiple=round(float(expected_r_multiple), 4),
            regime=regime,
            lesson_summary=lesson_summary,
            parameter_adjustments=parameter_adjustments or {},
            recorded_at=datetime.now(timezone.utc).isoformat(),
        )

        return self._dispatch_non_blocking(
            firestore_collection=self.learnings_collection,
            bq_table=self.bq_learnings_table,
            document_id=resolved_id,
            payload=record.to_dict(),
        )
