# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/observability_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Observability Cleanup Service for automatic deletion of old traces and metrics.
This service enforces OBSERVABILITY_TRACE_RETENTION_DAYS and OBSERVABILITY_MAX_TRACES
in the background to prevent unbounded growth of observability tables in SQL databases.

Features:
- Batched subquery deletion to prevent long table locks and bind-parameter limits
- Age-based retention cleanup for observability_traces (cascades to spans and events)
- Row-cap enforcement via OBSERVABILITY_MAX_TRACES (retains the newest traces)
- Age-based cleanup for observability_metrics (whose trace_id uses ON DELETE SET NULL)
- Dynamic primary-worker gating with cooperative background shutdown
"""

# Standard
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from typing import Optional

# Third-Party
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.config import settings
from mcpgateway.db import fresh_db_session, ObservabilityMetric, ObservabilityTrace
from mcpgateway.utils.primary_worker import is_primary_worker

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
        self._stop_requested = threading.Event()
        self._sync_state_lock = threading.Lock()
        self._active_sync_count = 0
        self._sync_idle = threading.Event()
        self._sync_idle.set()
        self._shutdown_wait_seconds = 5.0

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

        if not self._sync_idle.is_set():
            logger.warning("ObservabilityCleanupService cannot start while a previous cleanup thread is still draining")
            return

        if self._cleanup_task is None or self._cleanup_task.done():
            # Allocate fresh per-lifecycle events so cross-loop restarts never bind to
            # a stale event loop and any draining thread retains its signaled stop event.
            self._shutdown_event = asyncio.Event()
            self._stop_requested = threading.Event()
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())
            logger.info("ObservabilityCleanupService background task started")

    async def shutdown(self) -> None:
        """Stop the background observability cleanup loop and wait for in-flight sync passes."""
        logger.info("ObservabilityCleanupService shutting down...")
        self._shutdown_event.set()
        self._stop_requested.set()

        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass

        # Wait on the event loop (not the default thread pool) so executor saturation
        # cannot starve or bypass the shutdown drain timeout.
        deadline = time.monotonic() + max(0.0, float(self._shutdown_wait_seconds))
        while not self._sync_idle.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.025, remaining))

        if not self._sync_idle.is_set():
            logger.error(
                "ObservabilityCleanupService in-flight cleanup thread did not finish within %.1fs shutdown timeout",
                self._shutdown_wait_seconds,
            )
            return

        logger.info(
            "ObservabilityCleanupService shutdown complete: total_traces_cleaned=%s, total_metrics_cleaned=%s, cleanup_runs=%s",
            self._total_traces_cleaned,
            self._total_metrics_cleaned,
            self._cleanup_runs,
        )

    async def _cleanup_loop(self) -> None:
        """Periodically clean up expired observability traces and metrics on the primary worker.

        Polls ``is_primary_worker()`` every 60s independently of ``cleanup_interval_hours``
        so followers stay idle without touching the database and any sampled
        follower-to-primary transition triggers an immediate pass without waiting
        a full interval. Runs an initial pass immediately upon becoming primary,
        then waits ``cleanup_interval_hours`` between successful passes or retries
        after a 60-second backoff on errors.

        Raises:
            asyncio.CancelledError: When cancelled during application shutdown.
        """
        logger.info("Observability cleanup loop started (interval=%sh)", self.cleanup_interval_hours)
        interval_seconds = max(1, int(self.cleanup_interval_hours)) * 3600
        retry_seconds = min(interval_seconds, 60)
        primary_poll_seconds = min(interval_seconds, 60)
        shutdown_event = self._shutdown_event
        was_primary = False
        next_run_at = time.monotonic()

        while not shutdown_event.is_set():
            try:
                if not is_primary_worker():
                    was_primary = False
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=primary_poll_seconds)
                        break
                    except asyncio.TimeoutError:
                        continue

                now_mono = time.monotonic()
                if not was_primary:
                    # Newly elected primary (including initial startup): run immediately
                    was_primary = True
                    next_run_at = now_mono

                remaining_wait = next_run_at - now_mono
                if remaining_wait > 0:
                    wait_slice = min(primary_poll_seconds, remaining_wait)
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=wait_slice)
                        break
                    except asyncio.TimeoutError:
                        continue

                result = await self.cleanup_once(_require_primary=True)

                if shutdown_event.is_set():
                    break

                self._cleanup_runs += 1
                self._total_traces_cleaned += result.total_deleted_traces
                self._total_metrics_cleaned += result.deleted_metrics

                if result.error is not None:
                    next_run_at = time.monotonic() + retry_seconds
                    logger.warning(
                        "Observability cleanup #%d completed with error (cutoff=%s); retrying in %ds: %s",
                        self._cleanup_runs,
                        result.cutoff_date.isoformat(),
                        retry_seconds,
                        result.error,
                    )
                else:
                    next_run_at = time.monotonic() + interval_seconds
                    if result.total_deleted_traces > 0 or result.deleted_metrics > 0:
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
                next_run_at = time.monotonic() + retry_seconds
                logger.error("Error in observability cleanup loop (retrying in %ds): %s", retry_seconds, exc, exc_info=True)

    async def cleanup_once(
        self,
        retention_days: Optional[int] = None,
        max_traces: Optional[int] = None,
        _require_primary: bool = False,
    ) -> ObservabilityCleanupResult:
        """Execute one observability cleanup pass in a worker thread.

        Args:
            retention_days: Optional override for trace/metric retention days.
            max_traces: Optional override for maximum traces to retain.
            _require_primary: Internal flag used by the background loop to abort
                between batches if this worker loses primary status.

        Returns:
            ObservabilityCleanupResult: Statistics from the cleanup pass.
        """
        effective_retention = retention_days if retention_days is not None else self.retention_days
        effective_max_traces = max_traces if max_traces is not None else self.max_traces
        cutoff = datetime.now(timezone.utc) - timedelta(days=effective_retention)
        stop_event = self._stop_requested

        return await asyncio.to_thread(self._cleanup_sync, cutoff, effective_max_traces, _require_primary, stop_event)

    def _should_stop(self, require_primary: bool = False, stop_event: Optional[threading.Event] = None) -> bool:
        """Return True if cleanup should stop cleanly before starting the next batch."""
        effective_stop = stop_event if stop_event is not None else self._stop_requested
        if effective_stop.is_set():
            return True
        if require_primary and not is_primary_worker():
            return True
        return False

    def _sleep_between_batches(self, stop_event: Optional[threading.Event] = None) -> None:
        """Pause briefly between full delete batches, waking immediately on shutdown."""
        if self.batch_sleep_ms > 0:
            effective_stop = stop_event if stop_event is not None else self._stop_requested
            effective_stop.wait(self.batch_sleep_ms / 1000.0)

    def _enter_sync_pass(self) -> None:
        """Track an active synchronous cleanup thread for safe shutdown draining."""
        with self._sync_state_lock:
            self._active_sync_count += 1
            self._sync_idle.clear()

    def _exit_sync_pass(self) -> None:
        """Release an active synchronous cleanup thread and mark idle when none remain."""
        with self._sync_state_lock:
            self._active_sync_count = max(0, self._active_sync_count - 1)
            if self._active_sync_count == 0:
                self._sync_idle.set()

    @staticmethod
    def _extract_rowcount(result) -> int:
        """Validate and return the integer rowcount reported by a DELETE statement.

        Args:
            result: SQLAlchemy CursorResult from a DELETE execution.

        Returns:
            int: Non-negative number of rows deleted.

        Raises:
            RuntimeError: If the database driver did not report a valid rowcount.
        """
        rowcount = result.rowcount
        if not isinstance(rowcount, int) or rowcount < 0:
            raise RuntimeError(f"Database returned an unknown DELETE rowcount: {rowcount!r}")
        return rowcount

    def _delete_traces_before(
        self,
        db: Session,
        cutoff: datetime,
        *,
        require_primary: bool = False,
        progress: Optional[dict[str, int]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> int:
        """Delete traces older than cutoff in bounded batches using a subquery.

        Args:
            db: Active database session.
            cutoff: Delete traces with start_time strictly earlier than this timestamp.
            require_primary: Whether to stop between batches if leadership is lost.
            progress: Optional mutable counter dict updated after each committed batch.
            stop_event: Optional per-run stop event checked between batches.

        Returns:
            int: Total number of deleted traces.
        """
        total_deleted = 0
        effective_batch = max(1, int(self.batch_size))

        while not self._should_stop(require_primary=require_primary, stop_event=stop_event):
            subquery = select(ObservabilityTrace.trace_id).where(ObservabilityTrace.start_time < cutoff).limit(effective_batch)
            result = db.execute(
                delete(ObservabilityTrace).where(ObservabilityTrace.trace_id.in_(subquery)),
                execution_options={"synchronize_session": False},
            )
            batch_deleted = self._extract_rowcount(result)
            db.commit()

            if batch_deleted == 0:
                break

            total_deleted += batch_deleted
            if progress is not None:
                progress["deleted_traces_by_age"] += batch_deleted

            if batch_deleted < effective_batch:
                break
            self._sleep_between_batches(stop_event=stop_event)

        return total_deleted

    def _trim_excess_traces(
        self,
        db: Session,
        max_traces: int,
        *,
        require_primary: bool = False,
        progress: Optional[dict[str, int]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> tuple[int, int]:
        """Trim traces exceeding max_traces so at most max_traces newest rows remain.

        Deletes via a newest-first ``OFFSET max_traces LIMIT batch`` subquery so
        each statement atomically protects the newest ``max_traces`` rows under
        concurrent execution and keeps bind parameters constant regardless of
        ``batch_size``. Within a multi-batch trim, individual batches remove rows
        just past the retention boundary rather than strict oldest-first order,
        while a completed pass retains the newest ``max_traces`` rows.

        Args:
            db: Active database session.
            max_traces: Maximum number of traces to keep (<= 0 disables cap enforcement).
            require_primary: Whether to stop between batches if leadership is lost.
            progress: Optional mutable counter dict updated after each committed batch.
            stop_event: Optional per-run stop event checked between batches.

        Returns:
            tuple[int, int]: (deleted_count, remaining_count), where remaining_count
                is -1 if stopped early due to shutdown or loss of leadership.
        """
        if self._should_stop(require_primary=require_primary, stop_event=stop_event):
            return 0, -1

        remaining = db.execute(select(func.count()).select_from(ObservabilityTrace)).scalar() or 0  # pylint: disable=not-callable
        db.commit()
        if max_traces <= 0 or remaining <= max_traces:
            return 0, remaining

        total_deleted = 0
        effective_batch = max(1, int(self.batch_size))

        while not self._should_stop(require_primary=require_primary, stop_event=stop_event):
            subquery = (
                select(ObservabilityTrace.trace_id)
                .order_by(ObservabilityTrace.start_time.desc(), ObservabilityTrace.trace_id.desc())
                .offset(max_traces)
                .limit(effective_batch)
            )
            result = db.execute(
                delete(ObservabilityTrace).where(ObservabilityTrace.trace_id.in_(subquery)),
                execution_options={"synchronize_session": False},
            )
            batch_deleted = self._extract_rowcount(result)
            db.commit()

            if batch_deleted == 0:
                break

            total_deleted += batch_deleted
            if progress is not None:
                progress["deleted_traces_by_cap"] += batch_deleted

            if batch_deleted < effective_batch:
                break

            self._sleep_between_batches(stop_event=stop_event)

        if self._should_stop(require_primary=require_primary, stop_event=stop_event):
            return total_deleted, -1

        remaining = db.execute(select(func.count()).select_from(ObservabilityTrace)).scalar() or 0  # pylint: disable=not-callable
        db.commit()
        return total_deleted, remaining

    def _delete_metrics_before(
        self,
        db: Session,
        cutoff: datetime,
        *,
        require_primary: bool = False,
        progress: Optional[dict[str, int]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> int:
        """Delete observability_metrics rows older than cutoff in bounded batches using a subquery.

        Args:
            db: Active database session.
            cutoff: Delete metrics with timestamp strictly earlier than this timestamp.
            require_primary: Whether to stop between batches if leadership is lost.
            progress: Optional mutable counter dict updated after each committed batch.
            stop_event: Optional per-run stop event checked between batches.

        Returns:
            int: Total number of deleted metric rows.
        """
        total_deleted = 0
        effective_batch = max(1, int(self.batch_size))

        while not self._should_stop(require_primary=require_primary, stop_event=stop_event):
            subquery = select(ObservabilityMetric.id).where(ObservabilityMetric.timestamp < cutoff).limit(effective_batch)
            result = db.execute(
                delete(ObservabilityMetric).where(ObservabilityMetric.id.in_(subquery)),
                execution_options={"synchronize_session": False},
            )
            batch_deleted = self._extract_rowcount(result)
            db.commit()

            if batch_deleted == 0:
                break

            total_deleted += batch_deleted
            if progress is not None:
                progress["deleted_metrics"] += batch_deleted

            if batch_deleted < effective_batch:
                break
            self._sleep_between_batches(stop_event=stop_event)

        return total_deleted

    def _cleanup_sync(
        self,
        cutoff: datetime,
        max_traces: int,
        require_primary: bool = False,
        stop_event: Optional[threading.Event] = None,
    ) -> ObservabilityCleanupResult:
        """Run age-based and cap-based observability cleanup synchronously.

        Args:
            cutoff: Delete rows older than this UTC timestamp.
            max_traces: Maximum number of traces to retain.
            require_primary: Whether to stop between batches if leadership is lost.
            stop_event: Optional per-run stop event checked between batches.

        Returns:
            ObservabilityCleanupResult: Cleanup statistics and error details if any.
        """
        start_time = time.monotonic()
        effective_stop = stop_event if stop_event is not None else self._stop_requested
        progress = {
            "deleted_traces_by_age": 0,
            "deleted_traces_by_cap": 0,
            "deleted_metrics": 0,
        }
        remaining_traces = -1
        error_msg: Optional[str] = None

        self._enter_sync_pass()
        try:
            with fresh_db_session() as db:
                try:
                    self._delete_traces_before(db, cutoff, require_primary=require_primary, progress=progress, stop_event=effective_stop)
                    if not self._should_stop(require_primary=require_primary, stop_event=effective_stop):
                        _, remaining_traces = self._trim_excess_traces(
                            db,
                            max_traces,
                            require_primary=require_primary,
                            progress=progress,
                            stop_event=effective_stop,
                        )
                    if not self._should_stop(require_primary=require_primary, stop_event=effective_stop):
                        self._delete_metrics_before(db, cutoff, require_primary=require_primary, progress=progress, stop_event=effective_stop)
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        logger.debug("Failed to roll back observability cleanup session", exc_info=True)
                    raise
        except Exception as exc:
            logger.error("Error cleaning up observability data: %s", exc)
            error_msg = str(exc) or type(exc).__name__
        finally:
            self._exit_sync_pass()

        duration = time.monotonic() - start_time
        return ObservabilityCleanupResult(
            deleted_traces_by_age=progress["deleted_traces_by_age"],
            deleted_traces_by_cap=progress["deleted_traces_by_cap"],
            deleted_metrics=progress["deleted_metrics"],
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
