# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_observability_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for ObservabilityCleanupService.
"""

# Standard
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.db import (
    Base,
    ObservabilityEvent,
    ObservabilityMetric,
    ObservabilitySpan,
    ObservabilityTrace,
)
from mcpgateway.services.observability_cleanup_service import (
    get_observability_cleanup_service,
    ObservabilityCleanupResult,
    ObservabilityCleanupService,
)


@pytest.fixture
def sqlite_session_factory():
    """Create an isolated in-memory SQLite database with foreign keys enabled."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(
        bind=engine,
        tables=[
            ObservabilityTrace.__table__,
            ObservabilitySpan.__table__,
            ObservabilityEvent.__table__,
            ObservabilityMetric.__table__,
        ],
    )
    session_cls = sessionmaker(bind=engine)

    @contextmanager
    def _fresh_session():
        session = session_cls()
        try:
            yield session
        finally:
            session.close()

    yield _fresh_session
    engine.dispose()


class TestObservabilityCleanupResult:
    """Tests for ObservabilityCleanupResult dataclass."""

    def test_total_deleted_traces(self):
        """total_deleted_traces sums age-based and cap-based deletions."""
        result = ObservabilityCleanupResult(
            deleted_traces_by_age=4,
            deleted_traces_by_cap=3,
            deleted_metrics=2,
            remaining_traces=10,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.25,
        )
        assert result.total_deleted_traces == 7
        assert result.error is None


class TestObservabilityCleanupService:
    """Tests for ObservabilityCleanupService."""

    def test_init_defaults(self):
        """Service picks up sensible defaults from settings."""
        fake_settings = SimpleNamespace(
            observability_trace_retention_days=7,
            observability_max_traces=100000,
            observability_cleanup_batch_size=1000,
            observability_cleanup_batch_sleep_ms=50,
            observability_cleanup_interval_hours=1,
            observability_cleanup_enabled=True,
        )
        with patch("mcpgateway.services.observability_cleanup_service.settings", fake_settings):
            service = ObservabilityCleanupService()

        assert service.enabled is True
        assert service.retention_days == 7
        assert service.max_traces == 100000
        assert service.batch_size == 1000
        assert service.batch_sleep_ms == 50
        assert service.cleanup_interval_hours == 1

    def test_init_custom_values_and_stats(self):
        """Explicit constructor arguments override settings and appear in get_stats."""
        service = ObservabilityCleanupService(
            retention_days=14,
            max_traces=5000,
            batch_size=250,
            batch_sleep_ms=0,
            cleanup_interval_hours=6,
            enabled=False,
        )
        stats = service.get_stats()
        assert stats == {
            "enabled": False,
            "retention_days": 14,
            "max_traces": 5000,
            "batch_size": 250,
            "batch_sleep_ms": 0,
            "cleanup_interval_hours": 6,
            "total_traces_cleaned": 0,
            "total_metrics_cleaned": 0,
            "cleanup_runs": 0,
        }

    @pytest.mark.asyncio
    async def test_cleanup_once_deletes_old_traces_cascades_and_preserves_recent_metrics(self, sqlite_session_factory):
        """Age-based cleanup deletes expired traces, cascades spans/events, nullifies recent metric FK, and deletes old metrics."""
        now = datetime.now(timezone.utc)
        old_time = now - timedelta(days=10)
        recent_time = now - timedelta(hours=2)

        with sqlite_session_factory() as db:
            old_trace = ObservabilityTrace(trace_id="trace-old", name="POST /mcp", start_time=old_time, status="ok")
            recent_trace = ObservabilityTrace(trace_id="trace-new", name="POST /mcp", start_time=recent_time, status="ok")
            db.add_all([old_trace, recent_trace])
            db.flush()

            old_span = ObservabilitySpan(span_id="span-old", trace_id="trace-old", name="tool.call", start_time=old_time)
            new_span = ObservabilitySpan(span_id="span-new", trace_id="trace-new", name="tool.call", start_time=recent_time)
            db.add_all([old_span, new_span])
            db.flush()

            db.add_all(
                [
                    ObservabilityEvent(span_id="span-old", name="log", timestamp=old_time, message="old"),
                    ObservabilityEvent(span_id="span-new", name="log", timestamp=recent_time, message="new"),
                    ObservabilityMetric(name="http.duration.old", metric_type="histogram", value=12.0, timestamp=old_time, trace_id="trace-old"),
                    ObservabilityMetric(name="standalone.metric", metric_type="counter", value=1.0, timestamp=old_time, trace_id=None),
                    ObservabilityMetric(name="recent.from.old.trace", metric_type="gauge", value=5.0, timestamp=recent_time, trace_id="trace-old"),
                    ObservabilityMetric(name="http.duration.new", metric_type="histogram", value=8.0, timestamp=recent_time, trace_id="trace-new"),
                ]
            )
            db.commit()

        service = ObservabilityCleanupService(retention_days=7, max_traces=100, batch_size=1, batch_sleep_ms=0)
        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", sqlite_session_factory):
            result = await service.cleanup_once()

        assert result.error is None
        assert result.deleted_traces_by_age == 1
        assert result.deleted_traces_by_cap == 0
        assert result.deleted_metrics == 2
        assert result.remaining_traces == 1

        with sqlite_session_factory() as db:
            assert [t.trace_id for t in db.query(ObservabilityTrace).all()] == ["trace-new"]
            assert [s.span_id for s in db.query(ObservabilitySpan).all()] == ["span-new"]
            assert [e.message for e in db.query(ObservabilityEvent).all()] == ["new"]
            remaining_metrics = {m.name: m.trace_id for m in db.query(ObservabilityMetric).all()}
            assert remaining_metrics == {
                "recent.from.old.trace": None,
                "http.duration.new": "trace-new",
            }

    @pytest.mark.asyncio
    async def test_cleanup_once_enforces_max_traces_retaining_newest(self, sqlite_session_factory):
        """Cap enforcement deletes excess traces in batches until row count <= max_traces."""
        now = datetime.now(timezone.utc)

        with sqlite_session_factory() as db:
            for idx in range(5):
                db.add(
                    ObservabilityTrace(
                        trace_id=f"trace-{idx}",
                        name="POST /mcp",
                        start_time=now - timedelta(minutes=50 - idx * 10),
                        status="ok",
                    )
                )
            db.commit()

        service = ObservabilityCleanupService(retention_days=7, max_traces=2, batch_size=2, batch_sleep_ms=10)
        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", sqlite_session_factory):
            with patch.object(service._stop_requested, "wait", return_value=False) as mock_wait:
                result = await service.cleanup_once()

        assert result.error is None
        assert result.deleted_traces_by_age == 0
        assert result.deleted_traces_by_cap == 3
        assert result.remaining_traces == 2
        mock_wait.assert_called_once_with(0.01)

        with sqlite_session_factory() as db:
            remaining_ids = [t.trace_id for t in db.query(ObservabilityTrace).order_by(ObservabilityTrace.start_time.asc()).all()]
            assert remaining_ids == ["trace-3", "trace-4"]

    def test_trim_excess_traces_with_identical_start_times_uses_trace_id_tiebreaker(self, sqlite_session_factory):
        """When start_time ties, trace_id DESC deterministically selects which newest rows remain."""
        same_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        with sqlite_session_factory() as db:
            db.add_all([ObservabilityTrace(trace_id=f"trace-{idx:02d}", name="POST /mcp", start_time=same_time, status="ok") for idx in range(6)])
            db.commit()

        service = ObservabilityCleanupService(retention_days=7, max_traces=2, batch_size=2, batch_sleep_ms=0)
        with sqlite_session_factory() as db:
            deleted, remaining = service._trim_excess_traces(db, max_traces=2)

        assert deleted == 4
        assert remaining == 2
        with sqlite_session_factory() as db:
            remaining_ids = [t.trace_id for t in db.query(ObservabilityTrace).order_by(ObservabilityTrace.trace_id.asc()).all()]
            assert remaining_ids == ["trace-04", "trace-05"]

    def test_delete_traces_before_sleeps_only_after_full_batches(self):
        """Sleep occurs after full batches and not after final partial batches."""
        service = ObservabilityCleanupService(batch_size=2, batch_sleep_ms=50)
        cutoff = datetime.now(timezone.utc)

        mock_db = MagicMock()
        mock_db.execute.side_effect = [MagicMock(rowcount=2), MagicMock(rowcount=1)]

        with patch.object(service._stop_requested, "wait", return_value=False) as mock_wait:
            deleted = service._delete_traces_before(mock_db, cutoff)

        assert deleted == 3
        mock_wait.assert_called_once_with(0.05)

    def test_trim_excess_traces_interleaved_callers_do_not_over_delete(self, tmp_path):
        """Interleaving two cap-trim callers on 100 rows (max_traces=10, batch=30) leaves 10 newest rows."""
        db_path = tmp_path / "obs_cleanup_interleaved.db"
        engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False, "timeout": 5},
        )

        @event.listens_for(engine, "connect")
        def _enable_fks(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(bind=engine, tables=[ObservabilityTrace.__table__])
        session_cls = sessionmaker(bind=engine)

        turn_a = threading.Event()
        turn_b = threading.Event()
        turn_a.set()
        t1 = None
        t2 = None

        try:
            now = datetime.now(timezone.utc)
            with session_cls() as db:
                db.add_all(
                    [
                        ObservabilityTrace(
                            trace_id=f"trace-{idx:03d}",
                            name="POST /mcp",
                            start_time=now - timedelta(minutes=100 - idx),
                            status="ok",
                        )
                        for idx in range(100)
                    ]
                )
                db.commit()

            service_a = ObservabilityCleanupService(retention_days=7, max_traces=10, batch_size=30, batch_sleep_ms=1)
            service_b = ObservabilityCleanupService(retention_days=7, max_traces=10, batch_size=30, batch_sleep_ms=1)

            def _yield_to_b(stop_event=None):
                del stop_event
                turn_a.clear()
                turn_b.set()
                if not turn_a.wait(timeout=5):
                    raise TimeoutError("Timed out waiting for turn_a")

            def _yield_to_a(stop_event=None):
                del stop_event
                turn_b.clear()
                turn_a.set()
                if not turn_b.wait(timeout=5):
                    raise TimeoutError("Timed out waiting for turn_b")

            service_a._sleep_between_batches = _yield_to_b
            service_b._sleep_between_batches = _yield_to_a

            results: list[tuple[int, int]] = []
            errors: list[Exception] = []

            def _run(svc: ObservabilityCleanupService, my_turn: threading.Event, other_turn: threading.Event) -> None:
                try:
                    if not my_turn.wait(timeout=5):
                        raise TimeoutError("Timed out waiting to start worker")
                    with session_cls() as db:
                        results.append(svc._trim_excess_traces(db, max_traces=10))
                except Exception as exc:  # pragma: no cover - test failure diagnostic
                    errors.append(exc)
                finally:
                    other_turn.set()

            t1 = threading.Thread(target=_run, args=(service_a, turn_a, turn_b))
            t2 = threading.Thread(target=_run, args=(service_b, turn_b, turn_a))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            assert not t1.is_alive()
            assert not t2.is_alive()
            assert not errors
            assert len(results) == 2
            assert sum(deleted for deleted, _ in results) == 90
            assert all(remaining == 10 for _, remaining in results)

            with session_cls() as db:
                remaining_ids = [t.trace_id for t in db.query(ObservabilityTrace).order_by(ObservabilityTrace.start_time.asc()).all()]
                assert len(remaining_ids) == 10
                assert remaining_ids == [f"trace-{idx:03d}" for idx in range(90, 100)]
        finally:
            turn_a.set()
            turn_b.set()
            if t1 is not None and t1.is_alive():
                t1.join(timeout=5)
            if t2 is not None and t2.is_alive():
                t2.join(timeout=5)
            engine.dispose()

    @pytest.mark.asyncio
    async def test_cleanup_once_uses_bounded_bind_params_under_strict_sqlite_limit(self, sqlite_session_factory):
        """Subquery DELETE uses <=3 bind parameters and succeeds even with SQLITE_LIMIT_VARIABLE_NUMBER=16 and batch_size=40000."""
        now = datetime.now(timezone.utc)
        old_time = now - timedelta(days=10)
        recent_time = now - timedelta(minutes=5)

        with sqlite_session_factory() as db:
            db.add_all(
                [ObservabilityTrace(trace_id=f"old-{idx:02d}", name="POST /mcp", start_time=old_time, status="ok") for idx in range(25)]
                + [
                    ObservabilityTrace(
                        trace_id=f"new-{idx:02d}",
                        name="POST /mcp",
                        start_time=recent_time + timedelta(seconds=idx),
                        status="ok",
                    )
                    for idx in range(25)
                ]
                + [ObservabilityMetric(name="m", metric_type="counter", value=1.0, timestamp=old_time) for _ in range(20)]
            )
            db.commit()
            engine = db.get_bind()
            raw_conn = db.connection().connection.driver_connection
            # Restrict SQLite variable limit below the number of rows deleted in a single batch
            raw_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)

        delete_param_counts: list[int] = []

        def _capture_params(_conn, _cursor, statement, parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("DELETE"):
                param_count = len(parameters) if isinstance(parameters, (list, tuple, dict)) else 0
                delete_param_counts.append(param_count)

        event.listen(engine, "before_cursor_execute", _capture_params)
        try:
            service = ObservabilityCleanupService(retention_days=7, max_traces=5, batch_size=40000, batch_sleep_ms=0)
            with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", sqlite_session_factory):
                result = await service.cleanup_once()
        finally:
            event.remove(engine, "before_cursor_execute", _capture_params)

        assert result.error is None
        assert result.deleted_traces_by_age == 25
        assert result.deleted_traces_by_cap == 20
        assert result.deleted_metrics == 20
        assert result.remaining_traces == 5
        assert len(delete_param_counts) >= 3
        assert max(delete_param_counts) <= 3

    def test_cleanup_sync_rolls_back_and_reports_error_on_exception(self):
        """Database failures roll back the session and populate ObservabilityCleanupResult.error."""
        service = ObservabilityCleanupService()
        mock_db = MagicMock()
        mock_db.execute.side_effect = RuntimeError("db unavailable")

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session") as mock_ctx:
            mock_ctx.return_value.__enter__.return_value = mock_db
            mock_ctx.return_value.__exit__.return_value = False
            result = service._cleanup_sync(datetime.now(timezone.utc), 100)

        assert result.error == "db unavailable"
        assert result.remaining_traces == -1
        mock_db.rollback.assert_called_once()

    def test_cleanup_sync_handles_unknown_rowcount_by_rolling_back(self):
        """Unknown negative DELETE rowcount raises before commit and rolls back."""
        service = ObservabilityCleanupService(batch_size=10)
        mock_db = MagicMock()
        mock_db.execute.return_value = MagicMock(rowcount=-1)

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session") as mock_ctx:
            mock_ctx.return_value.__enter__.return_value = mock_db
            mock_ctx.return_value.__exit__.return_value = False
            result = service._cleanup_sync(datetime.now(timezone.utc), 100)

        assert result.error is not None
        assert "unknown DELETE rowcount" in result.error
        mock_db.commit.assert_not_called()
        mock_db.rollback.assert_called_once()

    def test_cleanup_sync_preserves_committed_counts_and_empty_exception_name(self):
        """Committed batches stay accounted for when a later batch raises an empty-message exception."""
        service = ObservabilityCleanupService(batch_size=2, batch_sleep_ms=0)
        mock_db = MagicMock()
        mock_db.execute.side_effect = [MagicMock(rowcount=2), RuntimeError()]

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session") as mock_ctx:
            mock_ctx.return_value.__enter__.return_value = mock_db
            mock_ctx.return_value.__exit__.return_value = False
            result = service._cleanup_sync(datetime.now(timezone.utc), 100)

        assert result.deleted_traces_by_age == 2
        assert result.error == "RuntimeError"
        mock_db.commit.assert_called_once()
        mock_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_shutdown_stops_inflight_cleanup_between_batches(self, sqlite_session_factory):
        """Calling shutdown() wakes a sleeping cleanup thread and stops remaining batches cleanly."""
        now = datetime.now(timezone.utc)
        old_time = now - timedelta(days=10)
        with sqlite_session_factory() as db:
            db.add_all([ObservabilityTrace(trace_id=f"old-{idx}", name="POST /mcp", start_time=old_time, status="ok") for idx in range(6)])
            db.commit()

        service = ObservabilityCleanupService(
            enabled=True,
            retention_days=7,
            max_traces=100,
            batch_size=2,
            batch_sleep_ms=5000,
            cleanup_interval_hours=1,
        )
        first_batch_done = threading.Event()
        original_sleep = service._sleep_between_batches

        def _signal_then_sleep(stop_event=None):
            first_batch_done.set()
            original_sleep(stop_event=stop_event)

        service._sleep_between_batches = _signal_then_sleep

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", sqlite_session_factory):
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
                try:
                    await service.start()
                    assert await asyncio.to_thread(first_batch_done.wait, 5.0)
                finally:
                    await service.shutdown()

        assert service._sync_idle.is_set()
        assert service._cleanup_task is not None and service._cleanup_task.done()
        with sqlite_session_factory() as db:
            remaining_count = db.query(ObservabilityTrace).count()
            # First batch deleted 2 rows; shutdown stopped the loop before deleting all 6
            assert remaining_count == 4

    @pytest.mark.asyncio
    async def test_shutdown_timeout_blocks_restart_until_inflight_thread_drains(self, sqlite_session_factory, caplog):
        """If shutdown times out on a blocked batch, error is logged, restart is refused until drained, then restart succeeds with a fresh stop event."""
        now = datetime.now(timezone.utc)
        old_time = now - timedelta(days=10)
        with sqlite_session_factory() as db:
            db.add_all([ObservabilityTrace(trace_id=f"old-{idx}", name="POST /mcp", start_time=old_time, status="ok") for idx in range(6)])
            db.commit()

        service = ObservabilityCleanupService(
            enabled=True,
            retention_days=7,
            max_traces=100,
            batch_size=2,
            batch_sleep_ms=0,
            cleanup_interval_hours=1,
        )
        service._shutdown_wait_seconds = 0.05

        entered_batch = threading.Event()
        release_batch = threading.Event()
        original_delete = service._delete_traces_before

        def _blocking_delete(db, cutoff, *, require_primary=False, progress=None, stop_event=None):
            entered_batch.set()
            release_batch.wait(timeout=5.0)
            return original_delete(db, cutoff, require_primary=require_primary, progress=progress, stop_event=stop_event)

        service._delete_traces_before = _blocking_delete

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", sqlite_session_factory):
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
                try:
                    await service.start()
                    first_stop_event = service._stop_requested
                    assert await asyncio.to_thread(entered_batch.wait, 5.0)

                    with caplog.at_level(logging.INFO, logger="mcpgateway.services.observability_cleanup_service"):
                        await service.shutdown()

                    assert any("did not finish within" in rec.message and rec.levelno == logging.ERROR for rec in caplog.records)
                    assert not any("shutdown complete" in rec.message for rec in caplog.records)

                    # Old thread is still blocked; service is not idle and refuses a concurrent restart
                    assert not service._sync_idle.is_set()
                    old_task = service._cleanup_task
                    await service.start()
                    assert service._cleanup_task is old_task

                    # Unblock old thread: its per-run stop_event is already set so it deletes 0 rows and marks idle
                    release_batch.set()
                    assert await asyncio.to_thread(service._sync_idle.wait, 5.0)
                    with sqlite_session_factory() as db:
                        assert db.query(ObservabilityTrace).count() == 6

                    # Once drained, restarting succeeds with a brand-new stop event and cleans up expired rows
                    service._delete_traces_before = original_delete
                    await service.start()
                    assert service._cleanup_task is not old_task
                    assert service._stop_requested is not first_stop_event
                    assert not service._stop_requested.is_set()
                    deadline = time.monotonic() + 5.0
                    while service.get_stats()["cleanup_runs"] < 1 and time.monotonic() < deadline:
                        await asyncio.sleep(0.01)
                    assert service.get_stats()["cleanup_runs"] >= 1
                finally:
                    release_batch.set()
                    await service.shutdown()

        with sqlite_session_factory() as db:
            assert db.query(ObservabilityTrace).count() == 0

    def test_shutdown_timeout_is_bounded_when_default_executor_is_saturated(self):
        """shutdown() enforces its drain timeout on the event loop even when the default thread pool is saturated."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=1)
        service._shutdown_wait_seconds = 0.05
        entered = threading.Event()
        release = threading.Event()

        def _blocked_sync(_cutoff, _max_traces, _require_primary=False, _stop_event=None):
            service._enter_sync_pass()
            try:
                entered.set()
                release.wait(timeout=5.0)
            finally:
                service._exit_sync_pass()
            return ObservabilityCleanupResult(0, 0, 0, 0, datetime.now(timezone.utc), 0.0)

        async def _scenario():
            loop = asyncio.get_running_loop()
            single_worker_pool = ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(single_worker_pool)
            try:
                with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
                    with patch.object(service, "_cleanup_sync", side_effect=_blocked_sync):
                        await service.start()
                        # Wait without consuming the single worker thread
                        deadline = time.monotonic() + 5.0
                        while not entered.is_set() and time.monotonic() < deadline:
                            await asyncio.sleep(0.01)
                        assert entered.is_set()

                        t0 = time.monotonic()
                        await service.shutdown()
                        elapsed = time.monotonic() - t0

                        assert elapsed < 0.3
                        assert not service._sync_idle.is_set()
            finally:
                release.set()
                single_worker_pool.shutdown(wait=True)

        asyncio.run(_scenario())

    def test_restart_across_event_loops_creates_fresh_shutdown_event(self):
        """Restarting the same service instance on a new event loop does not fail with a stale asyncio.Event."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=1)
        fake_result = ObservabilityCleanupResult(0, 0, 0, 0, datetime.now(timezone.utc), 0.01)

        async def _cycle():
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
                with patch.object(service, "cleanup_once", new=AsyncMock(return_value=fake_result)):
                    await service.start()
                    await asyncio.sleep(0.02)
                    await service.shutdown()

        asyncio.run(_cycle())
        first_event = service._shutdown_event
        asyncio.run(_cycle())
        assert service._shutdown_event is not first_event

    @pytest.mark.asyncio
    async def test_concurrent_cleanup_once_keeps_sync_idle_clear_until_all_finish(self):
        """_sync_idle stays unset while any concurrent cleanup_once thread is still active."""
        service = ObservabilityCleanupService(enabled=True)
        pass1_entered = threading.Event()
        pass2_entered = threading.Event()
        release_pass1 = threading.Event()
        release_pass2 = threading.Event()
        call_index = 0
        call_lock = threading.Lock()

        @contextmanager
        def _blocking_session():
            nonlocal call_index
            with call_lock:
                call_index += 1
                idx = call_index
            if idx == 1:
                pass1_entered.set()
                release_pass1.wait(timeout=5.0)
            else:
                pass2_entered.set()
                release_pass2.wait(timeout=5.0)
            mock_db = MagicMock()
            mock_db.execute.return_value = MagicMock(rowcount=0, scalar=MagicMock(return_value=0))
            yield mock_db

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", _blocking_session):
            task1 = asyncio.create_task(service.cleanup_once())
            task2 = None
            try:
                # Wait for task1 to claim pass 1 before spawning task2 to avoid thread-pool scheduling nondeterminism
                assert await asyncio.to_thread(pass1_entered.wait, 5.0)
                task2 = asyncio.create_task(service.cleanup_once())
                assert await asyncio.to_thread(pass2_entered.wait, 5.0)
                assert not service._sync_idle.is_set()

                release_pass1.set()
                await task1
                # Task 2 is still running, so _sync_idle must still be clear
                assert not service._sync_idle.is_set()

                release_pass2.set()
                await task2
                assert service._sync_idle.is_set()
            finally:
                release_pass1.set()
                release_pass2.set()
                pending = [t for t in (task1, task2) if t is not None]
                await asyncio.gather(*pending, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_mid_pass_leadership_loss_stops_remaining_batches_and_skips_metrics(self, sqlite_session_factory):
        """Losing primary status after the first age batch stops remaining batches, cap trim, and metric cleanup."""
        now = datetime.now(timezone.utc)
        old_time = now - timedelta(days=10)
        recent_time = now - timedelta(minutes=5)
        with sqlite_session_factory() as db:
            db.add_all(
                [ObservabilityTrace(trace_id=f"old-{idx}", name="POST /mcp", start_time=old_time, status="ok") for idx in range(6)]
                + [ObservabilityTrace(trace_id=f"new-{idx}", name="POST /mcp", start_time=recent_time, status="ok") for idx in range(4)]
                + [ObservabilityMetric(name="m", metric_type="counter", value=1.0, timestamp=old_time) for _ in range(3)]
            )
            db.commit()

        is_primary = {"value": True}
        service = ObservabilityCleanupService(enabled=True, retention_days=7, max_traces=2, batch_size=2, batch_sleep_ms=1)

        def _demote_after_first_batch(stop_event=None):
            del stop_event
            is_primary["value"] = False

        service._sleep_between_batches = _demote_after_first_batch

        with patch("mcpgateway.services.observability_cleanup_service.fresh_db_session", sqlite_session_factory):
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", side_effect=lambda: is_primary["value"]):
                result = await service.cleanup_once(_require_primary=True)

        assert result.error is None
        assert result.deleted_traces_by_age == 2
        assert result.deleted_traces_by_cap == 0
        assert result.deleted_metrics == 0
        assert result.remaining_traces == -1

        with sqlite_session_factory() as db:
            assert db.query(ObservabilityTrace).count() == 8
            assert db.query(ObservabilityMetric).count() == 3

    def test_mid_trim_leadership_loss_skips_final_count(self, sqlite_session_factory):
        """Losing primary status during cap trim aborts immediately without running a final COUNT(*)."""
        now = datetime.now(timezone.utc)
        with sqlite_session_factory() as db:
            db.add_all(
                [ObservabilityTrace(trace_id=f"t-{idx}", name="POST /mcp", start_time=now - timedelta(minutes=20 - idx), status="ok") for idx in range(6)]
            )
            db.commit()
            engine = db.get_bind()

        is_primary = {"value": True}
        statements_after_demotion: list[str] = []

        def _record_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            if not is_primary["value"]:
                statements_after_demotion.append(statement)

        service = ObservabilityCleanupService(enabled=True, max_traces=2, batch_size=2, batch_sleep_ms=1)

        def _demote_after_first_batch(stop_event=None):
            del stop_event
            is_primary["value"] = False

        service._sleep_between_batches = _demote_after_first_batch

        event.listen(engine, "before_cursor_execute", _record_sql)
        try:
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", side_effect=lambda: is_primary["value"]):
                with sqlite_session_factory() as db:
                    deleted, remaining = service._trim_excess_traces(db, max_traces=2, require_primary=True)
        finally:
            event.remove(engine, "before_cursor_execute", _record_sql)

        assert deleted == 2
        assert remaining == -1
        assert statements_after_demotion == []

    @pytest.mark.asyncio
    async def test_start_disabled_does_not_spawn_task(self):
        """Disabled service skips creating a background task."""
        service = ObservabilityCleanupService(enabled=False)
        await service.start()
        assert service._cleanup_task is None

    @pytest.mark.asyncio
    async def test_start_and_shutdown_lifecycle(self):
        """Background task starts and cancels cleanly on shutdown."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=1)
        fake_result = ObservabilityCleanupResult(
            deleted_traces_by_age=0,
            deleted_traces_by_cap=0,
            deleted_metrics=0,
            remaining_traces=0,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.01,
        )
        with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
            with patch.object(service, "cleanup_once", new=AsyncMock(return_value=fake_result)):
                await service.start()
                assert service._cleanup_task is not None
                assert not service._cleanup_task.done()

                await service.shutdown()
                assert service._cleanup_task.done()

    @pytest.mark.asyncio
    async def test_cleanup_loop_runs_immediately_on_primary_and_updates_stats(self):
        """Background loop runs an initial pass immediately on the primary worker and then polls in 60s slices."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=1)
        fake_result = ObservabilityCleanupResult(
            deleted_traces_by_age=3,
            deleted_traces_by_cap=1,
            deleted_metrics=2,
            remaining_traces=50,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.1,
        )
        observed_timeouts: list[float] = []

        async def _fake_wait_for(coro, timeout):
            coro.close()
            observed_timeouts.append(timeout)
            service._shutdown_event.set()
            return True

        with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
            with patch.object(service, "cleanup_once", new=AsyncMock(return_value=fake_result)) as mock_cleanup:
                with patch("mcpgateway.services.observability_cleanup_service.asyncio.wait_for", side_effect=_fake_wait_for):
                    await service._cleanup_loop()

        mock_cleanup.assert_awaited_once_with(_require_primary=True)
        assert observed_timeouts == [60]
        stats = service.get_stats()
        assert stats["cleanup_runs"] == 1
        assert stats["total_traces_cleaned"] == 4
        assert stats["total_metrics_cleaned"] == 2

    @pytest.mark.asyncio
    async def test_cleanup_loop_takes_over_after_becoming_primary_and_re_electing(self):
        """Followers stay idle until elected, run immediately on takeover, pause when demoted, and run immediately on re-election."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=24)
        ok_result = ObservabilityCleanupResult(
            deleted_traces_by_age=2,
            deleted_traces_by_cap=0,
            deleted_metrics=0,
            remaining_traces=10,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.02,
        )
        # 1) Follower (polls 60s)
        # 2) Elected primary (runs immediately, then sleeps 60s poll slice)
        # 3) Demoted to follower (skips cleanup, polls 60s)
        # 4) Re-elected primary (runs immediately without waiting remaining 24h, then sleeps 60s -> shutdown)
        primary_states = iter([False, True, True, False, True, True])
        fake_clock = {"now": 1000.0}
        observed_timeouts: list[float] = []

        async def _fake_wait_for(coro, timeout):
            coro.close()
            observed_timeouts.append(timeout)
            fake_clock["now"] += timeout
            if len(observed_timeouts) < 4:
                raise asyncio.TimeoutError
            service._shutdown_event.set()
            return True

        with patch("mcpgateway.services.observability_cleanup_service.time.monotonic", side_effect=lambda: fake_clock["now"]):
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", side_effect=lambda: next(primary_states)):
                with patch.object(service, "cleanup_once", new=AsyncMock(return_value=ok_result)) as mock_cleanup:
                    with patch("mcpgateway.services.observability_cleanup_service.asyncio.wait_for", side_effect=_fake_wait_for):
                        await service._cleanup_loop()

        assert mock_cleanup.await_count == 2
        assert observed_timeouts == [60, 60, 60, 60]
        assert service.get_stats()["cleanup_runs"] == 2

    @pytest.mark.asyncio
    async def test_cleanup_loop_retries_after_60s_on_errors_empty_error_and_exceptions(self):
        """Background loop retries after 60s on result.error (even empty string) or exceptions, then waits full interval on success."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=1)
        error_result = ObservabilityCleanupResult(
            deleted_traces_by_age=0,
            deleted_traces_by_cap=0,
            deleted_metrics=0,
            remaining_traces=-1,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.05,
            error="transient db error",
        )
        empty_error_result = ObservabilityCleanupResult(
            deleted_traces_by_age=0,
            deleted_traces_by_cap=0,
            deleted_metrics=0,
            remaining_traces=-1,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.05,
            error="",
        )
        ok_result = ObservabilityCleanupResult(
            deleted_traces_by_age=1,
            deleted_traces_by_cap=0,
            deleted_metrics=0,
            remaining_traces=10,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.02,
        )
        fake_clock = {"now": 1000.0}
        run_timestamps: list[float] = []

        async def _fake_wait_for(coro, timeout):
            coro.close()
            fake_clock["now"] += timeout
            if len(run_timestamps) >= 5:
                service._shutdown_event.set()
                return True
            raise asyncio.TimeoutError

        def _cleanup_side_effect(*args, **kwargs):
            run_timestamps.append(fake_clock["now"])
            item = [error_result, empty_error_result, RuntimeError("boom"), ok_result, ok_result][len(run_timestamps) - 1]
            if isinstance(item, Exception):
                raise item
            return item

        with patch("mcpgateway.services.observability_cleanup_service.time.monotonic", side_effect=lambda: fake_clock["now"]):
            with patch("mcpgateway.services.observability_cleanup_service.is_primary_worker", return_value=True):
                with patch.object(service, "cleanup_once", new=AsyncMock(side_effect=_cleanup_side_effect)):
                    with patch("mcpgateway.services.observability_cleanup_service.asyncio.wait_for", side_effect=_fake_wait_for):
                        await service._cleanup_loop()

        # Run 1 @ 1000 (error) -> Run 2 @ 1060 (empty error) -> Run 3 @ 1120 (exception) -> Run 4 @ 1180 (ok) -> Run 5 @ 4780 (+3600s)
        assert run_timestamps == [1000.0, 1060.0, 1120.0, 1180.0, 4780.0]
        assert service.get_stats()["cleanup_runs"] == 4
        assert service.get_stats()["total_traces_cleaned"] == 2

    def test_get_observability_cleanup_service_singleton(self):
        """Singleton factory returns the same instance on repeated calls."""
        with patch("mcpgateway.services.observability_cleanup_service._observability_cleanup_service", None):
            first = get_observability_cleanup_service()
            second = get_observability_cleanup_service()
            assert first is second
            assert isinstance(first, ObservabilityCleanupService)
