# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/middleware/observability_middleware.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Observability Middleware for automatic request/response tracing.

This middleware automatically captures HTTP requests and responses as observability traces,
providing comprehensive visibility into all gateway operations.

Session Management (Issue #3883):
    This middleware reuses one observability session, separate from request.state.db.
    Parent records commit before request processing so independent child writers can see them.
    Span and trace completion commit independently. Each commit releases its database connection.

    This separation ensures observability data persists even when main request transactions
    fail, providing visibility into partial failures. SQL query instrumentation is handled
    separately via attach_trace_to_session() (see instrumentation/sqlalchemy.py).

Examples:
    >>> from mcpgateway.middleware.observability_middleware import ObservabilityMiddleware  # doctest: +SKIP
    >>> app.add_middleware(ObservabilityMiddleware)  # doctest: +SKIP
"""

# Standard
import logging
import time
import traceback
from typing import Callable, Optional

# Third-Party
from cpex.framework.observability import current_trace_id as plugins_trace_id
from sqlalchemy.orm import Session
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# First-Party
from mcpgateway.auth_context import get_user_id
from mcpgateway.config import settings
from mcpgateway.instrumentation.sqlalchemy import attach_trace_to_session
from mcpgateway.middleware.path_filter import should_skip_observability
from mcpgateway.services.observability_service import current_span_id, current_trace_id, ObservabilityService, parse_traceparent
from mcpgateway.utils.log_sanitizer import sanitize_for_log
from mcpgateway.utils.trace_redaction import sanitize_trace_text

logger = logging.getLogger(__name__)


def _rollback_observability_session(session: Session) -> None:
    """Recover a shared session without interrupting the application request.

    Args:
        session: Observability session with a failed operation.
    """
    try:
        session.rollback()
    except Exception as error:
        logger.warning("Failed to roll back observability session: %s", error)


def sanitize_header_for_storage(value: Optional[str], max_length: int = 500) -> str:
    """Sanitize header value for safe database storage.

    Removes control characters and truncates to prevent:
    - Log injection attacks (newlines, ANSI codes)
    - DoS via large headers (10MB user-agent)
    - Storage exhaustion

    Args:
        value: Header value to sanitize
        max_length: Maximum length to truncate to (default: 500)

    Returns:
        Sanitized header value, truncated to max_length

    Examples:
        >>> sanitize_header_for_storage("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
        >>> sanitize_header_for_storage("Evil\\x00\\nInjection")
        'EvilInjection'
        >>> len(sanitize_header_for_storage("A" * 1000, max_length=100))
        100
        >>> sanitize_header_for_storage(None)
        'unknown'
    """
    if not value:
        return "unknown"
    # Remove control characters except space and tab
    clean = "".join(c for c in value if c.isprintable() or c in " \t")
    # Truncate to max length
    if len(clean) > max_length:
        return clean[:max_length]
    return clean


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """Middleware for automatic HTTP request/response tracing.

    Captures every HTTP request as a trace with timing, status codes,
    and user context. Automatically creates spans for the request lifecycle.

    This middleware is disabled by default and can be enabled via the
    MCPGATEWAY_OBSERVABILITY_ENABLED environment variable.
    """

    def __init__(self, app, enabled: Optional[bool] = None, service: Optional[ObservabilityService] = None):
        """Initialize the observability middleware.

        Args:
            app: ASGI application
            enabled: Whether observability is enabled (defaults to settings)
            service: Optional ObservabilityService instance
        """
        super().__init__(app)
        self.enabled = enabled if enabled is not None else getattr(settings, "observability_enabled", False)
        self.service = service or ObservabilityService()
        logger.info(f"Observability middleware initialized (enabled={self.enabled})")

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process request and create observability trace.

        Observability uses independent database sessions (issue #3883) that commit
        immediately on a best-effort basis, separate from the main request transaction.

        Args:
            request: Incoming HTTP request
            call_next: Next middleware/handler in chain

        Returns:
            HTTP response

        Raises:
            Exception: Re-raises any exception from request processing after logging
        """
        # Skip if observability is disabled
        if not self.enabled:
            return await call_next(request)

        # Skip health checks and static files to reduce noise
        if should_skip_observability(request.url.path):
            return await call_next(request)

        # Extract request context
        http_method = request.method
        http_url = sanitize_header_for_storage(sanitize_trace_text(str(request.url)), max_length=2000)
        user_email = None
        ip_address = request.client.host if request.client else None
        user_agent = sanitize_header_for_storage(request.headers.get("user-agent"), max_length=500)

        # Identity set by auth middleware. Prefer the full user object; the
        # JWT and API-token paths only leave `request.state.user_email` behind.
        if hasattr(request.state, "user") and hasattr(request.state.user, "email"):
            user_email = get_user_id(request.state.user)
        elif hasattr(request.state, "user_email"):
            user_email = request.state.user_email

        # Extract W3C Trace Context from headers (for distributed tracing)
        external_trace_id = None
        external_parent_span_id = None
        traceparent_header = request.headers.get("traceparent")
        if traceparent_header:
            parsed = parse_traceparent(traceparent_header)
            if parsed:
                external_trace_id, external_parent_span_id, _flags = parsed
                logger.debug(f"Extracted W3C trace context: trace_id={external_trace_id}, parent_span_id={external_parent_span_id}")

        trace_id = None
        span_id = None
        start_time = time.time()
        trace_id_token = None
        plugins_trace_id_token = None
        span_id_token = None

        # First-Party
        from mcpgateway.db import SessionLocal

        obs_db = None
        try:
            obs_db = SessionLocal()
            # Independent child writers require committed parent records before request processing.
            trace_id = self.service.start_trace(
                name=f"{http_method} {request.url.path}",
                trace_id=external_trace_id,  # Use external trace ID if provided
                parent_span_id=external_parent_span_id,  # Track parent span from upstream
                http_method=http_method,
                http_url=http_url,
                user_email=user_email,
                user_agent=user_agent,
                ip_address=ip_address,
                attributes={
                    "http.route": request.url.path,
                    "http.query": sanitize_trace_text(str(request.url.query)) if request.url.query else None,
                },
                resource_attributes={
                    "service.name": "mcp-gateway",
                    "service.version": getattr(settings, "version", "unknown"),
                },
                commit=True,
                obs_db=obs_db,
            )

            # Store trace_id in request state for use in route handlers
            request.state.trace_id = trace_id

            # Set trace_id in context variable for access throughout async call stack.
            # Tokens are reset in the finally block below so stale trace/span context
            # never bleeds into later requests that reuse the same task/context.
            trace_id_token = current_trace_id.set(trace_id)
            # Bridge: also set the framework's ContextVar so the plugin executor sees it
            plugins_trace_id_token = plugins_trace_id.set(trace_id)

            # If another middleware created request session, attach trace for SQL instrumentation
            # SQL instrumentation creates its own observability sessions (instrumentation/sqlalchemy.py:58)
            if hasattr(request.state, "db") and request.state.db is not None:
                attach_trace_to_session(request.state.db, trace_id)

            # Start request span (reuses the observability session)
            span_id = self.service.start_span(
                trace_id=trace_id,
                name="http.request",
                kind="server",
                attributes={"http.method": http_method, "http.url": http_url},
                commit=True,
                obs_db=obs_db,
            )

            # Store span_id in request state for use in route handlers / plugin hook call sites
            request.state.span_id = span_id

            # Set span_id in context variable for access throughout async call stack
            # (mirrors current_trace_id.set() above) — deep service-layer call sites
            # (e.g. tool_service.py, prompt_service.py invoke_hook() sites) don't have
            # access to the Request object and read this instead.
            span_id_token = current_span_id.set(span_id)

        except Exception as e:
            # If trace setup failed, log and continue without tracing
            logger.warning(f"Failed to setup observability trace: {e}")
            # Reset whichever ContextVars were set before the failure, then continue without tracing
            if span_id_token is not None:
                current_span_id.reset(span_id_token)
            if plugins_trace_id_token is not None:
                plugins_trace_id.reset(plugins_trace_id_token)
            if trace_id_token is not None:
                current_trace_id.reset(trace_id_token)
            if obs_db is not None:
                try:
                    obs_db.close()
                except Exception as close_error:
                    logger.debug("Failed to close observability session: %s", close_error)
            return await call_next(request)

        # Process request (trace is set up at this point)
        try:
            try:
                response = await call_next(request)
                status_code = response.status_code

                # End span successfully (reuses the observability session)
                if span_id:
                    try:
                        self.service.end_span(
                            span_id,
                            status="ok" if status_code < 400 else "error",
                            attributes={
                                "http.status_code": status_code,
                                "http.response_size": response.headers.get("content-length"),
                            },
                            commit=True,
                            obs_db=obs_db,
                        )
                    except Exception as end_span_error:
                        _rollback_observability_session(obs_db)
                        logger.warning(f"Failed to end span {span_id}: {end_span_error}")

                # End trace (reuses the observability session)
                if trace_id:
                    duration_ms = (time.time() - start_time) * 1000
                    try:
                        self.service.end_trace(
                            trace_id,
                            status="ok" if status_code < 400 else "error",
                            http_status_code=status_code,
                            attributes={"response_time_ms": duration_ms},
                            commit=True,
                            obs_db=obs_db,
                        )
                    except Exception as end_trace_error:
                        logger.warning(f"Failed to end trace {trace_id}: {end_trace_error}")

                return response

            except Exception as e:
                # Log exception in span
                if span_id:
                    try:
                        sanitized_error = sanitize_for_log(sanitize_trace_text(str(e)))
                        self.service.end_span(
                            span_id,
                            status="error",
                            status_message=sanitized_error,
                            attributes={
                                "exception.type": type(e).__name__,
                                "exception.message": sanitized_error,
                            },
                            commit=True,
                            obs_db=obs_db,
                        )

                        # Add exception event (reuses the observability session)
                        self.service.add_event(
                            span_id,
                            name="exception",
                            severity="error",
                            message=sanitized_error,
                            exception_type=type(e).__name__,
                            exception_message=sanitized_error,
                            exception_stacktrace=sanitize_trace_text(traceback.format_exc()),
                            obs_db=obs_db,
                        )
                    except Exception as log_error:
                        _rollback_observability_session(obs_db)
                        logger.warning(f"Failed to log exception in span: {log_error}")

                # End trace with error (reuses the observability session)
                if trace_id:
                    try:
                        sanitized_error = sanitize_for_log(sanitize_trace_text(str(e)))
                        self.service.end_trace(
                            trace_id,
                            status="error",
                            status_message=sanitized_error,
                            http_status_code=500,
                            commit=True,
                            obs_db=obs_db,
                        )
                    except Exception as trace_error:
                        logger.warning(f"Failed to end trace: {trace_error}")

                # Re-raise the original exception
                raise
        finally:
            # Always reset ContextVars so trace/span context never leaks into
            # whatever request or task reuses this context next.
            current_span_id.reset(span_id_token)
            plugins_trace_id.reset(plugins_trace_id_token)
            current_trace_id.reset(trace_id_token)
            try:
                obs_db.close()
            except Exception as close_error:
                logger.debug(f"Failed to close observability session: {close_error}")
