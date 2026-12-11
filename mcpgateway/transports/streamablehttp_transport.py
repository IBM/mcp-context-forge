# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/transports/streamablehttp_transport.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Streamable HTTP Transport Implementation.
This module implements Streamable Http transport for MCP

Key components include:
- SessionManagerWrapper: Manages the lifecycle of streamable HTTP sessions
- Configuration options for:
        1. stateful/stateless operation
        2. JSON response mode or SSE streams
- InMemoryEventStore: A simple in-memory event storage system for maintaining session state

Examples:
    >>> # Test module imports
    >>> from mcpgateway.transports.streamablehttp_transport import (
    ...     EventEntry, StreamBuffer, InMemoryEventStore, SessionManagerWrapper
    ... )
    >>>
    >>> # Verify classes are available
    >>> EventEntry.__name__
    'EventEntry'
    >>> StreamBuffer.__name__
    'StreamBuffer'
    >>> InMemoryEventStore.__name__
    'InMemoryEventStore'
    >>> SessionManagerWrapper.__name__
    'SessionManagerWrapper'
"""

# Standard
import asyncio
import base64
from collections import Counter
from contextlib import asynccontextmanager, AsyncExitStack, ExitStack
import contextvars
from dataclasses import dataclass
from enum import Enum
import re
import time
from typing import Any, assert_never, AsyncGenerator, Callable, ContextManager, Dict, Iterable, List, Optional, Pattern, Tuple, Union
from uuid import uuid4

# Third-Party
import anyio
from cpex.framework import GlobalContext, PluginContextTable, PluginViolationError
from fastapi import HTTPException
from fastapi.security.utils import get_authorization_scheme_param
import jwt
from mcp.server.lowlevel import Server
from mcp.server.streamable_http import EventCallback, EventId, EventMessage, EventStore, StreamId
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.subscriptions import ListenHandler
from mcp.shared.exceptions import MCPError
from mcp.shared.jsonrpc_dispatcher import progress_token_from_params
from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY
import mcp_types as types
from mcp_types import JSONRPCMessage
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
import orjson
from sqlalchemy import select, union, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.datastructures import Headers
from starlette.status import HTTP_200_OK, HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN, HTTP_404_NOT_FOUND, HTTP_500_INTERNAL_SERVER_ERROR
from starlette.types import Receive, Scope, Send

# First-Party
from mcpgateway import __version__
from mcpgateway.cache.catalog_change_bus import get_listen_handler
from mcpgateway.cache.global_config_cache import global_config_cache
from mcpgateway.common.models import DEFAULT_SERVER_INSTRUCTIONS, LogLevel
from mcpgateway.common.validators import validate_meta_data as _validate_meta_data
from mcpgateway.config import settings
from mcpgateway.db import Gateway as DbGateway
from mcpgateway.db import Prompt as DbPrompt
from mcpgateway.db import Resource as DbResource
from mcpgateway.db import Server as DbServer
from mcpgateway.db import server_prompt_association, server_resource_association, server_tool_association, SessionLocal
from mcpgateway.db import Tool as DbTool
from mcpgateway.middleware.rbac import _ACCESS_DENIED_MSG
from mcpgateway.observability import create_span, inject_trace_context_headers, set_span_attribute
from mcpgateway.services.completion_service import completion_error_code, CompletionError, CompletionService
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.mcp_apps import (
    apply_resource_meta,
    apply_tool_meta,
    build_mcp_apps_capabilities,
    filter_model_visible_tools,
    serialize_resource_content_for_mcp,
)
from mcpgateway.services.mcp_catalog_service import collect_proxy_catalog, list_catalog_page, log_proxy_catalog_failure
from mcpgateway.services.metrics import (
    mcp_auth_cache_events_counter,
    oauth_verify_events_counter,
    transport_get_active_listeners_gauge,
    transport_get_events_delivered_counter,
    transport_get_rejected_counter,
)
from mcpgateway.services.oauth_manager import OAuthEnforcementUnavailableError, OAuthRequiredError
from mcpgateway.services.permission_service import PermissionService
from mcpgateway.services.prompt_service import PromptInputRequired, PromptNotFoundError, PromptService, PromptUpstreamError, PromptValidationError
from mcpgateway.services.resource_service import (
    _read_resource_with_meta,
    ResourceInputRequired,
    ResourceNotFoundError,
    ResourceService,
    ResourceUpstreamError,
    set_upstream_cache_directive,
    upstream_read_cache_var,
)
from mcpgateway.services.resource_subscription_relay import get_resource_subscription_relay, scoped_listen_bus
from mcpgateway.services.sso_service import resolve_trusted_provider_by_issuer, SSOService
from mcpgateway.services.tool_service import ToolInputRequired, ToolInvocationError, ToolNotFoundError, ToolService
from mcpgateway.transports.context import UserContext
from mcpgateway.transports.redis_event_store import RedisEventStore
from mcpgateway.utils.gateway_access import build_gateway_auth_headers, check_gateway_access, extract_gateway_id_from_headers, GATEWAY_ID_HEADER
from mcpgateway.utils.identity_propagation import build_identity_headers, IdentitySigningError
from mcpgateway.utils.internal_http import post_rpc_in_process
from mcpgateway.utils.log_sanitizer import sanitize_for_log
from mcpgateway.utils.mcp_cursor import catalog_session_id
from mcpgateway.utils.mcp_proxy_client import mcp_proxy_client
from mcpgateway.utils.orjson_response import ORJSONResponse
from mcpgateway.utils.passthrough_headers import compute_passthrough_headers_cached
from mcpgateway.utils.server_oauth import resolve_server_oauth_issuers, server_oauth_context_is_current, server_oauth_is_approved
from mcpgateway.utils.server_urls import build_server_mcp_url
from mcpgateway.utils.sigv4 import build_gateway_sigv4_auth, sigv4_client_factory
from mcpgateway.utils.trace_context import set_trace_context_from_teams, set_trace_session_id
from mcpgateway.utils.verify_credentials import (
    _resolve_auth_header_name,
    build_external_identity,
    get_auth_header_value,
    is_proxy_auth_trust_active,
    require_auth_header_first,
    verify_credentials_cached,
    verify_oauth_access_token,
)
from mcpgateway.validation.jsonrpc import JSONRPCError

# Initialize logging service first
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)


def _parse_mcp_scope_headers(scope: Scope) -> dict[str, str]:
    """Extract and normalise HTTP headers from an ASGI scope into a lowercase str dict.

    Args:
        scope: ASGI scope dict.

    Returns:
        Dict mapping lowercase header name to decoded value.
    """
    result: dict[str, str] = {}
    for item in scope.get("headers") or []:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        name, value = item
        if not isinstance(name, (bytes, bytearray)) or not isinstance(value, (bytes, bytearray)):
            continue
        result[name.decode("latin-1").lower()] = value.decode("latin-1")
    return result


def _check_mcp_origin(origin: Optional[str]) -> bool:
    """Return True when the Origin header is allowed for MCP Streamable HTTP ingress.

    Missing Origin (``None``) is always accepted. An empty-string Origin is treated as
    present-and-must-match. When ``mcp_allowed_origins`` is empty, all origins are
    accepted (opt-in enforcement). Otherwise the origin must be an exact member of the
    configured set or the request must be rejected with HTTP 403.

    Args:
        origin: Value of the Origin header, or None when absent.

    Returns:
        True when the request should proceed, False when it must be rejected.
    """
    if origin is None:
        return True
    if not settings.mcp_allowed_origins:
        return True
    return origin in settings.mcp_allowed_origins


# Loopback hostname literals. Port is stripped before the check.
# A DNS-rebound page cannot control the loopback address in Host; only genuine
# same-host callers (e.g. test_server_handshake in-process self-calls) send these.
_LOOPBACK_HOSTNAMES: frozenset[str] = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})


def _check_mcp_host(host: Optional[str]) -> bool:
    """Return True when the Host header is allowed for MCP Streamable HTTP ingress.

    Missing Host (``None``) is always accepted. An empty-string Host is treated as
    present-and-must-match. Loopback literals (``127.0.0.1``, ``localhost``,
    ``[::1]``) are always accepted regardless of the allowlist — in-process
    self-calls (e.g. ``test_server_handshake``) send these and a DNS-rebound page
    cannot forge a loopback hostname in ``Host``. When ``mcp_allowed_hosts`` is
    empty all other hosts are accepted (opt-in enforcement). Otherwise the host
    must be an exact member of the configured set or the request is rejected.

    Args:
        host: Value of the Host header, or None when absent.

    Returns:
        True when the request should proceed, False when it must be rejected.
    """
    if host is None:
        return True
    # Strip port suffix (host:port or [::1]:port) before loopback check.
    bare = host.rsplit(":", 1)[0] if ":" in host else host
    # De-bracket IPv6 literals: "[::1]" → "::1"
    if bare.startswith("[") and bare.endswith("]"):
        bare = bare[1:-1]
    if bare in _LOOPBACK_HOSTNAMES:
        return True
    if not settings.mcp_allowed_hosts:
        return True
    return host in settings.mcp_allowed_hosts


class MCPOriginHostGate:
    """ASGI gate that enforces MCP Origin/Host allowlists at the public /mcp mount.

    Runs before ingress dispatch so the check is not duplicated per-transport.

    When session-affinity is enabled, loopback-sourced requests carrying
    ``x-forwarded-internally: true`` are also bypassed (worker-to-worker routing).
    The bypass is gated on affinity being enabled so a DNS-rebound page on loopback
    cannot spoof the header when affinity is off (the default).
    """

    def __init__(self, app: Any) -> None:
        """Wrap an ASGI application with the Origin/Host gate.

        Args:
            app: Downstream ASGI callable.
        """
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Enforce Origin/Host allowlists before dispatching to the wrapped app.

        Args:
            scope: ASGI scope dict.
            receive: ASGI receive callable.
            send: ASGI send callable.
        """
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        hdrs = _parse_mcp_scope_headers(scope)
        _client = scope.get("client")
        _client_host = _client[0] if _client else None
        is_loopback_forward = settings.mcpgateway_session_affinity_enabled and _client_host in ("127.0.0.1", "::1") and hdrs.get("x-forwarded-internally") == "true"

        if not is_loopback_forward:
            _raw_origin: Optional[str] = hdrs.get("origin")
            _raw_host: Optional[str] = hdrs.get("host")
            if not _check_mcp_origin(_raw_origin):
                logger.warning(
                    "MCPOriginHostGate: rejecting request — invalid Origin: %s",
                    sanitize_for_log(str(_raw_origin)),
                )
                await ORJSONResponse({"detail": "Forbidden: Origin not allowed"}, status_code=HTTP_403_FORBIDDEN)(scope, receive, send)
                return
            if not _check_mcp_host(_raw_host):
                logger.warning(
                    "MCPOriginHostGate: rejecting request — invalid Host: %s",
                    sanitize_for_log(str(_raw_host)),
                )
                await ORJSONResponse({"detail": "Forbidden: Host not allowed"}, status_code=HTTP_403_FORBIDDEN)(scope, receive, send)
                return

        await self._app(scope, receive, send)


def _maybe_open_initialize_span(body: bytes, *, mcp_session_id: Optional[str], server_id: Optional[str]) -> Optional[ContextManager[Any]]:
    """Return an active span context manager for raw MCP initialize traffic.

    Args:
        body: Raw JSON-RPC request body bytes.
        mcp_session_id: Session identifier from the request headers when present.
        server_id: Effective virtual server identifier for the request, if any.

    Returns:
        Active span context manager for initialize requests, otherwise a no-op context.
    """
    try:
        payload = orjson.loads(body)
    except orjson.JSONDecodeError:
        return None

    if not isinstance(payload, dict) or str(payload.get("method") or "").strip() != "initialize":
        return None

    params = payload.get("params")
    if not isinstance(params, dict):
        params = {}

    session_id = params.get("sessionId") or params.get("session_id")
    if not session_id and mcp_session_id and mcp_session_id != "not-provided":
        session_id = mcp_session_id

    span_attributes: Dict[str, Any] = {
        "mcp.protocol_version": params.get("protocolVersion") or params.get("protocol_version"),
        "mcp.session_id": session_id,
        "server.id": server_id,
    }
    return create_span("mcp.initialize", span_attributes)


def _normalize_mcp_prompt_arguments(arguments: Any) -> Optional[List[types.PromptArgument]]:
    """Convert internal prompt-argument objects to MCP prompt arguments.

    The prompt service returns internal schema models, while the MCP transport
            must emit ``mcp_types.PromptArgument`` instances. Pydantic does not treat
    different model classes as interchangeable, so raw pass-through raises
    validation errors during prompt listing.

    Args:
        arguments: Prompt arguments from internal services. Items may already be
            ``mcp_types.PromptArgument`` instances, dicts, or other Pydantic
            models with matching attributes.

    Returns:
        Normalized MCP prompt arguments, or ``None`` when the prompt has no
        argument list.
    """
    if arguments is None:
        return None

    normalized_arguments: List[types.PromptArgument] = []
    for argument in arguments:
        if isinstance(argument, types.PromptArgument):
            normalized_arguments.append(argument)
        else:
            normalized_arguments.append(types.PromptArgument.model_validate(argument, from_attributes=True))
    return normalized_arguments


def _safe_str_attr(obj: Any, attr: str) -> Optional[str]:
    """Extract an attribute as ``str | None``, guarding against non-string values.

    Args:
        obj: The object to read the attribute from.
        attr: The attribute name to extract.

    Returns:
        The attribute value if it is a ``str``, otherwise ``None``.
    """
    value = getattr(obj, attr, None)
    return value if isinstance(value, str) else None


def _to_mcp_tool(tool: Any, *, name: Optional[str] = None) -> types.Tool:
    """Convert an internal tool record to the MCP transport model."""
    payload: Dict[str, Any] = {
        "name": name or tool.name,
        "title": _safe_str_attr(tool, "title"),
        "description": tool.description or "",
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
        "annotations": tool.annotations,
    }
    apply_tool_meta(payload, getattr(tool, "extension_metadata", None))
    return types.Tool.model_validate({key: value for key, value in payload.items() if value is not None})


def _tools_for_client(tools: Iterable[Any]) -> List[types.Tool]:
    """Serialize model-facing tools/list without exposing app-only helpers."""
    return [_to_mcp_tool(tool) for tool in filter_model_visible_tools(tools)]


def _to_mcp_resource(resource: Any) -> types.Resource:
    """Convert an internal resource record to the MCP transport model."""
    size = getattr(resource, "size", None)
    payload: Dict[str, Any] = {
        "uri": resource.uri,
        "name": resource.name,
        "title": _safe_str_attr(resource, "title"),
        "description": resource.description,
        "mimeType": resource.mime_type,
        "size": size if isinstance(size, int) else None,
    }
    apply_resource_meta(payload, getattr(resource, "extension_metadata", None))
    return types.Resource.model_validate({key: value for key, value in payload.items() if value is not None})


def _blob_payload_to_str(blob: Any) -> str:
    """Return a base64 string for an MCP blob payload."""
    if isinstance(blob, bytes):
        return base64.b64encode(blob).decode("utf-8")
    if isinstance(blob, str):
        # Already base64-encoded upstream; pass through unchanged.
        return blob
    return base64.b64encode(bytes(blob)).decode("utf-8")


def _to_mcp_resource_contents(content: Any, *, fallback_uri: str) -> List[Any]:
    """Convert service/proxy resource content into MCP v2 resource contents.

    Preserves the MCP Apps projection (mimeType + ``_meta``) via
    ``serialize_resource_content_for_mcp``.
    """
    payload = serialize_resource_content_for_mcp(content, fallback_uri=fallback_uri)
    mime_type = payload.get("mimeType")
    meta = payload.get("_meta")
    if payload.get("text") is not None:
        return [types.TextResourceContents(uri=fallback_uri, text=payload["text"], mime_type=mime_type, meta=meta)]
    if payload.get("blob") is not None:
        return [types.BlobResourceContents(uri=fallback_uri, blob=_blob_payload_to_str(payload["blob"]), mime_type=mime_type, meta=meta)]
    return [types.TextResourceContents(uri=fallback_uri, text="", mime_type=mime_type, meta=meta)]


def _to_mcp_prompt(prompt: Any) -> types.Prompt:
    """Convert an internal prompt object to the MCP transport model.

    Args:
        prompt: Internal prompt object returned by prompt_service.

    Returns:
        MCP prompt model suitable for protocol responses.
    """
    title = _safe_str_attr(prompt, "title")

    meta = getattr(prompt, "meta", None)
    if not isinstance(meta, dict):
        meta = None

    return types.Prompt(name=prompt.name, title=title, description=prompt.description, arguments=_normalize_mcp_prompt_arguments(getattr(prompt, "arguments", None)), meta=meta)


def _record_mcp_auth_cache_event(outcome: str) -> None:
    """Best-effort Prometheus counter update for MCP auth cache flow.

    Args:
        outcome: Cache-flow outcome label to emit.
    """
    try:
        mcp_auth_cache_events_counter.labels(outcome=outcome).inc()
    except Exception:
        pass  # nosec B110 - Metrics must not break auth flow


# Precompiled regex for server ID extraction from path.
# SECURITY: Uses [^/]+ (any non-slash characters) instead of a restrictive hex-only
# class to ensure ALL server-scoped paths are captured.  A narrow regex caused non-hex
# IDs (e.g. "xyz") to silently fall through to unscoped global behaviour (#3891).
_SERVER_ID_RE: Pattern[str] = re.compile(r"^/servers/(?P<server_id>[^/]+)/mcp")

# Pattern that detects a server-scoped MCP path even when _SERVER_ID_RE doesn't
# match (e.g. empty segment: /servers//mcp).  Used as a defense-in-depth guard.
_SERVER_SCOPED_PATH_RE: Pattern[str] = re.compile(r"^/servers/.*/mcp(?:/)?$")

# Sentinel returned by _validate_server_id to signal that an error response
# has already been sent and the caller should return immediately.
_REJECT = object()


# ASGI scope key for propagating gateway context from middleware to MCP handlers
_MCPGATEWAY_CONTEXT_KEY = "_mcpgateway_context"

# Initialize ToolService, PromptService, ResourceService, CompletionService and MCP Server
tool_service: ToolService = ToolService()
prompt_service: PromptService = PromptService()
resource_service: ResourceService = ResourceService()
completion_service: CompletionService = CompletionService()


class ContextForgeMCPServer(Server[Any]):
    """MCP server with ContextForge extension capability advertising."""

    def get_capabilities(
        self,
        notification_options: Any = None,
        experimental_capabilities: Optional[Dict[str, Dict[str, Any]]] = None,
        extensions: Optional[Dict[str, Dict[str, Any]]] = None,
        *,
        protocol_version: Optional[str] = None,
    ) -> types.ServerCapabilities:
        """Return SDK capabilities plus enabled ContextForge MCP extensions.

        Modern protocol versions omit the logging capability. MCP 2026-07-28
        deprecates it (SEP-2577), and ContextForge sends no request-scoped logs.
        The SDK derives it from the legacy ``logging/setLevel`` handler only.
        """
        capabilities = super().get_capabilities(notification_options, experimental_capabilities, extensions, protocol_version=protocol_version)
        if protocol_version in MODERN_PROTOCOL_VERSIONS:
            capabilities.logging = None
        user_context = user_context_var.get()
        extra_extensions = build_mcp_apps_capabilities(authorized=bool(user_context))
        if extra_extensions:
            current_extensions = getattr(capabilities, "extensions", None)
            merged_extensions = dict(current_extensions) if isinstance(current_extensions, dict) else {}
            merged_extensions.update(extra_extensions)
            capabilities.extensions = merged_extensions
        return capabilities


mcp_app: Server[Any] = ContextForgeMCPServer(settings.app_name, version=__version__)

# ============================================================================
# MCP v1 → v2 migration notes
# ============================================================================
# The v1 decorator-based handler registration (``@mcp_app.list_tools()`` et
# al.) was removed in mcp 2.x. Handlers below keep their v1 shapes and are
# bridged by the ``_adapt_*`` wrappers + ``mcp_app.add_request_handler(...)``
# block at module bottom (see "mcp v1 → v2 handler adapters").
#
# Two known gaps remain from the migration:
#   1. ``mcpgateway/services/notification_service.py``'s hold-then-respond
#      multiplexer relies on ``responder.respond()``, which no longer exists
#      in v2 (``RequestResponder`` is a typing-only stub). Responses to
#      server-initiated requests are currently dropped with a warning; the
#      mechanism needs a redesign around v2's return-based callback contract.
#   2. MCP Apps extension support (``capabilities.extensions`` advertising via
#      ``ContextForgeMCPServer`` and ``_meta`` projection via
#      ``apply_tool_meta``/``apply_resource_meta``) has been restored on the
#      v2 API; direct-proxy resource reads route through
#      ``_to_mcp_resource_contents`` for mimeType + ``_meta`` preservation.
# ============================================================================

server_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("server_id", default="default_server_id")
# First-Party
# request_headers_var + user_context_var live in `mcpgateway.transports.context`
# so service-layer code can read them without importing this module (which
# would create an import cycle via prompt/tool/resource services). Imported
# here for backwards-compat: external callers that already do
# `from mcpgateway.transports.streamablehttp_transport import request_headers_var`
# keep working.
from mcpgateway.transports.context import request_headers_var, user_context_var, user_identity_var  # noqa: E402  # pylint: disable=wrong-import-position

_oauth_checked_var: contextvars.ContextVar[bool] = contextvars.ContextVar("_oauth_checked", default=False)
_oauth_validation_request_var: contextvars.ContextVar[Optional[object]] = contextvars.ContextVar("oauth_validation_request", default=None)
_oauth_validated_context_var: contextvars.ContextVar[Optional[tuple[Any, ...]]] = contextvars.ContextVar("oauth_validated_context", default=None)
# Server scope of the request being served, as resolved by _get_request_context_or_default();
# the modern-path list/discover adapters read it to size ttlMs. None when unscoped.
_request_server_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("request_server_id", default=None)


class OAuthAuthResult(Enum):
    """Outcome of an OAuth access-token verification attempt.

    Used by :meth:`_StreamableHttpAuthHandler._try_oauth_access_token` to
    communicate whether the token was handled, rejected, or not applicable
    without relying on a tri-state ``Optional[bool]``.
    """

    SUCCESS = "success"  # Verified; user context populated.
    FAILED = "failed"  # Verification attempted and rejected; error already sent.
    NOT_APPLICABLE = "not_applicable"  # Target server does not use OAuth; caller should continue.


def _resolve_authorization_servers(oauth_config: Dict[str, Any]) -> List[str]:
    """Normalise a virtual-server ``oauth_config`` into an issuer allowlist.

    Accepts either the plural ``authorization_servers`` (list of URLs) or the
    legacy singular ``authorization_server`` (single URL string). Returns an
    empty list when neither key is present or both are empty.

    Args:
        oauth_config: The ``server.oauth_config`` dict from a virtual server.

    Returns:
        A list of allowed issuer URLs, with surrounding whitespace stripped.
    """

    return resolve_server_oauth_issuers(oauth_config)


_shared_session_registry: Optional[Any] = None

# ------------------------------ Event store ------------------------------


@dataclass
class EventEntry:
    """
    Represents an event entry in the event store.

    Examples:
        >>> # Create an event entry
        >>> from mcp_types import JSONRPCMessage, jsonrpc_message_adapter
        >>> message = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "test", "id": 1})
        >>> entry = EventEntry(event_id="test-123", stream_id="stream-456", message=message, seq_num=0)
        >>> entry.event_id
        'test-123'
        >>> entry.stream_id
        'stream-456'
        >>> entry.seq_num
        0
        >>> # Access message attributes through model_dump() for Pydantic v2
        >>> message_dict = message.model_dump()
        >>> message_dict['jsonrpc']
        '2.0'
        >>> message_dict['method']
        'test'
        >>> message_dict['id']
        1
    """

    event_id: EventId
    stream_id: StreamId
    message: JSONRPCMessage
    seq_num: int


@dataclass
class StreamBuffer:
    """
    Ring buffer for per-stream event storage with O(1) position lookup.

    Tracks sequence numbers to enable efficient replay without scanning.
    Events are stored at position (seq_num % capacity) in the entries list.

    Examples:
        >>> # Create a stream buffer with capacity 3
        >>> buffer = StreamBuffer(entries=[None, None, None])
        >>> buffer.start_seq
        0
        >>> buffer.next_seq
        0
        >>> buffer.count
        0
        >>> len(buffer)
        0

        >>> # Simulate adding an entry
        >>> buffer.next_seq = 1
        >>> buffer.count = 1
        >>> len(buffer)
        1
    """

    entries: list[EventEntry | None]
    start_seq: int = 0  # oldest seq still buffered
    next_seq: int = 0  # seq assigned to next insert
    count: int = 0

    def __len__(self) -> int:
        """Return the number of events currently in the buffer.

        Returns:
            int: The count of events in the buffer.
        """
        return self.count


class InMemoryEventStore(EventStore):
    """
    Simple in-memory implementation of the EventStore interface for resumability.
    This is primarily intended for examples and testing, not for production use
    where a persistent storage solution would be more appropriate.

    This implementation keeps only the last N events per stream for memory efficiency.
    Uses a ring buffer with per-stream sequence numbers for O(1) event lookup and O(k) replay.

    Examples:
        >>> # Create event store with default max events
        >>> store = InMemoryEventStore()
        >>> store.max_events_per_stream
        100
        >>> len(store.streams)
        0
        >>> len(store.event_index)
        0

        >>> # Create event store with custom max events
        >>> store = InMemoryEventStore(max_events_per_stream=50)
        >>> store.max_events_per_stream
        50

        >>> # Test event store initialization
        >>> store = InMemoryEventStore()
        >>> hasattr(store, 'streams')
        True
        >>> hasattr(store, 'event_index')
        True
        >>> isinstance(store.streams, dict)
        True
        >>> isinstance(store.event_index, dict)
        True
    """

    def __init__(self, max_events_per_stream: int = 100):
        """Initialize the event store.

        Args:
            max_events_per_stream: Maximum number of events to keep per stream

        Examples:
            >>> # Test initialization with default value
            >>> store = InMemoryEventStore()
            >>> store.max_events_per_stream
            100
            >>> store.streams == {}
            True
            >>> store.event_index == {}
            True

            >>> # Test initialization with custom value
            >>> store = InMemoryEventStore(max_events_per_stream=25)
            >>> store.max_events_per_stream
            25
        """
        self.max_events_per_stream = max_events_per_stream
        # Per-stream ring buffers for O(1) position lookup
        self.streams: dict[StreamId, StreamBuffer] = {}
        # event_id -> EventEntry for quick lookup
        self.event_index: dict[EventId, EventEntry] = {}

    async def store_event(self, stream_id: StreamId, message: JSONRPCMessage) -> EventId:
        """
        Stores an event with a generated event ID.

        Args:
            stream_id (StreamId): The ID of the stream.
            message (JSONRPCMessage): The message to store.

        Returns:
            EventId: The ID of the stored event.

        Examples:
            >>> # Test storing an event
            >>> import asyncio
            >>> from mcp_types import JSONRPCMessage, jsonrpc_message_adapter
            >>> store = InMemoryEventStore(max_events_per_stream=5)
            >>> message = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "test", "id": 1})
            >>> event_id = asyncio.run(store.store_event("stream-1", message))
            >>> isinstance(event_id, str)
            True
            >>> len(event_id) > 0
            True
            >>> len(store.streams)
            1
            >>> len(store.event_index)
            1
            >>> "stream-1" in store.streams
            True
            >>> event_id in store.event_index
            True

            >>> # Test storing multiple events in same stream
            >>> message2 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "test2", "id": 2})
            >>> event_id2 = asyncio.run(store.store_event("stream-1", message2))
            >>> len(store.streams["stream-1"])
            2
            >>> len(store.event_index)
            2

            >>> # Test ring buffer overflow
            >>> store2 = InMemoryEventStore(max_events_per_stream=2)
            >>> msg1 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "m1", "id": 1})
            >>> msg2 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "m2", "id": 2})
            >>> msg3 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "m3", "id": 3})
            >>> id1 = asyncio.run(store2.store_event("stream-2", msg1))
            >>> id2 = asyncio.run(store2.store_event("stream-2", msg2))
            >>> # Now buffer is full, adding third will remove first
            >>> id3 = asyncio.run(store2.store_event("stream-2", msg3))
            >>> len(store2.streams["stream-2"])
            2
            >>> id1 in store2.event_index  # First event removed
            False
            >>> id2 in store2.event_index and id3 in store2.event_index
            True
        """
        # Get or create ring buffer for this stream
        buffer = self.streams.get(stream_id)
        if buffer is None:
            buffer = StreamBuffer(entries=[None] * self.max_events_per_stream)
            self.streams[stream_id] = buffer

        # Assign per-stream sequence number
        seq_num = buffer.next_seq
        buffer.next_seq += 1
        idx = seq_num % self.max_events_per_stream

        # Handle eviction if buffer is full
        if buffer.count == self.max_events_per_stream:
            evicted = buffer.entries[idx]
            if evicted is not None:
                self.event_index.pop(evicted.event_id, None)
            buffer.start_seq += 1
        else:
            if buffer.count == 0:
                buffer.start_seq = seq_num
            buffer.count += 1

        # Create and store the new event entry
        event_id = str(uuid4())
        event_entry = EventEntry(event_id=event_id, stream_id=stream_id, message=message, seq_num=seq_num)
        buffer.entries[idx] = event_entry
        self.event_index[event_id] = event_entry

        return event_id

    async def replay_events_after(
        self,
        last_event_id: EventId,
        send_callback: EventCallback,
    ) -> Union[StreamId, None]:
        """
        Replays events that occurred after the specified event ID.

        Uses O(1) lookup via event_index and O(k) replay where k is the number
        of events to replay, avoiding the previous O(n) full scan.

        Args:
            last_event_id (EventId): The ID of the last received event. Replay starts after this event.
            send_callback (EventCallback): Async callback to send each replayed event.

        Returns:
            StreamId | None: The stream ID if the event is found and replayed, otherwise None.

        Examples:
            >>> # Test replaying events
            >>> import asyncio
            >>> from mcp_types import JSONRPCMessage, jsonrpc_message_adapter
            >>> store = InMemoryEventStore()
            >>> message1 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "test1", "id": 1})
            >>> message2 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "test2", "id": 2})
            >>> message3 = jsonrpc_message_adapter.validate_python({"jsonrpc": "2.0", "method": "test3", "id": 3})
            >>>
            >>> # Store events
            >>> event_id1 = asyncio.run(store.store_event("stream-1", message1))
            >>> event_id2 = asyncio.run(store.store_event("stream-1", message2))
            >>> event_id3 = asyncio.run(store.store_event("stream-1", message3))
            >>>
            >>> # Test replay after first event
            >>> replayed_events = []
            >>> async def mock_callback(event_message):
            ...     replayed_events.append(event_message)
            >>>
            >>> result = asyncio.run(store.replay_events_after(event_id1, mock_callback))
            >>> result
            'stream-1'
            >>> len(replayed_events)
            2

            >>> # Test replay with non-existent event
            >>> result = asyncio.run(store.replay_events_after("non-existent", mock_callback))
            >>> result is None
            True
        """
        # O(1) lookup in event_index
        last_event = self.event_index.get(last_event_id)
        if last_event is None:
            logger.warning("Event ID %s not found in store", last_event_id)
            return None

        buffer = self.streams.get(last_event.stream_id)
        if buffer is None:
            return None

        # Validate that the event's seq_num is still within the buffer range
        if last_event.seq_num < buffer.start_seq or last_event.seq_num >= buffer.next_seq:
            return None

        # O(k) replay: iterate from last_event.seq_num + 1 to buffer.next_seq - 1
        for seq in range(last_event.seq_num + 1, buffer.next_seq):
            entry = buffer.entries[seq % self.max_events_per_stream]
            # Guard: skip if slot is empty or has been overwritten by a different seq
            if entry is None or entry.seq_num != seq:
                continue
            await send_callback(EventMessage(entry.message, entry.event_id))

        return last_event.stream_id


# ------------------------------ Streamable HTTP Transport ------------------------------


@asynccontextmanager
async def get_db() -> AsyncGenerator[Session, Any]:
    """
    Asynchronous context manager for database sessions.

    Commits the transaction on successful completion to avoid implicit rollbacks
    for read-only operations. Rolls back explicitly on exception. Handles
    asyncio.CancelledError explicitly to prevent transaction leaks when MCP
    handlers are cancelled (client disconnect, timeout, etc.).

    Yields:
        A database session instance from SessionLocal.
        Ensures the session is closed after use.

    Raises:
        asyncio.CancelledError: Re-raised after rollback and close on task cancellation.
        Exception: Re-raises any exception after rolling back the transaction.

    Examples:
        >>> # Test database context manager
        >>> import asyncio
        >>> async def test_db():
        ...     async with get_db() as db:
        ...         return db is not None
        >>> result = asyncio.run(test_db())
        >>> result
        True
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except asyncio.CancelledError:
        # Handle cancellation explicitly to prevent transaction leaks.
        # When MCP handlers are cancelled (client disconnect, timeout, etc.),
        # we must rollback and close the session before re-raising.
        try:
            db.rollback()
        except Exception:
            pass  # nosec B110 - Best effort rollback on cancellation
        try:
            db.close()
        except Exception:
            pass  # nosec B110 - Best effort close on cancellation
        raise
    except Exception:
        try:
            db.rollback()
        except Exception:
            try:
                db.invalidate()
            except Exception:
                pass  # nosec B110 - Best effort cleanup on connection failure
        raise
    finally:
        db.close()


def _legacy_oauth_user_email(claims: Dict[str, Any]) -> Optional[str]:
    """Return the backwards-compatible OAuth principal from verified claims."""
    value = claims.get("email") or claims.get("preferred_username") or claims.get("sub")
    if not isinstance(value, str) or "@" not in value:
        return None
    return value.strip().lower()


async def _resolve_oauth_user_email(claims: Dict[str, Any]) -> Optional[str]:
    """Resolve the local principal using trusted SSO provider claim mapping.

    When external SSO token authentication is disabled, or the issuer does not
    map to an API-trusted provider, this preserves the historical
    ``email``/``preferred_username``/``sub`` precedence. A matched provider is
    authoritative: a missing or invalid configured ``email_claim`` fails closed
    instead of falling back to a different identity claim.

    Args:
        claims: Claims already verified for the target virtual server.

    Returns:
        Normalized ContextForge email principal, or ``None`` when invalid.
    """
    fallback = _legacy_oauth_user_email(claims)
    if not settings.sso_api_token_auth_enabled:
        return fallback

    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer:
        return fallback

    async with get_db() as db:
        provider = resolve_trusted_provider_by_issuer(issuer, db)
        if provider is None:
            return fallback
        user_info = SSOService(db).normalize_user_info(provider, claims)

    value = user_info.get("email")
    if not isinstance(value, str) or "@" not in value:
        return None
    return value.strip().lower()


async def _auto_provision_oauth_user(token: str, claims: Dict[str, Any], expected_email: str) -> bool:
    """Provision a missing virtual-server OAuth user through trusted SSO.

    The token has already passed the virtual server's signature, issuer,
    expiry, and audience validation. Provisioning additionally requires the
    global external-token opt-in and an enabled, API-trusted SSO provider with
    ``auto_create_users`` enabled. The shared SSO service applies the existing
    email-verification, trusted-domain, approval, account-linking, role, and
    team rules.

    Args:
        token: Raw external bearer token.
        claims: Claims verified for the target virtual server.
        expected_email: Principal selected through provider claim mapping.

    Returns:
        ``True`` only when the expected local user exists after provisioning.
    """
    if not settings.sso_api_token_auth_enabled:
        return False

    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer:
        return False

    async with get_db() as db:
        db.info["external_owned"] = True
        provider = resolve_trusted_provider_by_issuer(issuer, db)
        if provider is None or not provider.auto_create_users:
            return False

        identity = await build_external_identity(provider, claims, token, db)
        if identity is None:
            return False

        provisioned_email = str(identity.get("email") or "").strip().lower()
        if provisioned_email != expected_email:
            logger.warning(
                "Virtual-server OAuth provisioning identity mismatch: expected=%s actual=%s provider=%s",
                sanitize_for_log(expected_email),
                sanitize_for_log(provisioned_email),
                sanitize_for_log(getattr(provider, "id", "")),
            )
            return False

        return True


def get_user_email_from_context() -> str:
    """Extract user email from the current user context.

    Returns:
        User email address or 'unknown' if not available
    """
    user = user_context_var.get()
    if isinstance(user, dict):
        # Use canonical email extraction
        # First-Party
        from mcpgateway.auth_context import get_user_email

        return get_user_email(user)
    return str(user) if user else "unknown"


def _should_enforce_streamable_rbac(user_context: Optional[dict[str, Any]]) -> bool:
    """Return True when request originated from authenticated Streamable HTTP middleware.

    Direct unit tests may call MCP handlers without middleware context; those
    invocations should preserve historical behavior and avoid forced RBAC checks.

    Args:
        user_context: Request user context propagated by Streamable HTTP auth middleware.

    Returns:
        bool: ``True`` when permission checks should be enforced for this request.
    """
    return isinstance(user_context, dict) and user_context.get("is_authenticated", False) is True


def _build_public_base_url(scope: Scope) -> str:
    """Derive the public-facing base URL (``scheme://host[/root_path]``) from an ASGI scope.

    Inspects ``x-forwarded-proto`` and ``host`` headers first (reverse-proxy
    scenario), then falls back to ``scope["scheme"]`` and ``scope["server"]``.
    Includes ``scope["root_path"]`` so that deployments behind a reverse proxy
    with a path prefix emit the correct public URL.

    Args:
        scope: ASGI connection scope.

    Returns:
        Base URL with trailing root_path (no trailing slash), or ``""`` if
        construction fails.
    """
    try:
        headers = Headers(scope=scope)
        forwarded_proto = headers.get("x-forwarded-proto")
        if forwarded_proto:
            proto = forwarded_proto.split(",")[0].strip().lower()
        else:
            proto = scope.get("scheme", "https")
        if proto not in ("http", "https"):
            proto = "https"

        host = headers.get("host")
        if not host:
            server_tuple = scope.get("server")
            if server_tuple:
                host_addr, port = server_tuple
                # Wrap IPv6 addresses in brackets per RFC 2732
                if ":" in str(host_addr):
                    host_addr = f"[{host_addr}]"
                default_port = 443 if proto == "https" else 80
                host = f"{host_addr}:{port}" if port != default_port else host_addr
            else:
                return ""

        root_path = (scope.get("root_path") or settings.app_root_path or "").rstrip("/")
        return f"{proto}://{host}{root_path}"
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        # Malformed ASGI scope (missing keys, wrong types, unparseable
        # header bytes). Log at WARNING so upstream 401s have a forensic
        # trail — callers treat "" as a fail-closed sentinel and reject
        # the request, but without this log operators have no visibility
        # into *why* URL derivation failed. Include the request path and
        # client tuple so a flood of failures can be traced to a specific
        # route or peer.
        scope_path = scope.get("path") if isinstance(scope, dict) else None
        scope_client = scope.get("client") if isinstance(scope, dict) else None
        logger.warning(
            "Failed to derive public base URL from ASGI scope (path=%s, client=%s): %s: %s",
            scope_path,
            scope_client,
            type(exc).__name__,
            exc,
        )
        return ""


def _build_server_resource_url(scope: Scope, server_id: str) -> str:
    """Construct the canonical MCP resource URL for a virtual server.

    This is the URL that RFC 8707 / RFC 9728 identify as the *resource* —
    i.e. the value clients should request tokens for and that the server
    MUST enforce as the access-token ``aud`` claim.

    .. important::
        The base URL is derived from :data:`settings.app_domain`, **not** the
        inbound ``Host`` / ``X-Forwarded-Host`` headers. Both are
        caller-controlled (any client can send an arbitrary ``Host``; a
        permissive proxy can forward one too), so trusting them here would
        let a client bypass audience binding simply by sending the hostname
        their token happens to name. ``settings.app_domain`` is operator-set
        at deployment time and therefore a safe trust anchor. Operators MUST
        set it to the gateway's public URL for OAuth audience validation to
        be effective.

    Args:
        scope: ASGI connection scope (retained for signature compatibility
            with related helpers; unused in the resource-URL derivation).
        server_id: Virtual-server identifier.

    Returns:
        Fully-qualified resource URL string, or ``""`` if construction fails.
    """
    del scope  # intentionally ignored — see docstring
    return build_server_mcp_url(server_id)


def _build_resource_metadata_url(scope: Scope, server_id: str) -> str:
    """Construct the RFC 9728 OAuth Protected Resource Metadata URL from ASGI scope.

    Args:
        scope: ASGI connection scope.
        server_id: Virtual-server identifier.

    Returns:
        Fully-qualified URL string, or ``""`` if construction fails.
    """
    base = _build_public_base_url(scope)
    if not base:
        return ""
    return f"{base}/.well-known/oauth-protected-resource/servers/{server_id}/mcp"


def _is_valid_audience(value: Any) -> bool:
    """Return True if ``value`` is an RFC 7519-compliant ``aud`` claim.

    Per RFC 7519 §4.1.3 the ``aud`` claim is either a single ``StringOrURI``
    or an array of them. PyJWT only enforces this shape when ``verify_aud``
    is enabled, so a misconfigured IdP could otherwise mint tokens with
    ``aud`` values like ``{"foo": "bar"}`` or ``42``. Persisting such a value
    as the server's ``resource`` would then cause a ``TypeError`` inside
    PyJWT on the *next* request (when it is forwarded as ``audience=...``),
    locking the server's auth path until the operator manually clears the
    bogus value. Validate up-front and skip persist on malformed shapes.

    Args:
        value: The raw ``aud`` claim value to validate.

    Returns:
        True iff ``value`` is a non-empty string or a non-empty list of
        non-empty strings; False otherwise.
    """
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value) and all(isinstance(item, str) and item.strip() for item in value)
    return False


def _persist_learned_server_audience(server_id: str, verified_claims: dict[str, Any], db: Session, *, generation: str | None = None) -> None:
    """Persist the ``aud`` claim from a verified OAuth token as ``resource``.

    Called after successful signature + issuer verification of an inbound MCP
    request. The token's ``aud`` claim is trustworthy at this point and
    represents the IdP's authoritative audience value.

    Persistence is **first-write-only**: the learned audience is written only
    when ``oauth_config["resource"]`` is currently falsy. The MCP request path
    only enforces server-level access on the inbound caller — it does not
    require ``servers.update``. Allowing every authenticated request to
    overwrite shared server configuration would let any user with server
    access mutate global state on behalf of all other users (last-user-wins).
    To re-learn a stale audience after an IdP change, an admin must clear the
    ``resource`` field via the server update API (which does enforce
    ``servers.update``). This also avoids two related failure modes:

    * Silently collapsing an operator-configured multi-audience list
      (e.g. ``["aud-a", "aud-b"]``) down to whichever single ``aud`` a given
      token happened to carry, breaking other clients.
    * Silently changing the operator's audience binding when an IdP starts
      emitting unexpected ``aud`` values; an explicit auth failure is
      preferable so the operator notices.

    Empty strings and empty lists count as unset (Python truthiness), so an
    admin can clear the field to either falsy value to trigger re-learning
    on the next request.

    Malformed ``aud`` values (anything other than a non-empty string or a
    non-empty list of non-empty strings) are rejected up-front via
    :func:`_is_valid_audience` so a bogus persist cannot break subsequent
    requests inside PyJWT.

    This is a best-effort operation: opaque tokens, missing ``aud`` claims,
    and already-set (truthy) resources are silently skipped; downstream DB
    failures are logged but do not affect the current request's authentication
    outcome.

    Args:
        server_id: Virtual-server identifier.
        verified_claims: Decoded and *signature-verified* JWT claims.
        db: Active database session.
        generation: Approved configuration generation used during token verification.
    """
    raw_aud = verified_claims.get("aud")
    if not _is_valid_audience(raw_aud):
        if raw_aud is not None:
            logger.warning(
                "Refusing to persist malformed aud claim for server %s (type=%s)",
                sanitize_for_log(server_id),
                type(raw_aud).__name__,
            )
        return

    try:
        server = db.execute(select(DbServer).where(DbServer.id == server_id)).scalar_one_or_none()
        if not generation or not server_oauth_is_approved(server, generation) or not server.oauth_config:
            return

        # First-write-only: do not overwrite an existing usable resource.
        # Empty strings and empty lists are treated as unset (Python
        # truthiness) so an admin can clear the field via the server update
        # API to trigger re-learning. See docstring for the authorization
        # rationale.
        if server.oauth_config.get("resource"):
            return

        updated_config = dict(server.oauth_config)
        updated_config["resource"] = raw_aud
        result = db.execute(
            update(DbServer)
            .where(
                DbServer.id == server_id,
                DbServer.oauth_config_approved.is_(True),
                DbServer.oauth_config_generation == generation,
                DbServer.version == server.version,
            )
            .values(oauth_config=updated_config, version=DbServer.version + 1)
        )
        db.commit()
        if result.rowcount != 1:
            return
        logger.info(
            "Learned OAuth audience from IdP token for server %s; persisted as resource",
            sanitize_for_log(server_id),
        )
    except Exception:
        logger.warning("Failed to persist learned audience for server %s", server_id, exc_info=True)


async def _validate_server_oauth_context(server_id: str | None, context: Optional[dict[str, Any]], *, fresh: bool = False) -> None:
    """Reject stale OAuth identities before cached authentication or session dispatch.

    Args:
        server_id: Current request server identifier.
        context: Trusted identity recovered from request or session state.
        fresh: Whether to bypass request-local validation after token verification.

    Raises:
        HTTPException: If approval expires or its database lookup fails.
    """
    if not isinstance(context, dict) or context.get("auth_method") != "oauth_access_token":
        return
    request = _oauth_validation_request_var.get()
    try:
        sdk_request = mcp_app.request_context.request
        request = sdk_request.scope.get("mcpgateway.oauth_validation_request") if sdk_request is not None else None
    except (LookupError, AttributeError):
        pass
    key = (request, context.get("user_id"), context.get("email"), context.get("oauth_server_id"), server_id, context.get("oauth_config_generation"))
    if not fresh and request is not None and _oauth_validated_context_var.get() == key:
        return
    _oauth_validated_context_var.set(None)
    try:
        async with get_db() as db:
            current = server_oauth_context_is_current(db, context, server_id)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Unable to verify OAuth approval") from exc
    if not current:
        raise HTTPException(status_code=401, detail="OAuth configuration requires administrator approval or session reauthentication")
    if request is not None:
        _oauth_validated_context_var.set(key)


async def _check_server_oauth_enforcement(server_id: str, user_context: Optional[dict[str, Any]]) -> None:
    """Reject unauthenticated callers when a server requires OAuth.

    Looks up the server's ``oauth_enabled`` flag and raises
    ``OAuthRequiredError`` when the flag is set but the caller is not
    authenticated.  This closes the gap where OAuth capability is
    *advertised* (via RFC 9728 ``experimental.oauth``) but never
    *enforced* on subsequent MCP requests.

    The result is cached in ``_oauth_checked_var`` for the lifetime of
    the request so that handler-level defense-in-depth calls do not
    repeat the DB query already performed by the middleware.

    .. note::
        SSE transport is not covered here because it already requires
        authentication unconditionally.

    Args:
        server_id: Virtual-server identifier extracted from the URL path.
        user_context: User context set by ``streamable_http_auth`` middleware.

    Raises:
        OAuthRequiredError: When the server requires OAuth and the caller has
            not provided valid authentication credentials.
        OAuthEnforcementUnavailableError: When the database or session is
            unavailable and the server's ``oauth_enabled`` flag cannot be
            verified (fail-closed).
    """
    await _validate_server_oauth_context(server_id, user_context)
    if _oauth_checked_var.get(False):
        return  # Already checked during this request

    if not server_id or server_id == "default_server_id":
        return  # No server context — nothing to enforce

    is_authenticated = (user_context or {}).get("is_authenticated", False)
    if is_authenticated:
        _oauth_checked_var.set(True)
        return  # Already authenticated — no need to check

    try:
        async with get_db() as db:
            server = db.execute(select(DbServer).where(DbServer.id == server_id)).scalar_one_or_none()
            if server and server.oauth_enabled:
                logger.warning("OAuth required for server %s but caller is unauthenticated", server_id)
                raise OAuthRequiredError(
                    "This server requires OAuth authentication. Please provide a valid access token.",
                    server_id=server_id,
                )
            _oauth_checked_var.set(True)
    except SQLAlchemyError as exc:
        # DB lookup failure — fail-closed for security.
        logger.error("OAuth enforcement DB lookup failed for server %s: %s", server_id, exc)
        raise OAuthEnforcementUnavailableError(
            f"Unable to verify OAuth requirements for server {server_id}",
            server_id=server_id,
        ) from exc


async def _check_streamable_permission(
    *,
    user_context: dict[str, Any],
    permission: str,
    allow_admin_bypass: bool = True,
    check_any_team: bool = False,
) -> bool:
    """Evaluate RBAC permission for a Streamable HTTP request context.

    Args:
        user_context: Authenticated user context from Streamable HTTP middleware.
        permission: Permission name to evaluate (for example ``tools.execute``).
        allow_admin_bypass: Whether unrestricted admin tokens can bypass team checks.
        check_any_team: Whether any matching team grants permission.

    Returns:
        bool: ``True`` when the caller is authorized for ``permission``.
    """
    user_email = user_context.get("email")
    if not user_email:
        return False

    try:
        async with get_db() as db:
            permission_service = PermissionService(db)
            granted = await permission_service.check_permission(
                user_email=user_email,
                permission=permission,
                token_teams=user_context.get("teams"),
                token_use=user_context.get("token_use"),
                allow_admin_bypass=allow_admin_bypass,
                check_any_team=check_any_team,
            )
            if not granted:
                logger.warning("Streamable HTTP RBAC denied: user=%s, permission=%s", user_email, permission)
            return granted
    except Exception as exc:
        logger.warning("Streamable HTTP RBAC check failed for %s / %s: %s", user_email, permission, exc)
        return False


def _check_scoped_permission(user_context: dict[str, Any], permission: str) -> bool:
    """Check if token scoped permissions allow this operation.

    Args:
        user_context: User context dict (may contain 'scoped_permissions' key).
        permission: Permission to check.

    Returns:
        True if allowed (no scope cap, wildcard, or permission present).
    """
    scoped = user_context.get("scoped_permissions")
    if not scoped:  # None or empty list = defer to RBAC
        return True
    if "*" in scoped:
        return True
    allowed = permission in scoped
    if not allowed:
        logger.warning("Streamable HTTP token scope denied: user=%s, required=%s", user_context.get("email"), permission)
    return allowed


def _check_any_team_for_server_scoped_rbac(user_context: dict[str, Any] | None, server_id: str | None) -> bool:
    """Return whether Streamable HTTP RBAC should check across team-scoped roles.

    Server-scoped MCP routes (``/servers/<id>/mcp``) should authorize team-bound
    callers against the specific virtual server context. Session tokens already do
    this via ``check_any_team=True`` because they have no single explicit team_id.
    Team-scoped API tokens need the same treatment on server-scoped routes; otherwise
    they are evaluated only in global scope and incorrectly denied.

    Args:
        user_context: Current authenticated MCP user context, if any.
        server_id: Effective virtual server identifier for the MCP request.

    Returns:
        ``True`` when RBAC should search across the caller's token teams.
    """
    if not user_context:
        return False
    if user_context.get("token_use") == "session":
        return True
    return bool(server_id) and bool(user_context.get("teams"))


def set_shared_session_registry(session_registry: Any) -> None:
    """Set the process-wide session registry used by Streamable HTTP helpers.

    Args:
        session_registry: Registry instance created by application bootstrap.
    """
    global _shared_session_registry  # pylint: disable=global-statement
    _shared_session_registry = session_registry


def _get_shared_session_registry() -> Optional[Any]:
    """Return the process-wide session registry reference.

    Returns:
        Optional[Any]: Session registry instance, or ``None`` when unavailable.
    """
    return _shared_session_registry


async def _claim_streamable_session_owner(session_id: str, owner_email: str) -> Optional[str]:
    """Claim or resolve the logical owner for a Streamable HTTP session.

    Args:
        session_id: Logical MCP session identifier to claim.
        owner_email: Caller email that should own the session.

    Returns:
        Optional[str]: Effective owner email after claim, or ``None`` if unavailable.
    """
    if not session_id or not owner_email:
        return None

    session_registry = _get_shared_session_registry()
    if session_registry is None:
        return None

    try:
        return await session_registry.claim_session_owner(session_id, owner_email)
    except Exception as exc:
        logger.warning("Failed to claim session owner for %s: %s", session_id, exc)
        return None


async def _validate_streamable_session_access(
    *,
    mcp_session_id: Optional[str],
    user_context: Optional[dict[str, Any]],
    rpc_method: Optional[str] = None,
) -> tuple[bool, int, str]:
    """Authorize access to a stateful Streamable HTTP session identifier.

    Args:
        mcp_session_id: Session identifier from request headers.
        user_context: Authenticated user context for the current request.
        rpc_method: JSON-RPC method name when available.

    Returns:
        Tuple ``(allowed, deny_status_code, deny_message)``.
    """
    if not settings.use_stateful_sessions:
        return True, 200, ""

    if not mcp_session_id or mcp_session_id == "not-provided":
        return True, 200, ""

    if not _should_enforce_streamable_rbac(user_context):
        return True, 200, ""

    # Initialize establishes a new session and is authorized separately.
    if (rpc_method or "").strip() == "initialize":
        return True, 200, ""

    requester_email = user_context.get("email") if isinstance(user_context, dict) else None
    requester_is_admin = bool(user_context.get("is_admin", False)) if isinstance(user_context, dict) else False

    session_registry = _get_shared_session_registry()
    if session_registry is None:
        return False, HTTP_403_FORBIDDEN, "Session ownership unavailable"

    try:
        session_owner = await session_registry.get_session_owner(mcp_session_id)
    except Exception as exc:
        logger.warning("Failed to get session owner for %s: %s", mcp_session_id, exc)
        return False, HTTP_403_FORBIDDEN, "Session ownership unavailable"

    if session_owner:
        if requester_is_admin:
            return True, 200, ""
        if requester_email and requester_email == session_owner:
            return True, 200, ""
        return False, HTTP_403_FORBIDDEN, "Session access denied"

    try:
        session_exists = await session_registry.session_exists(mcp_session_id)
    except Exception as exc:
        logger.warning("Failed to check session existence for %s: %s", mcp_session_id, exc)
        return False, HTTP_403_FORBIDDEN, "Session ownership unavailable"

    if session_exists is False:
        return False, HTTP_404_NOT_FOUND, "Session not found"
    return False, HTTP_403_FORBIDDEN, "Session owner metadata unavailable"


async def _send_streamable_http_json_response(send: Send, *, status_code: int, payload: dict[str, Any]) -> None:
    """Send a JSON response for Streamable HTTP request handling paths.

    Args:
        send: ASGI send callable.
        status_code: HTTP status code for the response.
        payload: JSON-serializable response payload.

    Note:
        Content-Length is NOT manually set here to allow the compression
        middleware (or ASGI server) to set it correctly after compression.
        Setting it manually causes "Content-Length mismatch" errors when
        compression is enabled (issue #5457).
    """
    body = orjson.dumps(payload)
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _close_streamable_http_session(
    *,
    mcp_session_id: str,
    user_context: Optional[dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    """Close a stateful Streamable HTTP session deterministically.

    Args:
        mcp_session_id: Stateful MCP session identifier to close.
        user_context: Authenticated requester context used for ownership checks.

    Returns:
        Tuple ``(status_code, payload)``.
    """
    session_allowed, deny_status, deny_detail = await _validate_streamable_session_access(
        mcp_session_id=mcp_session_id,
        user_context=user_context,
        rpc_method=None,
    )
    if not session_allowed:
        return deny_status, {"detail": deny_detail}

    session_registry = _get_shared_session_registry()
    if session_registry is None:
        return HTTP_403_FORBIDDEN, {"detail": "Session ownership unavailable"}

    try:
        await session_registry.remove_session(mcp_session_id)
    except Exception as exc:
        logger.warning(f"Failed to remove streamable session {mcp_session_id}: {exc}")
        return HTTP_500_INTERNAL_SERVER_ERROR, {"detail": "Failed to close session"}

    # Best-effort cleanup for multi-worker session-affinity ownership records.
    try:
        # First-Party
        from mcpgateway.services.session_affinity import get_session_affinity  # pylint: disable=import-outside-toplevel

        await get_session_affinity().cleanup_session_owner(mcp_session_id)
    except RuntimeError:
        pass
    except Exception as exc:
        logger.debug(f"Failed to clear affinity owner for session {mcp_session_id}: {exc}")

    return HTTP_200_OK, {"jsonrpc": "2.0", "result": {}}


def _gateway_sigv4_factory(gateway: Any) -> Optional[Callable[..., Any]]:
    """Return a signing httpx2 client factory for a SigV4 gateway.

    Args:
        gateway: Authorized upstream gateway.

    Returns:
        A factory that signs every upstream request, or None for any other auth type.
    """
    return sigv4_client_factory(build_gateway_sigv4_auth(getattr(gateway, "auth_type", None), getattr(gateway, "sigv4_config", None)))


def _build_proxy_list_headers(gateway: Any, request_headers: dict) -> dict[str, str]:
    """Build the effective upstream headers for direct-proxy catalog requests.

    Args:
        gateway: Authorized upstream gateway.
        request_headers: Incoming request headers.

    Returns:
        Approved upstream authentication and passthrough headers.
    """
    # Prepare headers with gateway auth
    headers = build_gateway_auth_headers(gateway)

    # Forward passthrough headers using shared utility (includes X-Upstream-Authorization rename)
    if request_headers:
        gw_passthrough = gateway.passthrough_headers if hasattr(gateway, "passthrough_headers") and gateway.passthrough_headers is not None else None
        if gw_passthrough is not None:
            passthrough_allowed = gw_passthrough
        else:
            with SessionLocal() as db:
                passthrough_allowed = global_config_cache.get_passthrough_headers(db, settings.default_passthrough_headers)
        headers = compute_passthrough_headers_cached(
            request_headers,
            headers,
            passthrough_allowed,
            gateway_auth_type=gateway.auth_type if hasattr(gateway, "auth_type") else None,
            gateway_passthrough_headers=gw_passthrough,
        )

    # Inject identity propagation headers
    identity = user_identity_var.get()
    if identity:
        headers.update(build_identity_headers(identity, gateway))

    return headers


def _identity_signing_error(gateway_id: Any, exc: IdentitySigningError) -> MCPError:
    """Log an identity signing failure and map it to an MCP configuration error.

    Args:
        gateway_id: Gateway whose upstream call needed signed identity claims.
        exc: The signing failure.

    Returns:
        The MCP error to raise.
    """
    logger.error("Identity claim signing is misconfigured for gateway %s: %s", gateway_id, exc)
    return MCPError(code=types.INTERNAL_ERROR, message="Identity claim signing is misconfigured")


async def _proxy_list_tools_to_gateway(
    gateway: Any,
    request_headers: dict,
    user_context: dict,  # pylint: disable=unused-argument
    meta: Optional[Any] = None,
    *,
    paginate: bool = False,
    serialized_items: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[types.Tool]:
    """Proxy tools/list request directly to remote MCP gateway using MCP SDK.

    Args:
        gateway: Gateway ORM instance
        request_headers: Request headers from client
        user_context: User context (not used - _meta comes from MCP SDK)
        meta: Request metadata (_meta) from the original request
        paginate: Collect every upstream page in the same session.
        serialized_items: Optional output cache for collected wire descriptors.

    Returns:
        List of Tool objects from remote server
    """
    try:
        headers = _build_proxy_list_headers(gateway, request_headers)

        # Use MCP v2 Client to connect and list tools
        async with mcp_proxy_client(
            url=gateway.url,
            headers=headers,
            timeout=settings.mcpgateway_direct_proxy_timeout,
            httpx_client_factory=_gateway_sigv4_factory(gateway),
        ) as client:
            if paginate:
                collected = await collect_proxy_catalog(client, "tools/list", meta, serialized_items)
                return filter_model_visible_tools(collected)
            # List tools with _meta forwarded
            if meta:
                logger.debug("Forwarding _meta to remote gateway (keys: %s)", sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__)
                tools_result = await client.list_tools(meta=meta)
            else:
                tools_result = await client.list_tools()
            return filter_model_visible_tools(tools_result.tools)

    except IdentitySigningError as e:
        raise _identity_signing_error(gateway.id, e) from e
    except Exception as e:
        if paginate:
            log_proxy_catalog_failure(gateway.id, "tools/list", e)
            if isinstance(e, JSONRPCError):
                raise
            raise JSONRPCError(-32000, "Direct-proxy MCP catalog collection failed") from e
        logger.exception("Error proxying tools/list to gateway %s: %s", gateway.id, e)
        return []


async def _proxy_list_resources_to_gateway(
    gateway: Any,
    request_headers: dict,
    user_context: dict,  # pylint: disable=unused-argument
    meta: Optional[Any] = None,
    *,
    paginate: bool = False,
    serialized_items: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[types.Resource]:
    """Proxy resources/list request directly to remote MCP gateway using MCP SDK.

    Args:
        gateway: Gateway ORM instance
        request_headers: Request headers from client
        user_context: User context (not used - _meta comes from MCP SDK)
        meta: Request metadata (_meta) from the original request
        paginate: Collect every upstream page in the same session.
        serialized_items: Optional output cache for collected wire descriptors.

    Returns:
        List of Resource objects from remote server
    """
    try:
        headers = _build_proxy_list_headers(gateway, request_headers)

        logger.info("Proxying resources/list to gateway %s at %s", gateway.id, gateway.url)
        if meta:
            # CWE-532: log only key names, never values which may carry PII/tokens
            logger.debug("Forwarding _meta to remote gateway (keys: %s)", sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__)

        # Use MCP v2 Client to connect and list resources
        async with mcp_proxy_client(
            url=gateway.url,
            headers=headers,
            timeout=settings.mcpgateway_direct_proxy_timeout,
            httpx_client_factory=_gateway_sigv4_factory(gateway),
        ) as client:
            if paginate:
                collected = await collect_proxy_catalog(client, "resources/list", meta, serialized_items)
                return collected
            # List resources with _meta forwarded (auto-initializes on first call)
            if meta:
                logger.debug("Forwarding _meta to remote gateway (keys: %s)", sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__)
                resources_result = await client.list_resources(meta=meta)
            else:
                resources_result = await client.list_resources()

            resource_list = resources_result.resources
            logger.info("Received %s resources from gateway %s", len(resource_list), gateway.id)
            return resource_list

    except IdentitySigningError as e:
        raise _identity_signing_error(gateway.id, e) from e
    except Exception as e:
        if paginate:
            log_proxy_catalog_failure(gateway.id, "resources/list", e)
            if isinstance(e, JSONRPCError):
                raise
            raise JSONRPCError(-32000, "Direct-proxy MCP catalog collection failed") from e
        logger.exception("Error proxying resources/list to gateway %s: %s", gateway.id, e)
        return []


async def _proxy_read_resource_to_gateway(  # pylint: disable=unused-argument
    gateway: Any, resource_uri: str, user_context: dict, meta: Optional[Any] = None, input_responses: Optional[Any] = None, request_state: Optional[str] = None
) -> List[Any]:
    """Proxy resources/read request directly to remote MCP gateway using MCP SDK.

    Args:
        gateway: Gateway ORM instance
        resource_uri: URI of the resource to read
        user_context: User context (not used - auth comes from gateway config)
        meta: Request metadata (_meta) from the original request
        input_responses: Answers to a prior input-required result, echoed to the upstream on the retry
        request_state: Opaque state from a prior input-required result, echoed to the upstream on the retry

    Returns:
        List of content objects (TextResourceContents or BlobResourceContents) from remote server

    Raises:
        ResourceInputRequired: If the upstream asks for input before serving the resource (2026 MRTR)
    """
    try:
        # Prepare headers with gateway auth
        headers = build_gateway_auth_headers(gateway)

        # Get request headers
        request_headers = request_headers_var.get()

        # Forward X-Context-Forge-Gateway-Id header
        gw_id = extract_gateway_id_from_headers(request_headers)
        if gw_id:
            headers[GATEWAY_ID_HEADER] = gw_id

        # Forward passthrough headers using shared utility (includes X-Upstream-Authorization rename)
        if request_headers:
            gw_passthrough = gateway.passthrough_headers if hasattr(gateway, "passthrough_headers") and gateway.passthrough_headers is not None else None
            if gw_passthrough is not None:
                passthrough_allowed = gw_passthrough
            else:
                with SessionLocal() as db:
                    passthrough_allowed = global_config_cache.get_passthrough_headers(db, settings.default_passthrough_headers)
            headers = compute_passthrough_headers_cached(
                request_headers,
                headers,
                passthrough_allowed,
                gateway_auth_type=gateway.auth_type if hasattr(gateway, "auth_type") else None,
                gateway_passthrough_headers=gw_passthrough,
            )

        # Inject identity propagation headers
        identity = user_identity_var.get()
        if identity:
            headers.update(build_identity_headers(identity, gateway))

        logger.info("Proxying resources/read for %s to gateway %s at %s", resource_uri, gateway.id, gateway.url)
        if meta:
            # CWE-532: log only key names, never values which may carry PII/tokens
            logger.debug("Forwarding _meta to remote gateway (keys: %s)", sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__)

        # Use MCP v2 Client to connect and read resource (auto-initializes on first call)
        async with mcp_proxy_client(
            url=gateway.url,
            headers=headers,
            timeout=settings.mcpgateway_direct_proxy_timeout,
            httpx_client_factory=_gateway_sigv4_factory(gateway),
        ) as client:
            # read_resource with _meta and any MRTR retry fields forwarded (auto-initializes on first call)
            if meta:
                logger.debug("Forwarding _meta to remote gateway (keys: %s)", sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__)
            # The low-level session hands an input-required answer back instead of resolving it itself.
            content_result = await _read_resource_with_meta(client.session, resource_uri, meta or None, input_responses=input_responses, request_state=request_state)
        # Raised outside the client block: inside it the SDK task group would wrap the signal in an ExceptionGroup.
        if isinstance(content_result, types.InputRequiredResult):
            raise ResourceInputRequired(content_result)

        logger.info("Received %s content items from gateway %s for resource %s", len(content_result.contents), gateway.id, resource_uri)
        set_upstream_cache_directive(content_result)
        return content_result.contents

    except ResourceInputRequired:
        raise
    except IdentitySigningError as e:
        raise _identity_signing_error(gateway.id, e) from e
    except Exception as e:
        logger.exception("Error proxying resources/read to gateway %s for resource %s: %s", gateway.id, resource_uri, e)
        return []


def _mrtr_intake(ctx: Any) -> tuple[bool, Optional[Dict[str, Any]], Optional[str], Optional[types.ClientCapabilities]]:
    """Read the 2026 multi-round-trip fields of the inbound request.

    Elicitation pass-through is modern-era only

    Args:
        ctx: The SDK request context, or ``None`` when there is no active request.

    Returns:
        tuple: ``(mrtr_allowed, input_responses, request_state, client_capabilities)``;
        ``client_capabilities`` is what the caller declared in its request envelope.
    """
    if not ctx:
        return False, None, None, None
    mrtr_allowed = _is_modern_protocol(getattr(ctx, "protocol_version", None))
    client_capabilities = getattr(getattr(ctx, "session", None), "client_capabilities", None)
    if not isinstance(client_capabilities, types.ClientCapabilities):
        client_capabilities = None
    raw_params = getattr(ctx, "params", None) or {}
    # Only the camelCase wire keys: those are the ones the SDK validated before this handler ran.
    raw_responses = raw_params.get("inputResponses")
    request_state = raw_params.get("requestState")
    input_responses = None
    if raw_responses:
        input_responses = {}
        for key, value in raw_responses.items():
            if isinstance(value, dict):
                try:
                    value = types.ElicitResult.model_validate(value)
                except Exception:  # noqa: BLE001 - non-elicitation responses pass through raw
                    pass
            input_responses[key] = value
    return mrtr_allowed, input_responses, request_state, client_capabilities


def _undeclared_input_capability(result: types.InputRequiredResult, declared: Optional[types.ClientCapabilities]) -> Optional[tuple[str, types.ClientCapabilities]]:
    """Find a question in ``result`` that the caller never declared support for.

    Mirrors the SDK server's rules: a bare ``elicitation: {}`` counts as form support,
    url-only does not; a sampling question that carries tools needs ``sampling.tools``.

    Args:
        result: The upstream ``input_required`` result about to be relayed.
        declared: The capabilities the caller declared, if any.

    Returns:
        ``(name, required)`` for the first uncovered question, or ``None`` when every
        question is covered.
    """
    elicitation = declared.elicitation if declared is not None else None
    form_ok = elicitation is not None and (elicitation.form is not None or elicitation.url is None)
    url_ok = elicitation is not None and elicitation.url is not None
    for request in (result.input_requests or {}).values():
        if isinstance(request, types.ElicitRequest):
            if getattr(request.params, "mode", None) == "url":
                if not url_ok:
                    return "url elicitation", types.ClientCapabilities(elicitation=types.ElicitationCapability(url=types.UrlElicitationCapability()))
            elif not form_ok:
                return "form elicitation", types.ClientCapabilities(elicitation=types.ElicitationCapability(form=types.FormElicitationCapability()))
        elif isinstance(request, types.CreateMessageRequest):
            sampling = declared.sampling if declared is not None else None
            wants_tools = bool(getattr(request.params, "tools", None) or getattr(request.params, "tool_choice", None))
            if sampling is None or (wants_tools and sampling.tools is None):
                required = types.SamplingCapability(tools=types.SamplingToolsCapability() if wants_tools else None)
                return "sampling.tools" if wants_tools else "sampling", types.ClientCapabilities(sampling=required)
        elif declared is None or declared.roots is None:
            return "roots", types.ClientCapabilities(roots=types.RootsCapability())
    return None


def _relay_input_required(result: types.InputRequiredResult, declared: Optional[types.ClientCapabilities], subject: str) -> types.InputRequiredResult:
    """Return the upstream questions for relaying, or refuse them with -32021.

    A strict upstream refuses an undeclared question itself; this covers upstreams
    that do not check.

    Args:
        result: The upstream ``input_required`` result.
        declared: The capabilities the caller declared, if any.
        subject: What was being served, for the log line and error message.

    Returns:
        ``result`` unchanged when the caller can answer every question in it.

    Raises:
        MCPError: ``MISSING_REQUIRED_CLIENT_CAPABILITY`` with the SDK's
            ``requiredCapabilities`` payload when the caller cannot answer a question.
    """
    missing = _undeclared_input_capability(result, declared)
    if missing is None:
        logger.info("Input required for %s; relaying to client", subject)
        return result
    name, required = missing
    logger.info("Input required for %s but the client did not declare %s; refusing", subject, name)
    data = types.MissingRequiredClientCapabilityErrorData(required_capabilities=required)
    raise MCPError(
        code=types.MISSING_REQUIRED_CLIENT_CAPABILITY,
        message=f"Client did not declare the {name} capability required by {subject}",
        data=data.model_dump(by_alias=True, mode="json", exclude_none=True),
    )


def _caller_is_modern() -> bool:
    """True when the current request came over a 2026-era wire, where structuredContent may be any JSON value.

    Returns:
        bool: Whether the request's protocol version is a modern one.
    """
    return getattr(_v2_request_ctx.get(), "protocol_version", None) in MODERN_PROTOCOL_VERSIONS


LEGACY_RESOURCE_NOT_FOUND = -32002


def _relayed_upstream_code(code: int) -> int:
    """Return the JSON-RPC code to relay: a modern caller never sees the retired -32002.

    Args:
        code: The code the upstream answered with.

    Returns:
        int: ``INVALID_PARAMS`` for ``-32002`` on a modern wire; ``code`` otherwise.

    Examples:
        >>> _relayed_upstream_code(-32601)
        -32601
    """
    if code == LEGACY_RESOURCE_NOT_FOUND and _caller_is_modern():
        return types.INVALID_PARAMS
    return code


def _json_equal(left: Any, right: Any) -> bool:
    """Compare two JSON values with their types kept apart: ``true`` is not ``1``, at any depth.

    Args:
        left: A parsed JSON value.
        right: A parsed JSON value.

    Returns:
        bool: Whether both hold the same JSON.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, (dict, list)) or isinstance(right, (dict, list)):
        return False
    return left == right


def text_content_carries(content: Any, value: Any) -> bool:
    """True when a text block in ``content`` already holds ``value`` as JSON.

    Args:
        content: Content blocks, as dicts or content objects.
        value: The JSON value to look for.

    Returns:
        bool: Whether some text block parses to exactly ``value``, booleans and numbers kept apart.
    """
    for block in content or []:
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        try:
            if _json_equal(orjson.loads(text), value):
                return True
        except orjson.JSONDecodeError:
            continue
    return False


def _structured_for_caller(unstructured: List[Any], structured: Any) -> Any:
    """Return ``structured`` as the caller's wire allows: any JSON value on 2026, an object only on 2025.

    A non-object is dropped for a 2025-era caller. Its data must stay reachable, so when no text
    block already carries it, one holding its JSON is appended to ``unstructured``.

    Args:
        unstructured: The result's content blocks; may gain a text block.
        structured: The structuredContent value produced for the result.

    Returns:
        Any: The value to put on the wire, or None when the caller's era cannot carry it.
    """
    if structured is None or isinstance(structured, dict) or _caller_is_modern():
        return structured
    if not text_content_carries(unstructured, structured):
        unstructured.append(types.TextContent(type="text", text=orjson.dumps(structured).decode()))
    return None


def _tools_for_caller(tools: List["types.Tool"]) -> List["types.Tool"]:
    """Return the catalog as the caller's wire allows: a 2025-era caller may only see object output schemas.

    The 2025 wire rejects a tool whose ``outputSchema`` is not an object schema, which would break
    the whole ``tools/list``. Such a schema is omitted for that caller; its results arrive without
    ``structuredContent`` anyway, so nothing is promised that the wire cannot carry.

    Args:
        tools: The tools the gateway would advertise.

    Returns:
        List[types.Tool]: The same tools, with non-object output schemas removed for a 2025-era caller.
    """
    if _caller_is_modern():
        return tools
    return [tool.model_copy(update={"output_schema": None}) if isinstance(tool.output_schema, dict) and tool.output_schema.get("type") != "object" else tool for tool in tools]


def _truthy_is_error(result: Any) -> bool:
    """Return ``True`` when ``result`` represents an MCP error response.

    Centralises the #4202 egress check so both the local and pooled
    branches of :func:`call_tool` read ``is_error`` identically, and so
    the mitigation for MagicMock-attribute pollution in the test suite
    lives in one place. Semantics:

    - A real ``mcpgateway.common.models.ToolResult`` has ``is_error`` as a
      typed ``bool`` with default ``False``. MCP SDK ``CallToolResult``
      instances expose the same flag as camelCase ``isError``. Both must
      be recognised so error responses with declared output schemas bypass
      server-side structured-output validation.
    - A ``unittest.mock.MagicMock`` auto-materialises attributes as truthy
      ``MagicMock`` objects. ``bool(mock.is_error)`` reports ``True``
      even when the test author didn't explicitly set the attribute,
      which used to silently route success-path transport tests into the
      ``CallToolResult`` short-circuit branch. The ``is True`` identity
      check rejects that shape.
    - The identity check does silently coerce truthy non-``True`` values
      (e.g. ``1``, ``"true"``) to ``False``. That's acceptable because
      production ``ToolResult.is_error`` is typed ``bool`` and the
      failure mode of a misbehaving upstream producing a truthy non-bool
      is already caught at the ``_coerce_to_tool_result`` boundary.

    Args:
        result: Upstream tool result (ToolResult, MCP SDK CallToolResult,
            MagicMock, or any duck-typed carrier).

    Returns:
        ``True`` only when ``result.is_error`` or ``result.isError`` is
        literally ``True``.
    """
    return getattr(result, "is_error", False) is True or getattr(result, "isError", False) is True


def _reject_invalid_meta(meta_data: Optional[Dict[str, Any]]) -> None:
    """Reject request ``_meta`` that exceeds the configured limits (CWE-400).

    Args:
        meta_data: The ``_meta`` mapping extracted from the request context.

    Raises:
        MCPError: With ``INVALID_PARAMS`` (-32602) when a limit is exceeded.

    Examples:
        >>> _reject_invalid_meta(None)
        >>> _reject_invalid_meta({"a": {"b": {"c": 1}}})
        Traceback (most recent call last):
            ...
        mcp.shared.exceptions.MCPError: meta_data exceeds maximum nesting depth (2)
    """
    try:
        _validate_meta_data(meta_data)
    except ValueError as e:
        logger.info("Rejected request _meta: %s", e)
        raise MCPError(code=types.INVALID_PARAMS, message=str(e)) from e


def _is_modern_protocol(version: Optional[str]) -> bool:
    """Return whether a protocol version belongs to the modern (non-handshake) era.

    Args:
        version: The negotiated or declared protocol version, or ``None``.

    Returns:
        ``True`` for a version that is not handshake-era; ``False`` for ``None`` or a handshake-era version.

    Examples:
        >>> _is_modern_protocol("2026-07-28")
        True
        >>> _is_modern_protocol("2025-11-25")
        False
        >>> _is_modern_protocol(None)
        False
    """
    return version is not None and version not in HANDSHAKE_PROTOCOL_VERSIONS


_PROGRESS_DRAIN_TIMEOUT_SECONDS = 5.0
_PROGRESS_SEND_TIMEOUT_SECONDS = 5.0


class _ProgressRelay:
    """Forward upstream progress to a downstream session and track sends still in flight.

    The SDK client runs each upstream progress callback as a spawned task and resolves
    the result at once, and the downstream SSE sink is a rendezvous stream. A handler
    must ``drain()`` before it returns, or the SDK closes the sink and drops pending sends.

    Each send is shielded, because closing a per-call upstream ``Client`` cancels its task
    group and would abort sends still blocked on the sink. A send that hits
    ``_PROGRESS_SEND_TIMEOUT_SECONDS`` marks the relay stalled, and later updates are dropped.
    On client hang-up, a pending send can hold handler teardown for at most
    ``_PROGRESS_SEND_TIMEOUT_SECONDS``.

    Examples:
        >>> relay = _ProgressRelay(session=None)
        >>> relay._inflight
        0
    """

    def __init__(self, session: Any) -> None:
        """Capture the downstream session.

        Args:
            session: The downstream session that receives ``report_progress`` calls.
        """
        self._session = session
        self._inflight = 0
        self._idle: anyio.Event | None = None
        self._stalled = False

    async def __call__(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        """Forward one progress update to the downstream session.

        Args:
            progress: Current progress value.
            total: Optional total value.
            message: Optional human-readable status message.
        """
        if self._stalled:
            return
        idle = self._idle
        if idle is None or self._inflight == 0:
            idle = self._idle = anyio.Event()
        self._inflight += 1
        try:
            with anyio.move_on_after(_PROGRESS_SEND_TIMEOUT_SECONDS, shield=True) as scope:
                await self._session.report_progress(progress, total, message)
            if scope.cancelled_caught:
                self._stalled = True
                logger.debug("Progress relay send timed out; dropping further progress for this request")
        except Exception as exc:  # noqa: BLE001 - progress is best-effort; never fail the call over it
            logger.debug("Progress relay failed: %s", exc)
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                idle.set()

    async def drain(self, timeout: float = _PROGRESS_DRAIN_TIMEOUT_SECONDS) -> None:
        """Wait until no progress send is in flight, for at most ``timeout`` seconds.

        Args:
            timeout: Upper bound on the wait, so a stalled downstream reader never hangs the call.
        """
        # Let spawned progress callbacks that are queued but not yet started register as in flight.
        await anyio.sleep(0)
        with anyio.move_on_after(timeout) as scope:
            while self._inflight and self._idle is not None:
                await self._idle.wait()
        if scope.cancelled_caught:
            logger.debug("Progress relay drain timed out with %d sends in flight", self._inflight)


async def _drain_progress(relay: _ProgressRelay | None) -> None:
    """Drain ``relay`` when there is one.

    Args:
        relay: The relay a handler passed to its service call, or ``None``.

    Examples:
        >>> import asyncio
        >>> asyncio.run(_drain_progress(None))
    """
    if relay is not None:
        await relay.drain()


def _downstream_progress_relay(*, include_legacy: bool = False) -> _ProgressRelay | None:
    """Build a callback that forwards upstream progress to the downstream caller.

    The downstream session is captured when the relay is built, because upstream
    callbacks can run in the context of another request.

    Args:
        include_legacy: Also build the relay for handshake-era peers.

    Returns:
        The relay, or ``None`` without a request context or session, or for a legacy peer when ``include_legacy`` is false.

    Examples:
        >>> _downstream_progress_relay() is None
        True
    """
    try:
        ctx = mcp_app.request_context  # pylint: disable=no-member
    except LookupError:
        return None
    session = getattr(ctx, "session", None) if ctx else None
    if session is None:
        return None
    protocol_version = getattr(ctx, "protocol_version", None)
    if not (_is_modern_protocol(protocol_version) or include_legacy):
        return None
    return _ProgressRelay(session)


def _get_plugin_contexts_or_none() -> Tuple[Optional[GlobalContext], Optional[PluginContextTable]]:
    """Retrieves the plugin contexts recorded by the HTTP_PRE_REQUEST hooks.

    ``HttpAuthMiddleware`` stores the ``GlobalContext`` and the
    ``PluginContextTable`` produced by ``HTTP_PRE_REQUEST`` on ``request.state``
    (backed by the ASGI ``scope["state"]`` dictionary) so that later hooks can
    read state written by earlier ones. The REST handlers in
    ``mcpgateway/main.py`` forward both into the service layer; without the same
    hand-off here, ``TOOL_PRE_INVOKE``, ``PROMPT_PRE_FETCH`` and
    ``RESOURCE_PRE_FETCH`` hooks reached through ``/mcp`` always see an empty
    context.

    Reading from the ASGI scope rather than from a ``ContextVar`` mirrors path 2
    of :func:`_get_request_context_or_default` and survives the task-group
    boundaries introduced by the MCP SDK.

    Returns:
        Tuple[Optional[GlobalContext], Optional[PluginContextTable]]: The global
        context and context table left behind by the pre-request hooks, or
        ``(None, None)`` when no request context is active, the transport is not
        driven by an ASGI scope, or the plugin manager recorded nothing.

    Examples:
        >>> _get_plugin_contexts_or_none()
        (None, None)
    """
    try:
        request = mcp_app.request_context.request  # pylint: disable=no-member
    except LookupError:
        return None, None
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("Failed to resolve request context for plugin contexts: %s", exc)
        return None, None

    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None, None

    state = scope.get("state")
    if not isinstance(state, dict):
        return None, None

    global_context = state.get("plugin_global_context")
    context_table = state.get("plugin_context_table")
    # ``PluginContextTable`` is an alias for ``dict[str, PluginContext]``, so the
    # runtime check is against ``dict``.
    return (
        global_context if isinstance(global_context, GlobalContext) else None,
        context_table if isinstance(context_table, dict) else None,
    )


# Note: @mcp_app.call_tool() decorator removed in mcp v2 — handler is registered
# via mcp_app.add_request_handler() at module bottom. The v1 `validate_input=False`
# argument is also gone: v2 removed the SDK's built-in jsonschema input validation,
# so the gateway's existing tool_service.py schema validation is the only path.
async def call_tool(
    name: str, arguments: dict
) -> Union[
    types.CallToolResult,
    List[Union[types.TextContent, types.ImageContent, types.AudioContent, types.ResourceLink, types.EmbeddedResource]],
    Tuple[List[Union[types.TextContent, types.ImageContent, types.AudioContent, types.ResourceLink, types.EmbeddedResource]], Dict[str, Any]],
]:
    """
    Handles tool invocation via the MCP Server.

    Note: validate_input=False disables the MCP SDK's built-in JSON Schema validation.
    This is necessary because the SDK uses jsonschema.validate() which internally calls
    check_schema() with the default validator. Schemas using older draft features
    (e.g., Draft 4 style exclusiveMinimum: true) fail this validation. The gateway
    handles schema validation separately in tool_service.py with multi-draft support.

    This function supports the MCP protocol's tool calling with structured content validation.
    In direct_proxy mode, returns the raw CallToolResult from the remote server.
    In normal mode, converts ToolResult to CallToolResult with content normalization.

    Plugin contexts recorded by ``HTTP_PRE_REQUEST`` are read from the ASGI scope via
    :func:`_get_plugin_contexts_or_none` and forwarded to ``invoke_tool`` so that
    ``TOOL_PRE_INVOKE`` hooks share state with earlier hooks.

    Args:
        name (str): The name of the tool to invoke.
        arguments (dict): A dictionary of arguments to pass to the tool.

    Returns:
        types.CallToolResult: MCP SDK CallToolResult with content and optional structuredContent.

    Raises:
        PermissionError: If the caller lacks ``tools.execute`` permission.
        Exception: Re-raised after logging to allow MCP SDK to convert to JSON-RPC error response.

    Examples:
        >>> # Test call_tool function signature
        >>> import inspect
        >>> sig = inspect.signature(call_tool)
        >>> list(sig.parameters.keys())
        ['name', 'arguments']
        >>> sig.parameters['name'].annotation
        <class 'str'>
        >>> sig.parameters['arguments'].annotation
        <class 'dict'>
    """
    server_id, request_headers, user_context = await _get_request_context_or_default()

    meta_data = None
    mrtr_allowed = False
    inbound_input_responses = None
    inbound_request_state = None
    client_capabilities = None
    # Extract _meta from request context if available
    try:
        ctx = mcp_app.request_context  # pylint: disable=no-member
        if ctx and ctx.meta is not None:
            # MCP 2.0 RequestParamsMeta is a TypedDict (no model_dump); tolerate
            # legacy model-shaped meta for tests that inject a Pydantic object.
            meta_data = dict(ctx.meta) if isinstance(ctx.meta, dict) else ctx.meta.model_dump()
        if ctx:
            mrtr_allowed, inbound_input_responses, inbound_request_state, client_capabilities = _mrtr_intake(ctx)
    except LookupError:
        # request_context might not be active in some edge cases (e.g. tests)
        logger.debug("No active request context found")

    _reject_invalid_meta(meta_data)

    progress_relay = _downstream_progress_relay(include_legacy=True)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    if _should_enforce_streamable_rbac(user_context):
        # Layer 1: Token scope cap
        if not _check_scoped_permission(user_context, "tools.execute"):
            raise PermissionError(_ACCESS_DENIED_MSG)
        # Layer 2: RBAC check
        # Session tokens have no explicit team_id; check across all team-scoped roles.
        # Mirrors the @require_permission decorator's check_any_team fallback (rbac.py:562-576).
        has_execute_permission = await _check_streamable_permission(
            user_context=user_context,
            permission="tools.execute",
            check_any_team=_check_any_team_for_server_scoped_rbac(user_context, server_id),
        )
        if not has_execute_permission:
            raise PermissionError(_ACCESS_DENIED_MSG)

    # Check if we're in direct_proxy mode by looking for X-Context-Forge-Gateway-Id header
    gateway_id_from_header = extract_gateway_id_from_headers(request_headers)

    # If X-Context-Forge-Gateway-Id header is present, use direct proxy mode
    if gateway_id_from_header:
        try:  # Check if this gateway is in direct_proxy mode
            async with get_db() as check_db:
                gateway = check_db.execute(select(DbGateway).where(DbGateway.id == gateway_id_from_header)).scalar_one_or_none()
                if gateway and getattr(gateway, "gateway_mode", "cache") == "direct_proxy" and settings.mcpgateway_direct_proxy_enabled:
                    # SECURITY: Check gateway access before allowing direct proxy
                    if not await check_gateway_access(check_db, gateway, user_email, token_teams):
                        logger.warning("Access denied to gateway %s in direct_proxy mode for user %s", gateway_id_from_header, user_email)
                        return types.CallToolResult(content=[types.TextContent(type="text", text=f"Tool not found: {name}")], is_error=True)

                    logger.info("Using direct_proxy mode for tool '%s' via gateway %s", name, gateway_id_from_header)

                    # Use direct proxy method - returns raw CallToolResult from remote server
                    # Return it directly without any normalization
                    direct_relay = _downstream_progress_relay()
                    try:
                        return await tool_service.invoke_tool_direct(
                            gateway_id=gateway_id_from_header,
                            name=name,
                            arguments=arguments,
                            request_headers=request_headers,
                            meta_data=meta_data,
                            user_email=user_email,
                            token_teams=token_teams,
                            user_context=user_identity_var.get(),
                            progress_callback=direct_relay,
                        )
                    finally:
                        await _drain_progress(direct_relay)
        except Exception as e:
            logger.error("Direct proxy mode failed for gateway %s: %s", gateway_id_from_header, e)
            return types.CallToolResult(content=[types.TextContent(type="text", text="Direct proxy tool invocation failed")], is_error=True)

    # Normal mode: use standard tool invocation with normalization
    # Use the already-recovered user_context (works for both ContextVar and stateful session paths)
    app_user_email = (user_context.get("email") or user_context.get("sub") or "unknown") if user_context else "unknown"

    # Multi-worker session affinity: check if we should forward to another worker
    # Check both x-mcp-session-id (internal/forwarded) and mcp-session-id (client protocol header)
    mcp_session_id = None
    if request_headers:
        request_headers_lower = {k.lower(): v for k, v in request_headers.items()}
        mcp_session_id = catalog_session_id(request_headers_lower)
    if settings.mcpgateway_session_affinity_enabled and mcp_session_id:
        try:
            # First-Party
            from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache  # pylint: disable=import-outside-toplevel
            from mcpgateway.services.session_affinity import get_session_affinity  # pylint: disable=import-outside-toplevel
            from mcpgateway.services.session_affinity import SessionAffinity  # pylint: disable=import-outside-toplevel

            if not SessionAffinity.is_valid_mcp_session_id(mcp_session_id):
                logger.debug("Invalid MCP session id for Streamable HTTP tool affinity, executing locally")
                raise RuntimeError("invalid mcp session id")

            pool = get_session_affinity()

            # Register session mapping BEFORE checking forwarding (same pattern as SSE)
            # This ensures ownership is registered atomically so forward_request_to_owner() works
            try:
                cached = await tool_lookup_cache.get(name, server_id=server_id)
                if cached and cached.get("status") == "active":
                    gateway_info = cached.get("gateway")
                    if gateway_info:
                        url = gateway_info.get("url")
                        gateway_id = gateway_info.get("id", "")
                        transport_type = gateway_info.get("transport", "streamablehttp")
                        if url:
                            await pool.register_session_mapping(mcp_session_id, url, gateway_id, transport_type, user_email)
            except Exception as e:
                logger.error("Failed to pre-register session mapping for Streamable HTTP: %s", e)

            # First-Party
            from mcpgateway.auth_context import encode_internal_mcp_auth_context  # pylint: disable=import-outside-toplevel

            # Carry the verified edge identity so the owner dispatches to the trusted internal
            # endpoint without re-authenticating (OAuth / public-only survive the rpc forward).
            encoded_auth_context = encode_internal_mcp_auth_context(get_streamable_http_auth_context())
            with create_span("mcp.affinity.forward_rpc", {"mcp.session_id": mcp_session_id[:8], "mcp.tool.name": name}):
                forwarded_response = await pool.forward_request_to_owner(
                    mcp_session_id,
                    {"method": "tools/call", "params": {"name": name, "arguments": arguments, "_meta": meta_data}, "headers": dict(request_headers) if request_headers else {}},
                    encoded_auth_context,
                )
            if forwarded_response is not None:
                # Request was handled by another worker - convert response to expected format
                if "error" in forwarded_response:
                    raise Exception(forwarded_response["error"].get("message", "Forwarded request failed"))  # pylint: disable=broad-exception-raised
                result_data = forwarded_response.get("result", {})

                def _rehydrate_content_items(items: Any) -> list[types.TextContent | types.ImageContent | types.AudioContent | types.ResourceLink | types.EmbeddedResource]:
                    """Convert forwarded tool result items back to MCP content types.

                    Args:
                        items: List of content item dicts from forwarded response.

                    Returns:
                        List of validated MCP content type instances.
                    """
                    if not isinstance(items, list):
                        return []
                    converted: list[types.TextContent | types.ImageContent | types.AudioContent | types.ResourceLink | types.EmbeddedResource] = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        item_type = item.get("type")
                        try:
                            if item_type == "text":
                                converted.append(types.TextContent.model_validate(item))
                            elif item_type == "image":
                                converted.append(types.ImageContent.model_validate(item))
                            elif item_type == "audio":
                                converted.append(types.AudioContent.model_validate(item))
                            elif item_type == "resource_link":
                                converted.append(types.ResourceLink.model_validate(item))
                            elif item_type == "resource":
                                converted.append(types.EmbeddedResource.model_validate(item))
                            else:
                                converted.append(types.TextContent(type="text", text=item if isinstance(item, str) else orjson.dumps(item).decode()))
                        except Exception:
                            converted.append(types.TextContent(type="text", text=item if isinstance(item, str) else orjson.dumps(item).decode()))
                    return converted

                unstructured = _rehydrate_content_items(result_data.get("content", []))
                # Use explicit None check to preserve empty dicts (valid MCP responses)
                structured = result_data.get("structuredContent")
                if structured is None:
                    structured = result_data.get("structured_content")
                structured = _structured_for_caller(unstructured, structured)
                is_error = bool(result_data.get("isError") or result_data.get("is_error"))
                if is_error:
                    # Preserve the upstream error payload verbatim (#4202). Wrap
                    # in CallToolResult so the MCP SDK's server-side
                    # ``isinstance(results, types.CallToolResult)`` short-circuit
                    # (in ``mcp.server.lowlevel.server``) skips re-validation
                    # and doesn't clobber the message with "Output validation
                    # error: outputSchema defined but no structured output
                    # returned".
                    forwarded_meta = result_data.get("_meta")
                    return types.CallToolResult(
                        content=unstructured,
                        structured_content=structured,
                        is_error=True,
                        _meta=forwarded_meta if isinstance(forwarded_meta, dict) else None,
                    )
                # Success path: return the list/tuple shape so the MCP SDK's
                # server-side validator runs and enforces the tool's
                # outputSchema against the structured payload.
                if structured is not None:
                    return (unstructured, structured)
                return unstructured
        except RuntimeError:
            # Pool not initialized - execute locally
            pass

    # Cross-hook plugin state sharing on /mcp (issue #3879).
    plugin_global_context, plugin_context_table = _get_plugin_contexts_or_none()

    try:
        async with get_db() as db:
            # Use tool service for all tool invocations (handles direct_proxy internally)
            try:
                result = await tool_service.invoke_tool(
                    db=db,
                    name=name,
                    arguments=arguments,
                    request_headers=request_headers,
                    app_user_email=app_user_email,
                    user_email=user_email,
                    token_teams=token_teams,
                    server_id=server_id,
                    meta_data=meta_data,
                    require_model_visible=True,
                    progress_callback=progress_relay,
                    allow_input_required=mrtr_allowed,
                    input_responses=inbound_input_responses,
                    request_state=inbound_request_state,
                    plugin_global_context=plugin_global_context,
                    plugin_context_table=plugin_context_table,
                )
            finally:
                await _drain_progress(progress_relay)
            # A result may carry its data only in structuredContent; only an empty result on both counts is "no content".
            if not result or (not result.content and not isinstance(getattr(result, "structured_content", None), (dict, list, str, int, float, bool))):
                logger.warning("No content returned by tool: %s", name)
                return []

            # Normalize unstructured content to MCP SDK types, preserving metadata (annotations, _meta, size)
            # Helper to convert gateway Annotations to dict for MCP SDK compatibility
            # (mcpgateway.common.models.Annotations != mcp_types.Annotations)
            def _convert_annotations(ann: Any) -> dict[str, Any] | None:
                """Convert gateway Annotations to dict for MCP SDK compatibility.

                Args:
                    ann: Gateway Annotations object, dict, or None.

                Returns:
                    Dict representation of annotations, or None.
                """
                if ann is None:
                    return None
                if isinstance(ann, dict):
                    return ann
                if hasattr(ann, "model_dump"):
                    return ann.model_dump(by_alias=True, mode="json")
                return None

            def _convert_meta(meta: Any) -> dict[str, Any] | None:
                """Convert gateway meta to dict for MCP SDK compatibility.

                Args:
                    meta: Gateway meta object, dict, or None.

                Returns:
                    Dict representation of meta, or None.
                """
                if meta is None:
                    return None
                if isinstance(meta, dict):
                    return meta
                if hasattr(meta, "model_dump"):
                    return meta.model_dump(by_alias=True, mode="json")
                return None

            unstructured: list[types.TextContent | types.ImageContent | types.AudioContent | types.ResourceLink | types.EmbeddedResource] = []
            for content in result.content:
                if content.type == "text":
                    unstructured.append(
                        types.TextContent(
                            type="text",
                            text=content.text,
                            annotations=_convert_annotations(getattr(content, "annotations", None)),
                            _meta=_convert_meta(getattr(content, "meta", None)),
                        )
                    )
                elif content.type == "image":
                    unstructured.append(
                        types.ImageContent(
                            type="image",
                            data=content.data,
                            mime_type=content.mime_type,
                            annotations=_convert_annotations(getattr(content, "annotations", None)),
                            _meta=_convert_meta(getattr(content, "meta", None)),
                        )
                    )
                elif content.type == "audio":
                    unstructured.append(
                        types.AudioContent(
                            type="audio",
                            data=content.data,
                            mime_type=content.mime_type,
                            annotations=_convert_annotations(getattr(content, "annotations", None)),
                            _meta=_convert_meta(getattr(content, "meta", None)),
                        )
                    )
                elif content.type == "resource_link":
                    unstructured.append(
                        types.ResourceLink(
                            type="resource_link",
                            uri=content.uri,
                            name=content.name,
                            description=getattr(content, "description", None),
                            mime_type=getattr(content, "mime_type", None),
                            size=getattr(content, "size", None),
                            _meta=_convert_meta(getattr(content, "meta", None)),
                        )
                    )
                elif content.type == "resource":
                    # EmbeddedResource - pass through the model dump as the MCP SDK type requires complex nested structure
                    unstructured.append(types.EmbeddedResource.model_validate(content.model_dump(by_alias=True, mode="json")))
                else:
                    # Unknown content type - convert to text representation
                    unstructured.append(types.TextContent(type="text", text=orjson.dumps(content.model_dump(by_alias=True, mode="json")).decode()))

            # If the tool produced structured content (ToolResult.structured_content / structuredContent),
            # return a combination (unstructured, structured) so the server can validate against outputSchema.
            # The ToolService may populate structured_content (snake_case) or the model may expose
            # an alias 'structuredContent' when dumped via model_dump(by_alias=True).
            structured = None
            try:
                # Prefer attribute if present
                structured = getattr(result, "structured_content", None)
            except Exception:
                structured = None

            # Fallback to by-alias dump (in case the result is a pydantic model with alias fields)
            if structured is None:
                try:
                    dump = result.model_dump(by_alias=True) if hasattr(result, "model_dump") else {}
                    structured = dump.get("structuredContent") if isinstance(dump, dict) else None
                except Exception:
                    structured = None

            # Only JSON values travel: anything else (e.g. a stray MagicMock in tests) is dropped.
            if not isinstance(structured, (dict, list, str, int, float, bool, type(None))):
                structured = None
            structured = _structured_for_caller(unstructured, structured)

            is_error = _truthy_is_error(result)

            if is_error:
                # Preserve the upstream error payload verbatim (#4202). Wrap
                # in CallToolResult so the MCP SDK's server-side
                # ``isinstance(results, types.CallToolResult)`` short-circuit
                # (in ``mcp.server.lowlevel.server``) skips re-validation
                # and doesn't clobber the message with "Output validation
                # error: outputSchema defined but no structured output
                # returned".
                result_meta = _convert_meta(getattr(result, "meta", None))
                return types.CallToolResult(
                    content=unstructured,
                    structured_content=structured,
                    is_error=True,
                    _meta=result_meta if isinstance(result_meta, dict) else None,
                )

            # Success path: return the list/tuple shape so the MCP SDK's
            # server-side validator runs and enforces the tool's
            # outputSchema against the structured payload.
            if structured is not None:
                return (unstructured, structured)
            return unstructured
    except ToolInputRequired as e:
        # 2026 MRTR: return the upstream question to the modern client, which
        # answers and retries the call with input_responses + request_state.
        return _relay_input_required(e.result, client_capabilities, f"tool '{name}'")
    except ToolNotFoundError:
        logger.info("Unknown tool requested: %s", name)
        return types.CallToolResult(content=[types.TextContent(type="text", text=f"Unknown tool: {name}")], is_error=True)
    except ToolInvocationError as e:
        # covers tool timeouts
        logger.warning("Tool invocation failed for '%s': %s", name, e)
        return types.CallToolResult(content=[types.TextContent(type="text", text=str(e))], is_error=True)
    except PluginViolationError as e:
        logger.info("Tool invocation blocked by plugin for '%s': %s", name, e)
        return types.CallToolResult(content=[types.TextContent(type="text", text=str(e))], is_error=True)
    except Exception as e:
        logger.exception("Error calling tool '%s': %s", name, e)
        # Re-raise the exception so the MCP SDK can properly convert it to an error response
        # This ensures error details are propagated to the client instead of returning empty results
        raise


async def _resolve_request_context() -> Tuple[str, dict[str, Any], dict[str, Any]]:
    """Retrieves request context information for the current execution.

    This function resolves request context using the following precedence:

    1. Context variables (fast path). Used when the handler executes in the
       same async context as the middleware (for example, direct ASGI dispatch).
    2. ASGI scope. The middleware stores resolved context on
       ``scope[_MCPGATEWAY_CONTEXT_KEY]`` before handing off to the MCP SDK.
       Because the SDK passes the same ``scope`` dictionary through to
       ``mcp_app.request_context.request``, this survives task-group
       boundaries where ContextVars may be lost.
    3. Re-authentication fallback. Re-extracts identity from the request's
       Authorization header or cookies. This is the most expensive path and
       may produce a different context shape for anonymous callers (an empty
       dictionary instead of the middleware's canonical
       ``{"is_authenticated": False, ...}`` structure).

    Returns:
        Tuple[str, dict[str, Any], dict[str, Any]]: A tuple containing:

            - server_id: The resolved server identifier.
            - request_headers: The request headers as a dictionary.
            - user_context: The resolved user context dictionary.
    """
    # 1. Try context vars first (fast path)
    s_id = server_id_var.get()

    # Check if context vars are populated with real data (not defaults)
    # Only use ContextVars if they contain the enriched headers with session ID
    # If session ID is missing, fall through to ASGI scope (Path 2) which has enriched headers
    if s_id != "default_server_id":
        headers = request_headers_var.get()
        session_id = headers.get("x-mcp-session-id") if headers else None

        # If we have a server_id but no session ID in headers, the ContextVars were captured
        # before enrichment. Fall through to ASGI scope which has the enriched headers.
        if not session_id:
            logger.debug(
                "[CONTEXT_RESOLUTION] Path 1 skipped (no session ID) | server_id=%s | falling through to ASGI scope",
                s_id[:8] if s_id else None,
            )
            # Don't return - fall through to Path 2 (ASGI scope)
        else:
            logger.debug(
                "[CONTEXT_RESOLUTION] Path 1 (ContextVars) | server_id=%s | has_session_id=%s",
                s_id[:8] if s_id else None,
                bool(session_id),
            )
            return s_id, headers, user_context_var.get()

    # 2. Try ASGI scope context injected by handle_streamable_http()
    ctx = None
    try:
        ctx = mcp_app.request_context  # pylint: disable=no-member
        request = ctx.request
        if request:
            gw_ctx = getattr(request, "scope", {}).get(_MCPGATEWAY_CONTEXT_KEY)
            if isinstance(gw_ctx, dict):
                headers = gw_ctx.get("request_headers", {})
                session_id = headers.get("x-mcp-session-id") if headers else None
                logger.debug(
                    "[CONTEXT_RESOLUTION] Path 2 (ASGI scope) | server_id=%s | has_session_id=%s",
                    (gw_ctx.get("server_id") or s_id)[:8] if (gw_ctx.get("server_id") or s_id) else None,
                    bool(session_id),
                )
                return (
                    gw_ctx.get("server_id") or s_id,
                    headers,
                    gw_ctx.get("user_context", {}),
                )
    except LookupError:
        # Not in a request context — fall through to ContextVar defaults
        return s_id, request_headers_var.get(), user_context_var.get()
    except Exception as e:
        logger.debug("Failed to read %s from scope: %s", _MCPGATEWAY_CONTEXT_KEY, e)

    # 3. Re-authentication fallback (stateful session path)
    try:
        # Reuse ctx from the scope-reading block above (step 2) to avoid
        # a redundant mcp_app.request_context lookup.
        if ctx is None:
            ctx = mcp_app.request_context  # pylint: disable=no-member
        request = ctx.request
        if not request:
            logger.warning("No request object found in MCP context")
            return s_id, request_headers_var.get(), user_context_var.get()

        # Extract server_id from URL
        path = request.url.path
        match = _SERVER_ID_RE.search(path)
        if match:
            s_id = match.group("server_id")

        # Extract headers
        req_headers = dict(request.headers)

        # Extract and verify user context
        # Use require_auth_header_first to match streamable_http_auth token precedence:
        # configured auth header (default Authorization) > request cookies > jwt_token parameter.
        # When AUTH_HEADER_NAME is customized, the gateway token is read from that
        # header so a downstream-bound Authorization header cannot be misvalidated
        # as the gateway token.
        auth_header = get_auth_header_value(req_headers)
        cookie_token = request.cookies.get("jwt_token")

        try:
            raw_payload = await require_auth_header_first(auth_header=auth_header, jwt_token=cookie_token, request=request)
            if isinstance(raw_payload, str):  # "anonymous"
                user_ctx = {}
            elif isinstance(raw_payload, dict):
                # Normalize raw JWT payload to canonical user context shape
                # (matches streamable_http_auth normalization at lines 2155-2259)
                user_ctx = await _normalize_jwt_payload(raw_payload)
            else:
                user_ctx = {}
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("Failed to recover user context in stateful session: %s", e)
            user_ctx = {}

        return s_id, req_headers, user_ctx

    except LookupError:
        # Not in a request context
        return s_id, request_headers_var.get(), user_context_var.get()
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error recovering context in stateful session: %s", e)
        return s_id, request_headers_var.get(), user_context_var.get()


async def _get_request_context_or_default() -> Tuple[str, dict[str, Any], dict[str, Any]]:
    """Resolve the request context and remember its server scope for the modern-path adapters.

    Returns:
        Tuple[str, dict[str, Any], dict[str, Any]]: ``(server_id, request_headers, user_context)``.
    """
    server_id, request_headers, user_context = await _resolve_request_context()
    await _validate_server_oauth_context(server_id, user_context)
    _request_server_id_var.set(server_id if server_id and server_id != "default_server_id" else None)
    return server_id, request_headers, user_context


async def _resolve_jwt_user_email_for_streamable(payload: dict[str, Any]) -> str | None:
    """Resolve JWT user email for Streamable HTTP auth without treating UUID sub as email."""
    # First-Party
    from mcpgateway.auth import _get_email_by_id_sync  # pylint: disable=import-outside-toplevel
    from mcpgateway.auth_context import resolve_jwt_user_email_from_payload  # pylint: disable=import-outside-toplevel

    async def resolve_uuid_subject(user_id: str) -> str | None:
        """Resolve a UUID subject to the owning user's email."""
        return await asyncio.to_thread(_get_email_by_id_sync, user_id)

    return await resolve_jwt_user_email_from_payload(payload, uuid_email_resolver=resolve_uuid_subject)


async def _normalize_jwt_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize a raw JWT payload to the canonical user context shape.

    Converts raw JWT fields (sub, token_use, nested user.is_admin) into the
    canonical ``{email, user_id, teams, is_admin, is_authenticated, token_use}`` dict that MCP
    handlers expect.  ``user_id`` is the canonical identity; its phase-1 value equals the e-mail.
    This mirrors the normalization performed by
    ``streamable_http_auth`` so that the stateful-session fallback path in
    ``_get_request_context_or_default`` returns an identical shape.

    Args:
        payload: Raw JWT payload dict from ``require_auth_header_first``.

    Returns:
        Canonical user context dict with keys email, user_id, teams, is_admin, is_authenticated, token_use.
    """
    email = await _resolve_jwt_user_email_for_streamable(payload)
    jwt_is_admin = payload.get("is_admin", False)
    if not jwt_is_admin:
        user_info = payload.get("user", {})
        jwt_is_admin = user_info.get("is_admin", False) if isinstance(user_info, dict) else False

    # SECURITY: Check for effective admin status (DB is_admin OR RBAC platform_admin).
    # This ensures SSO-provisioned platform_admins get admin bypass on the fallback
    # stateful-session path, matching the primary _auth_jwt path behavior (issue #4070).
    db_user_is_admin = False
    auth_cache = None
    auth_context_resolved = False
    platform_admin_email = getattr(settings, "platform_admin_email", "")
    if email:
        jti = payload.get("jti")
        if settings.auth_cache_enabled:
            try:
                # First-Party
                from mcpgateway.cache.auth_cache import CachedAuthContext, get_auth_cache  # pylint: disable=import-outside-toplevel

                auth_cache = get_auth_cache()
                cached_ctx = await auth_cache.get_auth_context(email, jti)
                if cached_ctx is not None:
                    if cached_ctx.is_token_revoked:
                        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Token has been revoked")
                    cached_user = cached_ctx.user
                    if cached_user and not cached_user.get("is_active", True):
                        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Account disabled")
                    if cached_user is None and settings.require_user_in_db and email != platform_admin_email:
                        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="User not found in database")
                    if cached_user and settings.require_user_in_db:
                        # Match the primary auth path: a cached user is not proof
                        # that the database record still exists in strict mode.
                        # First-Party
                        from mcpgateway.auth import _get_user_by_email_sync  # pylint: disable=import-outside-toplevel

                        db_user = await asyncio.to_thread(_get_user_by_email_sync, email)
                        if db_user is None:
                            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="User not found in database")
                    db_user_is_admin = bool(cached_user and cached_user.get("is_admin", False))
                    auth_context_resolved = True
                elif settings.auth_cache_batch_queries:
                    # First-Party
                    from mcpgateway.auth import _get_auth_context_batched_sync  # pylint: disable=import-outside-toplevel

                    batched_ctx = await asyncio.to_thread(_get_auth_context_batched_sync, email, jti, payload)
                    if batched_ctx.get("is_token_revoked", False):
                        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Token has been revoked")
                    batched_user = batched_ctx.get("user")
                    if batched_user and not batched_user.get("is_active", True):
                        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Account disabled")
                    if batched_user is None and settings.require_user_in_db and email != platform_admin_email:
                        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="User not found in database")
                    db_user_is_admin = bool(batched_user and batched_user.get("is_admin", False))
                    auth_context_resolved = True
                    try:
                        await auth_cache.set_auth_context(
                            email,
                            jti,
                            CachedAuthContext(
                                user=batched_user,
                                personal_team_id=batched_ctx.get("personal_team_id"),
                                is_token_revoked=bool(batched_ctx.get("is_token_revoked", False)),
                            ),
                        )
                    except Exception as cache_set_error:
                        logger.debug("Failed to cache stateful-session auth context for %s: %s", email, cache_set_error)
            except HTTPException:
                raise
            except Exception as cache_error:
                logger.debug("Stateful-session auth cache lookup failed for %s: %s", email, cache_error)

        if not auth_context_resolved:
            # First-Party
            from mcpgateway.auth import _check_token_revoked_sync, _get_user_by_email_sync  # pylint: disable=import-outside-toplevel

            if jti and await asyncio.to_thread(_check_token_revoked_sync, jti):
                raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Token has been revoked")

            try:
                user_record = await asyncio.to_thread(_get_user_by_email_sync, email)
            except Exception as user_lookup_error:
                # Preserve the primary auth path's fail-open behavior when the
                # user status lookup is unavailable; JWT signature validation
                # has already succeeded.  Keep the legacy admin helper as a
                # compatibility fallback for deployments that provide it.
                logger.warning("Stateful-session user lookup failed for %s: %s", email, user_lookup_error)
                # First-Party
                from mcpgateway.utils.admin_check import is_user_admin  # pylint: disable=import-outside-toplevel

                with SessionLocal() as db:
                    db_user_is_admin = is_user_admin(db, email)
                user_record = None
            else:
                if user_record and not getattr(user_record, "is_active", True):
                    raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Account disabled")
                if user_record is None and settings.require_user_in_db and email != platform_admin_email:
                    raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="User not found in database")
                db_user_is_admin = bool(user_record and getattr(user_record, "is_admin", False))
                # Warm the auth cache so subsequent requests on this stateful
                # session avoid the DB round-trip (mirrors primary path at 5328+).
                if auth_cache is not None:
                    try:
                        # First-Party
                        from mcpgateway.cache.auth_cache import CachedAuthContext  # pylint: disable=import-outside-toplevel

                        await auth_cache.set_auth_context(
                            email,
                            jti,
                            CachedAuthContext(
                                user=(
                                    {
                                        "email": getattr(user_record, "email", email),
                                        "user_id": getattr(user_record, "email", email),  # canonical user_id, phase-1 value = e-mail
                                        "password_hash": getattr(user_record, "password_hash", ""),
                                        "full_name": getattr(user_record, "full_name", None),
                                        "is_admin": bool(getattr(user_record, "is_admin", False)),
                                        "is_active": bool(getattr(user_record, "is_active", True)),
                                        "auth_provider": getattr(user_record, "auth_provider", "local"),
                                        "password_hash_type": getattr(user_record, "password_hash_type", "argon2id"),
                                        "password_change_required": bool(getattr(user_record, "password_change_required", False)),
                                        "email_verified_at": getattr(user_record, "email_verified_at", None),
                                        "created_at": getattr(user_record, "created_at", None),
                                        "updated_at": getattr(user_record, "updated_at", None),
                                    }
                                    if user_record is not None
                                    else None
                                ),
                                personal_team_id=None,
                                is_token_revoked=False,
                            ),
                        )
                    except Exception as cache_set_error:
                        logger.debug("Failed to cache stateful-session auth context for %s: %s", email, cache_set_error)
    if email == platform_admin_email:
        db_user_is_admin = True

    effective_is_admin = db_user_is_admin or jwt_is_admin

    token_use = payload.get("token_use")
    if token_use == "session":  # nosec B105 - Not a password; token_use is a JWT claim type
        # Session token: resolve teams from DB/cache via single policy point
        # First-Party
        from mcpgateway.auth import resolve_session_teams  # pylint: disable=import-outside-toplevel

        final_teams = await resolve_session_teams(payload, email, {"is_admin": effective_is_admin})
    else:
        # API token or legacy: use embedded teams from JWT
        # First-Party
        from mcpgateway.auth import normalize_token_teams  # pylint: disable=import-outside-toplevel

        final_teams = normalize_token_teams(payload)

    # SECURITY: API/legacy team claims must still match current active memberships.
    if token_use != "session" and final_teams and email:
        # First-Party
        from mcpgateway.auth import validate_token_team_membership  # pylint: disable=import-outside-toplevel

        if not validate_token_team_membership(email, final_teams):
            raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Token invalid: User is no longer a member of the associated team")

    user_ctx: dict[str, Any] = {
        "email": email,
        "user_id": email,  # canonical user_id, phase-1 value = e-mail
        "teams": final_teams,
        "is_admin": effective_is_admin,
        "is_authenticated": True,
        "token_use": token_use,
    }
    if payload.get("exp") is not None:
        user_ctx["exp"] = payload.get("exp")
    # Extract scoped permissions from JWT for per-method enforcement
    scopes = payload.get("scopes") or {}
    scoped_perms = scopes.get("permissions") or [] if isinstance(scopes, dict) else []
    if scoped_perms:
        user_ctx["scoped_permissions"] = scoped_perms
    return user_ctx


async def list_tools() -> List[types.Tool]:
    """
    Lists all tools available to the MCP Server.

    Compatibility API. Registered MCP adapters use ``list_catalog_page()``.

    Supports two modes based on gateway's gateway_mode:
    - 'cache': Returns tools from database (default behavior)
    - 'direct_proxy': Proxies the request directly to the remote MCP server

    Returns:
        A list of Tool objects containing metadata such as name, description, and input schema.
        Logs and returns an empty list on failure.

    Raises:
        PermissionError: If the caller lacks ``tools.read`` permission.

    Examples:
        >>> # Test list_tools function signature
        >>> import inspect
        >>> sig = inspect.signature(list_tools)
        >>> list(sig.parameters.keys())
        []
        >>> sig.return_annotation
        typing.List[mcp_types._types.Tool]
    """
    server_id, request_headers, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude tools.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "tools.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    if server_id:
        try:
            async with get_db() as db:
                # Check for X-Context-Forge-Gateway-Id header first - if present, try direct proxy mode
                gateway_id = extract_gateway_id_from_headers(request_headers)

                # If X-Context-Forge-Gateway-Id is provided, check if that gateway is in direct_proxy mode
                if gateway_id:
                    gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
                    if gateway and getattr(gateway, "gateway_mode", "cache") == "direct_proxy" and settings.mcpgateway_direct_proxy_enabled:
                        # SECURITY: Check gateway access before allowing direct proxy
                        if not await check_gateway_access(db, gateway, user_email, token_teams):
                            logger.warning("Access denied to gateway %s in direct_proxy mode for user %s", gateway_id, user_email)
                            return []  # Return empty list for unauthorized access

                        # Direct proxy mode: forward request to remote MCP server
                        # Get _meta from request context if available
                        meta = None
                        try:
                            request_ctx = mcp_app.request_context
                            meta = request_ctx.meta
                            logger.info(
                                "[LIST TOOLS] Using direct_proxy mode for server %s, gateway %s (from %s header). Meta Attached: %s",
                                server_id,
                                gateway.id,
                                GATEWAY_ID_HEADER,
                                meta is not None,
                            )
                        except (LookupError, AttributeError) as e:
                            logger.debug("No request context available for _meta extraction: %s", e)

                        return await _proxy_list_tools_to_gateway(gateway, request_headers, user_context, meta)
                    if gateway:
                        logger.debug("Gateway %s found but not in direct_proxy mode (mode: %s), using cache mode", gateway_id, getattr(gateway, "gateway_mode", "cache"))
                    else:
                        logger.warning("Gateway %s specified in %s header not found", gateway_id, GATEWAY_ID_HEADER)

                # Check if server exists for cache mode
                server = db.execute(select(DbServer).where(DbServer.id == server_id)).scalar_one_or_none()
                if not server:
                    logger.warning("Server %s not found in database", server_id)
                    return []

                # Default cache mode: use database
                tools = await tool_service.list_server_tools(db, server_id, user_email=user_email, token_teams=token_teams, _request_headers=request_headers)
                return _tools_for_client(tools)
        except MCPError:
            raise
        except Exception as e:
            logger.error("Error listing tools:%s", e)
            return []
    else:
        try:
            async with get_db() as db:
                tools, _ = await tool_service.list_tools(db, include_inactive=False, limit=0, user_email=user_email, token_teams=token_teams, _request_headers=request_headers)
                return _tools_for_client(tools)
        except Exception as e:
            logger.exception("Error listing tools:%s", e)
            return []


async def list_prompts() -> List[types.Prompt]:
    """
    Lists all prompts available to the MCP Server.

    Compatibility API. Registered MCP adapters use ``list_catalog_page()``.

    Returns:
        A list of Prompt objects containing metadata such as name, description, and arguments.
        Logs and returns an empty list on failure.

    Raises:
        PermissionError: If the user context indicates insufficient permissions (e.g., missing "prompts.read" scope).

    Examples:
        >>> import inspect
        >>> sig = inspect.signature(list_prompts)
        >>> list(sig.parameters.keys())
        []
        >>> sig.return_annotation
        typing.List[mcp_types._types.Prompt]
    """
    server_id, _, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude prompts.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "prompts.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    if server_id:
        try:
            async with get_db() as db:
                prompts = await prompt_service.list_server_prompts(db, server_id, user_email=user_email, token_teams=token_teams)
                return [_to_mcp_prompt(prompt) for prompt in prompts]
        except Exception as e:
            logger.exception("Error listing Prompts:%s", e)
            return []
    else:
        try:
            async with get_db() as db:
                prompts, _ = await prompt_service.list_prompts(db, include_inactive=False, limit=0, user_email=user_email, token_teams=token_teams)
                return [_to_mcp_prompt(prompt) for prompt in prompts]
        except Exception as e:
            logger.exception("Error listing prompts:%s", e)
            return []


async def get_prompt(prompt_id: str, arguments: dict[str, str] | None = None) -> Union[types.GetPromptResult, types.InputRequiredResult]:
    """
    Retrieves a prompt by ID, optionally substituting arguments.

    Plugin contexts recorded by ``HTTP_PRE_REQUEST`` are read from the ASGI scope via
    :func:`_get_plugin_contexts_or_none` and forwarded to ``get_prompt`` so that
    ``PROMPT_PRE_FETCH`` hooks share state with earlier hooks.

    Args:
        prompt_id (str): The ID of the prompt to retrieve.
        arguments (Optional[dict[str, str]]): Optional dictionary of arguments to substitute into the prompt.

    Returns:
        GetPromptResult: Object containing the prompt messages and description
        (empty messages if the prompt rendered no content).

    Raises:
        MCPError: INVALID_PARAMS ("Unknown prompt: ...") if the prompt does not exist.
        PermissionError: If the user context indicates insufficient permissions (e.g., missing "prompts.read" scope).

    Logs exceptions if any errors occur during retrieval.

    Examples:
        >>> import inspect
        >>> sig = inspect.signature(get_prompt)
        >>> list(sig.parameters.keys())
        ['prompt_id', 'arguments']
        >>> sig.return_annotation == Union[types.GetPromptResult, types.InputRequiredResult]
        True
    """
    server_id, _, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude prompts.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "prompts.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    meta_data = None
    mrtr_allowed, input_responses, request_state, client_capabilities = False, None, None, None
    # Extract _meta and any MRTR retry fields from request context if available
    try:
        ctx = mcp_app.request_context  # pylint: disable=no-member
        if ctx and ctx.meta is not None:
            # MCP 2.0 RequestParamsMeta is a TypedDict (no model_dump); tolerate
            # legacy model-shaped meta for tests that inject a Pydantic object.
            meta_data = dict(ctx.meta) if isinstance(ctx.meta, dict) else ctx.meta.model_dump()
        mrtr_allowed, input_responses, request_state, client_capabilities = _mrtr_intake(ctx)
    except LookupError:
        # request_context might not be active in some edge cases (e.g. tests)
        logger.debug("No active request context found")

    _reject_invalid_meta(meta_data)

    # Cross-hook plugin state sharing on /mcp (issue #3879).
    plugin_global_context, plugin_context_table = _get_plugin_contexts_or_none()

    try:
        async with get_db() as db:
            progress_relay = _downstream_progress_relay()
            try:
                result = await prompt_service.get_prompt(
                    db=db,
                    prompt_id=prompt_id,
                    arguments=arguments,
                    user=user_email,
                    server_id=server_id,
                    token_teams=token_teams,
                    _meta_data=meta_data,
                    progress_callback=progress_relay,
                    plugin_global_context=plugin_global_context,
                    plugin_context_table=plugin_context_table,
                    input_responses=input_responses,
                    request_state=request_state,
                )
            except PromptInputRequired as e:
                # 2026 MRTR: a modern client answers and retries with inputResponses + requestState.
                if not mrtr_allowed:
                    raise MCPError(code=types.INTERNAL_ERROR, message="Elicitation not supported") from e
                return _relay_input_required(e.result, client_capabilities, f"prompt '{prompt_id}'")
            except PromptNotFoundError as e:
                logger.info("Unknown prompt requested: %s", prompt_id)
                raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown prompt: {prompt_id}") from e
            except PromptValidationError as e:
                logger.info("Prompt %s refused the arguments: %s", prompt_id, e)
                raise MCPError(code=types.INVALID_PARAMS, message=str(e)) from e
            except PromptUpstreamError as e:
                logger.info("Upstream answered prompt %s with JSON-RPC error %s", prompt_id, e.code)
                raise MCPError(code=_relayed_upstream_code(e.code), message=str(e), data=e.data) from e
            finally:
                await _drain_progress(progress_relay)
            if not result or not result.messages:
                logger.warning("No content returned by prompt: %s", prompt_id)
                return types.GetPromptResult(messages=[])
            message_dicts = [message.model_dump() for message in result.messages]
            return types.GetPromptResult(messages=message_dicts, description=result.description)
    except MCPError:
        raise
    except Exception as e:
        logger.exception("Error getting prompt '%s': %s", prompt_id, e)
        # Re-raise so the SDK converts it to a proper error response.
        raise


async def list_resources() -> List[types.Resource]:
    """
    Lists all resources available to the MCP Server.

    Compatibility API. Registered MCP adapters use ``list_catalog_page()``.

    Returns:
        A list of Resource objects containing metadata such as uri, name, description, and mimeType.
        Logs and returns an empty list on failure.

    Raises:
        PermissionError: If the user context indicates insufficient permissions (e.g., missing "resources.read" scope).

    Examples:
        >>> import inspect
        >>> sig = inspect.signature(list_resources)
        >>> list(sig.parameters.keys())
        []
        >>> sig.return_annotation
        typing.List[mcp_types._types.Resource]
    """
    server_id, request_headers, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude resources.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "resources.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    if server_id:
        try:
            async with get_db() as db:
                # Check for X-Context-Forge-Gateway-Id header first for direct proxy mode
                gateway_id = extract_gateway_id_from_headers(request_headers)

                # If X-Context-Forge-Gateway-Id is provided, check if that gateway is in direct_proxy mode
                if gateway_id:
                    gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
                    if gateway and gateway.gateway_mode == "direct_proxy" and settings.mcpgateway_direct_proxy_enabled:
                        # SECURITY: Check gateway access before allowing direct proxy
                        if not await check_gateway_access(db, gateway, user_email, token_teams):
                            logger.warning("Access denied to gateway %s in direct_proxy mode for user %s", gateway_id, user_email)
                            return []  # Return empty list for unauthorized access

                        # Direct proxy mode: forward request to remote MCP server
                        # Get _meta from request context if available
                        meta = None
                        try:
                            request_ctx = mcp_app.request_context
                            meta = request_ctx.meta
                            logger.info(
                                "[LIST RESOURCES] Using direct_proxy mode for server %s, gateway %s (from %s header). Meta Attached: %s",
                                server_id,
                                gateway.id,
                                GATEWAY_ID_HEADER,
                                meta is not None,
                            )
                        except (LookupError, AttributeError) as e:
                            logger.debug("No request context available for _meta extraction: %s", e)

                        return await _proxy_list_resources_to_gateway(gateway, request_headers, user_context, meta)
                    if gateway:
                        logger.debug("Gateway %s found but not in direct_proxy mode (mode: %s), using cache mode", gateway_id, gateway.gateway_mode)
                    else:
                        logger.warning("Gateway %s specified in %s header not found", gateway_id, GATEWAY_ID_HEADER)

                # Default cache mode: use database
                resources = await resource_service.list_server_resources(db, server_id, user_email=user_email, token_teams=token_teams)
                return [_to_mcp_resource(resource) for resource in resources]
        except MCPError:
            raise
        except Exception as e:
            logger.exception("Error listing Resources:%s", e)
            return []
    else:
        try:
            async with get_db() as db:
                resources, _ = await resource_service.list_resources(db, include_inactive=False, limit=0, user_email=user_email, token_teams=token_teams)
                return [_to_mcp_resource(resource) for resource in resources]
        except Exception as e:
            logger.exception("Error listing resources:%s", e)
            return []


async def read_resource(resource_uri: str) -> Union[str, bytes, List[Any], types.InputRequiredResult]:
    """
    Reads the content of a resource specified by its URI.

    Plugin contexts recorded by ``HTTP_PRE_REQUEST`` are read from the ASGI scope via
    :func:`_get_plugin_contexts_or_none` and forwarded to ``read_resource`` so that
    ``RESOURCE_PRE_FETCH`` hooks share state with earlier hooks. The direct-proxy
    branch bypasses the gateway-side resource hooks and is unaffected.

    Args:
        resource_uri (str): The URI of the resource to read.

    Returns:
        Union[str, bytes, List[Any]]: The resource content — bare text/bytes,
        or a list of MCP resource-contents models (with mimeType and MCP Apps
        ``_meta`` projection) for rich results.
        Returns empty string only for an existing resource with no content.

    Raises:
        MCPError: INVALID_PARAMS ("Unknown resource: ...") if the resource does not exist.
        PermissionError: If the user does not have the required permissions to read resources.

    Logs exceptions if any errors occur during reading.

    Examples:
        >>> import inspect
        >>> sig = inspect.signature(read_resource)
        >>> list(sig.parameters.keys())
        ['resource_uri']
        >>> sig.return_annotation == Union[str, bytes, List[Any], types.InputRequiredResult]
        True
    """
    upstream_read_cache_var.set(None)  # only an upstream read made during this call may set it
    server_id, request_headers, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude resources.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "resources.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    meta_data = None
    mrtr_allowed, input_responses, request_state, client_capabilities = False, None, None, None
    # Extract _meta and any MRTR retry fields from request context if available
    try:
        ctx = mcp_app.request_context  # pylint: disable=no-member
        if ctx and ctx.meta is not None:
            # MCP 2.0 RequestParamsMeta is a TypedDict (no model_dump); tolerate
            # legacy model-shaped meta for tests that inject a Pydantic object.
            meta_data = dict(ctx.meta) if isinstance(ctx.meta, dict) else ctx.meta.model_dump()
        mrtr_allowed, input_responses, request_state, client_capabilities = _mrtr_intake(ctx)
    except LookupError:
        # request_context might not be active in some edge cases (e.g. tests)
        logger.debug("No active request context found")

    _reject_invalid_meta(meta_data)

    # Cross-hook plugin state sharing on /mcp (issue #3879).
    plugin_global_context, plugin_context_table = _get_plugin_contexts_or_none()

    try:
        async with get_db() as db:
            # Check for X-Context-Forge-Gateway-Id header first for direct proxy mode
            gateway_id = extract_gateway_id_from_headers(request_headers)

            # If X-Context-Forge-Gateway-Id is provided, check if that gateway is in direct_proxy mode
            if gateway_id:
                gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
                if gateway and gateway.gateway_mode == "direct_proxy" and settings.mcpgateway_direct_proxy_enabled:
                    # SECURITY: Check gateway access before allowing direct proxy
                    if not await check_gateway_access(db, gateway, user_email, token_teams):
                        logger.warning("Access denied to gateway %s in direct_proxy mode for user %s", gateway_id, user_email)
                        return ""

                    # Direct proxy mode: forward request to remote MCP server
                    # SECURITY: CWE-532 protection - Log only meta_data key names, NEVER values
                    # Metadata may contain PII, authentication tokens, or sensitive context that
                    # MUST NOT be written to logs. This is a critical security control.
                    logger.debug(
                        "Using direct_proxy mode for resources/read %s, server %s, gateway %s (from %s header), forwarding _meta keys: %s",
                        resource_uri,
                        server_id,
                        gateway.id,
                        GATEWAY_ID_HEADER,
                        sorted(meta_data.keys()) if meta_data else None,
                    )
                    contents = await _proxy_read_resource_to_gateway(gateway, str(resource_uri), user_context, meta_data, input_responses, request_state)
                    if contents:
                        # Return first content (text or blob)
                        return _to_mcp_resource_contents(contents[0], fallback_uri=str(resource_uri))
                    return ""
                if gateway:
                    logger.debug("Gateway %s found but not in direct_proxy mode (mode: %s), using cache mode", gateway_id, gateway.gateway_mode)
                else:
                    logger.warning("Gateway %s specified in %s header not found", gateway_id, GATEWAY_ID_HEADER)

            # Default cache mode: use database
            progress_relay = _downstream_progress_relay()
            try:
                result = await resource_service.read_resource(
                    db=db,
                    resource_uri=str(resource_uri),
                    user=user_email,
                    server_id=server_id,
                    token_teams=token_teams,
                    meta_data=meta_data,
                    request_headers=request_headers,
                    progress_callback=progress_relay,
                    plugin_global_context=plugin_global_context,
                    plugin_context_table=plugin_context_table,
                    input_responses=input_responses,
                    request_state=request_state,
                )
            except ResourceNotFoundError as e:
                logger.info("Unknown resource requested: %s", resource_uri)
                raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown resource: {resource_uri}") from e
            except ResourceUpstreamError as e:
                logger.info("Upstream answered resource %s with JSON-RPC error %s", resource_uri, e.code)
                raise MCPError(code=_relayed_upstream_code(e.code), message=str(e), data=e.data) from e
            except ValueError as e:
                if str(e) != "Resource has no content":
                    raise
                # The resource cache content is empty
                logger.warning("Resource %s has no cached content; returning empty", resource_uri)
                return ""
            finally:
                await _drain_progress(progress_relay)

            # Return blob content if available (binary resources)
            if result and getattr(result, "blob", None) is not None:
                return _to_mcp_resource_contents(result, fallback_uri=str(resource_uri))

            # Return text content if available (text resources)
            if result and getattr(result, "text", None):
                return _to_mcp_resource_contents(result, fallback_uri=str(resource_uri))

            # No content found: an existing resource with genuinely empty
            logger.warning("No content returned by resource: %s", resource_uri)
            return ""
    except ResourceInputRequired as e:
        # 2026 MRTR: a modern client answers and retries with inputResponses + requestState.
        if not mrtr_allowed:
            raise MCPError(code=types.INTERNAL_ERROR, message="Elicitation not supported") from e
        return _relay_input_required(e.result, client_capabilities, f"resource '{resource_uri}'")
    except MCPError:
        raise
    except Exception as e:
        logger.exception("Error reading resource '%s': %s", resource_uri, e)
        # Re-raise so the SDK converts it to a proper error response.
        raise


async def list_resource_templates() -> List[Dict[str, Any]]:
    """
    Lists all resource templates available to the MCP Server.

    Compatibility API. Registered MCP adapters use ``list_catalog_page()``.

    Returns:
        List[types.ResourceTemplate]: A list of resource templates with their URIs and metadata.

    Raises:
        PermissionError: If the caller lacks ``resources.read`` permission.

    Examples:
        >>> import inspect
        >>> sig = inspect.signature(list_resource_templates)
        >>> list(sig.parameters.keys())
        []
        >>> sig.return_annotation.__origin__.__name__
        'list'
    """
    # Extract filtering parameters from user context (same pattern as list_resources)
    server_id, _, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude resources.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "resources.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)

    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    # Extract Layer-1 visibility filter from user context
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    try:
        async with get_db() as db:
            try:
                resource_templates = await resource_service.list_resource_templates(
                    db,
                    user_email=user_email,
                    token_teams=token_teams,
                    server_id=server_id,
                )
                return [template.model_dump(by_alias=True) for template in resource_templates]
            except Exception as e:
                logger.exception("Error listing resource templates: %s", e)
                return []
    except Exception as e:
        logger.exception("Error listing resource templates: %s", e)
        return []


async def set_logging_level(_ctx: Any, params: "types.SetLevelRequestParams") -> types.EmptyResult:
    """
    Sets the logging level for the MCP Server.

    Args:
        _ctx: ServerRequestContext supplied by the mcp 2.x runner. Unused here —
            the gateway's request context is resolved via
            ``_get_request_context_or_default()`` from ContextVars / ASGI scope.
        params (types.SetLevelRequestParams): Wraps the desired logging level
            (debug, info, notice, warning, error, critical, alert, emergency).

    Returns:
        types.EmptyResult: An empty result indicating success.

    Examples:
        >>> import inspect
        >>> sig = inspect.signature(set_logging_level)
        >>> list(sig.parameters.keys())
        ['_ctx', 'params']

    Raises:
        PermissionError: If the user does not have permission to set the logging level.
    """
    level = params.level
    server_id, _, user_context = await _get_request_context_or_default()

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    if _should_enforce_streamable_rbac(user_context):
        # Layer 1: Token scope cap
        if not _check_scoped_permission(user_context, "admin.system_config"):
            raise PermissionError(_ACCESS_DENIED_MSG)
        # Layer 2: RBAC check
        has_permission = await _check_streamable_permission(
            user_context=user_context,
            permission="admin.system_config",
            check_any_team=_check_any_team_for_server_scoped_rbac(user_context, server_id),
        )
        if not has_permission:
            raise PermissionError(_ACCESS_DENIED_MSG)

    try:
        # Convert MCP logging level to our LogLevel enum
        level_map = {
            "debug": LogLevel.DEBUG,
            "info": LogLevel.INFO,
            "notice": LogLevel.INFO,
            "warning": LogLevel.WARNING,
            "error": LogLevel.ERROR,
            "critical": LogLevel.CRITICAL,
            "alert": LogLevel.CRITICAL,
            "emergency": LogLevel.CRITICAL,
        }
        log_level = level_map.get(level.lower(), LogLevel.INFO)
        await logging_service.set_level(log_level)
        return types.EmptyResult()
    except PermissionError:
        raise
    except Exception as e:
        logger.exception("Error setting logging level: %s", e)
        return types.EmptyResult()


async def complete(
    ref: Union[types.PromptReference, types.ResourceTemplateReference],
    argument: types.CompleteRequest,
    context: Optional[types.CompletionContext] = None,
    meta: Optional[types.RequestParamsMeta] = None,
) -> types.CompleteResult:
    """
    Provides argument completion suggestions for prompts or resources.

    Args:
        ref: A reference to a prompt or a resource template. Can be either
            `types.PromptReference` or `types.ResourceTemplateReference`.
        argument: The completion request specifying the input text and
            position for which completion suggestions should be generated.
        context: Optional contextual information for the completion request,
            such as user, environment, or invocation metadata.
        meta: Optional MCP request metadata.

    Returns:
        types.CompleteResult: A normalized completion result containing
        completion values, metadata (total, hasMore), and any additional
        MCP-compliant completion fields.

    Raises:
        PermissionError: If the caller lacks ``tools.read`` permission.
        Exception: If completion handling fails internally. The method
            logs the exception and returns an empty completion structure.
    """
    # Derive caller visibility scope from the current request context.
    server_id, _, user_context = await _get_request_context_or_default()

    # Token scope cap: deny early if scoped permissions exclude tools.read
    if _should_enforce_streamable_rbac(user_context):
        if not _check_scoped_permission(user_context, "tools.read"):
            raise PermissionError(_ACCESS_DENIED_MSG)
        has_permission = await _check_streamable_permission(
            user_context=user_context,
            permission="tools.read",
            check_any_team=_check_any_team_for_server_scoped_rbac(user_context, server_id),
        )
        if not has_permission:
            raise PermissionError(_ACCESS_DENIED_MSG)

    # Enforce per-server OAuth requirement in permissive mode (defense-in-depth).
    # When mcp_require_auth=True, the middleware already guarantees authentication.
    # Note: OAuthEnforcementUnavailableError is intentionally uncaught here —
    # the middleware (streamable_http_auth) catches it and returns 503.  If the
    # middleware is somehow bypassed, an uncaught 500 is acceptable and will be
    # logged by the ASGI server.
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)

    try:
        # First-Party
        from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

        # Extract Layer-1 visibility filter from user context
        user_email, token_teams = get_scoped_visibility_from_user_context(user_context)

        async with get_db() as db:
            params = {
                "ref": ref.model_dump() if hasattr(ref, "model_dump") else ref,
                "argument": argument.model_dump() if hasattr(argument, "model_dump") else argument,
                "context": context.model_dump() if hasattr(context, "model_dump") else context,
            }
            if meta is not None:
                params["_meta"] = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else meta

            progress_relay = _downstream_progress_relay()
            try:
                result = await completion_service.handle_completion(
                    db,
                    params,
                    user_email=user_email,
                    token_teams=token_teams,
                    progress_callback=progress_relay,
                    server_id=None if server_id == "default_server_id" else server_id,
                )
            finally:
                await _drain_progress(progress_relay)

            # ✅ Normalize the result for MCP
            if isinstance(result, dict):
                completion_data = result.get("completion", result)
                return types.CompleteResult(completion=types.Completion(**completion_data))

            if hasattr(result, "completion"):
                completion_obj = result.completion

                # If completion itself is a dict
                if isinstance(completion_obj, dict):
                    return types.CompleteResult(completion=types.Completion(**completion_obj))

                # If completion is another CompleteResult (nested)
                if hasattr(completion_obj, "completion"):
                    inner_completion = completion_obj.completion.model_dump() if hasattr(completion_obj.completion, "model_dump") else completion_obj.completion
                    return types.CompleteResult(completion=types.Completion(**inner_completion))

                # If completion is already a Completion model
                if isinstance(completion_obj, types.Completion):
                    return types.CompleteResult(completion=completion_obj)

                # If it's another Pydantic model (e.g., mcpgateway.models.Completion)
                if hasattr(completion_obj, "model_dump"):
                    return types.CompleteResult(completion=types.Completion(**completion_obj.model_dump()))

            # If result itself is already a types.Completion
            if isinstance(result, types.Completion):
                return types.CompleteResult(completion=result)

            # Fallback: return empty completion
            return types.CompleteResult(completion=types.Completion(values=[], total=0, hasMore=False))

    except CompletionError as e:
        # Surface as an MCPError instead of a silently-empty CompleteResult,
        # matching the JSON-RPC code #6629 requires (spec §8.5). This is a
        # deliberate behavior change: today this path fails open (the caller
        # gets a *successful* empty completion) — a federated-forwarding
        # failure is now visible as a proper JSON-RPC error instead.
        raise MCPError(code=completion_error_code(e), message=str(e)) from e
    except Exception as e:
        logger.exception("Error handling completion: %s", e)
        return types.CompleteResult(completion=types.Completion(values=[], total=0, hasMore=False))


# ============================================================================
# mcp v1 → v2 handler adapters (thin compatibility layer)
# ============================================================================
# The handler functions above are kept in their v1 shape: bare returns
# (``List[Tool]``, ``Union[str, bytes]``, etc.) and internal ``mcp_app
# .request_context`` access. The adapters below wrap each into the v2
# ``(ctx, params)`` shape required by ``Server.add_request_handler``:
#
#   1. The v2 ``ctx`` is stashed on a ContextVar before the v1 handler runs,
#      and a property shim on the ``Server`` class makes ``mcp_app
#      .request_context`` keep returning the live ctx so existing handler
#      bodies (and helpers like ``_get_request_context_or_default``) work
#      unchanged.
#   2. v1 return values are wrapped in the matching v2 result types
#      (``ListToolsResult``, ``CallToolResult``, ``ReadResourceResult``,
#      ...).
#
# This is intentionally less invasive than rewriting each handler body.
# Future work: inline the v2 ``(ctx, params)`` signatures into the handlers
# themselves and delete these adapters + the property shim.
# ============================================================================

_v2_request_ctx: "contextvars.ContextVar[Any]" = contextvars.ContextVar(
    "_mcpgateway_v2_request_ctx",
    default=None,
)


def _get_v2_ctx() -> Any:
    """Return the ServerRequestContext set by the active adapter (or None)."""
    return _v2_request_ctx.get()


# Inject ``request_context`` property on the v2 Server class so v1 handler
# bodies' ``mcp_app.request_context`` access continues to work. v2 ``Server``
# does not define this property natively.
if not hasattr(type(mcp_app), "request_context"):
    type(mcp_app).request_context = property(lambda _self: _get_v2_ctx())  # type: ignore[attr-defined]


def _upstream_refresh_seconds(override: Optional[int]) -> int:
    """Seconds between re-syncs of an upstream: its own interval (or the global default), never faster than the health-check interval that drives refreshes.

    Args:
        override: The upstream's ``refresh_interval_seconds``, or None.

    Returns:
        int: Seconds.
    """
    interval = override if override is not None else settings.gateway_auto_refresh_interval
    return max(int(settings.health_check_interval), int(interval))


async def _catalog_ttl_ms(server_id: Optional[str]) -> int:
    """``ttlMs`` for a list: the shortest refresh interval among the upstreams feeding it (the global default when unscoped).

    Args:
        server_id: The virtual server the request is scoped to, or None.

    Returns:
        int: Milliseconds.
    """
    if server_id:
        try:
            # One statement: the distinct refresh intervals of every upstream behind the
            # server's tools, resources and prompts, through the association tables; no
            # tool/resource/prompt objects are loaded.
            upstream_ids = union(
                select(DbTool.gateway_id).join(server_tool_association, server_tool_association.c.tool_id == DbTool.id).where(server_tool_association.c.server_id == server_id),
                select(DbResource.gateway_id).join(server_resource_association, server_resource_association.c.resource_id == DbResource.id).where(server_resource_association.c.server_id == server_id),
                select(DbPrompt.gateway_id).join(server_prompt_association, server_prompt_association.c.prompt_id == DbPrompt.id).where(server_prompt_association.c.server_id == server_id),
            )
            async with get_db() as db:
                intervals = db.execute(select(DbGateway.refresh_interval_seconds).distinct().where(DbGateway.id.in_(upstream_ids))).scalars().all()
            if intervals:
                return min(_upstream_refresh_seconds(interval) for interval in intervals) * 1000
        except Exception:  # noqa: BLE001 — the TTL is advisory; never fail a list over it
            # Nothing verifiable about the catalog's freshness: tell the client not to cache.
            logger.warning("Could not derive the catalog TTL for server %s; answering ttlMs=0", server_id, exc_info=True)
            return 0
    return _upstream_refresh_seconds(None) * 1000


async def _instructions_for_server(server_id: Optional[str], user_email: Optional[str] = None, token_teams: Optional[List[str]] = ()) -> Optional[str]:
    """``instructions`` text for a handshake answer: the virtual server's own text, or the default text when unscoped.

    ``user_email`` and ``token_teams`` are forwarded to the resolver so that it can enforce
    per-server visibility (CWE-639 / CWE-200).  Pass them from the authenticated request
    context; omit them only when no server is scoped (returns the default text directly).

    Args:
        server_id: The virtual server the request is scoped to, or None.
        user_email: Email of the authenticated caller.
        token_teams: Team IDs from the caller's token. ``None`` is admin bypass; the default is public-only.

    Returns:
        Optional[str]: The text to send, or None when the answer carries no ``instructions``.
    """
    if not server_id:
        return DEFAULT_SERVER_INSTRUCTIONS
    # First-Party
    from mcpgateway.services.server_service import server_service as _server_svc  # pylint: disable=import-outside-toplevel,no-name-in-module

    instructions: Optional[str] = await _server_svc.resolve_instructions(server_id, user_email=user_email, token_teams=token_teams)
    return instructions


async def _legacy_initialize_instructions(ctx: Any, call_next: Any) -> Any:
    """Server middleware: put the virtual server's ``instructions`` on a legacy ``initialize`` answer.

    The SDK builds the ``initialize`` answer from one shared set of options, so the text cannot
    differ per virtual server there. This middleware replaces it after the SDK built the answer.
    It makes no request to the client, because ``initialize`` runs inline.

    Args:
        ctx: SDK request context.
        call_next: Next step of the middleware chain.

    Returns:
        The result of the chain, with the resolved ``instructions`` for an ``initialize`` request.
    """
    result = await call_next(ctx)
    if ctx.method != "initialize" or not isinstance(result, dict):
        return result
    token = _v2_request_ctx.set(ctx)
    try:
        _, _, user_context = await _get_request_context_or_default()
        # First-Party
        from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

        user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
        instructions = await _instructions_for_server(_request_server_id_var.get(), user_email=user_email, token_teams=token_teams)
    finally:
        _v2_request_ctx.reset(token)
    result = dict(result)
    if instructions:
        result["instructions"] = instructions
    else:
        result.pop("instructions", None)
    return result


async def _adapt_discover_with_ttl_cache_scope(ctx: Any, params: Any = None) -> "types.DiscoverResult":
    """``server/discover`` with the cache directive set: the SDK's default answer plus ttlMs (catalog TTL) and cacheScope=private.

    Args:
        ctx: SDK request context.
        params: Request params (unused by the default handler).

    Returns:
        types.DiscoverResult: The SDK's discover result carrying the cache directive.
    """
    token = _v2_request_ctx.set(ctx)
    try:
        # Resolve the request like the list handlers do, so a discover aimed at a
        # virtual server gets that server's TTL rather than the global default.
        _, _, user_context = await _get_request_context_or_default()
        # First-Party
        from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

        user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
        result = await mcp_app._handle_discover(ctx, params)  # pylint: disable=protected-access  # the SDK's documented default, overridden here only to add the directive
        result.ttl_ms = await _catalog_ttl_ms(_request_server_id_var.get())
        result.cache_scope = "private"
        result.instructions = await _instructions_for_server(_request_server_id_var.get(), user_email=user_email, token_teams=token_teams)
        return result
    finally:
        _v2_request_ctx.reset(token)


LIST_PERMISSIONS: dict[str, str] = {
    "tools/list": "tools.read",
    "prompts/list": "prompts.read",
    "resources/list": "resources.read",
    "resources/templates/list": "resources.read",
}


async def _resolve_catalog_scope() -> tuple[Optional[str], dict[str, Any], dict[str, Any]]:
    """Resolve the caller's catalog scope and enforce per-server OAuth once.

    Returns:
        ``(server_id, request_headers, user_context)`` for the current request.

    Raises:
        OAuthRequiredError: If ``MCP_REQUIRE_AUTH=false`` and an unauthenticated caller targets an ``oauth_enabled`` server.
    """
    server_id, headers, user_context = await _get_request_context_or_default()
    if not settings.mcp_require_auth:
        await _check_server_oauth_enforcement(server_id, user_context)
    return server_id, headers, user_context


def _token_allows_catalog_read(user_context: dict[str, Any], permission: str) -> bool:
    """Apply the token-scope ceiling shared by the catalog ``*/list`` handlers and ``subscriptions/listen``.

    This is a Layer-1 check only. An empty token scope sets no ceiling.
    Neither path runs a per-method Layer-2 RBAC check for ``tools.read``,
    ``prompts.read`` or ``resources.read``. The server-scoped route checks
    only ``servers.use`` at entry. So the listen gate equals the ``*/list`` gate.

    Args:
        user_context: Request user context.
        permission: The list permission, a value of ``LIST_PERMISSIONS``.

    Returns:
        bool: True when the token scope permits the read.

    Examples:
        >>> _token_allows_catalog_read({"is_authenticated": True, "scoped_permissions": ["tools.read"]}, "prompts.read")
        False
        >>> _token_allows_catalog_read({"is_authenticated": True, "scoped_permissions": []}, "prompts.read")
        True
        >>> _token_allows_catalog_read({}, "tools.read")
        True
    """
    return not _should_enforce_streamable_rbac(user_context) or _check_scoped_permission(user_context, permission)


async def _list_catalog_page(method: str, params: Any) -> dict[str, Any]:
    """Authorize and serve one MCP catalog page.

    Args:
        method: MCP list method.
        params: SDK pagination parameters.

    Returns:
        A bounded MCP list result.

    Raises:
        PermissionError: If the token excludes the list permission.
        MCPError: If pagination fails.
    """
    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

    server_id, headers, user_context = await _resolve_catalog_scope()
    if not _token_allows_catalog_read(user_context, LIST_PERMISSIONS[method]):
        raise PermissionError(_ACCESS_DENIED_MSG)
    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
    meta = getattr(params, "meta", None) if params is not None else None
    try:
        async with get_db() as db:
            payload = await list_catalog_page(
                db,
                method,
                cursor=getattr(params, "cursor", None),
                server_id=server_id,
                user_email=user_email,
                token_teams=token_teams,
                request_headers=headers,
                meta=meta,
                model_items=True,
            )
            db.commit()
            return payload
    except JSONRPCError as exc:
        raise MCPError(code=exc.code, message=exc.message) from exc


async def _adapt_list_tools(ctx: Any, _params: Any = None) -> "types.ListToolsResult":
    """Serve one paginated tools/list result through the v2 handler."""
    token = _v2_request_ctx.set(ctx)
    try:
        payload = await _list_catalog_page("tools/list", _params)
        result = types.ListToolsResult(**payload, ttl_ms=await _catalog_ttl_ms(_request_server_id_var.get()), cache_scope="private")
        result.tools = _tools_for_caller(result.tools)
        return result
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_call_tool(ctx: Any, params: Any) -> "types.CallToolResult":
    """v2 (ctx, params) -> v1 call_tool(name, arguments) -> CallToolResult.

    v1 call_tool may return ``CallToolResult`` directly, a ``(content, structured)``
    tuple, or a bare content list — handle each shape.
    """
    token = _v2_request_ctx.set(ctx)
    try:
        result = await call_tool(params.name, params.arguments or {})
        if isinstance(result, types.InputRequiredResult):
            return result
        if isinstance(result, types.CallToolResult):
            return result
        if isinstance(result, tuple) and len(result) == 2:
            content, structured = result
            return types.CallToolResult(content=list(content), structured_content=structured)
        if isinstance(result, list):
            return types.CallToolResult(content=result)
        return types.CallToolResult(content=[result] if result is not None else [])
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_list_prompts(ctx: Any, _params: Any = None) -> "types.ListPromptsResult":
    """Serve one paginated prompts/list result through the v2 handler."""
    token = _v2_request_ctx.set(ctx)
    try:
        payload = await _list_catalog_page("prompts/list", _params)
        return types.ListPromptsResult(**payload, ttl_ms=await _catalog_ttl_ms(_request_server_id_var.get()), cache_scope="private")
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_get_prompt(ctx: Any, params: Any) -> "types.GetPromptResult | types.InputRequiredResult":
    """v2 (ctx, params) -> v1 get_prompt(prompt_id, arguments) -> GetPromptResult."""
    token = _v2_request_ctx.set(ctx)
    try:
        # Over MCP a call without arguments still asks for a rendered prompt, so required arguments are checked.
        return await get_prompt(params.name, params.arguments or {})
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_list_resources(ctx: Any, _params: Any = None) -> "types.ListResourcesResult":
    """Serve one paginated resources/list result through the v2 handler."""
    token = _v2_request_ctx.set(ctx)
    try:
        payload = await _list_catalog_page("resources/list", _params)
        return types.ListResourcesResult(**payload, ttl_ms=await _catalog_ttl_ms(_request_server_id_var.get()), cache_scope="private")
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_read_resource(ctx: Any, params: Any) -> "types.ReadResourceResult | types.InputRequiredResult":
    """v2 (ctx, params) -> v1 read_resource(uri) -> ReadResourceResult.

    v1 returns ``Union[str, bytes, List[contents]]``; a contents list (from
    ``_to_mcp_resource_contents``) passes through unchanged, while bare
    str/bytes are wrapped into TextResourceContents or BlobResourceContents.
    """
    token = _v2_request_ctx.set(ctx)
    try:
        uri = str(params.uri)
        result = await read_resource(uri)
        if isinstance(result, types.InputRequiredResult):
            # 2026 MRTR: the upstream's question goes to the client untouched.
            return result
        # Relay the upstream's cache directive when an upstream was read; content served
        # from the DB gets the SDK defaults (ttlMs 0) with the scope set explicitly.
        upstream_cache_directive = upstream_read_cache_var.get() or {}
        cache = {"ttl_ms": upstream_cache_directive.get("ttl_ms", 0), "cache_scope": upstream_cache_directive.get("cache_scope", "private")}
        if isinstance(result, list):
            return types.ReadResourceResult(contents=result, **cache)
        if isinstance(result, bytes):
            return types.ReadResourceResult(
                contents=[
                    types.BlobResourceContents(
                        uri=uri,
                        blob=base64.b64encode(result).decode("utf-8"),
                    )
                ],
                **cache,
            )
        return types.ReadResourceResult(contents=[types.TextResourceContents(uri=uri, text=str(result))], **cache)
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_list_resource_templates(ctx: Any, _params: Any = None) -> "types.ListResourceTemplatesResult":
    """Serve one paginated resources/templates/list result through the v2 handler."""
    token = _v2_request_ctx.set(ctx)
    try:
        payload = await _list_catalog_page("resources/templates/list", _params)
        return types.ListResourceTemplatesResult(**payload, ttl_ms=await _catalog_ttl_ms(_request_server_id_var.get()), cache_scope="private")
    finally:
        _v2_request_ctx.reset(token)


async def _adapt_complete(ctx: Any, params: Any) -> "types.CompleteResult":
    """v2 (ctx, params) -> v1 complete(ref, argument, context) -> CompleteResult."""
    token = _v2_request_ctx.set(ctx)
    try:
        completion_context = getattr(params, "context", None)
        return await complete(params.ref, params.argument, completion_context, getattr(params, "meta", None))
    finally:
        _v2_request_ctx.reset(token)


_LISTEN_FLAG_PERMISSIONS: dict[str, str] = {
    "tools_list_changed": LIST_PERMISSIONS["tools/list"],
    "prompts_list_changed": LIST_PERMISSIONS["prompts/list"],
    "resources_list_changed": LIST_PERMISSIONS["resources/list"],
}


LISTEN_DEADLINE_FLOOR_SECONDS: float = 5.0


def _listen_lifetime_seconds(user_context: Any) -> float:
    """Return how long a listen stream may stay open.

    The stream ends at the token ``exp`` or ``MCP_LISTEN_MAX_LIFETIME_SECONDS``, whichever is sooner.
    The floor keeps the stream open long enough for the handler to send its ack first.

    Args:
        user_context: Resolved caller context; a missing or ``None`` ``exp`` claim sets no token limit.

    Returns:
        float: Seconds from now until the stream ends.
    """
    lifetime = float(settings.mcp_listen_max_lifetime_seconds)
    exp = (user_context or {}).get("exp")
    if exp is not None:
        lifetime = min(lifetime, float(exp) - time.time())
    return max(LISTEN_DEADLINE_FLOOR_SECONDS, lifetime)


_listen_streams_by_principal: Counter[str] = Counter()
_anonymous_listen_streams: int = 0  # pylint: disable=invalid-name


def _claim_listen_slot(principal: Optional[str]) -> None:
    """Count one open listen stream for ``principal``, or refuse it at the cap.

    A caller with no email counts against the shared anonymous cap.
    The check and the increment run without an ``await``, so concurrent streams cannot exceed the cap.

    Args:
        principal: Caller email, or ``None`` or an empty string for an anonymous caller.

    Raises:
        MCPError: ``INTERNAL_ERROR`` "Subscription limit reached" when the cap is full.
    """
    global _anonymous_listen_streams  # pylint: disable=global-statement
    if not principal:
        if _anonymous_listen_streams >= settings.mcp_listen_max_anonymous_streams:
            raise MCPError(code=types.INTERNAL_ERROR, message="Subscription limit reached")
        _anonymous_listen_streams += 1
        return
    if _listen_streams_by_principal[principal] >= settings.mcp_listen_max_streams_per_principal:
        raise MCPError(code=types.INTERNAL_ERROR, message="Subscription limit reached")
    _listen_streams_by_principal[principal] += 1


def _release_listen_slot(principal: Optional[str]) -> None:
    """Free the slot ``_claim_listen_slot`` took, removing a principal key at zero.

    Args:
        principal: Caller email, or ``None`` or an empty string for an anonymous caller.
    """
    global _anonymous_listen_streams  # pylint: disable=global-statement
    if not principal:
        _anonymous_listen_streams -= 1
    elif _listen_streams_by_principal[principal] <= 1:
        del _listen_streams_by_principal[principal]
    else:
        _listen_streams_by_principal[principal] -= 1


async def _adapt_subscriptions_listen(ctx: Any, params: types.SubscriptionsListenRequestParams) -> types.SubscriptionsListenResult:
    """Serve ``subscriptions/listen`` for 2026-07-28 callers through the shared ``ListenHandler``.

    Each requested list kind passes the same token-scope gate as its ``*/list`` call.
    ``resourceSubscriptions`` needs ``resources.read``; the ack keeps only URIs the caller can see that come from a reachable upstream server.
    The stream holds one relay watch per honored upstream resource. Unknown filter keys are dropped.
    The stream ends at the token ``exp`` or ``MCP_LISTEN_MAX_LIFETIME_SECONDS``.
    Every server teardown sends ``notifications/cancelled`` naming the listen request, then the completion result.
    A client disconnect cancels the handler and sends nothing.
    Each principal may hold ``MCP_LISTEN_MAX_STREAMS_PER_PRINCIPAL`` streams; anonymous callers share ``MCP_LISTEN_MAX_ANONYMOUS_STREAMS``.

    Args:
        ctx: SDK request context.
        params: The listen request params.

    Returns:
        types.SubscriptionsListenResult: The shared handler's completion result.

    Raises:
        MCPError: ``METHOD_NOT_FOUND`` for a handshake-era caller.
            ``INTERNAL_ERROR`` "Subscription limit reached" when the caller is at its concurrent-stream cap.
        PermissionError: If kinds or URIs were requested and the token scope denies every one, as ``tools/list`` or ``resources/read`` would.
    """
    token = _v2_request_ctx.set(ctx)
    try:
        if not _caller_is_modern():
            raise MCPError(code=types.METHOD_NOT_FOUND, message="Method not found", data="subscriptions/listen")
        server_id, _, user_context = await _resolve_catalog_scope()
        requested = [flag for flag in _LISTEN_FLAG_PERMISSIONS if getattr(params.notifications, flag)]
        granted = {flag: True for flag in requested if _token_allows_catalog_read(user_context, _LISTEN_FLAG_PERMISSIONS[flag])}
        requested_uris = list(params.notifications.resource_subscriptions or ())
        uris_permitted = bool(requested_uris) and _token_allows_catalog_read(user_context, LIST_PERMISSIONS["resources/list"])
        if (requested or requested_uris) and not granted and not uris_permitted:
            raise PermissionError(_ACCESS_DENIED_MSG)
        # First-Party
        from mcpgateway.auth_context import get_scoped_visibility_from_user_context  # pylint: disable=import-outside-toplevel

        user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
        targets: dict[str, list[Any]] = {}
        if uris_permitted:
            async with get_db() as db:
                targets = await resource_service.resolve_subscription_targets(db, requested_uris, server_id=server_id, user_email=user_email, token_teams=token_teams)
        _claim_listen_slot(user_email)
        try:
            async with get_resource_subscription_relay().watch([target for uri_targets in targets.values() for target in uri_targets]) as admitted:
                admitted_set = set(admitted)
                honored_uris = [uri for uri, uri_targets in targets.items() if admitted_set.intersection(uri_targets)]
                narrowed = params.model_copy(update={"notifications": types.SubscriptionFilter(**granted, resource_subscriptions=honored_uris or None)})
                handler = _listen_handler_for(admitted)
                result = types.SubscriptionsListenResult(_meta={SUBSCRIPTION_ID_META_KEY: ctx.request_id})
                with anyio.move_on_after(_listen_lifetime_seconds(user_context)):
                    result = await handler(ctx, narrowed)
                await _send_listen_teardown(ctx)
                return result
        finally:
            _release_listen_slot(user_email)
    finally:
        _v2_request_ctx.reset(token)


def _listen_handler_for(admitted: List[Any]) -> Any:
    """Return the ``ListenHandler`` that serves one stream.

    Two upstream servers can expose one URI to different teams. A stream that watches
    upstream resources therefore gets its own handler over a bus scoped to its targets.
    Other streams share the process-wide handler.

    Args:
        admitted: Upstream resource targets the stream watches.

    Returns:
        Any: A ``ListenHandler`` to delegate the stream to.
    """
    if admitted:
        return ListenHandler(scoped_listen_bus(admitted), max_subscriptions=1)
    return get_listen_handler()


LISTEN_TEARDOWN_SEND_TIMEOUT_SECONDS: float = 5.0


async def _send_listen_teardown(ctx: Any) -> None:
    """Send ``notifications/cancelled`` naming the listen request before the gateway closes the stream.

    The 2026-07-28 cancellation spec requires this frame on every server teardown and forbids it for any other purpose.
    A client that has stopped reading cannot hold the stream open: the send is bounded and its failure is only logged.

    Args:
        ctx: SDK request context of the listen request.
    """
    notification = types.CancelledNotification(
        params=types.CancelledNotificationParams(request_id=ctx.request_id, reason="Subscription closed by server", _meta={SUBSCRIPTION_ID_META_KEY: ctx.request_id})
    )
    with anyio.move_on_after(LISTEN_TEARDOWN_SEND_TIMEOUT_SECONDS):
        try:
            await ctx.session.send_notification(notification, related_request_id=ctx.request_id)
        except Exception as exc:  # pylint: disable=broad-except
            logger.debug("Listen teardown notification for %r not sent: %s", ctx.request_id, exc)


# Register all handlers via the v2 add_request_handler API. set_logging_level
# was already migrated to (_ctx, params) form so it registers directly.
mcp_app.add_request_handler("server/discover", types.RequestParams, _adapt_discover_with_ttl_cache_scope)
mcp_app.middleware.append(_legacy_initialize_instructions)
mcp_app.add_request_handler("tools/list", types.PaginatedRequestParams, _adapt_list_tools)
mcp_app.add_request_handler("tools/call", types.CallToolRequestParams, _adapt_call_tool)
mcp_app.add_request_handler("prompts/list", types.PaginatedRequestParams, _adapt_list_prompts)
mcp_app.add_request_handler("prompts/get", types.GetPromptRequestParams, _adapt_get_prompt)
mcp_app.add_request_handler("resources/list", types.PaginatedRequestParams, _adapt_list_resources)
mcp_app.add_request_handler("resources/read", types.ReadResourceRequestParams, _adapt_read_resource)
mcp_app.add_request_handler("resources/templates/list", types.PaginatedRequestParams, _adapt_list_resource_templates)
mcp_app.add_request_handler("completion/complete", types.CompleteRequestParams, _adapt_complete)
mcp_app.add_request_handler("logging/setLevel", types.SetLevelRequestParams, set_logging_level)
mcp_app.add_request_handler("subscriptions/listen", types.SubscriptionsListenRequestParams, _adapt_subscriptions_listen)


# ----------------------------- POST response interception (ADR-052) ----------------------------


@dataclass(frozen=True)
class _BodyPeekResult:
    """Result of buffering a POST body for response or notification interception.

    ``body`` is ``None`` when the body cannot be replayed safely — either
    the client disconnected before ``more_body`` went False or the ASGI
    transport raised while we were reading. Callers must NOT replay in
    those cases.

    When ``too_large`` is True, ``body`` holds only the chunks we had
    already accepted before the cap-busting chunk arrived (so its size
    is at most ``mcp_body_peek_max_bytes``, and may be less). The
    cap-busting chunk itself is passed through to the SDK verbatim via
    ``replay_tail`` — we do **not** slice it into ``body`` and a
    remainder, since that would duplicate the chunk's bytes in memory
    and effectively double the peak footprint we were trying to bound.
    With the no-slice design the over-cap path holds at most
    ``cap + chunk`` bytes (the chunk reference uvicorn already
    allocated, plus whatever we'd buffered before it).

    ``replay_tail_more_body`` records whether further chunks are still
    pending on the original receive after the tail. Interception is
    skipped on the ``too_large`` path because we couldn't fit the whole
    body in memory to inspect it.
    """

    body: Optional[bytes]
    intercepted: bool
    disconnected: bool = False
    too_large: bool = False
    replay_tail: bytes = b""
    replay_tail_more_body: bool = False

    def __post_init__(self) -> None:
        """Reject construction sites that build a meaningless combination of fields.

        Enforces the five invariants the dataclass would otherwise leave
        to convention:

        1. ``body is None`` ⇔ the body cannot be replayed (``disconnected``
           must be True; ``intercepted`` and ``too_large`` must be False;
           there cannot be a ``replay_tail``).
        2. ``intercepted=True`` ⇒ we matched a held responder, so ``body``
           must be set and ``too_large`` must be False.
        3. ``too_large=True`` ⇒ ``body`` is set, ``intercepted`` is False
           (we couldn't parse), and the cap-busting chunk is carried in
           ``replay_tail`` (otherwise the SDK would silently lose data).
        4. ``replay_tail_more_body=True`` ⇒ ``replay_tail`` is non-empty.
        """
        if self.body is None:
            if not self.disconnected:
                raise ValueError("_BodyPeekResult.body=None is only valid when disconnected=True")
            if self.intercepted or self.too_large or self.replay_tail or self.replay_tail_more_body:
                raise ValueError("_BodyPeekResult: disconnected result must not carry intercepted/too_large/replay_tail")
            return
        # body is not None
        if self.intercepted and self.too_large:
            raise ValueError("_BodyPeekResult: intercepted and too_large are mutually exclusive")
        if self.intercepted and (self.replay_tail or self.replay_tail_more_body):
            # An intercepted POST already short-circuited with 202; the
            # dispatcher never wraps the receive with a replay, so any
            # replay_tail would be silently swallowed.
            raise ValueError("_BodyPeekResult: intercepted result must not carry replay_tail")
        if self.too_large and not self.replay_tail:
            raise ValueError("_BodyPeekResult: too_large result must carry the replay_tail (cap-busting chunk)")
        if self.replay_tail_more_body and not self.replay_tail:
            raise ValueError("_BodyPeekResult: replay_tail_more_body=True requires a non-empty replay_tail")


async def _drain_request_body(receive: Receive) -> _BodyPeekResult:
    """Drain ASGI request events into a body buffer with a soft peek cap.

    Cap (``settings.mcp_body_peek_max_bytes``) bounds the memory the
    body-peek path holds while inspecting. When the buffered prefix
    reaches the cap we stop reading, return what we have with
    ``too_large=True``, and let the caller fall through to the SDK via a
    replay-and-defer wrapper. The SDK's normal streaming receive then
    drains the rest of the body — no traffic is dropped, interception is
    just skipped for that one request. This matters for legitimate large
    payloads such as ``sampling/createMessage`` model output, which can
    exceed the cap and would otherwise be lost if we 413'd.

    ASGI transport-level errors (``anyio.EndOfStream``,
    ``ClosedResourceError``, ``OSError``) are translated to
    ``disconnected=True`` so the body-peek path stays transparent to
    the SDK fallback. Without this translation a transport hiccup
    here would surface as a 500 from the gateway instead of the
    SDK's normal disconnect handling.
    """
    cap = settings.mcp_body_peek_max_bytes
    body = bytearray()
    try:
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                return _BodyPeekResult(body=None, intercepted=False, disconnected=True)
            chunk = message.get("body", b"")
            chunk_is_final = not message.get("more_body", False)
            if len(body) + len(chunk) > cap:
                # Soft cap: stop peeking, hand the prefix back so the
                # caller can replay-and-defer to the SDK. Don't 413 —
                # legitimate sampling responses can exceed the cap.
                #
                # Pass the cap-busting chunk through verbatim instead
                # of slicing it into ``body`` and a remainder. Slicing
                # would copy the whole chunk into two new bytes objects,
                # duplicating it in memory — the very amplification the
                # cap is meant to prevent. With the no-slice design the
                # peak footprint stays at ``len(body) + chunk`` bytes
                # (the chunk reference uvicorn already allocated, plus
                # whatever we'd buffered before it).
                return _BodyPeekResult(
                    body=bytes(body),
                    intercepted=False,
                    too_large=True,
                    replay_tail=chunk,
                    replay_tail_more_body=not chunk_is_final,
                )
            body.extend(chunk)
            if chunk_is_final:
                return _BodyPeekResult(body=bytes(body), intercepted=False)
    except (anyio.EndOfStream, anyio.ClosedResourceError, OSError) as exc:
        logger.debug("body-peek receive() aborted: %s", exc)
        return _BodyPeekResult(body=None, intercepted=False, disconnected=True)


async def _maybe_intercept_response_post(
    *,
    receive: Receive,
    mcp_session_id: str,
    notification_service: Any,
) -> _BodyPeekResult:
    """Drain the POST body and try to route it to a held server-initiated request.

    Args:
        receive: ASGI receive callable for the in-flight POST.
        mcp_session_id: Validated downstream session id.
        notification_service: Live ``NotificationService`` singleton; the
            holder of the per-session pending-request dict.

    Returns:
        ``_BodyPeekResult``. ``intercepted=True`` when a held responder
        was matched and resolved (caller should respond 202).
        ``disconnected=True`` when the client dropped mid-body (caller
        should NOT replay; the SDK's disconnect handling will fire on
        its own first ``receive()``).
    """
    drained = await _drain_request_body(receive)
    if drained.disconnected or drained.body is None:
        return drained
    if drained.too_large:
        # Prefix-only body — can't parse for interception. Pass the
        # drained result through so the dispatch falls through to the
        # SDK with replay-and-defer (preserving too_large).
        return drained
    body = drained.body
    try:
        payload = orjson.loads(body)
    except orjson.JSONDecodeError:
        return _BodyPeekResult(body=body, intercepted=False)
    # Single-message JSON-RPC response (the spec allows batches; for v1 we
    # only intercept the single-message shape — batches fall through).
    if not isinstance(payload, dict):
        return _BodyPeekResult(body=body, intercepted=False)
    if "method" in payload or "id" not in payload:
        return _BodyPeekResult(body=body, intercepted=False)
    if "result" not in payload and "error" not in payload:
        return _BodyPeekResult(body=body, intercepted=False)
    request_id = str(payload["id"])
    handled = await notification_service.complete_request(mcp_session_id, request_id, payload)
    return _BodyPeekResult(body=body, intercepted=handled)


async def _maybe_short_circuit_notification(receive: Receive) -> _BodyPeekResult:
    """Drain a POST body and detect a JSON-RPC notification (no ``id`` field).

    Spec: a notification is fire-and-forget — the server MUST NOT return
    a JSON-RPC response body. Per the Streamable HTTP spec the prescribed
    HTTP-level acknowledgment is ``202 Accepted`` with an empty body,
    which is what the caller emits when we return ``intercepted=True``.
    Anything else (a request with an ``id``, a malformed body, or
    anything we can't parse) returns ``intercepted=False`` and the
    caller should replay the body to the SDK for normal handling.

    Returns ``disconnected=True`` when the client dropped mid-body so the
    caller can avoid feeding the SDK a truncated payload.
    """
    drained = await _drain_request_body(receive)
    if drained.disconnected or drained.body is None:
        return drained
    if drained.too_large:
        # Prefix-only body — can't parse for short-circuit. Pass the
        # drained result through so the dispatch falls through to the
        # SDK with replay-and-defer (preserving too_large).
        return drained
    body = drained.body
    try:
        payload = orjson.loads(body)
    except orjson.JSONDecodeError:
        return _BodyPeekResult(body=body, intercepted=False)
    # Only short-circuit single-message notifications. A batch or anything
    # without a ``method`` falls through to the SDK.
    if not isinstance(payload, dict):
        return _BodyPeekResult(body=body, intercepted=False)
    if "method" not in payload or "id" in payload:
        return _BodyPeekResult(body=body, intercepted=False)
    return _BodyPeekResult(body=body, intercepted=True)


_MCP_KNOWN_REQUEST_METHODS = frozenset(
    {
        "initialize",
        "server/discover",
        "tools/list",
        "list_tools",
        "list_gateways",
        "list_roots",
        "resources/list",
        "resources/read",
        "resources/subscribe",
        "resources/unsubscribe",
        "resources/templates/list",
        "prompts/list",
        "prompts/get",
        "ping",
        "tools/call",
        "roots/list",
        "notifications/initialized",
        "notifications/cancelled",
        "notifications/message",
        "sampling/createMessage",
        "elicitation/create",
        "completion/complete",
        "logging/setLevel",
    }
)
_MCP_KNOWN_REQUEST_PREFIXES = ("roots/", "notifications/", "sampling/", "elicitation/", "completion/", "logging/")


def _is_known_mcp_request_method(method: str) -> bool:
    """Return whether ``method`` is handled by the gateway's MCP JSON-RPC dispatcher."""
    return method in _MCP_KNOWN_REQUEST_METHODS or method.startswith(_MCP_KNOWN_REQUEST_PREFIXES)


def _make_replay_receive(
    body: bytes,
    downstream_receive: Receive,
    *,
    replay_tail: bytes = b"",
    replay_tail_more_body: bool = False,
) -> Receive:
    """Return an ASGI receive that yields ``body`` once, then defers to ``downstream_receive``.

    Used after we have peeked at a POST body for response interception but
    decided not to short-circuit — the SDK still needs to see the body, so
    we replay it before relinquishing receive duty back to the original
    callable for any subsequent disconnect signals.

    When the peek truncated at the cap, ``replay_tail`` holds the chunk
    bytes we consumed but did not store in ``body``; the replay yields
    them as a second ASGI message before deferring. ``replay_tail_more_body``
    indicates whether more chunks still need draining from
    ``downstream_receive`` after the tail. Without this, truncating the
    peek would silently drop the unstored chunk bytes from the SDK's
    view of the body.

    Args:
        body: Buffered request body (≤ peek cap).
        downstream_receive: The original ASGI receive callable to fall back
            to once the buffered messages have been replayed.
        replay_tail: Chunk bytes consumed from receive but not stored in
            ``body`` (over-cap remainder). Empty when no truncation.
        replay_tail_more_body: ``True`` when ``downstream_receive`` still
            has further chunks to deliver after the tail; the SDK then
            keeps calling ``receive()`` to drain them.
    """
    pending: list[Dict[str, Any]] = [{"type": "http.request", "body": body, "more_body": bool(replay_tail) or replay_tail_more_body}]
    if replay_tail:
        pending.append({"type": "http.request", "body": replay_tail, "more_body": replay_tail_more_body})
    queue = iter(pending)

    async def replay_receive() -> Dict[str, Any]:
        """Yield the buffered prefix (and tail if any), then defer to original receive."""
        try:
            return next(queue)
        except StopIteration:
            return await downstream_receive()

    return replay_receive


# Lazy-populated on first request to avoid the import cycle at module
# load time; caches the MODULE rather than the function so
# ``monkeypatch.setattr(module, "get_notification_service", ...)`` in
# tests still takes effect (the per-call attribute lookup on the
# cached module sees the patched value).
_notification_service_module: Optional[Any] = None


def _get_notification_service() -> Any:
    """Return the current ``notification_service.get_notification_service()`` result.

    The first call imports the module (resolving the cycle that makes a
    top-level import unsafe); subsequent calls re-read the module
    attribute so test monkeypatching continues to work.
    """
    global _notification_service_module  # pylint: disable=global-statement
    if _notification_service_module is None:
        # First-Party
        import mcpgateway.services.notification_service as ns_module  # pylint: disable=import-outside-toplevel

        _notification_service_module = ns_module
    return _notification_service_module.get_notification_service()


def _resolve_intercept_target(method: str, mcp_session_id: str) -> Optional[Any]:
    """Return the NotificationService when response interception should run, else None.

    Response interception applies only to POST requests with a session
    id where the service has at least one pending server-initiated
    request. The service's "not initialized" RuntimeError is treated as
    "no interception" (test bootstrap / early startup); other
    exceptions are intentionally not caught — a narrow catch keeps
    bugs in ``has_pending_request`` from silently disabling interception
    for every in-flight responder.

    Args:
        method: HTTP method.
        mcp_session_id: ``"not-provided"`` when no Mcp-Session-Id header
            was present, else the validated session id.

    Returns:
        The ``NotificationService`` instance to pass into
        ``_maybe_intercept_response_post``, or ``None`` to skip
        interception entirely.
    """
    if method != "POST" or mcp_session_id == "not-provided":
        return None
    try:
        svc = _get_notification_service()
    except RuntimeError:
        return None
    if svc.has_pending_request(mcp_session_id):
        return svc
    return None


class _PeekDispatchOutcome(Enum):
    """Outcome of dispatching a body-peek result back into the request loop."""

    HANDLED = "handled"
    """Helper sent the 202 response; caller should ``return``."""
    ABORTED = "aborted"
    """Client disconnected mid-body; caller should ``return`` without further action."""
    FALLTHROUGH = "fallthrough"
    """Caller should continue with the (possibly replay-wrapped) ``receive`` callable."""


async def _dispatch_peek_outcome(
    peek: "_BodyPeekResult",
    receive: Receive,
    send: Send,
    *,
    accepted_body: bytes,
    log_label: str,
    log_context: str,
) -> tuple[_PeekDispatchOutcome, Receive]:
    """Translate a ``_BodyPeekResult`` into the next action for ``handle_streamable_http``.

    Both the response-interception and notification-short-circuit paths
    follow the same shape:

    * ``intercepted`` → emit 202 + return
    * ``disconnected`` → log + return
    * ``too_large`` → log and fall through
    * otherwise → wrap ``receive`` with the replay receive

    Args:
        peek: Result of the body-peek call.
        receive: Original ASGI receive callable.
        send: ASGI send callable used to emit the 202 response.
        accepted_body: Body bytes for the 202 response (``b"{}"`` for
            response interception, ``b""`` for notification
            short-circuit).
        log_label: Short identifier for the path emitting the log
            (e.g. ``"response interception"`` or
            ``"notification short-circuit"``).
        log_context: Per-request identifier used in log lines (session
            id, path, etc.).

    Returns:
        ``(outcome, receive)`` — the second value is meaningful only for
        ``FALLTHROUGH`` and is the (possibly replay-wrapped) callable
        the caller should pass to the SDK.

    Raises:
        RuntimeError: If the peek result violates the invariant that
            ``body`` is non-None on the fall-through path. The
            ``_BodyPeekResult.__post_init__`` validator should make this
            unreachable; the explicit raise replaces the prior
            ``assert`` so the check survives ``python -O``.
    """
    if peek.intercepted:
        await send({"type": "http.response.start", "status": 202, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": accepted_body})
        return _PeekDispatchOutcome.HANDLED, receive
    if peek.disconnected:
        # Client dropped mid-body. Don't feed the SDK a truncated payload —
        # let it observe the disconnect on its own next ``receive()`` call.
        logger.debug("POST %s aborted by client mid-body (%s); not replaying", log_context, log_label)
        return _PeekDispatchOutcome.ABORTED, receive
    if peek.too_large:
        # Body exceeded the peek cap. Skip interception and fall through to
        # the SDK with a replay-and-defer wrapper — valid MCP traffic isn't
        # dropped; only this one request misses interception.
        logger.debug("POST %s body exceeds peek cap during %s; falling through to SDK", log_context, log_label)
    if peek.body is None:  # type-narrow for mypy; invariant rules this out
        raise RuntimeError("_BodyPeekResult invariant violation: body=None on fall-through")
    new_receive = _make_replay_receive(
        peek.body,
        receive,
        replay_tail=peek.replay_tail,
        replay_tail_more_body=peek.replay_tail_more_body,
    )
    return _PeekDispatchOutcome.FALLTHROUGH, new_receive


# ----------------------------- GET /mcp stream -----------------------------
#
# ADR-052: spec-conformant server→client SSE stream. Any node accepts the GET
# (no affinity check); messages are delivered via the per-session event bus
# which fans out across nodes when running on Redis. The single-listener
# invariant is enforced via SessionAffinity.claim_listener.

# How many heartbeats per TTL — gives us "lose at most TTL/N before
# expiring" margin. 3 means a single missed beat is recoverable on the
# next attempt without losing the claim. Floor of 1s prevents
# pathological busy-looping if an operator sets the TTL very low.
_GET_STREAM_HEARTBEAT_INTERVALS_PER_TTL = 3
_GET_STREAM_HEARTBEAT_MIN_INTERVAL_SECONDS = 1.0


def _heartbeat_interval_seconds() -> float:
    """Derive the heartbeat refresh cadence from the configured listener TTL.

    Returns ``ttl / _GET_STREAM_HEARTBEAT_INTERVALS_PER_TTL``, floored
    at ``_GET_STREAM_HEARTBEAT_MIN_INTERVAL_SECONDS``. Deriving from
    the TTL means an operator-configured TTL value lower than the
    minimum interval still produces a sane cadence; a hard-coded
    cadence would let the claim TTL expire before the next heartbeat
    fired.
    """
    ttl = float(settings.mcp_get_stream_listener_ttl_seconds)
    return max(_GET_STREAM_HEARTBEAT_MIN_INTERVAL_SECONDS, ttl / _GET_STREAM_HEARTBEAT_INTERVALS_PER_TTL)


# How many consecutive heartbeat failures we tolerate before treating
# the claim as lost. N=2 rides out one transient Redis hiccup at
# heartbeat time without tearing down an otherwise-healthy stream.
# Stays well under the TTL: with the default 30s TTL and ~10s heartbeat
# cadence, 2 misses = 20s, comfortably below 30s.
_GET_STREAM_HEARTBEAT_FAILURE_TOLERANCE = 2

# Metric label used when the JSON-RPC method on the wire isn't a string —
# defensive guard against malformed envelopes that nonetheless deliver.
_UNKNOWN_METHOD_LABEL = "unknown"

# Allowlist of MCP method labels that the events-delivered counter is
# allowed to emit. Anything outside this set buckets to ``other``. The
# method name comes from upstream JSON-RPC traffic, so an unbucketed
# label would let a buggy or malicious upstream server explode
# Prometheus cardinality and exhaust scrape memory. Keep this list
# narrow — add new entries when a real MCP method graduates from
# ``other`` and you want a dedicated bucket.
_KNOWN_MCP_METHOD_LABELS: frozenset[str] = frozenset(
    {
        "notifications/initialized",
        "notifications/cancelled",
        "notifications/progress",
        "notifications/message",
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
        "notifications/resources/updated",
        "notifications/prompts/list_changed",
        "notifications/roots/list_changed",
        "sampling/createMessage",
        "elicitation/create",
        "roots/list",
        "logging/setLevel",
        "ping",
    }
)
_OTHER_METHOD_LABEL = "other"


def _accepts_event_stream(accept_header: str) -> bool:
    """Return True iff the Accept header allows ``text/event-stream``.

    Case-insensitive media-type match, honours ``;q=0`` as
    "explicitly not wanted", and treats an empty / missing header as
    permissive (curl-style clients). Per RFC 7231 §5.3.2 — substring
    matching gets both edge cases wrong: ``Text/Event-Stream`` rejected
    and ``Accept: text/event-stream;q=0`` accepted.
    """
    if not accept_header:
        return True  # absence of preference → no restriction
    for entry in accept_header.split(","):
        entry = entry.strip()
        if not entry:
            continue
        media_type, _, params = entry.partition(";")
        media_type = media_type.strip().lower()
        if media_type not in ("text/event-stream", "text/*", "*/*"):
            continue
        # q-value defaults to 1.0; 0 means explicit refusal.
        q_value = 1.0
        for param in params.split(";"):
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q_value = float(value.strip())
                except ValueError:
                    q_value = 0.0
                break
        if q_value > 0:
            return True
    return False


def _requests_progress_stream(body: bytes | None) -> bool:
    """Return whether a request body is one JSON-RPC message that carries a valid ``_meta.progressToken``.

    Args:
        body: Raw POST body, or ``None`` when the body could not be read.

    Returns:
        ``True`` when the body is a single JSON object whose ``params._meta.progressToken`` is a string or integer.

    Examples:
        >>> _requests_progress_stream(b'{"params": {"_meta": {"progressToken": "a"}}}')
        True
        >>> _requests_progress_stream(b'{"params": {"_meta": {"progressToken": true}}}')
        False
        >>> _requests_progress_stream(b'{"params": {}}')
        False
        >>> _requests_progress_stream(None)
        False
    """
    if body is None or b"progressToken" not in body:
        return False
    try:
        payload = orjson.loads(body)
    except orjson.JSONDecodeError:
        return False
    return isinstance(payload, dict) and progress_token_from_params(payload.get("params")) is not None


def _has_single_modern_protocol_version(scope: Scope) -> bool:
    """Return whether the request carries exactly one ``mcp-protocol-version`` header with a modern value.

    Args:
        scope: ASGI scope with raw ``headers``.

    Returns:
        ``True`` for one header whose value is not a handshake-era version; ``False`` for none, several, or a legacy value.

    Examples:
        >>> _has_single_modern_protocol_version({"headers": [(b"mcp-protocol-version", b"2026-07-28")]})
        True
        >>> _has_single_modern_protocol_version({"headers": [(b"mcp-protocol-version", b"2025-11-25")]})
        False
        >>> _has_single_modern_protocol_version({"headers": [(b"mcp-protocol-version", b"2026-07-28")] * 2})
        False
    """
    values = [item[1] for item in scope.get("headers") or [] if isinstance(item, (tuple, list)) and len(item) == 2 and item[0] == b"mcp-protocol-version"]
    return len(values) == 1 and isinstance(values[0], bytes) and _is_modern_protocol(values[0].decode("latin-1"))


def _bucket_method_label(method: Optional[str]) -> str:
    """Map an MCP method name to a bounded Prometheus label value."""
    if not isinstance(method, str) or not method:
        return _UNKNOWN_METHOD_LABEL
    if method in _KNOWN_MCP_METHOD_LABELS:
        return method
    return _OTHER_METHOD_LABEL


async def _handle_get_stream(
    *,
    scope: Scope,
    receive: Receive,
    send: Send,
    mcp_session_id: str,
    last_event_id: Optional[str],
    accept: str,
) -> None:
    """Serve a GET /mcp SSE stream for ``mcp_session_id``.

    Negotiates the listener claim, opens an :class:`EventSourceResponse`
    backed by the :class:`ServerEventBus`, and refreshes the claim while
    the connection is held.

    Args:
        scope: ASGI scope for the inbound GET request.
        receive: ASGI receive callable.
        send: ASGI send callable.
        mcp_session_id: Validated downstream session id from
            ``Mcp-Session-Id``.
        last_event_id: Value of the ``Last-Event-Id`` header, or None.
        accept: Value of the ``Accept`` header (used for content negotiation).

    Notes:
        Per the MCP spec, GET requires ``Accept: text/event-stream``. We
        return 406 if the client did not accept it; 409 if another
        listener already holds the claim for this session; and 503 in
        any of three cases — ``SessionAffinity`` singleton missing,
        ``ListenerClaimResult.UNAVAILABLE`` (claim-storage backend
        failed), or ``get_server_event_bus()`` raised. All three 503
        paths share the same ``bus_unavailable`` label on
        ``transport_get_rejected_total``; separating them would
        require distinct outcome labels, filed as a potential
        follow-up if operators need to split.
    """
    # Third-Party
    from sse_starlette.sse import EventSourceResponse  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        ListenerClaimResult,
        SessionAffinityNotInitializedError,
    )
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        BusBackendError,
        get_server_event_bus,
        ListenerBacklogOverflow,
    )

    if not _accepts_event_stream(accept):
        transport_get_rejected_counter.labels(outcome="not_acceptable").inc()
        await ORJSONResponse(
            {"detail": "GET /mcp requires Accept: text/event-stream"},
            status_code=406,
        )(scope, receive, send)
        return

    # Resolve the process-wide SessionAffinity singleton. ADR-052: the
    # listener-claim dict lives on the singleton regardless of whether
    # cross-worker Redis affinity is enabled, so ``main.lifespan``
    # always initializes it. A transient-fallback singleton would
    # break the single-listener invariant: each request would get a
    # fresh instance with its own dict, so two GETs on the same
    # session both win the claim.
    try:
        affinity = get_session_affinity()
    except SessionAffinityNotInitializedError:
        # Early-boot / test-bootstrap race. Fail closed with 503 — we
        # cannot enforce the invariant without the singleton, and in any
        # real deployment lifespan initializes the service before the
        # HTTP listener accepts traffic.
        logger.warning("GET /mcp: SessionAffinity not initialized; returning 503")
        transport_get_rejected_counter.labels(outcome="bus_unavailable").inc()
        await ORJSONResponse(
            {"detail": "Session affinity service not initialized; retry shortly."},
            status_code=503,
            headers={"Retry-After": "1"},
        )(scope, receive, send)
        return

    connection_id = str(uuid4())
    claim_result = await affinity.claim_listener(mcp_session_id, connection_id)
    # match + assert_never makes the consumer exhaustive: a future
    # ListenerClaimResult variant added without updating this branch
    # is a type-checker error rather than a silent fall-through.
    match claim_result:
        case ListenerClaimResult.CONFLICT:
            transport_get_rejected_counter.labels(outcome="listener_conflict").inc()
            await ORJSONResponse(
                {"detail": "Another GET /mcp stream is already open for this session."},
                status_code=409,
                headers={"Retry-After": "1"},
            )(scope, receive, send)
            return
        case ListenerClaimResult.UNAVAILABLE:
            # Distinct from CONFLICT: storage backing the claim failed
            # (Redis unreachable, configured-but-no-client, eval errored).
            # 503 lets operators distinguish backend outage from real
            # listener races.
            transport_get_rejected_counter.labels(outcome="bus_unavailable").inc()
            await ORJSONResponse(
                {"detail": "Listener-claim storage unavailable; retry shortly."},
                status_code=503,
                headers={"Retry-After": "1"},
            )(scope, receive, send)
            return
        case ListenerClaimResult.WON:
            pass  # fall through into the SSE stream setup below
        case _ as _unreachable:
            assert_never(_unreachable)

    # The finally block below runs three independent cleanups: release
    # the listener claim (always safe — release_listener is a no-op for
    # non-owners), decrement the gauge (guarded by
    # ``gauge_incremented`` so we only dec what we inc'd), and log the
    # missing-response case. Each step has its own try/except so one
    # failure doesn't skip the others.
    bus = None
    heartbeat_task: Optional[asyncio.Task[None]] = None
    cancel_stream_event = asyncio.Event()
    response_invoked = False
    gauge_incremented = False
    try:
        transport_get_active_listeners_gauge.inc()
        gauge_incremented = True
        try:
            bus = await get_server_event_bus()
        except (RuntimeError, BusBackendError) as exc:
            # Configured-but-unavailable backends raise these; broader
            # exceptions (programming errors, misconfiguration) propagate
            # to the outer except so the failure has a real traceback in
            # the log instead of being smuggled into a 503.
            logger.warning("GET /mcp: event bus unavailable for session %s: %s", mcp_session_id, exc)
            transport_get_rejected_counter.labels(outcome="bus_unavailable").inc()
            await ORJSONResponse(
                {"detail": "Event bus unavailable; retry shortly."},
                status_code=503,
                headers={"Retry-After": "1"},
            )(scope, receive, send)
            return

        heartbeat_interval = _heartbeat_interval_seconds()
        consecutive_failures = 0

        async def heartbeat_loop() -> None:
            """Refresh the listener claim periodically; signal the event generator to close on loss.

            Tolerates ``_GET_STREAM_HEARTBEAT_FAILURE_TOLERANCE``
            consecutive failures before treating the claim as lost. Without
            this, a single Redis hiccup at heartbeat time would tear down
            the stream even though the Redis-side TTL hadn't actually
            expired — letting an attacker who can perturb Redis disconnect
            active streams on demand.
            """
            nonlocal consecutive_failures
            while True:
                await asyncio.sleep(heartbeat_interval)
                still_ours = await affinity.heartbeat_listener(mcp_session_id, connection_id)
                if still_ours:
                    consecutive_failures = 0
                    continue
                consecutive_failures += 1
                if consecutive_failures < _GET_STREAM_HEARTBEAT_FAILURE_TOLERANCE:
                    logger.debug(
                        "GET /mcp heartbeat for %s missed (%d/%d); will retry",
                        mcp_session_id,
                        consecutive_failures,
                        _GET_STREAM_HEARTBEAT_FAILURE_TOLERANCE,
                    )
                    continue
                # Lost the claim (preempted, TTL expired, or sustained
                # heartbeat failure). The single-listener invariant says
                # we must close THIS stream — otherwise a second GET that
                # re-claims would coexist with us. Set the cancel event;
                # event_gen exits and sse_starlette tears down the
                # response.
                logger.info(
                    "GET /mcp listener claim for %s lost after %d consecutive heartbeat failures; ending stream",
                    mcp_session_id,
                    consecutive_failures,
                )
                cancel_stream_event.set()
                return

        heartbeat_task = asyncio.create_task(heartbeat_loop(), name=f"get-stream-heartbeat:{mcp_session_id[:8]}")

        async def event_gen():
            """Drain the event bus and yield SSE-shaped frames; signaled by ``cancel_stream_event`` on listener-claim loss."""
            bus_iter = aiter(bus.subscribe(mcp_session_id, last_event_id=last_event_id))
            try:
                while True:
                    next_event_task = asyncio.create_task(anext(bus_iter))
                    cancel_wait_task = asyncio.create_task(cancel_stream_event.wait())
                    try:
                        done, _pending = await asyncio.wait(
                            {next_event_task, cancel_wait_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not next_event_task.done():
                            next_event_task.cancel()
                        if not cancel_wait_task.done():
                            cancel_wait_task.cancel()
                    if cancel_wait_task in done:
                        return
                    try:
                        event = next_event_task.result()
                    except StopAsyncIteration:
                        return
                    root = getattr(event.message, "root", None)
                    method_attr = getattr(root, "method", None) if root is not None else None
                    transport_get_events_delivered_counter.labels(method=_bucket_method_label(method_attr)).inc()
                    yield {
                        "id": event.event_id,
                        "event": "message",
                        "data": event.message.model_dump_json(by_alias=True, exclude_none=True),
                    }
            except ListenerBacklogOverflow:
                logger.info(
                    "GET /mcp listener for %s dropped: backlog overflow (client should reconnect with Last-Event-Id)",
                    mcp_session_id,
                )
            except BusBackendError as exc:
                logger.warning(
                    "GET /mcp listener for %s dropped: bus backend error: %s",
                    mcp_session_id,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001 — catch-all guards the SSE response; log with traceback (CancelledError is a BaseException and already propagates)
                # The named branches above cover the documented bus
                # failure modes; anything else is a programming error
                # (label-cardinality bug, SDK shape change, etc.) and
                # would silently terminate the stream every time
                # without a traceback. ``exc_info`` preserves the stack
                # so the cause survives in operator logs / Sentry.
                logger.warning(
                    "GET /mcp event generator for %s exited unexpectedly: %s",
                    mcp_session_id,
                    exc,
                    exc_info=exc,
                )
            finally:
                # Close the bus iterator so its own finally block runs
                # immediately — that's what cancels the Pub/Sub pump task
                # and aclose's the redis pubsub. Without this aclose, the
                # bus generator only finalizes on GC, leaking the pubsub
                # connection and pump task in the meantime.
                try:
                    await bus_iter.aclose()
                except Exception as exc:  # noqa: BLE001 — best-effort, log so leaks are visible
                    logger.debug("bus_iter.aclose raised for %s: %s", mcp_session_id, exc)

        response = EventSourceResponse(
            event_gen(),
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        response_invoked = True
        await response(scope, receive, send)
    finally:
        # Each cleanup step gets its own try/except so a failure in one
        # doesn't skip the others. A single bare ``await
        # release_listener`` would skip the gauge decrement on a Redis
        # hiccup and let the gauge drift upward forever; in Redis mode
        # the orphaned claim would also block subsequent GETs on that
        # session until TTL expiry.
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 — log so a regression in heartbeat_loop has a forensic trail
                logger.warning(
                    "Heartbeat task drain raised for %s during GET /mcp cleanup: %s",
                    mcp_session_id,
                    exc,
                    exc_info=exc,
                )
        try:
            await affinity.release_listener(mcp_session_id, connection_id)
        except Exception as exc:  # noqa: BLE001 — log, don't skip the gauge dec below
            logger.warning(
                "release_listener raised for %s during GET /mcp cleanup: %s",
                mcp_session_id,
                exc,
            )
        if gauge_incremented:
            try:
                transport_get_active_listeners_gauge.dec()
            except Exception as exc:  # noqa: BLE001 — Prometheus client failures shouldn't propagate
                logger.debug("gauge.dec raised for %s: %s", mcp_session_id, exc)
        if not response_invoked:
            logger.debug(
                "GET /mcp for %s exited before response was constructed",
                mcp_session_id,
            )


class SessionManagerWrapper:
    """
    Wrapper class for managing the lifecycle of a StreamableHTTPSessionManager instance.
    Provides start, stop, and request handling methods.

    Examples:
        >>> # Test SessionManagerWrapper initialization
        >>> wrapper = SessionManagerWrapper()
        >>> wrapper
        <mcpgateway.transports.streamablehttp_transport.SessionManagerWrapper object at ...>
        >>> hasattr(wrapper, 'session_manager')
        True
        >>> hasattr(wrapper, 'stack')
        True
        >>> isinstance(wrapper.stack, AsyncExitStack)
        True
    """

    def __init__(self) -> None:
        """
        Initializes the session manager and the exit stack used for managing its lifecycle.

        Examples:
            >>> # Test initialization
            >>> wrapper = SessionManagerWrapper()
            >>> wrapper.session_manager is not None
            True
            >>> wrapper.stack is not None
            True
        """

        if settings.use_stateful_sessions:
            # Use Redis event store for single-worker stateful deployments
            if settings.cache_type == "redis" and settings.redis_url:
                event_store = RedisEventStore(max_events_per_stream=settings.streamable_http_max_events_per_stream, ttl=settings.streamable_http_event_ttl)
                logger.debug("Using RedisEventStore for stateful sessions (single-worker)")
            else:
                # Fall back to in-memory for single-worker or when Redis not available
                event_store = InMemoryEventStore()
                logger.warning("Using InMemoryEventStore - only works with single worker!")
            stateless = False
        else:
            event_store = None
            stateless = True

        self.session_manager = StreamableHTTPSessionManager(
            app=mcp_app,
            event_store=event_store,
            json_response=settings.json_response_enabled,
            stateless=stateless,
        )
        # JSON mode answers in one body, so progress has no channel. Modern requests that ask for progress use this SSE manager instead.
        self.progress_session_manager: StreamableHTTPSessionManager | None = None
        if settings.json_response_enabled:
            self.progress_session_manager = StreamableHTTPSessionManager(app=mcp_app, event_store=None, json_response=False, stateless=True)
        self.stack = AsyncExitStack()

    async def initialize(self) -> None:
        """
        Starts the Streamable HTTP session manager context.

        Examples:
            >>> # Test initialize method exists
            >>> wrapper = SessionManagerWrapper()
            >>> hasattr(wrapper, 'initialize')
            True
            >>> callable(wrapper.initialize)
            True
        """
        logger.debug("Initializing Streamable HTTP service")
        await self.stack.enter_async_context(self.session_manager.run())
        if self.progress_session_manager is not None:
            await self.stack.enter_async_context(self.progress_session_manager.run())

    async def shutdown(self) -> None:
        """
        Gracefully shuts down the Streamable HTTP session manager.

        Examples:
            >>> # Test shutdown method exists
            >>> wrapper = SessionManagerWrapper()
            >>> hasattr(wrapper, 'shutdown')
            True
            >>> callable(wrapper.shutdown)
            True
        """
        logger.debug("Stopping Streamable HTTP Session Manager...")
        await self.stack.aclose()

    @staticmethod
    async def _validate_server_id(match: "re.Match[str] | None", path: str, scope: Scope, receive: Receive, send: Send) -> str | None:
        """Validate and resolve the server_id from the request path.

        Args:
            match: Result of ``_SERVER_ID_RE.search(path)``.
            path: Original request path (``scope["modified_path"]``).
            scope: ASGI scope dict.
            receive: ASGI receive callable.
            send: ASGI send callable.

        Returns:
            The validated server_id string, ``None`` when the path is
            not server-scoped (legitimate global ``/mcp``), or the
            sentinel ``_REJECT`` when an error response has already been
            sent and the caller should return immediately.
        """
        if match:
            server_id = match.group("server_id")
            # SECURITY: Validate that the server_id exists in the database
            # to prevent unauthorized access via invalid server IDs.
            # Uses the shared BaseService.entity_exists() for a lightweight
            # EXISTS check — no row data is loaded.
            try:
                # First-Party
                from mcpgateway.services.server_service import server_service as _server_svc  # pylint: disable=import-outside-toplevel,no-name-in-module

                async with get_db() as db:
                    if not await _server_svc.entity_exists(db, server_id):
                        logger.warning("Invalid server ID in MCP request path: %s", server_id)
                        response = ORJSONResponse({"detail": "Server not found"}, status_code=404)
                        await response(scope, receive, send)
                        return _REJECT
            except Exception as e:
                logger.error("Failed to validate server ID %s: %s", server_id, e)
                response = ORJSONResponse({"detail": "Service unavailable — unable to verify server"}, status_code=503)
                await response(scope, receive, send)
                return _REJECT
            return server_id

        # SECURITY (defense-in-depth): If the path looks server-scoped but
        # the primary regex didn't capture a server_id (e.g. empty segment
        # /servers//mcp, or an encoding edge case), reject immediately
        # rather than falling through to unscoped global behaviour (#3891).
        if _SERVER_SCOPED_PATH_RE.search(path):
            logger.warning("Server-scoped MCP path with unparseable server ID rejected: %s", path)
            response = ORJSONResponse({"detail": "Invalid server identifier"}, status_code=404)
            await response(scope, receive, send)
            return _REJECT

        return None  # Legitimate unscoped /mcp path

    async def handle_streamable_http(  # noqa: PLR0911,PLR0912,PLR0915 — pylint: disable=too-many-return-statements,too-many-branches,too-many-statements,too-many-locals
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """
        Forwards an incoming ASGI request to the streamable HTTP session manager.

        Args:
            scope (Scope): ASGI scope object containing connection information.
            receive (Receive): ASGI receive callable.
            send (Send): ASGI send callable.

        Raises:
            Exception: Any exception raised during request handling is logged.

        Logs any exceptions that occur during request handling.

        Examples:
            >>> # Test handle_streamable_http method exists
            >>> wrapper = SessionManagerWrapper()
            >>> hasattr(wrapper, 'handle_streamable_http')
            True
            >>> callable(wrapper.handle_streamable_http)
            True

            >>> # Test method signature
            >>> import inspect
            >>> sig = inspect.signature(wrapper.handle_streamable_http)
            >>> list(sig.parameters.keys())
            ['scope', 'receive', 'send']
        """
        # Entry marker: zero-duration span so traces reveal how much time passed
        # between the request root span and the transport handler actually
        # beginning execution (event-loop / middleware scheduling delay).
        with create_span("mcp.transport.enter", {"http.route": scope.get("path", "")}):
            pass

        path = scope["modified_path"]
        # Uses precompiled regex for server ID extraction
        match = _SERVER_ID_RE.search(path)

        # Extract request headers from scope (ASGI provides bytes; normalize to lowercase for lookup).
        headers = _parse_mcp_scope_headers(scope)

        # Internal-forward bypass: only valid when session-affinity is enabled (the sole code path
        # that sets x-forwarded-internally). Gate on loopback source to prevent external spoofing.
        # Origin/Host checks are enforced at the /mcp mount level (MCPOriginHostGate),
        # so the logic is not duplicated here.
        _client = scope.get("client")
        _client_host = _client[0] if _client else None
        is_internally_forwarded = settings.mcpgateway_session_affinity_enabled and _client_host in ("127.0.0.1", "::1") and headers.get("x-forwarded-internally") == "true"

        # Log session info for debugging stateful sessions
        mcp_session_id = catalog_session_id(headers) or "not-provided"
        if mcp_session_id != "not-provided":
            set_trace_session_id(mcp_session_id)
        method = scope.get("method", "UNKNOWN")
        query_string = scope.get("query_string", b"").decode("utf-8")
        logger.debug("[STATEFUL] Streamable HTTP %s %s | MCP-Session-Id: %s | Query: %s | Stateful: %s", method, path, mcp_session_id, query_string, settings.use_stateful_sessions)

        # Note: mcp-session-id from client is used for gateway-internal session affinity
        # routing (stored in request_headers_var), but is NOT renamed or forwarded to
        # upstream servers - it's a gateway-side concept, not an end-to-end semantic header

        # Multi-worker session affinity: check if we should forward to another worker
        # This must happen BEFORE the SDK's session manager handles the request

        if settings.mcpgateway_session_affinity_enabled and mcp_session_id != "not-provided":
            try:
                # First-Party
                from mcpgateway.services.session_affinity import SessionAffinity  # pylint: disable=import-outside-toplevel

                if not SessionAffinity.is_valid_mcp_session_id(mcp_session_id):
                    logger.debug("Invalid MCP session id on Streamable HTTP request, skipping affinity")
                    mcp_session_id = "not-provided"
            except Exception as exc:
                # A real failure here (pool import broken, DB/Redis timeout in
                # a future validator) would otherwise be silently rendered as
                # the #4205 405 with no log line. Warn at least once per
                # request so ops can correlate a 405 storm with the root
                # cause; we still fall through to treat the session as
                # unprovided (the safe behaviour) rather than 5xx'ing.
                logger.warning(
                    "Session id validation failed; treating request as session-less: %s",
                    exc,
                )
                mcp_session_id = "not-provided"

        # Log session manager ID for debugging
        logger.debug("[SESSION_MGR_DEBUG] Manager ID: %s", id(self.session_manager))

        # Enforce server access parity for server-scoped Streamable HTTP MCP routes.
        # This mirrors /servers/{id}/sse and /servers/{id}/message guards.
        user_context = user_context_var.get()
        if match and _should_enforce_streamable_rbac(user_context):
            _server_id = match.group("server_id")
            has_server_access = await _check_streamable_permission(
                user_context=user_context,
                permission="servers.use",
                check_any_team=_check_any_team_for_server_scoped_rbac(user_context, _server_id),
            )
            if not has_server_access:
                response = ORJSONResponse(
                    {"detail": _ACCESS_DENIED_MSG},
                    status_code=HTTP_403_FORBIDDEN,
                )
                await response(scope, receive, send)
                return

        # SECURITY: Validate server existence early — before affinity routing
        # can shortcut to /rpc, which checks token scoping but not server
        # existence.  Without this, nonexistent server IDs that reach the
        # affinity branches would bypass the 404 and get empty-scoped results.
        validated = await self._validate_server_id(match, path, scope, receive, send)
        if validated is _REJECT:
            return

        # GET /mcp: server→client stream per MCP Streamable HTTP spec
        # ("Listening for messages from the server"). Three short-circuit
        # rejections live here, then the spec-conformant SSE handler takes
        # over (ADR-052).
        #
        # Rejections preserved from the #4205 era:
        #   * stateful sessions disabled globally → 405
        #     (no event-store infrastructure to anchor a stream against)
        #   * no Mcp-Session-Id → 405
        #     (the spec requires a session for the GET stream)
        # Plus one operator kill switch:
        #   * mcp_get_stream_enabled=False → 405 (deliberate disable)
        #
        # All emit `Allow: POST, DELETE` so the client knows the resource is
        # real. Placed after server-id validation and RBAC so bogus server
        # IDs still 404 and unauthorized callers still 403 before we
        # advertise the endpoint.
        if method == "GET" and (not settings.use_stateful_sessions or not settings.mcp_get_stream_enabled or mcp_session_id == "not-provided"):
            if not settings.use_stateful_sessions:
                detail = "Stateful sessions disabled on this gateway; passive SSE stream is not available."
                reject_outcome = "stateful_disabled"
            elif not settings.mcp_get_stream_enabled:
                detail = "GET /mcp stream disabled by operator (MCP_GET_STREAM_ENABLED=False)."
                reject_outcome = "feature_disabled"
            else:
                detail = "Passive SSE stream requires an Mcp-Session-Id from a prior initialize."
                reject_outcome = "no_session_id"
            transport_get_rejected_counter.labels(outcome=reject_outcome).inc()
            # Log level split by reason: stateful-disabled and feature-disabled
            # are operator-facing config conditions (warn); missing session id
            # is routine probing from strict MCP clients before `initialize`
            # and would flood info-level logs (debug).
            if reject_outcome == "stateful_disabled":
                logger.warning("Rejecting GET %s with 405 — stateful sessions disabled", path)
            elif reject_outcome == "feature_disabled":
                logger.warning("Rejecting GET %s with 405 — GET stream feature disabled (mcp_get_stream_enabled=False)", path)
            else:
                logger.debug("Rejecting GET %s with 405 — no session id presented", path)
            response = ORJSONResponse(
                {"detail": detail},
                status_code=405,
                headers={"Allow": "POST, DELETE"},
            )
            await response(scope, receive, send)
            return

        # GET /mcp with a valid session — spec-conformant SSE stream.
        if method == "GET":
            # Gate on session ownership before opening the SSE channel.
            # Without this, any authenticated caller who knows another
            # user's Mcp-Session-Id can subscribe to that session's
            # server-initiated traffic (notifications, sampling, progress
            # events) — and can also pin the rightful owner out of the
            # single-listener slot until TTL expiry. Mirrors the gate
            # that POST and DELETE already apply downstream.
            session_allowed, deny_status, deny_detail = await _validate_streamable_session_access(
                mcp_session_id=mcp_session_id,
                user_context=user_context,
                rpc_method=None,
            )
            if not session_allowed:
                transport_get_rejected_counter.labels(outcome="session_denied").inc()
                logger.warning(
                    "Rejecting GET %s with %s — session ownership check failed for %s",
                    path,
                    deny_status,
                    mcp_session_id,
                )
                response = ORJSONResponse({"detail": deny_detail}, status_code=deny_status)
                await response(scope, receive, send)
                return
            await _handle_get_stream(
                scope=scope,
                receive=receive,
                send=send,
                mcp_session_id=mcp_session_id,
                last_event_id=headers.get("last-event-id"),
                accept=headers.get("accept", ""),
            )
            return

        # Deterministic stateful lifecycle close:
        # When a valid MCP session ID is provided for DELETE, perform explicit
        # ownership-checked teardown instead of relying on SDK manager behavior.
        if method == "DELETE" and settings.use_stateful_sessions and mcp_session_id != "not-provided":
            status_code, payload = await _close_streamable_http_session(
                mcp_session_id=mcp_session_id,
                user_context=user_context,
            )
            await _send_streamable_http_json_response(send, status_code=status_code, payload=payload)
            return

        if is_internally_forwarded:
            logger.debug("[HTTP_AFFINITY_FORWARDED] Received forwarded request | Method: %s | Session: %s", method, mcp_session_id)

            # Only route POST requests with JSON-RPC body to /rpc
            # DELETE and other methods should return success (session cleanup is local)
            if method != "POST":
                logger.debug("[HTTP_AFFINITY_FORWARDED] Non-POST method, returning 200 OK")
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"jsonrpc":"2.0","result":{}}'})
                return

            # For POST requests, bypass SDK session manager and use /rpc directly
            # This avoids SDK's session cleanup issues while maintaining stateful upstream connections
            try:
                # Read request body
                body_parts = []
                while True:
                    message = await receive()
                    if message["type"] == "http.request":
                        body_parts.append(message.get("body", b""))
                        if not message.get("more_body", False):
                            break
                    elif message["type"] == "http.disconnect":
                        return
                body = b"".join(body_parts)

                if not body:
                    logger.debug("[HTTP_AFFINITY_FORWARDED] Empty body, returning 202 Accepted")
                    await send({"type": "http.response.start", "status": 202, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                    return

                json_body = orjson.loads(body)
                rpc_method = json_body.get("method", "")
                logger.debug("[HTTP_AFFINITY_FORWARDED] Routing to /rpc | Method: %s", rpc_method)

                session_allowed, deny_status, deny_detail = await _validate_streamable_session_access(
                    mcp_session_id=mcp_session_id,
                    user_context=user_context,
                    rpc_method=rpc_method,
                )
                if not session_allowed:
                    response = ORJSONResponse({"detail": deny_detail}, status_code=deny_status)
                    await response(scope, receive, send)
                    return

                # Notifications don't need /rpc routing - just acknowledge
                if rpc_method.startswith("notifications/"):
                    logger.debug("[HTTP_AFFINITY_FORWARDED] Notification, returning 202 Accepted")
                    await send({"type": "http.response.start", "status": 202, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                    return

                # Inject server_id from URL path into params for /rpc routing
                if match:
                    server_id = match.group("server_id")
                    if not isinstance(json_body.get("params"), dict):
                        json_body["params"] = {}
                    json_body["params"]["server_id"] = server_id
                    # Re-serialize body with injected server_id
                    body = orjson.dumps(json_body)
                    logger.debug("[HTTP_AFFINITY_FORWARDED] Injected server_id %s into /rpc params", server_id)

                rpc_headers = {
                    "content-type": "application/json",
                    "x-mcp-session-id": mcp_session_id,  # Pass session for upstream affinity
                    "x-forwarded-internally": "true",  # Prevent infinite forwarding loops
                }
                # Preserve the inbound gateway auth header (default: Authorization,
                # or AUTH_HEADER_NAME when customized) so the CSRF bearer short-circuit
                # keys on it. The trusted endpoint itself authenticates via the encoded
                # auth context, not this header; hardcoding "authorization" would drop
                # auth on deployments using a custom AUTH_HEADER_NAME.
                _gw_auth_lower = _resolve_auth_header_name(settings).lower()
                if _gw_auth_lower in headers:
                    rpc_headers[_gw_auth_lower] = headers[_gw_auth_lower]
                # Forward passthrough headers for upstream MCP servers (see #3640).
                # First-Party
                from mcpgateway.auth_context import encode_internal_mcp_auth_context  # pylint: disable=import-outside-toplevel
                from mcpgateway.utils.passthrough_headers import safe_extract_and_filter_for_loopback  # pylint: disable=import-outside-toplevel

                rpc_headers.update(safe_extract_and_filter_for_loopback(headers))
                if gateway_id := extract_gateway_id_from_headers(headers):
                    rpc_headers[GATEWAY_ID_HEADER.lower()] = gateway_id

                # Dispatch IN-PROCESS to the trusted internal endpoint so it executes in
                # this worker (the session owner) rather than scattering over the shared
                # socket. The edge identity established on this request is encoded and
                # carried as the auth context; this is in-process (no Redis hop), so no
                # signature is required.
                encoded_auth_context = encode_internal_mcp_auth_context(get_streamable_http_auth_context())
                response = await post_rpc_in_process(content=body, headers=rpc_headers, timeout=30.0, auth_context=encoded_auth_context)

                # Return response to client
                response_headers = [
                    (b"content-type", b"application/json"),
                ]
                if mcp_session_id != "not-provided":
                    response_headers.append((b"mcp-session-id", mcp_session_id.encode()))

                await send(
                    {
                        "type": "http.response.start",
                        "status": response.status_code,
                        "headers": response_headers,
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": response.content,
                    }
                )
                logger.debug("[HTTP_AFFINITY_FORWARDED] Response sent | Status: %s", response.status_code)
                return
            except Exception as e:
                logger.error("[HTTP_AFFINITY_FORWARDED] Error routing to /rpc: %s", e)
                # Fall through to SDK handling as fallback

        if settings.mcpgateway_session_affinity_enabled and settings.use_stateful_sessions and mcp_session_id != "not-provided" and not is_internally_forwarded:
            try:
                # First-Party - lazy import to avoid circular dependencies
                # First-Party
                from mcpgateway.services.session_affinity import get_session_affinity, get_worker_id  # pylint: disable=import-outside-toplevel

                pool = get_session_affinity()
                with create_span("mcp.affinity.check", {"mcp.session_id": mcp_session_id[:8], "mcp.affinity.worker_id": get_worker_id()}) as affinity_span:
                    # The span wraps the Redis owner lookup itself — that round-trip
                    # is the latency this instrumentation exists to measure.
                    owner = await pool.get_session_owner(mcp_session_id)
                    if affinity_span is not None:
                        set_span_attribute(affinity_span, "mcp.affinity.owner", owner or "none")
                        set_span_attribute(affinity_span, "mcp.affinity.decision", "forward" if (owner and owner != get_worker_id()) else "local")
                logger.debug("[HTTP_AFFINITY_CHECK] Worker %s | Session %s... | Owner from Redis: %s", get_worker_id(), mcp_session_id[:8], owner)

                if owner and owner != get_worker_id():
                    # Session owned by another worker - forward the entire HTTP request
                    logger.info("[HTTP_AFFINITY] Worker %s | Session %s... | Owner: %s | Forwarding HTTP request", get_worker_id(), mcp_session_id[:8], owner)

                    # Package the edge-validated identity so the owner can dispatch via
                    # the trusted internal /_internal/mcp/rpc endpoint without
                    # re-authenticating, letting OAuth and public-only sessions survive.
                    # First-Party
                    from mcpgateway.auth_context import encode_internal_mcp_auth_context  # pylint: disable=import-outside-toplevel

                    encoded_auth_context = encode_internal_mcp_auth_context(get_streamable_http_auth_context())

                    # Read request body
                    body_parts = []
                    while True:
                        message = await receive()
                        if message["type"] == "http.request":
                            body_parts.append(message.get("body", b""))
                            if not message.get("more_body", False):
                                break
                        elif message["type"] == "http.disconnect":
                            return
                    body = b"".join(body_parts)

                    # Forward to owner worker
                    with create_span("mcp.affinity.forward_http", {"mcp.session_id": mcp_session_id[:8], "mcp.affinity.owner": owner}):
                        response = await pool.forward_to_owner(
                            owner_worker_id=owner,
                            mcp_session_id=mcp_session_id,
                            method=method,
                            path=path,
                            headers=inject_trace_context_headers(headers),
                            body=body,
                            query_string=query_string,
                            auth_context=encoded_auth_context,
                        )

                    if response:
                        # Send forwarded response back to client
                        # Note: Content-Length is NOT manually added to allow compression
                        # middleware to set it correctly after compression (issue #5457).
                        # We filter out transfer-encoding, content-encoding, and content-length
                        # from the forwarded headers to let the middleware handle them.
                        response_headers = [(k.encode(), v.encode()) for k, v in response["headers"].items() if k.lower() not in ("transfer-encoding", "content-encoding", "content-length")]

                        await send(
                            {
                                "type": "http.response.start",
                                "status": response["status"],
                                "headers": response_headers,
                            }
                        )
                        await send(
                            {
                                "type": "http.response.body",
                                "body": response["body"],
                            }
                        )
                        logger.debug("[HTTP_AFFINITY] Worker %s | Session %s... | Forwarded response sent to client", get_worker_id(), mcp_session_id[:8])
                        return

                    # Forwarding failed - fall through to local handling
                    # This may result in "session not found" but it's better than no response
                    logger.debug("[HTTP_AFFINITY] Worker %s | Session %s... | Forwarding failed, falling back to local", get_worker_id(), mcp_session_id[:8])

                elif owner == get_worker_id() and method == "POST":
                    # We own this session - route POST requests to /rpc to avoid SDK session issues
                    # The SDK's _server_instances gets cleared between requests, so we can't rely on it
                    logger.debug("[HTTP_AFFINITY_LOCAL] Worker %s | Session %s... | Owner is us, routing to /rpc", get_worker_id(), mcp_session_id[:8])

                    # Read request body
                    body_parts = []
                    while True:
                        message = await receive()
                        if message["type"] == "http.request":
                            body_parts.append(message.get("body", b""))
                            if not message.get("more_body", False):
                                break
                        elif message["type"] == "http.disconnect":
                            return
                    body = b"".join(body_parts)

                    if not body:
                        logger.debug("[HTTP_AFFINITY_LOCAL] Empty body, returning 202 Accepted")
                        await send({"type": "http.response.start", "status": 202, "headers": []})
                        await send({"type": "http.response.body", "body": b""})
                        return

                    # Parse JSON-RPC and route to /rpc
                    try:
                        json_body = orjson.loads(body)
                        rpc_method = json_body.get("method", "")
                        logger.debug("[HTTP_AFFINITY_LOCAL] Routing to /rpc | Method: %s", rpc_method)

                        session_allowed, deny_status, deny_detail = await _validate_streamable_session_access(
                            mcp_session_id=mcp_session_id,
                            user_context=user_context,
                            rpc_method=rpc_method,
                        )
                        if not session_allowed:
                            response = ORJSONResponse({"detail": deny_detail}, status_code=deny_status)
                            await response(scope, receive, send)
                            return

                        # Notifications don't need /rpc routing
                        if rpc_method.startswith("notifications/"):
                            logger.debug("[HTTP_AFFINITY_LOCAL] Notification, returning 202 Accepted")
                            await send({"type": "http.response.start", "status": 202, "headers": []})
                            await send({"type": "http.response.body", "body": b""})
                            return

                        # Inject server_id from URL path into params for /rpc routing
                        if match:
                            server_id = match.group("server_id")
                            if not isinstance(json_body.get("params"), dict):
                                json_body["params"] = {}
                            json_body["params"]["server_id"] = server_id
                            # Re-serialize body with injected server_id
                            body = orjson.dumps(json_body)
                            logger.debug("[HTTP_AFFINITY_LOCAL] Injected server_id %s into /rpc params", server_id)

                        # Owner-direct path: dispatch to the trusted internal
                        # /_internal/mcp/rpc endpoint via the shared helper (carries trust
                        # headers, edge auth context, and the active W3C trace context),
                        # so OAuth and public-only sessions are honored without
                        # re-authenticating against public /rpc (JWTs/cookies only).
                        # First-Party
                        from mcpgateway.auth_context import encode_internal_mcp_auth_context  # pylint: disable=import-outside-toplevel
                        from mcpgateway.utils.passthrough_headers import safe_extract_and_filter_for_loopback  # pylint: disable=import-outside-toplevel

                        rpc_headers = {
                            "content-type": "application/json",
                            "x-mcp-session-id": mcp_session_id,
                        }
                        # Preserve the bearer under the configured auth header (AUTH_HEADER_NAME),
                        # not a hardcoded "authorization": the CSRF bearer short-circuit keys on
                        # the configured header, so a custom header would otherwise be dropped.
                        # This is defense-in-depth; the endpoint trusts the auth-context above.
                        _auth_header_name = _resolve_auth_header_name(settings).lower()
                        _original_auth = headers.get(_auth_header_name) or headers.get(_resolve_auth_header_name(settings))
                        if _original_auth:
                            rpc_headers[_auth_header_name] = _original_auth
                        # Forward passthrough headers for upstream MCP servers (see #3640).
                        rpc_headers.update(safe_extract_and_filter_for_loopback(headers))
                        if gateway_id := extract_gateway_id_from_headers(headers):
                            rpc_headers[GATEWAY_ID_HEADER.lower()] = gateway_id

                        # Dispatch in-process so the request runs on this worker, the
                        # session owner that holds the bound upstream session, instead of
                        # looping back over the shared socket to a random worker.
                        response = await post_rpc_in_process(
                            content=body,
                            headers=rpc_headers,
                            timeout=settings.mcpgateway_pool_rpc_forward_timeout,
                            auth_context=encode_internal_mcp_auth_context(get_streamable_http_auth_context()),
                        )

                        # Note: Content-Length is NOT manually set to allow compression
                        # middleware to set it correctly after compression (issue #5457)
                        response_headers = [
                            (b"content-type", b"application/json"),
                            (b"mcp-session-id", mcp_session_id.encode()),
                        ]

                        await send(
                            {
                                "type": "http.response.start",
                                "status": response.status_code,
                                "headers": response_headers,
                            }
                        )
                        await send(
                            {
                                "type": "http.response.body",
                                "body": response.content,
                            }
                        )
                        logger.debug("[HTTP_AFFINITY_LOCAL] Response sent | Status: %s", response.status_code)
                        return
                    except Exception as e:
                        logger.error("[HTTP_AFFINITY_LOCAL] Error routing to /rpc: %s", e)
                        # Fall through to SDK handling as fallback

            except RuntimeError:
                # Pool not initialized - proceed with local handling
                pass
            except Exception as e:
                logger.debug("Session affinity check failed, proceeding locally: %s", e)

        # Store headers in context for tool invocations
        # Enrich with session ID BEFORE SDK handling so tool invocations can access it
        # Set request_headers_var BEFORE server_id_var to ensure ContextVars are captured together
        enriched_headers = dict(headers)

        # Carry the active W3C trace context across the SDK task boundary: the
        # session task group was created at startup, so handler tasks never see
        # this request's contextvars. Everything downstream (tool handler,
        # affinity forward envelope, trusted-internal dispatch) reads these headers.
        enriched_headers = inject_trace_context_headers(enriched_headers)
        request_headers_var.set(enriched_headers)

        server_id_var.set(validated)

        # For session ownership: wrap send to capture session ID from response headers
        # This allows us to register ownership for new sessions created by the SDK.
        # Capture is gated on stateful sessions (not multi-worker affinity): the
        # logical-owner claim below must fire on single-node deployments too.
        captured_session_id: Optional[str] = None

        async def send_with_capture(message: Dict[str, Any]) -> None:
            """Wrap ASGI send to capture session ID from response headers.

            Args:
                message: ASGI message dict.
            """
            nonlocal captured_session_id
            if message["type"] == "http.response.start" and settings.use_stateful_sessions:
                # Look for mcp-session-id in response headers
                response_headers = message.get("headers", [])
                for header_name, header_value in response_headers:
                    if isinstance(header_name, bytes):
                        header_name = header_name.decode("latin-1")
                    if isinstance(header_value, bytes):
                        header_value = header_value.decode("latin-1")
                    if header_name.lower() == "mcp-session-id":
                        captured_session_id = header_value
                        break
            await send(message)

        # Propagate middleware-resolved context via ASGI scope so that MCP
        # handlers can retrieve it even when ContextVars are lost (the SDK's
        # task group was created at startup, so spawned handler tasks inherit
        # the startup context rather than the per-request context).
        scope[_MCPGATEWAY_CONTEXT_KEY] = {
            "server_id": server_id_var.get(),
            "request_headers": enriched_headers,
            "user_context": user_context,
        }

        buffered_request_body = bytearray()
        initialize_span_cm: Optional[ContextManager[Any]] = None
        initialize_span_stack: Optional[ExitStack] = None
        initialize_span_active = False

        async def receive_with_initialize_trace() -> Dict[str, Any]:
            """Capture initialize requests so the public MCP handshake is traced.

            Returns:
                The next ASGI receive message, with initialize payloads recorded so
                tracing can wrap the SDK-managed handshake path.
            """
            nonlocal initialize_span_cm, initialize_span_stack, initialize_span_active
            message = await receive()
            if method == "POST" and not initialize_span_active and message.get("type") == "http.request":
                buffered_request_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    initialize_span_cm = _maybe_open_initialize_span(
                        bytes(buffered_request_body),
                        mcp_session_id=mcp_session_id,
                        server_id=validated,
                    )
                    if initialize_span_cm is not None:
                        initialize_span_stack = ExitStack()
                        initialize_span_stack.enter_context(initialize_span_cm)
                        initialize_span_active = True
            return message

        # ADR-052: server-initiated request response interception.
        # When this session has any pending RequestResponder waiting for a
        # downstream reply, peek at this POST body. If it's a JSON-RPC
        # response whose id matches a pending entry, route it directly to
        # NotificationService.complete_request and short-circuit the SDK.
        # Otherwise replay the buffered body to the SDK transparently.
        # Only triggered when there's at least one pending request — the
        # common case (zero pending) takes the streaming-receive fast path.
        _notif_svc = _resolve_intercept_target(method, mcp_session_id)
        is_mcp_path = path == "/mcp" or path.endswith("/mcp") or _SERVER_SCOPED_PATH_RE.search(path) is not None
        # check if modern era request
        _pv_header = headers.get("mcp-protocol-version")
        is_modern_era_request = _is_modern_protocol(_pv_header)
        if _notif_svc is not None:
            # Authorize the caller against the session BEFORE touching the
            # body or matching the held responder. Without this, an
            # authenticated user who knows the victim's ``Mcp-Session-Id``
            # plus a pending JSON-RPC ``id`` could POST a forged response
            # here and ``complete_request`` would accept it (202) — the
            # SDK's normal POST validation runs only when interception
            # falls through, so the bypass would never reach it.
            session_allowed, deny_status, deny_detail = await _validate_streamable_session_access(
                mcp_session_id=mcp_session_id,
                user_context=user_context,
                rpc_method=None,
            )
            if not session_allowed:
                logger.warning(
                    "POST %s denied by session-ownership check during interception (%s)",
                    mcp_session_id,
                    deny_status,
                )
                response = ORJSONResponse({"detail": deny_detail}, status_code=deny_status)
                await response(scope, receive, send)
                return
            peek = await _maybe_intercept_response_post(
                receive=receive,
                mcp_session_id=mcp_session_id,
                notification_service=_notif_svc,
            )
            outcome, receive = await _dispatch_peek_outcome(
                peek,
                receive,
                send,
                accepted_body=b"{}",
                log_label="response interception",
                log_context=mcp_session_id,
            )
            if outcome is not _PeekDispatchOutcome.FALLTHROUGH:
                return

        # JSON-RPC method dispatch should still be able to report a true
        # "method not found" error when a client probes an unknown method
        # without a usable Streamable HTTP session. The SDK validates the
        # missing Mcp-Session-Id before method dispatch and would otherwise
        # collapse this case to -32600 "Missing session ID". Peek only small,
        # single-message JSON-RPC requests; known methods and malformed/large
        # bodies fall through to the SDK's normal transport/session checks.
        if method == "POST" and mcp_session_id == "not-provided" and is_mcp_path and not is_internally_forwarded and not is_modern_era_request:
            peek = await _drain_request_body(receive)
            if peek.disconnected:
                logger.debug("POST %s aborted by client mid-body (unknown-method peek); not replaying", path)
                return
            if peek.body is None:  # type-narrow for mypy; invariant rules this out unless disconnected
                return
            if not peek.too_large:
                try:
                    payload = orjson.loads(peek.body)
                except orjson.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict):
                    rpc_method = payload.get("method")
                    if isinstance(rpc_method, str) and "id" in payload and "/" in rpc_method and not _is_known_mcp_request_method(rpc_method):
                        await _send_streamable_http_json_response(
                            send,
                            status_code=200,
                            payload={
                                "jsonrpc": "2.0",
                                "error": {"code": -32601, "message": f"Method not found: {rpc_method}"},
                                "id": payload.get("id"),
                            },
                        )
                        return
            receive = _make_replay_receive(
                peek.body,
                receive,
                replay_tail=peek.replay_tail,
                replay_tail_more_body=peek.replay_tail_more_body,
            )

        # Spec-mandated notification short-circuit. JSON-RPC 2.0 + MCP
        # Streamable HTTP: a notification (a request without an ``id``) is
        # fire-and-forget — the server MUST NOT respond to it, and the spec
        # acknowledges receipt with 202 Accepted regardless of session state.
        # The MCP SDK's ``_validate_session`` enforces session-id presence
        # for *every* POST and 400s here, which violates the notification
        # rule. We peek the body only when no session id was presented (the
        # common notification case is the post-init `notifications/initialized`
        # round trip) on an MCP path — POSTs with a session id keep the
        # streaming-receive fast path; non-MCP paths are not ours to peek
        # (and may legitimately have no body / non-JSON body). Single-message
        # bodies only; batches fall through to the SDK in case it ever grows
        # proper batch handling.
        # Skip when the affinity-forwarded path has already consumed the
        # receive (it reads the body itself for the /rpc forward and
        # falls through to the SDK on failure). Re-reading would observe
        # an http.disconnect from the now-exhausted original receive and
        # short-circuit the SDK fallback that the trusted-internal flow
        # depends on. Forwarded requests already carry an Mcp-Session-Id
        # in production, but tests exercise the no-session forwarded path
        # so the gate is needed.
        if method == "POST" and mcp_session_id == "not-provided" and is_mcp_path and not is_internally_forwarded and not is_modern_era_request:
            peek = await _maybe_short_circuit_notification(receive)
            outcome, receive = await _dispatch_peek_outcome(
                peek,
                receive,
                send,
                accepted_body=b"",
                log_label="notification short-circuit",
                log_context=path,
            )
            if outcome is not _PeekDispatchOutcome.FALLTHROUGH:
                return

        session_manager = self.session_manager
        if (
            self.progress_session_manager is not None
            and method == "POST"
            and not is_internally_forwarded
            and _has_single_modern_protocol_version(scope)
            and _accepts_event_stream(headers.get("accept", ""))
        ):
            peek = await _drain_request_body(receive)
            outcome, receive = await _dispatch_peek_outcome(peek, receive, send, accepted_body=b"", log_label="progress stream routing", log_context=path)
            if outcome is not _PeekDispatchOutcome.FALLTHROUGH:
                return
            if not peek.too_large and _requests_progress_stream(peek.body):
                session_manager = self.progress_session_manager

        span_exit_exc: tuple[Any, Any, Any] = (None, None, None)

        try:
            await session_manager.handle_request(scope, receive_with_initialize_trace, send_with_capture)
            logger.debug("[STATEFUL] Streamable HTTP request completed successfully | Session: %s", mcp_session_id)

            # Register ownership for the session we just handled
            # This captures both existing sessions (mcp_session_id from request)
            # and new sessions (captured_session_id from response)
            logger.debug(
                "[HTTP_AFFINITY_DEBUG] affinity_enabled=%s stateful=%s captured=%s mcp_session_id=%s",
                settings.mcpgateway_session_affinity_enabled,
                settings.use_stateful_sessions,
                captured_session_id,
                mcp_session_id,
            )
            # Two distinct writes happen here:
            #
            #   * Claim the *logical owner* in the shared session registry.
            #     This is what `_validate_streamable_session_access` reads on
            #     subsequent POST/DELETE/GET requests, so it MUST fire whether
            #     or not multi-worker affinity is enabled — single-node
            #     deployments still need ownership recorded for the GET-stream
            #     gate to recognise the legitimate owner.
            #
            #   * Register the *worker-affinity* mapping. This only matters
            #     when multi-worker affinity is on and stays gated.
            session_to_register: Optional[str] = None
            requester_email = user_context.get("email") if isinstance(user_context, dict) else None
            if settings.use_stateful_sessions:
                if captured_session_id:
                    session_to_register = captured_session_id
                    if requester_email:
                        effective_owner = await _claim_streamable_session_owner(captured_session_id, requester_email)
                        if effective_owner and effective_owner != requester_email and not bool(user_context.get("is_admin", False)):
                            logger.warning(
                                "Session owner mismatch for %s... (requester=%s, owner=%s)",
                                captured_session_id[:8],
                                requester_email,
                                effective_owner,
                            )
                elif mcp_session_id != "not-provided":
                    # Existing client-provided IDs may only refresh ownership
                    # when they are already bound to the caller's principal.
                    session_allowed, _deny_status, _deny_detail = await _validate_streamable_session_access(
                        mcp_session_id=mcp_session_id,
                        user_context=user_context,
                        rpc_method=None,
                    )
                    if session_allowed:
                        session_to_register = mcp_session_id

            logger.debug(
                "[HTTP_AFFINITY_DEBUG] affinity_enabled=%s stateful=%s captured=%s mcp_session_id=%s session_to_register=%s",
                settings.mcpgateway_session_affinity_enabled,
                settings.use_stateful_sessions,
                captured_session_id,
                mcp_session_id,
                session_to_register,
            )
            if session_to_register and settings.mcpgateway_session_affinity_enabled:
                try:
                    # First-Party - lazy import to avoid circular dependencies
                    # First-Party
                    from mcpgateway.services.session_affinity import get_session_affinity, get_worker_id  # pylint: disable=import-outside-toplevel

                    pool = get_session_affinity()
                    await pool.register_session_owner(session_to_register)
                    logger.debug(
                        "[HTTP_AFFINITY_SDK] Worker %s | Session %s... | Registered ownership after SDK handling",
                        get_worker_id(),
                        session_to_register[:8],
                    )
                except Exception as e:
                    logger.debug("[HTTP_AFFINITY_DEBUG] Exception during registration: %s", e)
                    logger.warning("Failed to register session ownership: %s", e)

        except anyio.ClosedResourceError:
            # Expected when client closes one side of the stream (normal lifecycle)
            logger.debug("Streamable HTTP connection closed by client (ClosedResourceError)")
        except Exception as e:
            span_exit_exc = (type(e), e, e.__traceback__)
            logger.error("[STATEFUL] Streamable HTTP request failed | Session: %s | Error: %s", mcp_session_id, e)
            logger.exception("Error handling streamable HTTP request: %s", e)
            raise
        finally:
            if initialize_span_active and initialize_span_stack is not None:
                initialize_span_stack.__exit__(*span_exit_exc)


# ------------------------- Authentication for /mcp routes ------------------------------


def _set_user_identity_from_dict(ctx: dict[str, Any]) -> None:
    """Build a UserContext from the user_context dict and store it in user_identity_var.

    Args:
        ctx: User context dictionary with email, is_admin, teams, auth_method keys.
    """
    # Standard
    from datetime import datetime, timezone  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.auth_context import get_user_id  # pylint: disable=import-outside-toplevel

    email = ctx.get("email")
    if email:
        user_identity_var.set(
            UserContext(
                user_id=get_user_id(ctx),
                email=email,
                is_admin=ctx.get("is_admin", False),
                teams=ctx.get("teams"),
                auth_method=ctx.get("auth_method", "bearer"),
                authenticated_at=datetime.now(timezone.utc),
            )
        )


async def _set_proxy_user_context(proxy_user: str) -> dict[str, Any] | None:
    """Authenticate a proxy-identified user and set per-request transport context.

    Performs a DB lookup via EmailAuthService, resolves team/admin state via
    :func:`mcpgateway.auth._resolve_teams_from_db`, enforces ``is_active``, and
    handles the platform-admin bootstrap (``REQUIRE_USER_IN_DB=False`` + email
    matches ``settings.platform_admin_email``).  On success, sets
    ``user_context_var``, user identity, and trace context.  Mirrors the REST
    ``_authenticate_proxy_user`` helper in ``verify_credentials.py`` so that
    trusted-proxy MCP clients receive the same DB-backed team/admin resolution
    as REST admin/API callers (fixes #4262 on the primary MCP transport path).

    Args:
        proxy_user: Email address supplied by the trusted upstream proxy via
            ``settings.proxy_user_header``.

    Returns:
        ``None`` on success.  On failure, returns a dict with ``detail`` (str)
        and optional ``headers`` (dict) suitable for passing to
        ``_StreamableHttpAuthHandler._send_error`` to produce a 401 response.
    """
    # First-Party
    from mcpgateway.auth import _resolve_teams_from_db  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.email_auth_service import EmailAuthService  # pylint: disable=import-outside-toplevel

    # Use the module-local async get_db() context manager (line 721) rather than
    # mcpgateway.db.get_db: it provides proper cancellation handling for MCP
    # handlers cancelled mid-auth (client disconnect, timeout).
    async with get_db() as db:
        auth_service = EmailAuthService(db)
        user_info = await auth_service.get_user_by_email(proxy_user)

        if user_info:
            # Enforce account-active check (matches JWT path in _enforce_revocation_and_active_user).
            # A disabled user - including a disabled admin - must not be able to authenticate via
            # trusted-proxy mode and inherit their pre-disable authorizations.
            if not user_info.is_active:
                return {"detail": "Account disabled", "headers": {"WWW-Authenticate": "Bearer"}}

            token_teams = await _resolve_teams_from_db(proxy_user, user_info)
            is_admin = user_info.is_admin
        else:
            platform_admin_email = getattr(settings, "platform_admin_email", "admin@example.com")
            if not settings.require_user_in_db and proxy_user == platform_admin_email:
                token_teams = None  # Admin bypass
                is_admin = True
            else:
                return {"detail": "User not found in database", "headers": {"WWW-Authenticate": "Bearer"}}

        # Trusted proxy auth is DB/header-derived, not JWT-derived, so there is no token exp claim to clamp.
        _proxy_ctx: dict[str, Any] = {
            "user_id": proxy_user,
            "email": proxy_user,
            "teams": token_teams,  # None for admin bypass, [] for public-only, or list of team IDs
            "is_authenticated": True,
            "is_admin": is_admin,
            "permission_is_admin": is_admin,
            "auth_method": "proxy",
            "token_use": "session",  # nosec B105 - Not a password; JWT claim type. DB-backed team resolution.
        }
        user_context_var.set(_proxy_ctx)
        _set_user_identity_from_dict(_proxy_ctx)
        # For trace context, admin bypass (teams=None) is represented as [] to match the existing
        # pre-authentication contract of set_trace_context_from_teams.
        set_trace_context_from_teams(token_teams or [], user_email=proxy_user, is_admin=is_admin, auth_method="proxy")
        return None


def get_streamable_http_auth_context() -> dict[str, Any]:
    """Return the current StreamableHTTP auth context for trusted internal forwarding.

    Trusted internal dispatch uses this to carry already-authenticated MCP request
    context so the internal dispatcher does not need to repeat JWT verification and
    team normalization on the hot path.

    Returns:
        A shallow copy of the trusted auth context fields that may be forwarded
        across the internal MCP seam.
    """
    user_context = user_context_var.get()
    if not isinstance(user_context, dict):
        return {}

    forwarded: dict[str, Any] = {}
    for key in (
        "user_id",
        "email",
        "teams",
        "team_name",
        "is_authenticated",
        "is_admin",
        "auth_method",
        "exp",
        "token_use",
        "permission_is_admin",
        "scoped_permissions",
        "scoped_server_id",
        "oauth_server_id",
        "oauth_config_generation",
    ):
        if key not in user_context:
            continue
        value = user_context[key]
        if isinstance(value, list):
            forwarded[key] = list(value)
        else:
            forwarded[key] = value
    return forwarded


class _StreamableHttpAuthHandler:
    """Per-request handler that authenticates MCP StreamableHTTP requests.

    Encapsulates the ASGI triple (scope, receive, send) so that helper methods
    can send error responses without threading these values through every call.
    """

    __slots__ = ("scope", "receive", "send", "request_path")

    def __init__(self, scope: Any, receive: Any, send: Any, *, request_path: str | None = None) -> None:
        """Initialize the authentication handler.

        Args:
            scope: Original ASGI request scope.
            receive: ASGI receive callable.
            send: ASGI send callable.
            request_path: Optional app-relative path used only for route checks.
                The original scope remains unchanged.
        """
        self.scope = scope
        self.receive = receive
        self.send = send
        scope_path = scope.get("path", "")
        self.request_path = request_path if request_path is not None else scope_path

    async def _send_error(self, *, detail: str, status_code: int = HTTP_401_UNAUTHORIZED, headers: dict[str, str] | None = None) -> bool:
        """Send an error response and return False (auth rejected).

        Args:
            detail: Error message for the JSON response body.
            status_code: HTTP status code (default 401).
            headers: Optional response headers (e.g. WWW-Authenticate).

        Returns:
            Always ``False`` so callers can ``return await self._send_error(...)``.
        """
        response = ORJSONResponse({"detail": detail}, status_code=status_code, headers=headers or {})
        await response(self.scope, self.receive, self.send)
        return False

    async def authenticate(self) -> bool:
        """Perform authentication check in middleware context (ASGI scope).

        Authenticates requests targeting MCP transport paths: ``/mcp``, ``/mcp/``,
        ``/mcp/sse``, and ``/mcp/message`` (including ``/servers/{id}/...`` prefixed variants).

        Behavior:
        - If the path is not an MCP transport path, authentication is skipped.
        - If mcp_require_auth=True (strict mode): requests without valid auth are rejected with 401.
        - If mcp_require_auth=False (permissive mode):
          - Requests without auth are allowed but get public-only access (token_teams=[]).
          - EXCEPTION: if the target server has oauth_enabled=True, unauthenticated
            requests are rejected with 401 regardless of the global setting.
          - Valid tokens get full scoped access based on their teams.
          - Malformed/invalid Bearer tokens are rejected with 401 (no silent downgrade).
        - If a Bearer token is present, it is verified using ``verify_credentials_cached``.

        Returns:
            True if authentication passes or is skipped.
            False if authentication fails and a 401 response is sent.
        """
        path = self.request_path
        # Normalize trailing slash for consistent matching
        normalized = path.rstrip("/")
        # Check if this is an MCP-related path that requires authentication.
        # path.startswith("/mcp/") catches /mcp/{server_id} paths that the
        # Starlette mount at /mcp routes but that don't endswith("/mcp").
        is_mcp_path = normalized.endswith("/mcp") or normalized == "/mcp" or normalized.endswith("/mcp/sse") or normalized.endswith("/mcp/message") or path.startswith("/mcp/")
        if not is_mcp_path or path.startswith("/.well-known/"):
            # No auth for non-MCP paths or RFC 9728 metadata endpoints
            return True

        # Reject undocumented /mcp/* sub-paths that the Starlette mount would
        # otherwise route to the global MCP handler.  Only /mcp, /mcp/,
        # /mcp/sse, and /mcp/message are valid direct-access endpoints;
        # server-scoped access uses /servers/{id}/mcp (rewritten by middleware).
        if path.startswith("/mcp/"):
            _sub = normalized.removeprefix("/mcp")
            if _sub and _sub not in ("/sse", "/message"):
                return await self._send_error(detail="Not found", status_code=404)

        # Reset per-request OAuth enforcement cache so keep-alive connections
        # re-evaluate on every request instead of inheriting a stale True.
        _oauth_checked_var.set(False)
        request_marker = object()
        self.scope["mcpgateway.oauth_validation_request"] = request_marker
        _oauth_validation_request_var.set(request_marker)
        _oauth_validated_context_var.set(None)

        headers = Headers(scope=self.scope)

        # CORS preflight (OPTIONS + Origin + Access-Control-Request-Method) cannot carry auth headers
        method = self.scope.get("method", "")
        if method == "OPTIONS":
            origin = headers.get("origin")
            if origin and headers.get("access-control-request-method"):
                return True

        authorization = get_auth_header_value(headers)
        proxy_trusted = is_proxy_auth_trust_active(settings)
        proxy_user = headers.get(settings.proxy_user_header) if proxy_trusted else None

        # Determine authentication strategy based on settings
        if proxy_trusted and proxy_user:
            # DB-backed authentication of the proxy-supplied identity; returns None on success
            # or {"detail": ..., "headers": ...} on failure (unknown user, disabled user).
            proxy_error = await _set_proxy_user_context(proxy_user)
            if proxy_error:
                return await self._send_error(**proxy_error)
            return True  # Trusted proxy supplied valid, active user

        # --- Standard JWT authentication flow (client auth enabled) ---
        token: str | None = None
        bearer_header_supplied = False
        if authorization:
            scheme, credentials = get_authorization_scheme_param(authorization)
            if scheme.lower() == "bearer":
                bearer_header_supplied = True
                if credentials:
                    token = credentials

        if token is None:
            return await self._auth_no_token(path=path, bearer_header_supplied=bearer_header_supplied)

        return await self._auth_jwt(token=token)

    async def _auth_no_token(self, *, path: str, bearer_header_supplied: bool) -> bool:
        """Handle unauthenticated MCP requests (no Bearer token present).

        Args:
            path: Request path (used for per-server OAuth enforcement).
            bearer_header_supplied: True when Authorization: Bearer was present but empty.

        Returns:
            True if the request is allowed with public-only access, False if rejected.
        """
        # If client supplied a Bearer header but with empty credentials, fail closed
        if bearer_header_supplied:
            return await self._send_error(detail="Invalid authentication credentials", headers={"WWW-Authenticate": "Bearer"})

        # Per-server OAuth enforcement MUST run before the global auth check so that
        # oauth_enabled servers always return 401 with resource_metadata URL (RFC 9728).
        # Without this, strict mode (mcp_require_auth=True) returns a generic
        # WWW-Authenticate: Bearer with no resource_metadata, and MCP clients cannot
        # discover the OAuth server to authenticate.  (Fixes #3752)
        match = _SERVER_ID_RE.search(path)
        if match:
            per_server_id = match.group("server_id")
            try:
                await _check_server_oauth_enforcement(per_server_id, {"is_authenticated": False})
            except OAuthRequiredError:
                resource_metadata = _build_resource_metadata_url(self.scope, per_server_id)
                www_auth = f'Bearer resource_metadata="{resource_metadata}"' if resource_metadata else "Bearer"
                return await self._send_error(detail="This server requires OAuth authentication", headers={"WWW-Authenticate": www_auth})
            except OAuthEnforcementUnavailableError:
                logger.exception("OAuth enforcement check failed for server %s", per_server_id)
                return await self._send_error(detail="Service unavailable — unable to verify server authentication requirements", status_code=503)

        # Strict mode: require authentication (non-OAuth servers get generic 401)
        if settings.mcp_require_auth:
            return await self._send_error(detail="Authentication required for MCP endpoints", headers={"WWW-Authenticate": "Bearer"})

        # Permissive mode: allow unauthenticated access with public-only scope
        # Set context indicating unauthenticated user with public-only access (teams=[])
        user_context_var.set(
            {
                "user_id": None,
                "email": None,
                "teams": [],  # Empty list = public-only access
                "is_authenticated": False,
                "is_admin": False,
                "permission_is_admin": False,
                "auth_method": "anonymous",
            }
        )
        set_trace_context_from_teams([], auth_method="anonymous")
        return True  # Allow request to proceed with public-only access

    async def _auth_jwt(self, *, token: str) -> bool:  # noqa: PLR0911
        """Verify a JWT Bearer token and populate the user context.

        Routes to ContextForge-issued or IdP-issued (OAuth) verification based
        on the token's ``iss`` claim. IdP-issued tokens go to the OAuth path
        for virtual servers with ``oauth_enabled=True``. Trusted external-IdP
        tokens (``SSO_API_TOKEN_AUTH_ENABLED``) are verified as on ``/rpc``.

        Args:
            token: Bearer token value extracted from the Authorization header.

        Returns:
            True if verification succeeds, False if rejected (401/403/503 sent).
        """
        routed = await self._route_idp_issued_token(token)
        if routed is not None:
            return routed

        try:
            user_payload = await verify_credentials_cached(token)
            # Store enriched user context with normalized teams
            if not isinstance(user_payload, dict):
                return True

            # First-Party
            from mcpgateway.auth import _get_auth_context_batched_sync, resolve_trace_team_name  # pylint: disable=import-outside-toplevel
            from mcpgateway.auth_context import jwt_subject_is_uuid  # pylint: disable=import-outside-toplevel
            from mcpgateway.cache.auth_cache import CachedAuthContext, get_auth_cache  # pylint: disable=import-outside-toplevel

            jti = user_payload.get("jti")
            user_email = await _resolve_jwt_user_email_for_streamable(user_payload)
            if not user_email and settings.require_user_in_db and jwt_subject_is_uuid(user_payload):
                return await self._send_error(detail="User not found in database", headers={"WWW-Authenticate": "Bearer"})
            nested_user = user_payload.get("user", {})
            nested_is_admin = nested_user.get("is_admin", False) if isinstance(nested_user, dict) else False
            is_admin = user_payload.get("is_admin", False) or nested_is_admin
            token_use = user_payload.get("token_use")
            db_user_is_admin = False
            user_record = None
            auth_cache = get_auth_cache() if settings.auth_cache_enabled else None
            cached_ctx: CachedAuthContext | None = None
            batched_auth_ctx: dict[str, Any] | None = None
            cached_team_ids: list[str] | None = None
            platform_admin_email = getattr(settings, "platform_admin_email", "admin@example.com")

            if user_email and auth_cache is not None:
                try:
                    cached_ctx = await auth_cache.get_auth_context(user_email, jti)
                    if cached_ctx is not None:
                        _record_mcp_auth_cache_event("auth_context_hit")
                        if cached_ctx.is_token_revoked:
                            _record_mcp_auth_cache_event("auth_context_hit_revoked")
                            return await self._send_error(detail="Token has been revoked", headers={"WWW-Authenticate": "Bearer"})

                        cached_user = cached_ctx.user
                        if cached_user and not cached_user.get("is_active", True):
                            _record_mcp_auth_cache_event("auth_context_hit_inactive")
                            return await self._send_error(detail="Account disabled", headers={"WWW-Authenticate": "Bearer"})

                        if cached_user:
                            db_user_is_admin = bool(cached_user.get("is_admin", False))
                        elif settings.require_user_in_db and user_email != platform_admin_email:
                            return await self._send_error(detail="User not found in database", headers={"WWW-Authenticate": "Bearer"})

                        if token_use == "session" and not is_admin:  # nosec B105 - token_use is a JWT claim type, not a password
                            cached_team_ids = await auth_cache.get_user_teams(f"{user_email}:True")
                            if cached_team_ids is not None:
                                _record_mcp_auth_cache_event("teams_cache_hit")
                    else:
                        _record_mcp_auth_cache_event("auth_context_miss")
                except HTTPException:
                    raise
                except Exception as cache_error:
                    _record_mcp_auth_cache_event("auth_context_cache_error")
                    logger.debug("MCP auth cache lookup failed for %s: %s", user_email, cache_error)
                    cached_ctx = None

            if user_email and cached_ctx is None and settings.auth_cache_batch_queries:
                try:
                    batched_auth_ctx = await asyncio.to_thread(_get_auth_context_batched_sync, user_email, jti, user_payload)
                    _record_mcp_auth_cache_event("auth_context_batch_hit")
                    if batched_auth_ctx.get("is_token_revoked", False):
                        _record_mcp_auth_cache_event("auth_context_batch_revoked")
                        return await self._send_error(detail="Token has been revoked", headers={"WWW-Authenticate": "Bearer"})

                    cached_user = batched_auth_ctx.get("user")
                    if cached_user and not cached_user.get("is_active", True):
                        _record_mcp_auth_cache_event("auth_context_batch_inactive")
                        return await self._send_error(detail="Account disabled", headers={"WWW-Authenticate": "Bearer"})

                    if cached_user:
                        db_user_is_admin = bool(cached_user.get("is_admin", False))
                    elif settings.require_user_in_db and user_email != platform_admin_email:
                        return await self._send_error(detail="User not found in database", headers={"WWW-Authenticate": "Bearer"})

                    if auth_cache is not None:
                        await auth_cache.set_auth_context(
                            user_email,
                            jti,
                            CachedAuthContext(
                                user=cached_user,
                                personal_team_id=batched_auth_ctx.get("personal_team_id"),
                                is_token_revoked=bool(batched_auth_ctx.get("is_token_revoked", False)),
                            ),
                        )
                        if token_use == "session" and not is_admin:  # nosec B105 - token_use is a JWT claim type, not a password
                            cached_team_ids = list(batched_auth_ctx.get("team_ids") or [])
                            await auth_cache.set_user_teams(f"{user_email}:True", cached_team_ids)
                            _record_mcp_auth_cache_event("teams_batch_hit")
                except HTTPException:
                    raise
                except Exception as batch_error:
                    _record_mcp_auth_cache_event("auth_context_batch_error")
                    logger.warning("Batched MCP auth lookup failed for user=%s; falling back to individual checks: %s", user_email, batch_error)
                    batched_auth_ctx = None

            if user_email and cached_ctx is None and batched_auth_ctx is None:
                _record_mcp_auth_cache_event("auth_context_fallback")
                # First-Party
                from mcpgateway.auth import _check_token_revoked_sync, _get_user_by_email_sync, session_predates_password_change  # pylint: disable=import-outside-toplevel

                is_revoked = False
                if jti:
                    try:
                        is_revoked = await asyncio.to_thread(_check_token_revoked_sync, jti)
                    except Exception as exc:
                        logger.warning("MCP token revocation check failed for jti=%s; allowing request (fail-open): %s", jti, exc)
                        is_revoked = False
                    if is_revoked:
                        return await self._send_error(detail="Token has been revoked", headers={"WWW-Authenticate": "Bearer"})

                user_lookup_succeeded = True
                try:
                    user_record = await asyncio.to_thread(_get_user_by_email_sync, user_email)
                except Exception as exc:
                    user_lookup_succeeded = False
                    user_record = None
                    logger.warning("MCP user lookup failed for user=%s; allowing request (fail-open): %s", user_email, exc)

                if user_lookup_succeeded:
                    if user_record and not getattr(user_record, "is_active", True):
                        return await self._send_error(detail="Account disabled", headers={"WWW-Authenticate": "Bearer"})
                    if user_record and session_predates_password_change(user_payload, getattr(user_record, "password_changed_at", None)):
                        return await self._send_error(detail="Token has been revoked", headers={"WWW-Authenticate": "Bearer"})
                    if user_record:
                        db_user_is_admin = bool(getattr(user_record, "is_admin", False))
                    if user_record is None and settings.require_user_in_db and user_email != platform_admin_email:
                        return await self._send_error(detail="User not found in database", headers={"WWW-Authenticate": "Bearer"})

                    if auth_cache is not None:
                        try:
                            await auth_cache.set_auth_context(
                                user_email,
                                jti,
                                CachedAuthContext(
                                    user=(
                                        {
                                            "email": user_record.email,
                                            "user_id": user_record.email,  # canonical user_id, phase-1 value = e-mail
                                            "password_hash": user_record.password_hash,
                                            "full_name": user_record.full_name,
                                            "is_admin": bool(user_record.is_admin),
                                            "is_active": bool(user_record.is_active),
                                            "auth_provider": user_record.auth_provider,
                                            "password_hash_type": user_record.password_hash_type,
                                            "password_change_required": bool(user_record.password_change_required),
                                            "email_verified_at": user_record.email_verified_at,
                                            "created_at": user_record.created_at,
                                            "updated_at": user_record.updated_at,
                                        }
                                        if user_record is not None
                                        else None
                                    ),
                                    personal_team_id=None,
                                    is_token_revoked=is_revoked,
                                ),
                            )
                        except Exception as cache_set_error:
                            logger.debug("Failed to cache MCP auth context for %s: %s", user_email, cache_set_error)

            # SECURITY: Use effective admin status (DB is_admin OR JWT is_admin) for Layer-1
            # visibility control. This ensures SSO-provisioned platform_admins get admin bypass
            # on the MCP HTTP transport, matching the REST transport behavior (issue #4070).
            # External-IdP identities are cached (60s TTL) with the DB is_admin at build time, so the
            # payload copy can lag a demotion. They take admin from the DB only.
            effective_is_admin = db_user_is_admin if user_payload.get("source") == "external_idp" else (db_user_is_admin or is_admin)

            if token_use == "session":  # nosec B105 - Not a password; token_use is a JWT claim type
                # Session token: resolve teams via single policy point (DB-first intersection)
                # First-Party
                from mcpgateway.auth import resolve_session_teams  # pylint: disable=import-outside-toplevel

                if cached_team_ids is not None:
                    preresolved = None if effective_is_admin else cached_team_ids
                    final_teams = await resolve_session_teams(user_payload, user_email, {"is_admin": effective_is_admin}, preresolved_db_teams=preresolved)
                elif batched_auth_ctx is not None:
                    preresolved = None if effective_is_admin else list(batched_auth_ctx.get("team_ids") or [])
                    final_teams = await resolve_session_teams(user_payload, user_email, {"is_admin": effective_is_admin}, preresolved_db_teams=preresolved)
                else:
                    _record_mcp_auth_cache_event("teams_db_resolve")
                    final_teams = await resolve_session_teams(user_payload, user_email, {"is_admin": effective_is_admin})
            else:
                # API token or legacy: use embedded teams from JWT
                # First-Party
                from mcpgateway.auth import normalize_token_teams  # pylint: disable=import-outside-toplevel

                final_teams = normalize_token_teams(user_payload)

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY: Validate team membership for team-scoped tokens
            # Users removed from a team should lose MCP access immediately, not at token expiry
            # ═══════════════════════════════════════════════════════════════════════════
            # Validate membership for API/legacy tokens whose teams come from
            # the JWT and have never been checked against the DB.  Session tokens
            # are skipped: resolve_session_teams() already resolved teams from
            # DB/cache, so a second membership query would be redundant.
            if token_use != "session" and final_teams and len(final_teams) > 0 and user_email:  # nosec B105
                # First-Party
                from mcpgateway.auth import validate_token_team_membership  # pylint: disable=import-outside-toplevel

                valid_membership = validate_token_team_membership(
                    user_email,
                    final_teams,
                    on_cache_event=lambda outcome: _record_mcp_auth_cache_event(f"team_membership_cache_{outcome}"),
                )
                if not valid_membership:
                    logger.warning("MCP auth rejected: User %s no longer member of teams", user_email)
                    return await self._send_error(detail="Token invalid: User is no longer a member of the associated team", status_code=HTTP_403_FORBIDDEN)

            auth_user_ctx: dict[str, Any] = {
                "user_id": user_email,
                "email": user_email,
                "teams": final_teams,
                "is_authenticated": True,
                "is_admin": effective_is_admin,
                "auth_method": "jwt",
                "exp": user_payload.get("exp"),
                "permission_is_admin": effective_is_admin,
                "token_use": token_use,  # propagated for downstream RBAC (check_any_team)
            }
            trace_team_name = await resolve_trace_team_name(user_payload, final_teams, preresolved_team_names=batched_auth_ctx.get("team_names") if batched_auth_ctx else None)
            if trace_team_name:
                auth_user_ctx["team_name"] = trace_team_name
            # Extract scoped permissions from JWT for per-method enforcement
            jwt_scopes = user_payload.get("scopes") or {}
            jwt_scoped_perms = jwt_scopes.get("permissions") or [] if isinstance(jwt_scopes, dict) else []
            if jwt_scoped_perms:
                auth_user_ctx["scoped_permissions"] = jwt_scoped_perms
            scoped_server_id = jwt_scopes.get("server_id") if isinstance(jwt_scopes, dict) else None
            if isinstance(scoped_server_id, str) and scoped_server_id:
                auth_user_ctx["scoped_server_id"] = scoped_server_id
            user_context_var.set(auth_user_ctx)
            _set_user_identity_from_dict(auth_user_ctx)
            set_trace_context_from_teams(
                final_teams,
                user_email=user_email,
                is_admin=bool(effective_is_admin),
                auth_method="jwt",
                team_name=trace_team_name,
            )
        except HTTPException as exc:
            logger.debug("MCP bearer token rejected: %s", sanitize_for_log(str(exc.detail)))
            return await self._send_error(detail="Invalid authentication credentials", headers={"WWW-Authenticate": "Bearer"})
        except SQLAlchemyError:
            # DB failure during team resolution or membership validation
            logger.exception("Database error during MCP authentication")
            return await self._send_error(detail="Service unavailable — unable to verify authentication", status_code=503)
        except Exception:
            # Unexpected error during authentication — fail closed with 401.
            logger.exception("Unexpected error during MCP JWT authentication")
            return await self._send_error(detail="Authentication failed", headers={"WWW-Authenticate": "Bearer"})

        return True

    async def _route_idp_issued_token(self, token: str) -> Optional[bool]:
        """Route IdP-issued tokens to the OAuth verification path when applicable.

        Peeks at the token's unverified ``iss`` claim. When the claim does not
        match ``settings.jwt_issuer`` the token is treated as potentially
        IdP-issued and delegated to :meth:`_try_oauth_access_token`. This
        routing is intentionally independent of
        ``settings.jwt_issuer_verification`` — that toggle governs how
        ContextForge's *own* JWTs are checked and must not be allowed to
        bypass OAuth enforcement for virtual servers with
        ``oauth_enabled=True``.

        Args:
            token: Raw Bearer token to inspect.

        Returns:
            True on successful OAuth verification (user context populated).
            False when an error response has already been sent. ``None`` when
            the caller should continue with ``verify_credentials_cached()``
            (undecodable token, internal ``iss``, or an IdP-issued token on a
            server that does not handle it).
        """
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
        except jwt.DecodeError:
            # Undecodable bearer token. Flow through to verify_credentials_cached()
            # which will emit the canonical 401. Log at DEBUG only — auth
            # floods would otherwise pollute WARN-level observability.
            logger.debug("Bearer token is not a decodable JWT; deferring to verify_credentials_cached")
            return None

        if unverified.get("iss", "") == settings.jwt_issuer:
            return None

        try:
            oauth_result = await self._try_oauth_access_token(token, unverified)
        except Exception:
            # An unexpected error escaped _try_oauth_access_token (e.g. a
            # bug in claims parsing or an unhandled DB error). Emit an
            # ``error`` metric so this path is visible in dashboards —
            # otherwise the exception propagates silently through the
            # counter increments below — and re-raise so higher layers
            # can convert to a 500.
            oauth_verify_events_counter.labels(outcome="error").inc()
            logger.exception("Unexpected error in _try_oauth_access_token")
            raise

        if oauth_result is OAuthAuthResult.SUCCESS:
            oauth_verify_events_counter.labels(outcome="success").inc()
            return True
        if oauth_result is OAuthAuthResult.FAILED:
            oauth_verify_events_counter.labels(outcome="failed").inc()
            return False  # Error response already sent
        # NOT_APPLICABLE: verify_credentials_cached() decides. It accepts trusted
        # external-IdP tokens and rejects any other foreign issuer.
        oauth_verify_events_counter.labels(outcome="not_applicable").inc()
        return None

    async def _try_oauth_access_token(self, token: str, unverified: Optional[Dict[str, Any]] = None) -> OAuthAuthResult:  # noqa: PLR0911
        """Attempt OAuth access token verification for oauth_enabled virtual servers.

        Invoked by :meth:`_route_idp_issued_token` when the token's ``iss``
        claim does not match ``settings.jwt_issuer``. Checks if the target
        server has ``oauth_enabled=True``, verifies the token against the
        server's configured authorization servers via JWKS, and resolves the
        user from the DB.

        Args:
            token: Raw Bearer token whose ``iss`` does not match the internal
                issuer.
            unverified: Already-decoded (but signature-unverified) claims for
                ``token``. Optional — :meth:`_route_idp_issued_token` always
                threads its own decode through to avoid a second parse, but
                direct callers (tests) may omit it and have this method
                decode lazily.

        Returns:
            :class:`OAuthAuthResult` — ``SUCCESS`` when verification and user
            resolution succeeded, ``FAILED`` when an error response has
            already been sent, ``NOT_APPLICABLE`` when the target virtual
            server does not use OAuth *or* when this server is not the right
            handler for the token (issuer outside the allowlist). The caller
            then defers to ``verify_credentials_cached()``. That function
            accepts trusted external-IdP issuers and rejects all other
            foreign issuers.
        """
        if unverified is None:
            try:
                unverified = jwt.decode(token, options={"verify_signature": False})
            except jwt.DecodeError:
                return OAuthAuthResult.NOT_APPLICABLE

        path = self.request_path
        match = _SERVER_ID_RE.search(path)
        if not match:
            return OAuthAuthResult.NOT_APPLICABLE

        server_id = match.group("server_id")
        server_id_log = sanitize_for_log(server_id)

        try:
            async with get_db() as db:
                server = db.execute(select(DbServer).where(DbServer.id == server_id)).scalar_one_or_none()
        except SQLAlchemyError:
            logger.exception("DB error looking up server %s for OAuth verification", server_id_log)
            await self._send_error(detail="Service unavailable", status_code=503)
            return OAuthAuthResult.FAILED

        if not server or not server.oauth_enabled:
            return OAuthAuthResult.NOT_APPLICABLE

        # ``oauth_enabled=True`` + empty/missing ``oauth_config`` is a
        # server-side misconfiguration. Returning NOT_APPLICABLE here would
        # let the caller fall through to internal JWT verification, so an
        # internal ContextForge JWT could reach a resource that is supposed
        # to require OAuth. Fail closed — same semantics as the empty
        # ``authorization_servers`` branch below.
        if not server.oauth_config:
            logger.error(
                "Server %s has oauth_enabled=True but no oauth_config configured; rejecting token",
                server_id_log,
            )
            await self._send_error(detail="OAuth authorization server not configured for this resource", status_code=503)
            return OAuthAuthResult.FAILED

        authorization_servers = _resolve_authorization_servers(server.oauth_config)
        if not authorization_servers:
            # Same class of misconfiguration: oauth_config is present but
            # carries no issuer allowlist. Fail closed rather than fall
            # through to internal JWT verification.
            logger.error(
                "Server %s has oauth_enabled=True but no authorization_servers configured; rejecting token",
                server_id_log,
            )
            await self._send_error(detail="OAuth authorization server not configured for this resource", status_code=503)
            return OAuthAuthResult.FAILED

        # Check whether this server is the right handler for the token. If
        # the issuer is not in the allowlist (including tokens with a
        # missing/empty iss), return NOT_APPLICABLE so the caller defers to
        # ``verify_credentials_cached()``. This preserves legacy behaviour on
        # ``oauth_enabled`` servers for gateway-issued JWTs whose iss is
        # missing or predates the current ``settings.jwt_issuer`` value.
        # ``verify_credentials_cached()`` accepts trusted external-IdP issuers
        # and rejects all other foreign issuers.
        token_issuer = unverified.get("iss")
        normalized_allowed = {s.rstrip("/") for s in authorization_servers if isinstance(s, str)}
        if not isinstance(token_issuer, str) or token_issuer.rstrip("/") not in normalized_allowed:
            logger.info(
                "Token issuer %s not in allowlist for server %s; deferring to verify_credentials_cached",
                sanitize_for_log(token_issuer) if token_issuer else "<missing>",
                server_id_log,
            )
            return OAuthAuthResult.NOT_APPLICABLE

        if not server_oauth_is_approved(server):
            await self._send_error(detail="OAuth configuration requires administrator approval", status_code=503)
            return OAuthAuthResult.FAILED
        oauth_generation = server.oauth_config_generation

        # Audience enforcement strategy:
        #
        # 1. ``resource`` configured (operator-set or previously learned)
        #    → enforce it strictly.
        # 2. ``resource`` unset → fall back to a list of acceptable
        #    audiences derived from operator config:
        #      * the canonical RFC 8707/9728 resource URL, and
        #      * the legacy ``client_id`` field (for IdPs like Authentik
        #        that mint tokens with ``aud == client_id``).
        #    PyJWT's "any element matches" semantics accept either.
        # 3. Neither configured → fail closed. Skipping audience entirely
        #    would let any token from an allowed issuer authenticate here,
        #    enabling cross-resource token confusion in shared-IdP
        #    deployments.
        configured_resource = server.oauth_config.get("resource")
        expected_audience: Optional[Union[str, list[str]]]
        if configured_resource:
            expected_audience = configured_resource
        else:
            fallback_audiences: list[str] = []
            canonical_url = _build_server_resource_url(self.scope, server_id)
            if canonical_url:
                fallback_audiences.append(canonical_url)
            legacy_client_id = server.oauth_config.get("client_id")
            if isinstance(legacy_client_id, str) and legacy_client_id.strip():
                fallback_audiences.append(legacy_client_id.strip())
            if not fallback_audiences:
                logger.warning(
                    "Server %s has no resource or client_id configured and no canonical resource URL could be derived; rejecting OAuth token",
                    server_id_log,
                )
                resource_metadata = _build_resource_metadata_url(self.scope, server_id)
                www_auth = f'Bearer resource_metadata="{resource_metadata}"' if resource_metadata else "Bearer"
                await self._send_error(detail="Invalid OAuth access token", headers={"WWW-Authenticate": www_auth})
                return OAuthAuthResult.FAILED
            expected_audience = fallback_audiences[0] if len(fallback_audiences) == 1 else fallback_audiences

        claims = await verify_oauth_access_token(token, authorization_servers, expected_audience=expected_audience)

        if claims is None:
            resource_metadata = _build_resource_metadata_url(self.scope, server_id)
            www_auth = f'Bearer resource_metadata="{resource_metadata}"' if resource_metadata else "Bearer"
            await self._send_error(detail="Invalid OAuth access token", headers={"WWW-Authenticate": www_auth})
            return OAuthAuthResult.FAILED

        # Best-effort: persist the verified aud so subsequent requests use
        # the strict ``resource`` path. ``_persist_learned_server_audience``
        # is a no-op when ``resource`` is already set.
        try:
            async with get_db() as db:
                _persist_learned_server_audience(server_id, claims, db, generation=oauth_generation)
        except Exception:
            logger.warning("Failed to persist learned audience for server %s (caller guard)", server_id, exc_info=True)

        # Resolve the local principal through the trusted provider's SSO claim
        # mapping when configured; preserve the historical fallback otherwise.
        try:
            user_email = await _resolve_oauth_user_email(claims)
        except SQLAlchemyError:
            logger.exception("DB error resolving SSO identity during OAuth access-token verification")
            await self._send_error(detail="Service unavailable", status_code=503)
            return OAuthAuthResult.FAILED
        except Exception:
            logger.exception("Unexpected error resolving SSO identity during OAuth access-token verification")
            await self._send_error(detail="Authentication failed", headers={"WWW-Authenticate": "Bearer"})
            return OAuthAuthResult.FAILED

        if not user_email:
            await self._send_error(detail="OAuth token missing valid email claim")
            return OAuthAuthResult.FAILED

        # Look up the local user first. Only a trusted SSO provider may provision
        # a missing identity, and existing users stay on this fast path.
        # First-Party
        from mcpgateway.auth import _get_user_by_email_sync, _resolve_teams_from_db  # pylint: disable=import-outside-toplevel

        try:
            user_record = await asyncio.to_thread(_get_user_by_email_sync, user_email)
        except SQLAlchemyError:
            logger.exception("DB error looking up user %s during OAuth access-token verification", user_email)
            await self._send_error(detail="Service unavailable", status_code=503)
            return OAuthAuthResult.FAILED
        except Exception:
            logger.exception("Unexpected error looking up user %s during OAuth access-token verification", user_email)
            await self._send_error(detail="Authentication failed", headers={"WWW-Authenticate": "Bearer"})
            return OAuthAuthResult.FAILED

        if user_record is None:
            try:
                provisioned = await _auto_provision_oauth_user(token, claims, user_email)
                if provisioned:
                    user_record = await asyncio.to_thread(_get_user_by_email_sync, user_email)
            except SQLAlchemyError:
                logger.exception("DB error provisioning user %s during OAuth access-token verification", user_email)
                await self._send_error(detail="Service unavailable", status_code=503)
                return OAuthAuthResult.FAILED
            except Exception:
                logger.exception("Unexpected error provisioning user %s during OAuth access-token verification", user_email)
                await self._send_error(detail="Authentication failed", headers={"WWW-Authenticate": "Bearer"})
                return OAuthAuthResult.FAILED

            if user_record is None:
                await self._send_error(detail="User not registered in ContextForge. Please log in via SSO first.")
                return OAuthAuthResult.FAILED
        if not user_record.is_active:
            await self._send_error(detail="Account disabled")
            return OAuthAuthResult.FAILED

        # Resolve teams from DB (same path as session tokens)
        is_admin = bool(user_record.is_admin)
        try:
            final_teams = None if is_admin else await _resolve_teams_from_db(user_email, user_record)
        except SQLAlchemyError:
            logger.exception("DB error resolving teams for user %s during OAuth access-token verification", user_email)
            await self._send_error(detail="Service unavailable", status_code=503)
            return OAuthAuthResult.FAILED
        except Exception:
            logger.exception("Unexpected error resolving teams for user %s during OAuth access-token verification", user_email)
            await self._send_error(detail="Authentication failed", headers={"WWW-Authenticate": "Bearer"})
            return OAuthAuthResult.FAILED

        # token_use="session" aligns with downstream RBAC gates (main.py, rbac.py,
        # token_scoping.py) that treat DB-resolved teams as the session semantic.
        # auth_method distinguishes the origin for audit/logging.
        user_context_var.set(
            {
                "user_id": user_email,
                "email": user_email,
                "teams": final_teams,
                "is_authenticated": True,
                "is_admin": is_admin,
                "permission_is_admin": is_admin,
                "exp": claims.get("exp"),
                "token_use": "session",  # nosec B105 - JWT claim type marker, not a password
                "auth_method": "oauth_access_token",
                "oauth_server_id": server_id,
                "oauth_config_generation": oauth_generation,
            }
        )
        try:
            await _validate_server_oauth_context(server_id, user_context_var.get(), fresh=True)
        except HTTPException as exc:
            user_context_var.set({})
            await self._send_error(detail=exc.detail, status_code=exc.status_code)
            return OAuthAuthResult.FAILED
        _oauth_checked_var.set(True)
        return OAuthAuthResult.SUCCESS


async def streamable_http_auth(scope: Any, receive: Any, send: Any, *, request_path: str | None = None) -> bool:
    """Perform authentication check in middleware context (ASGI scope).

    Delegates to :class:`_StreamableHttpAuthHandler` which encapsulates the
    ASGI triple so helper methods can send error responses directly.

    Args:
        scope: The ASGI scope dictionary, which includes request metadata.
        receive: ASGI receive callable used to receive events.
        send: ASGI send callable used to send events (e.g. a 401 response).
        request_path: Optional app-relative path used for authentication route
            checks without changing ``scope["path"]``.

    Returns:
        bool: True if authentication passes or is skipped.
              False if authentication fails and a 401 response is sent.

    Examples:
        >>> # Test streamable_http_auth function exists
        >>> callable(streamable_http_auth)
        True

        >>> # Test function signature
        >>> import inspect
        >>> sig = inspect.signature(streamable_http_auth)
        >>> list(sig.parameters.keys())
        ['scope', 'receive', 'send', 'request_path']
    """
    return await _StreamableHttpAuthHandler(scope, receive, send, request_path=request_path).authenticate()
