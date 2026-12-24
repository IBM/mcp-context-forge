# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_task_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Retention for the A2A task and task event tables.

Every agent invocation upserts a task row, and each task event adds a row. Nothing else removes
them. This service deletes rows past a retention window on a schedule.

- A terminal task is deleted once it is older than ``A2A_TASK_RETENTION_DAYS``. A task ages from its
  completion time, or from its last update when it has no completion time. The pass deletes the
  events of such a task first, in batches, and the task row last, so no event outlives its task.
  ``a2a_task_events.task_id`` is not a foreign key, so the pass does this itself.
- An event is deleted once it is older than ``A2A_TASK_EVENT_RETENTION_DAYS``, unless its task is
  not terminal. An event whose task is gone counts as orphaned and is deleted. The event pass is
  independent of the task pass, so the events of a terminal task go at the shorter of the two windows.
- A task that is not terminal is never deleted, because it can still wait on the caller. Every
  DELETE repeats the terminal and age conditions, so a task that changes between the batch read and
  the delete stays.
- A window of ``0`` disables that part of the pass. Both windows default to ``0``.
- Each batch deletes at most ``A2A_TASK_CLEANUP_BATCH_SIZE`` rows from one table in one transaction,
  and the pass sleeps between batches.
- The first pass runs after ``A2A_TASK_CLEANUP_STARTUP_DELAY_SECONDS`` (default 60), then every interval. Only one worker per cluster should
  run it: use the ``redis`` primary-worker election backend for a multi-host deployment.
"""

# Standard
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Callable, Optional, Tuple

# Third-Party
from sqlalchemy import and_, ColumnElement, delete, exists, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import ReturningDelete

# First-Party
from mcpgateway.config import settings
from mcpgateway.db import A2ATask, A2ATaskEvent, fresh_db_session
from mcpgateway.services.a2a_protocol import TERMINAL_TASK_STATE_SPELLINGS
from mcpgateway.utils.primary_worker import is_primary_worker

logger = logging.getLogger(__name__)


@dataclass
class A2ATaskCleanupResult:
    """Row counts that one cleanup pass deleted."""

    tasks_deleted: int = 0
    events_deleted: int = 0


def _is_terminal_task() -> ColumnElement[bool]:
    """Return the SQL condition that selects a task in a terminal state.

    Returns:
        The SQLAlchemy condition on ``A2ATask.state``.
    """
    return func.lower(A2ATask.state).in_(TERMINAL_TASK_STATE_SPELLINGS)


def _finished_at() -> ColumnElement[datetime]:
    """Return the SQL expression for the time a task finished, or its last update when it has no completion time.

    Returns:
        The SQLAlchemy expression ``coalesce(completed_at, updated_at)``.
    """
    return func.coalesce(A2ATask.completed_at, A2ATask.updated_at)  # pylint: disable=not-callable


def _expired_task(cutoff: datetime) -> ColumnElement[bool]:
    """Return the SQL condition on ``A2ATask`` for a terminal task that finished before ``cutoff``.

    Args:
        cutoff: Tasks that finished before this time are expired.

    Returns:
        The SQLAlchemy condition.
    """
    return and_(_is_terminal_task(), _finished_at() < cutoff)


def _delete_events_of_expired_tasks(cutoff: datetime, limit: int, after_id: Optional[str] = None) -> ReturningDelete[Tuple[str]]:
    """Build the DELETE for one batch of events whose task is terminal and finished before ``cutoff``.

    The batch is selected inside the statement, and the outer WHERE repeats the condition, so an event of a task that changes meanwhile stays.

    Args:
        cutoff: Tasks that finished before this time are expired.
        limit: Maximum events to delete.
        after_id: When set, the batch starts after this row ID, so a scan never revisits the rows it passed.

    Returns:
        The DELETE statement. It returns the IDs it deleted.
    """

    def expired_task() -> ColumnElement[bool]:
        """Return the condition that the task of the event is terminal and finished before the cutoff.

        Returns:
            The correlated EXISTS condition.
        """
        return exists().where(A2ATask.a2a_agent_id == A2ATaskEvent.a2a_agent_id, A2ATask.task_id == A2ATaskEvent.task_id, _expired_task(cutoff))

    batch = select(A2ATaskEvent.id).where(expired_task())
    if after_id is not None:
        batch = batch.where(A2ATaskEvent.id > after_id)
    batch = batch.order_by(A2ATaskEvent.id).limit(limit)
    return delete(A2ATaskEvent).where(A2ATaskEvent.id.in_(batch), expired_task()).returning(A2ATaskEvent.id)


def _delete_expired_tasks_without_events(cutoff: datetime, limit: int, after_id: Optional[str] = None) -> ReturningDelete[Tuple[str]]:
    """Build the DELETE for one batch of terminal tasks that finished before ``cutoff`` and have no event left.

    Args:
        cutoff: Tasks that finished before this time are expired.
        limit: Maximum tasks to delete.
        after_id: When set, the batch starts after this row ID, so a scan never revisits the rows it passed.

    Returns:
        The DELETE statement. It returns the IDs it deleted.
    """
    no_event_left = ~exists().where(A2ATaskEvent.a2a_agent_id == A2ATask.a2a_agent_id, A2ATaskEvent.task_id == A2ATask.task_id)
    batch = select(A2ATask.id).where(_expired_task(cutoff), no_event_left)
    if after_id is not None:
        batch = batch.where(A2ATask.id > after_id)
    batch = batch.order_by(A2ATask.id).limit(limit)
    return delete(A2ATask).where(A2ATask.id.in_(batch), _expired_task(cutoff), no_event_left).returning(A2ATask.id)


def _delete_old_events_of_finished_tasks(cutoff: datetime, limit: int, after_id: Optional[str] = None) -> ReturningDelete[Tuple[str]]:
    """Build the DELETE for one batch of events created before ``cutoff`` whose task is terminal or gone.

    Args:
        cutoff: Events created before this time are candidates.
        limit: Maximum events to delete.
        after_id: When set, the batch starts after this row ID, so a scan never revisits the rows it passed.

    Returns:
        The DELETE statement. It returns the IDs it deleted.
    """

    def live_task() -> ColumnElement[bool]:
        """Return the condition that the task of the event is not terminal.

        Returns:
            The correlated EXISTS condition.
        """
        return exists().where(A2ATask.a2a_agent_id == A2ATaskEvent.a2a_agent_id, A2ATask.task_id == A2ATaskEvent.task_id, ~_is_terminal_task())

    batch = select(A2ATaskEvent.id).where(A2ATaskEvent.created_at < cutoff, ~live_task())
    if after_id is not None:
        batch = batch.where(A2ATaskEvent.id > after_id)
    batch = batch.order_by(A2ATaskEvent.id).limit(limit)
    return delete(A2ATaskEvent).where(A2ATaskEvent.id.in_(batch), A2ATaskEvent.created_at < cutoff, ~live_task()).returning(A2ATaskEvent.id)


class A2ATaskCleanupService:
    """Delete A2A task and event rows that are past their retention window.

    Configuration (environment variables):
    - A2A_TASK_RETENTION_DAYS: days to keep a terminal task (default 0, 0 disables)
    - A2A_TASK_EVENT_RETENTION_DAYS: days to keep an event of a terminal or missing task (default 0, 0 disables)
    - A2A_TASK_CLEANUP_INTERVAL_HOURS: hours between passes (default 6)
    - A2A_TASK_CLEANUP_BATCH_SIZE: maximum rows deleted from one table per transaction (default 1000)
    """

    def __init__(self) -> None:
        """Read the retention settings."""
        self.task_retention_days = settings.a2a_task_retention_days
        self.event_retention_days = settings.a2a_task_event_retention_days
        self.interval_hours = settings.a2a_task_cleanup_interval_hours
        self.batch_size = settings.a2a_task_cleanup_batch_size
        self.startup_delay_seconds = settings.a2a_task_cleanup_startup_delay_seconds
        self._task: Optional["asyncio.Task[None]"] = None
        self._shutdown_event: Optional[asyncio.Event] = None

    @property
    def enabled(self) -> bool:
        """Return True when at least one retention window is set.

        Returns:
            Whether a cleanup pass has anything to delete.
        """
        return bool(self.task_retention_days > 0 or self.event_retention_days > 0)

    async def start(self) -> None:
        """Start the background loop when a retention window is set."""
        if not self.enabled:
            logger.info("A2A task cleanup disabled: both retention windows are 0")
            return
        if self._runs_on_current_loop():
            return
        self._discard_task_of_another_loop()
        self._shutdown_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(self._shutdown_event))
        logger.info("A2A task cleanup started (task retention %sd, event retention %sd, every %sh)", self.task_retention_days, self.event_retention_days, self.interval_hours)

    async def shutdown(self) -> None:
        """Stop the background loop."""
        task = self._task
        if task is not None and not self._runs_on_current_loop():
            self._discard_task_of_another_loop()
            task = None
        self._task = None
        if task is not None:
            if self._shutdown_event is not None:
                self._shutdown_event.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        logger.info("A2A task cleanup stopped")

    def _runs_on_current_loop(self) -> bool:
        """Return True when the background task is alive on the running event loop.

        Returns:
            Whether a started, unfinished task belongs to the running loop.
        """
        return self._task is not None and not self._task.done() and self._task.get_loop() is asyncio.get_running_loop()

    def _discard_task_of_another_loop(self) -> None:
        """Forget a task from a finished or closed event loop.

        The service is a process-wide singleton. A new event loop, for example in a test or after a
        lifespan restart, must not wait on a task that can never run again.
        """
        if self._task is not None and not self._task.done():
            try:
                self._task.cancel()
            except RuntimeError:  # the task's loop is closed
                logger.debug("A2A task cleanup: the task's event loop is closed, so the task is dropped without a cancel")
        self._task = None

    def _stopping(self) -> bool:
        """Return True once the service shuts down.

        Returns:
            Whether the service has a shutdown request.
        """
        return self._shutdown_event is not None and self._shutdown_event.is_set()

    async def _loop(self, shutdown_event: asyncio.Event) -> None:
        """Run a cleanup pass after the startup delay and then at each interval, on the primary worker only.

        Args:
            shutdown_event: Event that stops the loop when it is set.
        """
        delay_seconds = float(self.startup_delay_seconds)
        while not shutdown_event.is_set():
            try:
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=delay_seconds)
                    break
                except asyncio.TimeoutError:
                    pass
                await self._tick()
            except Exception as error:  # pylint: disable=broad-except
                logger.error("A2A task cleanup pass failed: %s", error, exc_info=True)
            delay_seconds = float(self.interval_hours * 3600)

    async def _tick(self) -> None:
        """Run one cleanup pass when this worker is the primary worker."""
        if is_primary_worker():
            await self.cleanup()

    async def cleanup(self) -> A2ATaskCleanupResult:
        """Run one cleanup pass and log the deleted row counts.

        Returns:
            The number of task and event rows the pass deleted.
        """
        started = time.monotonic()
        result = await asyncio.to_thread(self.cleanup_sync)
        logger.info("A2A task cleanup pass: deleted %s task row(s) and %s event row(s) in %.1fs", result.tasks_deleted, result.events_deleted, time.monotonic() - started)
        return result

    def cleanup_sync(self) -> A2ATaskCleanupResult:
        """Delete the rows past their windows.

        Returns:
            The number of task and event rows deleted.
        """
        now = datetime.now(timezone.utc)
        result = A2ATaskCleanupResult()
        with fresh_db_session() as db:
            if self.task_retention_days > 0:
                result.tasks_deleted, task_events = self._delete_expired_tasks(db, now - timedelta(days=self.task_retention_days))
                result.events_deleted += task_events
            if self.event_retention_days > 0:
                result.events_deleted += self._delete_expired_events(db, now - timedelta(days=self.event_retention_days))
        return result

    def _pause(self) -> None:
        """Sleep between batches to reduce the pressure on the database."""
        sleep_ms = settings.metrics_cleanup_batch_sleep_ms
        if sleep_ms > 0:
            time.sleep(sleep_ms / 1000)

    def _delete_batches(self, db: Session, phase: str, build_delete: Callable[[int, Optional[str]], ReturningDelete[Tuple[str]]]) -> int:
        """Run a batch DELETE until it deletes no row, with a commit per batch, and stop when the service shuts down.

        The statement selects its own batch, so the read and the delete happen in one statement and the
        DELETE repeats every condition. A row that changes meanwhile stays. Each batch starts after the
        last row ID of the previous batch, so the scan never revisits the rows it passed and a pass over a
        large backlog takes time in proportion to the table size.

        The count of committed rows is logged even when a later batch fails.

        Args:
            db: Database session.
            phase: Name of the rows the phase deletes, for the log.
            build_delete: Function that takes the batch size and the row ID to start after, and returns the batch DELETE statement.

        Returns:
            The number of rows deleted.
        """
        total = 0
        after_id: Optional[str] = None
        try:
            while not self._stopping():
                deleted_ids = [str(row[0]) for row in db.execute(build_delete(self.batch_size, after_id)).all()]
                db.commit()
                if not deleted_ids:
                    break
                total += len(deleted_ids)
                after_id = max(deleted_ids)
                self._pause()
        finally:
            logger.info("A2A task cleanup: deleted %s %s row(s)", total, phase)
        return total

    def _delete_expired_tasks(self, db: Session, cutoff: datetime) -> Tuple[int, int]:
        """Delete terminal tasks older than ``cutoff`` together with their events.

        The pass deletes the events of expired tasks in batches first and the task rows last, so a failed
        or interrupted pass leaves no event without its task. A task row stays while any event of it remains.

        Args:
            db: Database session.
            cutoff: Terminal tasks that finished before this time are deleted.

        Returns:
            The number of task rows and event rows deleted.
        """
        events_deleted = self._delete_batches(db, "expired task event", lambda limit, after_id: _delete_events_of_expired_tasks(cutoff, limit, after_id))
        tasks_deleted = self._delete_batches(db, "expired task", lambda limit, after_id: _delete_expired_tasks_without_events(cutoff, limit, after_id))
        return tasks_deleted, events_deleted

    def _delete_expired_events(self, db: Session, cutoff: datetime) -> int:
        """Delete events older than ``cutoff`` unless their task is not terminal.

        Args:
            db: Database session.
            cutoff: Events created before this time are candidates.

        Returns:
            The number of event rows deleted.
        """
        return self._delete_batches(db, "old event", lambda limit, after_id: _delete_old_events_of_finished_tasks(cutoff, limit, after_id))


_a2a_task_cleanup_service: Optional[A2ATaskCleanupService] = None


def get_a2a_task_cleanup_service() -> A2ATaskCleanupService:
    """Get or create the singleton cleanup service.

    Returns:
        The singleton A2ATaskCleanupService.
    """
    global _a2a_task_cleanup_service  # pylint: disable=global-statement
    if _a2a_task_cleanup_service is None:
        _a2a_task_cleanup_service = A2ATaskCleanupService()
    return _a2a_task_cleanup_service
