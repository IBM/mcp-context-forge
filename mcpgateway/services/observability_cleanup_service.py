# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/observability_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Observability Cleanup Service for automatic deletion of old traces and metrics.
This service enforces OBSERVABILITY_TRACE_RETENTION_DAYS and OBSERVABILITY_MAX_TRACES
in the background to prevent unbounded growth of observability tables in SQL databases.

Features:
- Batched deletion to prevent long table locks
- Age-based retention cleanup for observability_traces (cascades to spans and events)
- Row-cap enforcement via OBSERVABILITY_MAX_TRACES (evicts oldest traces first)
- Age-based cleanup for observability_metrics (whose trace_id uses ON DELETE SET NULL)
- Background task lifecycle (start/shutdown) with graceful cancellation
"""

# Standard
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Optional

# Third-Party
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.config import settings
from mcpgateway.db import fresh_db_session, ObservabilityMetric, ObservabilityTrace

logger = logging.getLogger(__name__)


@dataclass
class ObservabilityCleanupResult:
    """Result of a single observability cleanup pass."""

    deleted_traces_by_age: int
    deleted_traces_by_cap: int
    deleted_metrics: int
    remaining_traces: int
    cutoff_date: datetime
    duration_seconds: float
    error: Optional[str] = None

    @property
    def total_deleted_traces(self) -> int:
        """Return total traces deleted by age and cap enforcement."""
        return self.deleted_traces_by_age + self.deleted_traces_by_cap


class ObservabilityCleanupService:
    """Service for periodic cleanup of old observability traces and metrics.

    Configuration (via environment variables):
    - OBSERVABILITY_CLEANUP_ENABLED: Enable automatic background cleanup (default: True)
    - OBSERVABILITY_TRACE_RETENTION_DAYS: Days to retain traces and metrics (default: 7)
    - OBSERVABILITY_MAX_TRACES: Maximum number of traces to retain (default: 100000)
    - OBSERVABILITY_CLEANUP_INTERVAL_HOURS: Hours between cleanup runs (default: 1)
    - OBSERVABILITY_CLEANUP_BATCH_SIZE: Batch size for DELETE statements (default: 1000)
    - OBSERVABILITY_CLEANUP_BATCH_SLEEP_MS: Sleep milliseconds between full batches (default: 50)
    """

    def __init__(
        self,
        retention_days: Optional[int] = None,
        max_traces: Optional[int] = None,
        batch_size: Optional[int] = None,
        batch_sleep_ms: Optional[int] = None,
        cleanup_interval_hours: Optional[int] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        """Initialize the observability cleanup service.

        Args:
            retention_days: Days to retain observability traces and metrics.
            max_traces: Maximum number of traces to keep in the database.
            batch_size: Maximum rows deleted per batch transaction.
            batch_sleep_ms: Delay in milliseconds between consecutive full batches.
            cleanup_interval_hours: Hours between background cleanup passes.
            enabled: Whether background cleanup is enabled.
        """
        self.retention_days = retention_days if retention_days is not None else getattr(settings, "observability_trace_retention_days", 7)
        self.max_traces = max_traces if max_traces is not None else getattr(settings, "observability_max_traces", 100000)
        self.batch_size = batch_size if batch_size is not None else getattr(settings, "observability_cleanup_batch_size", 1000)
        self.batch_sleep_ms = batch_sleep_ms if batch_sleep_ms is not None else getattr(settings, "observability_cleanup_batch_sleep_ms", 50)
        self.cleanup_interval_hours = cleanup_interval_hours if cleanup_interval_hours is not None else getattr(settings, "observability_cleanup_interval_hours", 1)
        self.enabled = enabled if enabled is not None else getattr(settings, "observability_cleanup_enabled", True)

        self._cleanup_task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()

        self._total_traces_cleaned = 0
        self._total_metrics_cleaned = 0
        self._cleanup_runs = 0

        logger.info(
            "ObservabilityCleanupService initialized: enabled=%s, retention_days=%s, max_traces=%s, batch_size=%s, interval_hours=%s",
            self.enabled,
            self.retention_days,
            self.max_traces,
            self.batch_size,
            self.cleanup_interval_hours,
        )

    async def start(self) -> None:
        """Start the background observability cleanup loop."""
        if not self.enabled:
            logger.info("ObservabilityCleanupService disabled, skipping start")
            return

        if self._cleanup_task is None or self._cleanup_task.done():
            self._shutdown_event.clear()
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())
            logger.info("ObservabilityCleanupService background task started")

    async def shutdown(self) -> None:
        """Stop the background observability cleanup loop gracefully."""
        logger.info("ObservabilityCleanupService shutting down...")
        self._shutdown_event.set()

        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass

        logger.info(
            "ObservabilityCleanupService shutdown complete: total_traces_cleaned=%s, total_metrics_cleaned=%s, cleanup_runs=%s",
            self._total_traces_cleaned,
            self._total_metrics_cleaned,
            self._cleanup_runs,
        )

    async def _cleanup_loop(self) -> None:
        """Periodically clean up expired observability traces and metrics.

        Raises:
            asyncio.CancelledError: When cancelled during application shutdown.
        """
        logger.info("Observability cleanup loop started (interval=%sh)", self.cleanup_interval_hours)
        interval_seconds = max(1, int(self.cleanup_interval_hours)) * 3600

        while not self._shutdown_event.is_set():
            try:
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval_seconds)
                    break
                except asyncio.TimeoutError:
                    pass

                result = await self.cleanup_once()
                self._cleanup_runs += 1
                self._total_traces_cleaned += result.total_deleted_traces
                self._total_metrics_cleaned += result.deleted_metrics

                if result.error:
                    logger.warning(
                        "Observability cleanup #%d completed with error (cutoff=%s): %s",
                        self._cleanup_runs,
                        result.cutoff_date.isoformat(),
                        result.error,
                    )
                elif result.total_deleted_traces > 0 or result.deleted_metrics > 0:
                    logger.info(
                        "Observability cleanup #%d: deleted %d traces (age=%d, cap=%d) and %d metrics in %.2fs (remaining_traces=%d)",
                        self._cleanup_runs,
                        result.total_deleted_traces,
                        result.deleted_traces_by_age,
                        result.deleted_traces_by_cap,
                        result.deleted_metrics,
                        result.duration_seconds,
                        result.remaining_traces,
                    )
            except asyncio.CancelledError:
                logger.debug("Observability cleanup loop cancelled")
                raise
            except Exception as exc:
                logger.error("Error in observability cleanup loop: %s", exc, exc_info=True)
                await asyncio.sleep(60)

    async def cleanup_once(
        self,
        retention_days: Optional[int] = None,
        max_traces: Optional[int] = None,
    ) -> ObservabilityCleanupResult:
        """Execute one observability cleanup pass in a worker thread.

        Args:
            retention_days: Optional override for trace/metric retention days.
            max_traces: Optional override for maximum traces to retain.

        Returns:
            ObservabilityCleanupResult: Statistics from the cleanup pass.
        """
        effective_retention = retention_days if retention_days is not None else self.retention_days
        effective_max_traces = max_traces if max_traces is not None else self.max_traces
        cutoff = datetime.now(timezone.utc) - timedelta(days=effective_retention)

        return await asyncio.to_thread(self._cleanup_sync, cutoff, effective_max_traces)

    def _sleep_between_batches(self) -> None:
        """Pause briefly between full delete batches to limit database load."""
        if self.batch_sleep_ms > 0:
            time.sleep(self.batch_sleep_ms / 1000.0)

    def _delete_traces_before(self, db: Session, cutoff: datetime) -> int:
        """Delete traces older than cutoff in bounded batches.

        Args:
            db: Active database session.
            cutoff: Delete traces with start_time strictly earlier than this timestamp.

        Returns:
            int: Total number of deleted traces.
        """
        total_deleted = 0
        effective_batch = max(1, int(self.batch_size))

        while True:
            stmt = select(ObservabilityTrace.trace_id).where(ObservabilityTrace.start_time < cutoff).limit(effective_batch)
            trace_ids = [row[0] for row in db.execute(stmt).fetchall()]
            if not trace_ids:
                break

            result = db.execute(delete(ObservabilityTrace).where(ObservabilityTrace.trace_id.in_(trace_ids)))
            db.commit()

            batch_deleted = result.rowcount if isinstance(result.rowcount, int) else len(trace_ids)
            total_deleted += batch_deleted

            if len(trace_ids) < effective_batch:
                break
            self._sleep_between_batches()

        return total_deleted

    def _trim_excess_traces(self, db: Session, max_traces: int) -> tuple[int, int]:
        """Evict oldest traces when row count exceeds max_traces.

        Args:
            db: Active database session.
            max_traces: Maximum number of traces to keep (<= 0 disables cap enforcement).

        Returns:
            tuple[int, int]: (deleted_count, remaining_count)
        """
        remaining = db.execute(select(func.count()).select_from(ObservabilityTrace)).scalar() or 0  # pylint: disable=not-callable
        if max_traces <= 0 or remaining <= max_traces:
            return 0, remaining

        excess = remaining - max_traces
        total_deleted = 0
        effective_batch = max(1, int(self.batch_size))

        while excess > 0:
            limit_size = min(effective_batch, excess)
            stmt = select(ObservabilityTrace.trace_id).order_by(ObservabilityTrace.start_time.asc(), ObservabilityTrace.trace_id.asc()).limit(limit_size)
            trace_ids = [row[0] for row in db.execute(stmt).fetchall()]
            if not trace_ids:
                break

            result = db.execute(delete(ObservabilityTrace).where(ObservabilityTrace.trace_id.in_(trace_ids)))
            db.commit()

            batch_deleted = result.rowcount if isinstance(result.rowcount, int) else len(trace_ids)
            total_deleted += batch_deleted
            excess -= len(trace_ids)

            if len(trace_ids) < limit_size:
                break
            if excess > 0:
                self._sleep_between_batches()

        remaining = db.execute(select(func.count()).select_from(ObservabilityTrace)).scalar() or 0  # pylint: disable=not-callable
        return total_deleted, remaining

    def _delete_metrics_before(self, db: Session, cutoff: datetime) -> int:
        """Delete observability_metrics rows older than cutoff in bounded batches.

        Args:
            db: Active database session.
            cutoff: Delete metrics with timestamp strictly earlier than this timestamp.

        Returns:
            int: Total number of deleted metric rows.
        """
        total_deleted = 0
        effective_batch = max(1, int(self.batch_size))

        while True:
            stmt = select(ObservabilityMetric.id).where(ObservabilityMetric.timestamp < cutoff).limit(effective_batch)
            metric_ids = [row[0] for row in db.execute(stmt).fetchall()]
            if not metric_ids:
                break

            result = db.execute(delete(ObservabilityMetric).where(ObservabilityMetric.id.in_(metric_ids)))
            db.commit()

            batch_deleted = result.rowcount if isinstance(result.rowcount, int) else len(metric_ids)
            total_deleted += batch_deleted

            if len(metric_ids) < effective_batch:
                break
            self._sleep_between_batches()

        return total_deleted

    def _cleanup_sync(self, cutoff: datetime, max_traces: int) -> ObservabilityCleanupResult:
        """Run age-based and cap-based observability cleanup synchronously.

        Args:
            cutoff: Delete rows older than this UTC timestamp.
            max_traces: Maximum number of traces to retain.

        Returns:
            ObservabilityCleanupResult: Cleanup statistics and error details if any.
        """
        start_time = time.monotonic()
        deleted_by_age = 0
        deleted_by_cap = 0
        deleted_metrics = 0
        remaining_traces = -1
        error_msg: Optional[str] = None

        try:
            with fresh_db_session() as db:
                try:
                    deleted_by_age = self._delete_traces_before(db, cutoff)
                    deleted_by_cap, remaining_traces = self._trim_excess_traces(db, max_traces)
                    deleted_metrics = self._delete_metrics_before(db, cutoff)
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        logger.debug("Failed to roll back observability cleanup session", exc_info=True)
                    raise
        except Exception as exc:
            logger.error("Error cleaning up observability data: %s", exc)
            error_msg = str(exc)

        duration = time.monotonic() - start_time
        return ObservabilityCleanupResult(
            deleted_traces_by_age=deleted_by_age,
            deleted_traces_by_cap=deleted_by_cap,
            deleted_metrics=deleted_metrics,
            remaining_traces=remaining_traces,
            cutoff_date=cutoff,
            duration_seconds=duration,
            error=error_msg,
        )

    def get_stats(self) -> dict:
        """Return current cleanup configuration and cumulative counters.

        Returns:
            dict: Service configuration and cleanup statistics.
        """
        return {
            "enabled": self.enabled,
            "retention_days": self.retention_days,
            "max_traces": self.max_traces,
            "batch_size": self.batch_size,
            "batch_sleep_ms": self.batch_sleep_ms,
            "cleanup_interval_hours": self.cleanup_interval_hours,
            "total_traces_cleaned": self._total_traces_cleaned,
            "total_metrics_cleaned": self._total_metrics_cleaned,
            "cleanup_runs": self._cleanup_runs,
        }


# Singleton instance
_observability_cleanup_service: Optional[ObservabilityCleanupService] = None


def get_observability_cleanup_service() -> ObservabilityCleanupService:
    """Get or create the singleton ObservabilityCleanupService instance.

    Returns:
        ObservabilityCleanupService: The singleton cleanup service instance.
    """
    global _observability_cleanup_service  # pylint: disable=global-statement
    if _observability_cleanup_service is None:
        _observability_cleanup_service = ObservabilityCleanupService()
    return _observability_cleanup_service
