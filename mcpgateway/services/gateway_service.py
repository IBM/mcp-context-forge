# -*- coding: utf-8 -*-
# pylint: disable=import-outside-toplevel,no-name-in-module
"""Location: ./mcpgateway/services/gateway_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Gateway Service Implementation.
This module implements gateway federation according to the MCP specification.
It handles:
- Gateway discovery and registration
- Capability aggregation
- Health monitoring
- Active/inactive gateway management

Examples:
    >>> from mcpgateway.services.gateway_service import GatewayService, GatewayError
    >>> service = GatewayService()
    >>> isinstance(service, GatewayService)
    True
    >>> hasattr(service, '_active_gateways')
    True
    >>> isinstance(service._active_gateways, set)
    True

    Test error classes:
    >>> error = GatewayError("Test error")
    >>> str(error)
    'Test error'
    >>> isinstance(error, Exception)
    True

    >>> conflict_error = GatewayNameConflictError("test_gw")
    >>> "test_gw" in str(conflict_error)
    True
    >>> conflict_error.enabled
    True
    >>>
    >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
    >>> import asyncio
    >>> asyncio.run(service._http_client.aclose())
"""

# Standard
import asyncio
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import logging
import mimetypes
import os
import random
import socket
import ssl
import tempfile
import time
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Awaitable, Callable, cast, Dict, Iterable, List, Literal, Optional, Sequence, Set, TYPE_CHECKING, Union
from urllib.parse import urlparse, urlsplit, urlunparse, urlunsplit
import uuid

# Third-Party
from fastapi import HTTPException
from filelock import FileLock, Timeout
import httpx
import httpx2
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import ListToolsResult
from pydantic import ValidationError
from sqlalchemy import and_, case, delete, desc, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import joinedload, selectinload, Session

try:
    # Third-Party - check if redis is available
    # Third-Party
    import redis.asyncio as _aioredis  # noqa: F401  # pylint: disable=unused-import

    REDIS_AVAILABLE = True
    del _aioredis  # Only needed for availability check
except ImportError:
    REDIS_AVAILABLE = False
    logging.info("Redis is not utilized in this environment.")

# First-Party
from mcpgateway import __version__
from mcpgateway.common.oauth import (
    ACTOR_TOKEN_SOURCE_CLIENT_ASSERTION,
    ACTOR_TOKEN_SOURCE_CLIENT_CREDENTIALS,
    ACTOR_TOKEN_SOURCE_NONE,
    ACTOR_TOKEN_SOURCES,
    DEFAULT_ACTOR_TOKEN_TYPES,
    normalize_token_endpoint_auth_method,
    SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS,
    validate_private_key_material,
)
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import EmailTeam as DbEmailTeam
from mcpgateway.db import EmailTeamMember as DbEmailTeamMember
from mcpgateway.db import EmailUser as DbEmailUser
from mcpgateway.db import (
    fresh_db_session,
    get_for_update,
    PromptMetric,
    resource_has_name_override,
    ResourceMetric,
    ResourceSubscription,
    server_prompt_association,
    server_resource_association,
    server_tool_association,
    SessionLocal,
    ToolMetric,
)
from mcpgateway.db import Gateway as DbGateway
from mcpgateway.db import Prompt as DbPrompt
from mcpgateway.db import Resource as DbResource
from mcpgateway.db import Server as DbServer
from mcpgateway.db import Tool as DbTool
from mcpgateway.observability import create_span, set_span_attribute, set_span_error
from mcpgateway.schemas import (
    GATEWAY_SUPPORTED_TRANSPORTS,
    GatewayCreate,
    GatewayHandshakeRequest,
    GatewayHandshakeResponse,
    GatewayImpactPreview,
    GatewayImpactServer,
    GatewayRead,
    GatewayTestRequest,
    GatewayTestResponse,
    GatewayUpdate,
    GatewayValidationStage,
    OAUTH_DISCOVERY_GRANT_TYPES,
    PromptCreate,
    ResourceCreate,
    ServerHandshakeRequest,
    ToolCreate,
)

# logging.getLogger("httpx").setLevel(logging.WARNING)  # Disables httpx logs for regular health checks
from mcpgateway.services.audit_trail_service import get_audit_trail_service
from mcpgateway.services.base_service import BaseService
from mcpgateway.services.dataplane_publisher.dataplane_publisher import notify_dataplane
from mcpgateway.services.encryption_service import get_encryption_service, protect_oauth_config_for_storage, protect_sigv4_config_sync
from mcpgateway.services.event_service import EventService
from mcpgateway.services.gateway_service_token_cache import get_service_token_cache, SERVICE_TOKEN_CLIENT_AUTH_KEYS, service_token_fingerprint
from mcpgateway.services.http_client_service import get_default_verify, get_httpx2_timeout, get_isolated_http_client
from mcpgateway.services.import_effects import after_import_commit, after_import_commit_sync
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.mcp_apps import merge_mcp_protocol_meta, optional_extension_metadata, validate_extension_metadata, validate_ui_resource
from mcpgateway.services.metrics import gateway_health_check_batch_duration_seconds, gateway_health_check_duration_seconds, gateway_health_checks_total
from mcpgateway.services.oauth_manager import OAuthManager
from mcpgateway.services.security_logger import get_security_logger, SecuritySeverity
from mcpgateway.services.server_service import server_service
from mcpgateway.services.session_affinity import register_gateway_capabilities_for_notifications
from mcpgateway.services.structured_logger import get_structured_logger
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.services.token_exchange_actor import build_actor_oauth_config, exchange_cache_variant, exchange_mode, invalidate_actor_token, resolve_actor_token
from mcpgateway.services.token_exchange_cache import TokenExchangeCache
from mcpgateway.services.tool_validation_policy import (
    admit_stored_tool,
    admit_tool,
    apply_refusal,
    check_policy_permission,
    policy_changed,
    policy_text,
    record_policy_change,
)
from mcpgateway.utils.header_filtering import is_tool_credential_header_name
from mcpgateway.utils.admin_check import is_admin_bypass_granted
from mcpgateway.utils.correlation_id import get_correlation_id
from mcpgateway.utils.create_slug import build_gateway_tool_invocation_name, slugify
from mcpgateway.utils.display_name import generate_display_name
from mcpgateway.utils.error_formatter import PublicValidationError, unexpected_error_detail
from mcpgateway.utils.internal_http import internal_loopback_base_url
from mcpgateway.utils.mcp_proxy_client import mcp_proxy_client
from mcpgateway.utils.oauth_errors import oauth_failure, response_oauth_code
from mcpgateway.utils.pagination import unified_paginate
from mcpgateway.utils.passthrough_headers import get_passthrough_headers
from mcpgateway.utils.redis_client import get_redis_client
from mcpgateway.utils.retry_manager import ResilientHttpClient
from mcpgateway.utils.safe_jsonschema import warn_unprovable_patterns
from mcpgateway.utils.services_auth import decode_auth, encode_auth, rebuild_basic_auth_with_stored_password
from mcpgateway.utils.sigv4 import build_stored_sigv4_auth, build_stored_sigv4_httpx_auth, sigv4_audit_values, SigV4ConfigError, with_sigv4_auth
from mcpgateway.utils.sqlalchemy_modifier import json_contains_tag_expr
from mcpgateway.utils.ssl_context_cache import build_client_ssl_context, client_credentials_use_paths, get_cached_ssl_context
from mcpgateway.utils.ssrf_pinning import resolve_pinned_target
from mcpgateway.utils.ssrf_pinning import SniPinningTransport as _SniPinningTransport
from mcpgateway.utils.streamable_http_compat import REDIRECT_STATUS_CODES as _REDIRECT_STATUS_CODES
from mcpgateway.utils.subject_token import extract_subject_jwt
from mcpgateway.utils.token_exchange_audit import audit_token_exchange
from mcpgateway.utils.url_auth import apply_query_param_auth, sanitize_exception_message, sanitize_url_for_logging
from mcpgateway.utils.validate_signature import validate_signature
from mcpgateway.validation.tags import validate_tags_field


class MCPListMethod(Enum):
    """MCP list method suffixes and response collection attributes.
    Each value is `(method_suffix, response_attribute)` where `list_{method_suffix}`
    is the SDK method and `response_attribute` is the snake_case attribute on the mcp 2.x response object.
    """

    TOOLS = ("tools", "tools")
    PROMPTS = ("prompts", "prompts")
    RESOURCES = ("resources", "resources")
    RESOURCE_TEMPLATES = ("resource_templates", "resource_templates")


_LIST_IDENTITY_ATTRIBUTE = {
    MCPListMethod.TOOLS: "name",
    MCPListMethod.PROMPTS: "name",
    MCPListMethod.RESOURCES: "uri",
    MCPListMethod.RESOURCE_TEMPLATES: "uri_template",
}


async def get_list_paginated(session: Any, mcp_method: MCPListMethod) -> list[Any]:
    """Collect unique MCP list results and stop when pagination ends or repeats.

    A repeated pagination cursor stops pagination with a warning and returns the results collected so far.

    Args:
        session: MCP client session.
        mcp_method: MCP list method and response collection.

    Returns:
        Objects in encounter order, retaining the first object for each protocol identity.
        Repeated cursors produce a warning and preserve collected unique objects.
        Upstream exceptions propagate to the caller.
    """
    method_suffix, response_attribute = mcp_method.value
    list_method = getattr(session, f"list_{method_suffix}")
    response = await list_method()
    mcp_responses = list(getattr(response, response_attribute, None) or [])
    seen_cursors = set()
    while getattr(response, "next_cursor", None) is not None:
        cursor = response.next_cursor
        if cursor in seen_cursors:
            logger.warning("Repeated pagination cursor from list_%s", method_suffix)
            break
        seen_cursors.add(cursor)
        response = await list_method(cursor=cursor)
        mcp_responses.extend(getattr(response, response_attribute, []))
    identity_attribute = _LIST_IDENTITY_ATTRIBUTE[mcp_method]
    unique_responses = {}
    for item in mcp_responses:
        unique_responses.setdefault(getattr(item, identity_attribute), item)
    if len(unique_responses) < len(mcp_responses):
        logger.warning("Duplicate pagination items from list_%s", method_suffix)
    return list(unique_responses.values())


_REDIRECT_LOCATION_MAX_CHARS = 200


def _redirect_error_text(status_code: int, location: Optional[str]) -> str:
    """Build the operator-facing message for an upstream 3xx response that was not followed.

    The ``Location`` header is upstream-controlled and can echo the credential the
    gateway appended to the probed URL. The message keeps only scheme, host, and path.
    Userinfo, query, and fragment are dropped. Non-printable characters are removed
    and the result is truncated. An unparsable value falls back to the status code.

    Args:
        status_code: The 3xx status code of the upstream response.
        location: The raw ``Location`` header value, or None.

    Returns:
        The message that tells the operator to register the redirect target directly.

    """
    target = None
    if location:
        try:
            parts = urlsplit(location.strip())
            host = parts.netloc.rpartition("@")[2]
            target = urlunsplit((parts.scheme, host, parts.path, "", ""))
            target = "".join(ch for ch in target if ch.isprintable())[:_REDIRECT_LOCATION_MAX_CHARS]
        except ValueError:
            target = None
    destination = f"to {target}" if target else f"with HTTP {status_code}"
    return f"Upstream redirected {destination}; update the gateway URL to the redirect target."


def _safe_connection_error_text(exc: BaseException) -> str:
    """Describe a gateway connection failure without exposing library exception text.

    Args:
        exc: The exception raised while connecting to, or initializing, an upstream MCP server.

    Returns:
        str: A short fixed phrase for common transport failures, the exception's own message
            for project-defined errors, or the generic unexpected-error text with a reference.

    Examples:
        >>> _safe_connection_error_text(httpx.ConnectTimeout("x"))
        'connection timed out'
        >>> _safe_connection_error_text(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"))
        'TLS handshake failed'
        >>> _safe_connection_error_text(httpx.ConnectError("[Errno 111] Connection refused"))
        'connection refused'
        >>> _safe_connection_error_text(httpx.ConnectError("All connection attempts failed"))
        'connection failed'
        >>> _safe_connection_error_text(ConnectionRefusedError(111, "Connection refused"))
        'connection refused'
        >>> _safe_connection_error_text(socket.gaierror(-2, "Name or service not known"))
        'hostname could not be resolved'
        >>> _safe_connection_error_text(GatewayConnectionError("upstream rejected the token"))
        'upstream rejected the token'
        >>> _safe_connection_error_text(RuntimeError("anyio.EndOfStream at /usr/lib/python3.12/site-packages/..."))
        'An unexpected error occurred'
        >>> _safe_connection_error_text(UnicodeEncodeError("ascii", "tok\u2060en", 3, 4, "ordinal not in range(128)"))
        'contains a character that is not valid ASCII (position 3)'
        >>> _safe_connection_error_text(httpx.HTTPStatusError("Redirect", request=httpx.Request("GET", "http://example.com"), response=httpx.Response(307, headers={"Location": "http://example.com/mcp/"})))
        'Upstream redirected to http://example.com/mcp/; update the gateway URL to the redirect target.'
        >>> _safe_connection_error_text(httpx.HTTPStatusError("Redirect", request=httpx.Request("GET", "http://example.com"), response=httpx.Response(307)))
        'Upstream redirected with HTTP 307; update the gateway URL to the redirect target.'
    """
    if isinstance(exc, (UnicodeEncodeError, UnicodeDecodeError)):
        return f"contains a character that is not valid {exc.encoding.upper()} (position {exc.start})"
    if isinstance(exc, (httpx.TimeoutException, httpx2.TimeoutException)):
        return "connection timed out"
    if isinstance(exc, ssl.SSLError):
        return "TLS handshake failed"
    if isinstance(exc, (httpx.ConnectError, httpx2.ConnectError, ConnectionError, socket.gaierror)):
        text = str(exc).lower()
        if "ssl" in text or "certificate" in text or "tls" in text:
            return "TLS handshake failed"
        if isinstance(exc, ConnectionRefusedError) or "refused" in text:
            return "connection refused"
        if isinstance(exc, socket.gaierror) or "getaddrinfo" in text or "resolve" in text or "nodename" in text:
            return "hostname could not be resolved"
        return "connection failed"
    if isinstance(exc, TimeoutError):
        return "connection timed out"
    if isinstance(exc, (httpx.HTTPStatusError, httpx2.HTTPStatusError)):
        if exc.response.status_code in _REDIRECT_STATUS_CODES:
            return _redirect_error_text(exc.response.status_code, exc.response.headers.get("Location"))
        return f"server responded with HTTP {exc.response.status_code}"
    return unexpected_error_detail(exc)


def _is_redirect_error(exc: BaseException) -> bool:
    """Check whether an exception or exception group root cause represents a 3xx redirect status.

    Args:
        exc: The exception to inspect.

    Returns:
        True if the exception or unwrapped root cause is an HTTP 3xx redirect status error.

    Examples:
        >>> import httpx
        >>> req = httpx.Request("GET", "http://example.com/mcp")
        >>> resp = httpx.Response(307, request=req)
        >>> _is_redirect_error(httpx.HTTPStatusError("307", request=req, response=resp))
        True
        >>> _is_redirect_error(RuntimeError("failed"))
        False
    """
    root = exc
    while isinstance(root, BaseExceptionGroup) and root.exceptions:
        root = root.exceptions[0]
    return isinstance(root, (httpx.HTTPStatusError, httpx2.HTTPStatusError)) and root.response.status_code in _REDIRECT_STATUS_CODES


def _safe_log_exception_text(exc: BaseException, auth_query_params: Optional[Dict[str, str]] = None) -> str:
    """Format an exception for logging without leaking redirect query params or credentials.

    For an HTTP 3xx redirect status error, returns the sanitized redirect guidance
    from :func:`_safe_connection_error_text` so unknown query parameters in the
    upstream's ``Location`` header cannot leak into log files (CWE-532).
    For all other errors, sanitizes embedded URLs using :func:`sanitize_exception_message`.

    Args:
        exc: The exception to format.
        auth_query_params: Optional dictionary of known auth query parameters to redact.

    Returns:
        The sanitized exception description safe for log emission.

    Examples:
        >>> import httpx
        >>> req = httpx.Request("GET", "http://example.com/mcp")
        >>> resp = httpx.Response(307, headers={"Location": "http://example.com/mcp/?leak=secret"}, request=req)
        >>> err = httpx.HTTPStatusError("307 Temporary Redirect", request=req, response=resp)
        >>> _safe_log_exception_text(err)
        'Upstream redirected to http://example.com/mcp/; update the gateway URL to the redirect target.'
        >>> _safe_log_exception_text(RuntimeError("Connection failed"))
        'Connection failed'
    """
    root = exc
    while isinstance(root, BaseExceptionGroup) and root.exceptions:
        root = root.exceptions[0]
    if isinstance(root, (httpx.HTTPStatusError, httpx2.HTTPStatusError)) and root.response.status_code in _REDIRECT_STATUS_CODES:
        return _safe_connection_error_text(root)
    return sanitize_exception_message(str(exc) or type(exc).__name__, auth_query_params)


def _resolve_tool_title(tool) -> Optional[str]:
    """Resolve the display title for a tool per MCP spec precedence.

    MCP 2025-11-25: "Display name precedence order is: title,
    annotations.title, then name."

    1. ``tool.title`` — top-level ``BaseMetadata`` field (canonical).
    2. ``tool.annotations.title`` — ``ToolAnnotations`` (legacy fallback).
    3. ``None`` if neither is available (caller may fall back to ``name``).

    All return paths are guarded with ``isinstance(str)`` so the function
    never leaks non-string values from mock objects or malformed payloads.

    Args:
        tool: An object representing a tool.  It may define a top-level
            ``title`` attribute and/or an ``annotations`` attribute
            (``ToolAnnotations`` model or ``dict``).

    Returns:
        Optional[str]: The resolved title string if found, otherwise None.

    Examples:
        >>> class Tool:
        ...     def __init__(self, title=None, annotations=None):
        ...         self.title = title
        ...         self.annotations = annotations
        ...
        >>> # 1. top-level title takes precedence
        >>> tool = Tool(title="Top Level", annotations={"title": "Annotated"})
        >>> _resolve_tool_title(tool)
        'Top Level'

        >>> # 2. Fallback to annotations.title
        >>> tool = Tool(annotations={"title": "Annotated"})
        >>> _resolve_tool_title(tool)
        'Annotated'

        >>> # 3. No title available
        >>> tool = Tool()
        >>> _resolve_tool_title(tool) is None
        True

        >>> # 4. annotations is not a dict
        >>> tool = Tool(title="Top Level", annotations="invalid")
        >>> _resolve_tool_title(tool)
        'Top Level'
    """
    # MCP spec: "Display name precedence order is: title, annotations.title, then name."
    title = getattr(tool, "title", None)
    if isinstance(title, str):
        return title
    annotations = getattr(tool, "annotations", None)
    if annotations is not None:
        if isinstance(annotations, dict):
            ann_title = annotations.get("title")
        else:
            ann_title = getattr(annotations, "title", None)
        if isinstance(ann_title, str):
            return ann_title
    return None


# Cache import (lazy to avoid circular dependencies)
_REGISTRY_CACHE = None
_TOOL_LOOKUP_CACHE = None
_TRANSFER_TOOL_SAMPLE_SIZE = 20
_TRANSFER_CHANGED_MESSAGE = "The gateway changed during the transfer. Try again."


def _get_registry_cache():
    """Get registry cache singleton lazily.

    Returns:
        RegistryCache instance.
    """
    global _REGISTRY_CACHE  # pylint: disable=global-statement
    if _REGISTRY_CACHE is None:
        # First-Party
        from mcpgateway.cache.registry_cache import registry_cache  # pylint: disable=import-outside-toplevel

        _REGISTRY_CACHE = registry_cache
    return _REGISTRY_CACHE


def _get_tool_lookup_cache():
    """Get tool lookup cache singleton lazily.

    Returns:
        ToolLookupCache instance.
    """
    global _TOOL_LOOKUP_CACHE  # pylint: disable=global-statement
    if _TOOL_LOOKUP_CACHE is None:
        # First-Party
        from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache  # pylint: disable=import-outside-toplevel

        _TOOL_LOOKUP_CACHE = tool_lookup_cache
    return _TOOL_LOOKUP_CACHE


def _validated_tool_extension_metadata(value: Any) -> Optional[Dict[str, Any]]:
    """Normalize and validate federated MCP Apps tool metadata."""
    extension_metadata = optional_extension_metadata(value)
    validate_extension_metadata(extension_metadata)
    return extension_metadata


def _validated_resource_extension_metadata(resource_uri: str, mime_type: Optional[str], value: Any) -> Optional[Dict[str, Any]]:
    """Normalize and validate federated MCP Apps resource metadata."""
    extension_metadata = optional_extension_metadata(value)
    validate_ui_resource(resource_uri, mime_type, extension_metadata)
    return extension_metadata


def gateway_capability_loaders() -> tuple:
    """Eager-load options for GatewayRead capability counts (id-only, no BLOBs/credentials).

    Loads only the primary key of each child collection so len() works without
    materializing full rows (tool input_schema/auth_value, resource binary/text content, etc).
    The returned objects must only be counted, never have other attributes touched -
    unloaded columns trigger a per-row lazy-load SELECT (N+1) if accessed.
    """
    return (
        selectinload(DbGateway.tools).load_only(DbTool.id),
        selectinload(DbGateway.prompts).load_only(DbPrompt.id),
        selectinload(DbGateway.resources).load_only(DbResource.id),
    )


# Initialize logging service first
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)

# Initialize structured logger and audit trail for gateway operations
structured_logger = get_structured_logger("gateway_service")
audit_trail = get_audit_trail_service()


GW_FAILURE_THRESHOLD = settings.unhealthy_threshold
GW_HEALTH_CHECK_INTERVAL = settings.health_check_interval

# Jitter only shortens a health-loop tick, so the refresh interval plus one tick bound still holds.
HEALTH_LOOP_JITTER_FRACTION = 0.1


def _jittered_tick(interval: float, rand: Callable[[], float] = random.random) -> float:
    """Shorten a health-loop interval by up to ``HEALTH_LOOP_JITTER_FRACTION``.

    Args:
        interval: Base interval in seconds.
        rand: Source of uniform values in ``[0, 1)``.

    Returns:
        Interval between ``interval * (1 - HEALTH_LOOP_JITTER_FRACTION)`` and ``interval``.

    Examples:
        >>> _jittered_tick(60, rand=lambda: 0.0)
        60.0
        >>> _jittered_tick(60, rand=lambda: 1.0)
        54.0
    """
    return interval * (1 - HEALTH_LOOP_JITTER_FRACTION * rand())


def _refresh_backoff_seconds(failures: int, tick: float, cap: float, rand: Callable[[], float] = random.random) -> float:
    """Return the delay before retrying a failed auto-refresh.

    Args:
        failures: Number of consecutive failed refreshes.
        tick: Health-loop interval in seconds.
        cap: Maximum delay in seconds.
        rand: Source of uniform values in ``[0, 1)``.

    Returns:
        ``min(cap, tick * 2 ** failures)`` scaled by a factor between 0.5 and 1.

    Examples:
        >>> [_refresh_backoff_seconds(n, 60, 300, rand=lambda: 1.0) for n in range(4)]
        [60.0, 120.0, 240.0, 300.0]
    """
    return min(cap, tick * 2**failures) * (0.5 + 0.5 * rand())


# Only delete MCP-discovered items (not user-created entries)
MCP_SYNC_CREATED_VIA_VALUES = {"MCP", "federation", "health_check", "manual_refresh", "notification_service", "oauth", "update"}


_DISCOVERY_PURPOSE = "discovery"
_DISCOVERY_OVERRIDE_KEYS = ("token_url", "client_id", "client_secret", "token_endpoint_auth_method")


def build_discovery_oauth_config(oauth_config: Optional[dict]) -> Optional[dict]:
    """Derive the effective client-credentials config for a token-exchange gateway's discovery credential.

    Client-auth keys inherit from the parent config, and ``discovery`` overrides them.
    The result never carries token-exchange keys, so it cannot drive a per-user exchange.

    Args:
        oauth_config: Gateway ``oauth_config``, or ``None``.

    Returns:
        A new ``client_credentials`` config dict, or ``None`` when the config has no ``discovery`` object.

    Examples:
        >>> parent = {"grant_type": "token-exchange", "token_url": "https://as/token", "client_id": "c", "scopes": ["a"], "target_audience": "x"}
        >>> build_discovery_oauth_config({**parent, "discovery": {"grant_type": "client_credentials"}})
        {'token_url': 'https://as/token', 'client_id': 'c', 'grant_type': 'client_credentials', 'scopes': ['a']}
        >>> build_discovery_oauth_config({**parent, "discovery": {"grant_type": "client_credentials", "client_id": "svc", "scopes": ["mcp.discover"]}})
        {'token_url': 'https://as/token', 'client_id': 'svc', 'grant_type': 'client_credentials', 'scopes': ['mcp.discover']}
        >>> build_discovery_oauth_config(parent) is None
        True
        >>> build_discovery_oauth_config(None) is None
        True
    """
    if not isinstance(oauth_config, dict):
        return None
    discovery = oauth_config.get("discovery")
    if not isinstance(discovery, dict):
        return None
    effective: dict = {key: oauth_config[key] for key in SERVICE_TOKEN_CLIENT_AUTH_KEYS if oauth_config.get(key) is not None}
    for key in _DISCOVERY_OVERRIDE_KEYS:
        if discovery.get(key) not in (None, ""):
            effective[key] = discovery[key]
    effective["grant_type"] = "client_credentials"
    scopes = discovery.get("scopes") if discovery.get("scopes") else oauth_config.get("scopes")
    if scopes:
        effective["scopes"] = list(scopes)
    return effective


class GatewayError(Exception):
    """Base class for gateway-related errors.

    Examples:
        >>> error = GatewayError("Test error")
        >>> str(error)
        'Test error'
        >>> isinstance(error, Exception)
        True
    """


class GatewayToolNameConflictError(GatewayError):
    """Raised when a federated tool would shadow a tool in its visibility scope."""

    message = "Gateway tool name conflicts with an existing tool"

    def __init__(self, invocation_name: str):
        """Store only normalized conflicting invocation name for safe diagnostics."""
        super().__init__(self.message)
        self.invocation_name = invocation_name


def _build_gateway_tool_invocation_name(gateway_name: str, tool_name: str) -> str:
    """Return gateway-prefixed invocation name using ORM naming semantics."""
    return build_gateway_tool_invocation_name(gateway_name, tool_name)


class GatewayNotFoundError(GatewayError):
    """Raised when a requested gateway is not found.

    Examples:
        >>> error = GatewayNotFoundError("Gateway not found")
        >>> str(error)
        'Gateway not found'
        >>> isinstance(error, GatewayError)
        True
    """


class GatewayNameConflictError(GatewayError):
    """Raised when a gateway name conflicts with existing (active or inactive) gateway.

    Args:
        name: The conflicting gateway name
        enabled: Whether the existing gateway is enabled
        gateway_id: ID of the existing gateway if available
        visibility: The visibility of the gateway ("public" or "team").

    Examples:
    >>> error = GatewayNameConflictError("test_gateway")
    >>> str(error)
    'Public Gateway already exists with name: test_gateway'
        >>> error.name
        'test_gateway'
        >>> error.enabled
        True
        >>> error.gateway_id is None
        True

    >>> error_inactive = GatewayNameConflictError("inactive_gw", enabled=False, gateway_id=123)
    >>> str(error_inactive)
    'Public Gateway already exists with name: inactive_gw (currently inactive, ID: 123)'
        >>> error_inactive.enabled
        False
        >>> error_inactive.gateway_id
        123
    """

    def __init__(self, name: str, enabled: bool = True, gateway_id: Optional[int] = None, visibility: Optional[str] = "public"):
        """Initialize the error with gateway information.

        Args:
            name: The conflicting gateway name
            enabled: Whether the existing gateway is enabled
            gateway_id: ID of the existing gateway if available
            visibility: The visibility of the gateway ("public" or "team").
        """
        self.name = name
        self.enabled = enabled
        self.gateway_id = gateway_id
        if visibility == "team":
            vis_label = "Team-level"
        else:
            vis_label = "Public"
        message = f"{vis_label} Gateway already exists with name: {name}"
        if not enabled:
            message += f" (currently inactive, ID: {gateway_id})"
        super().__init__(message)


class GatewayDuplicateConflictError(GatewayError):
    """Raised when a gateway conflicts with an existing gateway (same URL + credentials).

    This error is raised when attempting to register a gateway with a URL and
    authentication credentials that already exist within the same scope:
    - Public: Global uniqueness required across all public gateways.
    - Team: Uniqueness required within the same team.
    - Private: Uniqueness required for the same user, a user cannot have two private gateways with the same URL and credentials.

    Args:
        duplicate_gateway: The existing conflicting gateway (DbGateway instance).

    Examples:
        >>> # Public gateway conflict with the same URL and basic auth
        >>> existing_gw = DbGateway(url="https://api.example.com", id="abc-123", enabled=True, visibility="public", team_id=None, name="API Gateway", owner_email="alice@example.com")
        >>> error = GatewayDuplicateConflictError(
        ...     duplicate_gateway=existing_gw
        ... )
        >>> str(error)
        'The Server already exists in Public scope (Name: API Gateway, Status: active)'

        >>> # Team gateway conflict with the same URL and OAuth credentials
        >>> team_gw = DbGateway(url="https://api.example.com", id="def-456", enabled=False, visibility="team", team_id="engineering-team", name="API Gateway", owner_email="bob@example.com")
        >>> error = GatewayDuplicateConflictError(
        ...     duplicate_gateway=team_gw
        ... )
        >>> str(error)
        'The Server already exists in your Team (Name: API Gateway, Status: inactive). You may want to re-enable the existing gateway instead.'

        >>> # Private gateway conflict (same user cannot have two gateways with the same URL)
        >>> private_gw = DbGateway(url="https://api.example.com", id="ghi-789", enabled=True, visibility="private", team_id="none", name="API Gateway", owner_email="charlie@example.com")
        >>> error = GatewayDuplicateConflictError(
        ...     duplicate_gateway=private_gw
        ... )
        >>> str(error)
        'The Server already exists in "private" scope (Name: API Gateway, Status: active)'
    """

    def __init__(
        self,
        duplicate_gateway: "DbGateway",
    ):
        """Initialize the error with gateway information.

        Args:
            duplicate_gateway: The existing conflicting gateway (DbGateway instance)
        """
        self.duplicate_gateway = duplicate_gateway
        self.url = duplicate_gateway.url
        self.gateway_id = duplicate_gateway.id
        self.enabled = duplicate_gateway.enabled
        self.visibility = duplicate_gateway.visibility
        self.team_id = duplicate_gateway.team_id
        self.name = duplicate_gateway.name

        # Build scope description
        if self.visibility == "public":
            scope_desc = "Public scope"
        elif self.visibility == "team" and self.team_id:
            scope_desc = "your Team"
        else:
            scope_desc = f'"{self.visibility}" scope'

        # Build status description
        status = "active" if self.enabled else "inactive"

        # Construct error message
        message = f"The Server already exists in {scope_desc} (Name: {self.name}, Status: {status})"

        # Add helpful hint for inactive gateways
        if not self.enabled:
            message += ". You may want to re-enable the existing gateway instead."

        super().__init__(message)


class GatewayLookupConflictError(GatewayError):
    """Raised when a gateway name/slug lookup matches multiple visible gateways."""

    def __init__(self, identifier: str):
        """Store ambiguous identifier and build conflict message."""
        self.identifier = identifier
        super().__init__(f"Gateway identifier '{identifier}' is ambiguous across multiple visible gateways")


class GatewayConnectionError(GatewayError):
    """Raised when gateway connection fails.

    Carries a stable ``reason_code`` so callers log why the connection failed without
    parsing the human-readable message.

    Examples:
        >>> error = GatewayConnectionError("Connection failed")
        >>> str(error)
        'Connection failed'
        >>> error.reason_code
        'gateway_connection_failed'
        >>> isinstance(error, GatewayError)
        True
    """

    def __init__(self, message: str, reason_code: str = "gateway_connection_failed") -> None:
        """Store the failure message and its stable reason code.

        Args:
            message: Human-readable, already sanitized failure message.
            reason_code: Stable machine-readable code, e.g. ``gateway_tls_failed``.
        """
        self.reason_code = reason_code
        super().__init__(message)


def classify_connection_failure(exc: BaseException) -> str:
    """Map a transport exception to a stable gateway reason code.

    Walks the ``__cause__``/``__context__`` chain and every ``ExceptionGroup`` member:
    httpx wraps a TLS failure in a transport error, and the MCP SDK task group wraps that
    again, both of which would otherwise read as a plain initialization failure.

    Args:
        exc: The exception raised while connecting to or initializing a gateway.

    Returns:
        str: ``gateway_tls_failed``, ``gateway_connection_failed``, or ``gateway_initialization_failed``.

    Examples:
        >>> classify_connection_failure(ssl.SSLError("handshake failed"))
        'gateway_tls_failed'
        >>> classify_connection_failure(OSError("connection refused"))
        'gateway_connection_failed'
        >>> classify_connection_failure(ValueError("bad payload"))
        'gateway_initialization_failed'
        >>> classify_connection_failure(ExceptionGroup("tg", [ssl.SSLError("handshake failed")]))
        'gateway_tls_failed'
        >>> classify_connection_failure(ExceptionGroup("tg", [OSError("refused")]))
        'gateway_connection_failed'
    """
    transport_errors = (httpx.TransportError, httpx2.TransportError, OSError, TimeoutError, asyncio.TimeoutError)
    seen: Set[int] = set()
    pending: List[Optional[BaseException]] = [exc]
    transport_seen = False

    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLError):
            return "gateway_tls_failed"
        if isinstance(current, transport_errors):
            transport_seen = True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        pending.append(current.__cause__)
        pending.append(current.__context__)

    return "gateway_connection_failed" if transport_seen else "gateway_initialization_failed"


_IMPORT_CREDENTIALS_REQUIRED = "Import requires gateway credentials"


def gateway_requires_credentials(gateway: DbGateway | GatewayRead) -> bool:
    """Return whether an imported gateway is blocked on credentials."""
    return getattr(gateway, "status", None) == "pending" and getattr(gateway, "status_message", None) == _IMPORT_CREDENTIALS_REQUIRED


def _is_upstream_unauthorized(exc: BaseException) -> bool:
    """Detect an upstream HTTP 401 in an exception chain or group."""
    pending = [exc]
    seen = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        response = getattr(error, "response", None)
        if getattr(response, "status_code", None) == 401:
            return True
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)
        pending.extend(cause for cause in (error.__cause__, error.__context__) if cause is not None)
    return False


class GatewayCredentialError(GatewayError):
    """Raised when a stored/decrypted gateway credential is malformed (e.g. contains an
    invisible Unicode character that cannot be encoded into an HTTP header).

    Kept distinct from GatewayConnectionError so callers can tell "the credential is
    invalid" apart from "the gateway is unreachable" -- the two were previously
    conflated, which sent troubleshooting toward the network stack for a problem that
    was actually a malformed stored value.

    Examples:
        >>> error = GatewayCredentialError("Credential invalid")
        >>> str(error)
        'Credential invalid'
        >>> isinstance(error, GatewayError)
        True
        >>> isinstance(error, GatewayConnectionError)
        False
    """


class OAuthToolValidationError(GatewayConnectionError):
    """Raised when tool validation fails during OAuth-driven fetch."""


def _validate_gateway_team_assignment(db: Session, user_email: Optional[str], target_team_id: Optional[str]) -> None:
    """Validate team assignment for gateway updates.

    Args:
        db: Database session used for membership checks.
        user_email: Requesting user email. When omitted, ownership checks are skipped.
        target_team_id: Team identifier to validate.

    Raises:
        ValueError: If team does not exist or caller lacks ownership.
    """
    if not target_team_id:
        raise PublicValidationError("Cannot set visibility to 'team' without a team_id")

    team = db.query(DbEmailTeam).filter(DbEmailTeam.id == target_team_id).first()
    if not team:
        raise PublicValidationError(f"Team {target_team_id} not found")

    if not user_email:
        return

    membership = (
        db.query(DbEmailTeamMember)
        .filter(DbEmailTeamMember.team_id == target_team_id, DbEmailTeamMember.user_email == user_email, DbEmailTeamMember.is_active, DbEmailTeamMember.role == "owner")
        .first()
    )
    if not membership:
        raise PublicValidationError("User membership in team not sufficient for this update.")


async def _evict_upstream_sessions_for_gateway(gateway_id: str) -> int:
    """Close every upstream MCP session bound to ``gateway_id``.

    Called after gateway deletion or an update that changes the connect
    parameters (url, auth_type, auth_value, auth_query_params, oauth_config).
    Without this, the UpstreamSessionRegistry keeps handing the stale
    ClientSession back on the next acquire, so in-flight downstream sessions
    keep talking to the old URL / with old credentials (see #4205).

    Tolerates an uninitialized registry (unit tests, early startup) and any
    registry-side exception — eviction is best-effort and must not block
    gateway mutation.

    Args:
        gateway_id: Gateway whose upstream sessions should be closed.

    Returns:
        The number of upstream sessions evicted (0 if the registry is
        unavailable or nothing matched).
    """
    # First-Party
    from mcpgateway.services.upstream_session_registry import (  # pylint: disable=import-outside-toplevel
        get_upstream_session_registry,
        RegistryNotInitializedError,
    )

    try:
        return await get_upstream_session_registry().evict_gateway(gateway_id)
    except RegistryNotInitializedError:
        # Unit tests / very-early startup — nothing to evict by definition.
        return 0
    except Exception as exc:  # noqa: BLE001 — see docstring; logged at warning because this
        # fires POST-commit: auth / URL / TLS change is already persisted, so a silent eviction
        # failure leaves in-flight downstream sessions talking to the stale gateway state.
        logger.warning(
            "Upstream session eviction for gateway %s failed (%s: %s); stale sessions may persist until their downstream session ends",
            gateway_id,
            type(exc).__name__,
            exc,
        )
        return 0


@dataclass(frozen=True)
class GatewayConnectionMaterial:
    """Gateway init inputs split for persistence-safe reuse.

    Encrypted query params remain available for persistence paths. Decrypted
    query params plus mTLS material are for outbound initialization only.
    """

    url: str
    auth_query_params_encrypted: Optional[Dict[str, str]]
    auth_query_params_decrypted: Optional[Dict[str, str]]
    client_cert: Optional[str]
    client_key: Optional[str]


@dataclass(frozen=True)
class GatewayCatalogSyncResult:
    """Result of syncing fetched gateway catalog items into ORM objects."""

    new_tool_names: List[str]
    new_resource_uris: Optional[List[str]]
    new_prompt_names: Optional[List[str]]
    tools_to_add: List[DbTool]
    resources_to_add: List[DbResource]
    prompts_to_add: List[DbPrompt]

    @property
    def items_added(self) -> int:
        """Total count of new catalog items."""
        return len(self.tools_to_add) + len(self.resources_to_add) + len(self.prompts_to_add)


@dataclass(frozen=True)
class GatewayCatalogReconcileResult:
    """Counts produced by applying synced catalog changes to DB state."""

    tools_added: int
    resources_added: int
    prompts_added: int
    tools_removed: int
    resources_removed: int
    prompts_removed: int


@dataclass(frozen=True)
class AuthCodeRefreshHeaders:
    """Resolved Authorization header plus advisory warnings from OAuth claim validation."""

    headers: Dict[str, str]
    warnings: List[str]


@dataclass(frozen=True)
class GatewayRegistrationPreparation:
    """Prepared gateway registration state reused by sync and async create paths."""

    slug_name: str
    normalized_url: str
    auth_type: Optional[str]
    auth_value: Any
    authentication_headers: Optional[Dict[str, str]]
    auth_query_params_encrypted: Optional[Dict[str, str]]
    auth_query_params_decrypted: Optional[Dict[str, str]]
    init_url: str
    oauth_config: Optional[Dict[str, Any]]
    sigv4_config: Optional[Dict[str, Any]]
    ca_certificate: Optional[str]
    init_client_cert: Optional[str]
    init_client_key: Optional[str]
    gateway_mode: str


class GatewayService(BaseService):  # pylint: disable=too-many-instance-attributes
    """Service for managing federated gateways.

    Handles:
    - Gateway registration and health checks
    - Capability negotiation
    - Federation events
    - Active/inactive status management
    """

    _visibility_model_cls = DbGateway

    def __init__(self) -> None:
        """Initialize the gateway service.

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from mcpgateway.services.event_service import EventService
            >>> from mcpgateway.utils.retry_manager import ResilientHttpClient
            >>> from mcpgateway.services.tool_service import ToolService
            >>> service = GatewayService()
            >>> isinstance(service._event_service, EventService)
            True
            >>> isinstance(service._http_client, ResilientHttpClient)
            True
            >>> service._health_check_interval == GW_HEALTH_CHECK_INTERVAL
            True
            >>> service._health_check_task is None
            True
            >>> isinstance(service._active_gateways, set)
            True
            >>> len(service._active_gateways)
            0
            >>> service._stream_response is None
            True
            >>> isinstance(service._pending_responses, dict)
            True
            >>> len(service._pending_responses)
            0
            >>> isinstance(service.tool_service, ToolService)
            True
            >>> isinstance(service._gateway_failure_counts, dict)
            True
            >>> len(service._gateway_failure_counts)
            0
            >>> hasattr(service, 'redis_url')
            True
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> import asyncio
            >>> asyncio.run(service._http_client.aclose())
        """
        self._http_client = ResilientHttpClient(client_args={"timeout": settings.federation_timeout, "verify": not settings.skip_ssl_verify})
        self._health_check_interval = GW_HEALTH_CHECK_INTERVAL
        self._health_check_task: Optional[asyncio.Task] = None
        self._lifecycle_task: Optional[asyncio.Task] = None
        self._active_gateways: Set[str] = set()  # Track active gateway URLs
        self._stream_response = None
        self._pending_responses = {}
        # Hot/cold server classification service (initialized in initialize())
        self._classification_service: Optional[Any] = None
        # Prefer using the globally-initialized singletons from the service modules
        # so events propagate via their initialized EventService/Redis clients.
        # Import lazily and fall back to creating local instances when the module-level
        # __getattr__ singletons are not yet available (e.g. circular import during
        # Gunicorn --preload).
        # First-Party
        try:
            # First-Party
            from mcpgateway.services.prompt_service import prompt_service
        except ImportError:
            # First-Party
            from mcpgateway.services.prompt_service import PromptService

            prompt_service = PromptService()
        try:
            # First-Party
            from mcpgateway.services.resource_service import resource_service
        except ImportError:
            # First-Party
            from mcpgateway.services.resource_service import ResourceService

            resource_service = ResourceService()
        try:
            # First-Party
            from mcpgateway.services.tool_service import tool_service
        except ImportError:
            # First-Party
            from mcpgateway.services.tool_service import ToolService

            tool_service = ToolService()

        self.tool_service = tool_service
        self.prompt_service = prompt_service
        self.resource_service = resource_service
        self._gateway_failure_counts: dict[str, int] = {}
        self._refresh_failures: dict[str, tuple[int, float]] = {}  # gateway_id -> (failure count, monotonic time of next allowed auto-refresh)
        self.oauth_manager = OAuthManager(request_timeout=settings.oauth_request_timeout, max_retries=settings.oauth_max_retries)
        self._event_service = EventService(channel_name="mcpgateway:gateway_events")
        self._token_exchange_cache = TokenExchangeCache(redis_url=getattr(settings, "redis_url", None))
        self._service_token_cache = get_service_token_cache()

        # Per-gateway refresh locks to prevent concurrent refreshes for the same gateway
        self._refresh_locks: Dict[str, asyncio.Lock] = {}

        # authorization_code gateways already reported as needing a manual refresh, so the
        # auto-refresh skip is logged once per gateway rather than on every health cycle
        self._manual_refresh_notified: Set[str] = set()

        # For health checks, we determine the leader instance.
        self.redis_url = settings.redis_url if settings.cache_type == "redis" else None
        self._instance_id = str(uuid.uuid4())  # Unique ID for this process and DB lifecycle claims

        # Initialize optional Redis client holder (set in initialize())
        self._redis_client: Optional[Any] = None

        # Leader election settings from config
        if self.redis_url and REDIS_AVAILABLE:
            self._leader_key = settings.redis_leader_key
            self._leader_ttl = settings.redis_leader_ttl
            self._leader_heartbeat_interval = settings.redis_leader_heartbeat_interval
            self._leader_heartbeat_task: Optional[asyncio.Task] = None
            self._follower_election_task: Optional[asyncio.Task] = None

            # Log instance mapping for debugging
            logger.info("Instance started: instance_id=%s, port=%s, pid=%s", self._instance_id, settings.port, os.getpid())

        # Always initialize file lock as fallback (used if Redis connection fails at runtime)
        if settings.cache_type != "none":
            temp_dir = tempfile.gettempdir()
            user_path = os.path.normpath(settings.filelock_name)
            if os.path.isabs(user_path):
                user_path = os.path.relpath(user_path, start=os.path.splitdrive(user_path)[0] + os.sep)
            full_path = os.path.join(temp_dir, user_path)
            self._lock_path = full_path.replace("\\", "/")
            self._file_lock = FileLock(self._lock_path)
            self._file_lock_pid = os.getpid()

    @staticmethod
    async def _auto_discover_oauth_endpoints(raw_oauth_config: Optional[dict]) -> Optional[dict]:
        """Auto-discover OAuth endpoints from issuer metadata if needed.

        Args:
            raw_oauth_config: The raw OAuth config dict with potential 'issuer' key.

        Returns:
            The (possibly mutated) raw_oauth_config dict.
        """
        if not raw_oauth_config:
            return raw_oauth_config
        issuer = raw_oauth_config.get("issuer")
        has_token_url = raw_oauth_config.get("token_url")
        has_authz_url = raw_oauth_config.get("authorization_url")
        if not issuer or (has_token_url and has_authz_url):
            return raw_oauth_config

        # First-Party
        from mcpgateway.services.dcr_service import DcrError, DcrService, validate_issuer_scoped_endpoint  # pylint: disable=import-outside-toplevel

        try:
            SecurityValidator.validate_url(issuer, "OAuth issuer URL")
        except ValueError as _e:
            logger.warning("OAuth endpoint discovery skipped for issuer %s: %s", issuer, _e)
            return raw_oauth_config

        async def _validate_discovered(url: str, name: str, issuer_scoped: bool = False) -> bool:
            """Validate a discovered OAuth endpoint URL.

            Args:
                url: The endpoint URL to validate
                name: Human-readable name of the endpoint for logging
                issuer_scoped: Require the URL to share the issuer origin

            Returns:
                True if URL passes security validation, False otherwise
            """
            try:
                if issuer_scoped:
                    await validate_issuer_scoped_endpoint(url, issuer, name)
                else:
                    SecurityValidator.validate_url(url, name)
                return True
            except (ValueError, DcrError) as _e:
                logger.warning("Discovered %s rejected for issuer %s: %s", name, issuer, _e)
                return False

        try:
            _dcr = DcrService()
            _metadata = await _dcr.discover_as_metadata(issuer)
            issuer_scoped = not raw_oauth_config.get("client_id")
            token_endpoint = _metadata.get("token_endpoint")
            if token_endpoint and not raw_oauth_config.get("token_url") and await _validate_discovered(token_endpoint, "token_endpoint", issuer_scoped):
                raw_oauth_config["token_url"] = token_endpoint
            authz_endpoint = _metadata.get("authorization_endpoint")
            if authz_endpoint and not raw_oauth_config.get("authorization_url") and await _validate_discovered(authz_endpoint, "authorization_endpoint", issuer_scoped):
                raw_oauth_config["authorization_url"] = authz_endpoint
            jwks_uri = _metadata.get("jwks_uri")
            if jwks_uri and not raw_oauth_config.get("jwks_uri") and await _validate_discovered(jwks_uri, "jwks_uri"):
                raw_oauth_config["jwks_uri"] = jwks_uri
            raw_oauth_config["dcr_available"] = bool(_metadata.get("registration_endpoint"))
            raw_oauth_config["endpoints_discovered"] = True
            logger.info("Auto-discovered OAuth endpoints for issuer %s", issuer)
        except Exception as _e:  # pylint: disable=broad-except
            logger.warning("OAuth endpoint discovery failed for issuer %s: %s", issuer, _e)
        return raw_oauth_config

    _VALID_SUBJECT_TOKEN_SOURCES = ("inbound_user_jwt",)
    _DEFAULT_REQUESTED_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"  # nosec B105 - RFC 8693 URI
    # RFC 8693 §3: "jwt" means a generic JWT is being sent, vs "access_token" which implies
    # a token the AS itself previously issued and can recognize as one of its own. CF's inbound
    # subject token is a CF-issued JWT, not an AS-issued access token, so "jwt" is the correct
    # default subject_token_type for ASes that enforce the distinction (e.g. Keycloak).
    _DEFAULT_SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"  # nosec B105 - RFC 8693 URI
    _TOKEN_TYPE_URI_PREFIX = "urn:ietf:params:oauth:token-type:"  # nosec B105 - RFC 8693 URI prefix

    @staticmethod
    def _initialize_skips_discovery(oauth_config: Optional[dict]) -> bool:
        """Report whether ``_initialize_gateway()`` skips discovery for this config without pre-auth headers.

        A token-exchange gateway without a discovery credential has no subject token
        outside a user request, so ``_initialize_gateway()`` returns empty capability
        and catalog lists for it. Callers use this to keep the stored catalog instead
        of pruning it against that empty result. With a discovery credential,
        initialization discovers for real and the result reconciles normally.

        Args:
            oauth_config: Stored gateway oauth_config, or ``None``.

        Returns:
            True when initialization skips discovery for this config.

        Examples:
            >>> GatewayService._initialize_skips_discovery({"grant_type": "token-exchange"})
            True
            >>> GatewayService._initialize_skips_discovery({"grant_type": "token-exchange", "discovery": {"grant_type": "client_credentials"}})
            False
            >>> GatewayService._initialize_skips_discovery({"grant_type": "client_credentials"})
            False
            >>> GatewayService._initialize_skips_discovery(None)
            False
        """
        return isinstance(oauth_config, dict) and oauth_config.get("grant_type") == "token-exchange" and build_discovery_oauth_config(oauth_config) is None

    @classmethod
    def _discovery_result_is_unusable(cls, gateway: DbGateway, tools: list, resources: list, prompts: list) -> bool:
        """Report whether an initialization result must not drive stale-catalog cleanup.

        Args:
            gateway: Gateway whose stored oauth_config was used for initialization.
            tools: Tools returned by initialization.
            resources: Resources returned by initialization.
            prompts: Prompts returned by initialization.

        Returns:
            True when initialization skipped discovery and returned nothing.
        """
        return not tools and not resources and not prompts and cls._initialize_skips_discovery(gateway.oauth_config)

    @staticmethod
    def _validate_token_exchange_config(oauth_config: Optional[dict]) -> Optional[dict]:
        """Validate and default RFC 8693 token-exchange config. No-op for other grants.

        Args:
            oauth_config: Raw gateway oauth_config dict.

        Returns:
            The config with token-exchange defaults applied.

        Raises:
            ValueError: If grant_type is token-exchange but config is invalid.
        """
        if not oauth_config or oauth_config.get("grant_type") != "token-exchange":
            return oauth_config

        if not oauth_config.get("target_audience"):
            raise PublicValidationError("target_audience is required for token-exchange grant type")
        token_url = oauth_config.get("token_url")
        if not token_url:
            raise PublicValidationError("token_url is required for token-exchange grant type")
        # SSRF guard (B4): the user's inbound CF JWT is sent to token_url as the
        # subject_token, so token_url must pass the same egress validation the
        # auto-discover path applies to `issuer`. Raises ValueError on internal /
        # disallowed hosts.
        try:
            SecurityValidator.validate_url(token_url, "OAuth token URL")
        except ValueError as e:
            # L7: a rejected token_url is a security-relevant config attempt; record it
            # (sanitized) so the security audit sees attempted SSRF-shaped configs.
            logger.warning("Rejected token-exchange token_url for SSRF/validation: %s", SecurityValidator.sanitize_log_message(str(e)))
            raise

        source = oauth_config.setdefault("subject_token_source", "inbound_user_jwt")
        if source not in GatewayService._VALID_SUBJECT_TOKEN_SOURCES:
            raise PublicValidationError(f"subject_token_source must be one of {GatewayService._VALID_SUBJECT_TOKEN_SOURCES}, got '{source}'")

        oauth_config.setdefault("requested_token_type", GatewayService._DEFAULT_REQUESTED_TOKEN_TYPE)
        oauth_config.setdefault("subject_token_type", GatewayService._DEFAULT_SUBJECT_TOKEN_TYPE)
        GatewayService._validate_discovery_config(oauth_config.get("discovery"))
        GatewayService._validate_actor_token_config(oauth_config)
        return oauth_config

    @staticmethod
    def _validate_actor_token_config(oauth_config: dict) -> None:
        """Default and validate the RFC 8693 delegation keys of a token-exchange config in place.

        The private key that ``client_assertion`` signs with is validated in
        ``_validate_private_key_jwt_config``, which can resolve masked placeholders.

        Args:
            oauth_config: Token-exchange oauth_config dict.

        Raises:
            ValueError: If ``actor_token_source`` is not a supported value,
                ``actor_token_type`` is not an RFC 8693 token type URI, or the
                ``actor`` override is invalid.
        """
        source = oauth_config.get("actor_token_source") or ACTOR_TOKEN_SOURCE_NONE
        if source not in ACTOR_TOKEN_SOURCES:
            raise PublicValidationError(f"actor_token_source must be one of {ACTOR_TOKEN_SOURCES}")
        oauth_config["actor_token_source"] = source
        GatewayService._validate_actor_override(oauth_config.get("actor"), source)
        if source == ACTOR_TOKEN_SOURCE_NONE:
            oauth_config.pop("actor_token_type", None)
            return
        token_type = oauth_config.get("actor_token_type") or DEFAULT_ACTOR_TOKEN_TYPES[source]
        if not isinstance(token_type, str) or not token_type.startswith(GatewayService._TOKEN_TYPE_URI_PREFIX):
            raise PublicValidationError(f"actor_token_type must be an RFC 8693 token type URI starting with '{GatewayService._TOKEN_TYPE_URI_PREFIX}'")
        oauth_config["actor_token_type"] = token_type

    @staticmethod
    def _validate_actor_override(actor: Any, source: str) -> None:
        """Validate the optional ``actor`` client override against the defaulted actor token source.

        Args:
            actor: The ``oauth_config["actor"]`` value, or ``None``.
            source: The defaulted ``actor_token_source``.

        Raises:
            ValueError: If ``actor`` is not an object, has no ``client_id``, is used with a
                source other than ``client_credentials``, or carries a ``token_url`` that fails egress validation.
        """
        if actor is None:
            return
        if not isinstance(actor, dict):
            raise PublicValidationError("actor must be an object")
        if not isinstance(actor.get("client_id"), str) or not actor["client_id"].strip():
            raise PublicValidationError("actor.client_id is required")
        if source != ACTOR_TOKEN_SOURCE_CLIENT_CREDENTIALS:
            raise PublicValidationError(f"actor is only supported with actor_token_source {ACTOR_TOKEN_SOURCE_CLIENT_CREDENTIALS}")
        token_url = actor.get("token_url")
        if token_url:
            # Same egress guard as the parent token_url: the gateway POSTs the actor client credentials here.
            try:
                SecurityValidator.validate_url(token_url, "OAuth token URL")
            except ValueError as e:
                logger.warning("Rejected token-exchange actor.token_url for SSRF/validation: %s", SecurityValidator.sanitize_log_message(str(e)))
                raise

    @staticmethod
    def _validate_discovery_config(discovery: Any) -> None:
        """Validate the optional discovery credential of a token-exchange config.

        The private-key material of the effective discovery config is validated in
        ``_validate_private_key_jwt_config``, which can resolve masked placeholders.

        Args:
            discovery: The ``oauth_config["discovery"]`` value, or ``None``.

        Raises:
            ValueError: If ``discovery`` is not an object, names an unsupported grant or
                auth method, or carries a ``token_url`` that fails egress validation.
        """
        if discovery is None:
            return
        if not isinstance(discovery, dict):
            raise PublicValidationError("discovery must be an object")
        if discovery.get("grant_type") not in OAUTH_DISCOVERY_GRANT_TYPES:
            raise PublicValidationError(f"discovery.grant_type must be one of {OAUTH_DISCOVERY_GRANT_TYPES}")
        token_url = discovery.get("token_url")
        if token_url:
            # Same egress guard as the parent token_url: the gateway POSTs client credentials here.
            try:
                SecurityValidator.validate_url(token_url, "OAuth token URL")
            except ValueError as e:
                logger.warning("Rejected token-exchange discovery.token_url for SSRF/validation: %s", SecurityValidator.sanitize_log_message(str(e)))
                raise
        raw_method = discovery.get("token_endpoint_auth_method")
        if raw_method is not None and normalize_token_endpoint_auth_method(raw_method) not in SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS:
            raise PublicValidationError(f"discovery.token_endpoint_auth_method must be one of {sorted(SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS)}")

    @staticmethod
    def _validate_private_key_jwt_config(oauth_config: Optional[dict], existing_oauth_config: Optional[dict] = None) -> None:
        """Validate the *effective* ``private_key_jwt`` key before persistence. No-op for other methods.

        Validates the key the gateway will actually sign with, not the value the
        request happened to carry. A request may name the key three ways, and the
        earlier version of this gate returned early on two of them:

        - A masked placeholder means "keep the stored key". Resolved against
          ``existing_oauth_config`` and validated against the *requested*
          algorithm, so a masked update cannot switch an RSA gateway to ``ES256``
          and persist a configuration that can never sign. A placeholder with no
          stored key to preserve is rejected, because
          ``protect_oauth_config_for_storage`` turns it into ``None`` and the
          gateway silently loses its key.
        - Stored ciphertext is decrypted and validated, so malformed material
          cannot ride through inside an encrypted envelope. Authorization-code and
          token-exchange gateways defer their first token fetch, so registration
          would otherwise never surface the failure.
        - Raw PEM is validated directly.

        Runs here rather than in the Pydantic schema because only this layer can
        reach the encryption service. A schema-side check would need a weaker
        heuristic and could disagree with this one.

        Args:
            oauth_config: Raw gateway oauth_config dict being applied (create or update).
            existing_oauth_config: The gateway's stored oauth_config on an update,
                read before any field assignment, or ``None`` on create.

        Raises:
            ValueError: If ``token_endpoint_auth_method`` is ``private_key_jwt`` and the
                effective private key is missing, unresolvable, malformed,
                passphrase-protected, undersized, or mismatched with
                ``token_endpoint_auth_signing_alg``. ``register_gateway``
                re-raises it, so creates return HTTP 400; ``update_gateway`` wraps it in
                ``GatewayError``, exactly as it already does for
                ``_validate_token_exchange_config``'s rejections.
        """
        if not oauth_config:
            return

        GatewayService._validate_private_key_jwt_material(oauth_config, existing_oauth_config)
        uses_private_key_jwt = normalize_token_endpoint_auth_method(oauth_config.get("token_endpoint_auth_method")) == "private_key_jwt"
        if oauth_config.get("actor_token_source") == ACTOR_TOKEN_SOURCE_CLIENT_ASSERTION and not uses_private_key_jwt:
            GatewayService._validate_signing_key(oauth_config, existing_oauth_config, "actor_token_source is client_assertion")
        if oauth_config.get("actor_token_source") == ACTOR_TOKEN_SOURCE_CLIENT_CREDENTIALS and isinstance(oauth_config.get("actor"), dict):
            actor_config = build_actor_oauth_config(oauth_config)
            if normalize_token_endpoint_auth_method(actor_config.get("token_endpoint_auth_method")) == "private_key_jwt":
                existing_actor_config = build_actor_oauth_config(existing_oauth_config) if isinstance(existing_oauth_config, dict) else None
                GatewayService._validate_signing_key(actor_config, existing_actor_config, "actor.token_endpoint_auth_method is private_key_jwt")
        discovery_config = build_discovery_oauth_config(oauth_config)
        if discovery_config is not None:
            GatewayService._validate_private_key_jwt_material(discovery_config, build_discovery_oauth_config(existing_oauth_config) or existing_oauth_config)

    @staticmethod
    def _validate_private_key_jwt_material(oauth_config: dict, existing_oauth_config: Optional[dict]) -> None:
        """Validate the effective ``private_key_jwt`` key of one client-auth config. No-op for other methods.

        Args:
            oauth_config: Client-auth config being applied.
            existing_oauth_config: The stored counterpart of ``oauth_config``, or ``None`` on create.

        Raises:
            ValueError: See ``_validate_private_key_jwt_config``.
        """
        # One policy point for this field, shared with the schema and the signing
        # path, so a config this gate skips can never be one the runtime signs
        # with private_key_jwt.
        if normalize_token_endpoint_auth_method(oauth_config.get("token_endpoint_auth_method")) != "private_key_jwt":
            return
        GatewayService._validate_signing_key(oauth_config, existing_oauth_config, "token_endpoint_auth_method is private_key_jwt")

    @staticmethod
    def _validate_signing_key(oauth_config: dict, existing_oauth_config: Optional[dict], requirement: str) -> None:
        """Validate the effective ``private_key`` that the gateway signs JWT assertions with.

        Args:
            oauth_config: Client-auth config being applied.
            existing_oauth_config: The stored counterpart of ``oauth_config``, or ``None`` on create.
            requirement: Reason the key is required, used in the error message.

        Raises:
            ValueError: See ``_validate_private_key_jwt_config``.
        """
        private_key = oauth_config.get("private_key")
        if not isinstance(private_key, str) or not private_key.strip():
            raise ValueError(f"oauth_config.private_key is required when {requirement}")

        signing_alg = oauth_config.get("token_endpoint_auth_signing_alg")
        encryption = get_encryption_service(settings.auth_encryption_secret)
        effective_key = private_key

        if private_key == settings.masked_auth_value:
            stored_key = (existing_oauth_config or {}).get("private_key")
            if not isinstance(stored_key, str) or not stored_key.strip():
                raise ValueError("oauth_config.private_key is the masked placeholder but no stored key exists to preserve; supply the private key material")
            effective_key = stored_key

        if encryption.is_encrypted(effective_key):
            decrypted = encryption.decrypt_secret_or_plaintext(effective_key)
            if not isinstance(decrypted, str) or not decrypted.strip():
                raise ValueError("oauth_config.private_key could not be decrypted for validation; re-supply the private key material")
            effective_key = decrypted

        validate_private_key_material(effective_key, signing_alg if isinstance(signing_alg, str) else None)

    @staticmethod
    async def _enforce_mtls_path_admin_only(
        db: Session,
        client_cert: Optional[str],
        client_key: Optional[str],
        requester_email: Optional[str],
        token_teams: Optional[Sequence[str]] = (),
    ) -> None:
        """Require platform authorization for host-resident client credentials.

        Args:
            db: Database session for permission checks.
            client_cert: Client certificate as inline PEM or a filesystem path.
            client_key: New client key as inline PEM or a filesystem path.
            requester_email: Authenticated actor, independent of resource ownership.
            token_teams: Normalized token scope. Omitted scope means public-only. Explicit None permits platform authorization.
                This scope remains authoritative for imports.

        Raises:
            PermissionError: If the actor cannot configure host-resident credentials.
        """

        if not client_credentials_use_paths(client_cert, client_key):
            return

        # First-Party
        from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

        if token_teams is not None or not requester_email or not await PermissionService(db).check_platform_admin_permission(requester_email, token_teams=None):
            raise PermissionError("Filesystem client certificate and key paths require platform administrator privileges. Supply inline PEM instead.")

    @staticmethod
    async def _enforce_token_exchange_admin_only(db: Session, oauth_config: Optional[dict], requester_email: Optional[str]) -> None:
        """Restrict creating/modifying a token-exchange gateway to platform admins.

        A token-exchange gateway POSTs the caller's inbound JWT to an operator-supplied
        ``token_url`` as ``subject_token`` (see AGENTS.md's SSRF/egress-boundary note), so
        a non-admin who can set ``token_url`` could harvest other users' JWTs by pointing
        it at attacker-controlled infrastructure. No-op for any other grant type.

        ``update_gateway`` also calls this gate with the *stored* oauth_config when the
        update changes the connection destination or TLS material (``url``, ``transport``,
        ``ca_certificate``, ``client_cert``, ``client_key``). Reinitialization sends the
        stored discovery token to that destination, so redirecting an existing
        token-exchange gateway is as privileged as configuring one.

        Args:
            db: Database session.
            oauth_config: Gateway oauth_config dict being applied (create or update), or the
                stored config when an update changes the connection destination. Only
                ``grant_type`` is read, so an encrypted stored config is safe to pass.
            requester_email: Email of the user performing the create/update. ``None``/empty
                means the call originates from a trusted internal flow (config import, which
                is already gated behind the platform-admin-only ``admin.import`` permission)
                rather than a request-scoped HTTP caller, so the gate is skipped. Catalog
                registration now passes the real caller's ``owner_email`` here rather than an
                empty string, so it goes through this gate like any other caller - harmless
                today since catalog-built oauth_config always hardcodes grant_type to
                authorization_code, never token-exchange.

        Raises:
            PermissionError: If grant_type is token-exchange, a requester_email is present,
                and that user does not hold the platform-admin wildcard permission.
        """
        if not oauth_config or oauth_config.get("grant_type") != "token-exchange" or not requester_email:
            return

        # First-Party
        from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

        permission_service = PermissionService(db)
        is_platform_admin = await permission_service.check_permission(requester_email, "*", allow_admin_bypass=True)
        if not is_platform_admin:
            raise PermissionError("Configuring a token-exchange gateway requires platform administrator privileges.")

    @staticmethod
    def _is_destination_changing(
        gateway_update: GatewayUpdate,
        is_url_changing: bool,
        original_transport: Optional[str],
        original_ca_certificate: Optional[str],
        original_client_cert: Optional[str],
    ) -> bool:
        """Report whether an update changes where or how the gateway connects upstream.

        Args:
            gateway_update: The submitted gateway update.
            is_url_changing: Whether the normalized submitted URL differs from the stored URL.
            original_transport: The stored transport.
            original_ca_certificate: The stored CA certificate.
            original_client_cert: The stored mTLS client certificate.

        Returns:
            ``True`` if the URL, transport, CA certificate, client certificate, or client key changes.
            The stored ``client_key`` is encrypted, so any submitted unmasked key counts as a change.
            A masked ``client_key`` counts as unchanged.

        Examples:
            >>> from types import SimpleNamespace
            >>> update = SimpleNamespace(transport="SSE", ca_certificate=None, client_cert=None, client_key=None)
            >>> GatewayService._is_destination_changing(update, False, "SSE", None, None)
            False
            >>> GatewayService._is_destination_changing(update, True, "SSE", None, None)
            True
            >>> GatewayService._is_destination_changing(SimpleNamespace(transport="STREAMABLEHTTP", ca_certificate=None, client_cert=None, client_key=None), False, "SSE", None, None)
            True
        """
        if is_url_changing:
            return True
        transport = getattr(gateway_update, "transport", None)
        if transport is not None and transport != original_transport:
            return True
        ca_certificate = getattr(gateway_update, "ca_certificate", None)
        if ca_certificate is not None and ca_certificate != original_ca_certificate:
            return True
        client_cert = getattr(gateway_update, "client_cert", None)
        if client_cert is not None and client_cert != original_client_cert:
            return True
        client_key = getattr(gateway_update, "client_key", None)
        return client_key is not None and client_key != settings.masked_auth_value

    async def prepare_oauth_config_for_storage(self, db: Session, raw_oauth_config: Optional[dict], requester_email: Optional[str]) -> Optional[dict]:
        """Run the shared enforce/discover/validate/encrypt pipeline for a gateway's oauth_config.

        Every write path that persists a gateway's ``oauth_config`` (interactive gateway
        registration and catalog registration) must apply the same token-exchange admin gate,
        issuer-discovery, and token-exchange defaulting before encrypting for storage - otherwise
        a path that hand-rolls a subset silently loses those checks the moment it needs to support
        a grant type beyond the one it was written for.

        Instance method (rather than static/classmethod) so callers - and unit tests - can patch
        the discovery/validation steps per-instance the same way ``register_gateway`` already
        allows.

        Args:
            db: Database session, forwarded to the token-exchange admin-only gate.
            raw_oauth_config: Raw OAuth config dict to prepare, or None.
            requester_email: Email of the user performing the create/update, for the
                token-exchange admin-only gate. None/empty skips that gate (see
                ``_enforce_token_exchange_admin_only``).

        Returns:
            The encrypted-for-storage oauth_config dict, or None.
        """
        await self._enforce_token_exchange_admin_only(db, raw_oauth_config, requester_email)
        raw_oauth_config = await self._auto_discover_oauth_endpoints(raw_oauth_config)
        raw_oauth_config = self._validate_token_exchange_config(raw_oauth_config)
        self._validate_private_key_jwt_config(raw_oauth_config)
        return await protect_oauth_config_for_storage(raw_oauth_config)

    @staticmethod
    def _sanitize_passthrough_for_token_exchange(passthrough_allowed: Optional[List[str]], grant_type: Optional[str]) -> Optional[List[str]]:
        """Drop ``authorization`` from passthrough when token-exchange owns the header (B3).

        When ``grant_type`` is ``"token-exchange"``, the gateway's exchanged
        ``Authorization`` header must not be overridden by an inbound caller's JWT
        via the passthrough allow-list.

        Args:
            passthrough_allowed: The gateway's configured passthrough header allow-list.
            grant_type: The OAuth grant type for the target gateway, or ``None``
                if the gateway is not an OAuth gateway.

        Returns:
            The list unchanged for any grant type other than ``"token-exchange"``;
            otherwise a copy with ``authorization`` (case-insensitive) removed.
        """
        if grant_type != "token-exchange" or not passthrough_allowed:
            return passthrough_allowed
        return [h for h in passthrough_allowed if h.lower() != "authorization"]

    # Conservative TTL when the AS omits expires_in (RFC 8693 makes it optional).
    # Mirrors ToolService's token-exchange resolver for API parity (both fully tested).
    _TOKEN_EXCHANGE_FALLBACK_TTL = 60

    async def _resolve_token_exchange_header(
        self,
        oauth_config: dict,
        gateway_id: str,
        gateway_name: str,
        app_user_email: Optional[str],
        request_headers: Optional[dict],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> Dict[str, str]:
        """Return the exchanged token cached for this subject JWT, or resolve a fresh token.

        Used for an explicitly authenticated manual gateway refresh, where the HTTP
        caller's inbound JWT is available to use as the RFC 8693 subject token. Never
        falls back to forwarding the caller's raw JWT -- callers without a usable
        subject token get a failure, not a passthrough of unexchanged credentials.

        Args:
            oauth_config: Gateway OAuth configuration (grant_type == "token-exchange").
            gateway_id: Gateway identifier used as a cache key component.
            gateway_name: Gateway display name, used in error messages and logs.
            app_user_email: Authenticated end-user email, used as a cache key component.
            request_headers: Incoming request headers, used to resolve the subject token.
            ca_certificate: Optional custom CA certificate for the token endpoint.
            client_cert: Optional client certificate for mTLS to the token endpoint.
            client_key: Optional client private key for mTLS to the token endpoint.

        Returns:
            A dict with a single Authorization header carrying the exchanged token.

        Raises:
            GatewayConnectionError: If no usable subject token exists or the exchange fails.
        """
        audience = oauth_config.get("target_audience")
        # Fail closed: cache key is (gateway_id, user, audience, subject JWT). Without a user
        # identity there is no "behalf" to act on, and an empty key component
        # would let unrelated principals share one delegated token.
        if not app_user_email:
            raise GatewayConnectionError(f"Token exchange requires an authenticated user identity for gateway '{gateway_name}'. Contact your administrator.")
        user_key = app_user_email
        # Resolve the authenticated subject before any cache access so an
        # opaque bearer cannot receive a token cached for a cookie credential.
        subject_token = extract_subject_jwt(request_headers or {})
        if not subject_token:
            raise GatewayConnectionError(f"User authentication required for token-exchange gateway '{gateway_name}'.")
        sec_logger = get_structured_logger("gateway_service")

        def _coerce_ttl(raw):
            """Coerce the AS-provided expires_in into a positive int TTL, or the fallback.

            Args:
                raw: The raw ``expires_in`` value returned by the authorization server.

            Returns:
                int: ``raw`` as an integer, or the fallback TTL if missing/non-numeric.
            """
            try:
                return int(raw) if raw else self._TOKEN_EXCHANGE_FALLBACK_TTL
            except (TypeError, ValueError):
                return self._TOKEN_EXCHANGE_FALLBACK_TTL

        # Delegation keys never collide with impersonation keys, so a mode change misses stale entries.
        variant = exchange_cache_variant(oauth_config)
        mode = exchange_mode(oauth_config)
        cached = await self._token_exchange_cache.get(gateway_id, user_key, audience, subject_token=subject_token, variant=variant)
        if cached:
            return {"Authorization": f"Bearer {cached}"}

        if await self._token_exchange_cache.is_failed(gateway_id, user_key, audience, subject_token=subject_token, variant=variant):
            logger.debug("token-exchange short-circuited by negative cache for gateway %s", gateway_name, extra={"gateway_id": gateway_id})
            raise GatewayConnectionError(f"Token exchange unavailable for gateway '{gateway_name}'. Contact your administrator.")

        rh = request_headers or {}
        correlation_id = rh.get("x-correlation-id") or rh.get("X-Correlation-ID")
        request_id = rh.get("x-request-id") or rh.get("X-Request-ID")

        async with self._token_exchange_cache.lock(gateway_id, user_key, audience, subject_token=subject_token, variant=variant):
            cached = await self._token_exchange_cache.get(gateway_id, user_key, audience, subject_token=subject_token, variant=variant)
            if cached:
                return {"Authorization": f"Bearer {cached}"}

            scopes = oauth_config.get("scopes") or []
            started = time.monotonic()
            try:
                # Inside the try block: an actor acquisition failure takes the same negative-cache and audit path.
                actor_token, actor_token_type = await resolve_actor_token(
                    self.oauth_manager, oauth_config, gateway_id=gateway_id, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key
                )
                response = await self.oauth_manager.token_exchange(
                    oauth_config=oauth_config,
                    subject_token=subject_token,
                    audience=audience,
                    scope=" ".join(scopes) if scopes else None,
                    requested_token_type=oauth_config.get("requested_token_type", "urn:ietf:params:oauth:token-type:access_token"),
                    subject_token_type=oauth_config.get("subject_token_type", "urn:ietf:params:oauth:token-type:jwt"),
                    ca_certificate=ca_certificate,
                    client_cert=client_cert,
                    client_key=client_key,
                    actor_token=actor_token,
                    actor_token_type=actor_token_type,
                )
            except Exception as e:
                latency_ms = int((time.monotonic() - started) * 1000)
                safe_reason = SecurityValidator.sanitize_log_message(str(e))
                await invalidate_actor_token(gateway_id, oauth_config, e)
                await self._token_exchange_cache.set_failure(gateway_id, user_key, audience, subject_token=subject_token, variant=variant)
                audit_token_exchange(
                    user_email=app_user_email,
                    gateway_id=gateway_id,
                    target_audience=audience,
                    success=False,
                    expires_in=None,
                    upstream=gateway_name,
                    error=safe_reason,
                    latency_ms=latency_ms,
                    correlation_id=correlation_id,
                    request_id=request_id,
                    mode=mode,
                )
                sec_logger.log(
                    level="WARNING",
                    message=f"Token exchange failed for gateway {gateway_name}",
                    event_type="token_exchange_failed",
                    user_email=app_user_email,
                    custom_fields={
                        "gateway_id": gateway_id,
                        "target_audience": audience,
                        "mode": mode,
                        "latency_ms": latency_ms,
                        "error": safe_reason,
                        "correlation_id": correlation_id,
                        "request_id": request_id,
                    },
                    is_security_event=True,
                )
                logger.warning("Token exchange failed for gateway %s: %s", gateway_name, safe_reason, extra={"gateway_id": gateway_id, "correlation_id": correlation_id})
                raise GatewayConnectionError(f"Token exchange failed for gateway '{gateway_name}'. Contact your administrator.") from None

            exchanged = response["access_token"]
            expires_in = _coerce_ttl(response.get("expires_in"))
            latency_ms = int((time.monotonic() - started) * 1000)
            await self._token_exchange_cache.set(gateway_id, user_key, audience, exchanged, expires_in=expires_in, subject_token=subject_token, variant=variant)
            audit_token_exchange(
                user_email=app_user_email,
                gateway_id=gateway_id,
                target_audience=audience,
                success=True,
                expires_in=expires_in,
                upstream=gateway_name,
                error=None,
                latency_ms=latency_ms,
                correlation_id=correlation_id,
                request_id=request_id,
                mode=mode,
            )
            sec_logger.log(
                level="INFO",
                message=f"Token exchange succeeded for gateway {gateway_name}",
                event_type="token_exchange_succeeded",
                user_email=app_user_email,
                custom_fields={
                    "gateway_id": gateway_id,
                    "target_audience": audience,
                    "mode": mode,
                    "expires_in": expires_in,
                    "latency_ms": latency_ms,
                    "correlation_id": correlation_id,
                    "request_id": request_id,
                },
                is_security_event=True,
            )
            return {"Authorization": f"Bearer {exchanged}"}

    async def _resolve_discovery_header(
        self,
        oauth_config: Optional[dict],
        *,
        gateway_id: Optional[str],
        gateway_name: str,
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> Optional[Dict[str, str]]:
        """Return an Authorization header from the token-exchange discovery credential.

        Call only from discovery paths: initialization, health checks, and refresh.
        Invocation paths must use the per-user exchange and never this credential.

        Args:
            oauth_config: Stored gateway oauth_config (``grant_type == "token-exchange"``).
            gateway_id: Gateway identifier for the cache key, or ``None`` before the gateway row exists (no caching).
            gateway_name: Gateway display name, used in error messages and the audit event.
            ca_certificate: Optional custom CA certificate for the token endpoint.
            client_cert: Optional client certificate for mTLS to the token endpoint.
            client_key: Optional client private key for mTLS to the token endpoint.

        Returns:
            ``{"Authorization": "Bearer ..."}``, or ``None`` when the gateway has no discovery credential.

        Raises:
            GatewayConnectionError: If the discovery token request fails.
        """
        discovery_config = build_discovery_oauth_config(oauth_config)
        if discovery_config is None:
            return None
        fingerprint = service_token_fingerprint(discovery_config)

        if gateway_id:
            cached = await self._service_token_cache.get(_DISCOVERY_PURPOSE, gateway_id, fingerprint)
            if cached:
                return {"Authorization": f"Bearer {cached}"}
            async with self._service_token_cache.lock(_DISCOVERY_PURPOSE, gateway_id, fingerprint):
                cached = await self._service_token_cache.get(_DISCOVERY_PURPOSE, gateway_id, fingerprint)
                if cached:
                    return {"Authorization": f"Bearer {cached}"}
                return await self._request_discovery_token(discovery_config, gateway_id, gateway_name, fingerprint, ca_certificate, client_cert, client_key)
        return await self._request_discovery_token(discovery_config, gateway_id, gateway_name, fingerprint, ca_certificate, client_cert, client_key)

    async def _request_discovery_token(
        self,
        discovery_config: dict,
        gateway_id: Optional[str],
        gateway_name: str,
        fingerprint: str,
        ca_certificate: Optional[str],
        client_cert: Optional[str],
        client_key: Optional[str],
    ) -> Dict[str, str]:
        """Request a discovery token, cache it, and emit the ``purpose="discovery"`` audit event.

        Args:
            discovery_config: Effective client-credentials config from ``build_discovery_oauth_config()``.
            gateway_id: Gateway identifier, or ``None`` to skip caching.
            gateway_name: Gateway display name.
            fingerprint: Config fingerprint for the cache key.
            ca_certificate: Optional custom CA certificate for the token endpoint.
            client_cert: Optional client certificate for mTLS to the token endpoint.
            client_key: Optional client private key for mTLS to the token endpoint.

        Returns:
            A dict with a single Authorization header carrying the discovery token.

        Raises:
            GatewayConnectionError: If the token request fails.
        """
        correlation_id = get_correlation_id()
        audit_gateway_id = gateway_id or gateway_name
        started = time.monotonic()
        try:
            response = await self.oauth_manager.get_client_credentials_token_response(discovery_config, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)
            token = response["access_token"]
        except Exception as e:
            safe_reason = SecurityValidator.sanitize_log_message(str(e))
            audit_token_exchange(
                user_email=None,
                gateway_id=audit_gateway_id,
                target_audience=None,
                success=False,
                expires_in=None,
                upstream=gateway_name,
                error=safe_reason,
                latency_ms=int((time.monotonic() - started) * 1000),
                correlation_id=correlation_id,
                purpose=_DISCOVERY_PURPOSE,
            )
            logger.warning(
                "Discovery token request failed for gateway %s: %s",
                SecurityValidator.sanitize_log_message(gateway_name),
                safe_reason,
                extra={"gateway_id": gateway_id, "correlation_id": correlation_id},
            )
            raise GatewayConnectionError(f"Discovery credential token request failed for gateway '{gateway_name}'. Contact your administrator.") from None

        try:
            expires_in = int(response.get("expires_in") or self._TOKEN_EXCHANGE_FALLBACK_TTL)
        except (TypeError, ValueError):
            expires_in = self._TOKEN_EXCHANGE_FALLBACK_TTL
        if gateway_id:
            await self._service_token_cache.set(_DISCOVERY_PURPOSE, gateway_id, fingerprint, token, expires_in=expires_in)
        audit_token_exchange(
            user_email=None,
            gateway_id=audit_gateway_id,
            target_audience=None,
            success=True,
            expires_in=expires_in,
            upstream=gateway_name,
            error=None,
            latency_ms=int((time.monotonic() - started) * 1000),
            correlation_id=correlation_id,
            purpose=_DISCOVERY_PURPOSE,
        )
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def normalize_url(url: str) -> str:
        """
        Normalize a URL by ensuring it's properly formatted.

        Special handling for localhost to prevent duplicates:
        - Converts 127.0.0.1 to localhost for consistency
        - Preserves all other domain names as-is for CDN/load balancer support

        Args:
            url (str): The URL to normalize.

        Returns:
            str: The normalized URL.

        Examples:
            >>> GatewayService.normalize_url('http://localhost:8080/path')
            'http://localhost:8080/path'
            >>> GatewayService.normalize_url('http://127.0.0.1:8080/path')
            'http://localhost:8080/path'
            >>> GatewayService.normalize_url('https://example.com/api')
            'https://example.com/api'
        """
        parsed = urlparse(url)
        hostname = parsed.hostname

        # Special case: normalize 127.0.0.1 to localhost to prevent duplicates
        # but preserve all other domains as-is for CDN/load balancer support
        if hostname == "127.0.0.1":
            netloc = "localhost"
            if parsed.port:
                netloc += f":{parsed.port}"
            normalized = parsed._replace(netloc=netloc)
            return str(urlunparse(normalized))

        # For all other URLs, preserve the domain name
        return url

    @staticmethod
    async def _encrypt_client_key(client_key: Optional[str]) -> Optional[str]:
        """Encrypt a client private key for storage.

        Args:
            client_key: Plaintext client private key or None.

        Returns:
            Encrypted client key or None if input is None/empty.
        """
        if not client_key:
            return None
        encryption = get_encryption_service(settings.auth_encryption_secret)
        if encryption.is_encrypted(client_key):
            return client_key
        return await encryption.encrypt_secret_async(client_key)

    @staticmethod
    def _plain_secret_value(value: Any) -> Optional[str]:
        """Return a string secret value from SecretStr-like input."""
        if value is None:
            return None
        if hasattr(value, "get_secret_value"):
            return value.get_secret_value()
        return str(value)

    async def _prepare_gateway_connection_material(
        self,
        url: str,
        *,
        auth_type: Optional[str] = None,
        auth_query_params: Optional[Dict[str, str]] = None,
        auth_query_param_key: Optional[str] = None,
        auth_query_param_value: Any = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        decrypt_client_key: bool = False,
        log_context: str = "gateway connection",
    ) -> GatewayConnectionMaterial:
        """Prepare init-only URL auth and mTLS material without DB writes.

        Caller owns persistence. Decrypted query/client-key values are only for
        outbound MCP initialization; encrypted query values can be saved later.
        """
        auth_query_params_encrypted: Optional[Dict[str, str]] = None
        auth_query_params_decrypted: Optional[Dict[str, str]] = None
        init_url = url

        if auth_type == "query_param":
            param_key = auth_query_param_key or (next(iter(auth_query_params.keys()), None) if auth_query_params else None)
            raw_value = self._plain_secret_value(auth_query_param_value)
            is_masked_placeholder = raw_value == settings.masked_auth_value

            if param_key:
                if raw_value and not is_masked_placeholder:
                    encrypted_value = encode_auth({param_key: raw_value})
                    auth_query_params_encrypted = {param_key: encrypted_value}
                    auth_query_params_decrypted = {param_key: raw_value}
                elif auth_query_params:
                    existing_encrypted = auth_query_params.get(param_key, "")
                    if existing_encrypted:
                        decrypted = decode_auth(existing_encrypted)
                        auth_query_params_decrypted = {param_key: decrypted.get(param_key, "")}

            if auth_query_params_decrypted:
                init_url = apply_query_param_auth(url, auth_query_params_decrypted)

        prepared_client_key = client_key
        if decrypt_client_key and prepared_client_key:
            try:
                encryption = get_encryption_service(settings.auth_encryption_secret)
                prepared_client_key = encryption.decrypt_secret_or_plaintext(prepared_client_key)
            except Exception:
                logger.debug("client_key decryption skipped during %s", log_context)

        return GatewayConnectionMaterial(
            url=init_url,
            auth_query_params_encrypted=auth_query_params_encrypted,
            auth_query_params_decrypted=auth_query_params_decrypted,
            client_cert=client_cert,
            client_key=prepared_client_key,
        )

    async def _initialize_gateway_with_timeout(
        self,
        *,
        url: str,
        authentication: Optional[Dict[str, str]],
        transport: str,
        auth_type: Optional[str],
        oauth_config: Optional[Dict[str, Any]],
        ca_certificate: Optional[bytes],
        auth_query_params: Optional[Dict[str, str]] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        initialize_timeout: Optional[float] = None,
        gateway_id: Optional[str] = None,
        sigv4_config: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], List[ToolCreate], List[ResourceCreate], List[PromptCreate], List[str], Optional[str]]:
        """Initialize a gateway and optionally bound remote MCP work.

        Caller owns DB transaction scope. Timeout cancellation raises sanitized
        ``GatewayConnectionError`` with credentials removed from log-facing text.
        """
        initialize_task = self._initialize_gateway(
            url,
            authentication,
            transport,
            auth_type,
            oauth_config,
            ca_certificate,
            auth_query_params=auth_query_params,
            client_cert=client_cert,
            client_key=client_key,
            gateway_id=gateway_id,
            sigv4_config=sigv4_config,
        )
        if initialize_timeout is None:
            return await initialize_task

        try:
            return await asyncio.wait_for(initialize_task, timeout=initialize_timeout)
        except asyncio.TimeoutError as exc:
            sanitized = sanitize_url_for_logging(url, auth_query_params)
            raise GatewayConnectionError(f"Gateway initialization timed out after {initialize_timeout}s for {sanitized}") from exc

    def create_ssl_context(self, ca_certificate: str) -> ssl.SSLContext:
        """Create an SSL context with the provided CA certificate.

        Uses caching to avoid repeated SSL context creation for the same certificate.

        Args:
            ca_certificate: CA certificate in PEM format

        Returns:
            ssl.SSLContext: Configured SSL context
        """
        return get_cached_ssl_context(ca_certificate)

    async def initialize(self) -> None:
        """Initialize the service and start health check if this instance is the leader.

        Raises:
            ConnectionError: When redis ping fails
        """
        logger.info("Initializing gateway service")

        # Initialize event service with shared Redis client
        await self._event_service.initialize()

        # NOTE: We intentionally do NOT create a long-lived DB session here.
        # Health checks use fresh_db_session() only when DB access is actually needed,
        # avoiding holding connections during HTTP calls to MCP servers.

        user_email = settings.platform_admin_email

        # Get shared Redis client from factory
        if self.redis_url and REDIS_AVAILABLE:
            self._redis_client = await get_redis_client()

        if self._redis_client:
            # Check if Redis is available (ping already done by factory, but verify)
            try:
                await self._redis_client.ping()
            except Exception as e:
                raise ConnectionError(f"Redis ping failed: {unexpected_error_detail(e)}") from e

            is_leader = await self._redis_client.set(self._leader_key, self._instance_id, ex=self._leader_ttl, nx=True)
            if is_leader:
                logger.info("Acquired Redis leadership. Starting health check and heartbeat tasks.")
                self._health_check_task = asyncio.create_task(self._run_health_checks(user_email))
                self._leader_heartbeat_task = asyncio.create_task(self._run_leader_heartbeat())
            else:
                # Did not acquire leadership - start follower election loop
                logger.info("Did not acquire leadership. Starting follower election loop.")
                self._follower_election_task = asyncio.create_task(self._run_follower_election(user_email))
        else:
            # No Redis available - always create the health check task in filelock mode
            self._health_check_task = asyncio.create_task(self._run_health_checks(user_email))

        if settings.gateway_async_lifecycle_enabled:
            self._lifecycle_task = asyncio.create_task(self._run_gateway_lifecycle_loop())

        # Initialize hot/cold classification service (if enabled)
        if settings.hot_cold_classification_enabled:
            # First-Party
            from mcpgateway.services.server_classification_service import ServerClassificationService

            self._classification_service = ServerClassificationService(redis_client=self._redis_client)
            await self._classification_service.start()
            logger.info("Hot/cold classification service initialized")

    async def shutdown(self) -> None:
        """Shutdown the service.

        Examples:
            >>> service = GatewayService()
            >>> # Mock internal components
            >>> from unittest.mock import AsyncMock
            >>> service._event_service = AsyncMock()
            >>> service._active_gateways = {'test_gw'}
            >>> import asyncio
            >>> asyncio.run(service.shutdown())
            >>> # Verify event service shutdown was called
            >>> service._event_service.shutdown.assert_awaited_once()
            >>> len(service._active_gateways)
            0
        """
        # Cancel follower election FIRST to prevent it from spawning new
        # health-check / heartbeat tasks while we are tearing down.
        if getattr(self, "_follower_election_task", None):
            await self._cancel_gateway_task(self._follower_election_task, "gateway follower election")

        # Now safe to cancel health-check and heartbeat (handles may have been
        # overwritten by follower election just before cancellation — that is fine,
        # we always cancel whichever task the attribute currently points to).
        if self._health_check_task:
            await self._cancel_gateway_task(self._health_check_task, "gateway health maintenance")

        if self._lifecycle_task:
            await self._cancel_gateway_task(self._lifecycle_task, "gateway async lifecycle")

        # Stop classification service
        if self._classification_service:
            await self._classification_service.stop()
            logger.info("Classification service stopped")

        # Cancel leader heartbeat task if running
        if getattr(self, "_leader_heartbeat_task", None):
            await self._cancel_gateway_task(self._leader_heartbeat_task, "gateway leader heartbeat")

        # Release Redis leadership atomically if we hold it
        if self._redis_client:
            try:
                # Lua script for atomic check-and-delete (only delete if we own the key)
                release_script = """
                if redis.call("get", KEYS[1]) == ARGV[1] then
                    return redis.call("del", KEYS[1])
                else
                    return 0
                end
                """
                result = await self._redis_client.eval(release_script, 1, self._leader_key, self._instance_id)
                if result:
                    logger.info("Released Redis leadership on shutdown")
            except Exception as e:
                logger.warning("Failed to release Redis leader key on shutdown: %s", e)

        await self._http_client.aclose()
        await self._event_service.shutdown()
        self._active_gateways.clear()
        logger.info("Gateway service shutdown complete")

    async def _cancel_gateway_task(self, task: asyncio.Task, task_name: str) -> None:
        """Cancel one gateway background task with bounded shutdown wait."""
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=settings.gateway_async_lifecycle_shutdown_timeout)
        except asyncio.CancelledError:
            pass
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for %s shutdown", task_name)

    def _check_gateway_uniqueness(
        self,
        db: Session,
        url: str,
        auth_value: Optional[Dict[str, str]],
        oauth_config: Optional[Dict[str, Any]],
        team_id: Optional[str],
        owner_email: str,
        visibility: str,
        gateway_id: Optional[str] = None,
        sigv4_config: Optional[Dict[str, Any]] = None,
    ) -> Optional[DbGateway]:
        """
        Check if a gateway with the same URL and credentials already exists.

        Args:
            db: Database session
            url: Gateway URL (normalized)
            auth_value: Decoded auth_value dict (not encrypted)
            oauth_config: OAuth configuration dict
            team_id: Team ID for team-scoped gateways
            owner_email: Email of the gateway owner
            visibility: Gateway visibility (public/team/private)
            gateway_id: Optional gateway ID to exclude from check (for updates)
            sigv4_config: SigV4 configuration. Two SigV4 gateways match when access key, region and service match.

        Returns:
            DbGateway if duplicate found, None otherwise
        """
        # Build base query based on visibility
        if visibility == "public":
            query = db.query(DbGateway).filter(DbGateway.url == url, DbGateway.visibility == "public")
        elif visibility == "team" and team_id:
            query = db.query(DbGateway).filter(DbGateway.url == url, DbGateway.visibility == "team", DbGateway.team_id == team_id)
        elif visibility == "private":
            # Check for duplicates within the same user's private gateways
            query = db.query(DbGateway).filter(DbGateway.url == url, DbGateway.visibility == "private", DbGateway.owner_email == owner_email)  # Scoped to same user
        else:
            return None

        # Exclude current gateway if updating
        if gateway_id:
            query = query.filter(DbGateway.id != gateway_id)

        return self.find_duplicate_gateway(query.all(), auth_value, oauth_config, sigv4_config)

    @staticmethod
    def find_duplicate_gateway(
        existing_gateways: Iterable[DbGateway],
        auth_value: Optional[Dict[str, str]],
        oauth_config: Optional[Dict[str, Any]],
        sigv4_config: Optional[Dict[str, Any]],
    ) -> Optional[DbGateway]:
        # Check each existing gateway
        """Find a gateway in the candidate set with equivalent authentication."""
        for existing in existing_gateways:
            # SigV4 gateways differ from every other auth type and match only on the same signing identity
            if sigv4_config or existing.auth_type == "sigv4":
                existing_sigv4 = existing.sigv4_config if existing.auth_type == "sigv4" and isinstance(existing.sigv4_config, dict) else None
                if sigv4_config and existing_sigv4:
                    identity_keys = ("access_key_id", "region", "service")
                    if all(existing_sigv4.get(k) == sigv4_config.get(k) for k in identity_keys):
                        return existing
                continue

            # Case 1: Both have OAuth config
            if oauth_config and existing.oauth_config:
                # Compare OAuth configs (exclude dynamic fields like tokens)
                existing_oauth = existing.oauth_config or {}
                new_oauth = oauth_config or {}

                # Compare key OAuth fields
                oauth_keys = ["grant_type", "client_id", "authorization_url", "token_url", "scope", "target_audience", "subject_token_source"]
                if all(existing_oauth.get(k) == new_oauth.get(k) for k in oauth_keys):
                    return existing  # Duplicate OAuth config found

            # Case 2: Both have auth_value (need to decrypt and compare)
            elif auth_value and existing.auth_value:
                try:
                    # Decrypt existing auth_value
                    if isinstance(existing.auth_value, str):
                        existing_decoded = decode_auth(existing.auth_value)

                    elif isinstance(existing.auth_value, dict):
                        existing_decoded = existing.auth_value

                    else:
                        continue

                    # Compare decoded auth values
                    if auth_value == existing_decoded:
                        return existing  # Duplicate credentials found
                except Exception as e:
                    logger.warning("Failed to decode auth_value for comparison: %s", e)
                    continue

            # Case 3: Both have no auth (URL only, not allowed)
            elif not auth_value and not oauth_config and not existing.auth_value and not existing.oauth_config:
                return existing  # Duplicate URL without credentials

        return None  # No duplicate found

    async def _prepare_gateway_registration(
        self,
        db: Session,
        gateway: GatewayCreate,
        *,
        team_id: Optional[str],
        owner_email: Optional[str],
        visibility: str,
    ) -> GatewayRegistrationPreparation:
        """Prepare normalized gateway registration inputs before init or persistence."""
        slug_name = slugify(gateway.name)
        if visibility.lower() == "public":
            existing_gateway = get_for_update(
                db,
                DbGateway,
                where=and_(DbGateway.slug == slug_name, DbGateway.visibility == "public"),
            )
            if existing_gateway:
                raise GatewayNameConflictError(existing_gateway.slug, enabled=existing_gateway.enabled, gateway_id=existing_gateway.id, visibility=existing_gateway.visibility)
        elif visibility.lower() == "team" and team_id:
            existing_gateway = get_for_update(
                db,
                DbGateway,
                where=and_(DbGateway.slug == slug_name, DbGateway.visibility == "team", DbGateway.team_id == team_id),
            )
            if existing_gateway:
                raise GatewayNameConflictError(existing_gateway.slug, enabled=existing_gateway.enabled, gateway_id=existing_gateway.id, visibility=existing_gateway.visibility)

        normalized_url = self.normalize_url(str(gateway.url))

        decoded_auth_value = None
        if gateway.auth_value:
            if isinstance(gateway.auth_value, str):
                try:
                    decoded_auth_value = decode_auth(gateway.auth_value)
                except Exception as e:
                    logger.warning("Failed to decode provided auth_value: %s", e)
                    decoded_auth_value = None
            elif isinstance(gateway.auth_value, dict):
                decoded_auth_value = gateway.auth_value

        if not gateway.one_time_auth:
            duplicate_gateway = self._check_gateway_uniqueness(
                db=db,
                url=normalized_url,
                auth_value=decoded_auth_value,
                oauth_config=gateway.oauth_config,
                team_id=team_id,
                owner_email=owner_email or "",
                visibility=visibility,
                sigv4_config=gateway.sigv4_config if getattr(gateway, "auth_type", None) == "sigv4" else None,
            )
            if duplicate_gateway:
                raise GatewayDuplicateConflictError(duplicate_gateway=duplicate_gateway)

        auth_type = getattr(gateway, "auth_type", None)
        auth_value = getattr(gateway, "auth_value", {})
        authentication_headers: Optional[Dict[str, str]] = None
        auth_query_params_encrypted: Optional[Dict[str, str]] = None
        auth_query_params_decrypted: Optional[Dict[str, str]] = None
        init_url = normalized_url
        connection_material: Optional[GatewayConnectionMaterial] = None

        if auth_type == "query_param":
            connection_material = await self._prepare_gateway_connection_material(
                normalized_url,
                auth_type=auth_type,
                auth_query_param_key=getattr(gateway, "auth_query_param_key", None),
                auth_query_param_value=getattr(gateway, "auth_query_param_value", None),
                client_cert=getattr(gateway, "client_cert", None),
                client_key=getattr(gateway, "client_key", None),
            )
            auth_query_params_encrypted = connection_material.auth_query_params_encrypted
            auth_query_params_decrypted = connection_material.auth_query_params_decrypted
            init_url = connection_material.url
            auth_value = None
        elif hasattr(gateway, "auth_headers") and gateway.auth_headers:
            header_dict = {h["key"]: h["value"] for h in gateway.auth_headers if h.get("key")}
            auth_value = header_dict
            authentication_headers = {str(k): str(v) for k, v in header_dict.items()}
        elif isinstance(auth_value, str) and auth_value:
            decoded = decode_auth(auth_value)
            authentication_headers = {str(k): str(v) for k, v in decoded.items()}

        oauth_config = await self.prepare_oauth_config_for_storage(db, getattr(gateway, "oauth_config", None), owner_email)
        sigv4_config = protect_sigv4_config_sync(getattr(gateway, "sigv4_config", None)) if auth_type == "sigv4" else None
        ca_certificate = getattr(gateway, "ca_certificate", None)
        init_client_cert = getattr(gateway, "client_cert", None)
        init_client_key = getattr(gateway, "client_key", None)
        if connection_material is not None:
            init_client_cert = connection_material.client_cert
            init_client_key = connection_material.client_key

        gateway_mode = getattr(gateway, "gateway_mode", "cache")
        if gateway_mode == "direct_proxy" and not settings.mcpgateway_direct_proxy_enabled:
            raise GatewayError("direct_proxy gateway mode is disabled. Set MCPGATEWAY_DIRECT_PROXY_ENABLED=true to enable.")

        return GatewayRegistrationPreparation(
            slug_name=slug_name,
            normalized_url=normalized_url,
            auth_type=auth_type,
            auth_value=auth_value,
            authentication_headers=authentication_headers,
            auth_query_params_encrypted=auth_query_params_encrypted,
            auth_query_params_decrypted=auth_query_params_decrypted,
            init_url=init_url,
            oauth_config=oauth_config,
            sigv4_config=sigv4_config,
            ca_certificate=ca_certificate,
            init_client_cert=init_client_cert,
            init_client_key=init_client_key,
            gateway_mode=gateway_mode,
        )

    def _get_existing_gateway_for_slug_conflict(self, db: Session, *, slug_name: str, visibility: str, team_id: Optional[str]) -> Optional[DbGateway]:
        """Return row-locked gateway that conflicts on slug within the same visibility scope."""
        if visibility.lower() == "public":
            return get_for_update(
                db,
                DbGateway,
                where=and_(DbGateway.slug == slug_name, DbGateway.visibility == "public"),
            )
        if visibility.lower() == "team" and team_id:
            return get_for_update(
                db,
                DbGateway,
                where=and_(DbGateway.slug == slug_name, DbGateway.visibility == "team", DbGateway.team_id == team_id),
            )
        return None

    async def _register_gateway_pending(
        self,
        db: Session,
        gateway: GatewayCreate,
        *,
        preparation: GatewayRegistrationPreparation,
        created_by: Optional[str],
        created_from_ip: Optional[str],
        created_via: Optional[str],
        created_user_agent: Optional[str],
        team_id: Optional[str],
        owner_email: Optional[str],
        visibility: str,
        import_requires_credentials: bool = False,
    ) -> GatewayRead:
        """Persist a gateway row in pending async-registration state."""
        db_gateway = DbGateway(
            name=gateway.name,
            slug=preparation.slug_name,
            url=preparation.normalized_url,
            description=gateway.description,
            tags=gateway.tags or [],
            transport=gateway.transport,
            capabilities={},
            last_seen=None,
            auth_type=preparation.auth_type,
            auth_value=preparation.auth_value,
            auth_query_params=preparation.auth_query_params_encrypted,
            oauth_config=preparation.oauth_config,
            sigv4_config=preparation.sigv4_config,
            passthrough_headers=gateway.passthrough_headers,
            tool_validation_policy=getattr(gateway, "tool_validation_policy", None),
            tools=[],
            resources=[],
            prompts=[],
            created_by=created_by,
            created_from_ip=created_from_ip,
            created_via=created_via or "api",
            created_user_agent=created_user_agent,
            version=1,
            team_id=team_id,
            owner_email=owner_email,
            visibility=visibility,
            ca_certificate=gateway.ca_certificate,
            ca_certificate_sig=gateway.ca_certificate_sig,
            signing_algorithm=gateway.signing_algorithm,
            client_cert=getattr(gateway, "client_cert", None),
            client_key=await self._encrypt_client_key(getattr(gateway, "client_key", None)),
            gateway_mode=preparation.gateway_mode,
            refresh_interval_seconds=getattr(gateway, "refresh_interval_seconds", None),
            status="pending",
            status_message=_IMPORT_CREDENTIALS_REQUIRED if import_requires_credentials else "Gateway registration accepted and pending initialization",
            registration_attempts=0,
            next_retry_at=None,
            last_error=None,
            enabled=True,
            reachable=False,
        )

        db.add(db_gateway)
        db.commit()
        db.refresh(db_gateway)

        cache = _get_registry_cache()
        await after_import_commit(cache.invalidate_gateways)
        tool_lookup_cache = _get_tool_lookup_cache()
        await after_import_commit(tool_lookup_cache.invalidate_gateway, str(db_gateway.id))

        # First-Party
        from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

        await after_import_commit(admin_stats_cache.invalidate_tags)

        logger.info(f"Accepted gateway registration for async initialization: {SecurityValidator.sanitize_log_message(gateway.name)}")
        return self.convert_gateway_to_read(db_gateway)

    async def register_gateway(
        self,
        db: Session,
        gateway: GatewayCreate,
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
        team_id: Optional[str] = None,
        owner_email: Optional[str] = None,
        visibility: Optional[str] = None,
        initialize_timeout: Optional[float] = None,
        user_id: Optional[str] = None,
        import_requires_credentials: bool = False,
        token_teams: Optional[Sequence[str]] = (),
    ) -> GatewayRead:
        """Register a new gateway.

        Args:
            db: Database session
            gateway: Gateway creation schema
            created_by: Username who created this gateway
            created_from_ip: IP address of creator
            created_via: Creation method (ui, api, federation)
            created_user_agent: User agent of creation request
            team_id (Optional[str]): Team ID to assign the gateway to.
            owner_email (Optional[str]): Email of the user who owns this gateway.
            visibility (Optional[str]): Gateway visibility level (private, team, public).
            initialize_timeout (Optional[float]): Timeout in seconds for gateway initialization.
            user_id (Optional[str]): Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.
            import_requires_credentials: Save pending until destination credentials are supplied.
            token_teams: Normalized token scope. Omitted scope means public-only. Explicit None permits platform authorization.
                This scope remains authoritative for imports.

        Returns:
            Created gateway information

        Raises:
            GatewayNameConflictError: If gateway name already exists
            GatewayConnectionError: If there was an error connecting to the gateway
            ValueError: If required values are missing
            PermissionError: If the actor cannot configure host-resident client credentials.
            RuntimeError: If there is an error during processing that is not covered by other exceptions
            IntegrityError: If there is a database integrity error
            BaseException: If an unexpected error occurs

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import MagicMock
            >>> service = GatewayService()
            >>> db = MagicMock()
            >>> gateway = MagicMock()
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> db.add = MagicMock()
            >>> db.commit = MagicMock()
            >>> db.refresh = MagicMock()
            >>> service._notify_gateway_added = MagicMock()
            >>> import asyncio
            >>> try:
            ...     asyncio.run(service.register_gateway(db, gateway))
            ... except Exception:
            ...     pass
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> asyncio.run(service._http_client.aclose())
        """
        visibility = "public" if visibility not in ("private", "team", "public") else visibility
        try:
            await self._enforce_mtls_path_admin_only(db, getattr(gateway, "client_cert", None), getattr(gateway, "client_key", None), owner_email or created_by, token_teams)
            if policy_text(getattr(gateway, "tool_validation_policy", None)):
                await check_policy_permission(db, owner_email or created_by, resource_type="gateways", team_id=team_id)
            if getattr(settings, "gateway_async_lifecycle_enabled", False) is True:
                existing_gateway = self._get_existing_gateway_for_slug_conflict(
                    db,
                    slug_name=slugify(gateway.name),
                    visibility=visibility,
                    team_id=team_id,
                )
                if existing_gateway:
                    if created_via != "import" and getattr(existing_gateway, "status", None) == "pending":
                        return self.convert_gateway_to_read(existing_gateway)
                    raise GatewayNameConflictError(
                        existing_gateway.slug,
                        enabled=existing_gateway.enabled,
                        gateway_id=existing_gateway.id,
                        visibility=existing_gateway.visibility,
                    )

            preparation = await self._prepare_gateway_registration(
                db,
                gateway,
                team_id=team_id,
                owner_email=owner_email,
                visibility=visibility,
            )

            # Import needs the upstream result to report discovered references and a missing credential.
            if import_requires_credentials or (created_via != "import" and getattr(settings, "gateway_async_lifecycle_enabled", False) is True):
                return await self._register_gateway_pending(
                    db,
                    gateway,
                    preparation=preparation,
                    created_by=created_by,
                    created_from_ip=created_from_ip,
                    created_via=created_via,
                    created_user_agent=created_user_agent,
                    team_id=team_id,
                    owner_email=owner_email,
                    visibility=visibility,
                    import_requires_credentials=import_requires_credentials,
                )

            try:
                capabilities, tools, resources, prompts, validation_errors, instructions = await self._initialize_gateway_with_timeout(
                    url=preparation.init_url,
                    authentication=preparation.authentication_headers,
                    transport=gateway.transport,
                    auth_type=preparation.auth_type,
                    oauth_config=preparation.oauth_config,
                    ca_certificate=preparation.ca_certificate,
                    auth_query_params=preparation.auth_query_params_decrypted,
                    client_cert=preparation.init_client_cert,
                    client_key=preparation.init_client_key,
                    initialize_timeout=initialize_timeout,
                    sigv4_config=preparation.sigv4_config,
                )
            except Exception as exc:
                if created_via != "import" or preparation.auth_type or not _is_upstream_unauthorized(exc):
                    raise
                import_requires_credentials = True
                return await self._register_gateway_pending(
                    db,
                    gateway,
                    preparation=preparation,
                    created_by=created_by,
                    created_from_ip=created_from_ip,
                    created_via=created_via,
                    created_user_agent=created_user_agent,
                    team_id=team_id,
                    owner_email=owner_email,
                    visibility=visibility,
                    import_requires_credentials=import_requires_credentials,
                )

            tools = [tool for tool in tools if tool is not None]
            self._validate_tool_name_collisions(
                db,
                gateway_name=gateway.name,
                gateway_id=None,
                gateway_team_id=team_id,
                gateway_owner_email=owner_email,
                gateway_visibility=visibility,
                tools=tools,
            )

            if gateway.one_time_auth:
                # For one-time auth, clear auth_type and auth_value after initialization
                auth_type = "one_time_auth"
                auth_value = None
                oauth_config = None
                sigv4_config = None
            else:
                auth_type = preparation.auth_type
                auth_value = preparation.auth_value
                oauth_config = preparation.oauth_config
                sigv4_config = preparation.sigv4_config

            # DbTool.auth_value is Mapped[Optional[str]] (Text), so encode the dict before
            # storing it there. DbGateway.auth_value is Mapped[Optional[Dict]] (JSON) and
            # receives the plain dict directly (see assignment above).
            tool_auth_value = encode_auth(auth_value) if isinstance(auth_value, dict) else auth_value

            refusals = self._validation_refusals(tools, getattr(gateway, "tool_validation_policy", None), {}, context=f"register_gateway {gateway.name}")

            db_tools = []
            for tool in tools:
                try:
                    db_tools.append(
                        DbTool(
                            original_name=tool.name,
                            custom_name=tool.name,
                            custom_name_slug=slugify(tool.name),
                            display_name=generate_display_name(tool.name),
                            title=_resolve_tool_title(tool),
                            url=preparation.normalized_url,
                            original_description=tool.description,
                            description=tool.description,
                            integration_type="MCP",  # Gateway-discovered tools are MCP type
                            request_type=tool.request_type,
                            headers=tool.headers,
                            input_schema=tool.input_schema,
                            output_schema=tool.output_schema,
                            annotations=tool.annotations,
                            extension_metadata=_validated_tool_extension_metadata(getattr(tool, "extension_metadata", None)),
                            jsonpath_filter=tool.jsonpath_filter,
                            auth_type=auth_type,
                            auth_value=tool_auth_value,
                            # Federation metadata
                            created_by=created_by or "system",
                            created_from_ip=created_from_ip,
                            created_via="federation",  # These are federated tools
                            created_user_agent=created_user_agent,
                            federation_source=gateway.name,
                            version=1,
                            # Inherit team assignment from gateway
                            team_id=team_id,
                            owner_email=owner_email,
                            visibility=visibility,
                            enabled=tool.name not in refusals,
                            validation_refusal=refusals.get(tool.name),
                        )
                    )
                    # Warn after the tool is already in db_tools, not before: this call is
                    # diagnostic-only and must never be able to remove a tool from federation.
                    # It shares this try/except with the DbTool construction above, so if it
                    # ran first, a future change that made it raise would silently drop the
                    # tool here instead of merely failing to log.
                    warn_unprovable_patterns(tool.input_schema, source=f"gateway:{preparation.normalized_url}/tool:{tool.name}")
                    warn_unprovable_patterns(tool.output_schema, source=f"gateway:{preparation.normalized_url}/tool:{tool.name}")
                except Exception as e:
                    logger.warning("Failed to process tool %s during gateway registration: %s", getattr(tool, "name", "unknown"), e)
                    continue

            # Create resource DB models with upsert logic for ORPHANED resources only
            # Query for existing ORPHANED resources (gateway_id IS NULL or points to non-existent gateway)
            # with same (team_id, owner_email, uri) to handle resources left behind from incomplete
            # gateway deletions (e.g., issue #2341 crash scenarios).
            # We only update orphaned resources - resources belonging to active gateways are not touched.
            resource_uris = [r.uri for r in resources]
            effective_owner = owner_email or created_by

            # Build lookup map: (team_id, owner_email, uri) -> orphaned DbResource
            # We query all resources matching our URIs, then filter to orphaned ones in Python
            # to handle per-resource team/owner overrides correctly
            orphaned_resources_map: Dict[tuple, DbResource] = {}
            if resource_uris:
                try:
                    # Get valid gateway IDs to identify orphaned resources
                    valid_gateway_ids = set(gw_id for (gw_id,) in db.execute(select(DbGateway.id)).all())
                    candidate_resources = db.execute(select(DbResource).where(DbResource.uri.in_(resource_uris))).scalars().all()
                    for res in candidate_resources:
                        # Only consider orphaned resources (no gateway or gateway doesn't exist)
                        is_orphaned = res.gateway_id is None or res.gateway_id not in valid_gateway_ids
                        if is_orphaned:
                            key = (res.team_id, res.owner_email, res.uri)
                            orphaned_resources_map[key] = res
                    if orphaned_resources_map:
                        logger.info("Found %s orphaned resources to reassign for gateway %s", len(orphaned_resources_map), SecurityValidator.sanitize_log_message(gateway.name))
                except Exception as e:
                    # If orphan detection fails (e.g., in mocked tests), skip upsert and create new resources
                    # This is conservative - we won't accidentally reassign resources from active gateways
                    logger.debug("Orphan resource detection skipped: %s", e)

            db_resources = []
            for r in resources:
                try:
                    mime_type = getattr(r, "mime_type", None) or mimetypes.guess_type(r.uri)[0] or ("text/plain" if isinstance(r.content, str) else "application/octet-stream")
                    r_team_id = getattr(r, "team_id", None) or team_id
                    r_owner_email = getattr(r, "owner_email", None) or effective_owner
                    r_visibility = getattr(r, "visibility", None) or visibility
                    r_extension_metadata = _validated_resource_extension_metadata(r.uri, mime_type, getattr(r, "extension_metadata", None))

                    # Check if there's an orphaned resource with matching unique key
                    lookup_key = (r_team_id, r_owner_email, r.uri)
                    if lookup_key in orphaned_resources_map:
                        # Update orphaned resource - reassign to new gateway
                        existing = orphaned_resources_map[lookup_key]
                        has_override = resource_has_name_override(existing)
                        if existing.original_name != r.name:
                            existing.original_name = r.name
                            if not has_override:
                                existing.custom_name_slug = slugify(r.name)
                        existing.description = r.description
                        existing.mime_type = mime_type
                        existing.uri_template = r.uri_template or None
                        existing.extension_metadata = r_extension_metadata
                        # MCP resources/list carries metadata only; ResourceCreate.content
                        # is a schema placeholder here and real content is fetched on read.
                        existing.text_content = None
                        existing.binary_content = None
                        existing.size = None
                        existing.title = getattr(r, "title", None)
                        existing.tags = getattr(r, "tags", []) or []
                        existing.federation_source = gateway.name
                        existing.modified_by = created_by
                        existing.modified_from_ip = created_from_ip
                        existing.modified_via = "federation"
                        existing.modified_user_agent = created_user_agent
                        existing.updated_at = datetime.now(timezone.utc)
                        existing.visibility = r_visibility
                        # Note: gateway_id will be set when gateway is created (relationship)
                        db_resources.append(existing)
                    else:
                        # Create new resource
                        db_resources.append(
                            DbResource(
                                uri=r.uri,
                                name=r.name,
                                title=getattr(r, "title", None),
                                description=r.description,
                                mime_type=mime_type,
                                uri_template=r.uri_template or None,
                                extension_metadata=r_extension_metadata,
                                # MCP resources/list carries metadata only; ResourceCreate.content
                                # is a schema placeholder here and real content is fetched on read.
                                text_content=None,
                                binary_content=None,
                                size=None,
                                tags=getattr(r, "tags", []) or [],
                                created_by=created_by or "system",
                                created_from_ip=created_from_ip,
                                created_via="federation",
                                created_user_agent=created_user_agent,
                                import_batch_id=None,
                                federation_source=gateway.name,
                                version=1,
                                team_id=r_team_id,
                                owner_email=r_owner_email,
                                visibility=r_visibility,
                            )
                        )
                except Exception as e:
                    logger.warning("Failed to process resource %s during gateway registration: %s", getattr(r, "uri", "unknown"), e)
                    continue

            # Create prompt DB models with upsert logic for ORPHANED prompts only
            # Query for existing ORPHANED prompts (gateway_id IS NULL or points to non-existent gateway)
            # with same (team_id, owner_email, name) to handle prompts left behind from incomplete
            # gateway deletions. We only update orphaned prompts - prompts belonging to active gateways are not touched.
            prompt_names = [p.name for p in prompts]

            # Build lookup map: (team_id, owner_email, name) -> orphaned DbPrompt
            orphaned_prompts_map: Dict[tuple, DbPrompt] = {}
            if prompt_names:
                try:
                    # Get valid gateway IDs to identify orphaned prompts
                    valid_gateway_ids_for_prompts = set(gw_id for (gw_id,) in db.execute(select(DbGateway.id)).all())
                    candidate_prompts = db.execute(select(DbPrompt).where(DbPrompt.name.in_(prompt_names))).scalars().all()
                    for pmt in candidate_prompts:
                        # Only consider orphaned prompts (no gateway or gateway doesn't exist)
                        is_orphaned = pmt.gateway_id is None or pmt.gateway_id not in valid_gateway_ids_for_prompts
                        if is_orphaned:
                            key = (pmt.team_id, pmt.owner_email, pmt.name)
                            orphaned_prompts_map[key] = pmt
                    if orphaned_prompts_map:
                        logger.info("Found %s orphaned prompts to reassign for gateway %s", len(orphaned_prompts_map), SecurityValidator.sanitize_log_message(gateway.name))
                except Exception as e:
                    # If orphan detection fails (e.g., in mocked tests), skip upsert and create new prompts
                    logger.debug("Orphan prompt detection skipped: %s", e)

            db_prompts = []
            for prompt in prompts:
                # Prompts inherit team/owner from gateway (no per-prompt overrides)
                p_team_id = team_id
                p_owner_email = owner_email or effective_owner

                # Check if there's an orphaned prompt with matching unique key
                lookup_key = (p_team_id, p_owner_email, prompt.name)
                if lookup_key in orphaned_prompts_map:
                    # Update orphaned prompt - reassign to new gateway
                    existing = orphaned_prompts_map[lookup_key]
                    existing.original_name = prompt.name
                    existing.custom_name = prompt.name
                    existing.display_name = prompt.name
                    existing.title = getattr(prompt, "title", None)
                    existing.description = prompt.description
                    existing.template = prompt.template if hasattr(prompt, "template") else ""
                    existing.argument_schema = self._build_prompt_argument_schema(prompt)
                    existing.federation_source = gateway.name
                    existing.modified_by = created_by
                    existing.modified_from_ip = created_from_ip
                    existing.modified_via = "federation"
                    existing.modified_user_agent = created_user_agent
                    existing.updated_at = datetime.now(timezone.utc)
                    existing.visibility = visibility
                    # Note: gateway_id will be set when gateway is created (relationship)
                    db_prompts.append(existing)
                else:
                    # Create new prompt
                    db_prompts.append(
                        DbPrompt(
                            name=prompt.name,
                            original_name=prompt.name,
                            custom_name=prompt.name,
                            display_name=prompt.name,
                            title=getattr(prompt, "title", None),
                            description=prompt.description,
                            template=prompt.template if hasattr(prompt, "template") else "",
                            argument_schema=self._build_prompt_argument_schema(prompt),
                            # Federation metadata
                            created_by=created_by or "system",
                            created_from_ip=created_from_ip,
                            created_via="federation",  # These are federated prompts
                            created_user_agent=created_user_agent,
                            federation_source=gateway.name,
                            version=1,
                            # Inherit team assignment from gateway
                            team_id=team_id,
                            owner_email=owner_email,
                            visibility=visibility,
                        )
                    )

            # Create DB model
            db_gateway = DbGateway(
                name=gateway.name,
                slug=preparation.slug_name,
                url=preparation.normalized_url,
                description=gateway.description,
                tags=gateway.tags or [],
                transport=gateway.transport,
                capabilities=capabilities,
                upstream_instructions=instructions,
                last_seen=datetime.now(timezone.utc),
                auth_type=auth_type,
                auth_value=auth_value,
                auth_query_params=preparation.auth_query_params_encrypted,  # Encrypted query param auth
                oauth_config=oauth_config,
                sigv4_config=sigv4_config,
                passthrough_headers=gateway.passthrough_headers,
                tool_validation_policy=getattr(gateway, "tool_validation_policy", None),
                tools=db_tools,
                resources=db_resources,
                prompts=db_prompts,
                # Gateway metadata
                created_by=created_by,
                created_from_ip=created_from_ip,
                created_via=created_via or "api",
                created_user_agent=created_user_agent,
                version=1,
                # Team scoping fields
                team_id=team_id,
                owner_email=owner_email,
                visibility=visibility,
                ca_certificate=gateway.ca_certificate,
                ca_certificate_sig=gateway.ca_certificate_sig,
                signing_algorithm=gateway.signing_algorithm,
                # mTLS client certificate/key
                client_cert=getattr(gateway, "client_cert", None),
                client_key=await self._encrypt_client_key(getattr(gateway, "client_key", None)),
                # Gateway mode configuration
                gateway_mode=preparation.gateway_mode,
                refresh_interval_seconds=getattr(gateway, "refresh_interval_seconds", None),
            )

            # Add to DB and commit immediately so tools/resources/prompts are visible
            # to other workers before the HTTP response reaches the client.
            # Without this, clients issuing follow-up requests (e.g., manual refresh)
            # can hit a different worker that hasn't seen the uncommitted data yet.
            db.add(db_gateway)
            db.commit()
            db.refresh(db_gateway)
            after_import_commit_sync(notify_dataplane)
            if db_gateway.tool_validation_policy:
                after_import_commit_sync(
                    record_policy_change,
                    resource_type="gateway",
                    resource_id=db_gateway.id,
                    resource_name=db_gateway.name,
                    team_id=db_gateway.team_id,
                    user_email=owner_email or created_by,
                    old=None,
                    new=db_gateway.tool_validation_policy,
                )

            # Update tracking
            after_import_commit_sync(self._active_gateways.add, db_gateway.url)

            # Notify subscribers
            await after_import_commit(self._notify_gateway_added, db_gateway)

            # Invalidate caches so other workers see the new gateway and its tools/resources/prompts
            cache = _get_registry_cache()
            await after_import_commit(cache.invalidate_gateways)
            await after_import_commit(cache.invalidate_tools)
            await after_import_commit(cache.invalidate_resources)
            await after_import_commit(cache.invalidate_prompts)
            tool_lookup_cache = _get_tool_lookup_cache()
            await after_import_commit(tool_lookup_cache.invalidate_gateway, str(db_gateway.id))
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await after_import_commit(admin_stats_cache.invalidate_tags)

            # Invalidate loopback passthrough cache when a new gateway has passthrough headers (#3640)
            if gateway.passthrough_headers:
                # First-Party
                from mcpgateway.utils.passthrough_headers import invalidate_passthrough_header_caches  # pylint: disable=import-outside-toplevel

                after_import_commit_sync(invalidate_passthrough_header_caches)

            logger.info("Registered gateway: %s", SecurityValidator.sanitize_log_message(gateway.name))

            # Structured logging: Audit trail for gateway creation
            after_import_commit_sync(
                audit_trail.log_action,
                user_id=user_id or created_by or "system",
                action="create_gateway",
                resource_type="gateway",
                resource_id=str(db_gateway.id),
                resource_name=db_gateway.name,
                user_email=owner_email,
                team_id=team_id,
                client_ip=created_from_ip,
                user_agent=created_user_agent,
                new_values={
                    "name": db_gateway.name,
                    "url": db_gateway.url,
                    "visibility": visibility,
                    "transport": db_gateway.transport,
                    "tools_count": len(tools),
                    "resources_count": len(db_resources),
                    "prompts_count": len(db_prompts),
                    **sigv4_audit_values(getattr(db_gateway, "sigv4_config", None), registration=True),
                },
                context={
                    "created_via": created_via,
                },
            )

            # Structured logging: Log successful gateway creation
            structured_logger.log(
                level="INFO",
                message="Gateway created successfully",
                event_type="gateway_created",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                team_id=team_id,
                resource_type="gateway",
                resource_id=str(db_gateway.id),
                custom_fields={
                    "gateway_name": db_gateway.name,
                    "gateway_url": preparation.normalized_url,
                    "visibility": visibility,
                    "transport": db_gateway.transport,
                },
            )

            gateway_read = self.convert_gateway_to_read(db_gateway)
            gateway_read.skipped_tools = validation_errors
            if validation_errors:
                logger.warning(f"Gateway '{db_gateway.name}' registered successfully but {len(validation_errors)} tool(s) were skipped due to validation errors: {validation_errors}")
            return gateway_read
        except* GatewayToolNameConflictError as conflict:  # pragma: no mutate
            if TYPE_CHECKING:
                conflict: ExceptionGroup[GatewayToolNameConflictError]
            db.rollback()
            logger.warning("Gateway tool name collision during registration: %s", conflict.exceptions[0].invocation_name)
            raise conflict.exceptions[0]
        except* GatewayConnectionError as ge:  # pragma: no mutate
            if TYPE_CHECKING:
                ge: ExceptionGroup[GatewayConnectionError]
            logger.error("GatewayConnectionError in group: %s", ge.exceptions)
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway creation failed due to connection error",
                event_type="gateway_creation_failed",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                error=ge.exceptions[0],
                custom_fields={"gateway_name": gateway.name, "gateway_url": str(gateway.url)},
            )
            raise ge.exceptions[0]
        except* GatewayNameConflictError as gnce:  # pragma: no mutate
            if TYPE_CHECKING:
                gnce: ExceptionGroup[GatewayNameConflictError]
            logger.error("GatewayNameConflictError in group: %s", gnce.exceptions)
            db.rollback()

            structured_logger.log(
                level="WARNING",
                message="Gateway creation failed due to name conflict",
                event_type="gateway_name_conflict",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                custom_fields={"gateway_name": gateway.name, "visibility": visibility},
            )
            raise gnce.exceptions[0]
        except* GatewayDuplicateConflictError as guce:  # pragma: no mutate
            if TYPE_CHECKING:
                guce: ExceptionGroup[GatewayDuplicateConflictError]
            logger.error("GatewayDuplicateConflictError in group: %s", guce.exceptions)
            db.rollback()

            structured_logger.log(
                level="WARNING",
                message="Gateway creation failed due to duplicate",
                event_type="gateway_duplicate_conflict",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                custom_fields={"gateway_name": gateway.name},
            )
            raise guce.exceptions[0]
        except* PermissionError as denied:
            if TYPE_CHECKING:
                denied: ExceptionGroup[PermissionError]
            db.rollback()
            structured_logger.log(
                level="WARNING",
                message="Gateway registration denied",
                event_type="gateway_register_permission_denied",
                component="gateway_service",
                user_id=user_id or created_by,
                user_email=owner_email,
                resource_type="gateway",
                custom_fields={"gateway_name": gateway.name},
            )
            raise denied.exceptions[0]
        except* ValueError as ve:  # pragma: no mutate
            if TYPE_CHECKING:
                ve: ExceptionGroup[ValueError]
            logger.error("ValueErrors in group: %s", ve.exceptions)
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway creation failed due to validation error",
                event_type="gateway_creation_failed",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                error=ve.exceptions[0],
                custom_fields={"gateway_name": gateway.name},
            )
            raise ve.exceptions[0]
        except* RuntimeError as re:  # pragma: no mutate
            if TYPE_CHECKING:
                re: ExceptionGroup[RuntimeError]
            logger.error("RuntimeErrors in group: %s", re.exceptions)
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway creation failed due to runtime error",
                event_type="gateway_creation_failed",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                error=re.exceptions[0],
                custom_fields={"gateway_name": gateway.name},
            )
            raise re.exceptions[0]
        except* IntegrityError as ie:  # pragma: no mutate
            if TYPE_CHECKING:
                ie: ExceptionGroup[IntegrityError]
            logger.error("IntegrityErrors in group: %s", ie.exceptions)
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway creation failed due to database integrity error",
                event_type="gateway_creation_failed",
                component="gateway_service",
                user_id=created_by,
                user_email=owner_email,
                error=ie.exceptions[0],
                custom_fields={"gateway_name": gateway.name},
            )
            raise ie.exceptions[0]
        except* BaseException as other:  # catches every other sub-exception  # pragma: no mutate
            if TYPE_CHECKING:
                other: ExceptionGroup[Exception]
            logger.error("Other grouped errors: %s", other.exceptions)
            db.rollback()
            raise other.exceptions[0]

    async def fetch_tools_after_oauth(self, db: Session, gateway_id: str, app_user_email: str, teams: list[str] | None = None) -> Dict[str, Any]:
        """Fetch tools from MCP server after OAuth completion for Authorization Code flow.

        Args:
            db: Database session
            gateway_id: ID of the gateway to fetch tools for
            app_user_email: ContextForge user email for token retrieval
            teams: Token teams from request.state (None = Admin UI/shared path, list = API/team-scoped)

        Returns:
            Dict containing capabilities, tools, resources, and prompts

        Raises:
            GatewayConnectionError: If connection or OAuth fails
        """
        try:
            # Get the gateway with eager loading for sync operations to avoid N+1 queries
            gateway = db.execute(
                select(DbGateway)
                .options(
                    selectinload(DbGateway.tools),
                    selectinload(DbGateway.resources),
                    selectinload(DbGateway.prompts),
                    joinedload(DbGateway.email_team),
                )
                .where(DbGateway.id == gateway_id)
            ).scalar_one_or_none()

            if not gateway:
                raise PublicValidationError(f"Gateway {gateway_id} not found")

            if not gateway.oauth_config:
                raise PublicValidationError(f"Gateway {gateway_id} has no OAuth configuration")

            grant_type = gateway.oauth_config.get("grant_type")
            if grant_type != "authorization_code":
                raise PublicValidationError(f"Gateway {gateway_id} is not using Authorization Code flow")

            # Get OAuth tokens for this gateway using team-aware path selection.
            # SECURITY: Use teams parameter from request.state.token_teams to determine storage path:
            # - teams=None (Admin UI/no teams claim in JWT) → vault/oauth/shared/...
            # - teams=[...] (API with JWT teams)           → vault/oauth/{team_id}/...
            # No fallback between paths — each flow checks ONLY its designated path.
            # First-Party
            from mcpgateway.services.token_storage_service import TokenStorageService  # pylint: disable=import-outside-toplevel
            from mcpgateway.services.token_validation_service import validate_oauth_token_claims  # pylint: disable=import-outside-toplevel

            # Look up is_admin flag (safe DB query — not for scoping, only for user_context)
            user = db.execute(select(DbEmailUser).where(DbEmailUser.email == app_user_email)).scalar_one_or_none()
            is_admin = user.is_admin if user else False

            if teams is None:
                # Admin UI flow: check ONLY shared path
                user_context = {
                    "email": app_user_email,
                    "teams": None,  # Shared path
                    "is_admin": is_admin,
                }
                token_storage = TokenStorageService(db, user_context=user_context)
                access_token = await token_storage.get_user_token(gateway.id, app_user_email)
                token_source = "shared path (Admin UI)"  # nosec B105 - log label, not a password

                if not access_token:
                    raise GatewayConnectionError(f"No OAuth token found for user {app_user_email} in shared path. Please authorize this gateway via the Admin UI.")
            else:
                # API flow: check ONLY team-scoped path
                user_context = {
                    "email": app_user_email,
                    "teams": teams,
                    "is_admin": is_admin,
                }
                token_storage = TokenStorageService(db, user_context=user_context)
                access_token = await token_storage.get_user_token(gateway.id, app_user_email)
                token_source = f"team-scoped (teams: {SecurityValidator.sanitize_log_message(str(teams))})"

                if not access_token:
                    raise GatewayConnectionError(
                        f"No OAuth token found for user {app_user_email} in team-scoped path (teams: {teams}). Please authorize this gateway via API with the appropriate team context."
                    )

            logger.info(
                "Retrieved OAuth token for user=%s, gateway=%s from %s",
                SecurityValidator.sanitize_log_message(app_user_email),
                SecurityValidator.sanitize_log_message(gateway.name),
                SecurityValidator.sanitize_log_message(token_source),
            )

            # Validate JWT claims (audience, scopes, issuer) before forwarding token.
            # Mirrors the validation in _resolve_auth_code_refresh_headers so the two
            # call sites cannot drift on claim-validation behaviour.
            learned_aud, _learned_iss = await token_storage.get_user_learned_audience(gateway.id, app_user_email)
            token_validation = validate_oauth_token_claims(
                access_token=access_token,
                oauth_config=gateway.oauth_config,
                gateway_url=gateway.url,
                gateway_name=gateway.name,
                learned_aud=learned_aud,
            )
            for warning in token_validation.warnings:
                logger.warning(
                    "OAuth token validation for gateway %s: %s",
                    SecurityValidator.sanitize_log_message(gateway.name),
                    SecurityValidator.sanitize_log_message(warning),
                )

            blocking = token_validation.blocking_errors
            if blocking:
                detail = "; ".join(blocking)
                raise GatewayConnectionError(f"Refusing to forward OAuth token for gateway '{gateway.name}': {detail}. Fix oauth_config (resource/scopes/issuer) or the IdP token request.")

            authentication = {"Authorization": f"Bearer {access_token}"}
            token_validation_warnings = token_validation.warnings

            # Debug: check if token survived decryption (Fernet ciphertext prefix)
            if access_token.startswith("Z0FBQUFBQm"):  # Encrypted tokens start with this prefix
                logger.debug("OAuth token may be encrypted (decryption may have failed) for gateway %s", SecurityValidator.sanitize_log_message(gateway.name))
            else:
                logger.debug("OAuth token appears decrypted for gateway %s", SecurityValidator.sanitize_log_message(gateway.name))

            # Connect to MCP server. No cross-path fallback — issue #5598 explicitly
            # prohibits dual-backend fallback mode. If the token is rejected the caller
            # must re-authorize; silently substituting a different credential path
            # creates an unpredictable security surface and inconsistent behaviour vs
            # the tool_service.py and resource_service.py invocation paths.
            if gateway.transport.upper() == "SSE":
                capabilities, tools, resources, prompts, _, instructions = await self._connect_to_sse_server_without_validation(
                    gateway.url, authentication, validation_warnings=token_validation_warnings
                )
            elif gateway.transport.upper() == "STREAMABLEHTTP":
                try:
                    capabilities, tools, resources, prompts, _, instructions = await self.connect_to_streamablehttp_server(gateway.url, authentication)
                except Exception as streamable_err:
                    error_str = str(streamable_err).lower()
                    if token_validation_warnings and ("401" in error_str or "403" in error_str or "unauthorized" in error_str or "forbidden" in error_str):
                        diagnostics = "; ".join(token_validation_warnings)
                        sanitized_url = sanitize_url_for_logging(gateway.url)
                        raise GatewayConnectionError(
                            f"MCP server rejected OAuth token at {sanitized_url} (HTTP {type(streamable_err).__name__}). Possible causes: {diagnostics}. Check oauth_config audience and scopes."
                        )
                    raise
            else:
                raise PublicValidationError(f"Unsupported transport type: {gateway.transport}")

            catalog_sync = self._sync_gateway_catalog(
                db,
                gateway=gateway,
                tools=tools,
                resources=resources,
                prompts=prompts,
                created_via="oauth",
                stale_created_via_values=MCP_SYNC_CREATED_VIA_VALUES,
            )

            skip_stale_cleanup = not tools and not resources and not prompts
            if skip_stale_cleanup:
                logger.warning("Empty catalog from auth_code gateway %s during OAuth fetch, preserving existing items", SecurityValidator.sanitize_log_message(gateway.name))

            # Only prune entries that came from MCP discovery. API/UI and legacy
            # entries can share the gateway but are not authoritative upstream data.
            reconcile_result = self._reconcile_gateway_catalog(
                db,
                gateway=gateway,
                catalog_sync=catalog_sync,
                log_context="gateway OAuth fetch",
                stale_created_via_values=MCP_SYNC_CREATED_VIA_VALUES,
                skip_stale_cleanup=skip_stale_cleanup,
            )

            # Update gateway capabilities and last_seen
            gateway.capabilities = capabilities
            gateway.upstream_instructions = instructions
            gateway.last_seen = datetime.now(timezone.utc)

            # Register capabilities for notification-driven actions
            register_gateway_capabilities_for_notifications(gateway.id, capabilities)

            if reconcile_result.tools_added == 0 and reconcile_result.resources_added == 0 and reconcile_result.prompts_added == 0:
                logger.info("No new items to add to database")

            db.commit()
            notify_dataplane()

            cache = _get_registry_cache()
            await cache.invalidate_tools()
            await cache.invalidate_resources()
            await cache.invalidate_prompts()
            tool_lookup_cache = _get_tool_lookup_cache()
            await tool_lookup_cache.invalidate_gateway(str(gateway.id))
            # Also invalidate tags cache since tool/resource tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await admin_stats_cache.invalidate_tags()

            return {"capabilities": capabilities, "tools": tools, "resources": resources, "prompts": prompts}

        except GatewayToolNameConflictError:
            db.rollback()
            raise
        except GatewayConnectionError as gce:
            db.rollback()
            # Surface validation or depth-related failures directly to the user
            logger.error("GatewayConnectionError during OAuth fetch for %s: %s", SecurityValidator.sanitize_log_message(gateway_id), gce)
            raise GatewayConnectionError(f"Failed to fetch tools after OAuth: {str(gce)}", gce.reason_code)
        except Exception as e:
            db.rollback()
            # Extract actual error from TaskGroup or ExceptionGroup if present
            actual_error = e
            if hasattr(e, "exceptions") and e.exceptions:  # pylint: disable=no-member
                actual_error = e.exceptions[0]  # pylint: disable=no-member
            elif hasattr(e, "__cause__") and e.__cause__:
                actual_error = e.__cause__

            logger.error(
                "Failed to fetch tools after OAuth for gateway %s: %s (type: %s)",
                SecurityValidator.sanitize_log_message(gateway_id),
                str(actual_error),
                type(actual_error).__name__,
                exc_info=True,  # Include full traceback
            )
            raise GatewayConnectionError(f"Failed to fetch tools after OAuth: {str(actual_error)}", classify_connection_failure(e))

    async def list_gateways(
        self,
        db: Session,
        include_inactive: bool = False,
        tags: Optional[List[str]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        user_email: Optional[str] = None,
        team_id: Optional[str] = None,
        visibility: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> Union[tuple[List[GatewayRead], Optional[str]], Dict[str, Any]]:
        """List all registered gateways with cursor pagination and optional team filtering.

        Args:
            db: Database session
            include_inactive: Whether to include inactive gateways
            tags (Optional[List[str]]): Filter resources by tags. If provided, only resources with at least one matching tag will be returned.
            cursor: Cursor for pagination (encoded last created_at and id).
            limit: Maximum number of gateways to return. None for default, 0 for unlimited.
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor.
            per_page: Items per page for page-based pagination. Defaults to pagination_default_page_size.
            user_email: Email of user for team-based access control. None for no access control.
            team_id: Optional team ID to filter by specific team. Applies to every caller
                shape, including the admin and anonymous bypasses; globally-public rows
                from other teams remain visible.
            visibility: Optional visibility filter (private, team, public) (requires user_email).
            token_teams: Optional list of team IDs from the token (None=unrestricted, []=public-only).

        Returns:
            If page is provided: Dict with {"data": [...], "pagination": {...}, "links": {...}}
            If cursor is provided or neither: tuple of (list of GatewayRead objects, next_cursor).

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import MagicMock, AsyncMock, patch
            >>> from mcpgateway.schemas import GatewayRead
            >>> import asyncio
            >>> service = GatewayService()
            >>> db = MagicMock()
            >>> gateway_obj = MagicMock()
            >>> db.execute.return_value.scalars.return_value.all.return_value = [gateway_obj]
            >>> gateway_read_obj = MagicMock(spec=GatewayRead)
            >>> service.convert_gateway_to_read = MagicMock(return_value=gateway_read_obj)
            >>> # Mock the cache to bypass caching logic
            >>> with patch('mcpgateway.services.gateway_service._get_registry_cache') as mock_cache_factory:
            ...     mock_cache = MagicMock()
            ...     mock_cache.get = AsyncMock(return_value=None)
            ...     mock_cache.set = AsyncMock(return_value=None)
            ...     mock_cache.hash_filters = MagicMock(return_value="hash")
            ...     mock_cache_factory.return_value = mock_cache
            ...     gateways, cursor = asyncio.run(service.list_gateways(db))
            ...     gateways == [gateway_read_obj] and cursor is None
            True

            >>> # Test empty result
            >>> db.execute.return_value.scalars.return_value.all.return_value = []
            >>> with patch('mcpgateway.services.gateway_service._get_registry_cache') as mock_cache_factory:
            ...     mock_cache = MagicMock()
            ...     mock_cache.get = AsyncMock(return_value=None)
            ...     mock_cache.set = AsyncMock(return_value=None)
            ...     mock_cache.hash_filters = MagicMock(return_value="hash")
            ...     mock_cache_factory.return_value = mock_cache
            ...     empty_result, cursor = asyncio.run(service.list_gateways(db))
            ...     empty_result == [] and cursor is None
            True
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> asyncio.run(service._http_client.aclose())
        """
        # Check cache for first page only - only for public-only queries (no user/team filtering)
        # SECURITY: Only cache public-only results (token_teams=[]), never admin bypass or team-scoped
        cache = _get_registry_cache()
        is_public_only = token_teams is not None and len(token_teams) == 0
        use_cache = cursor is None and user_email is None and page is None and is_public_only
        if use_cache:
            filters_hash = cache.hash_filters(include_inactive=include_inactive, tags=sorted(tags) if tags else None, visibility=visibility, team_id=team_id)
            cached = await cache.get("gateways", filters_hash)
            if cached is not None:
                # Reconstruct GatewayRead objects from cached dicts
                # SECURITY: Always apply .masked() to ensure stale cache entries don't leak credentials
                cached_gateways = [GatewayRead.model_validate(g).masked() for g in cached["gateways"]]
                return (cached_gateways, cached.get("next_cursor"))

        # Build base query with ordering and eager load relationships for capability counts
        query = (
            select(DbGateway)
            .options(
                joinedload(DbGateway.email_team),
                *gateway_capability_loaders(),
            )
            .order_by(desc(DbGateway.created_at), desc(DbGateway.id))
        )

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbGateway.enabled)

        query = await self._apply_access_control(query, db, user_email, token_teams, team_id)

        if visibility:
            query = query.where(DbGateway.visibility == visibility)

        # Add tag filtering if tags are provided (supports both List[str] and List[Dict] formats)
        if tags:
            query = query.where(json_contains_tag_expr(db, DbGateway.tags, tags, match_any=True))
        # Use unified pagination helper - handles both page and cursor pagination
        pag_result = await unified_paginate(
            db=db,
            query=query,
            page=page,
            per_page=per_page,
            cursor=cursor,
            limit=limit,
            base_url="/admin/gateways",  # Used for page-based links
            query_params={"include_inactive": include_inactive} if include_inactive else {},
        )

        next_cursor = None
        # Extract gateways based on pagination type
        if page is not None:
            # Page-based: pag_result is a dict
            gateways_db = pag_result["data"]
        else:
            # Cursor-based: pag_result is a tuple
            gateways_db, next_cursor = pag_result

        # Release transaction to avoid idle-in-transaction. Capability counts below survive this
        # commit only because SessionLocal sets expire_on_commit=False (db.py) - with the SQLAlchemy
        # default, commit would expire gateways_db and every count would silently read back as 0.
        db.commit()

        # Convert to GatewayRead (common for both pagination types)
        result = []
        for s in gateways_db:
            try:
                result.append(self.convert_gateway_to_read(s))
            except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                logger.exception("Failed to convert gateway %s (%s): %s", getattr(s, "id", "unknown"), getattr(s, "name", "unknown"), e)
                # Continue with remaining gateways instead of failing completely

        # Return appropriate format based on pagination type
        if page is not None:
            # Page-based format
            return {
                "data": result,
                "pagination": pag_result["pagination"],
                "links": pag_result["links"],
            }

        # Cursor-based format

        # Cache first page results - only for public-only queries (no user/team filtering)
        # SECURITY: Only cache public-only results (token_teams=[]), never admin bypass or team-scoped
        if cursor is None and user_email is None and is_public_only:
            try:
                cache_data = {"gateways": [s.model_dump(mode="json") for s in result], "next_cursor": next_cursor}
                await cache.set("gateways", cache_data, filters_hash)
            except AttributeError:
                pass  # Skip caching if result objects don't support model_dump (e.g., in doctests)

        return (result, next_cursor)

    async def list_gateways_for_user(
        self, db: Session, user_email: str, team_id: Optional[str] = None, visibility: Optional[str] = None, include_inactive: bool = False, skip: int = 0, limit: int = 100
    ) -> List[GatewayRead]:
        """
        DEPRECATED: Use list_gateways() with user_email parameter instead.

        This method is maintained for backward compatibility but is no longer used.
        New code should call list_gateways() with user_email, team_id, and visibility parameters.

        List gateways user has access to with team filtering.

        Args:
            db: Database session
            user_email: Email of the user requesting gateways
            team_id: Optional team ID to filter by specific team
            visibility: Optional visibility filter (private, team, public)
            include_inactive: Whether to include inactive gateways
            skip: Number of gateways to skip for pagination
            limit: Maximum number of gateways to return

        Returns:
            List[GatewayRead]: Gateways the user has access to
        """
        # Build query following existing patterns from list_gateways()
        team_service = TeamManagementService(db)
        user_teams = await team_service.get_user_teams(user_email)
        team_ids = [team.id for team in user_teams]

        # Use joinedload/selectinload to eager load relationships for capability counts (avoids N+1 queries)
        query = select(DbGateway).options(
            joinedload(DbGateway.email_team),
            *gateway_capability_loaders(),
        )

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbGateway.enabled.is_(True))

        if team_id:
            if team_id not in team_ids:
                return []  # No access to team

            access_conditions = []
            # Filter by specific team

            # Team-owned gateways (team-scoped gateways)
            access_conditions.append(and_(DbGateway.team_id == team_id, DbGateway.visibility.in_(["team", "public"])))

            access_conditions.append(and_(DbGateway.team_id == team_id, DbGateway.owner_email == user_email))

            # Also include global public gateways (no team_id) so public gateways are visible regardless of selected team
            access_conditions.append(DbGateway.visibility == "public")

            query = query.where(or_(*access_conditions))
        else:
            # Get user's accessible teams
            # Build access conditions following existing patterns
            access_conditions = []
            # 1. User's personal resources (owner_email matches)
            access_conditions.append(DbGateway.owner_email == user_email)
            # 2. Team resources where user is member
            if team_ids:
                access_conditions.append(and_(DbGateway.team_id.in_(team_ids), DbGateway.visibility.in_(["team", "public"])))
            # 3. Public resources (if visibility allows)
            access_conditions.append(DbGateway.visibility == "public")

            query = query.where(or_(*access_conditions))

        # Apply visibility filter if specified
        if visibility:
            query = query.where(DbGateway.visibility == visibility)

        # Apply pagination following existing patterns
        query = query.offset(skip).limit(limit)

        gateways = db.execute(query).scalars().all()

        # Release transaction to avoid idle-in-transaction. Relies on SessionLocal's
        # expire_on_commit=False so capability counts below don't read back as 0.
        db.commit()

        # Team names are loaded via joinedload(DbGateway.email_team)
        result = []
        for g in gateways:
            logger.info("Gateway: %s, Team: %s", SecurityValidator.sanitize_log_message(g.team_id), g.team)
            result.append(self.convert_gateway_to_read(g))
        return result

    @staticmethod
    def _flag_credentials_kept_across_issuer_change(gateway: DbGateway, original_oauth_config: Any, user_email: Optional[str]) -> None:
        """Warn when a gateway's issuer changes but its static OAuth client id does not.

        Client credentials belong to the authorization server that issued them, so a
        ``client_id`` carried over to a new issuer is flagged in the log and as a security
        event (MCP 2026-07-28, Authorization Server Binding). Dynamically registered
        clients need nothing here: they are looked up per issuer.

        Args:
            gateway: The gateway whose ``oauth_config`` was just updated.
            original_oauth_config: The OAuth configuration before the update.
            user_email: Who made the update, for the security event.
        """
        new_config = gateway.oauth_config if isinstance(gateway.oauth_config, dict) else {}
        old_config = original_oauth_config if isinstance(original_oauth_config, dict) else {}
        new_issuer = new_config.get("issuer")
        old_issuer = old_config.get("issuer")
        if not isinstance(new_issuer, str) or not new_issuer or not isinstance(old_issuer, str) or old_issuer.rstrip("/") == new_issuer.rstrip("/"):
            return
        if not new_config.get("client_id") or new_config.get("client_id") != old_config.get("client_id"):
            return
        logger.warning(
            "Gateway %s: OAuth issuer changed from %s to %s but client_id is unchanged; credentials issued by one authorization server must not be reused with another. "
            "Register the client with the new issuer or clear client_id so DCR registers one.",
            SecurityValidator.sanitize_log_message(gateway.id),
            SecurityValidator.sanitize_log_message(old_issuer),
            SecurityValidator.sanitize_log_message(new_issuer),
        )
        try:
            get_security_logger().log_suspicious_activity(
                activity_type="oauth_client_id_kept_across_issuer_change",
                description=f"Gateway {gateway.id}: OAuth issuer changed but client_id was carried over",
                user_id=None,
                user_email=user_email,
                client_ip="internal",
                user_agent=None,
                threat_score=0.4,
                severity=SecuritySeverity.MEDIUM,
                threat_indicators={"gateway_id": gateway.id, "old_issuer": old_issuer, "new_issuer": new_issuer},
                action_taken="warned",
            )
        except Exception as exc:  # noqa: BLE001 - a logging failure must not change the outcome
            logger.debug("Security event for issuer change not recorded: %s", exc)

    async def update_gateway(
        self,
        db: Session,
        gateway_id: str,
        gateway_update: GatewayUpdate,
        modified_by: Optional[str] = None,
        modified_from_ip: Optional[str] = None,
        modified_via: Optional[str] = None,
        modified_user_agent: Optional[str] = None,
        include_inactive: bool = True,
        user_email: Optional[str] = None,
        user_id: Optional[str] = None,
        import_clear_credentials: bool = False,
        import_requires_credentials: bool = False,
        import_platform_admin: bool = False,
        token_teams: Optional[Sequence[str]] = (),
    ) -> Optional[GatewayRead]:
        """Update a gateway.

        Args:
            db: Database session
            gateway_id: Gateway ID to update
            gateway_update: Updated gateway data
            modified_by: Username of the person modifying the gateway
            modified_from_ip: IP address where the modification request originated
            modified_via: Source of modification (ui/api/import)
            modified_user_agent: User agent string from the modification request
            include_inactive: Whether to include inactive gateways
            user_email: Email of user performing update (for ownership check)
            import_requires_credentials: Keep the imported gateway pending until configured.
            import_clear_credentials: Clear destination credentials before applying an imported origin.
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.
            import_platform_admin: Verified unrestricted administrator for this import update.
            token_teams: Normalized token scope. Omitted scope means public-only. Explicit None permits platform authorization.
                This scope remains authoritative for imports.

        Returns:
            Updated gateway information

        Raises:
            GatewayNotFoundError: If gateway not found
            PermissionError: If ownership or submitted client-file references exceed the actor permissions.
            GatewayError: For other update errors
            GatewayNameConflictError: If gateway name conflict occurs
            IntegrityError: If there is a database integrity error
            ValidationError: If validation fails
        """
        try:  # pylint: disable=too-many-nested-blocks
            # Acquire row lock and eager-load relationships while locked so
            # concurrent updates are serialized on Postgres.
            gateway = get_for_update(
                db,
                DbGateway,
                gateway_id,
                options=[
                    selectinload(DbGateway.tools),
                    selectinload(DbGateway.resources),
                    selectinload(DbGateway.prompts),
                    selectinload(DbGateway.email_team),  # Use selectinload to avoid locking email_teams
                ],
            )
            if not gateway:
                raise GatewayNotFoundError(f"Gateway not found: {gateway_id}")

            # Check ownership if user_email provided
            if user_email and not import_platform_admin:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, gateway):
                    raise PermissionError("Only the owner can update this gateway")

            submitted_cert = gateway_update.client_cert
            if submitted_cert == gateway.client_cert:
                submitted_cert = None
            submitted_key = gateway_update.client_key
            if submitted_key == settings.masked_auth_value:
                submitted_key = None
            await self._enforce_mtls_path_admin_only(db, submitted_cert, submitted_key, user_email or modified_by, token_teams)

            if gateway.enabled or include_inactive:
                destination_changed = self._is_destination_changing(
                    gateway_update,
                    gateway_update.url is not None and self.normalize_url(str(gateway_update.url)) != gateway.url,
                    gateway.transport,
                    gateway.ca_certificate,
                    gateway.client_cert,
                )
                if destination_changed and not import_clear_credentials:
                    effective_cert = gateway_update.client_cert if gateway_update.client_cert is not None else gateway.client_cert
                    effective_key = gateway_update.client_key
                    if effective_key is None or effective_key == settings.masked_auth_value:
                        effective_key = gateway.client_key
                        if effective_cert and effective_key:
                            encryption = get_encryption_service(settings.auth_encryption_secret)
                            effective_key = encryption.decrypt_secret_or_plaintext(effective_key)
                    if effective_cert and effective_key:
                        await self._enforce_mtls_path_admin_only(db, effective_cert, effective_key, user_email or modified_by, token_teams)

                auth_blocked = gateway_requires_credentials(gateway)
                if (
                    modified_via != "import"
                    and not auth_blocked
                    and not import_clear_credentials
                    and getattr(settings, "gateway_async_lifecycle_enabled", False) is True
                    and getattr(gateway, "status", None) == "pending"
                ):
                    return self.convert_gateway_to_read(gateway)
                if import_clear_credentials:
                    await self._enforce_token_exchange_admin_only(db, gateway.oauth_config, user_email)
                    gateway.auth_type = None
                    gateway.auth_value = None
                    gateway.auth_query_params = None
                    gateway.oauth_config = None
                    gateway.sigv4_config = None
                    gateway.add_headers = None
                    gateway.client_cert = None
                    gateway.client_key = None
                    gateway.oauth_tokens.clear()
                    gateway.registered_oauth_clients.clear()
                    for discovered_tool in gateway.tools:
                        discovered_tool.auth_type = None
                        discovered_tool.auth_value = None
                        discovered_tool.sigv4_config = None
                        if discovered_tool.headers:
                            discovered_tool.headers = {key: value for key, value in discovered_tool.headers.items() if not is_tool_credential_header_name(key)}
                    await after_import_commit(self._service_token_cache.invalidate, gateway.id)

                gateway_name_changed = gateway_update.name is not None and gateway_update.name != gateway.name
                gateway_visibility_changed = gateway_update.visibility is not None and gateway_update.visibility != gateway.visibility
                if gateway_name_changed or gateway_visibility_changed:
                    self._validate_tool_name_collisions(
                        db,
                        gateway_name=gateway_update.name or gateway.name,
                        gateway_id=str(gateway.id),
                        gateway_team_id=gateway.team_id,
                        gateway_owner_email=gateway.owner_email,
                        gateway_visibility=gateway_update.visibility or gateway.visibility,
                        tools=list(gateway.tools),
                        existing_tools_by_original_name={tool.original_name: tool for tool in gateway.tools},
                        project_gateway_rename=gateway_name_changed,
                        project_gateway_visibility=gateway_visibility_changed,
                        original_gateway_visibility=gateway.visibility,
                    )

                # Check for name conflicts if name is being changed
                if gateway_update.name is not None and gateway_update.name != gateway.name:
                    # existing_gateway = db.execute(select(DbGateway).where(DbGateway.name == gateway_update.name).where(DbGateway.id != gateway_id)).scalar_one_or_none()

                    # if existing_gateway:
                    #     raise GatewayNameConflictError(
                    #         gateway_update.name,
                    #         enabled=existing_gateway.enabled,
                    #         gateway_id=existing_gateway.id,
                    #     )
                    # Check for existing gateway with the same slug and visibility
                    new_slug = slugify(gateway_update.name)
                    if gateway_update.visibility is not None:
                        vis = gateway_update.visibility
                    else:
                        vis = gateway.visibility
                    if vis == "public":
                        # Check for existing public gateway with the same slug (row-locked)
                        existing_gateway = get_for_update(
                            db,
                            DbGateway,
                            where=and_(DbGateway.slug == new_slug, DbGateway.visibility == "public", DbGateway.id != gateway_id),
                        )
                        if existing_gateway:
                            raise GatewayNameConflictError(
                                new_slug,
                                enabled=existing_gateway.enabled,
                                gateway_id=existing_gateway.id,
                                visibility=existing_gateway.visibility,
                            )
                    elif vis == "team" and gateway.team_id:
                        # Check for existing team gateway with the same slug (row-locked)
                        existing_gateway = get_for_update(
                            db,
                            DbGateway,
                            where=and_(DbGateway.slug == new_slug, DbGateway.visibility == "team", DbGateway.team_id == gateway.team_id, DbGateway.id != gateway_id),
                        )
                        if existing_gateway:
                            raise GatewayNameConflictError(
                                new_slug,
                                enabled=existing_gateway.enabled,
                                gateway_id=existing_gateway.id,
                                visibility=existing_gateway.visibility,
                            )
                # Check for existing gateway with the same URL and visibility
                normalized_url = ""
                if gateway_update.url is not None:
                    normalized_url = self.normalize_url(str(gateway_update.url))
                else:
                    normalized_url = None

                # Prepare decoded auth_value for uniqueness check
                decoded_auth_value = None
                if gateway_update.auth_value:
                    if isinstance(gateway_update.auth_value, str):
                        try:
                            decoded_auth_value = decode_auth(gateway_update.auth_value)
                        except Exception as e:
                            logger.warning("Failed to decode provided auth_value: %s", e)
                    elif isinstance(gateway_update.auth_value, dict):
                        decoded_auth_value = gateway_update.auth_value

                # Determine final values for uniqueness check
                final_auth_value = decoded_auth_value if gateway_update.auth_value is not None else (decode_auth(gateway.auth_value) if isinstance(gateway.auth_value, str) else gateway.auth_value)
                final_oauth_config = gateway_update.oauth_config if gateway_update.oauth_config is not None else gateway.oauth_config
                final_visibility = gateway_update.visibility if gateway_update.visibility is not None else gateway.visibility
                final_auth_type = gateway_update.auth_type if gateway_update.auth_type is not None else gateway.auth_type
                final_sigv4_config = (gateway_update.sigv4_config or getattr(gateway, "sigv4_config", None)) if final_auth_type == "sigv4" else None

                # Check for duplicates with updated credentials
                if not gateway_update.one_time_auth:
                    duplicate_gateway = self._check_gateway_uniqueness(
                        db=db,
                        url=normalized_url,
                        auth_value=final_auth_value,
                        oauth_config=final_oauth_config,
                        team_id=gateway.team_id,
                        visibility=final_visibility,
                        gateway_id=gateway_id,  # Exclude current gateway from check
                        owner_email=user_email,
                        sigv4_config=final_sigv4_config,
                    )

                    if duplicate_gateway:
                        raise GatewayDuplicateConflictError(duplicate_gateway=duplicate_gateway)

                # FIX for Issue #1025: Determine if URL actually changed before we update it
                # We need this early because we update gateway.url below, and need to know
                # if it actually changed to decide whether to re-fetch tools
                # tools/resoures/prompts are need to be re-fetched not only if URL changed , in case any update like authentication and visibility changed
                # url_changed = gateway_update.url is not None and self.normalize_url(str(gateway_update.url)) != gateway.url

                # Save original values BEFORE updating for change detection checks later
                original_url = gateway.url
                original_auth_type = gateway.auth_type
                # #4205: capture every connect-affecting field so we know after
                # the commit whether to evict upstream sessions pinned to this
                # gateway. "Connect-affecting" means anything that changes the
                # HTTP/TLS envelope or credentials the upstream ClientSession
                # would use — URL, auth, or any of the TLS/mTLS material.
                original_transport = gateway.transport
                original_auth_value = gateway.auth_value
                original_auth_query_params = gateway.auth_query_params
                original_oauth_config = gateway.oauth_config
                original_sigv4_config = getattr(gateway, "sigv4_config", None)
                original_ca_certificate = gateway.ca_certificate
                original_ca_certificate_sig = gateway.ca_certificate_sig
                original_signing_algorithm = gateway.signing_algorithm
                original_client_cert = getattr(gateway, "client_cert", None)
                original_client_key = getattr(gateway, "client_key", None)

                def _connection_field_pairs(include_signing: bool = True) -> tuple:
                    """(new, old) pairs for connect-affecting fields, read at call time.

                    Fields are re-read from `gateway` on every call (not cached) because
                    callers invoke this at different points in the update flow, after
                    `gateway` attributes may have been mutated in between (e.g. one_time_auth
                    clearing auth_type/auth_value, query_param auth switching).
                    """
                    pairs = (
                        (gateway.url, original_url),
                        (gateway.transport, original_transport),
                        (gateway.auth_type, original_auth_type),
                        (gateway.auth_value, original_auth_value),
                        (gateway.auth_query_params, original_auth_query_params),
                        (gateway.oauth_config, original_oauth_config),
                        (getattr(gateway, "sigv4_config", None), original_sigv4_config),
                        (gateway.ca_certificate, original_ca_certificate),
                        (getattr(gateway, "client_cert", None), original_client_cert),
                        (getattr(gateway, "client_key", None), original_client_key),
                    )
                    if include_signing:
                        pairs += (
                            (gateway.ca_certificate_sig, original_ca_certificate_sig),
                            (gateway.signing_algorithm, original_signing_algorithm),
                        )
                    return pairs

                is_url_changing = gateway_update.url is not None and self.normalize_url(str(gateway_update.url)) != original_url
                # Security: reinitialization sends the stored discovery token to the
                # (possibly new) destination, so a token-exchange gateway's destination
                # and TLS envelope are as privileged as its token_url.
                if self._is_destination_changing(gateway_update, is_url_changing, original_transport, original_ca_certificate, original_client_cert):
                    await self._enforce_token_exchange_admin_only(db, original_oauth_config, user_email)

                # Update fields if provided
                if gateway_update.name is not None:
                    gateway.name = gateway_update.name
                    gateway.slug = slugify(gateway_update.name)
                if gateway_update.url is not None:
                    # Normalize the updated URL
                    gateway.url = self.normalize_url(str(gateway_update.url))
                if gateway_update.description is not None:
                    gateway.description = gateway_update.description
                old_policy = getattr(gateway, "tool_validation_policy", None)
                policy_was_changed = "tool_validation_policy" in getattr(gateway_update, "model_fields_set", ()) and policy_changed(old_policy, gateway_update.tool_validation_policy)
                if policy_was_changed:
                    await check_policy_permission(db, user_email or modified_by, resource_type="gateways", team_id=gateway.team_id)
                    gateway.tool_validation_policy = gateway_update.tool_validation_policy
                    self._reapply_policy_to_stored_tools(gateway)
                if gateway_update.transport is not None:
                    gateway.transport = gateway_update.transport
                if gateway_update.tags is not None:
                    gateway.tags = gateway_update.tags
                if "refresh_interval_seconds" in getattr(gateway_update, "model_fields_set", ()):
                    gateway.refresh_interval_seconds = gateway_update.refresh_interval_seconds
                if gateway_update.visibility is not None:
                    old_visibility = gateway.visibility
                    # Validate visibility transitions
                    if gateway_update.visibility == "team":
                        target_team_id = gateway_update.team_id if gateway_update.team_id is not None else gateway.team_id
                        _validate_gateway_team_assignment(db, None if import_platform_admin else user_email, target_team_id)
                    gateway.visibility = gateway_update.visibility
                    # Propagate visibility to all linked items immediately so it
                    # takes effect even when the upstream server is unreachable
                    # and _initialize_gateway fails.
                    # Only update items that inherited the old gateway visibility;
                    # preserve per-item overrides (e.g. a resource set to "team"
                    # while the gateway was "public").
                    for tool in gateway.tools:
                        if tool.visibility == old_visibility:
                            tool.visibility = gateway.visibility
                    for resource in gateway.resources:
                        if resource.visibility == old_visibility:
                            resource.visibility = gateway.visibility
                    for prompt in gateway.prompts:
                        if prompt.visibility == old_visibility:
                            prompt.visibility = gateway.visibility
                if gateway_update.passthrough_headers is not None:
                    if isinstance(gateway_update.passthrough_headers, list):
                        gateway.passthrough_headers = gateway_update.passthrough_headers
                    else:
                        if isinstance(gateway_update.passthrough_headers, str):
                            parsed: List[str] = [h.strip() for h in gateway_update.passthrough_headers.split(",") if h.strip()]
                            gateway.passthrough_headers = parsed
                        else:
                            raise GatewayError("Invalid passthrough_headers format: must be list[str] or comma-separated string")

                    logger.info("Updated passthrough_headers for gateway {gateway.id}: {gateway.passthrough_headers}")

                # Update team assignment if provided, validating ownership
                if gateway_update.team_id is not None:
                    if gateway_update.team_id != gateway.team_id:
                        _validate_gateway_team_assignment(db, user_email, gateway_update.team_id)
                    gateway.team_id = gateway_update.team_id

                # Update CA certificate fields if provided
                if getattr(gateway_update, "ca_certificate", None) is not None:
                    gateway.ca_certificate = gateway_update.ca_certificate
                if getattr(gateway_update, "ca_certificate_sig", None) is not None:
                    gateway.ca_certificate_sig = gateway_update.ca_certificate_sig
                if getattr(gateway_update, "signing_algorithm", None) is not None:
                    gateway.signing_algorithm = gateway_update.signing_algorithm

                # Update mTLS client certificate/key if provided
                if getattr(gateway_update, "client_cert", None) is not None:
                    gateway.client_cert = gateway_update.client_cert
                if getattr(gateway_update, "client_key", None) is not None:
                    if gateway_update.client_key == settings.masked_auth_value:
                        pass  # Preserve existing encrypted value
                    else:
                        gateway.client_key = await self._encrypt_client_key(gateway_update.client_key)

                # Only update auth_type if explicitly provided in the update
                if gateway_update.auth_type is not None:
                    gateway.auth_type = gateway_update.auth_type

                    # If auth_type is empty, update the auth_value too
                    if gateway_update.auth_type == "":
                        gateway.auth_value = cast(Any, "")

                    # Clear auth_query_params when switching away from query_param auth
                    if original_auth_type == "query_param" and gateway_update.auth_type != "query_param":
                        gateway.auth_query_params = None
                        logger.debug("Cleared auth_query_params for gateway %s (switched from query_param to %s)", SecurityValidator.sanitize_log_message(gateway.id), gateway_update.auth_type)

                    # Clear sigv4_config when switching away from sigv4 auth
                    if original_auth_type == "sigv4" and gateway_update.auth_type != "sigv4":
                        gateway.sigv4_config = None

                # Handle SigV4 configuration updates
                if gateway_update.sigv4_config is not None:
                    if gateway.auth_type != "sigv4":
                        raise PublicValidationError("sigv4_config requires auth_type 'sigv4'")
                    gateway.sigv4_config = protect_sigv4_config_sync(dict(gateway_update.sigv4_config), existing_sigv4_config=original_sigv4_config)
                elif gateway.auth_type == "sigv4" and not getattr(gateway, "sigv4_config", None):
                    raise PublicValidationError("auth_type 'sigv4' requires sigv4_config")

                    # if auth_type is not None and only then check auth_value
                # Handle OAuth configuration updates
                if gateway_update.oauth_config is not None:
                    raw_oauth_update = dict(gateway_update.oauth_config)

                    # GatewayCreate rejects the deprecated password grant for new gateways at
                    # the schema layer, but GatewayUpdate must accept it so a gateway that
                    # already uses it keeps working (unrelated field edits re-submit the
                    # unchanged oauth_config). What must NOT be allowed is using this update
                    # path to newly adopt password on a gateway that wasn't already using it —
                    # otherwise the create-time rejection is trivially bypassable.
                    if raw_oauth_update.get("grant_type") == "password":
                        original_grant_type = original_oauth_config.get("grant_type") if isinstance(original_oauth_config, dict) else None
                        if original_grant_type != "password":
                            raise PublicValidationError("The OAuth 2.1 resource owner password grant is not supported for new MCP servers. Use authorization_code or client_credentials instead.")

                    await self._enforce_token_exchange_admin_only(db, raw_oauth_update, user_email)
                    raw_oauth_update = await self._auto_discover_oauth_endpoints(raw_oauth_update)
                    raw_oauth_update = self._validate_token_exchange_config(raw_oauth_update)
                    self._validate_private_key_jwt_config(raw_oauth_update, existing_oauth_config=original_oauth_config)
                    gateway.oauth_config = await protect_oauth_config_for_storage(raw_oauth_update, existing_oauth_config=gateway.oauth_config)
                    self._flag_credentials_kept_across_issuer_change(gateway, original_oauth_config, user_email)
                    if gateway.oauth_config != original_oauth_config:
                        await after_import_commit(self._service_token_cache.invalidate, gateway.id)

                # Handle auth_value updates (both existing and new auth values)
                token = gateway_update.auth_token
                password = gateway_update.auth_password
                header_value = gateway_update.auth_header_value

                # Support multiple custom headers on update
                if hasattr(gateway_update, "auth_headers") and gateway_update.auth_headers:
                    existing_auth_raw = getattr(gateway, "auth_value", {}) or {}
                    if isinstance(existing_auth_raw, str):
                        try:
                            existing_auth = decode_auth(existing_auth_raw)
                        except Exception:
                            existing_auth = {}
                    elif isinstance(existing_auth_raw, dict):
                        existing_auth = existing_auth_raw
                    else:
                        existing_auth = {}

                    header_dict: Dict[str, str] = {}
                    for header in gateway_update.auth_headers:
                        key = header.get("key")
                        if not key:
                            continue
                        value = header.get("value", "")
                        if value == settings.masked_auth_value and key in existing_auth:
                            header_dict[key] = existing_auth[key]
                        else:
                            header_dict[key] = value
                    gateway.auth_value = header_dict  # Store as dict for DB JSON field
                elif (gateway_update.auth_type is not None or token is not None or password is not None or header_value is not None) and settings.masked_auth_value not in (
                    token,
                    password,
                    header_value,
                ):
                    # Only recompute auth_value when the caller actually submitted an
                    # auth-related field. Without this guard, an update that only
                    # touches an unrelated field (e.g. description) would still fall
                    # through here with token/password/header_value all None, decode
                    # a None auth_value to {}, and wipe the gateway's stored credential.
                    decoded_auth = decode_auth(gateway_update.auth_value) if gateway_update.auth_value else {}
                    current_auth = getattr(gateway, "auth_value", {}) or {}
                    if current_auth != decoded_auth:
                        gateway.auth_value = decoded_auth
                elif gateway_update.auth_type == "basic" and password == settings.masked_auth_value and gateway_update.auth_username:
                    stored = getattr(gateway, "auth_value", None)
                    stored = decode_auth(stored) if isinstance(stored, str) and stored else (stored or {})
                    rebuilt = rebuild_basic_auth_with_stored_password(stored, gateway_update.auth_username)
                    if rebuilt is None:
                        raise PublicValidationError("auth_password is required when changing auth_username on a gateway without stored basic credentials.")
                    if rebuilt != stored:
                        gateway.auth_value = rebuilt

                # Handle query_param auth updates with service-layer enforcement
                auth_query_params_decrypted: Optional[Dict[str, str]] = None
                init_url = gateway.url

                # Check if updating to query_param auth or updating existing query_param credentials
                # Use original_auth_type since gateway.auth_type may have been updated already
                is_switching_to_queryparam = gateway_update.auth_type == "query_param" and original_auth_type != "query_param"
                is_updating_queryparam_creds = original_auth_type == "query_param" and (gateway_update.auth_query_param_key is not None or gateway_update.auth_query_param_value is not None)

                if is_switching_to_queryparam or is_updating_queryparam_creds or (is_url_changing and original_auth_type == "query_param"):
                    # Service-layer enforcement: Check feature flag
                    if not settings.insecure_allow_queryparam_auth:
                        # Grandfather clause: Allow updates to existing query_param gateways
                        # unless they're trying to change credentials
                        if is_switching_to_queryparam or is_updating_queryparam_creds:
                            raise PublicValidationError("Query parameter authentication is disabled. " + "Set INSECURE_ALLOW_QUERYPARAM_AUTH=true to enable.")

                    # Service-layer enforcement: Check host allowlist
                    if settings.insecure_queryparam_auth_allowed_hosts:
                        check_url = str(gateway_update.url) if gateway_update.url else gateway.url
                        parsed = urlparse(check_url)
                        hostname = (parsed.hostname or "").lower()
                        if hostname not in settings.insecure_queryparam_auth_allowed_hosts:
                            allowed = ", ".join(settings.insecure_queryparam_auth_allowed_hosts)
                            raise PublicValidationError(f"Host '{hostname}' is not in the allowed hosts for query param auth. Allowed: {allowed}")

                    param_key = getattr(gateway_update, "auth_query_param_key", None) or (next(iter(gateway.auth_query_params.keys()), None) if gateway.auth_query_params else None)
                    param_value = getattr(gateway_update, "auth_query_param_value", None)

                    connection_material = await self._prepare_gateway_connection_material(
                        gateway.url,
                        auth_type="query_param",
                        auth_query_params=gateway.auth_query_params,
                        auth_query_param_key=param_key,
                        auth_query_param_value=param_value,
                    )
                    if connection_material.auth_query_params_encrypted:
                        gateway.auth_query_params = connection_material.auth_query_params_encrypted
                    auth_query_params_decrypted = connection_material.auth_query_params_decrypted
                    init_url = connection_material.url

                    # Update auth_type if switching
                    if is_switching_to_queryparam:
                        gateway.auth_type = "query_param"
                        gateway.auth_value = None  # Query param auth doesn't use auth_value

                elif gateway.auth_type == "query_param" and gateway.auth_query_params:
                    connection_material = await self._prepare_gateway_connection_material(
                        gateway.url,
                        auth_type="query_param",
                        auth_query_params=gateway.auth_query_params,
                    )
                    auth_query_params_decrypted = connection_material.auth_query_params_decrypted
                    init_url = connection_material.url

                # Update gateway_mode if provided
                if hasattr(gateway_update, "gateway_mode") and gateway_update.gateway_mode is not None:
                    if gateway_update.gateway_mode == "direct_proxy" and not settings.mcpgateway_direct_proxy_enabled:
                        raise GatewayError("direct_proxy gateway mode is disabled. Set MCPGATEWAY_DIRECT_PROXY_ENABLED=true to enable.")
                    gateway.gateway_mode = gateway_update.gateway_mode

                still_blocked = (
                    import_requires_credentials
                    or import_clear_credentials
                    or auth_blocked
                    and not (gateway.auth_value or gateway.auth_query_params or gateway.oauth_config or gateway.sigv4_config or gateway.client_key)
                )
                if still_blocked or (modified_via != "import" and getattr(settings, "gateway_async_lifecycle_enabled", False) is True):
                    gateway.status = "pending"
                    gateway.status_message = _IMPORT_CREDENTIALS_REQUIRED if still_blocked else "Gateway update accepted and pending initialization"
                    gateway.registration_attempts = 0
                    gateway.next_retry_at = None
                    gateway.last_error = None
                    gateway.reachable = False
                    after_import_commit_sync(self._active_gateways.discard, original_url)

                    # Update metadata fields
                    gateway.updated_at = datetime.now(timezone.utc)
                    if modified_by:
                        gateway.modified_by = modified_by
                    if modified_from_ip:
                        gateway.modified_from_ip = modified_from_ip
                    if modified_via:
                        gateway.modified_via = modified_via
                    if modified_user_agent:
                        gateway.modified_user_agent = modified_user_agent
                    if hasattr(gateway, "version") and gateway.version is not None:
                        gateway.version = gateway.version + 1
                    else:
                        gateway.version = 1

                    db.commit()
                    db.refresh(gateway)
                    if modified_via == "import":
                        after_import_commit_sync(notify_dataplane)
                    if policy_was_changed:
                        after_import_commit_sync(
                            record_policy_change,
                            resource_type="gateway",
                            resource_id=gateway.id,
                            resource_name=gateway.name,
                            team_id=gateway.team_id,
                            user_email=user_email or modified_by,
                            old=old_policy,
                            new=gateway.tool_validation_policy,
                        )

                    if any(new_value != old_value for new_value, old_value in _connection_field_pairs()):
                        await after_import_commit(_evict_upstream_sessions_for_gateway, str(gateway.id))

                    cache = _get_registry_cache()
                    await after_import_commit(cache.invalidate_gateways)
                    await after_import_commit(cache.invalidate_tools)
                    await after_import_commit(cache.invalidate_resources)
                    await after_import_commit(cache.invalidate_prompts)
                    tool_lookup_cache = _get_tool_lookup_cache()
                    await after_import_commit(tool_lookup_cache.invalidate_gateway, str(gateway.id))
                    # First-Party
                    from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

                    await after_import_commit(admin_stats_cache.invalidate_tags)

                    if gateway_update.passthrough_headers is not None:
                        # First-Party
                        from mcpgateway.utils.passthrough_headers import invalidate_passthrough_header_caches  # pylint: disable=import-outside-toplevel

                        after_import_commit_sync(invalidate_passthrough_header_caches)

                    await after_import_commit(self._notify_gateway_updated, gateway)

                    logger.info(f"Accepted gateway update for async initialization: {SecurityValidator.sanitize_log_message(gateway.name)}")

                    after_import_commit_sync(
                        audit_trail.log_action,
                        user_id=user_id or user_email or modified_by or "system",
                        action="update_gateway",
                        resource_type="gateway",
                        resource_id=str(gateway.id),
                        resource_name=gateway.name,
                        user_email=user_email,
                        team_id=gateway.team_id,
                        client_ip=modified_from_ip,
                        user_agent=modified_user_agent,
                        new_values={
                            "name": gateway.name,
                            "url": gateway.url,
                            "version": gateway.version,
                            "status": gateway.status,
                            **sigv4_audit_values(getattr(gateway, "sigv4_config", None), original_sigv4_config),
                        },
                        context={
                            "modified_via": modified_via,
                        },
                    )

                    structured_logger.log(
                        level="INFO",
                        message="Gateway update accepted for async processing",
                        event_type="gateway_updated",
                        component="gateway_service",
                        user_id=modified_by,
                        user_email=user_email,
                        team_id=gateway.team_id,
                        resource_type="gateway",
                        resource_id=str(gateway.id),
                        custom_fields={
                            "gateway_name": gateway.name,
                            "version": gateway.version,
                            "status": gateway.status,
                        },
                    )

                    return self.convert_gateway_to_read(gateway)

                # Try to reinitialize connection if URL actually changed
                # if url_changed:
                # Initialize empty lists in case initialization fails
                reinit_succeeded = False

                # Connection-affecting fields already written to `gateway` above; compare
                # against the pre-update snapshot to decide whether a failed re-init must
                # block the commit (vs. a cosmetic update tolerating an unreachable upstream).
                # ca_certificate_sig/signing_algorithm excluded: not passed to _initialize_gateway,
                # so they can't affect connection re-init success/failure.
                init_affecting_changed = any(new != old for new, old in _connection_field_pairs(include_signing=False))

                try:
                    ca_certificate = getattr(gateway, "ca_certificate", None)
                    connection_material = await self._prepare_gateway_connection_material(
                        init_url,
                        client_cert=getattr(gateway, "client_cert", None),
                        client_key=getattr(gateway, "client_key", None),
                        decrypt_client_key=True,
                        log_context="gateway re-init",
                    )
                    try:
                        capabilities, tools, resources, prompts, _, instructions = await self._initialize_gateway(
                            connection_material.url,
                            gateway.auth_value,
                            gateway.transport,
                            gateway.auth_type,
                            gateway.oauth_config,
                            ca_certificate,
                            auth_query_params=auth_query_params_decrypted,
                            client_cert=connection_material.client_cert,
                            client_key=connection_material.client_key,
                            gateway_id=gateway.id,
                            sigv4_config=getattr(gateway, "sigv4_config", None),
                        )
                    except Exception as init_err:
                        # New URL/auth/TLS config is unreachable or invalid. Wrap non-connection
                        # errors so the outer handler can recognize this as a connection failure
                        # and decide (via init_affecting_changed) whether to propagate as a 502
                        # or swallow as a best-effort cosmetic update (see visibility note ~2256).
                        # GatewayCredentialError is excluded from wrapping so a malformed stored
                        # credential keeps its distinct type (422) instead of being relabeled as
                        # a generic connection failure (502).
                        if init_affecting_changed and not isinstance(init_err, (GatewayConnectionError, GatewayCredentialError)):
                            safe_url = sanitize_url_for_logging(gateway.url, auth_query_params_decrypted)
                            safe_msg = _safe_connection_error_text(init_err)
                            raise GatewayConnectionError(f"Failed to initialize gateway at {safe_url}: {safe_msg}") from init_err
                        raise
                    if gateway_update.one_time_auth:
                        # For one-time auth, clear auth_type and auth_value after initialization
                        gateway.auth_type = "one_time_auth"
                        gateway.auth_value = None
                        gateway.oauth_config = None
                        gateway.sigv4_config = None

                    _vis_changed = gateway_update.visibility is not None
                    catalog_sync = self._sync_gateway_catalog(
                        db,
                        gateway=gateway,
                        tools=tools,
                        resources=resources,
                        prompts=prompts,
                        created_via="update",
                        update_visibility=_vis_changed,
                        project_gateway_rename=gateway_name_changed,
                    )
                    self._reconcile_gateway_catalog(
                        db,
                        gateway=gateway,
                        catalog_sync=catalog_sync,
                        log_context="gateway update",
                        skip_stale_cleanup=self._discovery_result_is_unusable(gateway, tools, resources, prompts),
                    )

                    gateway.capabilities = capabilities
                    gateway.upstream_instructions = instructions

                    # Register capabilities for notification-driven actions
                    after_import_commit_sync(register_gateway_capabilities_for_notifications, gateway.id, capabilities)

                    gateway.last_seen = datetime.now(timezone.utc)

                    # Update tracking with new URL
                    after_import_commit_sync(self._active_gateways.discard, gateway.url)
                    after_import_commit_sync(self._active_gateways.add, gateway.url)
                    reinit_succeeded = True
                except GatewayToolNameConflictError:
                    raise
                except (GatewayConnectionError, GatewayCredentialError) as gce:
                    if modified_via == "import" and not gateway.auth_type and _is_upstream_unauthorized(gce):
                        gateway.status = "pending"
                        gateway.status_message = _IMPORT_CREDENTIALS_REQUIRED
                        gateway.reachable = False
                        after_import_commit_sync(self._active_gateways.discard, gateway.url)
                    elif init_affecting_changed:
                        # Do NOT persist the broken update — propagate so the outer handler
                        # rolls back (nothing committed) and the API returns 502/422, matching
                        # POST /gateways behavior.
                        raise
                    logger.warning("Failed to initialize updated gateway: %s", gce)
                    reinit_succeeded = False
                except Exception as e:
                    if modified_via == "import":
                        raise
                    logger.warning("Failed to initialize updated gateway: %s", sanitize_exception_message(str(e), auth_query_params_decrypted))
                    reinit_succeeded = False

                if auth_blocked and reinit_succeeded:
                    gateway.reachable = True
                    gateway.status = "active"
                    gateway.status_message = None
                    gateway.last_error = None

                # Update tags if provided
                if gateway_update.tags is not None:
                    gateway.tags = gateway_update.tags

                # Update metadata fields
                gateway.updated_at = datetime.now(timezone.utc)
                if modified_by:
                    gateway.modified_by = modified_by
                if modified_from_ip:
                    gateway.modified_from_ip = modified_from_ip
                if modified_via:
                    gateway.modified_via = modified_via
                if modified_user_agent:
                    gateway.modified_user_agent = modified_user_agent
                if hasattr(gateway, "version") and gateway.version is not None:
                    gateway.version = gateway.version + 1
                else:
                    gateway.version = 1

                db.commit()
                db.refresh(gateway)
                after_import_commit_sync(notify_dataplane)
                if policy_was_changed:
                    after_import_commit_sync(
                        record_policy_change,
                        resource_type="gateway",
                        resource_id=gateway.id,
                        resource_name=gateway.name,
                        team_id=gateway.team_id,
                        user_email=user_email or modified_by,
                        old=old_policy,
                        new=gateway.tool_validation_policy,
                    )

                # #4205: if a connect-affecting field changed, close any upstream
                # MCP sessions pinned to this gateway so the next acquire rebuilds
                # against the new URL/auth/TLS material. Non-connect changes
                # (name, description, tags, passthrough_headers, visibility, etc.)
                # leave sessions alone to preserve the 1:1 downstream-session
                # connection-reuse benefit.
                if any(new_value != old_value for new_value, old_value in _connection_field_pairs()):
                    await after_import_commit(_evict_upstream_sessions_for_gateway, str(gateway.id))

                # Invalidate cache after successful update
                cache = _get_registry_cache()
                await after_import_commit(cache.invalidate_gateways)
                await after_import_commit(cache.invalidate_tools)
                await after_import_commit(cache.invalidate_resources)
                await after_import_commit(cache.invalidate_prompts)
                tool_lookup_cache = _get_tool_lookup_cache()
                await after_import_commit(tool_lookup_cache.invalidate_gateway, str(gateway.id))
                # Also invalidate tags cache since gateway tags may have changed
                # First-Party
                from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

                await after_import_commit(admin_stats_cache.invalidate_tags)

                # Advance hot/cold poll schedule only after successful tool re-init
                if reinit_succeeded and self._classification_service and gateway.url:
                    try:
                        await after_import_commit(self._classification_service.mark_poll_completed, gateway.url, "tool_discovery", gateway_id=str(gateway.id))
                    except Exception as poll_ts_err:
                        logger.debug("Best-effort tool_discovery poll timestamp update failed: %s", poll_ts_err)

                # Invalidate loopback passthrough cache when gateway headers change (#3640)
                if gateway_update.passthrough_headers is not None:
                    # First-Party
                    from mcpgateway.utils.passthrough_headers import invalidate_passthrough_header_caches  # pylint: disable=import-outside-toplevel

                    after_import_commit_sync(invalidate_passthrough_header_caches)

                # Notify subscribers
                await after_import_commit(self._notify_gateway_updated, gateway)

                logger.info("Updated gateway: %s", SecurityValidator.sanitize_log_message(gateway.name))

                # Structured logging: Audit trail for gateway update
                after_import_commit_sync(
                    audit_trail.log_action,
                    user_id=user_id or user_email or modified_by or "system",
                    action="update_gateway",
                    resource_type="gateway",
                    resource_id=str(gateway.id),
                    resource_name=gateway.name,
                    user_email=user_email,
                    team_id=gateway.team_id,
                    client_ip=modified_from_ip,
                    user_agent=modified_user_agent,
                    new_values={
                        "name": gateway.name,
                        "url": gateway.url,
                        "version": gateway.version,
                        **sigv4_audit_values(getattr(gateway, "sigv4_config", None), original_sigv4_config),
                    },
                    context={
                        "modified_via": modified_via,
                    },
                )

                # Structured logging: Log successful gateway update
                structured_logger.log(
                    level="INFO",
                    message="Gateway updated successfully",
                    event_type="gateway_updated",
                    component="gateway_service",
                    user_id=modified_by,
                    user_email=user_email,
                    team_id=gateway.team_id,
                    resource_type="gateway",
                    resource_id=str(gateway.id),
                    custom_fields={
                        "gateway_name": gateway.name,
                        "version": gateway.version,
                    },
                )

                return self.convert_gateway_to_read(gateway)
            # Gateway is inactive and include_inactive is False → skip update, return None
            return None
        except GatewayToolNameConflictError:
            db.rollback()
            raise
        except GatewayNameConflictError as ge:
            logger.error("GatewayNameConflictError in group: %s", ge)
            db.rollback()

            structured_logger.log(
                level="WARNING",
                message="Gateway update failed due to name conflict",
                event_type="gateway_name_conflict",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=ge,
            )
            raise ge
        except GatewayNotFoundError as gnfe:
            logger.error("GatewayNotFoundError: %s", gnfe)
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway update failed - gateway not found",
                event_type="gateway_not_found",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=gnfe,
            )
            raise gnfe
        except (GatewayConnectionError, GatewayCredentialError) as gce:
            logger.error("GatewayConnectionError during gateway update: %s", gce)
            db.rollback()
            raise
        except IntegrityError as ie:
            logger.error("IntegrityErrors in group: %s", ie)
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway update failed due to database integrity error",
                event_type="gateway_update_failed",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=ie,
            )
            raise ie
        except PermissionError as pe:
            db.rollback()

            structured_logger.log(
                level="WARNING",
                message="Gateway update failed due to permission error",
                event_type="gateway_update_permission_denied",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=pe,
            )
            raise
        except Exception as e:
            db.rollback()

            structured_logger.log(
                level="ERROR",
                message="Gateway update failed",
                event_type="gateway_update_failed",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=e,
            )
            if modified_via == "import":
                raise
            raise GatewayError(f"Failed to update gateway: {unexpected_error_detail(e)}")

    async def _check_gateway_access(
        self,
        db: Session,
        gateway: DbGateway,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> bool:
        """Check whether the caller can view *gateway* under Layer 1 visibility.

        Args:
            db: Database session (used to resolve team membership when token_teams is None).
            gateway: The ORM ``DbGateway`` instance (must expose ``visibility``, ``team_id``, ``owner_email``).
            user_email: Requesting user email; ``None`` combined with ``token_teams=None`` is admin bypass.
            token_teams: JWT-scoped team list; ``None``=admin bypass, ``[]``=public-only, ``[...]``=team-scoped.

        Returns:
            ``True`` when the caller can see the gateway, ``False`` otherwise.

        Notes:
            Admin bypass grants access to public and team gateways, but NEVER to private gateways.
        """
        visibility = getattr(gateway, "visibility", "public")
        if visibility == "public":
            return True

        if is_admin_bypass_granted(db, user_email, token_teams):
            # Admin bypass grants access to public + team resources + OWN private resources (PR #4341 / issue #4694)
            if visibility == "private":
                gateway_owner_email = getattr(gateway, "owner_email", None)
                return gateway_owner_email and gateway_owner_email == user_email
            return True  # public or team visibility

        if not user_email:
            return False

        is_public_only_token = token_teams is not None and len(token_teams) == 0
        if is_public_only_token:
            return False

        gateway_owner_email = getattr(gateway, "owner_email", None)
        if visibility == "private" and gateway_owner_email and gateway_owner_email == user_email:
            return True

        gateway_team_id = getattr(gateway, "team_id", None)
        if gateway_team_id and visibility in ("team", "public"):
            if token_teams is not None:
                team_ids = token_teams
            else:
                team_service = TeamManagementService(db)
                user_teams = await team_service.get_user_teams(user_email)
                team_ids = [team.id for team in user_teams]
            if gateway_team_id in team_ids:
                return True

        return False

    async def get_gateway(
        self,
        db: Session,
        gateway_id: str,
        include_inactive: bool = True,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> GatewayRead:
        """Get a gateway by ID first, then exact name or slug, with access control.

        Args:
            db: Database session
            gateway_id: Gateway ID
            include_inactive: Whether to include inactive gateways
            user_email: Email of the requesting user. ``None`` paired with ``token_teams=None`` means admin bypass.
            token_teams: JWT-scoped team list used for Layer 1 visibility checks.

        Returns:
            GatewayRead object

        Raises:
            GatewayNotFoundError: If the gateway is not found or the caller lacks visibility.

        Examples:
            >>> from unittest.mock import MagicMock
            >>> from mcpgateway.schemas import GatewayRead
            >>> service = GatewayService()
            >>> db = MagicMock()
            >>> gateway_mock = MagicMock()
            >>> gateway_mock.enabled = True
            >>> db.execute.return_value.scalar_one_or_none.return_value = gateway_mock
            >>> mocked_gateway_read = MagicMock()
            >>> mocked_gateway_read.masked.return_value = 'gateway_read'
            >>> GatewayRead.model_validate = MagicMock(return_value=mocked_gateway_read)
            >>> import asyncio
            >>> result = asyncio.run(service.get_gateway(db, 'gateway_id'))
            >>> result == 'gateway_read'
            True

            >>> # Test with inactive gateway but include_inactive=True
            >>> gateway_mock.enabled = False
            >>> result_inactive = asyncio.run(service.get_gateway(db, 'gateway_id', include_inactive=True))
            >>> result_inactive == 'gateway_read'
            True

            >>> # Test gateway not found
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> try:
            ...     asyncio.run(service.get_gateway(db, 'missing_id'))
            ... except GatewayNotFoundError as e:
            ...     'Gateway not found: missing_id' in str(e)
            True

            >>> # Test inactive gateway with include_inactive=False
            >>> gateway_mock.enabled = False
            >>> db.execute.return_value.scalar_one_or_none.return_value = gateway_mock
            >>> try:
            ...     asyncio.run(service.get_gateway(db, 'gateway_id', include_inactive=False))
            ... except GatewayNotFoundError as e:
            ...     'Gateway not found: gateway_id' in str(e)
            True
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> asyncio.run(service._http_client.aclose())
        """
        lookup_query = select(DbGateway).options(
            *gateway_capability_loaders(),
            joinedload(DbGateway.email_team),
        )

        gateway = db.execute(lookup_query.where(DbGateway.id == gateway_id)).scalar_one_or_none()
        candidates = [gateway] if gateway else db.execute(lookup_query.where(or_(DbGateway.name == gateway_id, DbGateway.slug == gateway_id)).order_by(DbGateway.id)).scalars().all()

        visible_candidates = []
        for candidate in candidates:
            if candidate and await self._check_gateway_access(db, candidate, user_email, token_teams) and (candidate.enabled or include_inactive):
                visible_candidates.append(candidate)

        if len(visible_candidates) > 1:
            raise GatewayLookupConflictError(gateway_id)

        if visible_candidates:
            candidate = visible_candidates[0]
            structured_logger.log(
                level="INFO",
                message="Gateway retrieved successfully",
                event_type="gateway_viewed",
                component="gateway_service",
                team_id=getattr(candidate, "team_id", None),
                resource_type="gateway",
                resource_id=str(candidate.id),
                custom_fields={
                    "gateway_name": candidate.name,
                    "gateway_url": candidate.url,
                    "include_inactive": include_inactive,
                },
            )
            return self.convert_gateway_to_read(candidate)

        if gateway:
            structured_logger.log(
                level="INFO",
                message="Gateway access denied",
                event_type="gateway_access_denied",
                component="gateway_service",
                resource_type="gateway",
                resource_id=str(gateway.id),
                team_id=getattr(gateway, "team_id", None),
                user_email=user_email,
                custom_fields={
                    "visibility": getattr(gateway, "visibility", None),
                    "admin_bypass": is_admin_bypass_granted(db, user_email, token_teams),
                },
            )

        raise GatewayNotFoundError(f"Gateway not found: {gateway_id}")

    async def get_gateway_impact_preview(
        self,
        db: Session,
        gateway_id: str,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> GatewayImpactPreview:
        """Return visible virtual servers associated with a gateway's entities.

        The gateway lookup and every returned virtual server are independently
        checked using Layer 1 visibility. Associations through tools, resources,
        and prompts are de-duplicated.

        Args:
            db: Database session.
            gateway_id: Gateway ID, exact name, or slug.
            user_email: Requesting user's email.
            token_teams: JWT-scoped team list used for Layer 1 visibility.

        Returns:
            A gateway impact preview containing visible virtual server IDs and names.

        Raises:
            GatewayNotFoundError: If the gateway is missing or hidden from the caller.
            GatewayLookupConflictError: If a name or slug matches multiple visible gateways.
        """
        gateway = await self.get_gateway(db, gateway_id, user_email=user_email, token_teams=token_teams)
        canonical_gateway_id = str(gateway.id)

        association_queries = (
            select(server_tool_association.c.server_id).join(DbTool, server_tool_association.c.tool_id == DbTool.id).where(DbTool.gateway_id == canonical_gateway_id),
            select(server_resource_association.c.server_id).join(DbResource, server_resource_association.c.resource_id == DbResource.id).where(DbResource.gateway_id == canonical_gateway_id),
            select(server_prompt_association.c.server_id).join(DbPrompt, server_prompt_association.c.prompt_id == DbPrompt.id).where(DbPrompt.gateway_id == canonical_gateway_id),
        )
        server_ids = {str(server_id) for query in association_queries for server_id in db.execute(query).scalars().all()}

        if not server_ids:
            return GatewayImpactPreview(gateway_id=canonical_gateway_id)

        impacted_servers = db.execute(select(DbServer).where(DbServer.id.in_(server_ids)).order_by(DbServer.name, DbServer.id)).scalars().all()
        resolved_team_ids = None
        if token_teams is None and user_email and not is_admin_bypass_granted(db, user_email, token_teams):
            team_service = TeamManagementService(db)
            user_teams = await team_service.get_user_teams(user_email)
            resolved_team_ids = [team.id for team in user_teams]

        visible_servers = []
        for impacted_server in impacted_servers:
            if await server_service._check_server_access(  # pylint: disable=protected-access
                db,
                impacted_server,
                user_email,
                token_teams,
                resolved_team_ids=resolved_team_ids,
            ):
                visible_servers.append(GatewayImpactServer(id=str(impacted_server.id), name=impacted_server.name))

        return GatewayImpactPreview(gateway_id=canonical_gateway_id, servers=visible_servers)

    async def set_gateway_state(
        self,
        db: Session,
        gateway_id: str,
        activate: bool,
        reachable: bool = True,
        only_update_reachable: bool = False,
        user_email: Optional[str] = None,
        last_error: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> GatewayRead:
        """
        Set the activation status of a gateway.

        Args:
            db: Database session
            gateway_id: Gateway ID
            activate: True to activate, False to deactivate
            reachable: Whether the gateway is reachable
            only_update_reachable: Only update reachable status
            user_email: Optional[str] The email of the user to check if the user has permission to modify.
            last_error: Optional sanitized failure reason to persist. Written
            atomically with the state change when reachability changes; written
            in a standalone commit when only the error text differs (no state
            transition occurred).
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.

        Returns:
            The updated GatewayRead object

        Raises:
            GatewayNotFoundError: If the gateway is not found
            GatewayError: For other errors
            PermissionError: If user doesn't own the agent.
        """
        try:
            # Eager-load collections for the gateway. Note: we don't use FOR UPDATE
            # here because _initialize_gateway does network I/O, and holding a row
            # lock during network calls would block other operations and risk timeouts.
            gateway = db.execute(
                select(DbGateway)
                .options(
                    selectinload(DbGateway.tools),
                    selectinload(DbGateway.resources),
                    selectinload(DbGateway.prompts),
                    joinedload(DbGateway.email_team),
                )
                .where(DbGateway.id == gateway_id)
            ).scalar_one_or_none()
            if not gateway:
                raise GatewayNotFoundError(f"Gateway not found: {gateway_id}")

            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, gateway):
                    raise PermissionError("Only the owner can activate the gateway" if activate else "Only the owner can deactivate the gateway")

            # Update status if it's different
            if (gateway.enabled != activate) or (gateway.reachable != reachable):
                was_active = gateway.url in self._active_gateways
                gateway.enabled = activate
                gateway.reachable = reachable
                gateway.updated_at = datetime.now(timezone.utc)
                if last_error is not None:
                    gateway.last_error = last_error
                # Update tracking
                if activate and reachable:
                    self._active_gateways.add(gateway.url)

                    # Try to initialize if activating
                    try:
                        # Handle query_param auth - decrypt and apply to URL
                        init_url = gateway.url
                        auth_query_params_decrypted: Optional[Dict[str, str]] = None
                        if gateway.auth_type == "query_param" and gateway.auth_query_params:
                            auth_query_params_decrypted = {}
                            for param_key, encrypted_value in gateway.auth_query_params.items():
                                if encrypted_value:
                                    try:
                                        decrypted = decode_auth(encrypted_value)
                                        auth_query_params_decrypted[param_key] = decrypted.get(param_key, "")
                                    except Exception:
                                        logger.debug("Failed to decrypt query param '%s' for gateway activation", param_key)
                            if auth_query_params_decrypted:
                                init_url = apply_query_param_auth(gateway.url, auth_query_params_decrypted)

                        act_client_cert = getattr(gateway, "client_cert", None)
                        act_client_key = getattr(gateway, "client_key", None)
                        if act_client_key:
                            try:
                                _enc = get_encryption_service(settings.auth_encryption_secret)
                                act_client_key = _enc.decrypt_secret_or_plaintext(act_client_key)
                            except Exception:
                                logger.debug("client_key decryption skipped during gateway activation")
                        capabilities, tools, resources, prompts, _, instructions = await self._initialize_gateway(
                            init_url,
                            gateway.auth_value,
                            gateway.transport,
                            gateway.auth_type,
                            gateway.oauth_config,
                            auth_query_params=auth_query_params_decrypted,
                            oauth_auto_fetch_tool_flag=True,
                            client_cert=act_client_cert,
                            client_key=act_client_key,
                            gateway_id=gateway.id,
                            sigv4_config=getattr(gateway, "sigv4_config", None),
                        )
                        catalog_sync = self._sync_gateway_catalog(
                            db,
                            gateway=gateway,
                            tools=tools,
                            resources=resources,
                            prompts=prompts,
                            created_via="rediscovery",
                        )

                        # For authorization_code OAuth gateways, empty responses may indicate
                        # a missing auth token rather than genuine removal of all items.
                        # Skip stale cleanup to prevent destructive deletion of tools,
                        # resources, prompts, and their virtual server associations.
                        # Mirrors the guard in _refresh_gateway_tools_resources_prompts.
                        is_auth_code_gateway = gateway.oauth_config and isinstance(gateway.oauth_config, dict) and gateway.oauth_config.get("grant_type") == "authorization_code"
                        skip_stale_cleanup = (not tools and not resources and not prompts and is_auth_code_gateway) or self._discovery_result_is_unusable(gateway, tools, resources, prompts)
                        if skip_stale_cleanup:
                            logger.debug(f"Empty response from auth_code or token-exchange gateway {gateway.name} during reactivation, preserving existing items")
                        self._reconcile_gateway_catalog(
                            db,
                            gateway=gateway,
                            catalog_sync=catalog_sync,
                            log_context="gateway reactivation",
                            skip_stale_cleanup=skip_stale_cleanup,
                        )

                        gateway.capabilities = capabilities
                        gateway.upstream_instructions = instructions

                        # Register capabilities for notification-driven actions
                        register_gateway_capabilities_for_notifications(gateway.id, capabilities)

                        gateway.last_seen = datetime.now(timezone.utc)
                    except GatewayToolNameConflictError:
                        if not was_active:
                            self._active_gateways.discard(gateway.url)
                        raise
                    except Exception as e:
                        logger.warning("Failed to initialize reactivated gateway: %s", e)
                else:
                    self._active_gateways.discard(gateway.url)

                db.commit()
                db.refresh(gateway)
                notify_dataplane()

                # Invalidate cache after status change
                cache = _get_registry_cache()
                await cache.invalidate_gateways()

                # Notify Subscribers
                if not gateway.enabled:
                    # Inactive
                    await self._notify_gateway_deactivated(gateway)
                elif gateway.enabled and not gateway.reachable:
                    # Offline (Enabled but Unreachable)
                    await self._notify_gateway_offline(gateway)
                else:
                    # Active (Enabled and Reachable)
                    await self._notify_gateway_activated(gateway)

                # Bulk update tools - single UPDATE statement instead of N FOR UPDATE locks
                # This prevents lock contention under high concurrent load
                now = datetime.now(timezone.utc)
                if only_update_reachable:
                    # Only update reachable status, keep enabled as-is
                    tools_result = db.execute(update(DbTool).where(DbTool.gateway_id == gateway_id).where(DbTool.reachable != reachable).values(reachable=reachable, updated_at=now))
                else:
                    # Update both enabled and reachable. A tool the validation policy refused stays disabled.
                    tools_result = db.execute(
                        update(DbTool)
                        .where(DbTool.gateway_id == gateway_id)
                        .where(or_(DbTool.enabled != activate, DbTool.reachable != reachable))
                        .values(enabled=case((DbTool.validation_refusal.is_(None), activate), else_=False), reachable=reachable, updated_at=now)
                    )
                tools_updated = tools_result.rowcount

                # Commit tool updates
                if tools_updated > 0:
                    db.commit()

                # Invalidate tools cache once after bulk update
                if tools_updated > 0:
                    await cache.invalidate_tools()
                    tool_lookup_cache = _get_tool_lookup_cache()
                    await tool_lookup_cache.invalidate_gateway(str(gateway.id))

                # Bulk update prompts when gateway is deactivated/activated (skip for reachability-only updates)
                prompts_updated = 0
                if not only_update_reachable:
                    prompts_result = db.execute(update(DbPrompt).where(DbPrompt.gateway_id == gateway_id).where(DbPrompt.enabled != activate).values(enabled=activate, updated_at=now))
                    prompts_updated = prompts_result.rowcount
                    if prompts_updated > 0:
                        db.commit()
                        await cache.invalidate_prompts()

                # Bulk update resources when gateway is deactivated/activated (skip for reachability-only updates)
                resources_updated = 0
                if not only_update_reachable:
                    resources_result = db.execute(update(DbResource).where(DbResource.gateway_id == gateway_id).where(DbResource.enabled != activate).values(enabled=activate, updated_at=now))
                    resources_updated = resources_result.rowcount
                    if resources_updated > 0:
                        db.commit()
                        await cache.invalidate_resources()

                logger.debug(
                    "Gateway %s bulk state update: %s tools, %s prompts, %s resources", SecurityValidator.sanitize_log_message(gateway.name), tools_updated, prompts_updated, resources_updated
                )

                logger.info(
                    "Gateway status: %s - %s and %s", SecurityValidator.sanitize_log_message(gateway.name), "enabled" if activate else "disabled", "accessible" if reachable else "inaccessible"
                )

                # Structured logging: Audit trail for gateway state change
                audit_trail.log_action(
                    user_id=user_id or user_email or "system",
                    action="set_gateway_state",
                    resource_type="gateway",
                    resource_id=str(gateway.id),
                    resource_name=gateway.name,
                    user_email=user_email,
                    team_id=gateway.team_id,
                    new_values={
                        "enabled": gateway.enabled,
                        "reachable": gateway.reachable,
                    },
                    context={
                        "action": "activate" if activate else "deactivate",
                        "only_update_reachable": only_update_reachable,
                    },
                )

                # Structured logging: Log successful gateway state change
                structured_logger.log(
                    level="INFO",
                    message=f"Gateway {'activated' if activate else 'deactivated'} successfully",
                    event_type="gateway_state_changed",
                    component="gateway_service",
                    user_email=user_email,
                    team_id=gateway.team_id,
                    resource_type="gateway",
                    resource_id=str(gateway.id),
                    custom_fields={
                        "gateway_name": gateway.name,
                        "enabled": gateway.enabled,
                        "reachable": gateway.reachable,
                    },
                )

            elif last_error is not None and gateway.last_error != last_error:
                gateway.last_error = last_error
                gateway.updated_at = datetime.now(timezone.utc)
                db.commit()
                db.refresh(gateway)
                audit_trail.log_action(
                    user_id=user_email or "system",
                    action="set_gateway_state",
                    resource_type="gateway",
                    resource_id=str(gateway.id),
                    resource_name=gateway.name,
                    user_email=user_email,
                    team_id=gateway.team_id,
                    new_values={
                        "last_error": gateway.last_error,
                    },
                    context={
                        "action": "activate" if activate else "deactivate",
                        "only_update_reachable": only_update_reachable,
                    },
                )

            return self.convert_gateway_to_read(gateway)

        except GatewayToolNameConflictError:
            db.rollback()
            raise
        except PermissionError as e:
            db.rollback()

            # Structured logging: Log permission error
            structured_logger.log(
                level="WARNING",
                message="Gateway state change failed due to permission error",
                event_type="gateway_state_change_permission_denied",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=e,
            )
            raise e
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic gateway state change failure
            structured_logger.log(
                level="ERROR",
                message="Gateway state change failed",
                event_type="gateway_state_change_failed",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=e,
            )
            raise GatewayError(f"Failed to set gateway state: {unexpected_error_detail(e)}")

    async def _notify_gateway_updated(self, gateway: DbGateway) -> None:
        """
        Notify subscribers of gateway update.

        Args:
            gateway: Gateway to update
        """
        event = {
            "type": "gateway_updated",
            "data": {
                "id": gateway.id,
                "name": gateway.name,
                "url": gateway.url,
                "description": gateway.description,
                "enabled": gateway.enabled,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def delete_gateway(self, db: Session, gateway_id: str, user_email: Optional[str] = None, user_id: Optional[str] = None) -> None:
        """
        Delete a gateway by its ID.

        Args:
            db: Database session
            gateway_id: Gateway ID
            user_email: Email of user performing deletion (for ownership check)
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.

        Raises:
            GatewayNotFoundError: If the gateway is not found
            PermissionError: If user doesn't own the gateway
            GatewayError: For other deletion errors

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import MagicMock
            >>> service = GatewayService()
            >>> db = MagicMock()
            >>> gateway = MagicMock()
            >>> db.execute.return_value.scalar_one_or_none.return_value = gateway
            >>> db.delete = MagicMock()
            >>> db.commit = MagicMock()
            >>> service._notify_gateway_deleted = MagicMock()
            >>> import asyncio
            >>> try:
            ...     asyncio.run(service.delete_gateway(db, 'gateway_id', 'user@example.com'))
            ... except Exception:
            ...     pass
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> asyncio.run(service._http_client.aclose())
        """
        try:
            # Find gateway with eager loading for deletion to avoid N+1 queries
            gateway = db.execute(
                select(DbGateway)
                .options(
                    selectinload(DbGateway.tools),
                    selectinload(DbGateway.resources),
                    selectinload(DbGateway.prompts),
                    joinedload(DbGateway.email_team),
                )
                .where(DbGateway.id == gateway_id)
            ).scalar_one_or_none()

            if not gateway:
                raise GatewayNotFoundError(f"Gateway not found: {gateway_id}")

            # Check ownership if user_email provided
            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, gateway):
                    raise PermissionError("Only the owner can delete this gateway")

            # Store gateway info for notification before deletion
            gateway_info = {"id": gateway.id, "name": gateway.name, "url": gateway.url}
            gateway_name = gateway.name
            gateway_team_id = gateway.team_id
            gateway_url = gateway.url  # Store URL before expiring the object

            if getattr(settings, "gateway_async_lifecycle_enabled", False) is True:
                gateway.status = "deleting"
                gateway.status_message = "Gateway deletion accepted and pending cleanup"
                gateway.next_retry_at = None
                gateway.last_error = None
                gateway.reachable = False
                db.commit()
                db.refresh(gateway)
                await self._service_token_cache.invalidate(str(gateway_id))

                cache = _get_registry_cache()
                await cache.invalidate_gateways()
                await cache.invalidate_tools()
                await cache.invalidate_resources()
                await cache.invalidate_prompts()
                tool_lookup_cache = _get_tool_lookup_cache()
                await tool_lookup_cache.invalidate_gateway(str(gateway_id))

                # First-Party
                from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

                await admin_stats_cache.invalidate_tags()

                # First-Party
                from mcpgateway.utils.passthrough_headers import invalidate_passthrough_header_caches  # pylint: disable=import-outside-toplevel

                invalidate_passthrough_header_caches()
                self._active_gateways.discard(gateway_url)

                logger.info(f"Accepted gateway deletion for async cleanup: {gateway_name}")

                audit_trail.log_action(
                    user_id=user_id or user_email or "system",
                    action="delete_gateway",
                    resource_type="gateway",
                    resource_id=str(gateway_info["id"]),
                    resource_name=gateway_name,
                    user_email=user_email,
                    team_id=gateway_team_id,
                    old_values={
                        "name": gateway_name,
                        "url": gateway_info["url"],
                        "status": gateway.status,
                    },
                )

                structured_logger.log(
                    level="INFO",
                    message="Gateway deletion accepted for async processing",
                    event_type="gateway_deleted",
                    component="gateway_service",
                    user_email=user_email,
                    team_id=gateway_team_id,
                    resource_type="gateway",
                    resource_id=str(gateway_info["id"]),
                    custom_fields={
                        "gateway_name": gateway_name,
                        "gateway_url": gateway_info["url"],
                        "status": gateway.status,
                    },
                )

                return self.convert_gateway_to_read(gateway)

            self._hard_delete_gateway(db, gateway)

            db.commit()
            notify_dataplane()
            await self._service_token_cache.invalidate(str(gateway_id))

            await self._finalize_gateway_deletion(
                gateway_id=str(gateway_id),
                gateway_info=gateway_info,
                gateway_name=gateway_name,
                gateway_team_id=gateway_team_id,
                gateway_url=gateway_url,
                user_email=user_email,
                user_id=user_id,
            )

        except PermissionError as pe:
            db.rollback()

            # Structured logging: Log permission error
            structured_logger.log(
                level="WARNING",
                message="Gateway deletion failed due to permission error",
                event_type="gateway_delete_permission_denied",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=pe,
            )
            raise
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic gateway deletion failure
            structured_logger.log(
                level="ERROR",
                message="Gateway deletion failed",
                event_type="gateway_deletion_failed",
                component="gateway_service",
                user_email=user_email,
                resource_type="gateway",
                resource_id=gateway_id,
                error=e,
            )
            raise GatewayError(f"Failed to delete gateway: {unexpected_error_detail(e)}")

    def _hard_delete_gateway(self, db: Session, gateway: DbGateway) -> None:
        """Delete gateway row plus dependent catalog rows."""
        tool_ids = [tool.id for tool in gateway.tools]
        resource_ids = [resource.id for resource in gateway.resources]
        prompt_ids = [prompt.id for prompt in gateway.prompts]

        if tool_ids:
            for i in range(0, len(tool_ids), 500):
                chunk = tool_ids[i : i + 500]
                db.execute(delete(ToolMetric).where(ToolMetric.tool_id.in_(chunk)))
                db.execute(delete(server_tool_association).where(server_tool_association.c.tool_id.in_(chunk)))
                db.execute(delete(DbTool).where(DbTool.id.in_(chunk)))

        if resource_ids:
            for i in range(0, len(resource_ids), 500):
                chunk = resource_ids[i : i + 500]
                db.execute(delete(ResourceMetric).where(ResourceMetric.resource_id.in_(chunk)))
                db.execute(delete(server_resource_association).where(server_resource_association.c.resource_id.in_(chunk)))
                db.execute(delete(ResourceSubscription).where(ResourceSubscription.resource_id.in_(chunk)))
                db.execute(delete(DbResource).where(DbResource.id.in_(chunk)))

        if prompt_ids:
            for i in range(0, len(prompt_ids), 500):
                chunk = prompt_ids[i : i + 500]
                db.execute(delete(PromptMetric).where(PromptMetric.prompt_id.in_(chunk)))
                db.execute(delete(server_prompt_association).where(server_prompt_association.c.prompt_id.in_(chunk)))
                db.execute(delete(DbPrompt).where(DbPrompt.id.in_(chunk)))

        db.expire(gateway)

        result = db.execute(delete(DbGateway).where(DbGateway.id == gateway.id))
        if result.rowcount == 0:
            raise GatewayNotFoundError(f"Gateway not found: {gateway.id}")

    async def _finalize_gateway_deletion(
        self,
        gateway_id: str,
        gateway_info: Dict[str, Any],
        gateway_name: str,
        gateway_team_id: Optional[str],
        gateway_url: str,
        user_email: Optional[str],
        user_id: Optional[str] = None,
    ) -> None:
        """Run post-commit side effects for permanent gateway deletion."""
        await _evict_upstream_sessions_for_gateway(gateway_id)

        cache = _get_registry_cache()
        await cache.invalidate_gateways()
        await cache.invalidate_tools()
        await cache.invalidate_resources()
        await cache.invalidate_prompts()
        await cache.invalidate_catalog()
        tool_lookup_cache = _get_tool_lookup_cache()
        await tool_lookup_cache.invalidate_gateway(gateway_id)

        # First-Party
        from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

        await admin_stats_cache.invalidate_tags()

        # First-Party
        from mcpgateway.utils.passthrough_headers import invalidate_passthrough_header_caches  # pylint: disable=import-outside-toplevel

        invalidate_passthrough_header_caches()

        self._active_gateways.discard(gateway_url)
        await self._notify_gateway_deleted(gateway_info)

        logger.info("Permanently deleted gateway: %s", gateway_name)

        audit_trail.log_action(
            user_id=user_id or user_email or "system",
            action="delete_gateway",
            resource_type="gateway",
            resource_id=str(gateway_info["id"]),
            resource_name=gateway_name,
            user_email=user_email,
            team_id=gateway_team_id,
            old_values={
                "name": gateway_name,
                "url": gateway_info["url"],
            },
        )

        structured_logger.log(
            level="INFO",
            message="Gateway deleted successfully",
            event_type="gateway_deleted",
            component="gateway_service",
            user_email=user_email,
            team_id=gateway_team_id,
            resource_type="gateway",
            resource_id=str(gateway_info["id"]),
            custom_fields={
                "gateway_name": gateway_name,
                "gateway_url": gateway_info["url"],
            },
        )

    async def _process_gateway_lifecycle_once(self, db: Session, gateway_id: str) -> bool:
        """Process one async lifecycle step for a single gateway.

        ``db`` belongs to one worker item. Dispatched helpers perform remote
        work and verify this instance still owns the claim before final writes.
        Returns ``True`` when a supported lifecycle state was dispatched.
        """
        gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
        if not gateway:
            return False
        if getattr(gateway, "lifecycle_claimed_by", self._instance_id) not in {None, self._instance_id}:
            return False

        if gateway.status == "pending" and not gateway_requires_credentials(gateway):
            await self._process_pending_gateway(db, gateway)
            return True

        if gateway.status == "deleting":
            await self._process_deleting_gateway(db, gateway)
            return True

        return False

    def _get_due_gateway_lifecycle_ids(self) -> List[str]:
        """Return deleting gateways plus pending gateways whose retry window is due."""
        now = datetime.now(timezone.utc)
        with cast(Any, SessionLocal)() as db:
            claim_filter = or_(DbGateway.lifecycle_claim_expires_at.is_(None), DbGateway.lifecycle_claim_expires_at <= now)
            deleting_ids = db.execute(select(DbGateway.id).where(DbGateway.status == "deleting").where(claim_filter)).scalars().all()
            pending_ids = db.scalars(
                select(DbGateway.id)
                .where(DbGateway.status == "pending", DbGateway.status_message.is_distinct_from(_IMPORT_CREDENTIALS_REQUIRED))
                .where(or_(DbGateway.next_retry_at.is_(None), DbGateway.next_retry_at <= now), claim_filter)
            ).all()
        return [*deleting_ids, *(f"pending:{gateway_id}" for gateway_id in pending_ids)]

    def _claim_due_gateway_lifecycle_ids(self, statuses: Set[str]) -> List[str]:
        """Claim due lifecycle rows and return owned gateway IDs."""
        if not statuses:
            return []

        now = datetime.now(timezone.utc)
        claim_expires_at = now + timedelta(seconds=settings.gateway_async_lifecycle_lease_seconds)
        with cast(Any, SessionLocal)() as db:
            due_filter = or_(DbGateway.lifecycle_claim_expires_at.is_(None), DbGateway.lifecycle_claim_expires_at <= now)
            query = select(DbGateway.id).where(DbGateway.status.in_(statuses)).where(due_filter)
            if "pending" in statuses:
                query = query.where(
                    or_(DbGateway.status != "pending", DbGateway.next_retry_at.is_(None), DbGateway.next_retry_at <= now),
                    or_(DbGateway.status != "pending", DbGateway.status_message.is_distinct_from(_IMPORT_CREDENTIALS_REQUIRED)),
                )
            if db.bind and db.bind.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)

            gateway_ids = [str(gateway_id) for gateway_id in db.execute(query).scalars().all()]
            if not gateway_ids:
                return []

            db.execute(
                update(DbGateway)
                .where(DbGateway.id.in_(gateway_ids))
                .where(or_(DbGateway.lifecycle_claim_expires_at.is_(None), DbGateway.lifecycle_claim_expires_at <= now))
                .values(
                    lifecycle_claimed_by=self._instance_id,
                    lifecycle_claimed_at=now,
                    lifecycle_claim_expires_at=claim_expires_at,
                )
            )
            db.commit()
            return gateway_ids

    async def _run_gateway_lifecycle_pass(self) -> None:
        """Claim and process due async lifecycle rows for one polling tick."""
        if getattr(settings, "gateway_async_lifecycle_enabled", False) is not True:
            return

        deleting_ids = await asyncio.to_thread(self._claim_due_gateway_lifecycle_ids, {"deleting"})
        pending_ids = await asyncio.to_thread(self._claim_due_gateway_lifecycle_ids, {"pending"})

        await self._process_gateway_lifecycle_batch(deleting_ids)
        await self._process_gateway_lifecycle_batch(pending_ids)

    async def _run_gateway_lifecycle_loop(self) -> None:
        """Poll lifecycle work on every instance using DB claim leases."""
        while True:
            try:
                await self._run_gateway_lifecycle_pass()
            except Exception as exc:
                logger.warning("Gateway async lifecycle pass failed: %s", exc, exc_info=True)
            await asyncio.sleep(max(settings.gateway_async_lifecycle_poll_interval, 0))

    @staticmethod
    def _split_gateway_lifecycle_ids(gateway_ids: List[str]) -> tuple[List[str], List[str]]:
        """Split due lifecycle IDs into deleting-first and pending groups."""
        deleting_ids: list[str] = []
        pending_ids: list[str] = []
        for gateway_id in gateway_ids:
            if str(gateway_id).startswith("pending:"):
                pending_ids.append(str(gateway_id).split(":", 1)[1])
            else:
                deleting_ids.append(str(gateway_id))
        return deleting_ids, pending_ids

    async def _process_gateway_lifecycle_batch(self, gateway_ids: List[str]) -> None:
        """Process already-claimed lifecycle rows with bounded concurrency."""
        if not gateway_ids:
            return

        concurrency_limit = max(1, min(len(gateway_ids), settings.max_concurrent_health_checks))
        semaphore = asyncio.Semaphore(concurrency_limit)

        async def process_one(gateway_id: str) -> None:
            """Process on gateway"""
            async with semaphore:
                try:
                    with fresh_db_session() as db:
                        await self._process_gateway_lifecycle_once(db, str(gateway_id))
                except Exception as exc:
                    logger.warning("Gateway lifecycle processing failed for %s: %s", gateway_id, exc, exc_info=True)

        await asyncio.gather(*(process_one(str(gateway_id)) for gateway_id in gateway_ids))

    def _clear_lifecycle_claim(self, gateway: DbGateway) -> None:
        """Clear current lifecycle claim fields on a gateway row."""
        gateway.lifecycle_claimed_by = None
        gateway.lifecycle_claimed_at = None
        gateway.lifecycle_claim_expires_at = None

    def _owns_lifecycle_claim(self, db: Session, gateway_id: str) -> bool:
        """Return whether current instance still owns gateway lifecycle claim."""
        claimed_by = db.execute(select(DbGateway.lifecycle_claimed_by).where(DbGateway.id == gateway_id)).scalar_one_or_none()
        return claimed_by == self._instance_id

    def _finalize_pending_gateway_success(self, db: Session, gateway: DbGateway, capabilities: Dict[str, Any], upstream_instructions: Optional[str] = None) -> bool:
        """Persist pending->active only if row is still pending and claimed here."""
        result = db.execute(
            update(DbGateway)
            .where(DbGateway.id == gateway.id)
            .where(DbGateway.status == "pending")
            .where(DbGateway.lifecycle_claimed_by == self._instance_id)
            .values(
                capabilities=capabilities,
                upstream_instructions=upstream_instructions,
                status="active",
                status_message=None,
                registration_attempts=0,
                next_retry_at=None,
                last_error=None,
                lifecycle_claimed_by=None,
                lifecycle_claimed_at=None,
                lifecycle_claim_expires_at=None,
                reachable=True,
                last_seen=datetime.now(timezone.utc),
            )
        )
        return bool(result.rowcount)

    def _finalize_pending_gateway_failure(self, db: Session, gateway: DbGateway, sanitized_error: str, registration_attempts: int) -> bool:
        """Persist pending retry metadata only if row is still pending and claimed here."""
        retry_delay_seconds = self._calculate_gateway_retry_backoff(registration_attempts)
        result = db.execute(
            update(DbGateway)
            .where(DbGateway.id == gateway.id)
            .where(DbGateway.status == "pending")
            .where(DbGateway.lifecycle_claimed_by == self._instance_id)
            .values(
                status="pending",
                reachable=False,
                registration_attempts=registration_attempts,
                next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=retry_delay_seconds),
                last_error=sanitized_error,
                status_message=sanitized_error,
                lifecycle_claimed_by=None,
                lifecycle_claimed_at=None,
                lifecycle_claim_expires_at=None,
            )
        )
        return bool(result.rowcount)

    async def _process_pending_gateway(self, db: Session, gateway: DbGateway) -> None:
        """Initialize one claimed pending gateway and finalize with claim check.

        Remote MCP init runs before final writes. Success/failure clears the
        claim only if this instance still owns it; delete-wins races roll back.
        """
        if getattr(gateway, "lifecycle_claimed_by", self._instance_id) not in {None, self._instance_id}:
            return
        try:
            connection_material = await self._prepare_gateway_connection_material(
                gateway.url,
                auth_type=gateway.auth_type,
                auth_query_params=gateway.auth_query_params,
                client_cert=getattr(gateway, "client_cert", None),
                client_key=getattr(gateway, "client_key", None),
                decrypt_client_key=True,
                log_context="gateway lifecycle worker",
            )

            capabilities, tools, resources, prompts, _, instructions = await self._initialize_gateway_with_timeout(
                url=connection_material.url,
                authentication=gateway.auth_value,
                transport=gateway.transport,
                auth_type=gateway.auth_type,
                oauth_config=gateway.oauth_config,
                ca_certificate=gateway.ca_certificate,
                auth_query_params=connection_material.auth_query_params_decrypted,
                client_cert=connection_material.client_cert,
                client_key=connection_material.client_key,
                initialize_timeout=settings.gateway_async_lifecycle_attempt_timeout,
                gateway_id=gateway.id,
                sigv4_config=getattr(gateway, "sigv4_config", None),
            )

            created_via = "update" if gateway.tools or gateway.resources or gateway.prompts else "federation"
            catalog_sync = self._sync_gateway_catalog(
                db,
                gateway=gateway,
                tools=tools,
                resources=resources,
                prompts=prompts,
                created_via=created_via,
            )
            self._reconcile_gateway_catalog(
                db,
                gateway=gateway,
                catalog_sync=catalog_sync,
                log_context="gateway lifecycle worker",
                skip_stale_cleanup=self._discovery_result_is_unusable(gateway, tools, resources, prompts),
            )

            if not self._finalize_pending_gateway_success(db, gateway, capabilities, instructions):
                db.rollback()
                return

            register_gateway_capabilities_for_notifications(gateway.id, capabilities)

            db.commit()
            db.refresh(gateway)

            self._active_gateways.add(gateway.url)

            cache = _get_registry_cache()
            await cache.invalidate_gateways()
            await cache.invalidate_tools()
            await cache.invalidate_resources()
            await cache.invalidate_prompts()
            tool_lookup_cache = _get_tool_lookup_cache()
            await tool_lookup_cache.invalidate_gateway(str(gateway.id))

            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await admin_stats_cache.invalidate_tags()
        except Exception as exc:
            sanitized_error = _safe_connection_error_text(exc)
            next_attempt = (gateway.registration_attempts or 0) + 1
            if not self._finalize_pending_gateway_failure(db, gateway, sanitized_error, next_attempt):
                db.rollback()
                return

            db.commit()
            db.refresh(gateway)

    @staticmethod
    def _calculate_gateway_retry_backoff(attempt: int) -> int:
        """Return capped exponential retry delay for pending gateway lifecycle work."""
        normalized_attempt = max(1, int(attempt))
        return min(2 ** (normalized_attempt - 1), 300)

    async def _process_deleting_gateway(self, db: Session, gateway: DbGateway) -> None:
        """Hard-delete one claimed deleting gateway with ownership check."""
        if getattr(gateway, "lifecycle_claimed_by", self._instance_id) not in {None, self._instance_id}:
            return
        gateway_info = {"id": gateway.id, "name": gateway.name, "url": gateway.url}
        gateway_name = gateway.name
        gateway_team_id = gateway.team_id
        gateway_url = gateway.url

        if not self._owns_lifecycle_claim(db, str(gateway.id)):
            db.rollback()
            return

        self._hard_delete_gateway(db, gateway)
        db.commit()

        await self._finalize_gateway_deletion(
            gateway_id=str(gateway.id),
            gateway_info=gateway_info,
            gateway_name=gateway_name,
            gateway_team_id=gateway_team_id,
            gateway_url=gateway_url,
            user_email=None,
        )

    async def _handle_gateway_failure(self, gateway: DbGateway, error: Optional[BaseException] = None, auth_query_params: Optional[Dict[str, str]] = None) -> None:
        """Tracks and handles gateway failures during health checks.
        If the failure count exceeds the threshold, the gateway is deactivated.

        Args:
            gateway: The gateway object that failed its health check.
            error: The health-check failure. It is sanitized before persistence.
            auth_query_params: Decrypted query-auth params used for sanitizing
                embedded URLs. Falls back to the gateway's stored params when
                absent (redaction is name-based, so both redact identically;
                the explicit dict keeps the plaintext material visible at the
                call site instead of reaching back to the encrypted column).

        Returns:
            None

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> service = GatewayService()
            >>> gateway = type('Gateway', (), {
            ...     'id': 'gw1', 'name': 'test_gw', 'enabled': True, 'reachable': True
            ... })()
            >>> service._gateway_failure_counts = {}
            >>> import asyncio
            >>> # Test failure counting
            >>> asyncio.run(service._handle_gateway_failure(gateway))  # doctest: +ELLIPSIS
            >>> service._gateway_failure_counts['gw1'] >= 1
            True

            >>> # Test disabled gateway (no action)
            >>> gateway.enabled = False
            >>> old_count = service._gateway_failure_counts.get('gw1', 0)
            >>> asyncio.run(service._handle_gateway_failure(gateway))  # doctest: +ELLIPSIS
            >>> service._gateway_failure_counts.get('gw1', 0) == old_count
            True
        """
        if GW_FAILURE_THRESHOLD == -1:
            return  # Gateway failure action disabled

        if not gateway.enabled:
            return  # No action needed for inactive gateways

        if not gateway.reachable:
            return  # No action needed for unreachable gateways

        count = self._gateway_failure_counts.get(gateway.id, 0) + 1
        self._gateway_failure_counts[gateway.id] = count

        logger.warning("Gateway %s failed health check %s time(s).", SecurityValidator.sanitize_log_message(gateway.name), count)

        if count >= GW_FAILURE_THRESHOLD:
            logger.error("Gateway %s failed %s times. Deactivating...", SecurityValidator.sanitize_log_message(gateway.name), GW_FAILURE_THRESHOLD)
            sanitized_error = _safe_connection_error_text(error) if error is not None else "Unknown health-check failure"
            if error is not None:
                logger.error(
                    "Gateway %s health-check error: %s",
                    SecurityValidator.sanitize_log_message(gateway.name),
                    _safe_log_exception_text(error, auth_query_params or getattr(gateway, "auth_query_params", None)),
                )
            # Reset before the DB call: if set_gateway_state raises, a stale
            # count would retry the deactivation (and its audit entry) forever.
            self._gateway_failure_counts[gateway.id] = 0
            with cast(Any, SessionLocal)() as db:
                await self.set_gateway_state(db, gateway.id, activate=True, reachable=False, only_update_reachable=True, last_error=sanitized_error)

    async def check_health_of_gateways(self, gateways: List[DbGateway], user_email: Optional[str] = None, *, cycle_started_at: Optional[datetime] = None) -> bool:
        """Check health of a batch of gateways.

        Performs an asynchronous health-check for each gateway in `gateways` using
        an Async HTTP client. The function handles different authentication
        modes (OAuth client_credentials and authorization_code, and non-OAuth
        auth headers). When a gateway uses the authorization_code flow, the
        optional `user_email` is used to look up stored user tokens with
        fresh_db_session(). On individual failures the service will record the
        failure and call internal failure handling which may mark a gateway
        unreachable or deactivate it after repeated failures. If a previously
        unreachable gateway becomes healthy again the service will attempt to
        update its reachable status.

        NOTE: This method intentionally does NOT take a db parameter.
        DB access uses fresh_db_session() only when needed, avoiding holding
        connections during HTTP calls to MCP servers.

        Args:
            gateways: List of DbGateway objects to check.
            user_email: Optional MCP gateway user email used to retrieve
                stored OAuth tokens for gateways using the
                "authorization_code" grant type. If not provided, authorization
                code flows that require a user token will be treated as failed.
            cycle_started_at: Timestamp of the health-check cycle that triggered
                this batch. Forwarded to each per-gateway check so the refresh
                throttle and last_refresh_at write use the same clock value.

        Returns:
            bool: True when the health-check batch completes. This return
            value indicates completion of the checks, not that every gateway
            was healthy. Individual gateway failures are handled internally
            (via _handle_gateway_failure and status updates).

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import MagicMock
            >>> service = GatewayService()
            >>> gateways = [MagicMock()]
            >>> gateways[0].ca_certificate = None
            >>> import asyncio
            >>> result = asyncio.run(service.check_health_of_gateways(gateways))
            >>> isinstance(result, bool)
            True

            >>> # Test empty gateway list
            >>> empty_result = asyncio.run(service.check_health_of_gateways([]))
            >>> empty_result
            True

            >>> # Test multiple gateways (basic smoke)
            >>> multiple_gateways = [MagicMock(), MagicMock(), MagicMock()]
            >>> for i, gw in enumerate(multiple_gateways):
            ...     gw.name = f"gateway_{i}"
            ...     gw.url = f"http://gateway{i}.example.com"
            ...     gw.transport = "SSE"
            ...     gw.enabled = True
            ...     gw.reachable = True
            ...     gw.auth_value = {}
            ...     gw.ca_certificate = None
            >>> multi_result = asyncio.run(service.check_health_of_gateways(multiple_gateways))
            >>> isinstance(multi_result, bool)
            True
        """
        start_time = time.monotonic()
        concurrency_limit = min(settings.max_concurrent_health_checks, max(10, os.cpu_count() * 5))  # adaptive concurrency
        semaphore = asyncio.Semaphore(concurrency_limit)

        async def limited_check(gateway: DbGateway):
            """
            Checks the health of a single gateway while respecting a concurrency limit.

            This function checks the health of the given database gateway, ensuring that
            the number of concurrent checks does not exceed a predefined limit. The check
            is performed asynchronously and uses a semaphore to manage concurrency.

            Args:
                gateway (DbGateway): The database gateway whose health is to be checked.

            Raises:
                Any exceptions raised during the health check will be propagated to the caller.
            """
            async with semaphore:
                check_started = time.monotonic()
                outcome = "completed"
                try:
                    await asyncio.wait_for(
                        self._check_single_gateway_health(gateway, user_email, cycle_started_at=cycle_started_at),
                        timeout=settings.gateway_health_check_timeout,
                    )
                except asyncio.TimeoutError:
                    outcome = "timeout"
                    logger.warning("Gateway %s health check timed out after %ss", getattr(gateway, "name", "unknown"), settings.gateway_health_check_timeout)
                    # Treat timeout as a failed health check
                    await self._handle_gateway_failure(gateway, error=asyncio.TimeoutError(f"health check timed out after {settings.gateway_health_check_timeout}s"))
                except Exception:
                    outcome = "error"
                    raise
                finally:
                    gateway_health_checks_total.labels(outcome=outcome).inc()
                    gateway_health_check_duration_seconds.labels(outcome=outcome).observe(time.monotonic() - check_started)

        # Create trace span for health check batch
        with create_span("gateway.health_check_batch", {"gateway.count": len(gateways), "check.type": "health"}) as batch_span:
            # Chunk processing to avoid overload
            if not gateways:
                gateway_health_check_batch_duration_seconds.observe(time.monotonic() - start_time)
                return True
            chunk_size = concurrency_limit
            for i in range(0, len(gateways), chunk_size):
                # batch will be a sublist of gateways from index i to i + chunk_size
                batch = gateways[i : i + chunk_size]

                # Each task is a health check for a gateway in the batch, excluding those with auth_type == "one_time_auth"
                tasks = [limited_check(gw) for gw in batch if gw.auth_type != "one_time_auth"]

                # Execute all health checks concurrently
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.sleep(0.05)  # small pause prevents network saturation

            elapsed = time.monotonic() - start_time
            gateway_health_check_batch_duration_seconds.observe(elapsed)

            if batch_span:
                set_span_attribute(batch_span, "check.duration_ms", int(elapsed * 1000))
                set_span_attribute(batch_span, "check.completed", True)

            logger.debug("Health check batch completed for %s gateways in %.2fs", len(gateways), elapsed)

        return True

    async def _mark_gateway_reachable(self, gateway_id: str, gateway_name: str, gateway_enabled: bool, gateway_reachable: bool, *, reactivation_reason: str = "healthy") -> None:
        """Reactivate a previously-unreachable gateway and update its last_seen timestamp.

        Extracted to avoid duplicating the same pattern in the success path and the
        401/403-as-healthy path of ``_check_single_gateway_health``.

        Args:
            gateway_id: Gateway DB identifier.
            gateway_name: Human-readable name used in log messages.
            gateway_enabled: Whether the gateway is currently enabled.
            gateway_reachable: Whether the gateway is currently marked reachable.
            reactivation_reason: Short label included in the reactivation log line.
        """
        if gateway_enabled and not gateway_reachable:
            logger.info("Reactivating gateway: %s, as it is %s", gateway_name, reactivation_reason)
            try:
                with cast(Any, SessionLocal)() as status_db:
                    await self.set_gateway_state(status_db, gateway_id, activate=True, reachable=True, only_update_reachable=True)
            except GatewayToolNameConflictError:
                await self._recover_gateway_reachability_after_catalog_conflict(gateway_id, gateway_name)

        try:
            with fresh_db_session() as update_db:
                db_gateway = update_db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
                if db_gateway:
                    db_gateway.last_seen = datetime.now(timezone.utc)
                    # Only clear the outage reason for enabled gateways. Disabled
                    # gateways are still probed (include_inactive=True), and a
                    # successful probe must not silently wipe why the operator
                    # sees the gateway as down (its recorded outage reason).
                    # NOTE: read enabled from the freshly-loaded row, not the
                    # gateway_enabled snapshot captured before the probe, which
                    # can be stale if the gateway was disabled mid-probe.
                    if db_gateway.enabled:
                        db_gateway.last_error = None
                    update_db.commit()
        except Exception as update_error:
            logger.warning("Failed to update last_seen for gateway %s: %s", gateway_name, update_error)

    async def _recover_gateway_reachability_after_catalog_conflict(self, gateway_id: str, gateway_name: str) -> None:
        """Restore reachability after health recovery rejects a conflicting catalog refresh.

        Args:
            gateway_id: Gateway DB identifier.
            gateway_name: Human-readable gateway name for logs.
        """
        now = datetime.now(timezone.utc)
        with cast(Any, SessionLocal)() as recovery_db:
            gateway = get_for_update(recovery_db, DbGateway, gateway_id)
            if gateway is None or not gateway.enabled:
                recovery_db.rollback()
                return
            gateway.reachable = True
            gateway.last_seen = now
            gateway.last_error = None
            gateway.updated_at = now
            recovery_db.execute(update(DbTool).where(DbTool.gateway_id == gateway_id).where(DbTool.reachable.is_(False)).values(reachable=True, updated_at=now))
            recovery_db.commit()
            self._active_gateways.add(gateway.url)

        cache = _get_registry_cache()
        await cache.invalidate_gateways()
        await cache.invalidate_tools()
        tool_lookup_cache = _get_tool_lookup_cache()
        await tool_lookup_cache.invalidate_gateway(str(gateway_id))
        logger.warning("Gateway %s recovered, but catalog refresh was rejected because of a tool-name collision", SecurityValidator.sanitize_log_message(gateway_name))

    async def _check_single_gateway_health(self, gateway: DbGateway, user_email: Optional[str] = None, *, cycle_started_at: Optional[datetime] = None) -> None:
        """Check health of a single gateway.

        NOTE: This method intentionally does NOT take a db parameter.
        DB access uses fresh_db_session() only when needed, avoiding holding
        connections during HTTP calls to MCP servers.

        Args:
            gateway: Gateway to check (may be detached from session)
            user_email: Optional user email for OAuth token lookup
            cycle_started_at: Cycle timestamp forwarded from the maintenance loop; used as the
                reference point for the refresh throttle and last_refresh_at to keep both
                sides of the comparison on the same clock.
        """
        if gateway_requires_credentials(gateway):
            return
        # Extract gateway data upfront (gateway may be detached from session)
        gateway_id = gateway.id
        gateway_name = gateway.name
        gateway_url = gateway.url
        gateway_transport = gateway.transport
        gateway_enabled = gateway.enabled
        gateway_reachable = gateway.reachable
        gateway_ca_certificate = gateway.ca_certificate
        gateway_ca_certificate_sig = gateway.ca_certificate_sig
        gateway_auth_type = gateway.auth_type
        gateway_oauth_config = gateway.oauth_config
        gateway_auth_value = gateway.auth_value
        gateway_auth_query_params = gateway.auth_query_params
        gateway_sigv4_config = getattr(gateway, "sigv4_config", None)
        health_client_cert = getattr(gateway, "client_cert", None)
        health_client_key = getattr(gateway, "client_key", None)

        # Handle query_param auth - decrypt and apply to URL for health check
        auth_query_params_decrypted: Optional[Dict[str, str]] = None
        # Preserve the base URL (without auth query params) for classification lookups.
        # Classification uses Gateway.url from the DB, so poll-state keys must match.
        gateway_base_url = gateway_url
        if gateway_auth_type == "query_param" and gateway_auth_query_params:
            auth_query_params_decrypted = {}
            for param_key, encrypted_value in gateway_auth_query_params.items():
                if encrypted_value:
                    try:
                        decrypted = decode_auth(encrypted_value)
                        auth_query_params_decrypted[param_key] = decrypted.get(param_key, "")
                    except Exception:
                        logger.debug("Failed to decrypt query param '%s' for health check", param_key)
            if auth_query_params_decrypted:
                gateway_url = apply_query_param_auth(gateway_url, auth_query_params_decrypted)

        # Sanitize URL for logging/telemetry (redacts sensitive query params)
        gateway_url_sanitized = sanitize_url_for_logging(gateway_url, auth_query_params_decrypted)

        # NOTE: Health checks always run regardless of hot/cold classification.
        # Classification only gates auto-refresh (tool discovery), not health monitoring.
        # Skipping health checks would blind the gateway to outages on cold servers.

        # Create span for individual gateway health check
        with create_span(
            "gateway.health_check",
            {
                "gateway.name": gateway_name,
                "gateway.id": str(gateway_id),
                "gateway.url": gateway_url_sanitized,
                "gateway.transport": gateway_transport,
                "gateway.enabled": gateway_enabled,
                "http.method": "GET",
                "http.url": gateway_url_sanitized,
            },
        ) as span:
            valid = False
            if gateway_ca_certificate:
                if settings.enable_ed25519_signing:
                    public_key_pem = settings.ed25519_public_key
                    valid = validate_signature(gateway_ca_certificate.encode(), gateway_ca_certificate_sig, public_key_pem)
                else:
                    valid = True

            # Decrypt client_key for health check mTLS
            _hc_client_key = health_client_key
            if _hc_client_key:
                try:
                    _enc = get_encryption_service(settings.auth_encryption_secret)
                    _hc_client_key = _enc.decrypt_secret_or_plaintext(_hc_client_key)
                except Exception:
                    logger.debug("client_key decryption skipped during health check")

            try:
                ssl_context = build_client_ssl_context(gateway_url, gateway_ca_certificate, client_cert=health_client_cert, client_key=_hc_client_key, ca_signature_valid=valid)
            except (OSError, ValueError):
                error = GatewayCredentialError("The gateway TLS configuration could not be loaded")
                if span:
                    set_span_attribute(span, "health.status", "unhealthy")
                    set_span_error(span, error)
                await self._handle_gateway_failure(gateway, error=error, auth_query_params=auth_query_params_decrypted)
                return

            def get_httpx_client_factory(
                headers: dict[str, str] | None = None,
                timeout: httpx2.Timeout | None = None,
                auth: httpx2.Auth | None = None,
            ) -> httpx2.AsyncClient:
                """Factory function to create httpx2.AsyncClient with optional CA certificate.

                Args:
                    headers: Optional headers for the client
                    timeout: Optional timeout for the client
                    auth: Optional auth for the client

                Returns:
                    httpx2.AsyncClient: Configured HTTPX async client
                """
                return httpx2.AsyncClient(
                    follow_redirects=False,
                    headers=headers,
                    timeout=timeout if timeout else get_httpx2_timeout(),
                    auth=auth,
                    **pinned_target.client_kwargs(
                        verify=ssl_context if ssl_context else get_default_verify(),
                        limits=httpx2.Limits(
                            max_connections=settings.httpx_max_connections,
                            max_keepalive_connections=settings.httpx_max_keepalive_connections,
                            keepalive_expiry=settings.httpx_keepalive_expiry,
                        ),
                    ),
                )

            # Use isolated client for gateway health checks (each gateway may have custom CA cert)
            # Use admin timeout for health checks (fail fast, don't wait 120s for slow upstreams)
            # Pass ssl_context if present, otherwise let get_isolated_http_client use skip_ssl_verify setting
            async with get_isolated_http_client(timeout=settings.httpx_admin_read_timeout, verify=ssl_context, follow_redirects=False) as client:
                logger.debug("Checking health of gateway: %s (%s)", gateway_name, gateway_url_sanitized)
                try:
                    # Handle different authentication types
                    headers = {}

                    if gateway_auth_type == "oauth" and gateway_oauth_config:
                        grant_type = gateway_oauth_config.get("grant_type", "client_credentials")

                        if grant_type == "authorization_code":
                            # For Authorization Code flow, try to get stored tokens
                            # Health checks verify service reachability, not token ownership.
                            # Missing tokens are expected for authorization_code gateways where
                            # the platform admin has not authorized. We skip authentication
                            # and proceed with an unauthenticated probe. 401/403 responses
                            # are treated as "gateway reachable" (handled below in exception logic).
                            try:
                                # First-Party
                                from mcpgateway.services.token_storage_service import build_token_user_context, TokenStorageService  # pylint: disable=import-outside-toplevel

                                # Get user-specific OAuth token only if user_email is provided
                                if user_email:
                                    # SECURITY: Health checks run in background without a request-scoped
                                    # token. Use None (shared path) as the team scope — this is the
                                    # correct fallback for background processes per AGENTS.md Layer 1
                                    # invariant. Do NOT query EmailTeamMember here.
                                    #
                                    # Known limitation: team-scoped Vault tokens stored under a team
                                    # path (e.g. engineering/…) will not be found by this lookup
                                    # because background health checks have no JWT to derive the team
                                    # from. The health check gracefully degrades to an unauthenticated
                                    # probe in that case — no credential is leaked and no hard failure
                                    # occurs. Full fix (jwt_teams_claim threading) is deferred.
                                    with fresh_db_session() as token_db:
                                        user_context = build_token_user_context(token_db, user_email, None)
                                        token_storage = TokenStorageService(token_db, user_context=user_context)
                                        access_token = await token_storage.get_user_token(gateway_id, user_email)

                                    if access_token:
                                        headers["Authorization"] = f"Bearer {access_token}"
                                        logger.debug("Using stored OAuth token for health check of gateway %s", gateway_name)
                                    else:
                                        logger.debug("No stored OAuth token for user %s on gateway %s, proceeding with unauthenticated health check", user_email, gateway_name)
                                else:
                                    logger.debug("No user_email provided for authorization_code gateway %s, proceeding with unauthenticated health check", gateway_name)
                            except Exception as e:
                                logger.warning("Failed to obtain stored OAuth token for gateway %s, proceeding with unauthenticated health check: %s", gateway_name, e)
                        elif grant_type == "token-exchange":
                            try:
                                discovery_header = await self._resolve_discovery_header(
                                    gateway_oauth_config,
                                    gateway_id=gateway_id,
                                    gateway_name=gateway_name,
                                    ca_certificate=gateway.ca_certificate,
                                    client_cert=gateway.client_cert,
                                    client_key=_hc_client_key,
                                )
                            except Exception as e:
                                if span:
                                    set_span_attribute(span, "health.status", "unhealthy")
                                    set_span_error(span, e)
                                await self._handle_gateway_failure(gateway, error=e, auth_query_params=auth_query_params_decrypted)
                                return
                            if discovery_header is None:
                                # Without a discovery credential, the per-user subject token is the only
                                # credential, and a periodic check has none. Skip rather than fail:
                                # failing would mark every such gateway permanently unreachable.
                                logger.debug("Gateway %s uses token-exchange grant without a discovery credential; skipping health-check probe", gateway_name)
                                if span:
                                    set_span_attribute(span, "health.status", "skipped")
                                return
                            headers.update(discovery_header)
                        else:
                            # For Client Credentials flow, get token directly
                            try:
                                access_token = await self.oauth_manager.get_access_token(
                                    gateway_oauth_config, ca_certificate=gateway.ca_certificate, client_cert=gateway.client_cert, client_key=_hc_client_key
                                )
                                headers["Authorization"] = f"Bearer {access_token}"
                            except Exception as e:
                                if span:
                                    set_span_attribute(span, "health.status", "unhealthy")
                                    set_span_error(span, e)
                                await self._handle_gateway_failure(gateway, error=e, auth_query_params=auth_query_params_decrypted)
                                return
                    else:
                        # Handle non-OAuth authentication (existing logic)
                        auth_data = gateway_auth_value or {}
                        if isinstance(auth_data, str):
                            headers = decode_auth(auth_data)
                        elif isinstance(auth_data, dict):
                            headers = {str(k): str(v) for k, v in auth_data.items()}
                        else:
                            headers = {}

                    if headers:
                        # Strip invisible Unicode format characters left over in a credential
                        # stored before this validation existed, so this gateway's health
                        # checks self-heal without requiring a manual re-save.
                        headers = {k: SecurityValidator.sanitize_credential_value(v) for k, v in headers.items()}

                    try:
                        pinned_target = await resolve_pinned_target(gateway_base_url, "Gateway URL")
                    except ValueError as pin_exc:
                        if span:
                            set_span_attribute(span, "health.status", "unhealthy")
                            set_span_error(span, pin_exc)
                        await self._handle_gateway_failure(gateway, error=pin_exc, auth_query_params=auth_query_params_decrypted)
                        return

                    # SigV4 signs each probe afresh, so a long-lived health loop never reuses a stale signature
                    health_sigv4_auth = None
                    health_sigv4_mcp_auth = None
                    if gateway_auth_type == "sigv4":
                        try:
                            health_sigv4_auth = build_stored_sigv4_httpx_auth(gateway_sigv4_config)
                            health_sigv4_mcp_auth = build_stored_sigv4_auth(gateway_sigv4_config)
                        except SigV4ConfigError as sigv4_exc:
                            if span:
                                set_span_attribute(span, "health.status", "unhealthy")
                                set_span_error(span, sigv4_exc)
                            await self._handle_gateway_failure(gateway, error=GatewayCredentialError("Stored SigV4 credentials could not be loaded"), auth_query_params=auth_query_params_decrypted)
                            return

                    # Perform the GET and raise on 4xx/5xx
                    if (gateway_transport).lower() == "sse":
                        timeout = httpx.Timeout(settings.health_check_timeout)
                        async with pinned_target.stream_async(
                            client,
                            "GET",
                            gateway_url,
                            headers=headers,
                            timeout=timeout,
                            auth=health_sigv4_auth if health_sigv4_auth is not None else httpx.USE_CLIENT_DEFAULT,
                        ) as response:
                            # This will raise immediately if status is 3xx/4xx/5xx
                            response.raise_for_status()
                            if span:
                                set_span_attribute(span, "http.status_code", response.status_code)
                    elif (gateway_transport).lower() == "streamablehttp":
                        # Health checks are system operations with no downstream MCP session,
                        # so they don't go through the UpstreamSessionRegistry (which requires
                        # a downstream session id). A fresh per-call session suffices — the
                        # probe is cheap and verifies that an initialize round-trip works.
                        async with mcp_proxy_client(
                            url=gateway_url,
                            headers=headers,
                            timeout=settings.health_check_timeout,
                            httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, health_sigv4_mcp_auth),
                            pinned_target=pinned_target,
                        ) as client:
                            pass  # Client auto-initializes on first RPC call (health check only does initialize)

                    # Reset failure counter on any successful health check
                    self._gateway_failure_counts[gateway_id] = 0

                    # Reactivate / update last_seen (success path)
                    await self._mark_gateway_reachable(gateway_id, gateway_name, gateway_enabled, gateway_reachable)

                    # Auto-refresh tools/resources/prompts if enabled
                    should_auto_refresh = False
                    if settings.auto_refresh_servers:
                        # Hot/cold classification: Check if this server should have tools refreshed now
                        if self._classification_service:
                            try:
                                should_auto_refresh = await self._classification_service.should_poll_server(gateway_base_url, "tool_discovery", gateway_id=str(gateway_id))
                                if not should_auto_refresh:
                                    logger.debug(f"Skipping auto-refresh for {SecurityValidator.sanitize_log_message(gateway_name)}: not yet due based on hot/cold classification")
                            except Exception as e:
                                # Fail open: proceed with auto-refresh if classification check fails
                                logger.warning("Classification check failed for %s, proceeding with auto-refresh (fail-open): %s", SecurityValidator.sanitize_log_message(gateway_name), e)
                                should_auto_refresh = True
                        else:
                            should_auto_refresh = True

                    if should_auto_refresh and self._skip_auto_refresh_without_user_token(gateway_id, gateway_name, gateway_auth_type, gateway_oauth_config, headers):
                        should_auto_refresh = False

                    if should_auto_refresh:
                        try:
                            # Throttling: Check if refresh is needed based on last_refresh_at
                            refresh_needed = True
                            if gateway.last_refresh_at:
                                # Default to config value if configured interval is missing

                                last_refresh = gateway.last_refresh_at
                                if last_refresh.tzinfo is None:
                                    last_refresh = last_refresh.replace(tzinfo=timezone.utc)

                                # Use per-gateway interval if set, otherwise fall back to global default
                                refresh_interval = getattr(settings, "gateway_auto_refresh_interval", 300)
                                if gateway.refresh_interval_seconds is not None:
                                    refresh_interval = gateway.refresh_interval_seconds

                                # Use cycle_started_at so the throttle comparison matches the last_refresh_at write below.
                                ref_now = cycle_started_at if cycle_started_at is not None else datetime.now(timezone.utc)
                                time_since_refresh = (ref_now - last_refresh).total_seconds()

                                # Ticks last at least (1 - HEALTH_LOOP_JITTER_FRACTION) of the interval, so this keeps a refresh from slipping a tick later.
                                if time_since_refresh < refresh_interval * (1 - HEALTH_LOOP_JITTER_FRACTION):
                                    refresh_needed = False
                                    logger.debug("Skipping auto-refresh for %s: last refreshed %ss ago", gateway_name, int(time_since_refresh))

                            retry_at = self._refresh_failures.get(str(gateway_id), (0, 0.0))[1]
                            if refresh_needed and time.monotonic() < retry_at:
                                refresh_needed = False
                                logger.debug("Skipping auto-refresh for %s: backing off after a failed refresh", gateway_name)

                            if refresh_needed:
                                # Locking: Try to acquire lock to avoid conflict with manual refresh
                                lock = self._get_refresh_lock(gateway_id)
                                if not lock.locked():
                                    # Acquire lock to prevent concurrent manual refresh
                                    async with lock:
                                        refresh_result = await self._refresh_gateway_tools_resources_prompts(
                                            gateway_id=gateway_id,
                                            user_email=user_email,
                                            created_via="health_check",
                                            pre_auth_headers=headers if headers else None,
                                            gateway=gateway,
                                            cycle_started_at=cycle_started_at,
                                        )
                                        self._record_auto_refresh_outcome(str(gateway_id), refresh_result, gateway.refresh_interval_seconds)
                                        # mark_poll_completed is called inside _refresh_gateway_tools_resources_prompts
                                else:
                                    logger.debug("Skipping auto-refresh for %s: lock held (likely manual refresh in progress)", gateway_name)
                        except Exception as refresh_error:
                            logger.warning("Failed to refresh tools for gateway %s: %s", gateway_name, refresh_error)

                    if span:
                        set_span_attribute(span, "health.status", "healthy")
                        set_span_attribute(span, "success", True)

                except Exception as e:
                    # Distinguish between auth failures (gateway reachable but unauthorized)
                    # and genuine connectivity failures (gateway unreachable).
                    #
                    # For SSE transport, httpx raises httpx.HTTPStatusError directly and
                    # e.response.status_code is accessible.
                    #
                    # For streamablehttp transport, mcp 2.x does not raise on a non-2xx
                    # handshake response; mcp_proxy_client re-surfaces the recorded status
                    # as httpx2.HTTPStatusError (see ErrorResponseHook). Transport task
                    # groups may still wrap it in a BaseExceptionGroup, so unwrap one level
                    # before inspecting it.
                    is_auth_failure = False
                    is_authorization_code = gateway_oauth_config is not None and gateway_oauth_config.get("grant_type") == "authorization_code"

                    # Unwrap BaseExceptionGroup to find the root httpx error
                    exc_to_inspect: BaseException = e
                    if isinstance(e, BaseExceptionGroup) and e.exceptions:  # pylint: disable=no-member
                        exc_to_inspect = e.exceptions[0]  # pylint: disable=no-member

                    if is_authorization_code and hasattr(exc_to_inspect, "response") and hasattr(exc_to_inspect.response, "status_code"):  # pylint: disable=no-member
                        status_code = exc_to_inspect.response.status_code  # pylint: disable=no-member
                        if status_code in (401, 403):
                            is_auth_failure = True
                            logger.debug(
                                "Health check received %s for gateway %s - gateway is reachable but lacks valid credentials (expected for authorization_code without user tokens)",
                                status_code,
                                gateway_name,
                            )
                            if span:
                                set_span_attribute(span, "health.status", "healthy")
                                set_span_attribute(span, "http.status_code", status_code)
                                set_span_attribute(span, "auth.status", "unauthorized")
                                set_span_attribute(span, "success", True)

                            # Reactivate / update last_seen (auth-challenge path)
                            await self._mark_gateway_reachable(
                                gateway_id,
                                gateway_name,
                                gateway_enabled,
                                gateway_reachable,
                                reactivation_reason=f"reachable (received {status_code} auth challenge)",
                            )

                            # Auth-failure handling complete — return without marking the
                            # gateway unhealthy.  Explicit return here prevents any future
                            # code added below this block from running against an
                            # unauthenticated / token-less session.
                            return

                    if not is_auth_failure:
                        # Genuine connectivity failure - mark gateway unhealthy
                        if span:
                            set_span_attribute(span, "health.status", "unhealthy")
                            set_span_error(span, e)

                        # Set the logger as debug as this check happens for each interval
                        safe_error = _safe_log_exception_text(exc_to_inspect, auth_query_params_decrypted or gateway_auth_query_params)
                        logger.debug("Health check failed for gateway %s: %s", gateway_name, safe_error)
                        await self._handle_gateway_failure(gateway, error=exc_to_inspect, auth_query_params=auth_query_params_decrypted)

    async def aggregate_capabilities(self, db: Session) -> Dict[str, Any]:
        """
        Aggregate capabilities across all gateways.

        Args:
            db: Database session

        Returns:
            Dictionary of aggregated capabilities

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import MagicMock
            >>> service = GatewayService()
            >>> db = MagicMock()
            >>> gateway_mock = MagicMock()
            >>> gateway_mock.capabilities = {"tools": {"listChanged": True}, "custom": {"feature": True}}
            >>> db.execute.return_value.scalars.return_value.all.return_value = [gateway_mock]
            >>> import asyncio
            >>> result = asyncio.run(service.aggregate_capabilities(db))
            >>> isinstance(result, dict)
            True
            >>> 'prompts' in result
            True
            >>> 'resources' in result
            True
            >>> 'tools' in result
            True
            >>> 'logging' in result
            True
            >>> result['prompts']['listChanged']
            True
            >>> result['resources']['subscribe']
            True
            >>> result['resources']['listChanged']
            True
            >>> result['tools']['listChanged']
            True
            >>> isinstance(result['logging'], dict)
            True

            >>> # Test with no gateways
            >>> db.execute.return_value.scalars.return_value.all.return_value = []
            >>> empty_result = asyncio.run(service.aggregate_capabilities(db))
            >>> isinstance(empty_result, dict)
            True
            >>> 'tools' in empty_result
            True

            >>> # Test capability merging
            >>> gateway1 = MagicMock()
            >>> gateway1.capabilities = {"tools": {"feature1": True}}
            >>> gateway2 = MagicMock()
            >>> gateway2.capabilities = {"tools": {"feature2": True}}
            >>> db.execute.return_value.scalars.return_value.all.return_value = [gateway1, gateway2]
            >>> merged_result = asyncio.run(service.aggregate_capabilities(db))
            >>> merged_result['tools']['listChanged']  # Default capability
            True
        """
        capabilities = {
            "prompts": {"listChanged": True},
            "resources": {"subscribe": True, "listChanged": True},
            "tools": {"listChanged": True},
            "logging": {},
        }

        # Get all active gateways
        gateways = db.execute(select(DbGateway).where(DbGateway.enabled)).scalars().all()

        # Combine capabilities
        for gateway in gateways:
            if gateway.capabilities:
                for key, value in gateway.capabilities.items():
                    if key not in capabilities:
                        capabilities[key] = value
                    elif isinstance(value, dict):
                        capabilities[key].update(value)

        return capabilities

    async def subscribe_events(self) -> AsyncGenerator[Dict[str, Any], None]:
        """Subscribe to gateway events.

        Creates a new event queue and subscribes to gateway events. Events are
        yielded as they are published. The subscription is automatically cleaned
        up when the generator is closed or goes out of scope.

        Yields:
            Dict[str, Any]: Gateway event messages with 'type', 'data', and 'timestamp' fields

        Examples:
            >>> service = GatewayService()
            >>> import asyncio
            >>> from unittest.mock import MagicMock
            >>> # Create a mock async generator for the event service
            >>> async def mock_event_gen():
            ...     yield {"type": "test_event", "data": "payload"}
            >>>
            >>> # Mock the event service to return our generator
            >>> service._event_service = MagicMock()
            >>> service._event_service.subscribe_events.return_value = mock_event_gen()
            >>>
            >>> # Test the subscription
            >>> async def test_sub():
            ...     async for event in service.subscribe_events():
            ...         return event
            >>>
            >>> result = asyncio.run(test_sub())
            >>> result
            {'type': 'test_event', 'data': 'payload'}
        """
        async for event in self._event_service.subscribe_events():
            yield event

    async def _initialize_gateway(
        self,
        url: str,
        authentication: Optional[Dict[str, str]] = None,
        transport: str = "SSE",
        auth_type: Optional[str] = None,
        oauth_config: Optional[Dict[str, Any]] = None,
        ca_certificate: Optional[bytes] = None,
        pre_auth_headers: Optional[Dict[str, str]] = None,
        include_resources: bool = True,
        include_prompts: bool = True,
        auth_query_params: Optional[Dict[str, str]] = None,
        oauth_auto_fetch_tool_flag: Optional[bool] = False,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        gateway_id: Optional[str] = None,
        sigv4_config: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], List[ToolCreate], List[ResourceCreate], List[PromptCreate], List[str], Optional[str]]:
        """Initialize connection to a gateway and retrieve its capabilities.

        Connects to an MCP gateway using the specified transport protocol,
        performs the MCP handshake, and retrieves capabilities, tools,
        resources, and prompts from the gateway.

        Args:
            url: Gateway URL to connect to
            authentication: Optional authentication headers for the connection
            transport: Transport protocol - "SSE" or "StreamableHTTP"
            auth_type: Authentication type - "basic", "bearer", "authheaders", "oauth", "query_param" or None
            oauth_config: OAuth configuration if auth_type is "oauth"
            ca_certificate: CA certificate for SSL verification
            pre_auth_headers: Pre-authenticated headers to skip OAuth token fetch (for reuse)
            include_resources: Whether to include resources in the fetch
            include_prompts: Whether to include prompts in the fetch
            auth_query_params: Query param names for URL sanitization in error logs (decrypted values)
            oauth_auto_fetch_tool_flag: Whether to skip the early return for OAuth Authorization Code flow.
                When False (default), auth_code gateways return empty lists immediately (for health checks).
                When True, attempts to connect even for auth_code gateways (for activation after user authorization).
            client_cert: Optional client certificate path or PEM for mTLS
            client_key: Optional client private key path or PEM for mTLS
            gateway_id: Gateway identifier used to cache the token-exchange discovery token,
                or ``None`` before the gateway row exists (registration).
            sigv4_config: Stored (encrypted) SigV4 configuration when auth_type is "sigv4"

        Returns:
            tuple[Dict[str, Any], List[ToolCreate], List[ResourceCreate], List[PromptCreate], List[str], Optional[str]]:
                Capabilities dictionary, list of ToolCreate objects, list of ResourceCreate objects, list of PromptCreate objects,
                validation errors, and the upstream instructions text (None when the upstream server sent none)

        Raises:
            GatewayConnectionError: If connection or initialization fails

        Examples:
            >>> service = GatewayService()
            >>> # Test parameter validation
            >>> import asyncio
            >>> from unittest.mock import AsyncMock
            >>> # Avoid opening a real SSE connection in doctests (it can leak anyio streams on failure paths)
            >>> service.connect_to_sse_server = AsyncMock(side_effect=GatewayConnectionError("boom"))
            >>> async def test_params():
            ...     try:
            ...         await service._initialize_gateway("hello//")
            ...     except Exception as e:
            ...         return isinstance(e, GatewayConnectionError) or "Failed" in str(e)

            >>> asyncio.run(test_params())
            True

            >>> # Test default parameters
            >>> hasattr(service, '_initialize_gateway')
            True
            >>> import inspect
            >>> sig = inspect.signature(service._initialize_gateway)
            >>> sig.parameters['transport'].default
            'SSE'
            >>> sig.parameters['authentication'].default is None
            True
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> asyncio.run(service._http_client.aclose())
        """
        try:
            if authentication is None:
                authentication = {}

            # Use pre-authenticated headers if provided (avoids duplicate OAuth token fetch)
            if pre_auth_headers:
                authentication = pre_auth_headers
            # Handle OAuth authentication
            elif auth_type == "oauth" and oauth_config:
                grant_type = oauth_config.get("grant_type", "client_credentials")

                if grant_type == "authorization_code":
                    if not oauth_auto_fetch_tool_flag:
                        # For Authorization Code flow during health checks, we can't initialize immediately
                        # because we need user consent. Just store the configuration
                        # and let the user complete the OAuth flow later.
                        logger.info("""OAuth Authorization Code flow configured for gateway. User must complete authorization before gateway can be used.""")
                        # Don't try to get access token here - it will be obtained during tool invocation
                        authentication = {}

                        # Skip MCP server connection for Authorization Code flow
                        # Tools will be fetched after OAuth completion
                        return {}, [], [], [], [], None
                    # When flag is True (activation), skip token fetch but try to connect
                    # This allows activation to proceed - actual auth happens during tool invocation
                    logger.debug("OAuth Authorization Code gateway activation - skipping token fetch")
                elif grant_type == "client_credentials":
                    # For Client Credentials flow, we can get the token immediately
                    try:
                        logger.debug("Obtaining OAuth access token for Client Credentials flow")
                        access_token = await self.oauth_manager.get_access_token(oauth_config, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)
                        authentication = {"Authorization": f"Bearer {access_token}"}
                    except Exception as e:
                        logger.error("Failed to obtain OAuth access token: %s", e)
                        raise GatewayConnectionError(f"OAuth authentication failed: {unexpected_error_detail(e)}")
                elif grant_type == "token-exchange":
                    discovery_header = await self._resolve_discovery_header(
                        oauth_config,
                        gateway_id=gateway_id,
                        gateway_name=sanitize_url_for_logging(url, auth_query_params),
                        ca_certificate=ca_certificate,
                        client_cert=client_cert,
                        client_key=client_key,
                    )
                    if discovery_header is None:
                        # Without a discovery credential there is no subject token outside a user
                        # request. Skip the probe and persist an empty catalog, as for
                        # authorization_code; a later authenticated refresh populates it.
                        logger.info("Token-exchange gateway configured for '%s'. Skipping discovery probe; tools will be populated on a later authenticated refresh.", url)
                        return {}, [], [], [], [], None
                    authentication = discovery_header

            capabilities = {}
            tools = []
            resources = []
            prompts = []
            validation_errors: list[str] = []
            instructions: Optional[str] = None
            signing_auth = None
            if auth_type == "sigv4":
                try:
                    signing_auth = build_stored_sigv4_auth(sigv4_config)
                except SigV4ConfigError as exc:
                    raise GatewayCredentialError(f"Failed to initialize gateway at {sanitize_url_for_logging(url, auth_query_params)}: invalid SigV4 credentials -- {exc}") from exc
                if signing_auth is None:
                    raise GatewayCredentialError("Failed to initialize gateway: auth_type 'sigv4' requires sigv4_config")
            if auth_type in ("basic", "bearer", "authheaders") and isinstance(authentication, str):
                authentication = decode_auth(authentication)
            if authentication:
                # Strip invisible Unicode format characters left over in a credential stored
                # before this validation existed. If a genuinely non-ASCII character remains,
                # it reaches the HTTP client below and is reported distinctly as
                # GatewayCredentialError rather than a connectivity failure (see except clause).
                authentication = {k: SecurityValidator.sanitize_credential_value(v) for k, v in authentication.items()}
            if transport.lower() == "sse":
                capabilities, tools, resources, prompts, validation_errors, instructions = await self.connect_to_sse_server(
                    url, authentication, ca_certificate, include_prompts, include_resources, auth_query_params, client_cert=client_cert, client_key=client_key, signing_auth=signing_auth
                )
            elif transport.lower() == "streamablehttp":
                capabilities, tools, resources, prompts, validation_errors, instructions = await self.connect_to_streamablehttp_server(
                    url, authentication, ca_certificate, include_prompts, include_resources, auth_query_params, client_cert=client_cert, client_key=client_key, signing_auth=signing_auth
                )
            else:
                sanitized_url = sanitize_url_for_logging(url, auth_query_params)
                raise GatewayConnectionError(f"Unsupported transport '{transport}' for gateway at {sanitized_url}. Supported transports: {', '.join(sorted(GATEWAY_SUPPORTED_TRANSPORTS))}")

            return capabilities, tools, resources, prompts, validation_errors, instructions
        except Exception as e:
            # MCP SDK uses TaskGroup which wraps exceptions in ExceptionGroup
            root_cause = e
            if isinstance(e, BaseExceptionGroup):
                while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:
                    root_cause = root_cause.exceptions[0]
            sanitized_url = sanitize_url_for_logging(url, auth_query_params)

            # If the root cause is already a deliberately-raised GatewayError (e.g. the
            # GatewayCredentialError above, or a GatewayConnectionError from a nested call),
            # re-raise it with its original chain intact instead of double-wrapping.
            if isinstance(root_cause, GatewayError):
                raise root_cause

            sanitized_error = _safe_connection_error_text(root_cause)
            logger.error(
                "Gateway initialization failed for %s: %s",
                sanitized_url,
                _safe_log_exception_text(root_cause, auth_query_params),
                exc_info=not _is_redirect_error(root_cause),
            )

            # A header value that reaches the HTTP client encoding step is either an
            # OAuth-derived value or something else this method didn't sanitize up front.
            # Report it distinctly so it isn't mistaken for a network/connectivity failure.
            if isinstance(root_cause, (UnicodeEncodeError, UnicodeDecodeError)):
                raise GatewayCredentialError(f"Failed to initialize gateway at {sanitized_url}: invalid credential -- {sanitized_error}") from root_cause

            if auth_type == "sigv4" and isinstance(root_cause, (httpx.HTTPStatusError, httpx2.HTTPStatusError)) and root_cause.response.status_code in (401, 403):
                raise GatewayCredentialError(
                    f"Failed to initialize gateway at {sanitized_url}: upstream rejected the SigV4 credentials (HTTP {root_cause.response.status_code}). Verify the access key, secret, region and service."
                ) from root_cause

            raise GatewayConnectionError(f"Failed to initialize gateway at {sanitized_url}: {sanitized_error}", classify_connection_failure(e)) from root_cause

    def _get_gateways(self, include_inactive: bool = True) -> list[DbGateway]:
        """Sync function for database operations (runs in thread).

        Args:
            include_inactive: Whether to include inactive gateways

        Returns:
            List[DbGateway]: List of active gateways

        Examples:
            >>> from unittest.mock import patch, MagicMock
            >>> service = GatewayService()
            >>> with patch('mcpgateway.services.gateway_service.SessionLocal') as mock_session:
            ...     mock_db = MagicMock()
            ...     mock_session.return_value.__enter__.return_value = mock_db
            ...     mock_db.execute.return_value.scalars.return_value.all.return_value = []
            ...     result = service._get_gateways()
            ...     isinstance(result, list)
            True

            >>> # Test include_inactive parameter handling
            >>> with patch('mcpgateway.services.gateway_service.SessionLocal') as mock_session:
            ...     mock_db = MagicMock()
            ...     mock_session.return_value.__enter__.return_value = mock_db
            ...     mock_db.execute.return_value.scalars.return_value.all.return_value = []
            ...     result_active_only = service._get_gateways(include_inactive=False)
            ...     isinstance(result_active_only, list)
            True
        """
        with cast(Any, SessionLocal)() as db:
            if include_inactive:
                return db.execute(select(DbGateway)).scalars().all()
            # Only return active gateways
            return db.execute(select(DbGateway).where(DbGateway.enabled)).scalars().all()

    def get_first_gateway_by_url(self, db: Session, url: str, team_id: Optional[str] = None, include_inactive: bool = False) -> Optional[GatewayRead]:
        """Return the first DbGateway matching the given URL and optional team_id.

        This is a synchronous helper intended for use from request handlers where
        a simple DB lookup is needed. It normalizes the provided URL similar to
        how gateways are stored and matches by the `url` column. If team_id is
        provided, it restricts the search to that team.

        Args:
            db: Database session to use for the query
            url: Gateway base URL to match (will be normalized)
            team_id: Optional team id to restrict search
            include_inactive: Whether to include inactive gateways

        Returns:
            Optional[DbGateway]: First matching gateway or None
        """
        query = select(DbGateway).where(DbGateway.url == url)
        if not include_inactive:
            query = query.where(DbGateway.enabled)
        if team_id:
            query = query.where(DbGateway.team_id == team_id)
        result = db.execute(query).scalars().first()
        # Wrap the DB object in the GatewayRead schema for consistency with
        # other service methods. Return None if no match found.
        if result is None:
            return None
        return self.convert_gateway_to_read(result)

    async def _run_leader_heartbeat(self) -> None:
        """Run leader heartbeat loop with Redis reconnection support.

        Refreshes the leader key TTL every heartbeat interval. Exits and starts
        follower election if leadership is lost or after consecutive failures.
        """
        consecutive_failures = 0
        max_failures = 3

        while True:
            try:
                await asyncio.sleep(self._leader_heartbeat_interval)

                if not self._redis_client:
                    logger.warning("Redis client unavailable in heartbeat")
                    consecutive_failures += 1
                    if consecutive_failures >= max_failures:
                        logger.error("Lost Redis connection, stopping heartbeat")
                        return
                    continue

                # Check if we're still the leader
                current_leader = await self._redis_client.get(self._leader_key)
                if current_leader != self._instance_id:
                    logger.info("Lost Redis leadership, stopping heartbeat")
                    self._start_follower_election()
                    return

                # Refresh the leader key TTL
                await self._redis_client.expire(self._leader_key, self._leader_ttl)
                logger.debug("Leader heartbeat: refreshed TTL to %ss", self._leader_ttl)
                consecutive_failures = 0

            except Exception as e:
                consecutive_failures += 1
                logger.warning("Leader heartbeat error (failure %s/%s): %s", consecutive_failures, max_failures, e)
                if consecutive_failures >= max_failures:
                    logger.error("Too many consecutive heartbeat failures, starting follower election")
                    self._start_follower_election()
                    return

    def _start_follower_election(self) -> None:
        """Start a follower election task if one is not already running."""
        if self._follower_election_task is None or self._follower_election_task.done():
            self._follower_election_task = asyncio.create_task(self._run_follower_election(settings.platform_admin_email))

    async def _run_follower_election(self, user_email: str) -> None:
        """Continuously attempt to acquire leadership when not the leader.

        This runs on follower instances and polls Redis to claim leadership
        when the current leader key expires or becomes available.

        Args:
            user_email: Email of the user for OAuth token lookup
        """
        retry_interval = max(1, self._leader_ttl // 3)  # Poll at 1/3 of TTL

        while True:
            try:
                await asyncio.sleep(retry_interval)

                if not self._redis_client:
                    logger.warning("Redis client unavailable, cannot attempt election.")
                    continue

                # Attempt to acquire leadership
                is_leader = await self._redis_client.set(self._leader_key, self._instance_id, ex=self._leader_ttl, nx=True)

                if is_leader:
                    logger.info("Acquired Redis leadership via follower election. Starting health check and heartbeat.")
                    # Cancel stale tasks from a previous leadership period to prevent
                    # orphaned loops running alongside the new ones.
                    if self._health_check_task and not self._health_check_task.done():
                        self._health_check_task.cancel()
                    if getattr(self, "_leader_heartbeat_task", None) and not self._leader_heartbeat_task.done():
                        self._leader_heartbeat_task.cancel()
                    self._health_check_task = asyncio.create_task(self._run_health_checks(user_email))
                    self._leader_heartbeat_task = asyncio.create_task(self._run_leader_heartbeat())
                    return  # Exit follower loop, now running as leader

            except Exception as e:
                logger.warning("Follower election error: %s", e, exc_info=True)

    def _record_auto_refresh_outcome(self, gateway_key: str, result: Any, gateway_refresh_interval: Optional[int]) -> None:
        """Update the failed-refresh backoff after a scheduled auto-refresh.

        Args:
            gateway_key: Gateway id as a string.
            result: Result dict returned by ``_refresh_gateway_tools_resources_prompts``.
            gateway_refresh_interval: Per-gateway refresh interval; the global default applies when ``None``.
        """
        if not isinstance(result, dict):
            return
        if result.get("success") is not False:
            self._refresh_failures.pop(gateway_key, None)
            return
        failures = self._refresh_failures.get(gateway_key, (0, 0.0))[0] + 1
        cap = gateway_refresh_interval if gateway_refresh_interval is not None else getattr(settings, "gateway_auto_refresh_interval", 300)
        self._refresh_failures[gateway_key] = (failures, time.monotonic() + _refresh_backoff_seconds(failures, self._health_check_interval, cap))

    async def _run_gateway_maintenance_cycle(
        self,
        user_email: str,
        *,
        require_leader: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> None:
        """Run health checks on the current leader schedule."""
        next_health_check_at = time.monotonic()

        while True:
            if require_leader is not None and not await require_leader():
                return

            now = time.monotonic()
            health_due = now >= next_health_check_at

            if health_due:
                cycle_started_at = datetime.now(timezone.utc)
                gateways = await asyncio.to_thread(self._get_gateways)
                if gateways:
                    await self.check_health_of_gateways(gateways, user_email, cycle_started_at=cycle_started_at)
                # Re-base the deadline on the pre-batch wall time so that variable
                # wake-up delays do not shorten the measured gap below the interval.
                next_health_check_at = now + _jittered_tick(max(self._health_check_interval, 0))

            if require_leader is not None and not await require_leader():
                return

            now = time.monotonic()
            sleep_for = max(next_health_check_at - now, 0)
            await asyncio.sleep(sleep_for)

    async def _run_health_checks(self, user_email: str) -> None:
        """Run health checks periodically,
        Uses Redis or FileLock - for multiple workers.
        Uses simple health check for single worker mode.

        NOTE: This method intentionally does NOT take a db parameter.
        Health checks use fresh_db_session() only when DB access is needed,
        avoiding holding connections during HTTP calls to MCP servers.

        Args:
            user_email: Email of the user for OAuth token lookup

        Examples:
            >>> service = GatewayService()
            >>> service._health_check_interval = 0.1  # Short interval for testing
            >>> service._redis_client = None
            >>> import asyncio
            >>> # Test that method exists and is callable
            >>> callable(service._run_health_checks)
            True
            >>> # Test setup without actual execution (would run forever)
            >>> hasattr(service, '_health_check_interval')
            True
            >>> service._health_check_interval == 0.1
            True
        """

        while True:
            try:
                if self._redis_client and settings.cache_type == "redis":

                    async def require_redis_leader() -> bool:
                        """Check for redis leader"""
                        current_leader = await self._redis_client.get(self._leader_key)
                        return current_leader == self._instance_id

                    await self._run_gateway_maintenance_cycle(user_email, require_leader=require_redis_leader)

                elif settings.cache_type == "none":
                    try:
                        await self._run_gateway_maintenance_cycle(user_email)
                    except Exception as e:
                        logger.error("Health check run failed: %s", str(e))

                else:
                    # FileLock-based leader fallback
                    try:
                        if os.getpid() != self._file_lock_pid:
                            # A FileLock created before a gunicorn preload fork is bound to
                            # the parent PID; newer filelock releases raise instead of
                            # silently reusing it post-fork. Rebuild per-process so each
                            # worker gets its own valid lock instance.
                            self._file_lock = FileLock(self._lock_path)
                            self._file_lock_pid = os.getpid()
                        self._file_lock.acquire(timeout=0)
                        logger.info("File lock acquired. Running health checks.")
                        await self._run_gateway_maintenance_cycle(user_email)

                    except Timeout:
                        logger.debug("File lock already held. Retrying later.")
                        await asyncio.sleep(self._health_check_interval)

                    except Exception as e:
                        logger.error("FileLock health check failed: %s", str(e))
                        # Always back off here too - an unexpected acquire()/lock error
                        # must not spin the loop with no delay (busy-loops the event
                        # loop and can starve the worker of CPU needed to serve requests).
                        await asyncio.sleep(self._health_check_interval)

                    finally:
                        if self._file_lock.is_locked:
                            try:
                                self._file_lock.release()
                                logger.info("Released file lock.")
                            except Exception as e:
                                logger.warning("Failed to release file lock: %s", str(e))

            except Exception as e:
                logger.error("Unexpected error in health check loop: %s", str(e))
                await asyncio.sleep(self._health_check_interval)

    def _get_auth_headers(self) -> Dict[str, str]:
        """Get default headers for gateway requests (no authentication).

        SECURITY: This method intentionally does NOT include authentication credentials.
        Each gateway should have its own auth_value configured. Never send this gateway's
        admin credentials to remote servers.

        Returns:
            dict: Default headers without authentication

        Examples:
            >>> service = GatewayService()
            >>> headers = service._get_auth_headers()
            >>> isinstance(headers, dict)
            True
            >>> 'Content-Type' in headers
            True
            >>> headers['Content-Type']
            'application/json'
            >>> 'Authorization' not in headers  # No credentials leaked
            True
        """
        return {"Content-Type": "application/json"}

    async def _notify_gateway_added(self, gateway: DbGateway) -> None:
        """Notify subscribers of gateway addition.

        Args:
            gateway: Gateway to add
        """
        event = {
            "type": "gateway_added",
            "data": {
                "id": gateway.id,
                "name": gateway.name,
                "url": gateway.url,
                "description": gateway.description,
                "enabled": gateway.enabled,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_gateway_activated(self, gateway: DbGateway) -> None:
        """Notify subscribers of gateway activation.

        Args:
            gateway: Gateway to activate
        """
        event = {
            "type": "gateway_activated",
            "data": {
                "id": gateway.id,
                "name": gateway.name,
                "url": gateway.url,
                "enabled": gateway.enabled,
                "reachable": gateway.reachable,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_gateway_deactivated(self, gateway: DbGateway) -> None:
        """Notify subscribers of gateway deactivation.

        Args:
            gateway: Gateway database object
        """
        event = {
            "type": "gateway_deactivated",
            "data": {
                "id": gateway.id,
                "name": gateway.name,
                "url": gateway.url,
                "enabled": gateway.enabled,
                "reachable": gateway.reachable,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_gateway_offline(self, gateway: DbGateway) -> None:
        """
        Notify subscribers that gateway is offline (Enabled but Unreachable).

        Args:
            gateway: Gateway database object
        """
        event = {
            "type": "gateway_offline",
            "data": {
                "id": gateway.id,
                "name": gateway.name,
                "url": gateway.url,
                "enabled": True,
                "reachable": False,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_gateway_deleted(self, gateway_info: Dict[str, Any]) -> None:
        """Notify subscribers of gateway deletion.

        Args:
            gateway_info: Dict containing information about gateway to delete
        """
        event = {
            "type": "gateway_deleted",
            "data": gateway_info,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_gateway_removed(self, gateway: DbGateway) -> None:
        """Notify subscribers of gateway removal (deactivation).

        Args:
            gateway: Gateway to remove
        """
        event = {
            "type": "gateway_removed",
            "data": {"id": gateway.id, "name": gateway.name, "enabled": gateway.enabled},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def transfer_gateway_ownership(
        self,
        db: Session,
        gateway_id: str,
        target_owner_email: str,
        actor_email: str,
        target_team_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> GatewayRead:
        """Transfer gateway ownership to another user.

        Direct callers must roll back or close the session after an error.
        The HTTP database dependency handles this cleanup for route callers.

        Args:
            db: Database session
            gateway_id: Gateway to transfer
            target_owner_email: Email of the new owner
            actor_email: Email of the user performing the transfer
            target_team_id: Optional new team ID for the gateway
            token_teams: Normalized caller team scope; None means unrestricted admin scope

        Returns:
            GatewayRead with updated ownership

        Raises:
            GatewayNotFoundError: Gateway does not exist
            ValueError: Target user invalid, team membership check fails, or gateway is outside scope
        """
        # Validate target user exists and is active
        target_user = db.execute(select(DbEmailUser).where(DbEmailUser.email == target_owner_email, DbEmailUser.is_active.is_(True))).scalar_one_or_none()
        if not target_user:
            raise PublicValidationError(f"Target user not found or inactive: {target_owner_email}")

        gateway = get_for_update(db, DbGateway, gateway_id)
        if not gateway:
            raise GatewayNotFoundError(f"Gateway not found: {gateway_id}")
        if token_teams is not None:
            current_team_id = gateway.team_id
            if not current_team_id or current_team_id not in token_teams:
                raise PublicValidationError("Gateway is outside the caller's token team scope")
            if target_team_id and target_team_id not in token_teams:
                raise PublicValidationError("Target team is outside the caller's token team scope")

        previous_owner = gateway.owner_email
        previous_team = gateway.team_id

        # Security: a REST tool moves only when its owner could use the gateway credentials before the
        # transfer. A REST tool that another user bound keeps its owner, so it cannot gain the credentials
        # of the new owner. Only REST tools receive gateway credentials at their own URL, so other tools
        # always move. Permission lookups can release the gateway lock. Check the original gateway
        # and tool snapshots under fresh locks before any writes.
        previous_gateway = SimpleNamespace(owner_email=previous_owner, team_id=previous_team, visibility=gateway.visibility)
        tool_snapshot = db.execute(select(DbTool.id, DbTool.owner_email, DbTool.integration_type).where(DbTool.gateway_id == gateway_id).order_by(DbTool.id)).all()
        owners = {owner for _, owner, integration_type in tool_snapshot if integration_type == "REST"}
        owners_allowed = {owner: await self.tool_service.owner_may_use_gateway_credential(db, owner, previous_gateway) for owner in owners}
        gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
        if gateway is None or (gateway.owner_email, gateway.team_id, gateway.visibility) != (previous_owner, previous_team, previous_gateway.visibility):
            raise PublicValidationError(_TRANSFER_CHANGED_MESSAGE)
        try:
            # Catalog writers can lock tools first. Cancel the transfer if they hold a tool lock.
            tools = (
                db.execute(select(DbTool).where(DbTool.gateway_id == gateway_id).order_by(DbTool.id).with_for_update(of=DbTool, nowait=True).execution_options(populate_existing=True)).scalars().all()
            )
        except OperationalError as exc:
            if (getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)) != "55P03":
                raise
            db.rollback()
            raise PublicValidationError("A linked tool is locked. Try again.") from exc
        if [(tool.id, tool.owner_email, tool.integration_type) for tool in tools] != [tuple(row) for row in tool_snapshot]:
            raise PublicValidationError(_TRANSFER_CHANGED_MESSAGE)
        tools_kept = {tool.id for tool in tools if tool.integration_type == "REST" and not owners_allowed[tool.owner_email]}

        # For team-visibility gateways, validate team membership
        effective_team_id = target_team_id or gateway.team_id
        if gateway.visibility == "team" and effective_team_id:
            member = db.execute(
                select(DbEmailTeamMember).where(
                    DbEmailTeamMember.team_id == effective_team_id,
                    DbEmailTeamMember.user_email == target_owner_email,
                    DbEmailTeamMember.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                )
            ).scalar_one_or_none()
            if not member:
                raise PublicValidationError(f"Target user {target_owner_email} is not an active member of team {effective_team_id}")

        if target_team_id and gateway.visibility != "team":
            # Validate target owner is active member of the explicit target team
            member = db.execute(
                select(DbEmailTeamMember).where(
                    DbEmailTeamMember.team_id == target_team_id,
                    DbEmailTeamMember.user_email == target_owner_email,
                    DbEmailTeamMember.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                )
            ).scalar_one_or_none()
            if not member:
                raise PublicValidationError(f"Target user {target_owner_email} is not an active member of target team {target_team_id}")

        def _apply_team_transfer(entity: Any) -> None:
            """Assign a transferred entity to the target team and expose it to members."""
            entity.team_id = target_team_id
            if entity.visibility == "private":
                entity.visibility = "team"

        # Update gateway ownership
        gateway.owner_email = target_owner_email
        if target_team_id:
            _apply_team_transfer(gateway)

        for tool in tools:
            if tool.id in tools_kept:
                continue
            tool.owner_email = target_owner_email
            if target_team_id:
                _apply_team_transfer(tool)

        # Update linked resources
        resources = db.execute(select(DbResource).where(DbResource.gateway_id == gateway_id)).scalars().all()
        for resource in resources:
            resource.owner_email = target_owner_email
            if target_team_id:
                _apply_team_transfer(resource)

        # Update linked prompts
        prompts = db.execute(select(DbPrompt).where(DbPrompt.gateway_id == gateway_id)).scalars().all()
        for prompt in prompts:
            prompt.owner_email = target_owner_email
            if target_team_id:
                _apply_team_transfer(prompt)

        db.commit()
        db.refresh(gateway)

        cache = _get_registry_cache()
        await cache.invalidate_gateways()
        await cache.invalidate_tools()
        await _get_tool_lookup_cache().invalidate_gateway(str(gateway.id))
        await cache.invalidate_resources()
        await cache.invalidate_prompts()

        # Audit log (uses its own session — never pass db)
        audit = get_audit_trail_service()
        audit.log_action(
            action="gateway.transfer_ownership",
            user_id=actor_email,
            resource_type="gateway",
            resource_id=gateway_id,
            team_id=gateway.team_id,
            details={
                "previous_owner": previous_owner,
                "new_owner": target_owner_email,
                "previous_team": previous_team,
                "new_team": target_team_id or gateway.team_id,
                "tools_kept": sorted(tools_kept)[:_TRANSFER_TOOL_SAMPLE_SIZE],
                "tools_kept_count": len(tools_kept),
            },
        )

        return self.convert_gateway_to_read(gateway)

    def convert_gateway_to_read(self, gateway: DbGateway) -> GatewayRead:
        """Convert a DbGateway instance to a GatewayRead Pydantic model.

        Args:
            gateway: Gateway database object

        Returns:
            GatewayRead: Pydantic model instance
        """
        gateway_dict = gateway.__dict__.copy()
        gateway_dict.pop("_sa_instance_state", None)

        # Ensure auth_value is properly encoded
        if isinstance(gateway.auth_value, dict):
            gateway_dict["auth_value"] = encode_auth(gateway.auth_value)

        if gateway.tags:
            # Check tags are list of strings or list of Dict[str, str]
            if isinstance(gateway.tags[0], str):
                # Convert tags from List[str] to List[Dict[str, str]] for GatewayRead
                gateway_dict["tags"] = validate_tags_field(gateway.tags)
            else:
                gateway_dict["tags"] = gateway.tags
        else:
            gateway_dict["tags"] = []

        # Include metadata fields
        gateway_dict["created_by"] = getattr(gateway, "created_by", None)
        gateway_dict["modified_by"] = getattr(gateway, "modified_by", None)
        gateway_dict["created_at"] = getattr(gateway, "created_at", None)
        gateway_dict["updated_at"] = getattr(gateway, "updated_at", None)
        gateway_dict["version"] = getattr(gateway, "version", None)
        gateway_dict["team"] = getattr(gateway, "team", None)

        # Populate from eagerly-loaded relationships; falls back to 0 if not loaded.
        gateway_dict["tool_count"] = len(gateway.__dict__.get("tools") or [])
        gateway_dict["prompt_count"] = len(gateway.__dict__.get("prompts") or [])
        gateway_dict["resource_count"] = len(gateway.__dict__.get("resources") or [])

        return GatewayRead.model_validate(gateway_dict).masked()

    def _create_db_tool(
        self,
        tool: ToolCreate,
        gateway: DbGateway,
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
    ) -> DbTool:
        """Create a DbTool with consistent federation metadata across all scenarios.

        Args:
            tool: Tool creation schema
            gateway: Gateway database object
            created_by: Username who created/updated this tool
            created_from_ip: IP address of creator
            created_via: Creation method (ui, api, federation, rediscovery)
            created_user_agent: User agent of creation request

        Returns:
            DbTool: Consistently configured database tool object
        """
        return DbTool(
            original_name=tool.name,
            custom_name=tool.name,
            custom_name_slug=slugify(tool.name),
            display_name=generate_display_name(tool.name),
            title=_resolve_tool_title(tool),
            url=gateway.url,
            original_description=tool.description,
            description=tool.description,
            integration_type="MCP",  # Gateway-discovered tools are MCP type
            request_type=tool.request_type,
            headers=tool.headers,
            input_schema=tool.input_schema,
            annotations=tool.annotations,
            extension_metadata=_validated_tool_extension_metadata(getattr(tool, "extension_metadata", None)),
            jsonpath_filter=tool.jsonpath_filter,
            auth_type=gateway.auth_type,
            auth_value=encode_auth(gateway.auth_value) if isinstance(gateway.auth_value, dict) else gateway.auth_value,
            # Status fields - tools successfully fetched from gateway are reachable
            enabled=True,
            reachable=True,
            # Federation metadata - consistent across all scenarios
            created_by=created_by or "system",
            created_from_ip=created_from_ip,
            created_via=created_via or "federation",
            created_user_agent=created_user_agent,
            federation_source=gateway.name,
            version=1,
            # Inherit team assignment from gateway; respect per-tool visibility if set
            team_id=gateway.team_id,
            owner_email=gateway.owner_email,
            visibility=getattr(tool, "visibility", None) or gateway.visibility,
        )

    def _update_or_create_tools(self, db: Session, tools: List[Any], gateway: DbGateway, created_via: str, update_visibility: bool = False, refusals: Optional[Dict[str, str]] = None) -> List[DbTool]:
        """Helper to handle update-or-create logic for tools from MCP server.

        Args:
            db: Database session
            tools: List of tools from MCP server
            gateway: Gateway object
            created_via: String indicating creation source ("oauth", "update", etc.)
            update_visibility: Whether to propagate gateway visibility to existing tools
            refusals: Validation policy refusals keyed by upstream tool name; see ``_validation_refusals``

        Returns:
            List of new tools to be added to the database
        """
        if not tools:
            return []

        refusals = refusals or {}
        tools_to_add = []

        # Batch fetch all existing tools for this gateway
        tool_names = [tool.name for tool in tools if tool is not None]
        if not tool_names:
            return []

        existing_tools_query = select(DbTool).where(DbTool.gateway_id == gateway.id, DbTool.original_name.in_(tool_names))
        existing_tools = db.execute(existing_tools_query).scalars().all()
        existing_tools_map = {tool.original_name: tool for tool in existing_tools}

        for tool in tools:
            if tool is None:
                logger.warning("Skipping None tool in tools list")
                continue

            try:
                tool_extension_metadata = _validated_tool_extension_metadata(getattr(tool, "extension_metadata", None))
                # Check if tool already exists for this gateway from the tools_map
                existing_tool = existing_tools_map.get(tool.name)
                if existing_tool:
                    # Update existing tool if there are changes
                    fields_to_update = False

                    # Check basic field changes
                    # Compare against original_description (upstream value) rather than description
                    # (which may have been customized by the user)
                    basic_fields_changed = (
                        existing_tool.url != gateway.url
                        or existing_tool.original_description != tool.description
                        or existing_tool.integration_type != "MCP"
                        or existing_tool.request_type != tool.request_type
                    )

                    # Check schema and configuration changes
                    schema_fields_changed = (
                        existing_tool.headers != tool.headers
                        or existing_tool.input_schema != tool.input_schema
                        or existing_tool.output_schema != tool.output_schema
                        or existing_tool.jsonpath_filter != tool.jsonpath_filter
                        or optional_extension_metadata(getattr(existing_tool, "extension_metadata", None)) != tool_extension_metadata
                    )

                    # Check authentication and visibility changes.
                    # DbTool.auth_value is Text (encoded str); DbGateway.auth_value is JSON (dict).
                    # encode_auth() uses a random nonce, so comparing ciphertext would always
                    # differ even when the plaintext hasn't changed.  Compare on decoded
                    # (plaintext) values instead, and only encode on the write path.
                    # If decoding fails (legacy/corrupt data), fall back to direct comparison.
                    try:
                        gateway_auth_plain = gateway.auth_value if isinstance(gateway.auth_value, dict) else (decode_auth(gateway.auth_value) if gateway.auth_value else {})
                        existing_tool_auth_plain = decode_auth(existing_tool.auth_value) if existing_tool.auth_value else {}
                        auth_value_changed = existing_tool_auth_plain != gateway_auth_plain
                    except Exception:
                        gateway_tool_auth_value = encode_auth(gateway.auth_value) if isinstance(gateway.auth_value, dict) else gateway.auth_value
                        auth_value_changed = existing_tool.auth_value != gateway_tool_auth_value

                    upstream_tool_visibility = getattr(tool, "visibility", None)
                    auth_fields_changed = (
                        existing_tool.auth_type != gateway.auth_type
                        or auth_value_changed
                        or (update_visibility and upstream_tool_visibility is not None and existing_tool.visibility != upstream_tool_visibility)
                    )

                    title_changed = existing_tool.title != _resolve_tool_title(tool)

                    apply_refusal(existing_tool, refusals.get(tool.name))

                    if basic_fields_changed or schema_fields_changed or auth_fields_changed or title_changed:
                        fields_to_update = True

                    # Always mark tool as reachable when successfully fetched from gateway
                    if not existing_tool.reachable:
                        existing_tool.reachable = True
                        fields_to_update = True

                    if fields_to_update:
                        existing_tool.url = gateway.url
                        # Only overwrite user-facing description if it hasn't been customized
                        # (mirrors original_name/custom_name pattern)
                        if existing_tool.description == existing_tool.original_description:
                            existing_tool.description = tool.description
                        existing_tool.original_description = tool.description
                        existing_tool.integration_type = "MCP"
                        existing_tool.request_type = tool.request_type
                        existing_tool.headers = tool.headers
                        existing_tool.input_schema = tool.input_schema
                        existing_tool.output_schema = tool.output_schema
                        existing_tool.jsonpath_filter = tool.jsonpath_filter
                        existing_tool.extension_metadata = tool_extension_metadata
                        existing_tool.title = _resolve_tool_title(tool)
                        existing_tool.auth_type = gateway.auth_type
                        existing_tool.auth_value = encode_auth(gateway.auth_value) if isinstance(gateway.auth_value, dict) else gateway.auth_value
                        if update_visibility and upstream_tool_visibility is not None:
                            existing_tool.visibility = upstream_tool_visibility
                        logger.debug("Updated existing tool: %s", tool.name)
                else:
                    # Create new tool if it doesn't exist
                    db_tool = self._create_db_tool(
                        tool=tool,
                        gateway=gateway,
                        created_by="system",
                        created_via=created_via,
                    )
                    # Attach relationship to avoid NoneType during flush
                    db_tool.gateway = gateway
                    apply_refusal(db_tool, refusals.get(tool.name))
                    tools_to_add.append(db_tool)
                    logger.debug("Created new tool: %s", tool.name)
            except Exception as e:
                logger.warning("Failed to process tool %s: %s", getattr(tool, "name", "unknown"), e)
                continue

        return tools_to_add

    def _update_or_create_resources(self, db: Session, resources: List[Any], gateway: DbGateway, created_via: str, update_visibility: bool = False) -> List[DbResource]:
        """Helper to handle update-or-create logic for resources from MCP server.

        Args:
            db: Database session
            resources: List of resources from MCP server
            gateway: Gateway object
            created_via: String indicating creation source ("oauth", "update", etc.)
            update_visibility: Whether to propagate gateway visibility to existing resources

        Returns:
            List of new resources to be added to the database
        """
        if not resources:
            return []

        resources_to_add = []

        # Batch fetch all existing resources for this gateway
        resource_uris = [resource.uri for resource in resources if resource is not None]
        if not resource_uris:
            return []

        existing_resources_query = select(DbResource).where(DbResource.gateway_id == gateway.id, DbResource.uri.in_(resource_uris))
        existing_resources = db.execute(existing_resources_query).scalars().all()
        existing_resources_map = {resource.uri: resource for resource in existing_resources}

        for resource in resources:
            if resource is None:
                logger.warning("Skipping None resource in resources list")
                continue

            try:
                resource_extension_metadata = _validated_resource_extension_metadata(resource.uri, resource.mime_type, getattr(resource, "extension_metadata", None))
                # Check if resource already exists for this gateway from the resources_map
                existing_resource = existing_resources_map.get(resource.uri)

                if existing_resource:
                    # Update existing resource if there are changes
                    fields_to_update = False
                    has_override = resource_has_name_override(existing_resource)
                    upstream_renamed = existing_resource.original_name != resource.name

                    upstream_visibility = getattr(resource, "visibility", None)
                    if (
                        upstream_renamed
                        or existing_resource.description != resource.description
                        or existing_resource.mime_type != resource.mime_type
                        or existing_resource.uri_template != resource.uri_template
                        or optional_extension_metadata(getattr(existing_resource, "extension_metadata", None)) != resource_extension_metadata
                        or (update_visibility and upstream_visibility is not None and existing_resource.visibility != upstream_visibility)
                        or existing_resource.title != getattr(resource, "title", None)
                    ):
                        fields_to_update = True

                    if fields_to_update:
                        setattr(existing_resource, "gateway_name_cache", gateway.name)
                        if upstream_renamed:
                            existing_resource.original_name = resource.name
                            if not has_override:
                                existing_resource.custom_name_slug = slugify(resource.name)
                        existing_resource.description = resource.description
                        existing_resource.mime_type = resource.mime_type
                        existing_resource.uri_template = resource.uri_template
                        existing_resource.extension_metadata = resource_extension_metadata
                        existing_resource.title = getattr(resource, "title", None)
                        if update_visibility and upstream_visibility is not None:
                            existing_resource.visibility = upstream_visibility
                        logger.debug("Updated existing resource: %s", resource.uri)
                else:
                    # Create new resource if it doesn't exist
                    db_resource = DbResource(
                        uri=resource.uri,
                        name=resource.name,
                        title=getattr(resource, "title", None),
                        description=resource.description,
                        mime_type=resource.mime_type,
                        uri_template=resource.uri_template,
                        extension_metadata=resource_extension_metadata,
                        gateway_id=gateway.id,
                        created_by="system",
                        created_via=created_via,
                        visibility=getattr(resource, "visibility", None) or gateway.visibility,
                        team_id=gateway.team_id,
                        owner_email=gateway.owner_email,
                    )
                    db_resource.gateway = gateway
                    resources_to_add.append(db_resource)
                    logger.debug("Created new resource: %s", resource.uri)
            except Exception as e:
                logger.warning("Failed to process resource %s: %s", getattr(resource, "uri", "unknown"), e)
                continue

        return resources_to_add

    @staticmethod
    def _build_prompt_argument_schema(prompt: Any) -> Dict[str, Any]:
        """Build a JSON-schema-compatible argument_schema dict from a PromptCreate's arguments list.

        The MCP protocol's ``prompts/list`` response includes argument metadata
        (name, description, required) on each prompt.  This helper converts that
        list into the internal ``argument_schema`` structure expected by
        ``DbPrompt`` so that the UI and API can surface the arguments correctly.

        Args:
            prompt: A PromptCreate (or any object with an ``arguments`` attribute
                    whose items have ``name``, optional ``description``, and
                    optional ``required`` fields).

        Returns:
            Dict with ``type``, ``properties``, and ``required`` keys.
        """
        schema: Dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        for arg in getattr(prompt, "arguments", []) or []:
            prop: Dict[str, Any] = {"type": "string"}
            if getattr(arg, "description", None):
                prop["description"] = arg.description
            schema["properties"][arg.name] = prop
            if getattr(arg, "required", False):
                schema["required"].append(arg.name)
        return schema

    def _update_or_create_prompts(self, db: Session, prompts: List[Any], gateway: DbGateway, created_via: str, update_visibility: bool = False) -> List[DbPrompt]:
        """Helper to handle update-or-create logic for prompts from MCP server.

        Args:
            db: Database session
            prompts: List of prompts from MCP server
            gateway: Gateway object
            created_via: String indicating creation source ("oauth", "update", etc.)
            update_visibility: Whether to propagate gateway visibility to existing prompts

        Returns:
            List of new prompts to be added to the database
        """
        if not prompts:
            return []

        prompts_to_add = []

        # Batch fetch all existing prompts for this gateway
        prompt_names = [prompt.name for prompt in prompts if prompt is not None]
        if not prompt_names:
            return []

        existing_prompts_query = select(DbPrompt).where(DbPrompt.gateway_id == gateway.id, DbPrompt.original_name.in_(prompt_names))
        existing_prompts = db.execute(existing_prompts_query).scalars().all()
        existing_prompts_map = {prompt.original_name: prompt for prompt in existing_prompts}

        for prompt in prompts:
            if prompt is None:
                logger.warning("Skipping None prompt in prompts list")
                continue

            try:
                # Check if resource already exists for this gateway from the prompts_map
                existing_prompt = existing_prompts_map.get(prompt.name)

                if existing_prompt:
                    # Update existing prompt if there are changes
                    fields_to_update = False

                    new_argument_schema = self._build_prompt_argument_schema(prompt)
                    upstream_prompt_visibility = getattr(prompt, "visibility", None)
                    if (
                        existing_prompt.description != prompt.description
                        or existing_prompt.template != (prompt.template if hasattr(prompt, "template") else "")
                        or (update_visibility and upstream_prompt_visibility is not None and existing_prompt.visibility != upstream_prompt_visibility)
                        or (existing_prompt.argument_schema or {}) != new_argument_schema
                        or existing_prompt.title != getattr(prompt, "title", None)
                    ):
                        fields_to_update = True

                    if fields_to_update:
                        existing_prompt.description = prompt.description
                        existing_prompt.template = prompt.template if hasattr(prompt, "template") else ""
                        existing_prompt.argument_schema = new_argument_schema
                        existing_prompt.title = getattr(prompt, "title", None)
                        if update_visibility and upstream_prompt_visibility is not None:
                            existing_prompt.visibility = upstream_prompt_visibility
                        logger.debug("Updated existing prompt: %s", prompt.name)
                else:
                    # Create new prompt if it doesn't exist
                    db_prompt = DbPrompt(
                        name=prompt.name,
                        original_name=prompt.name,
                        custom_name=prompt.name,
                        display_name=prompt.name,
                        title=getattr(prompt, "title", None),
                        description=prompt.description,
                        template=prompt.template if hasattr(prompt, "template") else "",
                        argument_schema=self._build_prompt_argument_schema(prompt),
                        gateway_id=gateway.id,
                        created_by="system",
                        created_via=created_via,
                        visibility=getattr(prompt, "visibility", None) or gateway.visibility,
                        team_id=gateway.team_id,
                        owner_email=gateway.owner_email,
                    )
                    db_prompt.gateway = gateway
                    prompts_to_add.append(db_prompt)
                    logger.debug("Created new prompt: %s", prompt.name)
            except Exception as e:
                logger.warning("Failed to process prompt %s: %s", getattr(prompt, "name", "unknown"), e)
                continue

        return prompts_to_add

    def _validate_tool_name_collisions(
        self,
        db: Session,
        *,
        gateway_name: str,
        gateway_id: str | None,
        gateway_team_id: str | None,
        gateway_owner_email: str | None,
        gateway_visibility: str,
        tools: list[Any],
        existing_tools_by_original_name: dict[str, DbTool] | None = None,
        update_visibility: bool = False,
        project_gateway_rename: bool = False,
        project_gateway_visibility: bool = False,
        original_gateway_visibility: str | None = None,
        retained_tool_original_names: set[str] | None = None,
    ) -> None:
        """Reject federated tool names that collide in their persisted visibility scope.

        This intentionally mirrors local tool namespace rules.  It is a
        validation guard, not a replacement for a database uniqueness constraint;
        concurrent writers remain outside this operation's transaction-level scope.
        """
        existing_tools_by_original_name = existing_tools_by_original_name or {}
        projected: list[tuple[str, str, str | None, str | None]] = []
        external_conflict_candidates: list[tuple[str, str, str | None, str | None]] = []
        for tool in tools:
            original_name = tool.original_name if isinstance(tool, DbTool) else tool.name
            existing = existing_tools_by_original_name.get(original_name)
            if existing is not None:
                if project_gateway_rename:
                    custom_name_slug = existing.custom_name_slug or slugify(existing.custom_name or existing.original_name)
                    candidate_name = slugify(gateway_name) + settings.gateway_tool_name_separator + custom_name_slug
                else:
                    candidate_name = existing.name
                visibility = existing.visibility
                if project_gateway_visibility and visibility == original_gateway_visibility:
                    visibility = gateway_visibility
                upstream_visibility = getattr(tool, "visibility", None) if update_visibility else None
                candidate = (candidate_name, upstream_visibility or visibility, existing.team_id, existing.owner_email)
                projected.append(candidate)
                if candidate_name != existing.name or candidate[1] != existing.visibility:
                    external_conflict_candidates.append(candidate)
            else:
                candidate = (
                    _build_gateway_tool_invocation_name(gateway_name, original_name),
                    getattr(tool, "visibility", None) or gateway_visibility,
                    gateway_team_id,
                    gateway_owner_email,
                )
                projected.append(candidate)
                external_conflict_candidates.append(candidate)

        by_name: dict[str, int] = {}
        for name, _visibility, _team_id, _owner_email in projected:
            by_name[name] = by_name.get(name, 0) + 1
        duplicates = sorted(name for name, count in by_name.items() if count > 1)
        if duplicates:
            raise GatewayToolNameConflictError(duplicates[0])

        candidate_names = sorted({name for name, _visibility, _team_id, _owner_email in external_conflict_candidates})
        if not candidate_names:
            return

        with db.no_autoflush:
            matching_tools = db.execute(select(DbTool).where(DbTool.name.in_(candidate_names))).scalars().all()

        for candidate_name, visibility, team_id, owner_email in sorted(external_conflict_candidates, key=lambda item: item[0]):
            for existing in matching_tools:
                if gateway_id is not None and str(existing.gateway_id) == str(gateway_id) and (not retained_tool_original_names or existing.original_name not in retained_tool_original_names):
                    continue
                if existing.name != candidate_name:
                    continue
                if visibility == "public" and existing.visibility == "public":
                    raise GatewayToolNameConflictError(candidate_name)
                if visibility == "team" and team_id and existing.visibility == "team" and existing.team_id == team_id:
                    raise GatewayToolNameConflictError(candidate_name)
                if visibility == "private" and owner_email and existing.visibility == "private" and existing.owner_email == owner_email:
                    raise GatewayToolNameConflictError(candidate_name)

    def _sync_gateway_catalog(
        self,
        db: Session,
        *,
        gateway: DbGateway,
        tools: List[Any],
        resources: List[Any],
        prompts: List[Any],
        created_via: str,
        update_visibility: bool = False,
        include_resources: bool = True,
        include_prompts: bool = True,
        project_gateway_rename: bool = False,
        stale_created_via_values: Optional[Set[str]] = None,
    ) -> GatewayCatalogSyncResult:
        """Update/create fetched catalog rows inside caller transaction."""
        tools = [tool for tool in tools if tool is not None]
        existing_tools_by_original_name = {tool.original_name: tool for tool in gateway.tools}
        refusals = self._validation_refusals(
            tools,
            getattr(gateway, "tool_validation_policy", None),
            {name: getattr(existing, "tool_validation_policy", None) for name, existing in existing_tools_by_original_name.items()},
            context=f"{created_via} sync of gateway {gateway.name}",
        )
        fetched_tool_names = {tool.name for tool in tools}
        # Match the caller's pruning policy: retained local aliases must still
        # participate in namespace validation, unlike stale discovered tools.
        retained_tool_original_names = {
            tool.original_name
            for tool in gateway.tools
            if stale_created_via_values is not None and tool.original_name not in fetched_tool_names and getattr(tool, "created_via", None) not in stale_created_via_values
        }
        self._validate_tool_name_collisions(
            db,
            gateway_name=gateway.name,
            gateway_id=str(gateway.id),
            gateway_team_id=gateway.team_id,
            gateway_owner_email=gateway.owner_email,
            gateway_visibility=gateway.visibility,
            tools=tools,
            existing_tools_by_original_name=existing_tools_by_original_name,
            update_visibility=update_visibility,
            project_gateway_rename=project_gateway_rename,
            retained_tool_original_names=retained_tool_original_names,
        )
        return GatewayCatalogSyncResult(
            new_tool_names=[tool.name for tool in tools],
            new_resource_uris=[resource.uri for resource in resources] if include_resources else None,
            new_prompt_names=[prompt.name for prompt in prompts] if include_prompts else None,
            tools_to_add=self._update_or_create_tools(db, tools, gateway, created_via, update_visibility=update_visibility, refusals=refusals),
            resources_to_add=self._update_or_create_resources(db, resources, gateway, created_via, update_visibility=update_visibility) if include_resources else [],
            prompts_to_add=self._update_or_create_prompts(db, prompts, gateway, created_via, update_visibility=update_visibility) if include_prompts else [],
        )

    def _reconcile_gateway_catalog(
        self,
        db: Session,
        *,
        gateway: DbGateway,
        catalog_sync: GatewayCatalogSyncResult,
        log_context: str,
        stale_created_via_values: Optional[Set[str]] = None,
        skip_stale_cleanup: bool = False,
    ) -> GatewayCatalogReconcileResult:
        """Prune stale rows and attach new catalog rows in caller transaction."""

        if catalog_sync.items_added > 0:
            if catalog_sync.tools_to_add:
                logger.info(f"Added {len(catalog_sync.tools_to_add)} new tools during {log_context}")
            if catalog_sync.resources_to_add:
                logger.info(f"Added {len(catalog_sync.resources_to_add)} new resources during {log_context}")
            if catalog_sync.prompts_to_add:
                logger.info(f"Added {len(catalog_sync.prompts_to_add)} new prompts during {log_context}")
            logger.info(f"Total {catalog_sync.items_added} new items added during {log_context}")

        def _created_via_allowed(created_via: Optional[str]) -> bool:
            """Check if already created"""
            return stale_created_via_values is None or created_via in stale_created_via_values

        stale_tool_ids = []
        if not skip_stale_cleanup:
            stale_tool_ids = [tool.id for tool in gateway.tools if tool.original_name not in catalog_sync.new_tool_names and _created_via_allowed(getattr(tool, "created_via", None))]
            if stale_tool_ids:
                for i in range(0, len(stale_tool_ids), 500):
                    chunk = stale_tool_ids[i : i + 500]
                    db.execute(delete(ToolMetric).where(ToolMetric.tool_id.in_(chunk)))
                    db.execute(delete(server_tool_association).where(server_tool_association.c.tool_id.in_(chunk)))
                    db.execute(delete(DbTool).where(DbTool.id.in_(chunk)))

        stale_resource_ids = []
        if not skip_stale_cleanup and catalog_sync.new_resource_uris is not None:
            stale_resource_ids = [resource.id for resource in gateway.resources if resource.uri not in catalog_sync.new_resource_uris and _created_via_allowed(getattr(resource, "created_via", None))]
            if stale_resource_ids:
                for i in range(0, len(stale_resource_ids), 500):
                    chunk = stale_resource_ids[i : i + 500]
                    db.execute(delete(ResourceMetric).where(ResourceMetric.resource_id.in_(chunk)))
                    db.execute(delete(server_resource_association).where(server_resource_association.c.resource_id.in_(chunk)))
                    db.execute(delete(ResourceSubscription).where(ResourceSubscription.resource_id.in_(chunk)))
                    db.execute(delete(DbResource).where(DbResource.id.in_(chunk)))

        stale_prompt_ids = []
        if not skip_stale_cleanup and catalog_sync.new_prompt_names is not None:
            stale_prompt_ids = [prompt.id for prompt in gateway.prompts if prompt.original_name not in catalog_sync.new_prompt_names and _created_via_allowed(getattr(prompt, "created_via", None))]
            if stale_prompt_ids:
                for i in range(0, len(stale_prompt_ids), 500):
                    chunk = stale_prompt_ids[i : i + 500]
                    db.execute(delete(PromptMetric).where(PromptMetric.prompt_id.in_(chunk)))
                    db.execute(delete(server_prompt_association).where(server_prompt_association.c.prompt_id.in_(chunk)))
                    db.execute(delete(DbPrompt).where(DbPrompt.id.in_(chunk)))

        if stale_tool_ids or stale_resource_ids or stale_prompt_ids:
            db.expire(gateway)

        if not skip_stale_cleanup:
            gateway.tools = [tool for tool in gateway.tools if tool.original_name in catalog_sync.new_tool_names or not _created_via_allowed(getattr(tool, "created_via", None))]
            if catalog_sync.new_resource_uris is not None:
                gateway.resources = [resource for resource in gateway.resources if resource.uri in catalog_sync.new_resource_uris or not _created_via_allowed(getattr(resource, "created_via", None))]
            if catalog_sync.new_prompt_names is not None:
                gateway.prompts = [prompt for prompt in gateway.prompts if prompt.original_name in catalog_sync.new_prompt_names or not _created_via_allowed(getattr(prompt, "created_via", None))]

        tools_removed = len(stale_tool_ids)
        resources_removed = len(stale_resource_ids)
        prompts_removed = len(stale_prompt_ids)
        if tools_removed > 0:
            logger.info(f"Removed {tools_removed} tools no longer available during {log_context}")
        if resources_removed > 0:
            logger.info(f"Removed {resources_removed} resources no longer available during {log_context}")
        if prompts_removed > 0:
            logger.info(f"Removed {prompts_removed} prompts no longer available during {log_context}")

        chunk_size = 50
        if catalog_sync.tools_to_add:
            for i in range(0, len(catalog_sync.tools_to_add), chunk_size):
                chunk = catalog_sync.tools_to_add[i : i + chunk_size]
                db.add_all(chunk)
                db.flush()
        if catalog_sync.resources_to_add:
            for i in range(0, len(catalog_sync.resources_to_add), chunk_size):
                chunk = catalog_sync.resources_to_add[i : i + chunk_size]
                db.add_all(chunk)
                db.flush()
        if catalog_sync.prompts_to_add:
            for i in range(0, len(catalog_sync.prompts_to_add), chunk_size):
                chunk = catalog_sync.prompts_to_add[i : i + chunk_size]
                db.add_all(chunk)
                db.flush()

        return GatewayCatalogReconcileResult(
            tools_added=len(catalog_sync.tools_to_add),
            resources_added=len(catalog_sync.resources_to_add),
            prompts_added=len(catalog_sync.prompts_to_add),
            tools_removed=tools_removed,
            resources_removed=resources_removed,
            prompts_removed=prompts_removed,
        )

    async def _resolve_auth_code_refresh_headers(
        self,
        gateway_id: str,
        gateway_name: str,
        gateway_url: str,
        oauth_config: Dict[str, Any],
        user_email: Optional[str],
        db: Optional[Session] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> AuthCodeRefreshHeaders:
        """Build the Authorization header for refreshing an authorization_code OAuth gateway.

        Shared by manual gateway refresh and ``fetch_tools_after_oauth`` so the two call
        sites can't drift on token-claim validation.

        Args:
            gateway_id: Gateway identifier used for the per-user token lookup.
            gateway_name: Gateway name, used in error and log messages.
            gateway_url: Gateway URL (before any auth mutation), used as the fallback audience.
            oauth_config: The gateway's OAuth configuration dict.
            user_email: Authenticated caller's email; required to locate the stored token.
            db: Optional caller-owned session to reuse for the token lookup. When omitted, a
                short-lived ``fresh_db_session()`` is opened and closed here instead.
            user_context: Optional user context dict (email, teams, is_admin) for Vault path
                selection. When omitted, TokenStorageService defaults to the shared path which
                is correct for the database backend but wrong for team-scoped Vault users.

        Returns:
            The resolved ``Authorization`` bearer header plus any advisory (non-blocking)
            claim-validation warnings, for callers that surface connection diagnostics.

        Raises:
            GatewayConnectionError: If no caller identity is available, no token is stored for
                this caller, or the stored token's claims are definitively mismatched.
        """
        # First-Party
        from mcpgateway.services.token_storage_service import TokenStorageService  # pylint: disable=import-outside-toplevel
        from mcpgateway.services.token_validation_service import validate_oauth_token_claims  # pylint: disable=import-outside-toplevel

        if not user_email:
            raise GatewayConnectionError(f"User authentication required for OAuth gateway {gateway_name}")

        async def _lookup(session: Session) -> tuple:
            """Fetch the stored OAuth token and learned audience for this user/gateway pair."""
            token_storage = TokenStorageService(session, user_context=user_context)
            token = await token_storage.get_user_token(gateway_id, user_email)
            if not token:
                raise GatewayConnectionError(
                    f"No OAuth tokens found for user {user_email} on gateway {gateway_name}. Please complete the OAuth authorization flow first at /oauth/authorize/{gateway_id}"
                )
            aud, _iss = await token_storage.get_user_learned_audience(gateway_id, user_email)
            return token, aud

        if db is not None:
            access_token, learned_aud = await _lookup(db)
        else:
            with fresh_db_session() as token_db:
                access_token, learned_aud = await _lookup(token_db)

        token_validation = validate_oauth_token_claims(
            access_token=access_token,
            oauth_config=oauth_config,
            gateway_url=gateway_url,
            gateway_name=gateway_name,
            learned_aud=learned_aud,
        )
        for warning in token_validation.warnings:
            logger.warning("OAuth token validation for gateway %s: %s", gateway_name, warning)

        blocking = token_validation.blocking_errors
        if blocking:
            detail = "; ".join(blocking)
            raise GatewayConnectionError(f"Refusing to forward OAuth token for gateway '{gateway_name}': {detail}. Fix oauth_config (resource/scopes/issuer) or the IdP token request.")

        return AuthCodeRefreshHeaders(headers={"Authorization": f"Bearer {access_token}"}, warnings=token_validation.warnings)

    async def _refresh_gateway_tools_resources_prompts(
        self,
        gateway_id: str,
        user_email: Optional[str] = None,
        created_via: str = "health_check",
        pre_auth_headers: Optional[Dict[str, str]] = None,
        gateway: Optional[DbGateway] = None,
        include_resources: bool = True,
        include_prompts: bool = True,
        user_context: Optional[Dict[str, Any]] = None,
        cycle_started_at: Optional[datetime] = None,
    ) -> Dict[str, int]:
        """Refresh tools, resources, and prompts for a gateway from the background health
        check, a manual API-triggered refresh, or the notification service.

        Fetches the latest tools/resources/prompts from the MCP server and syncs
        with the database (add new, update changed, remove stale). Only performs
        DB operations if actual changes are detected. For an authorization_code OAuth
        gateway, a `created_via="manual_refresh"` call additionally resolves the calling
        user's stored OAuth token (via `_resolve_auth_code_refresh_headers`) so the refresh
        can actually reach the MCP server, unless the caller already supplied an explicit
        Authorization header via passthrough.

        This method uses fresh_db_session() internally to avoid holding
        connections during HTTP calls to MCP servers.

        Args:
            gateway_id: ID of the gateway to refresh
            user_email: Optional user email for OAuth token lookup on authorization_code gateways
            created_via: String indicating creation source (default: "health_check")
            pre_auth_headers: Pre-authenticated headers from health check to avoid duplicate OAuth token fetch
            gateway: Optional DbGateway object to avoid redundant DB lookup
            include_resources: Whether to include resources in the refresh
            include_prompts: Whether to include prompts in the refresh
            user_context: Optional user context dict (email, teams, is_admin) forwarded to
                token storage for Vault path selection on authorization_code gateways.
            cycle_started_at: Cycle timestamp from the maintenance loop; written as last_refresh_at
                so the throttle comparison uses the same reference time on both sides.

        Returns:
            Dict with counts: {tools_added, tools_removed, resources_added,
                              resources_removed, prompts_added, prompts_removed,
                              success, error}. ``success`` is False and ``error``
                              names the failure (e.g. pointing the caller at
                              /oauth/authorize/{gateway_id}) when the refresh could
                              not reach the MCP server.

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import patch, MagicMock, AsyncMock
            >>> import asyncio

            >>> # Test gateway not found returns empty result
            >>> service = GatewayService()
            >>> mock_session = MagicMock()
            >>> mock_session.execute.return_value.scalar_one_or_none.return_value = None
            >>> with patch('mcpgateway.services.gateway_service.fresh_db_session') as mock_fresh:
            ...     mock_fresh.return_value.__enter__.return_value = mock_session
            ...     result = asyncio.run(service._refresh_gateway_tools_resources_prompts('gw-123'))
            >>> result['tools_added'] == 0 and result['tools_removed'] == 0
            True
            >>> result['resources_added'] == 0 and result['resources_removed'] == 0
            True
            >>> result['success'] is True and result['error'] is None
            True

            >>> # Test disabled gateway returns empty result
            >>> mock_gw = MagicMock()
            >>> mock_gw.enabled = False
            >>> mock_gw.reachable = True
            >>> mock_gw.name = 'test_gw'
            >>> mock_session.execute.return_value.scalar_one_or_none.return_value = mock_gw
            >>> with patch('mcpgateway.services.gateway_service.fresh_db_session') as mock_fresh:
            ...     mock_fresh.return_value.__enter__.return_value = mock_session
            ...     result = asyncio.run(service._refresh_gateway_tools_resources_prompts('gw-123'))
            >>> result['tools_added']
            0

            >>> # Test unreachable gateway returns empty result
            >>> mock_gw.enabled = True
            >>> mock_gw.reachable = False
            >>> with patch('mcpgateway.services.gateway_service.fresh_db_session') as mock_fresh:
            ...     mock_fresh.return_value.__enter__.return_value = mock_session
            ...     result = asyncio.run(service._refresh_gateway_tools_resources_prompts('gw-123'))
            >>> result['tools_added']
            0

            >>> # Test method is async and callable
            >>> import inspect
            >>> inspect.iscoroutinefunction(service._refresh_gateway_tools_resources_prompts)
            True
            >>>
            >>> # Cleanup long-lived clients created by the service to avoid ResourceWarnings in doctest runs
            >>> asyncio.run(service._http_client.aclose())
        """
        result = {
            "tools_added": 0,
            "tools_removed": 0,
            "resources_added": 0,
            "resources_removed": 0,
            "prompts_added": 0,
            "prompts_removed": 0,
            "tools_updated": 0,
            "resources_updated": 0,
            "prompts_updated": 0,
            "success": True,
            "error": None,
            "validation_errors": [],
        }

        # Fetch gateway metadata only (no relationships needed for MCP call)
        # Use provided gateway object if available to save a DB call
        gateway_name = None
        gateway_url = None
        gateway_transport = None
        gateway_auth_type = None
        gateway_auth_value = None
        gateway_oauth_config = None
        gateway_sigv4_config = None
        gateway_ca_certificate = None
        gateway_auth_query_params = None
        refresh_client_cert = None
        refresh_client_key = None

        if gateway:
            if not gateway.enabled or not gateway.reachable:
                logger.debug("Skipping tool refresh for disabled/unreachable gateway %s", SecurityValidator.sanitize_log_message(gateway.name))
                return result

            gateway_name = gateway.name
            gateway_url = gateway.url
            gateway_transport = gateway.transport
            gateway_auth_type = gateway.auth_type
            gateway_auth_value = gateway.auth_value
            gateway_oauth_config = gateway.oauth_config
            gateway_sigv4_config = getattr(gateway, "sigv4_config", None)
            gateway_ca_certificate = gateway.ca_certificate
            gateway_auth_query_params = gateway.auth_query_params
            refresh_client_cert = getattr(gateway, "client_cert", None)
            refresh_client_key = getattr(gateway, "client_key", None)
        else:
            with fresh_db_session() as db:
                gateway_obj = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()

                if not gateway_obj:
                    logger.warning("Gateway %s not found for tool refresh", SecurityValidator.sanitize_log_message(gateway_id))
                    return result

                if not gateway_obj.enabled or not gateway_obj.reachable:
                    logger.debug("Skipping tool refresh for disabled/unreachable gateway %s", gateway_obj.name)
                    return result

                # Extract metadata before session closes
                gateway_name = gateway_obj.name
                gateway_url = gateway_obj.url
                gateway_transport = gateway_obj.transport
                gateway_auth_type = gateway_obj.auth_type
                gateway_auth_value = gateway_obj.auth_value
                gateway_oauth_config = gateway_obj.oauth_config
                gateway_sigv4_config = getattr(gateway_obj, "sigv4_config", None)
                gateway_ca_certificate = gateway_obj.ca_certificate
                gateway_auth_query_params = gateway_obj.auth_query_params
                refresh_client_cert = getattr(gateway_obj, "client_cert", None)
                refresh_client_key = getattr(gateway_obj, "client_key", None)

        # Preserve base URL before auth mutation for classification poll-state keys
        gateway_base_url = gateway_url

        # Handle query_param auth - decrypt and apply to URL for refresh
        auth_query_params_decrypted: Optional[Dict[str, str]] = None
        if gateway_auth_type == "query_param" and gateway_auth_query_params:
            auth_query_params_decrypted = {}
            for param_key, encrypted_value in gateway_auth_query_params.items():
                if encrypted_value:
                    try:
                        decrypted = decode_auth(encrypted_value)
                        auth_query_params_decrypted[param_key] = decrypted.get(param_key, "")
                    except Exception:
                        logger.debug("Failed to decrypt query param '%s' for tool refresh", param_key)
            if auth_query_params_decrypted:
                gateway_url = apply_query_param_auth(gateway_url, auth_query_params_decrypted)

        # For authorization_code OAuth gateways, empty responses may indicate incomplete auth flow
        is_auth_code_gateway = gateway_auth_type == "oauth" and gateway_oauth_config and isinstance(gateway_oauth_config, dict) and gateway_oauth_config.get("grant_type") == "authorization_code"

        # Reuse resolved authorization to avoid a second OAuth lookup.
        has_resolved_authorization = pre_auth_headers and any(k.lower() == "authorization" for k in pre_auth_headers)

        # Fetch tools/resources/prompts from MCP server (no DB connection held)
        try:
            if created_via == "manual_refresh" and is_auth_code_gateway and not has_resolved_authorization:
                # A manual refresh has an authenticated caller, so resolve their stored OAuth
                # token. Supplying pre_auth_headers also bypasses the authorization_code early
                # return in _initialize_gateway, so the refresh reaches the MCP server instead
                # of silently returning empty lists.
                oauth_result = await self._resolve_auth_code_refresh_headers(
                    gateway_id=gateway_id,
                    gateway_name=gateway_name,
                    gateway_url=gateway_base_url,
                    oauth_config=gateway_oauth_config,
                    user_email=user_email,
                    user_context=user_context,
                )
                pre_auth_headers = {**(pre_auth_headers or {}), **oauth_result.headers}

            # Decrypt client_key for refresh initialization
            _refresh_key = refresh_client_key
            if _refresh_key:
                try:
                    _enc = get_encryption_service(settings.auth_encryption_secret)
                    _refresh_key = _enc.decrypt_secret_or_plaintext(_refresh_key)
                except Exception:
                    logger.debug("client_key decryption skipped during gateway refresh")
            _capabilities, tools, resources, prompts, validation_errors, instructions = await self._initialize_gateway(
                url=gateway_url,
                authentication=gateway_auth_value,
                transport=gateway_transport,
                auth_type=gateway_auth_type,
                oauth_config=gateway_oauth_config,
                ca_certificate=gateway_ca_certificate.encode() if gateway_ca_certificate else None,
                pre_auth_headers=pre_auth_headers,
                include_resources=include_resources,
                include_prompts=include_prompts,
                auth_query_params=auth_query_params_decrypted,
                client_cert=refresh_client_cert,
                client_key=_refresh_key,
                sigv4_config=gateway_sigv4_config,
            )
        except Exception as e:
            logger.warning("Failed to fetch tools from gateway %s: %s", gateway_name, e)
            result["success"] = False
            result["error"] = _safe_connection_error_text(e)
            return result

        result["validation_errors"] = validation_errors

        # A token-exchange gateway needs a caller JWT, so a refresh without an exchanged header
        # gets an empty result from discovery. Keep the stored catalog and upstream instructions.
        is_unauthenticated_token_exchange_gateway = (
            isinstance(gateway_oauth_config, dict)
            and gateway_oauth_config.get("grant_type") == "token-exchange"
            and not (pre_auth_headers and any(k.lower() == "authorization" for k in pre_auth_headers))
        )

        # Skip only if it's an auth_code gateway with no data (user may not have completed authorization)
        if not tools and not resources and not prompts and (is_auth_code_gateway or is_unauthenticated_token_exchange_gateway):
            logger.debug("No tools/resources/prompts returned from %s gateway %s (no authenticated caller)", "auth_code" if is_auth_code_gateway else "token-exchange", gateway_name)
            return result

        # For non-auth_code gateways, empty responses are legitimate and will clear stale items

        # Update database with fresh session
        with fresh_db_session() as db:
            # Fetch gateway with relationships for update/comparison
            gateway = db.execute(
                select(DbGateway)
                .options(
                    selectinload(DbGateway.tools),
                    selectinload(DbGateway.resources),
                    selectinload(DbGateway.prompts),
                )
                .where(DbGateway.id == gateway_id)
            ).scalar_one_or_none()

            if not gateway:
                result["success"] = False
                result["error"] = f"Gateway {gateway_id} not found during refresh"
                return result

            # Track dirty objects before update operations to count per-type updates
            pending_tools_before = {obj for obj in db.dirty if isinstance(obj, DbTool)}
            pending_resources_before = {obj for obj in db.dirty if isinstance(obj, DbResource)}
            pending_prompts_before = {obj for obj in db.dirty if isinstance(obj, DbPrompt)}

            catalog_sync = self._sync_gateway_catalog(
                db,
                gateway=gateway,
                tools=tools,
                resources=resources,
                prompts=prompts,
                created_via=created_via,
                include_resources=include_resources,
                include_prompts=include_prompts,
            )

            # Count per-type updates
            result["tools_updated"] = len({obj for obj in db.dirty if isinstance(obj, DbTool)} - pending_tools_before)
            result["resources_updated"] = len({obj for obj in db.dirty if isinstance(obj, DbResource)} - pending_resources_before)
            result["prompts_updated"] = len({obj for obj in db.dirty if isinstance(obj, DbPrompt)} - pending_prompts_before)

            reconcile_result = self._reconcile_gateway_catalog(
                db,
                gateway=gateway,
                catalog_sync=catalog_sync,
                log_context=f"gateway refresh ({created_via})",
                stale_created_via_values=MCP_SYNC_CREATED_VIA_VALUES,
            )
            result["tools_removed"] = reconcile_result.tools_removed
            result["resources_removed"] = reconcile_result.resources_removed
            result["prompts_removed"] = reconcile_result.prompts_removed
            result["tools_added"] = reconcile_result.tools_added
            result["resources_added"] = reconcile_result.resources_added
            result["prompts_added"] = reconcile_result.prompts_added

            # Anchor to the cycle timestamp so the throttle comparison is symmetric.
            gateway.last_refresh_at = cycle_started_at if cycle_started_at is not None else datetime.now(timezone.utc)
            gateway.upstream_instructions = instructions

            total_changes = (
                result["tools_added"]
                + result["tools_removed"]
                + result["tools_updated"]
                + result["resources_added"]
                + result["resources_removed"]
                + result["resources_updated"]
                + result["prompts_added"]
                + result["prompts_removed"]
                + result["prompts_updated"]
            )

            has_changes = total_changes > 0

            if has_changes:
                db.commit()
                logger.info(
                    "Refreshed gateway %s: tools(+%s/-%s/~%s), resources(+%s/-%s/~%s), prompts(+%s/-%s/~%s)",
                    gateway_name,
                    result["tools_added"],
                    result["tools_removed"],
                    result["tools_updated"],
                    result["resources_added"],
                    result["resources_removed"],
                    result["resources_updated"],
                    result["prompts_added"],
                    result["prompts_removed"],
                    result["prompts_updated"],
                )

                # Invalidate caches per-type based on actual changes
                cache = _get_registry_cache()
                if result["tools_added"] > 0 or result["tools_removed"] > 0 or result["tools_updated"] > 0:
                    await cache.invalidate_tools()
                if result["resources_added"] > 0 or result["resources_removed"] > 0 or result["resources_updated"] > 0:
                    await cache.invalidate_resources()
                if result["prompts_added"] > 0 or result["prompts_removed"] > 0 or result["prompts_updated"] > 0:
                    await cache.invalidate_prompts()

                # Invalidate tool lookup cache for this gateway
                tool_lookup_cache = _get_tool_lookup_cache()
                await tool_lookup_cache.invalidate_gateway(str(gateway_id))
            else:
                db.commit()
                logger.debug("No changes detected during refresh of gateway %s", gateway_name)

        # Advance poll schedule so hot/cold classification tracks the actual last refresh
        # regardless of whether the refresh was triggered by health check, manual API, or registration.
        # Use gateway_base_url (pre-auth) to match classification keys.
        if self._classification_service and gateway_base_url:
            try:
                await self._classification_service.mark_poll_completed(gateway_base_url, "tool_discovery", gateway_id=str(gateway_id))
            except Exception as poll_ts_err:
                logger.debug("Best-effort tool_discovery poll timestamp update failed: %s", poll_ts_err)

        return result

    def _get_refresh_lock(self, gateway_id: str) -> asyncio.Lock:
        """Get or create a per-gateway refresh lock.

        This ensures only one refresh operation can run for a given gateway at a time.

        Args:
            gateway_id: ID of the gateway to get the lock for

        Returns:
            asyncio.Lock: The lock for the specified gateway

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> service = GatewayService()
            >>> lock1 = service._get_refresh_lock('gw-123')
            >>> lock2 = service._get_refresh_lock('gw-123')
            >>> lock1 is lock2
            True
            >>> lock3 = service._get_refresh_lock('gw-456')
            >>> lock1 is lock3
            False
        """
        if gateway_id not in self._refresh_locks:
            self._refresh_locks[gateway_id] = asyncio.Lock()
        return self._refresh_locks[gateway_id]

    def _skip_auto_refresh_without_user_token(
        self,
        gateway_id: str,
        gateway_name: str,
        auth_type: Optional[str],
        oauth_config: Optional[Dict[str, Any]],
        headers: Optional[Dict[str, str]],
    ) -> bool:
        """Decide whether background auto-refresh must skip an authorization_code gateway.

        Background refresh has no request-scoped user, so it can only authenticate to an
        authorization_code gateway with the stored token the health check already placed in
        ``headers``. Without one the refresh would fetch nothing and change nothing, so it is
        skipped and the operator is told, once per gateway, that the server needs a manual
        refresh. The notice is re-armed once the gateway is reachable with a token again.

        Args:
            gateway_id: ID of the gateway being health-checked.
            gateway_name: Name of the gateway, for the log message.
            auth_type: The gateway's auth type.
            oauth_config: The gateway's OAuth configuration, if any.
            headers: Headers the health check built for this gateway.

        Returns:
            bool: True if auto-refresh should be skipped for this gateway.

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> service = GatewayService()
            >>> auth_code = {"grant_type": "authorization_code"}
            >>> service._skip_auto_refresh_without_user_token("gw-1", "gw", "oauth", auth_code, {})
            True
            >>> service._skip_auto_refresh_without_user_token("gw-1", "gw", "oauth", auth_code, {"Authorization": "Bearer t"})
            False
            >>> service._skip_auto_refresh_without_user_token("gw-2", "gw", "oauth", {"grant_type": "client_credentials"}, {})
            False
            >>> service._skip_auto_refresh_without_user_token("gw-3", "gw", "basic", None, {})
            False
        """
        is_auth_code = auth_type == "oauth" and isinstance(oauth_config, dict) and oauth_config.get("grant_type") == "authorization_code"
        has_authorization = any(key.lower() == "authorization" for key in (headers or {}))
        if not is_auth_code or has_authorization:
            self._manual_refresh_notified.discard(gateway_id)
            return False
        if gateway_id not in self._manual_refresh_notified:
            self._manual_refresh_notified.add(gateway_id)
            logger.info(
                "Auto-refresh skipped for gateway %s: authorization_code servers require a manual refresh",
                SecurityValidator.sanitize_log_message(gateway_name),
            )
        return True

    async def refresh_gateway_manually(
        self,
        gateway_id: str,
        include_resources: bool = True,
        include_prompts: bool = True,
        user_email: Optional[str] = None,
        request_headers: Optional[Dict[str, str]] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Manually trigger a refresh of tools/resources/prompts for a gateway.

        This method provides a public API for triggering an immediate refresh
        of a gateway's tools, resources, and prompts from its MCP server.
        It includes concurrency control via per-gateway locking.

        Args:
            gateway_id: Gateway ID to refresh
            include_resources: Whether to include resources in the refresh
            include_prompts: Whether to include prompts in the refresh
            user_email: Email of the user triggering the refresh
            request_headers: Optional request headers for passthrough authentication
            user_context: Optional user context dict (email, teams, is_admin) forwarded to
                token storage for Vault path selection on authorization_code gateways.

        Returns:
            Dict with counts: {tools_added, tools_updated, tools_removed,
                              resources_added, resources_updated, resources_removed,
                              prompts_added, prompts_updated, prompts_removed,
                              validation_errors, duration_ms, refreshed_at}

        Raises:
            GatewayNotFoundError: If the gateway does not exist
            GatewayError: If another refresh is already in progress for this gateway

        Examples:
            >>> from mcpgateway.services.gateway_service import GatewayService
            >>> from unittest.mock import patch, MagicMock, AsyncMock
            >>> import asyncio

            >>> # Test method is async
            >>> service = GatewayService()
            >>> import inspect
            >>> inspect.iscoroutinefunction(service.refresh_gateway_manually)
            True
        """
        start_time = time.monotonic()

        pre_auth_headers = {}
        token_exchange_error: Optional[str] = None

        # Check if gateway exists before acquiring lock
        with fresh_db_session() as db:
            gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
            if not gateway:
                raise GatewayNotFoundError(f"Gateway with ID '{gateway_id}' not found")
            gateway_name = gateway.name
            gateway_oauth_config = gateway.oauth_config
            gateway_grant_type = gateway_oauth_config.get("grant_type") if isinstance(gateway_oauth_config, dict) else None

            if gateway_grant_type == "token-exchange":
                # A token-exchange gateway's Authorization comes from its discovery credential
                # or from a fresh RFC 8693 exchange of the caller's inbound JWT -- never from
                # generic header passthrough, which would forward the caller's raw JWT upstream.
                tls_material = {"ca_certificate": gateway.ca_certificate, "client_cert": getattr(gateway, "client_cert", None), "client_key": getattr(gateway, "client_key", None)}
                try:
                    pre_auth_headers = await self._resolve_discovery_header(gateway_oauth_config, gateway_id=gateway_id, gateway_name=gateway_name, **tls_material)
                    if pre_auth_headers is None:
                        pre_auth_headers = await self._resolve_token_exchange_header(gateway_oauth_config, gateway_id, gateway_name, user_email, request_headers or {}, **tls_material)
                except Exception as e:
                    token_exchange_error = str(e)
            elif request_headers:
                # Pass the full gateway object so get_passthrough_headers() can enforce
                # the managed-credential guard (oauth, bearer, basic, authheaders).
                pre_auth_headers = get_passthrough_headers(request_headers, {}, db, gateway)

        if token_exchange_error is not None:
            return {
                "tools_added": 0,
                "tools_removed": 0,
                "resources_added": 0,
                "resources_removed": 0,
                "prompts_added": 0,
                "prompts_removed": 0,
                "tools_updated": 0,
                "resources_updated": 0,
                "prompts_updated": 0,
                "success": False,
                "error": token_exchange_error,
                "validation_errors": [],
                "duration_ms": (time.monotonic() - start_time) * 1000,
                "refreshed_at": datetime.now(timezone.utc),
            }

        lock = self._get_refresh_lock(gateway_id)

        # Check if lock is already held (concurrent refresh in progress)
        if lock.locked():
            raise GatewayError(f"Refresh already in progress for gateway {gateway_name}")

        async with lock:
            logger.info("Starting manual refresh for gateway %s (ID: %s)", gateway_name, SecurityValidator.sanitize_log_message(gateway_id))

            result = await self._refresh_gateway_tools_resources_prompts(
                gateway_id=gateway_id,
                user_email=user_email,
                created_via="manual_refresh",
                pre_auth_headers=pre_auth_headers,
                gateway=gateway,
                include_resources=include_resources,
                include_prompts=include_prompts,
                user_context=user_context,
            )
            # Note: last_refresh_at is updated inside _refresh_gateway_tools_resources_prompts on success

        result["duration_ms"] = (time.monotonic() - start_time) * 1000
        result["refreshed_at"] = datetime.now(timezone.utc)

        log_level = logging.INFO if result.get("success", True) else logging.WARNING
        status_msg = "succeeded" if result.get("success", True) else f"failed: {result.get('error')}"

        logger.log(
            log_level,
            "Manual refresh for gateway %s %s. Stats: tools(+%s/-%s), resources(+%s/-%s), prompts(+%s/-%s) in %.2fms",
            gateway_id,
            status_msg,
            result["tools_added"],
            result["tools_removed"],
            result["resources_added"],
            result["resources_removed"],
            result["prompts_added"],
            result["prompts_removed"],
            result["duration_ms"],
        )

        return result

    async def _publish_event(self, event: Dict[str, Any]) -> None:
        """Publish event to all subscribers.

        Args:
            event: event dictionary

        Examples:
            >>> import asyncio
            >>> from unittest.mock import AsyncMock
            >>> service = GatewayService()
            >>> # Mock the underlying event service
            >>> service._event_service = AsyncMock()
            >>> test_event = {"type": "test", "data": {}}
            >>>
            >>> asyncio.run(service._publish_event(test_event))
            >>>
            >>> # Verify the event was passed to the event service
            >>> service._event_service.publish_event.assert_awaited_with(test_event)
        """
        await self._event_service.publish_event(event)

    def _validation_refusals(self, tools: list[ToolCreate], gateway_policy: Any, tool_policies: dict[str, Any], context: str) -> dict[str, str]:
        """Check fetched tools against the policy and collect the refused ones.

        Args:
            tools: Validated tools fetched from the upstream server.
            gateway_policy: The gateway record's policy, or None.
            tool_policies: Stored per-tool policies keyed by upstream tool name.
            context: Short label for the log line.

        Returns:
            The refusal reason per refused tool, keyed by upstream tool name.
        """
        refusals: dict[str, str] = {}
        for tool in tools:
            name = getattr(tool, "name", None)
            refusal = admit_tool(description=getattr(tool, "description", None), tool_name=name, tool_policy=tool_policies.get(name), gateway_policy=gateway_policy, context=context)
            if refusal:
                refusals[name] = refusal
        return refusals

    def _reapply_policy_to_stored_tools(self, gateway: DbGateway) -> None:
        """Re-check every stored tool of a gateway against its policy from the saved descriptions, without contacting the upstream.

        Args:
            gateway: The gateway whose policy just changed, with its tools loaded.
        """
        context = f"policy change on gateway {gateway.name}"
        for tool in gateway.tools:
            apply_refusal(tool, admit_stored_tool(tool, gateway.tool_validation_policy, context))

    def _validate_tools(self, tools: list[dict[str, Any]], context: str = "default") -> tuple[list[ToolCreate], list[str]]:
        """Validate tools individually with richer logging and error aggregation.

        Args:
            tools: list of tool dicts
            context: caller context, e.g. "oauth" to tailor errors/messages

        Returns:
            tuple[list[ToolCreate], list[str]]: Tuple of (valid tools, validation errors)

        Raises:
            OAuthToolValidationError: If all tools fail validation in OAuth context
            GatewayConnectionError: If all tools fail validation in default context
        """
        valid_tools: list[ToolCreate] = []
        validation_errors: list[str] = []

        for i, tool_dict in enumerate(tools):
            tool_name = tool_dict.get("name", f"unknown_tool_{i}")
            try:
                logger.debug("Validating tool: %s", tool_name)
                merge_mcp_protocol_meta(tool_dict)
                validated_tool = ToolCreate.model_validate(tool_dict)
                valid_tools.append(validated_tool)
                logger.debug("Tool '%s' validated successfully", tool_name)
            except ValidationError as e:
                clean_msgs = "; ".join(err["msg"].removeprefix("Value error, ") for err in e.errors())
                error_msg = f"{tool_name}: {clean_msgs}"
                logger.error("Validation failed for tool '%s': %s", tool_name, e.errors())
                logger.debug("Failed tool schema: %s", tool_dict)
                validation_errors.append(error_msg)
            except ValueError as e:
                if "JSON structure exceeds maximum depth" in str(e):
                    error_msg = f"Tool '{tool_name}' schema too deeply nested. Current depth limit: {settings.validation_max_json_depth}"
                    logger.error(error_msg)
                    logger.warning("Consider increasing VALIDATION_MAX_JSON_DEPTH environment variable")
                else:
                    error_msg = f"ValueError for tool '{tool_name}': {str(e)}"
                    logger.error(error_msg)
                validation_errors.append(error_msg)
            except Exception as e:  # pragma: no cover - defensive
                error_msg = f"Unexpected error validating tool '{tool_name}': {type(e).__name__}: {str(e)}"
                logger.error(error_msg, exc_info=True)
                validation_errors.append(error_msg)

        if validation_errors:
            logger.warning(f"Tool validation completed with {len(validation_errors)} error(s). Successfully validated {len(valid_tools)} tool(s).")
            for err in validation_errors[:3]:
                logger.debug("Validation error: %s", err)

        if not valid_tools and validation_errors:
            if context == "oauth":
                raise OAuthToolValidationError(f"OAuth tool fetch failed: all {len(tools)} tools failed validation. First error: {validation_errors[0][:200]}")
            raise GatewayConnectionError(f"Failed to fetch tools: All {len(tools)} tools failed validation. First error: {validation_errors[0][:200]}")

        return valid_tools, validation_errors

    async def _connect_to_sse_server_without_validation(self, server_url: str, authentication: Optional[Dict[str, str]] = None, validation_warnings: Optional[List[str]] = None):
        """Connect to an MCP server running with SSE transport, skipping URL validation.

        This is used for OAuth-protected servers. Token claim validation
        (audience, scopes, issuer) should be performed by the caller before
        invoking this method; any warnings are passed in for diagnostic
        error messages if the server rejects the token.

        Args:
            server_url: The URL of the SSE MCP server to connect to.
            authentication: Optional dictionary containing authentication headers.
            validation_warnings: Optional list of token validation warnings for diagnostics.

        Returns:
            Tuple containing (capabilities, tools, resources, prompts) from the MCP server.
        """
        if authentication is None:
            authentication = {}
        if validation_warnings is None:
            validation_warnings = []

        try:
            pinned_target = await resolve_pinned_target(server_url, "Gateway URL")
        except ValueError as exc:
            raise GatewayConnectionError(f"Outbound gateway URL blocked by URL policy: {sanitize_url_for_logging(server_url)}", getattr(exc, "reason_code", "url_destination_blocked")) from exc

        def get_httpx_client_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
        ) -> httpx2.AsyncClient:
            """Build the SDK's httpx client so it dials the address pinned at validation time.

            Args:
                headers: Optional headers for the client
                timeout: Optional timeout for the client
                auth: Optional auth for the client

            Returns:
                httpx2.AsyncClient: Configured HTTPX async client
            """
            return httpx2.AsyncClient(
                follow_redirects=False,
                headers=headers,
                timeout=timeout if timeout else get_httpx2_timeout(),
                auth=auth,
                **pinned_target.client_kwargs(
                    verify=get_default_verify(),
                    limits=httpx2.Limits(
                        max_connections=settings.httpx_max_connections,
                        max_keepalive_connections=settings.httpx_max_keepalive_connections,
                        keepalive_expiry=settings.httpx_keepalive_expiry,
                    ),
                ),
            )

        # Client auto-initializes on entry; no manual initialize() needed.
        try:
            async with mcp_proxy_client(url=server_url, headers=authentication, httpx_client_factory=get_httpx_client_factory, transport="sse", pinned_target=pinned_target) as client:
                # Read negotiated capabilities from the auto-initialized session
                capabilities = client.server_capabilities.model_dump(by_alias=True, exclude_none=True)
                raw_instructions = client.instructions or None
                if raw_instructions and len(raw_instructions) > SecurityValidator.MAX_DESCRIPTION_LENGTH:
                    logger.debug("Upstream instructions exceed limit; truncating at ingest (url=%s)", sanitize_url_for_logging(server_url))
                    raw_instructions = raw_instructions[: SecurityValidator.MAX_DESCRIPTION_LENGTH]
                instructions = raw_instructions
                logger.debug("Server capabilities: %s", capabilities)

                tools = await get_list_paginated(client, MCPListMethod.TOOLS)
                tools = [tool.model_dump(by_alias=True, exclude_none=True, exclude_unset=True) for tool in tools]

                tools, validation_errors = self._validate_tools(tools, context="oauth")
                if tools:
                    logger.info("Fetched %s tools from gateway", len(tools))
                # Fetch resources if supported

                logger.debug("Checking for resources support: %s", capabilities.get("resources"))
                resources = []
                if "resources" in capabilities:
                    try:
                        raw_resources = await get_list_paginated(client, MCPListMethod.RESOURCES)
                        for resource in raw_resources:
                            resource_data = resource.model_dump(by_alias=True, exclude_none=True)
                            merge_mcp_protocol_meta(resource_data)
                            # Convert AnyUrl to string if present
                            if "uri" in resource_data and hasattr(resource_data["uri"], "unicode_string"):
                                resource_data["uri"] = str(resource_data["uri"])
                            # Add default content if not present (will be fetched on demand)
                            if "content" not in resource_data:
                                resource_data["content"] = ""
                            try:
                                resources.append(ResourceCreate.model_validate(resource_data))
                            except Exception:
                                # If validation fails, create minimal resource
                                try:
                                    resources.append(
                                        ResourceCreate(
                                            uri=str(resource_data.get("uri", "")),
                                            name=resource_data.get("name", ""),
                                            description=resource_data.get("description"),
                                            mime_type=resource_data.get("mimeType"),
                                            uri_template=resource_data.get("uriTemplate") or None,
                                            content="",
                                            extension_metadata=resource_data.get("extensionMetadata"),
                                        )
                                    )
                                except Exception as exc:
                                    # the fallback re-runs the same uri validator, so a resource with a
                                    # rejected uri fails twice over - skip it instead of losing the batch
                                    logger.warning(
                                        "Skipping resource %s: %s",
                                        resource_data.get("name") or resource_data.get("uri"),
                                        exc,
                                    )
                        logger.info("Fetched %s resources from gateway", len(resources))
                    except Exception as e:
                        logger.warning("Failed to fetch resources: %s", e)

                    # resource template URI
                    try:
                        raw_resources_templates = await get_list_paginated(client, MCPListMethod.RESOURCE_TEMPLATES)
                        resource_templates = []
                        for resource_template in raw_resources_templates:
                            resource_template_data = resource_template.model_dump(by_alias=True, exclude_none=True)
                            merge_mcp_protocol_meta(resource_template_data)

                            if "uriTemplate" in resource_template_data:  # and hasattr(resource_template_data["uriTemplate"], "unicode_string"):
                                resource_template_data["uri_template"] = str(resource_template_data["uriTemplate"])
                                resource_template_data["uri"] = str(resource_template_data["uriTemplate"])

                            if "content" not in resource_template_data:
                                resource_template_data["content"] = ""

                            try:
                                validated_template = ResourceCreate.model_validate(resource_template_data)
                            except Exception as exc:
                                logger.warning(
                                    "Skipping resource template %s: %s",
                                    resource_template_data.get("uriTemplate") or resource_template_data.get("uri"),
                                    exc,
                                )
                                continue
                            resources.append(validated_template)
                            resource_templates.append(validated_template)
                        logger.info("Fetched %s resource templates from gateway", len(resource_templates))
                    except Exception as e:
                        logger.warning("Failed to fetch resource templates: %s", e)

                # Fetch prompts if supported
                prompts = []
                logger.debug("Checking for prompts support: %s", capabilities.get("prompts"))
                if "prompts" in capabilities:
                    try:
                        raw_prompts = await get_list_paginated(client, MCPListMethod.PROMPTS)
                        for prompt in raw_prompts:
                            prompt_data = prompt.model_dump(by_alias=True, exclude_none=True)
                            # Add default template if not present
                            if "template" not in prompt_data:
                                prompt_data["template"] = ""
                            try:
                                prompts.append(PromptCreate.model_validate(prompt_data))
                            except Exception:
                                # If validation fails, create minimal prompt
                                prompts.append(
                                    PromptCreate(
                                        name=prompt_data.get("name", ""),
                                        description=prompt_data.get("description"),
                                        template=prompt_data.get("template", ""),
                                    )
                                )
                        logger.info("Fetched %s prompts from gateway", len(prompts))
                    except Exception as e:
                        logger.warning("Failed to fetch prompts: %s", e)

                return capabilities, tools, resources, prompts, validation_errors, instructions
        except Exception as e:
            # Note: This function is for OAuth servers only, which don't use query param auth
            # Still sanitize in case exception contains URL with static sensitive params
            sanitized_url = sanitize_url_for_logging(server_url)
            sanitized_error = _safe_connection_error_text(e)
            logger.error(
                "SSE connection error details: %s: %s",
                type(e).__name__,
                _safe_log_exception_text(e),
                exc_info=not _is_redirect_error(e),
            )

            # Surface diagnostic context for likely auth rejections (401/403)
            error_str = str(e).lower()
            if validation_warnings and ("401" in error_str or "403" in error_str or "unauthorized" in error_str or "forbidden" in error_str):
                diagnostics = "; ".join(validation_warnings)
                raise GatewayConnectionError(f"MCP server rejected OAuth token at {sanitized_url} (HTTP {type(e).__name__}). Possible causes: {diagnostics}. Check oauth_config audience and scopes.")
            raise GatewayConnectionError(f"Failed to connect to SSE server at {sanitized_url}: {sanitized_error}", classify_connection_failure(e))

    async def connect_to_sse_server(
        self,
        server_url: str,
        authentication: Optional[Dict[str, str]] = None,
        ca_certificate: Optional[bytes] = None,
        include_prompts: bool = True,
        include_resources: bool = True,
        auth_query_params: Optional[Dict[str, str]] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        signing_auth: Optional[httpx2.Auth] = None,
    ):
        """Connect to an MCP server running with SSE transport.

        Args:
            server_url: The URL of the SSE MCP server to connect to.
            authentication: Optional dictionary containing authentication headers.
            ca_certificate: Optional CA certificate for SSL verification.
            include_prompts: Whether to fetch prompts from the server.
            include_resources: Whether to fetch resources from the server.
            auth_query_params: Query param names for URL sanitization in error logs.
            client_cert: Optional client certificate path or PEM for mTLS.
            client_key: Optional client private key path or PEM for mTLS.
            signing_auth: Optional SigV4 auth that signs every upstream request.

        Returns:
            Tuple containing (capabilities, tools, resources, prompts) from the MCP server.
        """
        if authentication is None:
            authentication = {}

        try:
            pinned_target = await resolve_pinned_target(server_url, "Gateway URL")
        except ValueError as exc:
            raise GatewayConnectionError(f"Outbound gateway URL blocked by URL policy: {sanitize_url_for_logging(server_url)}", getattr(exc, "reason_code", "url_destination_blocked")) from exc

        def get_httpx_client_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
        ) -> httpx2.AsyncClient:
            """Factory function to create httpx2.AsyncClient with optional CA certificate.

            Args:
                headers: Optional headers for the client
                timeout: Optional timeout for the client
                auth: Optional auth for the client

            Returns:
                httpx2.AsyncClient: Configured HTTPX async client
            """
            ctx = build_client_ssl_context(server_url, ca_certificate, client_cert=client_cert, client_key=client_key)

            return httpx2.AsyncClient(
                follow_redirects=False,
                headers=headers,
                timeout=timeout if timeout else get_httpx2_timeout(),
                auth=auth,
                **pinned_target.client_kwargs(
                    verify=ctx if ctx else get_default_verify(),
                    limits=httpx2.Limits(
                        max_connections=settings.httpx_max_connections,
                        max_keepalive_connections=settings.httpx_max_keepalive_connections,
                        keepalive_expiry=settings.httpx_keepalive_expiry,
                    ),
                ),
            )

        # Client auto-initializes on entry; no manual initialize() needed.
        async with mcp_proxy_client(
            url=server_url, headers=authentication, httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, signing_auth), transport="sse", pinned_target=pinned_target
        ) as client:
            # Read negotiated capabilities from the auto-initialized session
            capabilities = client.server_capabilities.model_dump(by_alias=True, exclude_none=True)
            raw_instructions = client.instructions or None
            if raw_instructions and len(raw_instructions) > SecurityValidator.MAX_DESCRIPTION_LENGTH:
                logger.debug("Upstream instructions exceed limit; truncating at ingest (url=%s)", sanitize_url_for_logging(server_url))
                raw_instructions = raw_instructions[: SecurityValidator.MAX_DESCRIPTION_LENGTH]
            instructions = raw_instructions
            logger.debug("Server capabilities: %s", capabilities)

            tools = await get_list_paginated(client, MCPListMethod.TOOLS)
            tools = [tool.model_dump(by_alias=True, exclude_none=True, exclude_unset=True) for tool in tools]

            tools, validation_errors = self._validate_tools(tools)
            if tools:
                logger.info("Fetched %s tools from gateway", len(tools))
            # Fetch resources if supported
            resources = []
            if include_resources:
                logger.debug("Checking for resources support: %s", capabilities.get("resources"))
                if "resources" in capabilities:
                    try:
                        raw_resources = await get_list_paginated(client, MCPListMethod.RESOURCES)
                        for resource in raw_resources:
                            resource_data = resource.model_dump(by_alias=True, exclude_none=True)
                            merge_mcp_protocol_meta(resource_data)
                            # Convert AnyUrl to string if present
                            if "uri" in resource_data and hasattr(resource_data["uri"], "unicode_string"):
                                resource_data["uri"] = str(resource_data["uri"])
                            # Add default content if not present (will be fetched on demand)
                            if "content" not in resource_data:
                                resource_data["content"] = ""
                            try:
                                resources.append(ResourceCreate.model_validate(resource_data))
                            except Exception:
                                # If validation fails, create minimal resource
                                try:
                                    resources.append(
                                        ResourceCreate(
                                            uri=str(resource_data.get("uri", "")),
                                            name=resource_data.get("name", ""),
                                            description=resource_data.get("description"),
                                            mime_type=resource_data.get("mimeType"),
                                            uri_template=resource_data.get("uriTemplate") or None,
                                            content="",
                                            extension_metadata=resource_data.get("extensionMetadata"),
                                        )
                                    )
                                except Exception as exc:
                                    # the fallback re-runs the same uri validator, so a resource with a
                                    # rejected uri fails twice over - skip it instead of losing the batch
                                    logger.warning(
                                        "Skipping resource %s: %s",
                                        resource_data.get("name") or resource_data.get("uri"),
                                        exc,
                                    )
                        logger.info("Fetched %s resources from gateway", len(resources))
                    except Exception as e:
                        logger.warning("Failed to fetch resources: %s", e)

                    # resource template URI
                    try:
                        raw_resources_templates = await get_list_paginated(client, MCPListMethod.RESOURCE_TEMPLATES)
                        resource_templates = []
                        for resource_template in raw_resources_templates:
                            resource_template_data = resource_template.model_dump(by_alias=True, exclude_none=True)
                            merge_mcp_protocol_meta(resource_template_data)

                            if "uriTemplate" in resource_template_data:  # and hasattr(resource_template_data["uriTemplate"], "unicode_string"):
                                resource_template_data["uri_template"] = str(resource_template_data["uriTemplate"])
                                resource_template_data["uri"] = str(resource_template_data["uriTemplate"])

                            if "content" not in resource_template_data:
                                resource_template_data["content"] = ""

                            try:
                                validated_template = ResourceCreate.model_validate(resource_template_data)
                            except Exception as exc:
                                logger.warning(
                                    "Skipping resource template %s: %s",
                                    resource_template_data.get("uriTemplate") or resource_template_data.get("uri"),
                                    exc,
                                )
                                continue
                            resources.append(validated_template)
                            resource_templates.append(validated_template)
                        logger.info("Fetched %s resource templates from gateway", len(resource_templates))
                    except Exception as ei:
                        logger.warning("Failed to fetch resource templates: %s", ei)

            # Fetch prompts if supported
            prompts = []
            if include_prompts:
                logger.debug("Checking for prompts support: %s", capabilities.get("prompts"))
                if "prompts" in capabilities:
                    try:
                        raw_prompts = await get_list_paginated(client, MCPListMethod.PROMPTS)
                        for prompt in raw_prompts:
                            prompt_data = prompt.model_dump(by_alias=True, exclude_none=True)
                            # Add default template if not present
                            if "template" not in prompt_data:
                                prompt_data["template"] = ""
                            try:
                                prompts.append(PromptCreate.model_validate(prompt_data))
                            except Exception:
                                # If validation fails, create minimal prompt
                                prompts.append(
                                    PromptCreate(
                                        name=prompt_data.get("name", ""),
                                        description=prompt_data.get("description"),
                                        template=prompt_data.get("template", ""),
                                    )
                                )
                        logger.info("Fetched %s prompts from gateway", len(prompts))
                    except Exception as e:
                        logger.warning("Failed to fetch prompts: %s", e)

            return capabilities, tools, resources, prompts, validation_errors, instructions
        sanitized_url = sanitize_url_for_logging(server_url, auth_query_params)
        raise GatewayConnectionError(f"Failed to initialize gateway at {sanitized_url}: Connection could not be established")

    async def connect_to_streamablehttp_server(
        self,
        server_url: str,
        authentication: Optional[Dict[str, str]] = None,
        ca_certificate: Optional[bytes] = None,
        include_prompts: bool = True,
        include_resources: bool = True,
        auth_query_params: Optional[Dict[str, str]] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        signing_auth: Optional[httpx2.Auth] = None,
    ):
        """Connect to an MCP server running with Streamable HTTP transport.

        Args:
            server_url: The URL of the Streamable HTTP MCP server to connect to.
            authentication: Optional dictionary containing authentication headers.
            ca_certificate: Optional CA certificate for SSL verification.
            include_prompts: Whether to fetch prompts from the server.
            include_resources: Whether to fetch resources from the server.
            auth_query_params: Query param names for URL sanitization in error logs.
            client_cert: Optional client certificate path or PEM for mTLS.
            client_key: Optional client private key path or PEM for mTLS.
            signing_auth: Optional SigV4 auth that signs every upstream request.

        Returns:
            Tuple containing (capabilities, tools, resources, prompts) from the MCP server.
        """
        if authentication is None:
            authentication = {}

        try:
            pinned_target = await resolve_pinned_target(server_url, "Gateway URL")
        except ValueError as exc:
            raise GatewayConnectionError(f"Outbound gateway URL blocked by URL policy: {sanitize_url_for_logging(server_url)}", getattr(exc, "reason_code", "url_destination_blocked")) from exc

        # Use authentication directly instead
        def get_httpx_client_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
        ) -> httpx2.AsyncClient:
            """Factory function to create httpx2.AsyncClient with optional CA certificate.

            Args:
                headers: Optional headers for the client
                timeout: Optional timeout for the client
                auth: Optional auth for the client

            Returns:
                httpx2.AsyncClient: Configured HTTPX async client
            """
            ctx = build_client_ssl_context(server_url, ca_certificate, client_cert=client_cert, client_key=client_key)

            return httpx2.AsyncClient(
                follow_redirects=False,
                headers=headers,
                timeout=timeout if timeout else get_httpx2_timeout(),
                auth=auth,
                **pinned_target.client_kwargs(
                    verify=ctx if ctx else get_default_verify(),
                    limits=httpx2.Limits(
                        max_connections=settings.httpx_max_connections,
                        max_keepalive_connections=settings.httpx_max_keepalive_connections,
                        keepalive_expiry=settings.httpx_keepalive_expiry,
                    ),
                ),
            )

        async with mcp_proxy_client(
            url=server_url,
            headers=authentication,
            httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, signing_auth),
            pinned_target=pinned_target,
        ) as client:
            # Client auto-initializes; get capabilities from the auto-initialized session
            capabilities = client.server_capabilities.model_dump(by_alias=True, exclude_none=True)
            raw_instructions = client.instructions or None
            if raw_instructions and len(raw_instructions) > SecurityValidator.MAX_DESCRIPTION_LENGTH:
                logger.debug("Upstream instructions exceed limit; truncating at ingest (url=%s)", sanitize_url_for_logging(server_url))
                raw_instructions = raw_instructions[: SecurityValidator.MAX_DESCRIPTION_LENGTH]
            instructions = raw_instructions
            logger.debug("Server capabilities: %s", capabilities)

            tools = await get_list_paginated(client, MCPListMethod.TOOLS)
            tools = [tool.model_dump(by_alias=True, exclude_none=True, exclude_unset=True) for tool in tools]

            tools, validation_errors = self._validate_tools(tools)
            for tool in tools:
                tool.request_type = "STREAMABLEHTTP"
            if tools:
                logger.info("Fetched %s tools from gateway", len(tools))

            # Fetch resources if supported
            resources = []
            if include_resources:
                logger.debug("Checking for resources support: %s", capabilities.get("resources"))
                if "resources" in capabilities:
                    try:
                        raw_resources = await get_list_paginated(client, MCPListMethod.RESOURCES)
                        for resource in raw_resources:
                            resource_data = resource.model_dump(by_alias=True, exclude_none=True)
                            merge_mcp_protocol_meta(resource_data)
                            # Convert AnyUrl to string if present
                            if "uri" in resource_data and hasattr(resource_data["uri"], "unicode_string"):
                                resource_data["uri"] = str(resource_data["uri"])
                            # Add default content if not present
                            if "content" not in resource_data:
                                resource_data["content"] = ""
                            try:
                                resources.append(ResourceCreate.model_validate(resource_data))
                            except Exception:
                                # If validation fails, create minimal resource
                                try:
                                    resources.append(
                                        ResourceCreate(
                                            uri=str(resource_data.get("uri", "")),
                                            name=resource_data.get("name", ""),
                                            description=resource_data.get("description"),
                                            mime_type=resource_data.get("mimeType"),
                                            uri_template=resource_data.get("uriTemplate") or None,
                                            content="",
                                            extension_metadata=resource_data.get("extensionMetadata"),
                                        )
                                    )
                                except Exception as exc:
                                    # the fallback re-runs the same uri validator, so a resource with a
                                    # rejected uri fails twice over - skip it instead of losing the batch
                                    logger.warning(
                                        "Skipping resource %s: %s",
                                        resource_data.get("name") or resource_data.get("uri"),
                                        exc,
                                    )
                        logger.info("Fetched %s resources from gateway", len(resources))
                    except Exception as e:
                        logger.warning("Failed to fetch resources: %s", e)

                    # resource template URI
                    try:
                        raw_resources_templates = await get_list_paginated(client, MCPListMethod.RESOURCE_TEMPLATES)
                        resource_templates = []
                        for resource_template in raw_resources_templates:
                            resource_template_data = resource_template.model_dump(by_alias=True, exclude_none=True)
                            merge_mcp_protocol_meta(resource_template_data)

                            if "uriTemplate" in resource_template_data:  # and hasattr(resource_template_data["uriTemplate"], "unicode_string"):
                                resource_template_data["uri_template"] = str(resource_template_data["uriTemplate"])
                                resource_template_data["uri"] = str(resource_template_data["uriTemplate"])

                            if "content" not in resource_template_data:
                                resource_template_data["content"] = ""

                            try:
                                validated_template = ResourceCreate.model_validate(resource_template_data)
                            except Exception as exc:
                                logger.warning(
                                    "Skipping resource template %s: %s",
                                    resource_template_data.get("uriTemplate") or resource_template_data.get("uri"),
                                    exc,
                                )
                                continue
                            resources.append(validated_template)
                            resource_templates.append(validated_template)
                        logger.info("Fetched %s resource templates from gateway", len(resource_templates))
                    except Exception as e:
                        logger.warning("Failed to fetch resource templates: %s", e)

            # Fetch prompts if supported
            prompts = []
            if include_prompts:
                logger.debug("Checking for prompts support: %s", capabilities.get("prompts"))
                if "prompts" in capabilities:
                    try:
                        raw_prompts = await get_list_paginated(client, MCPListMethod.PROMPTS)
                        for prompt in raw_prompts:
                            prompt_data = prompt.model_dump(by_alias=True, exclude_none=True)
                            # Add default template if not present
                            if "template" not in prompt_data:
                                prompt_data["template"] = ""
                            prompts.append(PromptCreate.model_validate(prompt_data))
                        logger.info("Fetched %s prompts from gateway", len(prompts))
                    except Exception as e:
                        logger.warning("Failed to fetch prompts: %s", e)

            return capabilities, tools, resources, prompts, validation_errors, instructions
        sanitized_url = sanitize_url_for_logging(server_url, auth_query_params)
        raise GatewayConnectionError(f"Failed to initialize gateway at {sanitized_url}: Connection could not be established")


MCP_STATELESS_PROTOCOL_VERSION = "2026-07-28"  # Hand-written: the pinned MCP SDK predates this spec version.

_HANDSHAKE_TRANSPORT_COPY = "Could not reach the MCP server. Verify the URL and that the server is running and reachable from this host."
_HANDSHAKE_AUTH_COPY = "The MCP server rejected the credentials. Check the stored credentials for this server or supply an Authorization header."
_HANDSHAKE_PROTOCOL_COPY = (
    "The server responded but MCP negotiation failed. Confirm the URL points at an MCP endpoint (for example /mcp or /sse) and supports an MCP protocol this gateway understands."
)
_HANDSHAKE_INVALID_COPY = "The server's response is not valid MCP. The URL may point at a service that does not speak MCP."
STORED_CREDENTIAL_DENIED = "Testing an MCP server with its stored credentials requires gateways.update and ownership of the MCP server"


def _gateway_test_visibility_filters(db: Session, user: Any) -> List[Any]:
    """Build Layer-1 visibility conditions for gateway-test queries.

    Mirrors :meth:`GatewayService._check_gateway_access`: public rows are always
    visible; admin bypass (per ``is_admin_bypass_granted``) adds team rows plus
    the caller's own private rows but never another user's; a team-scoped token
    adds only its own teams; and a public-only token (``token_teams == []``) or
    a caller without an email sees public rows alone. A non-admin caller whose
    context carries no token scope is deliberately not expanded to its database
    teams here, keeping these test endpoints fail-closed.

    Args:
        db: Database session, used to resolve admin status.
        user: Authenticated user context dict.

    Returns:
        Conditions to OR together; never empty.
    """
    # First-Party
    from mcpgateway.auth_context import extract_token_team_ids, get_user_email  # pylint: disable=import-outside-toplevel

    token_teams = extract_token_team_ids(user)
    # get_user_email returns the literal "unknown" for an identity-less context; treat that as no
    # identity rather than letting it own-match gateways persisted with the same sentinel.
    resolved_email = get_user_email(user)
    scoped_user_email = None if resolved_email == "unknown" else resolved_email
    visibility_filters: List[Any] = [DbGateway.visibility == "public"]

    if is_admin_bypass_granted(db, scoped_user_email, token_teams):
        visibility_filters.append(DbGateway.visibility == "team")
        if scoped_user_email:
            visibility_filters.append(and_(DbGateway.visibility == "private", DbGateway.owner_email == scoped_user_email))
        return visibility_filters

    if not scoped_user_email or token_teams == []:
        return visibility_filters

    if token_teams:
        visibility_filters.append(and_(DbGateway.visibility == "team", DbGateway.team_id.in_(token_teams)))
    visibility_filters.append(and_(DbGateway.visibility == "private", DbGateway.owner_email == scoped_user_email))
    return visibility_filters


async def _require_stored_credential_authority(user: Any, gateway: DbGateway, db: Session) -> None:
    """Require update authority over a gateway before a test request uses its stored credential.

    The test endpoints need only ``gateways.read``, but the caller chooses the method, path,
    body, and headers of the outbound request. Attaching a stored credential therefore needs
    ``gateways.update`` on the gateway's own team (token scopes deny first) and ownership of the gateway.

    Args:
        user: Authenticated user context dict.
        gateway: The registered gateway whose stored credential the request would carry.
        db: Database session.

    Raises:
        PermissionError: If the caller lacks ``gateways.update`` on the gateway's team or does not own the gateway.
    """
    # First-Party
    from mcpgateway.auth_context import get_user_email  # pylint: disable=import-outside-toplevel
    from mcpgateway.middleware.rbac import check_permission_inline  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

    if not await check_permission_inline(user, "gateways.update", team_id=gateway.team_id, check_any_team=False, db=db, allow_admin_bypass=False):
        raise PermissionError(STORED_CREDENTIAL_DENIED)
    if not await PermissionService(db).check_resource_ownership(get_user_email(user), gateway):
        raise PermissionError(STORED_CREDENTIAL_DENIED)


def _gateway_test_endpoint_url(base_url: str, path_suffix: str) -> str:
    """Append a gateway-test request path to a base URL without disturbing its query string.

    Args:
        base_url: Validated base URL, which may carry a query or fragment.
        path_suffix: Request path, with or without a leading slash.

    Returns:
        The base URL with ``path_suffix`` appended to its path component.
    """
    parsed = urlparse(base_url)
    joined_path = (parsed.path.rstrip("/") + "/" + path_suffix.lstrip("/")).rstrip("/")
    return urlunparse(parsed._replace(path=joined_path))


def _gateway_url_match_variants(validated_base_url: str) -> List[str]:
    """Return the spellings of a validated base URL that a registered gateway may be stored under.

    ``AnyHttpUrl`` normalizes a root URL to a trailing slash, while ``GatewayCreate.url``
    stores whatever was registered, so matching one spelling exactly would miss the other.
    Only the root path is ambiguous: a non-root path is matched exactly, so ``/mcp`` never
    resolves the credentials of a separately registered ``/mcp/``.

    Args:
        validated_base_url: Validated base URL of the test target.

    Returns:
        The candidate spellings to match against ``DbGateway.url``.
    """
    parsed = urlparse(validated_base_url)
    if parsed.path not in ("", "/"):
        return [validated_base_url]
    return [urlunparse(parsed._replace(path="")), urlunparse(parsed._replace(path="/"))]


async def _validate_gateway_test_target(
    base_url: str,
    team_id: Optional[str],
    user: Any,
    db: Session,
) -> Optional[Dict[str, str]]:
    """Validate a gateway-test URL against the allowlist and DNS-pin the resolved address.

    Shared prelude for the raw connectivity test and the MCP handshake test.

    Args:
        base_url: The URL to validate.
        team_id: Optional team ID used to scope the registered-gateway allowlist.
        user: Authenticated user context dict.
        db: Database session.

    Returns:
        Dict with ``validated_base_url``, ``validated_hostname``, ``pinned_base_url``,
        ``resolved_ip`` and ``original_authority``, or ``None`` when the URL is rejected.
    """
    # First-Party
    from mcpgateway.auth_context import get_user_email  # pylint: disable=import-outside-toplevel

    # Build allowlist for gateway test endpoint
    allowed_hosts_set: set[str] = set()

    if settings.gateway_test_allow_registered_only:
        # Mode 1: Only allow testing registered gateway URLs
        # Query all enabled gateways to build allowlist from their base URLs
        try:
            query = select(DbGateway.url).where(DbGateway.enabled, or_(*_gateway_test_visibility_filters(db, user)))
            if team_id:
                query = query.where(DbGateway.team_id == team_id)
            registered_urls = db.execute(query).scalars().all()

            # Extract hostnames from registered gateway URLs
            for url in registered_urls:
                try:
                    parsed = urlparse(url)
                    if parsed.hostname:
                        # Normalize: lowercase and strip trailing dots
                        hostname = parsed.hostname.lower().rstrip(".")
                        allowed_hosts_set.add(hostname)
                except (ValueError, AttributeError) as e:
                    # Log parse failures to help debug "URL not in allowlist" mysteries
                    logger.debug("Failed to parse registered gateway URL '%s': %s", url, e)
                    continue
        except SQLAlchemyError as e:
            logger.warning("Failed to build allowlist from registered gateways: %s", e)
    else:
        # Mode 2: Use configured host patterns from settings
        allowed_hosts_set = set(settings.gateway_test_allowed_hosts)

    allowed_hosts = list(allowed_hosts_set)

    # Validate URL with allowlist enforcement and pin a safe resolved IP to close
    # the DNS rebinding gap between validation-time and connection-time resolution.
    try:
        validated_gateway_target = await SecurityValidator.validate_gateway_test_url(base_url, allowed_hosts, "Gateway test URL")
    except ValueError as e:
        # Log the actual error for security monitoring, but return generic message
        safe_url = sanitize_url_for_logging(base_url)
        logger.warning(
            "Gateway test URL validation failed for %s by user %s: %s",
            safe_url,
            get_user_email(user),
            str(e),
        )
        return None

    validated_base_url = validated_gateway_target["validated_url"]
    validated_hostname = validated_gateway_target["hostname"]
    pinned_resolved_ip = validated_gateway_target["resolved_ip"]

    parsed_validated_base_url = urlparse(validated_base_url)
    pinned_ip_is_ipv6 = ":" in pinned_resolved_ip
    if parsed_validated_base_url.port is not None:
        pinned_netloc = f"[{pinned_resolved_ip}]:{parsed_validated_base_url.port}" if pinned_ip_is_ipv6 else f"{pinned_resolved_ip}:{parsed_validated_base_url.port}"
        original_authority = f"{validated_hostname}:{parsed_validated_base_url.port}"
    else:
        pinned_netloc = f"[{pinned_resolved_ip}]" if pinned_ip_is_ipv6 else pinned_resolved_ip
        original_authority = validated_hostname

    pinned_base_url = urlunparse(parsed_validated_base_url._replace(netloc=pinned_netloc))
    safe_validated_url = sanitize_url_for_logging(validated_base_url)
    logger.info(
        "Gateway test pinned outbound address for user %s: url=%s hostname=%s pinned_ip=%s",
        get_user_email(user),
        safe_validated_url,
        validated_hostname,
        pinned_resolved_ip,
    )

    return {
        "validated_base_url": validated_base_url,
        "validated_hostname": validated_hostname,
        "pinned_base_url": pinned_base_url,
        "resolved_ip": pinned_resolved_ip,
        "original_authority": original_authority,
    }


def _classify_handshake_error(root_cause: BaseException) -> tuple[Literal["transport", "protocol", "auth", "invalid_response"], str]:
    """Classify a handshake failure into a failure class and actionable copy.

    Args:
        root_cause: The unwrapped exception that aborted the handshake.

    Returns:
        Tuple of (failure_class, actionable error copy).
    """
    if isinstance(root_cause, (httpx.HTTPStatusError, httpx2.HTTPStatusError)):
        if root_cause.response.status_code in _REDIRECT_STATUS_CODES:
            return "transport", _HANDSHAKE_TRANSPORT_COPY
        if root_cause.response.status_code in (401, 403):
            return "auth", _HANDSHAKE_AUTH_COPY
    if isinstance(root_cause, (httpx.RequestError, OSError)):
        return "transport", _HANDSHAKE_TRANSPORT_COPY
    if isinstance(root_cause, MCPError) or (isinstance(root_cause, RuntimeError) and "protocol" in str(root_cause).lower()):
        return "protocol", _HANDSHAKE_PROTOCOL_COPY
    return "invalid_response", _HANDSHAKE_INVALID_COPY


@dataclass
class _ValidationProgress:
    """Track the current stage and completed negotiation across a shared deadline."""

    stage: GatewayValidationStage = "gateway"
    negotiation_path: Optional[Literal["server_discover", "initialize"]] = None


class _PostAuthorizationFailure(Exception):
    """Stop strict validation with safe stage information."""

    def __init__(self, code: str, stage: GatewayValidationStage):
        """Capture an internal code and stage without upstream exception text.

        Args:
            code: Stable error code.
            stage: Failed validation stage.
        """
        super().__init__(code)
        self.code = code
        self.stage = stage


def _validation_failure(code: str, stage: GatewayValidationStage, start_time: float) -> GatewayHandshakeResponse:
    """Build a safe post-authorization failure response.

    Args:
        code: Stable failure code.
        stage: Failed validation stage.
        start_time: Monotonic validation start time.

    Returns:
        A structured failure with completed and skipped stages.
    """
    messages = {
        "gateway_unavailable": "The requested gateway is unavailable for validation.",
        "permission_denied": "Access denied.",
        "unsupported_auth": "Post-authorization validation requires an OAuth authorization_code gateway.",
        "token_storage_unavailable": "Stored authorization cannot be read. Try again later.",  # nosec B105 - Fixed error copy.
        "tools_unsupported": "The server does not advertise tools. A live tools/list request cannot be validated.",
        "tools_list_failed": "The required tools/list request fails. Check upstream access and protocol support.",
        "mcp_handshake_failed": "MCP negotiation fails. Check the gateway transport and server configuration.",
        "timeout": "Connection validation exceeds its ten-second budget.",
        "blocked": "The target is blocked by the gateway test policy.",
        "validation_failed": "Connection validation fails. Try again later.",
    }
    failure = oauth_failure(code)
    stages: Dict[Literal["token", "negotiation", "tools_list"], Literal["ok", "failed", "skipped", "unsupported"]] = {
        "token": "skipped",  # nosec B105 - Stage label.
        "negotiation": "skipped",
        "tools_list": "skipped",
    }
    if stage in stages:
        for key in stages:
            stages[key] = "failed" if key == stage else "ok"
            if key == stage:
                break
    if code == "tools_unsupported":
        stages["tools_list"] = "unsupported"
    return GatewayHandshakeResponse(
        success=False,
        latency_ms=int((time.monotonic() - start_time) * 1000),
        credential_source="stored" if stage in ("negotiation", "tools_list") else "none",
        stages=stages,
        failed_stage=stage,
        error_code=code,
        error=messages.get(code, failure.message),
        reauthorization_required=failure.reauthorization_required,
        failure_class=(
            "auth"
            if code in ("authorization_missing", "token_expired", "invalid_token", "insufficient_scope")
            else "transport"
            if code in ("timeout", "blocked", "gateway_unavailable", "token_storage_unavailable")
            else "protocol"
        ),
    )


def _strict_list_error(exc: BaseException) -> str:
    """Classify listing errors without inferring scope failures from status alone.

    Args:
        exc: Upstream exception.

    Returns:
        A stable error code.
    """
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, (httpx.HTTPStatusError, httpx2.HTTPStatusError)):
        return response_oauth_code(exc.response) or ("invalid_token" if exc.response.status_code == 401 else "tools_list_failed")
    if isinstance(exc, MCPError) and isinstance(exc.error.data, dict):
        code = exc.error.data.get("error")
        if isinstance(code, str) and code in ("invalid_token", "insufficient_scope"):
            return code
    return "tools_list_failed"


async def _probe_mcp_session(
    session: ClientSession,
    *,
    credential_source: Literal["stored", "form", "none", "session"],
    start_time: float,
    log_context: str,
    strict: bool = False,
    progress: Optional[_ValidationProgress] = None,
) -> GatewayHandshakeResponse:
    """Run initialize plus first-page component listings on an open MCP session.

    Shared by the gateway-URL handshake and the virtual-server handshake: both
    open a session by different means (an externally validated, DNS-pinned URL
    vs. an in-process ASGI call to the gateway's own transport) but negotiate
    and summarize the result identically.

    Args:
        session: The connected MCP client session.
        credential_source: Provenance of the credentials used to open the session.
        start_time: ``time.monotonic()`` value captured when the handshake attempt began.
        log_context: Sanitized identifier (URL or server id) used in list-call debug logs.
        strict: Require a successful tools listing.
        progress: Current stage for the shared validation deadline.

    Returns:
        GatewayHandshakeResponse: The successful initialize-path result.
    """
    init = await session.initialize()
    capabilities = init.capabilities.model_dump(by_alias=True, exclude_none=True)
    component_counts: Dict[str, int] = {}
    counts_partial = False
    if strict:
        if progress is not None:
            progress.stage = "tools_list"
            progress.negotiation_path = "initialize"
        if init.capabilities.tools is None:
            raise _PostAuthorizationFailure("tools_unsupported", "tools_list")
    for capability, list_call, attr in (
        (init.capabilities.tools, session.list_tools, "tools"),
        (init.capabilities.resources, session.list_resources, "resources"),
        (init.capabilities.prompts, session.list_prompts, "prompts"),
    ):
        if capability is None or (strict and attr != "tools"):
            continue
        try:
            list_result = await list_call()
            component_counts[attr] = len(getattr(list_result, attr))
            if getattr(list_result, "next_cursor", None):
                counts_partial = True
        except Exception as list_exc:
            if strict:
                raise _PostAuthorizationFailure(_strict_list_error(list_exc), "tools_list") from None
            logger.debug("MCP handshake list_%s failed for %s: %s", attr, log_context, list_exc)

    return GatewayHandshakeResponse(
        success=True,
        latency_ms=int((time.monotonic() - start_time) * 1000),
        negotiation_path="initialize",
        protocol_version=str(init.protocol_version),
        server_name=init.server_info.name,
        server_version=init.server_info.version,
        capabilities=capabilities,
        component_counts=component_counts or None,
        counts_partial=counts_partial,
        credential_source=credential_source,
        raw_preview=None if strict else json.dumps(init.model_dump(by_alias=True, exclude_none=True), default=str)[:4096],
    )


# Headers that must never reach the in-process handshake probe, regardless of
# whether they arrived via the caller's own forwarded credentials or an explicit
# body override: proxy-identity / client-IP headers a caller could otherwise use
# to impersonate another principal or spoof their source IP against
# TRUST_PROXY_AUTH_DANGEROUSLY or IP-scoped token checks, ContextForge-internal
# routing headers, MCP session headers (must be derived fresh by the SDK), and
# hop-by-hop headers that are never valid to forward manually.
_HANDSHAKE_HEADER_DENYLIST: frozenset[str] = frozenset(
    {
        "host",
        "x-real-ip",
        "mcp-session-id",
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
        "content-length",
        "transfer-encoding",
    }
)


def _handshake_form_header_allowlist() -> frozenset[str]:
    """The only header(s) an explicit body override is trusted to set.

    The caller is supplying their own credential for their own probe, so
    overriding the auth header is safe -- both the literal ``authorization``
    and, when ``AUTH_HEADER_NAME`` is customized away from the default, the
    configured auth header name are honored (matching the nested request's
    own auth extraction, which reads that configured name). Anything else --
    in particular the configured trusted-proxy identity header -- must never
    be settable from arbitrary caller-supplied JSON.

    Returns:
        The set of lowercased header names an explicit body override may set.
    """
    # First-Party
    from mcpgateway.utils.verify_credentials import _resolve_auth_header_name  # pylint: disable=import-outside-toplevel

    return frozenset({"authorization", _resolve_auth_header_name(settings).lower()})


def _is_handshake_header_denied(header_name: str, *, allow_proxy_identity: bool) -> bool:
    """Whether a header must be dropped before it reaches the in-process handshake probe.

    Args:
        header_name: The header's name (any case).
        allow_proxy_identity: Whether the configured trusted-proxy identity header
            (``settings.proxy_user_header``) is allowed through. Only ``True`` for
            headers sourced from the caller's own already-authenticated request
            (see ``test_server_mcp_handshake`` in ``main.py``) -- never for an
            explicit body override, which is arbitrary caller-supplied JSON.

    Returns:
        True if the header must be stripped.
    """
    lowered = header_name.lower()
    if lowered in _HANDSHAKE_HEADER_DENYLIST:
        return True
    if lowered.startswith("x-forwarded-") or lowered.startswith("x-contextforge-"):
        return True
    if lowered == settings.proxy_user_header.lower():
        return not allow_proxy_identity
    return False


async def test_server_handshake(
    server_id: str,
    server_name: str,
    server_enabled: bool,
    body: ServerHandshakeRequest,
    forwarded_headers: Dict[str, str],
) -> GatewayHandshakeResponse:
    """Test whether a virtual server's own MCP endpoint speaks MCP via a protocol handshake.

    Unlike :func:`test_gateway_handshake`, the target is not an arbitrary
    caller-supplied URL that must clear the gateway-test SSRF allowlist — it is
    the gateway's own ``/servers/{server_id}/mcp`` transport endpoint, derived
    from an ID the caller already had read access to (checked by the router via
    :meth:`ServerService.get_server` before this is called). Skipping URL
    validation here is deliberate: that gate exists to keep the process from
    being used to probe arbitrary/internal hosts, and this target is never
    anything other than the process's own transport.

    The probe dispatches through an in-process ASGI transport (``httpx.ASGITransport``)
    rather than a real network round trip, so it works identically behind any
    reverse proxy/LB and — critically for multi-worker deployments — always lands
    on this worker rather than being routed to an arbitrary one by the kernel.
    It still runs the full request through the real ASGI app: auth, RBAC and MCP
    negotiation are exercised exactly as they would be for a real client, using
    the caller's own forwarded credentials (or an explicit header override), so
    the result reflects what an actual client would see.

    Args:
        server_id: ID of the virtual server to test.
        server_name: Display name of the virtual server, for error copy.
        server_enabled: Whether the virtual server is currently enabled.
        body: Optional header overrides for the handshake request.
        forwarded_headers: Headers from the caller's original request (typically
            just ``Authorization``/``Cookie``) to reuse as the handshake's credentials.

    Returns:
        GatewayHandshakeResponse: The handshake outcome, including negotiation path,
            server identity, capabilities, component counts, and failure classification.
    """
    start_time = time.monotonic()

    if not server_enabled:
        return GatewayHandshakeResponse(
            success=False,
            latency_ms=int((time.monotonic() - start_time) * 1000),
            failure_class="transport",
            error=f"Virtual server '{server_name}' is disabled. Enable it before testing the connection.",
        )

    # SECURITY: forwarded_headers comes from the caller's own already-authenticated
    # request (Authorization/cookie, or the configured trusted-proxy identity header
    # -- see test_server_mcp_handshake in main.py) so it may carry that proxy header
    # through; body.headers is arbitrary caller-supplied JSON and is restricted to a
    # strict allowlist so it can never be used to inject proxy-identity, client-IP,
    # session, or hop-by-hop headers into the in-process probe (CWE-287/CWE-807).
    headers = {key: value for key, value in forwarded_headers.items() if not _is_handshake_header_denied(key, allow_proxy_identity=True)}
    credential_source: Literal["stored", "form", "none", "session"] = "session" if headers else "none"
    form_headers = {key: value for key, value in (body.headers or {}).items() if key.lower() in _handshake_form_header_allowlist()}
    if form_headers:
        overridden_keys = {key.lower() for key in form_headers}
        headers = {key: value for key, value in headers.items() if key.lower() not in overridden_keys}
        headers.update(form_headers)
        credential_source = "form"

    def _failure(failure_class: Literal["transport", "protocol", "auth", "invalid_response"], error: str) -> GatewayHandshakeResponse:
        """Build a failed handshake response preserving the resolved credential source."""
        return GatewayHandshakeResponse(success=False, latency_ms=int((time.monotonic() - start_time) * 1000), credential_source=credential_source, failure_class=failure_class, error=error)

    # Deferred import: `main` imports this module at load time, so importing the
    # ASGI `app` singleton at module scope here would be circular.
    # First-Party
    from mcpgateway.main import app  # pylint: disable=import-outside-toplevel,cyclic-import

    def get_httpx_client_factory(
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[httpx.Timeout] = None,
        auth: Optional[Any] = None,
    ) -> "httpx2.AsyncClient":
        """Build the SDK's httpx2 client to dispatch in-process via ASGI transport rather than a real socket.

        Args:
            headers: Optional headers for the client.
            timeout: Optional timeout for the client.
            auth: Optional auth for the client.

        Returns:
            httpx2.AsyncClient: Client wired to the gateway's own ASGI app.
        """
        return httpx2.AsyncClient(
            follow_redirects=False,
            headers=headers,
            timeout=timeout if timeout else get_httpx2_timeout(),
            auth=auth,
            # client=("127.0.0.1", 0) sets scope["client"] to a loopback address, matching
            # the trust posture of a same-host caller (see post_rpc_in_process precedent).
            transport=httpx2.ASGITransport(app=app, client=("127.0.0.1", 0)),
        )

    target_url = f"{internal_loopback_base_url()}/servers/{server_id}/mcp"

    try:
        async with asyncio.timeout(settings.health_check_timeout):
            try:
                probe_http_client = get_httpx_client_factory(headers=headers, timeout=settings.health_check_timeout, auth=None)
                async with probe_http_client:
                    async with streamable_http_client(url=target_url, http_client=probe_http_client) as (read_stream, write_stream):
                        async with ClientSession(read_stream, write_stream) as session:
                            return await _probe_mcp_session(session, credential_source=credential_source, start_time=start_time, log_context=server_id)
            except TimeoutError:
                raise
            except Exception as e:
                root_cause: BaseException = e
                while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:  # pylint: disable=no-member
                    root_cause = root_cause.exceptions[0]  # pylint: disable=no-member
                failure_class, copy = _classify_handshake_error(root_cause)
                if failure_class == "transport":
                    copy = f"{copy}: {_safe_connection_error_text(root_cause)}"
                logger.warning("MCP handshake initialize failed for virtual server %s: %s", server_id, _safe_log_exception_text(root_cause))
                return _failure(failure_class, copy)
    except TimeoutError:
        return _failure("transport", _HANDSHAKE_TRANSPORT_COPY)


async def test_gateway_connectivity(
    request: GatewayTestRequest,
    team_id: Optional[str],
    user: Any,
    db: Session,
) -> GatewayTestResponse:
    """Test a gateway by sending a request to its URL.

    Shared implementation used by both the legacy admin route and the v1 REST
    endpoint.  All URL validation, SSRF protection, DNS-pinning, OAuth token
    acquisition, and structured logging are handled here.

    Args:
        request (GatewayTestRequest): The request object containing the gateway URL and request details.
        team_id (Optional[str]): Optional team ID for team-specific gateways.
        user (Any): Authenticated user context dict.
        db (Session): Database session.

    Returns:
        GatewayTestResponse: The response from the gateway, including status code, latency, and body.

    Raises:
        PermissionError: If the request would carry a stored credential the caller may not use.
            Raised before any outbound request or OAuth token fetch.

    Examples:
        >>> import asyncio
        >>> callable(test_gateway_connectivity)
        True
    """
    # First-Party
    from mcpgateway.auth_context import get_user_email  # pylint: disable=import-outside-toplevel

    start_time: float = time.monotonic()

    target = await _validate_gateway_test_target(str(request.base_url), team_id, user, db)
    if target is None:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        # Generic error message - don't expose allowlist or validation details
        return GatewayTestResponse(
            status_code=400, latency_ms=latency_ms, body={"error": "The MCP server URL is not allowed for testing. Confirm the URL is correct and the host is permitted by your test policy."}
        )

    validated_base_url = target["validated_base_url"]
    validated_hostname = target["validated_hostname"]
    full_url = _gateway_test_endpoint_url(target["pinned_base_url"], request.path)
    safe_validated_url = sanitize_url_for_logging(validated_base_url)

    # SECURITY: the authority comes from the validated URL. Dropping any caller-supplied Host
    # first also prevents a differently-cased key from being sent as a second Host header.
    headers = {key: value for key, value in (request.headers or {}).items() if key.lower() != "host"}
    caller_supplies_accept = any(key.lower() == "accept" for key in headers)
    headers["Host"] = target["original_authority"]

    # Attempt to find a registered gateway matching this URL and team.
    # Query the raw DB object directly so we get the unmasked auth_value
    # (get_first_gateway_by_url returns a masked GatewayRead where
    # auth_value="*****", which cannot be decoded).
    try:
        query = select(DbGateway).where(DbGateway.url.in_(_gateway_url_match_variants(validated_base_url)), DbGateway.enabled, or_(*_gateway_test_visibility_filters(db, user)))
        if team_id:
            query = query.where(DbGateway.team_id == team_id)
        gateway = db.execute(query).scalars().first()
    except Exception:
        gateway = None

    try:
        user_email = get_user_email(user)
        if gateway and gateway.auth_type == "oauth" and gateway.oauth_config:
            grant_type = gateway.oauth_config.get("grant_type", "client_credentials")

            if grant_type == "authorization_code":
                # For Authorization Code flow, try to get stored tokens
                try:
                    # First-Party
                    from mcpgateway.services.token_storage_service import build_token_user_context, TokenStorageService  # pylint: disable=import-outside-toplevel

                    # SECURITY: Use token_teams from the authenticated user dict — this is
                    # already resolved by auth middleware and must not be widened by
                    # re-querying EmailTeamMember (Layer 1 token-scoping invariant).
                    user_token_teams = user.get("token_teams") if isinstance(user, dict) else None
                    # jwt_teams_claim is forwarded as a Vault path hint for admin bypass
                    # (token_teams=None) so store and lookup resolve to the same path.
                    jwt_teams_hint = user.get("jwt_teams_claim") if isinstance(user, dict) else None
                    user_context = build_token_user_context(db, user_email, user_token_teams, jwt_teams_hint)
                    token_storage = TokenStorageService(db, user_context=user_context)

                    # Get user-specific OAuth token
                    if not user_email:
                        latency_ms = int((time.monotonic() - start_time) * 1000)
                        return GatewayTestResponse(
                            status_code=401,
                            latency_ms=latency_ms,
                            body={
                                "error": f"Sign in with an email-bound account to test OAuth-protected MCP server '{gateway.name}'. API tokens without an email cannot complete the OAuth user flow."
                            },
                        )

                    access_token: str = await token_storage.get_user_token(gateway.id, user_email)

                    if access_token:
                        headers["Authorization"] = f"Bearer {access_token}"
                    else:
                        latency_ms = int((time.monotonic() - start_time) * 1000)
                        return GatewayTestResponse(
                            status_code=401, latency_ms=latency_ms, body={"error": f"Authorize '{gateway.name}' before testing. Open /oauth/authorize/{gateway.id} to complete the OAuth flow."}
                        )
                except Exception as e:
                    logger.error("Failed to obtain stored OAuth token for gateway %s: %s", gateway.name, e)
                    latency_ms = int((time.monotonic() - start_time) * 1000)
                    return GatewayTestResponse(
                        status_code=500,
                        latency_ms=latency_ms,
                        body={"error": f"Token retrieval failed for MCP server '{gateway.name}': {_safe_connection_error_text(e)}. Check the OAuth client credentials and token URL."},
                    )
            else:
                # For Client Credentials flow, get token directly
                await _require_stored_credential_authority(user, gateway, db)
                try:
                    oauth_manager = OAuthManager(request_timeout=settings.oauth_request_timeout, max_retries=settings.oauth_max_retries)
                    access_token: str = await oauth_manager.get_access_token(
                        gateway.oauth_config, ca_certificate=gateway.ca_certificate, client_cert=gateway.client_cert, client_key=gateway.client_key
                    )
                    headers["Authorization"] = f"Bearer {access_token}"
                except Exception as e:
                    logger.error("Failed to obtain OAuth access token for gateway %s: %s", gateway.name, e)
                    latency_ms = int((time.monotonic() - start_time) * 1000)
                    return GatewayTestResponse(
                        status_code=502,
                        latency_ms=latency_ms,
                        body={"error": f"Token retrieval failed for MCP server '{gateway.name}': {_safe_connection_error_text(e)}. Check the OAuth client credentials and token URL."},
                    )
        elif gateway and gateway.auth_type in ("basic", "bearer", "authheaders") and gateway.auth_value:
            await _require_stored_credential_authority(user, gateway, db)
            if isinstance(gateway.auth_value, dict):
                headers.update({key: value for key, value in gateway.auth_value.items() if not caller_supplies_accept or key.lower() != "accept"})
            elif isinstance(gateway.auth_value, str):
                headers.update({key: value for key, value in decode_auth(gateway.auth_value).items() if not caller_supplies_accept or key.lower() != "accept"})

        # MCP streamable HTTP servers can require explicit event-stream support.
        # Preserve a caller-supplied Accept value, including non-canonical casing.
        if not caller_supplies_accept:
            request_method = request.method.upper()
            if request_method == "GET":
                headers = {key: value for key, value in headers.items() if key.lower() != "accept"}
                headers["Accept"] = "text/event-stream"
            elif request_method == "POST":
                headers = {key: value for key, value in headers.items() if key.lower() != "accept"}
                headers["Accept"] = "application/json, text/event-stream"

        # Prepare request based on content type
        content_type = getattr(request, "content_type", "application/json")
        request_kwargs = {
            "method": request.method.upper(),
            "url": full_url,
            "headers": headers,
            "extensions": {"sni_hostname": validated_hostname},
        }

        if request.body is not None:
            if content_type == "application/x-www-form-urlencoded":
                # Set proper content type header and use data parameter for form encoding
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                request_kwargs["data"] = request.body
            else:
                # Default to JSON
                headers["Content-Type"] = "application/json"
                request_kwargs["json"] = request.body

        async with ResilientHttpClient(client_args={"timeout": settings.federation_timeout, "verify": not settings.skip_ssl_verify}) as client:
            response: httpx.Response = await client.request(**request_kwargs)
        latency_ms = int((time.monotonic() - start_time) * 1000)
        try:
            response_body: Union[Dict[str, Any], str] = response.json()
        except ValueError:
            response_body = {"details": response.text}
        if response.status_code in _REDIRECT_STATUS_CODES:
            upstream_body = response_body if isinstance(response_body, dict) else {"details": response_body}
            response_body = {**upstream_body, "error": _redirect_error_text(response.status_code, response.headers.get("Location"))}

        # Structured logging: Log successful gateway test
        structured_logger.log(
            level="INFO",
            message=f"Gateway test completed: {safe_validated_url}",
            event_type="gateway_tested",
            component="gateway_service",
            user_email=get_user_email(user),
            team_id=team_id,
            resource_type="gateway",
            resource_id=gateway.id if gateway else None,
            custom_fields={
                "gateway_name": gateway.name if gateway else None,
                "gateway_url": safe_validated_url,
                "test_method": request.method,
                "test_path": request.path,
                "status_code": response.status_code,
                "latency_ms": latency_ms,
            },
        )

        return GatewayTestResponse(status_code=response.status_code, latency_ms=latency_ms, body=response_body)

    except httpx.RequestError as e:
        safe_url = sanitize_url_for_logging(str(request.base_url))
        logger.warning("Gateway test failed for %s: %s", safe_url, e)
        latency_ms = int((time.monotonic() - start_time) * 1000)

        # Structured logging: Log failed gateway test
        structured_logger.log(
            level="ERROR",
            message=f"Gateway test failed: {safe_url}",
            event_type="gateway_test_failed",
            component="gateway_service",
            user_email=get_user_email(user),
            team_id=team_id,
            resource_type="gateway",
            resource_id=gateway.id if gateway else None,
            error=e,
            custom_fields={
                "gateway_name": gateway.name if gateway else None,
                "gateway_url": safe_url,
                "test_method": request.method,
                "test_path": request.path,
                "latency_ms": latency_ms,
            },
        )

        return GatewayTestResponse(
            status_code=502,
            latency_ms=latency_ms,
            body={"error": "The MCP server request failed. Verify the MCP server is running and reachable from this host.", "details": _safe_connection_error_text(e)},
        )


async def test_gateway_handshake(request: GatewayHandshakeRequest, team_id: Optional[str], user: Any, db: Session) -> GatewayHandshakeResponse:
    """Run a compatible handshake or strict stored-token validation.

    Args:
        request: Handshake target and validation mode.
        team_id: Optional team filter.
        user: Authenticated caller context.
        db: Request database session.

    Returns:
        Handshake outcome or structured post-authorization stage results.
    """
    if request.validation_mode == "handshake":
        return await _test_gateway_handshake(request, team_id, user, db)
    from mcpgateway.auth_context import get_user_email

    gateway_id = request.gateway_id
    if gateway_id is None:
        raise HTTPException(status_code=422, detail="gateway_id is required for post_authorization validation")
    start_time = time.monotonic()
    progress = _ValidationProgress()
    denial: Optional[HTTPException] = None
    try:
        async with asyncio.timeout(10):
            result = await _test_gateway_handshake(request, team_id, user, db, progress)
    except HTTPException as exc:
        denial = exc
        result = _validation_failure("permission_denied", "gateway", start_time)
    except _PostAuthorizationFailure as exc:
        result = _validation_failure(exc.code, exc.stage, start_time)
    except TimeoutError:
        result = _validation_failure("timeout", progress.stage, start_time)
    except Exception:
        result = _validation_failure("validation_failed", progress.stage, start_time)
    result.negotiation_path = progress.negotiation_path
    audit_target = urlparse(str(request.base_url))
    audit_target = audit_target._replace(query="", fragment="", netloc=audit_target.netloc.rsplit("@", 1)[-1])
    audit_trail.log_action(
        action="gateway.oauth_connection_validation",
        user_id=get_user_email(user),
        resource_type="gateway",
        resource_id=gateway_id,
        success=result.success,
        details={
            "stages": result.stages,
            "success": result.success,
            "error_code": result.error_code,
            "target": urlunparse(audit_target),
        },
    )
    if denial is not None:
        raise denial
    return result


async def _test_gateway_handshake(
    request: GatewayHandshakeRequest,
    team_id: Optional[str],
    user: Any,
    db: Session,
    progress: Optional[_ValidationProgress] = None,
) -> GatewayHandshakeResponse:
    """Test whether a URL speaks MCP by attempting a protocol handshake.

    Tries the stateless ``server/discover`` method (MCP 2026-07-28+) first and
    falls back to a stateful SDK ``initialize`` round-trip for earlier specs.
    Purely a probe: performs no DB writes and never touches gateway health
    state (no ``_mark_gateway_reachable`` / ``_handle_gateway_failure`` /
    ``_refresh_gateway_tools_resources_prompts`` calls).

    Args:
        request (GatewayHandshakeRequest): The request object containing the server URL and optional headers.
        team_id (Optional[str]): Optional team ID for team-specific gateways.
        user (Any): Authenticated user context dict.
        db (Session): Database session.
        progress: Current stage for strict validation.

    Returns:
        GatewayHandshakeResponse: The handshake outcome, including negotiation path,
            server identity, capabilities, component counts, and failure classification.

    Raises:
        PermissionError: If the request shapes the path or headers while carrying a stored credential
            and the caller lacks ``gateways.update`` on the gateway's team or does not own the gateway.

    Examples:
        >>> import asyncio
        >>> callable(test_gateway_handshake)
        True
    """
    # First-Party
    from mcpgateway.auth_context import get_user_email  # pylint: disable=import-outside-toplevel

    strict = request.validation_mode == "post_authorization"
    start_time: float = time.monotonic()

    def _latency_ms() -> int:
        """Elapsed milliseconds since the handshake attempt started."""
        return int((time.monotonic() - start_time) * 1000)

    def _failure(failure_class: Literal["transport", "protocol", "auth", "invalid_response"], error: str) -> GatewayHandshakeResponse:
        """Build a failed handshake response preserving the resolved credential source."""
        if strict:
            raise _PostAuthorizationFailure("invalid_token" if failure_class == "auth" else "mcp_handshake_failed", "negotiation")
        return GatewayHandshakeResponse(success=False, latency_ms=_latency_ms(), credential_source=credential_source, failure_class=failure_class, error=error)

    target = await _validate_gateway_test_target(str(request.base_url), team_id, user, db)
    if target is None:
        if strict:
            raise _PostAuthorizationFailure("blocked", "gateway")
        latency_ms = int((time.monotonic() - start_time) * 1000)
        # Generic error message - don't expose allowlist or validation details
        return GatewayHandshakeResponse(
            success=False,
            latency_ms=latency_ms,
            failure_class="transport",
            error="The MCP server URL is not allowed for testing. Confirm the URL is correct and the host is permitted by your test policy.",
        )

    validated_base_url = target["validated_base_url"]
    validated_hostname = target["validated_hostname"]
    path_suffix = (request.path or "").lstrip("/")
    hostname_url = _gateway_test_endpoint_url(validated_base_url, path_suffix)
    full_url = _gateway_test_endpoint_url(target["pinned_base_url"], path_suffix)

    exact_gateway_requested = request.gateway_id is not None
    try:
        if exact_gateway_requested:
            query = select(DbGateway).where(DbGateway.id == request.gateway_id, DbGateway.enabled, or_(*_gateway_test_visibility_filters(db, user)))
        else:
            query = select(DbGateway).where(DbGateway.url.in_(_gateway_url_match_variants(validated_base_url)), DbGateway.enabled, or_(*_gateway_test_visibility_filters(db, user)))
        if team_id:
            query = query.where(DbGateway.team_id == team_id)
        gateway = db.execute(query).scalars().first()
    except Exception:
        gateway = None

    if strict and gateway is not None:
        from mcpgateway.middleware.rbac import check_permission_inline

        if not await check_permission_inline(user, "gateways.update", team_id=gateway.team_id, db=db, allow_admin_bypass=False):
            raise HTTPException(status_code=403, detail="Access denied")
    if strict and (gateway is None or hostname_url not in _gateway_url_match_variants(gateway.url)):
        raise _PostAuthorizationFailure("gateway_unavailable", "gateway")
    if exact_gateway_requested and (gateway is None or gateway.url not in _gateway_url_match_variants(validated_base_url)):
        return GatewayHandshakeResponse(
            success=False,
            latency_ms=_latency_ms(),
            failure_class="transport",
            error="The requested MCP gateway is unavailable for this handshake.",
        )

    credential_source: Literal["stored", "form", "none"] = "none"
    headers: Dict[str, str] = {}
    user_email = get_user_email(user)
    # SECURITY: the authority is derived from the validated URL, never chosen by the caller.
    # A caller-supplied Host would aim the stored credentials at another virtual host on the
    # pinned address, and a differently-cased key would be sent as a second Host header.
    form_headers = {key: value for key, value in (request.headers or {}).items() if key.lower() != "host"}
    candidate_only = request.credential_mode == "candidate_only"
    uses_oauth_client = gateway is not None and gateway.auth_type == "oauth" and gateway.oauth_config and gateway.oauth_config.get("grant_type", "client_credentials") != "authorization_code"
    uses_stored_credential = (
        not candidate_only
        and gateway is not None
        and (uses_oauth_client or (gateway.auth_type in ("basic", "bearer", "authheaders") and gateway.auth_value) or (gateway.auth_type == "sigv4" and gateway.sigv4_config) or gateway.client_cert)
    )
    if uses_stored_credential and (path_suffix or form_headers):
        await _require_stored_credential_authority(user, gateway, db)
    # A form-supplied Authorization header replaces stored credentials, so don't fail the
    # handshake on an unobtainable stored OAuth token the caller is not going to use.
    form_supplies_authorization = any(key.lower() == "authorization" for key in form_headers)
    handshake_verify: Any = get_default_verify()
    handshake_client_key = None
    ca_signature_valid = True
    gateway_uses_tls = validated_base_url.lower().startswith("https://")
    # OAuth can use a TLS token endpoint even when the MCP endpoint uses HTTP.
    fetches_oauth_token = uses_oauth_client and not (strict or candidate_only or form_supplies_authorization)
    if gateway and (gateway_uses_tls or fetches_oauth_token):
        try:
            if gateway.ca_certificate and settings.enable_ed25519_signing:
                ca_signature_valid = validate_signature(gateway.ca_certificate.encode(), gateway.ca_certificate_sig or "", settings.ed25519_public_key or "")
            if not candidate_only and gateway.client_key:
                handshake_client_key = await get_encryption_service(settings.auth_encryption_secret).decrypt_secret_or_plaintext_async(gateway.client_key)
            handshake_ctx = build_client_ssl_context(
                validated_base_url if gateway_uses_tls else None,
                gateway.ca_certificate,
                client_cert=None if candidate_only else gateway.client_cert,
                client_key=handshake_client_key,
                ca_signature_valid=ca_signature_valid,
            )
        except (OSError, ValueError):
            return _failure("transport", "The gateway TLS configuration could not be loaded. Check the CA certificate, client certificate, and key.")
        if gateway_uses_tls and handshake_ctx is not None:
            handshake_verify = handshake_ctx
            if not candidate_only and gateway.client_cert:
                credential_source = "stored"
    if strict:
        if gateway is None or gateway.auth_type != "oauth" or not gateway.oauth_config or gateway.oauth_config.get("grant_type") != "authorization_code":
            raise _PostAuthorizationFailure("unsupported_auth", "gateway")
        from mcpgateway.auth_context import extract_token_team_ids
        from mcpgateway.services.token_storage_service import build_token_user_context, TokenStorageService

        if progress is not None:
            progress.stage = "token"
        if not user_email or user_email == "unknown":
            raise _PostAuthorizationFailure("authorization_missing", "token")
        try:
            context = build_token_user_context(db, user_email, extract_token_team_ids(user), user.get("jwt_teams_claim"))
            stored_token = await TokenStorageService(db, user_context=context).read_validation_token(gateway.id, user_email)
        except Exception:
            raise _PostAuthorizationFailure("token_storage_unavailable", "token") from None
        if stored_token is None or stored_token.status == "unbound":
            raise _PostAuthorizationFailure("authorization_missing", "token")
        if stored_token.status != "valid" or not stored_token.access_token:
            raise _PostAuthorizationFailure("token_expired" if stored_token.status == "expired" else "invalid_token", "token")
        validation_access_token = stored_token.access_token
        headers["Authorization"] = f"Bearer {validation_access_token}"
        credential_source = "stored"
        if progress is not None:
            progress.stage = "negotiation"
    elif not candidate_only and gateway and gateway.auth_type == "oauth" and gateway.oauth_config and not form_supplies_authorization:
        grant_type = gateway.oauth_config.get("grant_type", "client_credentials")
        try:
            if grant_type == "authorization_code":
                # First-Party
                from mcpgateway.services.token_storage_service import TokenStorageService  # pylint: disable=import-outside-toplevel

                token_storage = TokenStorageService(db)
                access_token: Optional[str] = await token_storage.get_user_token(gateway.id, user_email) if user_email else None
                if not access_token:
                    return GatewayHandshakeResponse(
                        success=False,
                        latency_ms=_latency_ms(),
                        failure_class="auth",
                        error=f"Please authorize {gateway.name} first. Visit /oauth/authorize/{gateway.id} to complete OAuth flow.",
                    )
                headers["Authorization"] = f"Bearer {access_token}"
            else:
                oauth_manager = OAuthManager(request_timeout=settings.oauth_request_timeout, max_retries=settings.oauth_max_retries)
                access_token = await oauth_manager.get_access_token(
                    gateway.oauth_config, ca_certificate=gateway.ca_certificate if ca_signature_valid else None, client_cert=gateway.client_cert, client_key=handshake_client_key
                )
                headers["Authorization"] = f"Bearer {access_token}"
            credential_source = "stored"
        except Exception as e:
            logger.error("Failed to obtain OAuth access token for gateway %s: %s", gateway.name, sanitize_exception_message(str(e)))
            return GatewayHandshakeResponse(
                success=False,
                latency_ms=_latency_ms(),
                failure_class="auth",
                error=f"Token retrieval failed for MCP server '{gateway.name}': {_safe_connection_error_text(e)}. Check the OAuth client credentials and token URL.",
            )
    elif not candidate_only and gateway and gateway.auth_type in ("basic", "bearer", "authheaders") and gateway.auth_value:
        if isinstance(gateway.auth_value, dict):
            headers.update(gateway.auth_value)
        elif isinstance(gateway.auth_value, str):
            headers.update(decode_auth(gateway.auth_value))
        credential_source = "stored"

    # SigV4 signs each request, so it adds no stored header. The signature replaces any form Authorization header.
    handshake_sigv4_auth = None
    if not candidate_only and gateway and gateway.auth_type == "sigv4" and gateway.sigv4_config:
        try:
            handshake_sigv4_auth = build_stored_sigv4_auth(gateway.sigv4_config)
        except SigV4ConfigError:
            return _failure("auth", "The stored SigV4 credentials could not be loaded. Re-enter the credentials on the gateway.")
        form_headers = {key: value for key, value in form_headers.items() if key.lower() != "authorization"}
        credential_source = "stored"

    if form_headers:
        # `headers` holds only stored credential headers at this point (protocol headers are
        # layered on later), so its keys are exactly the stored credential key set.
        stored_credential_keys = {key.lower() for key in headers} if credential_source == "stored" else set()
        form_header_keys = {key.lower() for key in form_headers}
        overridden_stored_keys = form_header_keys & stored_credential_keys
        if overridden_stored_keys:
            # Drop the stored variant so a differently-cased form header really replaces it
            # instead of both being sent to the target.
            headers = {key: value for key, value in headers.items() if key.lower() not in overridden_stored_keys}
        headers.update(form_headers)
        if candidate_only or "authorization" in form_header_keys or overridden_stored_keys:
            credential_source = "form"

    def get_httpx_client_factory(
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[Any] = None,
        auth: Optional[Any] = None,
    ) -> "httpx2.AsyncClient":
        """Build the SDK's httpx client so it dials the pinned address with the gateway's TLS settings.

        Args:
            headers: Optional headers for the client
            timeout: Optional timeout for the client
            auth: Optional auth for the client

        Returns:
            httpx.AsyncClient: Configured HTTPX async client
        """
        # An explicit transport is what makes address pinning possible; it also opts this client
        # out of httpx's environment-proxy discovery, unlike the stateless discover probe.
        return httpx2.AsyncClient(
            follow_redirects=False,
            headers=headers,
            timeout=timeout if timeout else get_httpx2_timeout(),
            auth=auth,
            transport=_SniPinningTransport(
                sni_hostname=validated_hostname,
                pinned_hosts=[target["resolved_ip"]],
                verify=handshake_verify,
                limits=httpx2.Limits(
                    max_connections=settings.httpx_max_connections,
                    max_keepalive_connections=settings.httpx_max_keepalive_connections,
                    keepalive_expiry=settings.httpx_keepalive_expiry,
                ),
            ),
        )

    def _finish(result: GatewayHandshakeResponse) -> GatewayHandshakeResponse:
        """Attach strict stage results and remove credential echoes from upstream metadata."""
        if not strict:
            return result
        result.raw_preview = None
        result.stages = {"token": "ok", "negotiation": "ok", "tools_list": "ok"}  # nosec B105 - Stage labels.

        def redact(value: Any) -> Any:
            """Remove the stored token from all returned metadata strings."""
            if isinstance(value, str):
                return value.replace(validation_access_token, "[REDACTED]")
            if isinstance(value, dict):
                return {redact(key): redact(item) for key, item in value.items()}
            if isinstance(value, list):
                return [redact(item) for item in value]
            return value

        return GatewayHandshakeResponse.model_validate(redact(result.model_dump()))

    try:
        async with asyncio.timeout(10 if strict else settings.health_check_timeout):
            discover_result: Optional[Dict[str, Any]] = None

            # Skip server/discover probe in legacy mode — go straight to SDK initialize
            if settings.mcp_client_connect_mode != "legacy" and handshake_sigv4_auth is None:
                discover_headers = {
                    **headers,
                    "Host": target["original_authority"],
                    "MCP-Protocol-Version": MCP_STATELESS_PROTOCOL_VERSION,
                    "Mcp-Method": "server/discover",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
                # Per-request metadata required by the stateless mode: the server reads the requested
                # protocol version from `_meta`, not just from the HTTP header.
                request_meta = {
                    "io.modelcontextprotocol/protocolVersion": MCP_STATELESS_PROTOCOL_VERSION,
                    "io.modelcontextprotocol/clientInfo": {"name": "contextforge", "version": __version__},
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
                discover_payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "server/discover",
                    "params": {"_meta": request_meta},
                }
                async with ResilientHttpClient(client_args={"timeout": settings.federation_timeout, "verify": handshake_verify}) as client:
                    try:
                        response: httpx.Response = await client.request(method="POST", url=full_url, headers=discover_headers, json=discover_payload, extensions={"sni_hostname": validated_hostname})
                    except httpx.RequestError as e:
                        if strict:
                            raise _PostAuthorizationFailure("mcp_handshake_failed", "negotiation") from None
                        logger.warning("MCP handshake discover failed for %s: %s", sanitize_url_for_logging(validated_base_url), _safe_log_exception_text(e))
                        return _failure("transport", f"{_HANDSHAKE_TRANSPORT_COPY}: {_safe_connection_error_text(e)}")

                    if response.status_code in _REDIRECT_STATUS_CODES:
                        return _failure("transport", f"{_HANDSHAKE_TRANSPORT_COPY}: {_redirect_error_text(response.status_code, response.headers.get('Location'))}")

                    if strict and response.status_code in (401, 403):
                        raise _PostAuthorizationFailure(response_oauth_code(response) or ("invalid_token" if response.status_code == 401 else "mcp_handshake_failed"), "negotiation")
                    if response.status_code in (401, 403):
                        return _failure("auth", _HANDSHAKE_AUTH_COPY)

                    if 200 <= response.status_code < 300:
                        try:
                            body = response.json()
                            result_payload = body.get("result") if isinstance(body, dict) else None
                            # A bare `{"result": {}}`, or another method's result, is not evidence that
                            # the server implements discovery: fall through to the initialize probe.
                            if isinstance(result_payload, dict) and (isinstance(result_payload.get("capabilities"), dict) or isinstance(result_payload.get("supportedVersions"), list)):
                                if strict and (body.get("jsonrpc") != "2.0" or body.get("id") != 1 or "error" in body):
                                    raise _PostAuthorizationFailure("mcp_handshake_failed", "negotiation")
                                discover_result = result_payload
                        except ValueError:
                            discover_result = None

                    if discover_result is not None:
                        capabilities = discover_result.get("capabilities") if isinstance(discover_result.get("capabilities"), dict) else None
                        result_meta_value = discover_result.get("_meta")
                        result_meta = result_meta_value if isinstance(result_meta_value, dict) else {}
                        server_info_value = result_meta.get("io.modelcontextprotocol/serverInfo")
                        if not isinstance(server_info_value, dict):
                            server_info_value = discover_result.get("serverInfo")
                        server_info = server_info_value if isinstance(server_info_value, dict) else {}
                        component_counts: Dict[str, int] = {}
                        counts_partial = False
                        if strict:
                            if progress is not None:
                                progress.stage = "tools_list"
                                progress.negotiation_path = "server_discover"
                            if not capabilities or not isinstance(capabilities.get("tools"), dict):
                                raise _PostAuthorizationFailure("tools_unsupported", "tools_list")
                        if capabilities:
                            list_methods = {"tools": "tools/list", "resources": "resources/list", "prompts": "prompts/list"}
                            for cap_key, method in list_methods.items():
                                if cap_key not in capabilities or (strict and cap_key != "tools"):
                                    continue
                                try:
                                    list_headers = {**discover_headers, "Mcp-Method": method}
                                    list_response: httpx.Response = await client.request(
                                        method="POST",
                                        url=full_url,
                                        headers=list_headers,
                                        json={"jsonrpc": "2.0", "id": 2, "method": method, "params": {"_meta": request_meta}},
                                        extensions={"sni_hostname": validated_hostname},
                                    )
                                    if strict and not 200 <= list_response.status_code < 300:
                                        raise _PostAuthorizationFailure(
                                            response_oauth_code(list_response) or ("invalid_token" if list_response.status_code == 401 else "tools_list_failed"), "tools_list"
                                        )
                                    list_body = list_response.json()
                                    list_result = list_body.get("result") if isinstance(list_body, dict) else None
                                    if strict and (
                                        not isinstance(list_result, dict)
                                        or not isinstance(list_result.get("tools"), list)
                                        or list_body.get("jsonrpc") != "2.0"
                                        or list_body.get("id") != 2
                                        or "error" in list_body
                                    ):
                                        raise _PostAuthorizationFailure(response_oauth_code(list_response) or "tools_list_failed", "tools_list")
                                    if strict:
                                        ListToolsResult.model_validate(list_result)
                                    if isinstance(list_result, dict) and isinstance(list_result.get(cap_key), list):
                                        component_counts[cap_key] = len(list_result[cap_key])
                                        if list_result.get("nextCursor"):
                                            counts_partial = True
                                except _PostAuthorizationFailure:
                                    raise
                                except Exception as list_exc:
                                    if strict:
                                        raise _PostAuthorizationFailure("tools_list_failed", "tools_list") from None
                                    logger.debug("MCP handshake %s failed for %s: %s", method, sanitize_url_for_logging(validated_base_url), list_exc)

                        return _finish(
                            GatewayHandshakeResponse(
                                success=True,
                                latency_ms=_latency_ms(),
                                negotiation_path="server_discover",
                                protocol_version=MCP_STATELESS_PROTOCOL_VERSION,
                                server_name=server_info.get("name"),
                                server_version=server_info.get("version"),
                                capabilities=capabilities,
                                component_counts=component_counts or None,
                                counts_partial=counts_partial,
                                credential_source=credential_source,
                                raw_preview=None if strict else json.dumps(discover_result, default=str)[:4096],
                            )
                        )

            async def _probe_session(session: ClientSession) -> GatewayHandshakeResponse:
                """Run initialize plus first-page component listings on an open session.

                Args:
                    session: The connected MCP client session.

                Returns:
                    GatewayHandshakeResponse: The successful initialize-path result.
                """
                return _finish(
                    await _probe_mcp_session(
                        session, credential_source=credential_source, start_time=start_time, log_context=sanitize_url_for_logging(validated_base_url), strict=strict, progress=progress
                    )
                )

            try:
                # SECURITY: the SDK keeps the validated hostname (it rejects a server-advertised
                # endpoint whose origin differs from the one it connected to), while
                # _SniPinningTransport sends every request to the IP pinned at validation time
                # with TLS verified against that hostname, closing the same DNS rebinding window
                # as server/discover, on the follow-up requests too.
                if gateway and str(gateway.transport).lower() == "sse":
                    async with sse_client(url=hostname_url, headers=headers, httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, handshake_sigv4_auth)) as (read_stream, write_stream):
                        async with ClientSession(read_stream, write_stream) as session:
                            return await _probe_session(session)
                else:
                    probe_http_client = get_httpx_client_factory(headers=headers, timeout=settings.health_check_timeout, auth=handshake_sigv4_auth)
                    async with probe_http_client:
                        async with streamable_http_client(url=hostname_url, http_client=probe_http_client) as (read_stream, write_stream):
                            async with ClientSession(read_stream, write_stream) as session:
                                return await _probe_session(session)
            except (_PostAuthorizationFailure, TimeoutError):
                raise
            except Exception as e:
                root_cause: BaseException = e
                while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:  # pylint: disable=no-member
                    root_cause = root_cause.exceptions[0]  # pylint: disable=no-member
                if strict:
                    if isinstance(root_cause, _PostAuthorizationFailure):
                        raise root_cause
                    code = _strict_list_error(root_cause)
                    raise _PostAuthorizationFailure(code if code != "tools_list_failed" else "mcp_handshake_failed", "negotiation") from None
                failure_class, copy = _classify_handshake_error(root_cause)
                if failure_class == "transport":
                    copy = f"{copy}: {_safe_connection_error_text(root_cause)}"
                logger.warning("MCP handshake initialize failed for %s: %s", sanitize_url_for_logging(validated_base_url), _safe_log_exception_text(root_cause))
                return _failure(failure_class, copy)
    except TimeoutError:
        if strict:
            raise
        return _failure("transport", _HANDSHAKE_TRANSPORT_COPY)


# Lazy singleton - created on first access, not at module import time.
# This avoids instantiation when only exception classes are imported.
_gateway_service_instance = None  # pylint: disable=invalid-name


def __getattr__(name: str):
    """Module-level __getattr__ for lazy singleton creation.

    Args:
        name: The attribute name being accessed.

    Returns:
        The gateway_service singleton instance if name is "gateway_service".

    Raises:
        AttributeError: If the attribute name is not "gateway_service".
    """
    global _gateway_service_instance  # pylint: disable=global-statement
    if name == "gateway_service":
        if _gateway_service_instance is None:
            _gateway_service_instance = GatewayService()
        return _gateway_service_instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
