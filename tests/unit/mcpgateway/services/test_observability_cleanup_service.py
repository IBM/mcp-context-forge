# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_observability_cleanup_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for ObservabilityCleanupService.
"""

# Standard
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
    async def test_cleanup_once_deletes_old_traces_cascades_and_prunes_metrics(self, sqlite_session_factory, monkeypatch):
        """Age-based cleanup deletes expired traces, cascades spans/events, and deletes old metrics."""
        now = datetime.now(timezone.utc)
        old_time = now - timedelta(days=10)
        recent_time = now - timedelta(hours=2)

        async def _fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr("mcpgateway.services.observability_cleanup_service.asyncio.to_thread", _fake_to_thread)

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
                    ObservabilityMetric(name="http.duration", metric_type="histogram", value=12.0, timestamp=old_time, trace_id="trace-old"),
                    ObservabilityMetric(name="standalone.metric", metric_type="counter", value=1.0, timestamp=old_time, trace_id=None),
                    ObservabilityMetric(name="http.duration", metric_type="histogram", value=8.0, timestamp=recent_time, trace_id="trace-new"),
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
            assert len(db.query(ObservabilityMetric).all()) == 1

    @pytest.mark.asyncio
    async def test_cleanup_once_enforces_max_traces_evicting_oldest_first(self, sqlite_session_factory, monkeypatch):
        """Cap enforcement deletes the oldest traces in batches until row count <= max_traces."""
        now = datetime.now(timezone.utc)

        async def _fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr("mcpgateway.services.observability_cleanup_service.asyncio.to_thread", _fake_to_thread)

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
            with patch("mcpgateway.services.observability_cleanup_service.time.sleep") as mock_sleep:
                result = await service.cleanup_once()

        assert result.error is None
        assert result.deleted_traces_by_age == 0
        assert result.deleted_traces_by_cap == 3
        assert result.remaining_traces == 2
        mock_sleep.assert_called_once_with(0.01)

        with sqlite_session_factory() as db:
            remaining_ids = [t.trace_id for t in db.query(ObservabilityTrace).order_by(ObservabilityTrace.start_time.asc()).all()]
            assert remaining_ids == ["trace-3", "trace-4"]

    def test_delete_traces_before_sleeps_only_after_full_batches(self):
        """Sleep occurs after full batches and not after final partial batches."""
        service = ObservabilityCleanupService(batch_size=2, batch_sleep_ms=50)
        cutoff = datetime.now(timezone.utc)

        mock_db = MagicMock()
        mock_select_1 = MagicMock()
        mock_select_1.fetchall.return_value = [("t1",), ("t2",)]
        mock_delete_1 = MagicMock(rowcount=2)
        mock_select_2 = MagicMock()
        mock_select_2.fetchall.return_value = [("t3",)]
        mock_delete_2 = MagicMock(rowcount=1)
        mock_db.execute.side_effect = [mock_select_1, mock_delete_1, mock_select_2, mock_delete_2]

        with patch("mcpgateway.services.observability_cleanup_service.time.sleep") as mock_sleep:
            deleted = service._delete_traces_before(mock_db, cutoff)

        assert deleted == 3
        mock_sleep.assert_called_once_with(0.05)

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
        await service.start()
        assert service._cleanup_task is not None
        assert not service._cleanup_task.done()

        await service.shutdown()
        assert service._cleanup_task.done()

    @pytest.mark.asyncio
    async def test_cleanup_loop_runs_cleanup_and_updates_stats(self):
        """Background loop increments run and deleted counters when interval elapses."""
        service = ObservabilityCleanupService(enabled=True, cleanup_interval_hours=1)
        fake_result = ObservabilityCleanupResult(
            deleted_traces_by_age=3,
            deleted_traces_by_cap=1,
            deleted_metrics=2,
            remaining_traces=50,
            cutoff_date=datetime.now(timezone.utc),
            duration_seconds=0.1,
        )

        async def _fake_wait_for(coro, timeout):
            coro.close()
            if service._cleanup_runs == 0:
                raise asyncio.TimeoutError
            service._shutdown_event.set()
            return True

        with patch.object(service, "cleanup_once", new=AsyncMock(return_value=fake_result)):
            with patch("mcpgateway.services.observability_cleanup_service.asyncio.wait_for", side_effect=_fake_wait_for):
                await service._cleanup_loop()

        stats = service.get_stats()
        assert stats["cleanup_runs"] == 1
        assert stats["total_traces_cleaned"] == 4
        assert stats["total_metrics_cleaned"] == 2

    @pytest.mark.asyncio
    async def test_cleanup_loop_handles_error_result_and_exceptions(self):
        """Background loop logs error results and recovers after unexpected exceptions."""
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
        attempts = 0

        async def _fake_wait_for(coro, timeout):
            nonlocal attempts
            coro.close()
            attempts += 1
            if attempts <= 2:
                raise asyncio.TimeoutError
            service._shutdown_event.set()
            return True

        with patch.object(service, "cleanup_once", new=AsyncMock(side_effect=[error_result, RuntimeError("boom")])):
            with patch("mcpgateway.services.observability_cleanup_service.asyncio.wait_for", side_effect=_fake_wait_for):
                with patch("mcpgateway.services.observability_cleanup_service.asyncio.sleep", new=AsyncMock()) as mock_sleep:
                    await service._cleanup_loop()

        assert service.get_stats()["cleanup_runs"] == 1
        mock_sleep.assert_awaited_once_with(60)

    def test_get_observability_cleanup_service_singleton(self):
        """Singleton factory returns the same instance on repeated calls."""
        with patch("mcpgateway.services.observability_cleanup_service._observability_cleanup_service", None):
            first = get_observability_cleanup_service()
            second = get_observability_cleanup_service()
            assert first is second
            assert isinstance(first, ObservabilityCleanupService)
