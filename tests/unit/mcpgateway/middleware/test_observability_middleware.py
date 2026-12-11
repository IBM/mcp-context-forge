# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/middleware/test_observability_middleware.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for observability middleware.
"""

import pytest
from unittest.mock import MagicMock, patch
from starlette.requests import Request
from starlette.responses import Response
from mcpgateway.middleware.observability_middleware import ObservabilityMiddleware
from mcpgateway.services.observability_service import ObservabilityService


@pytest.fixture
def mock_request():
    request = MagicMock(spec=Request)
    request.method = "GET"
    request.url.path = "/rpc"
    request.url.query = "param=value"
    request.url.__str__.return_value = "http://testserver/rpc?param=value"
    request.client = MagicMock()
    request.client.host = "127.0.0.1"
    request.headers = {"user-agent": "pytest", "traceparent": "00-abc123-def456-01"}
    request.state = MagicMock()
    return request


@pytest.fixture
def mock_call_next():
    async def _call_next(request):
        return Response("OK", status_code=200)

    return _call_next


@pytest.mark.asyncio
async def test_dispatch_disabled(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=False)
    response = await middleware.dispatch(mock_request, mock_call_next)
    assert response.status_code == 200
    # Since mock_request.state is a MagicMock, trace_id may exist implicitly
    # Ensure middleware did not modify it explicitly
    # Ensure middleware did not set trace_id explicitly
    assert "trace_id" not in mock_request.state.__dict__


@pytest.mark.asyncio
async def test_dispatch_health_check_skipped(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=True)
    mock_request.url.path = "/health"
    response = await middleware.dispatch(mock_request, mock_call_next)
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_dispatch_reads_user_email_from_user_object(mock_request, mock_call_next):
    """start_trace() receives the email from request.state.user.email (#6473)."""
    from types import SimpleNamespace

    middleware = ObservabilityMiddleware(app=None, enabled=True)
    mock_request.state = SimpleNamespace(user=SimpleNamespace(email="user@example.com"))
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123") as mock_start_trace,
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.attach_trace_to_session"),
        patch("mcpgateway.middleware.observability_middleware.parse_traceparent", return_value=None),
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        await middleware.dispatch(mock_request, mock_call_next)
    assert mock_start_trace.call_args.kwargs["user_email"] == "user@example.com"


@pytest.mark.asyncio
async def test_dispatch_falls_back_to_request_state_user_email(mock_request, mock_call_next):
    """The JWT and API-token paths only set request.state.user_email (#6473)."""
    from types import SimpleNamespace

    middleware = ObservabilityMiddleware(app=None, enabled=True)
    mock_request.state = SimpleNamespace(user_email="token-user@example.com")
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123") as mock_start_trace,
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.attach_trace_to_session"),
        patch("mcpgateway.middleware.observability_middleware.parse_traceparent", return_value=None),
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        await middleware.dispatch(mock_request, mock_call_next)
    assert mock_start_trace.call_args.kwargs["user_email"] == "token-user@example.com"


@pytest.mark.asyncio
async def test_dispatch_trace_setup_success(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=True)
    mock_session = MagicMock()
    mock_session.is_active = True
    mock_session.in_transaction.return_value = False
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123") as mock_start_trace,
        patch.object(middleware.service, "start_span", return_value="span123") as mock_start_span,
        patch.object(middleware.service, "end_span") as mock_end_span,
        patch.object(middleware.service, "end_trace") as mock_end_trace,
        patch("mcpgateway.middleware.observability_middleware.attach_trace_to_session") as mock_attach,
        patch("mcpgateway.middleware.observability_middleware.parse_traceparent", return_value=("traceX", "spanY", "flags")),
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        mock_start_trace.assert_called_once()
        mock_start_span.assert_called_once()
        mock_end_span.assert_called_once()
        mock_end_trace.assert_called_once()
        mock_attach.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_sets_span_id_on_request_state(mock_request, mock_call_next):
    """request.state.span_id must be bridged (alongside trace_id) so downstream
    hook call sites (Task B1) can build plugin trace context from request.state.
    """
    middleware = ObservabilityMiddleware(app=None, enabled=True)
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123") as mock_start_span,
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.attach_trace_to_session"),
        patch("mcpgateway.middleware.observability_middleware.parse_traceparent", return_value=("traceX", "spanY", "flags")),
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        mock_start_span.assert_called_once()
        assert mock_request.state.trace_id == "trace123"
        assert mock_request.state.span_id == "span123"


@pytest.mark.asyncio
async def test_dispatch_records_canonical_user_id_on_trace(mock_request, mock_call_next):
    """The trace identity field holds the canonical user_id, not the e-mail."""
    import types

    mock_request.state = types.SimpleNamespace(user=types.SimpleNamespace(user_id="u-123", email="diverged@example.com"))
    middleware = ObservabilityMiddleware(app=None, enabled=True)
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123") as mock_start_trace,
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.attach_trace_to_session"),
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        response = await middleware.dispatch(mock_request, mock_call_next)
    assert response.status_code == 200
    assert mock_start_trace.call_args.kwargs["user_email"] == "u-123"


@pytest.mark.asyncio
async def test_dispatch_trace_setup_failure(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=True)
    with patch.object(middleware.service, "start_trace", side_effect=Exception("trace fail")), patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_dispatch_trace_setup_failure_after_trace_id_set_resets_both_tokens(mock_request, mock_call_next):
    """If trace setup fails AFTER trace_id/plugins_trace_id ContextVars are already set
    (here: start_span raises, before span_id_token is set), both of those tokens must be
    reset in the except block -- not just skipped because they're None -- so stale trace
    context never bleeds into a later request reusing the same task/context.
    """
    middleware = ObservabilityMiddleware(app=None, enabled=True)
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", side_effect=Exception("span setup fail")),
        patch("mcpgateway.middleware.observability_middleware.attach_trace_to_session"),
        patch("mcpgateway.middleware.observability_middleware.parse_traceparent", return_value=("traceX", "spanY", "flags")),
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
        patch("mcpgateway.middleware.observability_middleware.current_trace_id") as mock_trace_id_var,
        patch("mcpgateway.middleware.observability_middleware.plugins_trace_id") as mock_plugins_trace_id_var,
    ):
        mock_trace_id_var.set.return_value = "trace-token"
        mock_plugins_trace_id_var.set.return_value = "plugins-token"
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        mock_trace_id_var.reset.assert_called_once_with("trace-token")
        mock_plugins_trace_id_var.reset.assert_called_once_with("plugins-token")


@pytest.mark.asyncio
async def test_dispatch_exception_during_request(mock_request):
    async def failing_call_next(request):
        raise RuntimeError("Request failed")

    middleware = ObservabilityMiddleware(app=None, enabled=True)
    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span") as mock_end_span,
        patch.object(middleware.service, "add_event") as mock_add_event,
        patch.object(middleware.service, "end_trace") as mock_end_trace,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        with pytest.raises(RuntimeError):
            await middleware.dispatch(mock_request, failing_call_next)
        mock_end_span.assert_called()
        mock_add_event.assert_called()
        mock_end_trace.assert_called()


@pytest.mark.asyncio
async def test_dispatch_trace_setup_cleanup_close_failure_logs_debug(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=True)

    with patch.object(middleware.service, "start_trace", side_effect=Exception("trace fail")), patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_dispatch_end_span_failure_logs_warning(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=True)

    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span", side_effect=Exception("end span fail")),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.logger.warning") as mock_warning,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        mock_warning.assert_called()


@pytest.mark.asyncio
async def test_dispatch_session_close_failure_logs_debug(mock_request, mock_call_next):
    """Test that session close failures in finally block are logged at debug level."""
    middleware = ObservabilityMiddleware(app=None, enabled=True)

    mock_session = MagicMock()
    mock_session.close.side_effect = Exception("close failed")

    with (
        patch("mcpgateway.db.SessionLocal", return_value=mock_session),
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.logger.debug") as mock_debug,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        # Verify debug log was called for close failure
        debug_calls = [str(call) for call in mock_debug.call_args_list]
        assert any("Failed to close observability session" in str(call) for call in debug_calls)


@pytest.mark.asyncio
async def test_dispatch_end_trace_failure_logs_warning(mock_request, mock_call_next):
    middleware = ObservabilityMiddleware(app=None, enabled=True)

    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "end_trace", side_effect=Exception("end trace fail")),
        patch("mcpgateway.middleware.observability_middleware.logger.warning") as mock_warning,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        mock_warning.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_trace_setup_failure_with_session_close_failure(mock_request, mock_call_next):
    """Test that trace setup failure with session close failure is handled gracefully.

    This test covers lines 213-214 in observability_middleware.py where the session
    close operation in the exception handler also fails.
    """
    middleware = ObservabilityMiddleware(app=None, enabled=True)

    mock_session = MagicMock()
    # Make session close fail
    mock_session.close.side_effect = Exception("close failed")

    with (
        patch("mcpgateway.db.SessionLocal", return_value=mock_session),
        patch.object(middleware.service, "start_trace", side_effect=Exception("trace setup failed")),
        patch("mcpgateway.middleware.observability_middleware.logger.warning") as mock_warning,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        # Should continue without tracing despite both failures
        response = await middleware.dispatch(mock_request, mock_call_next)
        assert response.status_code == 200
        # Verify warning was logged for trace setup failure
        mock_warning.assert_called_once()
        assert "Failed to setup observability trace" in str(mock_warning.call_args)
        # Session cleanup must preserve the application response.
        mock_session.close.assert_called_once()
        mock_warning.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["response", "exception"])
async def test_dispatch_rollback_failure_preserves_application_result(mock_request: Request, fail: bool) -> None:
    """Preserve application results when span recording and rollback both fail."""
    service = MagicMock(spec=ObservabilityService)
    service.start_trace.return_value = "trace123"
    service.start_span.return_value = "span123"
    service.end_span.side_effect = RuntimeError("span unavailable")
    session = MagicMock()
    session.rollback.side_effect = RuntimeError("rollback unavailable")
    middleware = ObservabilityMiddleware(None, enabled=True, service=service)

    async def handler(_request: Request) -> Response:
        """Return the application result independently of observability."""
        if fail:
            raise ValueError("handler failure")
        return Response("OK")

    with patch("mcpgateway.db.SessionLocal", return_value=session), patch("mcpgateway.middleware.observability_middleware.logger.warning") as warning:
        if fail:
            with pytest.raises(ValueError, match="handler failure"):
                await middleware.dispatch(mock_request, handler)
        else:
            assert (await middleware.dispatch(mock_request, handler)).status_code == 200
    session.rollback.assert_called_once()
    session.close.assert_called_once()
    service.end_trace.assert_called_once()
    assert any("Failed to roll back observability session" in str(call) for call in warning.call_args_list)


@pytest.mark.asyncio
async def test_dispatch_exception_logging_failure_logs_warning(mock_request):
    async def failing_call_next(request):
        raise RuntimeError("Request failed")

    middleware = ObservabilityMiddleware(app=None, enabled=True)

    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "add_event", side_effect=Exception("add event fail")),
        patch.object(middleware.service, "end_trace"),
        patch("mcpgateway.middleware.observability_middleware.logger.warning") as mock_warning,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        with pytest.raises(RuntimeError):
            await middleware.dispatch(mock_request, failing_call_next)
        mock_warning.assert_called()


@pytest.mark.asyncio
async def test_dispatch_end_trace_error_failure_logs_warning(mock_request):
    async def failing_call_next(request):
        raise RuntimeError("Request failed")

    middleware = ObservabilityMiddleware(app=None, enabled=True)

    with (
        patch.object(middleware.service, "start_trace", return_value="trace123"),
        patch.object(middleware.service, "start_span", return_value="span123"),
        patch.object(middleware.service, "end_span"),
        patch.object(middleware.service, "add_event"),
        patch.object(middleware.service, "end_trace", side_effect=Exception("end trace fail")),
        patch("mcpgateway.middleware.observability_middleware.logger.warning") as mock_warning,
        patch("mcpgateway.middleware.observability_middleware.should_skip_observability", return_value=False),
    ):
        with pytest.raises(RuntimeError):
            await middleware.dispatch(mock_request, failing_call_next)
        mock_warning.assert_called()


# ============================================================================
# Session Reuse Tests
# ============================================================================


@pytest.fixture
def mock_observability_service():
    """Create a mock observability service."""
    service = MagicMock(spec=ObservabilityService)
    service.start_trace.return_value = "test-trace-id"
    service.start_span.return_value = "test-span-id"
    return service


@pytest.mark.asyncio
async def test_get_db_reuses_middleware_session():
    """Test that get_db() reuses the session from ObservabilityMiddleware."""
    from mcpgateway.main import get_db

    # Create a mock request with a session in state
    mock_request = MagicMock(spec=Request)
    mock_session = MagicMock()
    mock_session.is_active = True  # Required for commit check
    mock_request.state.db = mock_session

    # Call get_db with the request
    db_generator = get_db(request=mock_request)
    db = next(db_generator)

    # Verify it returns the same session
    assert db is mock_session, "get_db should return the middleware's session"

    # Complete the generator (simulating successful request)
    try:
        next(db_generator)
    except StopIteration:
        pass


@pytest.mark.asyncio
async def test_get_db_creates_own_session_when_no_middleware_session():
    """Test that get_db() creates its own session when middleware hasn't created one."""
    from mcpgateway.main import get_db

    # Create a mock request without a session in state
    mock_request = MagicMock(spec=Request)
    mock_request.state = MagicMock(spec=[])  # No 'db' attribute

    # Mock SessionLocal
    mock_session = MagicMock()
    mock_session.is_active = True

    with patch("mcpgateway.main.SessionLocal", return_value=mock_session):
        # Call get_db with the request
        db_generator = get_db(request=mock_request)
        db = next(db_generator)

        # Verify it creates a new session
        assert db is mock_session

        # Complete the generator (simulating successful request)
        try:
            next(db_generator)
        except StopIteration:
            pass
