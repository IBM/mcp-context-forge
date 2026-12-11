# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_task_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the A2A task and event retention service (issue #7797).
"""

# Standard
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging
from unittest.mock import patch

# Third-Party
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.db import A2AAgent, A2ATask, A2ATaskEvent, Base
from mcpgateway.services import a2a_task_cleanup_service as cleanup_module
from mcpgateway.services.a2a_protocol import is_terminal_task_state, TERMINAL_TASK_STATE_SPELLINGS
from mcpgateway.services.a2a_task_cleanup_service import A2ATaskCleanupResult, A2ATaskCleanupService, get_a2a_task_cleanup_service

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=90)
RECENT = NOW - timedelta(days=1)


@pytest.fixture
def session_factory():
    """Return a session factory on an in-memory database that holds one agent per name."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def make_service(session_factory):
    """Build a cleanup service whose sessions use the in-memory database."""

    @contextmanager
    def fresh_session():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    def build(task_days=30, event_days=30, batch_size=1000):
        service = A2ATaskCleanupService()
        service.task_retention_days, service.event_retention_days, service.batch_size = task_days, event_days, batch_size
        patcher = patch.object(cleanup_module, "fresh_db_session", fresh_session)
        patcher.start()
        make_service.patchers.append(patcher)
        return service

    make_service.patchers = []
    yield build
    for patcher in make_service.patchers:
        patcher.stop()


def _agent(db, name="agent"):
    """Insert an agent and return its ID."""
    agent = A2AAgent(name=name, slug=name, endpoint_url=f"https://{name}.example.com", agent_type="generic", auth_type=None, enabled=True, capabilities={}, config={})
    db.add(agent)
    db.commit()
    return agent.id


def _task(db, agent_id, task_id, state, finished=None, events=(), updated=None):
    """Insert a task and one event per timestamp in ``events``."""
    db.add(A2ATask(a2a_agent_id=agent_id, task_id=task_id, state=state, completed_at=finished, updated_at=updated or finished or NOW))
    for sequence, created in enumerate(events):
        db.add(A2ATaskEvent(a2a_agent_id=agent_id, task_id=task_id, event_id=f"{task_id}-{sequence}", sequence=sequence, event_type="status", created_at=created))
    db.commit()


def _task_ids(db):
    return {row[0] for row in db.execute(select(A2ATask.task_id))}


def _event_task_ids(db):
    return sorted(row[0] for row in db.execute(select(A2ATaskEvent.task_id)))


def test_deletes_an_expired_terminal_task_with_its_events(session_factory, make_service):
    """A terminal task older than the window goes, together with its events."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "old", "completed", finished=OLD, events=(OLD, OLD))
    result = make_service(task_days=30, event_days=0).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=1, events_deleted=2)
    with session_factory() as db:
        assert _task_ids(db) == set()
        assert _event_task_ids(db) == []


def test_keeps_a_terminal_task_inside_the_window_with_its_events(session_factory, make_service):
    """A task inside the window stays, together with its events."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "recent", "completed", finished=RECENT, events=(RECENT,))
    result = make_service().cleanup_sync()

    assert result == A2ATaskCleanupResult()
    with session_factory() as db:
        assert _task_ids(db) == {"recent"}
        assert _event_task_ids(db) == ["recent"]


@pytest.mark.parametrize("state", ["submitted", "working", "input-required", "auth-required", "TASK_STATE_INPUT_REQUIRED"])
def test_never_deletes_a_task_that_is_not_terminal(session_factory, make_service, state):
    """A task that can still wait on the caller stays, and so do its old events."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "waiting", state, finished=None, updated=OLD, events=(OLD,))
    result = make_service().cleanup_sync()

    assert result == A2ATaskCleanupResult()
    with session_factory() as db:
        assert _task_ids(db) == {"waiting"}
        assert _event_task_ids(db) == ["waiting"]


@pytest.mark.parametrize("state", sorted(TERMINAL_TASK_STATE_SPELLINGS) + ["COMPLETED", "TASK_STATE_CANCELED"])
def test_deletes_a_terminal_task_in_any_stored_spelling(session_factory, make_service, state):
    """The agent's own spelling of a terminal state counts, in the 0.3 and 1.0 forms."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "done", state, finished=OLD)
    assert make_service().cleanup_sync().tasks_deleted == 1


def test_terminal_spellings_are_all_terminal():
    """The SQL spellings and the Python check agree."""
    assert all(is_terminal_task_state(spelling) for spelling in TERMINAL_TASK_STATE_SPELLINGS)


def test_a_terminal_task_without_completed_at_ages_from_updated_at(session_factory, make_service):
    """A legacy terminal row with no completion time uses its last update."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "legacy", "failed", finished=None, updated=OLD)
    assert make_service().cleanup_sync().tasks_deleted == 1


def test_a_task_deletion_does_not_touch_the_events_of_the_same_task_id_on_another_agent(session_factory, make_service):
    """Task IDs repeat across agents, so the events match on the agent and the task."""
    with session_factory() as db:
        first, second = _agent(db, "first"), _agent(db, "second")
        _task(db, first, "shared", "completed", finished=OLD, events=(OLD,))
        _task(db, second, "shared", "working", events=(RECENT,))
    make_service(event_days=0).cleanup_sync()

    with session_factory() as db:
        assert db.execute(select(A2ATask.a2a_agent_id)).scalars().all() == [second]
        assert db.execute(select(A2ATaskEvent.a2a_agent_id)).scalars().all() == [second]


def test_event_retention_keeps_events_of_a_waiting_task_and_deletes_those_of_a_finished_task(session_factory, make_service):
    """The event window removes old events of a finished task and keeps those of a waiting task."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "finished", "completed", finished=RECENT, events=(OLD, RECENT))
        _task(db, agent_id, "waiting", "input-required", events=(OLD,))
    result = make_service(task_days=0, event_days=30).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=0, events_deleted=1)
    with session_factory() as db:
        assert _task_ids(db) == {"finished", "waiting"}
        assert _event_task_ids(db) == ["finished", "waiting"]


def test_event_retention_deletes_orphan_events(session_factory, make_service):
    """An old event with no task row, or with no agent, goes."""
    with session_factory() as db:
        agent_id = _agent(db)
        db.add(A2ATaskEvent(a2a_agent_id=agent_id, task_id="gone", event_id="e1", sequence=0, event_type="status", created_at=OLD))
        db.add(A2ATaskEvent(a2a_agent_id=None, task_id="agentless", event_id="e2", sequence=0, event_type="status", created_at=OLD))
        db.commit()
    assert make_service(task_days=0).cleanup_sync().events_deleted == 2


def test_a_window_of_zero_deletes_nothing(session_factory, make_service):
    """Zero disables both parts of the pass."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "old", "completed", finished=OLD, events=(OLD,))
    service = make_service(task_days=0, event_days=0)

    assert service.enabled is False
    assert service.cleanup_sync() == A2ATaskCleanupResult()
    with session_factory() as db:
        assert _task_ids(db) == {"old"}
        assert _event_task_ids(db) == ["old"]


def test_no_orphan_events_remain_after_the_task_pass(session_factory, make_service):
    """Deleting tasks in several batches leaves no event whose task is gone."""
    with session_factory() as db:
        agent_id = _agent(db)
        for index in range(7):
            _task(db, agent_id, f"old-{index}", "completed", finished=OLD, events=(OLD, OLD, RECENT))
        _task(db, agent_id, "keep", "completed", finished=RECENT, events=(RECENT,))
    result = make_service(batch_size=3, event_days=0).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=7, events_deleted=21)
    with session_factory() as db:
        assert _task_ids(db) == {"keep"}
        orphans = db.execute(select(func.count()).select_from(A2ATaskEvent).where(A2ATaskEvent.task_id != "keep")).scalar()  # pylint: disable=not-callable
        assert orphans == 0


def test_event_pass_runs_in_batches(session_factory, make_service):
    """A pass with more expired events than the batch size deletes them all."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "finished", "completed", finished=RECENT, events=(OLD,) * 8)
    assert make_service(task_days=0, batch_size=3).cleanup_sync().events_deleted == 8


@pytest.mark.asyncio
async def test_each_pass_logs_the_deleted_counts(session_factory, make_service, caplog):
    """The pass logs how many task and event rows it deleted."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "old", "completed", finished=OLD, events=(OLD,))
    with caplog.at_level(logging.INFO, logger=cleanup_module.logger.name):
        await make_service(event_days=0).cleanup()

    assert "deleted 1 task row(s) and 1 event row(s)" in caplog.text


@pytest.mark.asyncio
async def test_start_does_not_run_a_loop_when_both_windows_are_zero(make_service):
    """A disabled service starts no background task."""
    service = make_service(task_days=0, event_days=0)
    await service.start()
    assert service._task is None  # pylint: disable=protected-access


@pytest.mark.asyncio
@pytest.mark.parametrize("primary, expected_passes", [(True, 1), (False, 0)])
async def test_a_tick_cleans_on_the_primary_worker_only(make_service, primary, expected_passes):
    """A pass runs only on the primary worker."""
    service = make_service()
    passes = []

    async def fake_cleanup():
        passes.append(1)
        return A2ATaskCleanupResult()

    service.cleanup = fake_cleanup
    with patch.object(cleanup_module, "is_primary_worker", return_value=primary):
        await service._tick()  # pylint: disable=protected-access
    assert len(passes) == expected_passes


@pytest.mark.asyncio
async def test_start_and_shutdown_run_and_stop_the_loop(make_service):
    """An enabled service starts one background task and stops it."""
    service = make_service()
    await service.start()
    task = service._task  # pylint: disable=protected-access
    assert task is not None and not task.done()
    await service.shutdown()
    assert task.done()
    assert service._task is None  # pylint: disable=protected-access


def _run_on_new_loop(coroutine):
    """Run ``coroutine`` on a new event loop and close the loop without cancelling its tasks."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


def test_a_new_event_loop_replaces_a_task_left_by_a_closed_loop(make_service):
    """The service is a singleton. A loop that closes with the task pending must not block the next loop."""
    service = make_service()

    async def start_and_leave():
        await service.start()
        await asyncio.sleep(0)

    async def restart_and_stop():
        stale = service._task  # pylint: disable=protected-access
        await service.start()
        fresh = service._task  # pylint: disable=protected-access
        await asyncio.wait_for(service.shutdown(), timeout=5)
        return stale, fresh

    _run_on_new_loop(start_and_leave())
    stale, fresh = _run_on_new_loop(restart_and_stop())

    assert fresh is not stale
    assert fresh.done()


def test_shutdown_on_a_new_event_loop_ignores_a_task_left_by_a_closed_loop(make_service):
    """A shutdown without a start on the new loop does not wait on, or raise for, the old loop's task."""
    service = make_service()

    async def start_and_leave():
        await service.start()
        await asyncio.sleep(0)

    _run_on_new_loop(start_and_leave())
    _run_on_new_loop(asyncio.wait_for(service.shutdown(), timeout=5))

    assert service._task is None  # pylint: disable=protected-access


def test_get_service_returns_a_singleton():
    """The accessor returns one instance."""
    assert get_a2a_task_cleanup_service() is get_a2a_task_cleanup_service()
