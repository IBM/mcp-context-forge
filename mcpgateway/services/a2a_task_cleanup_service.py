# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_task_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Retention for the A2A task and task event tables.

Every agent invocation upserts a task row, and each task event adds a row. Nothing else removes
them. This service deletes rows past a retention window on a schedule.

- A terminal task is deleted once it is older than ``A2A_TASK_RETENTION_DAYS``. Its events go in
  the same transaction, because ``a2a_task_events.task_id`` is not a foreign key.
- An event is deleted once it is older than ``A2A_TASK_EVENT_RETENTION_DAYS``, unless its task is
  not terminal. An event whose task is gone counts as orphaned and is deleted.
- A task that is not terminal is never deleted, because it can still wait on the caller.
- A window of ``0`` disables that part of the pass.
"""

# Standard
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import List, Optional, Tuple

# Third-Party
from sqlalchemy import and_, delete, exists, func, select, tuple_
from sqlalchemy.orm import Session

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


def _is_terminal_task():
    """Return the SQL condition that selects a task in a terminal state.

    Returns:
        The SQLAlchemy condition on ``A2ATask.state``.
    """
    return func.lower(A2ATask.state).in_(TERMINAL_TASK_STATE_SPELLINGS)


class A2ATaskCleanupService:
    """Delete A2A task and event rows that are past their retention window.

    Configuration (environment variables):
    - A2A_TASK_RETENTION_DAYS: days to keep a terminal task (default 30, 0 disables)
    - A2A_TASK_EVENT_RETENTION_DAYS: days to keep an event of a terminal or missing task (default 30, 0 disables)
    - A2A_TASK_CLEANUP_INTERVAL_HOURS: hours between passes (default 6)
    - A2A_TASK_CLEANUP_BATCH_SIZE: rows deleted per transaction (default 1000)
    """

    def __init__(self) -> None:
        """Read the retention settings."""
        self.task_retention_days = settings.a2a_task_retention_days
        self.event_retention_days = settings.a2a_task_event_retention_days
        self.interval_hours = settings.a2a_task_cleanup_interval_hours
        self.batch_size = settings.a2a_task_cleanup_batch_size
        self._task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()

    @property
    def enabled(self) -> bool:
        """Return True when at least one retention window is set.

        Returns:
            Whether a cleanup pass has anything to delete.
        """
        return self.task_retention_days > 0 or self.event_retention_days > 0

    async def start(self) -> None:
        """Start the background loop when a retention window is set."""
        if not self.enabled:
            logger.info("A2A task cleanup disabled: both retention windows are 0")
            return
        if self._runs_on_current_loop():
            return
        self._discard_task_of_another_loop()
        self._shutdown_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop())
        logger.info("A2A task cleanup started (task retention %sd, event retention %sd, every %sh)", self.task_retention_days, self.event_retention_days, self.interval_hours)

    async def shutdown(self) -> None:
        """Stop the background loop."""
        task = self._task
        if task is not None and not self._runs_on_current_loop():
            self._discard_task_of_another_loop()
            task = None
        self._task = None
        if task is not None:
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
                pass
        self._task = None

    async def _loop(self) -> None:
        """Run a cleanup pass at each interval, on the primary worker only."""
        interval_seconds = self.interval_hours * 3600
        while not self._shutdown_event.is_set():
            try:
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval_seconds)
                    break
                except asyncio.TimeoutError:
                    pass
                await self._tick()
            except Exception as error:  # pylint: disable=broad-except
                logger.error("A2A task cleanup pass failed: %s", error, exc_info=True)

    async def _tick(self) -> None:
        """Run one cleanup pass when this worker is the primary worker."""
        if is_primary_worker():
            await self.cleanup()

    async def cleanup(self) -> A2ATaskCleanupResult:
        """Run one cleanup pass and log the deleted row counts.

        Returns:
            The number of task and event rows the pass deleted.
        """
        result = await asyncio.to_thread(self.cleanup_sync)
        logger.info("A2A task cleanup pass: deleted %s task row(s) and %s event row(s)", result.tasks_deleted, result.events_deleted)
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

    def _delete_expired_tasks(self, db: Session, cutoff: datetime) -> Tuple[int, int]:
        """Delete terminal tasks older than ``cutoff`` together with their events.

        A batch deletes its events and its tasks in one transaction, so a failed batch leaves no orphans.

        Args:
            db: Database session.
            cutoff: Terminal tasks that completed before this time are deleted.

        Returns:
            The number of task rows and event rows deleted.
        """
        tasks_deleted = events_deleted = 0
        finished_at = func.coalesce(A2ATask.completed_at, A2ATask.updated_at)  # pylint: disable=assignment-from-no-return
        while True:
            batch = db.execute(select(A2ATask.id, A2ATask.a2a_agent_id, A2ATask.task_id).where(_is_terminal_task(), finished_at < cutoff).limit(self.batch_size)).all()
            if not batch:
                break
            pairs: List[Tuple[str, str]] = [(agent_id, task_id) for _, agent_id, task_id in batch]
            events_deleted += db.execute(delete(A2ATaskEvent).where(tuple_(A2ATaskEvent.a2a_agent_id, A2ATaskEvent.task_id).in_(pairs))).rowcount or 0
            tasks_deleted += db.execute(delete(A2ATask).where(A2ATask.id.in_([row_id for row_id, _, _ in batch]))).rowcount or 0
            db.commit()
            if len(batch) < self.batch_size:
                break
        return tasks_deleted, events_deleted

    def _delete_expired_events(self, db: Session, cutoff: datetime) -> int:
        """Delete events older than ``cutoff`` unless their task is not terminal.

        Args:
            db: Database session.
            cutoff: Events created before this time are candidates.

        Returns:
            The number of event rows deleted.
        """
        deleted = 0
        live_task = exists().where(
            and_(
                A2ATask.a2a_agent_id == A2ATaskEvent.a2a_agent_id,
                A2ATask.task_id == A2ATaskEvent.task_id,
                ~_is_terminal_task(),
            )
        )
        while True:
            ids = [row[0] for row in db.execute(select(A2ATaskEvent.id).where(A2ATaskEvent.created_at < cutoff, ~live_task).limit(self.batch_size)).all()]
            if not ids:
                break
            deleted += db.execute(delete(A2ATaskEvent).where(A2ATaskEvent.id.in_(ids))).rowcount or 0
            db.commit()
            if len(ids) < self.batch_size:
                break
        return deleted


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
