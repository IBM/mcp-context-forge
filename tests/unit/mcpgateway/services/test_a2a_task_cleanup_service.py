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
import os
from unittest.mock import patch

# Third-Party
import pytest
from sqlalchemy import create_engine, event, func, insert, select, text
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


@pytest.fixture(scope="module")
def postgres_engine():
    """Return an engine on the PostgreSQL database in ``TEST_POSTGRES_URL`` with the tables created, or skip the test."""
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL not set")
    engine = create_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def session_factory(request):
    """Return a session factory on an in-memory SQLite database or on PostgreSQL. The engine hangs on the factory for the tests that listen to it."""
    if request.param == "postgres":
        engine = request.getfixturevalue("postgres_engine")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM a2a_task_events"))
            conn.execute(text("DELETE FROM a2a_tasks"))
            conn.execute(text("DELETE FROM a2a_agents"))
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    factory.engine = engine
    return factory


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    """Skip the sleep between batches."""
    monkeypatch.setattr(cleanup_module.settings, "metrics_cleanup_batch_sleep_ms", 0)


@pytest.fixture
def make_service(session_factory, monkeypatch):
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
        monkeypatch.setattr(cleanup_module, "fresh_db_session", fresh_session)
        return service

    return build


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


@pytest.mark.parametrize("state", ["submitted", "working", "input-required", "auth-required", "TASK_STATE_INPUT_REQUIRED", "unknown", ""])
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
    """The SQL spellings and the Python check agree in both directions."""
    assert all(is_terminal_task_state(spelling) for spelling in TERMINAL_TASK_STATE_SPELLINGS)
    states = ["submitted", "working", "input-required", "auth-required", "completed", "canceled", "failed", "rejected"]
    protocol_spellings = states + [f"TASK_STATE_{state.upper().replace('-', '_')}" for state in states]
    assert {spelling.lower() for spelling in protocol_spellings if is_terminal_task_state(spelling)} <= set(TERMINAL_TASK_STATE_SPELLINGS)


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


def test_a_failed_pass_logs_the_rows_it_already_committed(session_factory, make_service, monkeypatch, caplog):
    """A batch that commits before the pass fails is still counted in the log."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "old", "completed", finished=OLD, events=(OLD, OLD))
    service = make_service(batch_size=1)

    def fail():
        raise RuntimeError("database gone")

    monkeypatch.setattr(service, "_pause", fail)
    with caplog.at_level(logging.INFO, logger=cleanup_module.logger.name), pytest.raises(RuntimeError):
        service.cleanup_sync()

    assert "deleted 1 expired task event row(s)" in caplog.text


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


def _bulk_tasks(db, agent_id, count, state="completed", finished=OLD):
    """Insert ``count`` tasks, each with one event, in two bulk statements."""
    db.execute(insert(A2ATask), [{"id": f"row-{i}", "a2a_agent_id": agent_id, "task_id": f"bulk-{i}", "state": state, "completed_at": finished, "updated_at": finished} for i in range(count)])
    db.execute(
        insert(A2ATaskEvent),
        [{"id": f"ev-{i}", "a2a_agent_id": agent_id, "task_id": f"bulk-{i}", "event_id": f"bulk-{i}-0", "sequence": 0, "event_type": "status", "created_at": finished} for i in range(count)],
    )
    db.commit()


def test_a_pass_over_more_tasks_than_the_sql_variable_limit_deletes_them_all(session_factory, make_service):
    """The batch DELETE selects its own rows, so no id list goes to the database as bind parameters. The largest batch size works on any database."""
    with session_factory() as db:
        agent_id = _agent(db)
        _bulk_tasks(db, agent_id, 35000)

    result = make_service(batch_size=100000).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=35000, events_deleted=35000)


def _deleted_tables(engine):
    """Record the table of every DELETE statement the engine runs."""
    tables = []

    @event.listens_for(engine, "after_cursor_execute")
    def record(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("DELETE"):
            tables.append(statement.split()[2])

    return tables


def test_the_events_of_a_task_go_in_batches_before_the_task_row(session_factory, make_service):
    """One task with 25 events and a batch size of 4 takes 7 event batches and one empty check, and then one task batch and one empty check."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "streaming", "completed", finished=OLD, events=(OLD,) * 25)
    tables = _deleted_tables(session_factory.engine)

    result = make_service(batch_size=4, event_days=0).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=1, events_deleted=25)
    assert tables == ["a2a_task_events"] * 8 + ["a2a_tasks"] * 2


def test_a_task_that_changes_state_during_the_pass_is_not_deleted(session_factory, make_service):
    """The DELETE repeats the terminal check, so a task that the agent reuses between the read and the delete stays, with its events."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "reused", "completed", finished=OLD, events=(OLD, OLD))
    flipped = []

    @event.listens_for(session_factory.engine, "before_cursor_execute")
    def reuse_the_task(conn, _cursor, statement, *_args):
        if not flipped and statement.lstrip().upper().startswith("DELETE FROM A2A_TASK_EVENTS"):
            flipped.append(True)
            conn.exec_driver_sql("UPDATE a2a_tasks SET state = 'working', completed_at = NULL, updated_at = CURRENT_TIMESTAMP")

    result = make_service(event_days=0).cleanup_sync()

    assert flipped and result == A2ATaskCleanupResult()
    with session_factory() as db:
        assert _task_ids(db) == {"reused"}
        assert _event_task_ids(db) == ["reused", "reused"]


def test_an_event_of_a_task_that_changes_state_during_the_event_pass_is_not_deleted(session_factory, make_service):
    """The event DELETE repeats the live-task check."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "reused", "completed", finished=RECENT, events=(OLD,))
    flipped = []

    @event.listens_for(session_factory.engine, "before_cursor_execute")
    def reuse_the_task(conn, _cursor, statement, *_args):
        if not flipped and statement.lstrip().upper().startswith("DELETE FROM A2A_TASK_EVENTS"):
            flipped.append(True)
            conn.exec_driver_sql("UPDATE a2a_tasks SET state = 'working'")

    result = make_service(task_days=0).cleanup_sync()

    assert flipped and result == A2ATaskCleanupResult()


def test_a_failed_task_batch_leaves_no_event_without_its_task(session_factory, make_service):
    """The events go before the task rows. A failure on the task commit leaves the tasks, and never an event whose task is gone."""
    with session_factory() as db:
        agent_id = _agent(db)
        for index in range(3):
            _task(db, agent_id, f"old-{index}", "completed", finished=OLD, events=(OLD,))

    class FailingCommit(Exception):
        pass

    commits = []
    real_session = session_factory

    @contextmanager
    def failing_session():
        db = real_session()
        original_commit = db.commit

        def commit():
            commits.append(1)
            if len(commits) == 2:
                db.rollback()
                raise FailingCommit()
            original_commit()

        db.commit = commit
        try:
            yield db
        finally:
            db.close()

    service = make_service(event_days=0)
    with patch.object(cleanup_module, "fresh_db_session", failing_session), pytest.raises(FailingCommit):
        service.cleanup_sync()

    with session_factory() as db:
        remaining_tasks = _task_ids(db)
        assert remaining_tasks == {"old-0", "old-1", "old-2"}
        assert set(_event_task_ids(db)) <= remaining_tasks


def test_shutdown_stops_a_pass_between_batches(session_factory, make_service):
    """A pass that runs in a worker thread stops at the next batch once the service shuts down."""
    with session_factory() as db:
        agent_id = _agent(db)
        for index in range(5):
            _task(db, agent_id, f"old-{index}", "completed", finished=OLD)
    service = make_service(batch_size=2, event_days=0)
    service._shutdown_event = asyncio.Event()  # pylint: disable=protected-access
    service._shutdown_event.set()  # pylint: disable=protected-access

    assert service.cleanup_sync() == A2ATaskCleanupResult()
    with session_factory() as db:
        assert len(_task_ids(db)) == 5


def test_the_events_of_a_terminal_task_go_at_the_shorter_window(session_factory, make_service):
    """With an event window shorter than the task window, the events go first and the task stays."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "mid", "completed", finished=NOW - timedelta(days=60), events=(NOW - timedelta(days=60),))

    result = make_service(task_days=90, event_days=30).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=0, events_deleted=1)
    with session_factory() as db:
        assert _task_ids(db) == {"mid"}
        assert _event_task_ids(db) == []


def test_a_longer_event_window_has_no_effect_for_a_terminal_task(session_factory, make_service):
    """The task pass deletes the events of an expired task, whatever the event window."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "old", "completed", finished=NOW - timedelta(days=60), events=(NOW - timedelta(days=60),))

    result = make_service(task_days=30, event_days=90).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=1, events_deleted=1)


def test_event_retention_matches_tasks_on_agent_and_task_id(session_factory, make_service):
    """The same task ID on two agents: a finished task on one agent does not make the events of a working task on the other agent expire."""
    with session_factory() as db:
        first, second = _agent(db, "first"), _agent(db, "second")
        _task(db, first, "shared", "completed", finished=RECENT, events=(OLD,))
        _task(db, second, "shared", "working", events=(OLD,))

    result = make_service(task_days=0).cleanup_sync()

    assert result == A2ATaskCleanupResult(events_deleted=1)
    with session_factory() as db:
        assert db.execute(select(A2ATaskEvent.a2a_agent_id)).scalars().all() == [second]


@pytest.mark.parametrize("count", [3, 6, 7], ids=["one-batch", "exact-multiple", "partial-last-batch"])
def test_a_pass_deletes_every_row_for_a_count_at_or_around_a_batch_multiple(session_factory, make_service, count):
    """A row count equal to the batch size, or to a multiple of it, ends with an empty batch and loses nothing."""
    with session_factory() as db:
        agent_id = _agent(db)
        for index in range(count):
            _task(db, agent_id, f"old-{index}", "completed", finished=OLD, events=(OLD,))

    result = make_service(batch_size=3, event_days=0).cleanup_sync()

    assert result == A2ATaskCleanupResult(tasks_deleted=count, events_deleted=count)


def test_the_cutoff_is_exclusive_on_the_task_age(session_factory, make_service):
    """A task one minute inside the window stays, and one minute outside goes."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "inside", "completed", finished=cutoff + timedelta(minutes=1))
        _task(db, agent_id, "outside", "completed", finished=cutoff - timedelta(minutes=1))

    make_service(event_days=0).cleanup_sync()

    with session_factory() as db:
        assert _task_ids(db) == {"inside"}


def test_a_pass_with_both_windows_returns_the_exact_counts(session_factory, make_service):
    """The task pass and the event pass add up without a double count."""
    with session_factory() as db:
        agent_id = _agent(db)
        _task(db, agent_id, "old", "completed", finished=OLD, events=(OLD, OLD))
        _task(db, agent_id, "recent", "completed", finished=RECENT, events=(OLD, RECENT))
        _task(db, agent_id, "waiting", "working", events=(OLD,))

    assert make_service().cleanup_sync() == A2ATaskCleanupResult(tasks_deleted=1, events_deleted=3)


def test_the_pass_sleeps_between_batches(session_factory, make_service, monkeypatch):
    """The configured pause runs once after each batch that deleted rows."""
    monkeypatch.setattr(cleanup_module.settings, "metrics_cleanup_batch_sleep_ms", 7)
    sleeps = []
    monkeypatch.setattr(cleanup_module.time, "sleep", sleeps.append)
    with session_factory() as db:
        agent_id = _agent(db)
        for index in range(4):
            _task(db, agent_id, f"old-{index}", "completed", finished=OLD)

    make_service(batch_size=2, event_days=0).cleanup_sync()

    assert sleeps == [0.007, 0.007]


def test_the_event_table_has_an_index_on_the_creation_time():
    """The event pass filters on created_at, so the model declares the index that the migration creates."""
    assert "ix_a2a_task_events_created_at" in {index.name for index in A2ATaskEvent.__table__.indexes}


@pytest.mark.asyncio
async def test_start_twice_keeps_one_task(make_service):
    """A second start on the same loop does not start a second background task."""
    service = make_service()
    await service.start()
    first = service._task  # pylint: disable=protected-access
    await service.start()

    assert service._task is first  # pylint: disable=protected-access
    await service.shutdown()


@pytest.mark.asyncio
async def test_the_loop_runs_a_pass_after_the_startup_delay_and_again_after_each_interval(make_service, monkeypatch):
    """The first pass comes shortly after startup, and a later pass follows each interval."""
    service = make_service()
    service.startup_delay_seconds = 0
    service.interval_hours = 0.00001
    ticks = []
    two_ticks = asyncio.Event()

    async def tick():
        ticks.append(1)
        if len(ticks) == 2:
            two_ticks.set()

    service._tick = tick  # pylint: disable=protected-access
    await service.start()
    await asyncio.wait_for(two_ticks.wait(), timeout=5)
    await service.shutdown()

    assert len(ticks) >= 2


@pytest.mark.asyncio
async def test_the_loop_survives_a_failing_pass_and_logs_it(make_service, monkeypatch, caplog):
    """A pass that raises is logged, and the next pass still runs."""
    service = make_service()
    service.startup_delay_seconds = 0
    service.interval_hours = 0.00001
    calls = []
    recovered = asyncio.Event()

    async def tick():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db down")
        recovered.set()

    service._tick = tick  # pylint: disable=protected-access
    with caplog.at_level(logging.ERROR, logger=cleanup_module.logger.name):
        await service.start()
        await asyncio.wait_for(recovered.wait(), timeout=5)
        await service.shutdown()

    assert "A2A task cleanup pass failed: db down" in caplog.text


@pytest.mark.asyncio
async def test_the_first_pass_waits_for_the_startup_delay_only(make_service, monkeypatch):
    """With the default delay and a 6 hour interval, the first pass does not wait 6 hours."""
    service = make_service()
    service.startup_delay_seconds = 60
    waits = []
    real_wait_for = asyncio.wait_for

    async def record(awaitable, timeout):
        waits.append(timeout)
        return await real_wait_for(awaitable, timeout=0)

    monkeypatch.setattr(cleanup_module.asyncio, "wait_for", record)
    service._tick = lambda: asyncio.sleep(0)  # pylint: disable=protected-access
    shutdown_event = asyncio.Event()
    task = asyncio.create_task(service._loop(shutdown_event))  # pylint: disable=protected-access
    await asyncio.sleep(0.05)
    shutdown_event.set()
    await asyncio.sleep(0.05)
    task.cancel()

    assert waits[0] == service.startup_delay_seconds == 60
    assert waits[1] == service.interval_hours * 3600
