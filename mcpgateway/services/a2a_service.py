# -*- coding: utf-8 -*-
# pylint: disable=invalid-name, import-outside-toplevel, unused-import, no-name-in-module
"""Location: ./mcpgateway/services/a2a_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

A2A Agent Service

This module implements A2A (Agent-to-Agent) agent management for ContextForge.
It handles agent registration, listing, retrieval, updates, activation toggling, deletion,
and interactions with A2A-compatible agents.
"""

# Standard
import asyncio
import base64
import binascii
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import re
import time
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse
import uuid

# Third-Party
from fastapi import HTTPException
import httpx
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError
from sqlalchemy import and_, case, cast, delete, desc, func, or_, select, String, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.cache.a2a_stats_cache import a2a_stats_cache
from mcpgateway.common.oauth import is_sensitive_oauth_key
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import A2AAgentCard
from mcpgateway.db import A2AAgentMetric, A2AAgentMetricsHourly, A2ATask, EmailTeam
from mcpgateway.db import EmailTeamMember as DbEmailTeamMember
from mcpgateway.db import fresh_db_session, get_for_update, server_tool_association, utc_now
from mcpgateway.db import Tool as DbTool
from mcpgateway.observability import create_span, inject_trace_context_headers, set_span_attribute, set_span_error
from mcpgateway.plugins.utils import build_request_extensions, record_plugin_metrics
from mcpgateway.schemas import (
    A2AAgentAggregateMetrics,
    A2AAgentCreate,
    A2AAgentMetrics,
    A2AAgentSkill,
    A2AAgentRead,
    A2AAgentUpdate,
    A2ACardDecisionResponse,
    A2ACardVersionRead,
    A2APendingCardRead,
    A2ACardRefreshRequest,
    A2ACardRefreshResponse,
    A2AFetchCardRequest,
    A2AFetchCardResponse,
    A2AStoredCardRead,
    A2ATestError,
    first_missing_a2a_oauth_credential,
)
from mcpgateway.services.a2a_card_import import apply_extended_result, changed_card_paths, fetch_agent_card, fetch_stored_extended_card, normalize_card, same_json, same_origin, suggest_agent_fields
from mcpgateway.services.a2a_errors import A2AAgentError
from mcpgateway.services.a2a_oauth import A2A_OAUTH_TOKEN_PURPOSE, forget_a2a_oauth_failures, resolve_a2a_agent_oauth_headers
from mcpgateway.services.a2a_protocol import (
    dump_agent_skills,
    get_agent_skills,
    is_jsonrpc_a2a_agent,
    is_terminal_task_state,
    is_v1_a2a_protocol,
    jsonrpc_error_message,
    prepare_a2a_invocation,
    prepare_pinned_a2a_invocation,
    resolve_a2a_headers,
    task_state_severity,
)
from mcpgateway.services.a2a_reachability import apply_observation, observation_for
from mcpgateway.services.audit_trail_service import get_audit_trail_service
from mcpgateway.services.base_service import BaseService
from mcpgateway.services.encryption_service import protect_oauth_config_for_storage
from mcpgateway.services.gateway_service_token_cache import get_service_token_cache
from mcpgateway.services.http_client_service import get_isolated_http_client
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.metrics_cleanup_service import delete_metrics_in_batches, pause_rollup_during_purge
from mcpgateway.services.observability_service import current_trace_id, ObservabilityService
from mcpgateway.services.structured_logger import get_structured_logger
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.utils.admin_check import agent_visible_to, is_user_admin
from mcpgateway.utils.correlation_id import get_correlation_id
from mcpgateway.utils.create_slug import slugify
from mcpgateway.utils.header_filtering import filter_sensitive_headers as _filter_sensitive_headers
from mcpgateway.utils.pagination import unified_paginate
from mcpgateway.utils.services_auth import decode_auth, encode_auth, rebuild_basic_auth_with_stored_password
from mcpgateway.utils.sqlalchemy_modifier import json_contains_tag_expr
from mcpgateway.utils.ssrf_pinning import resolve_pinned_target
from mcpgateway.utils.trace_redaction import is_input_capture_enabled, is_output_capture_enabled, serialize_trace_payload
from mcpgateway.utils.error_formatter import ErrorFormatter, PublicValidationError, unexpected_error_detail

# Cache import (lazy to avoid circular dependencies)
_REGISTRY_CACHE = None
_TOOL_LOOKUP_CACHE = None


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


def _validate_uaid_endpoint_domain(endpoint_url: str, operation_context: str = "operation") -> None:
    """Validate that an endpoint URL's domain is allowed for UAID operations.

    This enforces fail-closed domain allowlist security for UAID-enabled agents.
    Empty allowlist blocks all external routing unless UAID_ALLOW_ALL_DOMAINS=true.

    Args:
        endpoint_url: The endpoint URL to validate (e.g., "https://agent.example.com/api")
        operation_context: Description of operation for error messages (e.g., "registration", "invocation")

    Raises:
        ValueError: If domain is not in UAID_ALLOWED_DOMAINS or allowlist is empty

    Security Note:
        This validation prevents SSRF and unauthorized cross-gateway routing by requiring
        explicit domain authorization. Bypassing this check via UAID_ALLOW_ALL_DOMAINS=true
        is unsafe for production and should only be used in development/testing.
    """
    # Check if bypass flag is set (unsafe for production)
    if getattr(settings, "uaid_allow_all_domains", False):
        return  # Bypass validation (development/testing only)

    # Get domain allowlist (fail-closed: empty list means no domains allowed)
    allowed_domains = getattr(settings, "uaid_allowed_domains", [])
    if not allowed_domains:
        raise PublicValidationError(
            f"UAID {operation_context} blocked for security: UAID_ALLOWED_DOMAINS is empty. "
            f"Cannot use endpoint {endpoint_url!r} without explicit domain allowlist. "
            f"Configure UAID_ALLOWED_DOMAINS to authorize trusted destination domains, "
            f"or set UAID_ALLOW_ALL_DOMAINS=true for development (unsafe for production)."
        )

    # Extract domain from URL for validation
    # Handle URLs with or without scheme
    url_to_parse = endpoint_url if endpoint_url.startswith(("http://", "https://")) else f"https://{endpoint_url}"
    parsed = urlparse(url_to_parse)

    # Extract hostname:port (netloc) for validation to support port-specific allowlisting
    # Examples:
    #   - "https://127.0.0.1:4444/api" → "127.0.0.1:4444"
    #   - "https://example.com/api" → "example.com" (no port)
    #   - "[::1]:8080" → "[::1]:8080"
    if parsed.netloc:
        endpoint_domain = parsed.netloc
    elif parsed.hostname:  # pragma: no cover
        # Fallback: just hostname if netloc is empty
        endpoint_domain = parsed.hostname
    elif endpoint_url.startswith("[") and "]" in endpoint_url:  # pragma: no cover
        # IPv6 with brackets: [::1]:8080 -> [::1]:8080
        endpoint_domain = endpoint_url.split("/", maxsplit=1)[0]
    else:  # pragma: no cover
        # Regular hostname or IPv4: example.com:8080 -> example.com:8080
        endpoint_domain = endpoint_url.split("/", maxsplit=1)[0]

    # Validate against allowlist with subdomain matching
    # Matching logic:
    #   - Exact match: "127.0.0.1:4444" == "127.0.0.1:4444"
    #   - Subdomain match: "api.example.com:8080" matches "example.com:8080" (same port)
    #   - Subdomain match: "api.example.com" matches "example.com" (no port required)
    #   - No match: "api.example.com:8080" does NOT match "example.com:9090" (different port)
    #   - IPv6 match: "[::1]:8080" matches "::1" (brackets stripped for comparison)
    def domain_matches(endpoint: str, allowed: str) -> bool:
        """Check if endpoint domain matches allowed domain (with subdomain support)."""
        # Exact match
        if endpoint == allowed:
            return True

        # Helper to parse hostname and port from domain string
        def parse_host_port(domain: str) -> tuple[str, str | None]:
            """Parse domain into (hostname, port).

            Returns:
                (hostname, port) where port is None if not present

            Examples:
                "example.com:8080" → ("example.com", "8080")
                "example.com" → ("example.com", None)
                "[::1]:8080" → ("::1", "8080")
                "[::1]" → ("::1", None)
                "::1" → ("::1", None)
                "2001:db8::1" → ("2001:db8::1", None)
                "2001:0db8:0000:0000:0000:0000:0000:0001" → ("2001:0db8:0000:0000:0000:0000:0000:0001", None)
            """
            # Handle IPv6 with brackets: [::1]:8080 or [::1]
            if domain.startswith("["):
                if "]:" in domain:
                    # [::1]:8080 → ::1, 8080
                    host, port = domain.split("]:", 1)
                    return (host[1:], port)  # Remove leading [
                if domain.endswith("]"):
                    # [::1] → ::1, None
                    return (domain[1:-1], None)
                # Malformed, treat as-is  # pragma: no cover
                return (domain, None)  # pragma: no cover

            # Count colons to distinguish IPv6 from hostname:port
            # IPv6 addresses have multiple colons (::1 has 2, 2001:db8::1 has 3+)
            # hostname:port has exactly one colon
            colon_count = domain.count(":")

            if colon_count == 0:
                # No colons, just a hostname
                return (domain, None)
            if colon_count == 1:
                # Exactly one colon, likely hostname:port
                parts = domain.split(":", 1)
                # Verify the second part is a valid port number
                if parts[1].isdigit():
                    return (parts[0], parts[1])
                # Not a port, treat whole thing as hostname  # pragma: no cover
                return (domain, None)  # pragma: no cover
            # Multiple colons, must be IPv6 without brackets (::1, 2001:db8::1, etc.)
            return (domain, None)

        endpoint_host, endpoint_port = parse_host_port(endpoint)
        allowed_host, allowed_port = parse_host_port(allowed)

        # If both have ports, they must match
        if endpoint_port is not None and allowed_port is not None:
            if endpoint_port != allowed_port:
                return False
            # Ports match, now check hostname (subdomain matching)
            return endpoint_host == allowed_host or endpoint_host.endswith(f".{allowed_host}")

        # If only one has a port, check if hostnames match (ignore port mismatch)
        # This allows "example.com" in allowlist to match "example.com:8080" in endpoint
        # But "example.com:8080" in allowlist requires exact port match
        if allowed_port is None:
            # Allowed domain has no port, so port-agnostic matching
            return endpoint_host == allowed_host or endpoint_host.endswith(f".{allowed_host}")
        # Allowed domain has a port, but endpoint doesn't - no match
        return False

    if not any(domain_matches(endpoint_domain, d) for d in allowed_domains):
        raise PublicValidationError(
            f"UAID {operation_context} blocked: endpoint domain {endpoint_domain!r} not in UAID_ALLOWED_DOMAINS. "
            f"Endpoint: {endpoint_url!r}. "
            f"Allowed domains: {allowed_domains!r}. "
            f"Add the domain to UAID_ALLOWED_DOMAINS or set UAID_ALLOW_ALL_DOMAINS=true for development."
        )


def _is_jwt_token(token: str) -> bool:
    """Check if a token looks like a JWT (has 2 dots, 3 base64url parts).

    Rejects local opaque tokens (cf_sess_*, cf_pat_*) that remote gateways
    cannot validate.

    Args:
        token: The token string to check.

    Returns:
        True if the token appears to be a JWT, False otherwise.
    """
    if not token:
        return False
    # Reject local opaque tokens - remote gateways cannot validate these
    if token.startswith(("cf_sess_", "cf_pat_")):
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    # Lightweight check: each part should be base64url-decodable and non-empty
    for part in parts:
        if not part:
            return False
        try:
            padded = part + "=" * (-len(part) % 4)
            base64.urlsafe_b64decode(padded)
        except Exception:
            return False
    return True


# Initialize logging service first
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)

# Initialize structured logger for A2A lifecycle tracking
structured_logger = get_structured_logger("a2a_service")

# Flag to track if we've logged the cross-gateway authentication warning (log once per process)
_cross_gateway_auth_warning_logged = False


async def _publish_a2a_invalidation(message_type: str, **kwargs: Any) -> None:
    """Publish a cache invalidation message to Redis for Rust L1 eviction."""
    try:
        # First-Party
        from mcpgateway.utils.redis_client import get_redis_client  # pylint: disable=import-outside-toplevel

        redis = await get_redis_client()
        if redis is None:
            return
        # Third-Party
        import meteorjson as orjson  # pylint: disable=import-outside-toplevel

        payload = orjson.dumps({"type": message_type, **kwargs}).decode()
        await redis.publish("mcpgw:a2a:invalidate", payload)
    except Exception as e:
        logger.warning("Failed to publish A2A cache invalidation: %s", e)


A2A_DISABLED_DETAIL = {"error": "a2a_disabled", "message": "A2A is disabled on this gateway"}


def a2a_enabled() -> bool:
    """Return whether A2A is enabled on this gateway.

    Returns:
        bool: ``True`` when ``MCPGATEWAY_A2A_ENABLED`` is set.

    Examples:
        >>> isinstance(a2a_enabled(), bool)
        True
    """
    return settings.mcpgateway_a2a_enabled


def raise_if_a2a_disabled() -> None:
    """Raise the typed 404 when A2A is disabled.

    Raises:
        HTTPException: 404 with ``detail.error == "a2a_disabled"`` when A2A is disabled.

    Examples:
        >>> from unittest.mock import patch
        >>> with patch("mcpgateway.services.a2a_service.settings.mcpgateway_a2a_enabled", False):
        ...     try:
        ...         raise_if_a2a_disabled()
        ...     except HTTPException as exc:
        ...         exc.status_code, exc.detail["error"]
        (404, 'a2a_disabled')
    """
    if not a2a_enabled():
        logger.warning("A2A request rejected because A2A is disabled")
        raise HTTPException(status_code=404, detail=dict(A2A_DISABLED_DETAIL))


# Strong references to in-flight invalidation tasks. The event loop only keeps a
# weak reference to a task, so without this a fire-and-forget task can be garbage
# collected before it completes.
_BACKGROUND_TASKS: Set["asyncio.Task[None]"] = set()


def _log_invalidation_task_exception(task: "asyncio.Task[None]") -> None:
    """Log an exception raised inside a background invalidation task.

    `_publish_a2a_invalidation()` handles its own errors, so this callback is a guard
    against unexpected failures and does not log in normal operation.

    Args:
        task: The completed invalidation task.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("A2A cache invalidation task failed: %s", exc)


def _schedule_a2a_invalidation(agent_name: str) -> None:
    """Schedule a best-effort A2A cache invalidation publish.

    The coroutine is constructed only after a running loop is confirmed and the
    task is retained until completion, so a scheduling failure cannot leak an
    un-awaited coroutine and a live task cannot be garbage collected early.

    Args:
        agent_name: Name of the agent whose cache entry should be invalidated.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # No running event loop (e.g., in tests)

    coro = _publish_a2a_invalidation("agent", name=agent_name)
    try:
        task = loop.create_task(coro)
    except Exception as exc:  # pylint: disable=broad-except
        coro.close()
        logger.warning("Rust-cache invalidation scheduling failed for agent %s: %s", agent_name, exc)
        return

    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    task.add_done_callback(_log_invalidation_task_exception)


def _require_secret_reentry_on_token_url_change(new_config: Optional[Dict[str, Any]], stored_config: Optional[Dict[str, Any]]) -> None:
    """Refuse to reuse a stored client secret for a different token endpoint source.

    A masked placeholder keeps the stored secret. If the token URL or OIDC discovery
    URL changes, the gateway could send that secret to a new host, so the caller must
    send the secret again.

    Args:
        new_config: Incoming ``oauth_config`` of an update.
        stored_config: ``oauth_config`` stored for the agent.

    Raises:
        PublicValidationError: If a masked secret is kept while the token or discovery URL changes.

    Examples:
        >>> _require_secret_reentry_on_token_url_change({"token_url": "https://a/t", "client_secret": "new"}, {"token_url": "https://b/t"})  # pragma: allowlist secret
        >>> _require_secret_reentry_on_token_url_change({"token_url": "https://a/t", "client_secret": "*****"}, {"token_url": "https://a/t"})  # pragma: allowlist secret
        >>> _require_secret_reentry_on_token_url_change({"token_url": "https://a/t", "client_secret": "*****"}, {"token_url": "https://b/t"})  # pragma: allowlist secret
        Traceback (most recent call last):
            ...
        mcpgateway.utils.error_formatter.PublicValidationError: Send the OAuth client secret again when you change the token URL or the discovery URL.
    """
    if not isinstance(new_config, dict) or not isinstance(stored_config, dict):
        return
    new_discovery = new_config.get("discovery")
    stored_discovery = stored_config.get("discovery")
    new_discovery_url = new_discovery.get("openIdConnectUrl") if isinstance(new_discovery, dict) else None
    stored_discovery_url = stored_discovery.get("openIdConnectUrl") if isinstance(stored_discovery, dict) else None
    if new_config.get("token_url") == stored_config.get("token_url") and new_discovery_url == stored_discovery_url:
        return
    if any(is_sensitive_oauth_key(key) and value == settings.masked_auth_value for key, value in new_config.items()):
        raise PublicValidationError("Send the OAuth client secret again when you change the token URL or the discovery URL.")


_TASK_CREATING_METHODS = frozenset({"messagesend", "messagestream", "sendmessage", "sendstreamingmessage"})


def _request_may_create_task(parameters: Any) -> bool:
    """Return True when a request can create a task, so the gateway may store the task of the reply and set its owner.

    A raw JSON-RPC request creates a task only through a send method. A request that names a task, in the
    message or beside it, continues or reads a task and never creates one. Every other shape, such as ``{"query": ...}``
    or ``{"message": ...}`` without a task ID, sends a new message.

    Args:
        parameters: Invoke parameters in any shape the gateway accepts.

    Returns:
        bool: Whether the gateway may create the task row for the reply.

    Examples:
        >>> _request_may_create_task({"query": "hi"})
        True
        >>> _request_may_create_task({"jsonrpc": "2.0", "method": "message/send", "params": {"message": {"parts": []}}})
        True
        >>> _request_may_create_task({"jsonrpc": "2.0", "method": "tasks/get", "params": {"id": "t1"}})
        False
        >>> _request_may_create_task({"jsonrpc": "2.0", "method": "SendMessage", "params": {"message": {"taskId": "t1"}}})
        False
        >>> _request_may_create_task({"message": {"parts": []}, "taskId": "t1"})
        False
    """
    if not isinstance(parameters, dict):
        return True
    method = parameters.get("method")
    if isinstance(method, str) and method and re.sub(r"[^a-z]", "", method.lower()) not in _TASK_CREATING_METHODS:
        return False
    params = parameters.get("params") if isinstance(parameters.get("params"), dict) else {}
    for holder in (parameters, params):
        if holder.get("taskId") or (isinstance(holder.get("message"), dict) and holder["message"].get("taskId")):
            return False
    return True


def _credential_changed(current: Optional[str], original: Optional[str]) -> bool:
    """Return whether two stored credentials hold different values.

    Stored credentials are encrypted with a random nonce, so equal values have different ciphertext.

    Args:
        current: Stored credential after the edit.
        original: Stored credential before the edit.

    Returns:
        ``True`` when the decoded values differ, or when either cannot be decoded.
    """
    if current == original:
        return False
    try:
        return decode_auth(current) != decode_auth(original)
    except Exception:  # pylint: disable=broad-except
        return True


def _origin_of(url: Optional[str]) -> Optional[str]:
    """Return the scheme, host, and port of a URL as an origin URL, parsed as the card fetch parses it.

    The well-known card path belongs to the origin, not to the path of the agent endpoint.

    Args:
        url: Agent endpoint URL, or ``None``.

    Returns:
        The origin without path, query, or fragment, or ``None`` when ``url`` is missing or invalid.

    Examples:
        >>> _origin_of("https://agent.example.com/rpc/v1?x=1")
        'https://agent.example.com'
        >>> _origin_of("http://127.0.0.1:9100/rpc")
        'http://127.0.0.1:9100'
        >>> _origin_of("https://agent.example.com:443/rpc")
        'https://agent.example.com'
        >>> _origin_of("not a url") is None
        True
        >>> _origin_of(None) is None
        True
    """
    if not url:
        return None
    try:
        parsed = TypeAdapter(AnyHttpUrl).validate_python(url)
    except ValidationError:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    port = f":{parsed.port}" if parsed.port and parsed.port != default_port else ""
    return f"{parsed.scheme}://{parsed.host}{port}"


class A2ACardRefreshThrottledError(Exception):
    """Raised when an agent card is re-fetched again before the minimum interval has passed.

    Attributes:
        retry_after: Seconds until the next re-fetch is allowed.
    """

    def __init__(self, retry_after: int):
        """Store the wait time.

        Args:
            retry_after: Seconds until the next re-fetch is allowed.
        """
        super().__init__(f"Agent Card was re-fetched recently. Retry in {retry_after} seconds")
        self.retry_after = retry_after


class A2AAgentNotFoundError(A2AAgentError):
    """Raised when a requested A2A agent is not found.

    Examples:
        >>> try:
        ...     raise A2AAgentNotFoundError("Agent 'test-agent' not found")
        ... except A2AAgentNotFoundError as e:
        ...     str(e)
        "Agent 'test-agent' not found"
        >>> try:
        ...     raise A2AAgentNotFoundError("No such agent")
        ... except A2AAgentError as e:
        ...     isinstance(e, A2AAgentError)  # Should inherit from A2AAgentError
        True
    """


_CARD_CREDENTIAL_AUTH_TYPES = ("basic", "bearer", "authheaders")


class A2ACardNotFoundError(A2AAgentNotFoundError):
    """Raised when no Agent Card is pending for the agent."""


class A2ACardConflictError(A2AAgentError):
    """Raised when the caller reviewed a pending version that another refresh replaced."""


class A2ACardWriteError(A2AAgentError):
    """Raised when the database write of a card decision fails."""


class A2ARegistrationToolError(A2AAgentError):
    """Raised when a registration fails because the agent tool cannot be created."""


class A2ARegistrationToolConflictError(A2ARegistrationToolError):
    """Raised when a registration fails because the agent tool name conflicts with an existing tool."""


class A2ARegistrationCleanupError(A2ARegistrationToolError):
    """Raised when a registration failed and the gateway could not remove the agent it had committed."""


class A2AAgentToolSyncError(A2AAgentError):
    """Raised when an agent update succeeded but the gateway could not create the tool the agent lacks."""


class A2AAgentDisabledError(A2AAgentError):
    """Raised when an invoked A2A agent is disabled."""


DEFAULT_A2A_TEST_MESSAGE = "ContextForge A2A agent connectivity test"
DEFAULT_A2A_TEST_INTERACTION_TYPE = "test"
A2A_TEST_NOT_FOUND_MESSAGE = "A2A agent not found"
A2A_TEST_AGENT_ERROR_MESSAGE = "A2A agent invocation failed"
A2A_TEST_AGENT_DISABLED_MESSAGE = "A2A agent is disabled"


@dataclass(frozen=True)
class A2ATestOutcome:
    """Classified result of an A2A agent test invocation.

    Attributes:
        status_code: HTTP status matching the outcome (200, 404, 502, 422 or 500).
        body: Response envelope. Success carries ``success``, ``result``, ``agent_name`` and
            ``test_timestamp``. Failure carries ``success``, ``error``, ``error_type`` and ``agent_id``.
    """

    status_code: int
    body: Dict[str, Any]


class A2ATaskOwnerError(A2AAgentError):
    """Raised when an agent reply names a task that another caller created."""


class A2ATaskStateError(A2AAgentError):
    """Raised when an A2A task is in a state that does not allow the requested operation."""


class A2AAgentNameConflictError(A2AAgentError):
    """Raised when an A2A agent name conflicts with an existing one."""

    def __init__(self, name: str, is_active: bool = True, agent_id: Optional[str] = None, visibility: Optional[str] = "public"):
        """Initialize an A2AAgentNameConflictError exception.

        Creates an exception that indicates an agent name conflict, with additional
        context about whether the conflicting agent is active and its ID if known.

        Args:
            name: The agent name that caused the conflict.
            is_active: Whether the conflicting agent is currently active.
            agent_id: The ID of the conflicting agent, if known.
            visibility: The visibility level of the conflicting agent (private, team, public).

        Examples:
            >>> error = A2AAgentNameConflictError("test-agent")
            >>> error.name
            'test-agent'
            >>> error.is_active
            True
            >>> error.agent_id is None
            True
            >>> "test-agent" in str(error)
            True
            >>>
            >>> # Test inactive agent conflict
            >>> error = A2AAgentNameConflictError("inactive-agent", is_active=False, agent_id="agent-123")
            >>> error.is_active
            False
            >>> error.agent_id
            'agent-123'
            >>> "inactive" in str(error)
            True
            >>> "agent-123" in str(error)
            True
        """
        self.name = name
        self.is_active = is_active
        self.agent_id = agent_id
        message = f"{visibility.capitalize()} A2A Agent already exists with name: {name}"
        if not is_active:
            message += f" (currently inactive, ID: {agent_id})"
        super().__init__(message)


def _validate_a2a_team_assignment(db: Session, user_email: Optional[str], target_team_id: Optional[str]) -> None:
    """Validate team assignment for A2A agent updates.

    Args:
        db: Database session used for membership checks.
        user_email: Requesting user email. When omitted, ownership checks are skipped.
        target_team_id: Team identifier to validate.

    Raises:
        ValueError: If team does not exist or caller lacks ownership.
    """
    if not target_team_id:
        raise PublicValidationError("Cannot set visibility to 'team' without a team_id")

    team = db.query(EmailTeam).filter(EmailTeam.id == target_team_id).first()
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


def require_a2a_registration_scope(db: Session, user_email: Optional[str], token_teams: Optional[List[str]], team_id: Optional[str], visibility: str) -> None:
    """Validate the caller's visibility on a proposed agent.

    Args:
        db: Database session for admin lookup.
        user_email: Authenticated agent owner.
        token_teams: Effective caller team scope.
        team_id: Resolved agent team.
        visibility: Proposed agent visibility.

    Raises:
        PermissionError: If the agent would fall outside the caller's scope.
        PublicValidationError: If the visibility or team assignment is invalid.
    """
    if visibility not in {"public", "private", "team"}:
        raise PublicValidationError("Invalid A2A agent visibility")
    if visibility == "team" and not team_id:
        raise PublicValidationError("Team visibility requires a team")
    proposed = DbA2AAgent(visibility=visibility, team_id=team_id, owner_email=user_email)
    denied = "The requested A2A agent is outside your access scope"
    if (team_id and token_teams is not None and team_id not in token_teams) or not agent_visible_to(db, proposed, user_email, token_teams):
        raise PermissionError(denied)
    if team_id:
        team_query = select(EmailTeam.id).where(EmailTeam.id == team_id, EmailTeam.is_active.is_(True))
        if not (token_teams is None and is_user_admin(db, user_email)):
            team_query = team_query.join(DbEmailTeamMember, DbEmailTeamMember.team_id == EmailTeam.id).where(DbEmailTeamMember.user_email == user_email, DbEmailTeamMember.is_active.is_(True))
        try:
            active_team_id = db.scalar(team_query)
        except SQLAlchemyError as exc:
            db.rollback()
            raise PermissionError(denied) from exc
        if active_team_id != team_id:
            raise PermissionError(denied)


_SAFE_OAUTH_CONFIG_KEYS = ("grant_type", "authorization_url", "token_url", "scopes", "scope")


_SECURITY_SCHEME_NAMES = {"basic": "basicAuth", "bearer": "bearerAuth", "query_param": "apiKeyAuth", "oauth": "oauth2Auth"}  # pragma: allowlist secret


def _oauth_scope_names(safe: Dict[str, Any]) -> List[str]:
    """Return scope names from stored ``scopes`` (list or string) or legacy ``scope`` (string).

    Args:
        safe: Allowlisted OAuth configuration fields.

    Returns:
        The scope names, empty when none are configured.
    """
    raw = safe.get("scopes") or safe.get("scope") or []
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    elif not isinstance(raw, (list, tuple)):
        return []
    return [str(scope).strip() for scope in raw if str(scope).strip()]


def _oauth2_security_scheme(oauth_config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Build an ``oauth2SecurityScheme`` dict from non-secret OAuth config fields.

    Reads only the allowlisted keys a client needs to start a flow (the same
    allowlist ``gateway_service.py`` uses for OAuth config comparison).
    Never reads ``client_secret``, ``private_key``, or any other credential value.

    Args:
        oauth_config: The agent's stored OAuth configuration dict.

    Returns:
        A dict shaped as A2A 1.0's ``SecurityScheme.oauth2SecurityScheme``, or
        ``None`` when the grant type is unsupported or a URL the flow requires is missing.
    """
    safe = {key: oauth_config[key] for key in _SAFE_OAUTH_CONFIG_KEYS if oauth_config.get(key)}
    scopes = {scope: scope for scope in _oauth_scope_names(safe)}
    token_url = safe.get("token_url")
    if not token_url:
        return None

    grant_type = safe.get("grant_type")
    if grant_type == "client_credentials":
        flows: Dict[str, Any] = {"clientCredentials": {"tokenUrl": token_url, "scopes": scopes}}
    elif grant_type == "authorization_code" and safe.get("authorization_url"):
        flows = {"authorizationCode": {"authorizationUrl": safe["authorization_url"], "tokenUrl": token_url, "scopes": scopes}}
    else:
        return None

    return {"oauth2SecurityScheme": {"flows": flows}}


def _build_security_scheme(agent: DbA2AAgent) -> tuple[Optional[Dict[str, Any]], Optional[List[Dict[str, Any]]]]:
    """Derive ``securitySchemes``/``securityRequirements`` from an agent's auth config.

    Only ever reads the auth *configuration* (type, query param names,
    non-secret OAuth fields) — never ``auth_value`` or any decrypted credential,
    matching the acceptance criterion that this must not disclose credential values.
    Returns no scheme when a schema-required field cannot be surfaced.

    Args:
        agent: The agent to derive a security scheme for.

    Returns:
        A ``(securitySchemes, securityRequirements)`` pair, or ``(None, None)``
        when the agent has no auth configured, its auth type is unrecognized,
        or the scheme cannot be expressed schema-validly.
    """
    auth_type = (agent.auth_type or "").lower()
    scheme: Optional[Dict[str, Any]]
    if auth_type == "basic":
        scheme = {"httpAuthSecurityScheme": {"scheme": "basic"}}
    elif auth_type == "bearer":
        scheme = {"httpAuthSecurityScheme": {"scheme": "bearer"}}
    elif auth_type == "query_param":
        # auth_query_params stores {"param_name": "<encrypted value>"}: the dict
        # key is the plaintext param name. Only the first name is surfaced.
        param_names = list((agent.auth_query_params or {}).keys())
        scheme = {"apiKeySecurityScheme": {"location": "query", "name": param_names[0]}} if param_names else None
    elif auth_type == "oauth":
        scheme = _oauth2_security_scheme(agent.oauth_config or {})
    else:
        # authheaders keeps its header name inside the encrypted auth_value blob,
        # so the required API-key ``name`` cannot be surfaced without decryption.
        scheme = None

    if scheme is None:
        if auth_type:
            logger.debug("Omitting A2A card security scheme for agent %s: auth type %r cannot be expressed schema-validly from stored configuration", agent.id, auth_type)
        return None, None

    scheme_name = _SECURITY_SCHEME_NAMES[auth_type]
    # An unscoped StringList serializes to {} (protobuf JSON omits the empty
    # repeated "list" field), verified against the installed a2a SDK's own
    # MessageToDict output — not {"list": []}.
    return {scheme_name: scheme}, [{"schemes": {scheme_name: {}}}]


def _utc_isoformat(value: datetime) -> str:
    """Return an ISO 8601 string in UTC. SQLite returns naive values, which the gateway stores in UTC."""
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


class A2AAgentService(BaseService):
    """Service for managing A2A agents in the gateway.

    Provides methods to create, list, retrieve, update, set state, and delete agent records.
    Also supports interactions with A2A-compatible agents.
    """

    _visibility_model_cls = DbA2AAgent

    def __init__(self) -> None:
        """Initialize a new A2AAgentService instance."""
        self._initialized = False
        self._event_streams: List[AsyncGenerator[str, None]] = []
        self._card_refresh_attempts: Dict[str, float] = {}

    async def initialize(self) -> None:
        """Initialize the A2A agent service."""
        if not self._initialized:
            logger.info("Initializing A2A Agent Service")
            self._initialized = True

    async def shutdown(self) -> None:
        """Shutdown the A2A agent service and cleanup resources."""
        if self._initialized:
            logger.info("Shutting down A2A Agent Service")
            self._initialized = False

    def _get_team_name(self, db: Session, team_id: Optional[str]) -> Optional[str]:
        """Retrieve the team name given a team ID.

        Args:
            db (Session): Database session for querying teams.
            team_id (Optional[str]): The ID of the team.

        Returns:
            Optional[str]: The name of the team if found, otherwise None.
        """
        if not team_id:
            return None

        team = db.query(EmailTeam).filter(EmailTeam.id == team_id, EmailTeam.is_active.is_(True)).first()
        db.commit()  # Release transaction to avoid idle-in-transaction
        return team.name if team else None

    def _batch_get_team_names(self, db: Session, team_ids: List[str]) -> Dict[str, str]:
        """Batch retrieve team names for multiple team IDs.

        This method fetches team names in a single query to avoid N+1 issues
        when converting multiple agents to schemas in list operations.

        Args:
            db (Session): Database session for querying teams.
            team_ids (List[str]): List of team IDs to look up.

        Returns:
            Dict[str, str]: Mapping of team_id -> team_name for active teams.
        """
        if not team_ids:
            return {}

        # Single query for all teams
        teams = db.query(EmailTeam.id, EmailTeam.name).filter(EmailTeam.id.in_(team_ids), EmailTeam.is_active.is_(True)).all()

        return {team.id: team.name for team in teams}

    # SQLite and some other dialects cap bound parameters; chunk large IN lists.
    CARD_VERSION_IN_CHUNK = 500

    def batch_get_card_versions(self, db: Session, agent_ids: List[str]) -> Dict[str, int]:
        """Return the highest stored Agent Card version for each agent.

        The version is the maximum across every stored kind (public and extended)
        and status. Agents with no stored card are omitted from the result.
        Callers treat a missing key as null. Large ID lists are queried in chunks
        so a single IN clause does not exceed database parameter limits.

        Args:
            db (Session): Database session for querying stored cards.
            agent_ids (List[str]): Agent IDs to look up.

        Returns:
            Dict[str, int]: Mapping of agent_id -> highest card version.
        """
        if not agent_ids:
            return {}

        versions: Dict[str, int] = {}
        chunk_size = self.CARD_VERSION_IN_CHUNK
        for offset in range(0, len(agent_ids), chunk_size):
            chunk = agent_ids[offset : offset + chunk_size]
            rows = db.query(A2AAgentCard.a2a_agent_id, func.max(A2AAgentCard.version)).filter(A2AAgentCard.a2a_agent_id.in_(chunk)).group_by(A2AAgentCard.a2a_agent_id).all()
            versions.update(rows)
        return versions

    async def _check_agent_access(
        self,
        db: Session,
        agent: DbA2AAgent,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> bool:
        """Check if user has access to agent based on visibility rules.

        Args:
            db: Database session for admin lookup
            agent: The agent to check access for
            user_email: User's email for owner matching
            token_teams: Teams from JWT. None = admin bypass ONLY when user_email is also None; [] = public-only

        Returns:
            True if access allowed, False otherwise.
        """
        return agent_visible_to(db, agent, user_email, token_teams)

    def _visible_agent_filters(
        self,
        db: Session,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        include_inactive: bool = False,
    ) -> List[Any]:
        """Return the SQL predicates that select agents visible to the caller.

        Disabled agents are excluded unless ``include_inactive`` is true.

        Note: admin bypass here requires BOTH token_teams=None AND
        user_email=None.  When token_teams=None but user_email is set
        (admin with email context), the query runs but includes all
        team-scoped agents — this is intentionally more restrictive than
        _check_agent_access's admin bypass to prevent list_tasks from
        returning private agents owned by other users.

        PR #4341: Admin bypass (user_email=None AND token_teams=None) selects
        public + team visibility only, explicitly excluding private agents.
        This aligns with the post-#4341 invariant: admin bypass must not grant
        visibility to another user's private resources.

        Args:
            db: Database session.
            user_email: Email of the caller for owner matching.
            token_teams: Teams from the token.
            include_inactive: Keep disabled agents when true.

        Returns:
            List[Any]: Predicates to combine with AND.
        """
        filters: List[Any] = []
        if not include_inactive:
            filters.append(DbA2AAgent.enabled.is_(True))

        if user_email is None and token_teams is None:
            filters.append(DbA2AAgent.visibility.in_(["public", "team"]))
            return filters

        # Build visibility predicate matching _check_agent_access rules.
        visibility_filters = [DbA2AAgent.visibility == "public"]
        caller_is_admin = token_teams is None and user_email is not None and is_user_admin(db, user_email)

        is_public_only = not user_email or (token_teams is not None and len(token_teams) == 0)
        if not is_public_only:
            if token_teams is not None and len(token_teams) > 0:
                visibility_filters.append(and_(DbA2AAgent.visibility == "team", DbA2AAgent.team_id.in_(token_teams)))
            elif token_teams is None and caller_is_admin:
                # token_teams is None with user_email set → admin with email context
                visibility_filters.append(DbA2AAgent.visibility == "team")
            # Non-admin with token_teams=None must not see all team agents;
            # the own-private clause below still applies.
            if user_email:
                visibility_filters.append(and_(DbA2AAgent.visibility == "private", DbA2AAgent.owner_email == user_email))

        filters.append(or_(*visibility_filters))
        return filters

    def _visible_agent_ids(
        self,
        db: Session,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        include_inactive: bool = False,
    ) -> List[str]:
        """Return IDs of agents visible to the caller.

        Used by list_tasks and list_push_configs_for_dispatch.
        Pushes visibility filtering into SQL to avoid loading all agents.
        See ``_visible_agent_filters`` for the visibility rules.

        Args:
            db: Database session.
            user_email: Email of the caller for owner matching.
            token_teams: Teams from the token.
            include_inactive: Keep disabled agents when true.

        Returns:
            List[str]: Visible agent IDs.
        """
        query = db.query(DbA2AAgent.id)
        for predicate in self._visible_agent_filters(db, user_email, token_teams, include_inactive):
            query = query.filter(predicate)
        return [row[0] for row in query.all()]

    async def _enforce_token_team_scope(
        self,
        db: Session,
        agent: DbA2AAgent,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> None:
        """Deny a mutation when the token's team scope does not cover the agent.

        Args:
            db: Database session.
            agent: The agent targeted by the mutation.
            user_email: Caller's email.
            token_teams: Teams from the token. None means no token narrowing.

        Raises:
            PermissionError: If the agent is outside the token's team scope.
        """
        if token_teams is None:
            return
        if not await self._check_agent_access(db, agent, user_email, token_teams):
            raise PermissionError("Agent is outside the token's team scope")

    async def _check_agent_access_by_id(
        self,
        db: Session,
        agent_id: str,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> bool:
        """Check if the caller can access the agent identified by ``agent_id``.

        Returns False when the agent does not exist (fail-closed: orphaned
        records from deleted agents are not universally accessible).
        """
        agent = db.query(DbA2AAgent).filter(DbA2AAgent.id == agent_id).first()
        if agent is None:
            return False
        return await self._check_agent_access(db, agent, user_email, token_teams)

    async def register_agent(
        self,
        db: Session,
        agent_data: A2AAgentCreate,
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
        import_batch_id: Optional[str] = None,
        federation_source: Optional[str] = None,
        team_id: Optional[str] = None,
        owner_email: Optional[str] = None,
        visibility: Optional[str] = "public",
        token_teams: Optional[List[str]] = None,
    ) -> A2AAgentRead:
        """Register a new A2A agent.

        Args:
            db (Session): Database session.
            agent_data (A2AAgentCreate): Data required to create an agent.
            created_by (Optional[str]): User who created the agent.
            created_from_ip (Optional[str]): IP address of the creator.
            created_via (Optional[str]): Method used for creation (e.g., API, import).
            created_user_agent (Optional[str]): User agent of the creation request.
            import_batch_id (Optional[str]): UUID of a bulk import batch.
            federation_source (Optional[str]): Source gateway for federated agents.
            team_id (Optional[str]): ID of the team to assign the agent to.
            owner_email (Optional[str]): Email of the agent owner.
            visibility (Optional[str]): Visibility level ('public', 'team', 'private').
            token_teams: Caller team scope.

        Returns:
            A2AAgentRead: The created agent object.

        Raises:
            A2AAgentNameConflictError: If another agent with the same name already exists.
            IntegrityError: If a database constraint or integrity violation occurs.
            ValueError: If invalid configuration or data is provided.
            A2AAgentError: For any other unexpected errors during registration.

        Examples:
            # TODO
        """
        fetched_card = await self._fetch_registration_card(agent_data.card_url, getattr(agent_data, "auth_type", None), getattr(agent_data, "auth_value", None), str(agent_data.endpoint_url))
        with create_span(
            "a2a.register",
            {
                "a2a.agent.name": agent_data.name,
                "a2a.agent.type": agent_data.agent_type,
                "created_by": created_by,
                "team_id": team_id,
                "visibility": visibility,
            },
        ) as span:
            try:
                agent_data.slug = slugify(agent_data.name)
                # Check for existing server with the same slug within the same team or public scope
                if visibility.lower() == "public":
                    # Check for existing public a2a agent with the same slug
                    existing_agent = get_for_update(db, DbA2AAgent, where=and_(DbA2AAgent.slug == agent_data.slug, DbA2AAgent.visibility == "public"))
                    if existing_agent:
                        raise A2AAgentNameConflictError(name=agent_data.slug, is_active=existing_agent.enabled, agent_id=existing_agent.id, visibility=existing_agent.visibility)
                elif visibility.lower() == "team" and team_id:
                    # Check for existing team a2a agent with the same slug
                    existing_agent = get_for_update(db, DbA2AAgent, where=and_(DbA2AAgent.slug == agent_data.slug, DbA2AAgent.visibility == "team", DbA2AAgent.team_id == team_id))
                    if existing_agent:
                        raise A2AAgentNameConflictError(name=agent_data.slug, is_active=existing_agent.enabled, agent_id=existing_agent.id, visibility=existing_agent.visibility)

                auth_type = getattr(agent_data, "auth_type", None)
                auth_value = getattr(agent_data, "auth_value", {})

                if hasattr(agent_data, "auth_headers") and agent_data.auth_headers:
                    header_dict = {h["key"]: h["value"] for h in agent_data.auth_headers if h.get("key")}
                    auth_value = encode_auth(header_dict)

                oauth_config = await protect_oauth_config_for_storage(getattr(agent_data, "oauth_config", None))

                # Handle query_param auth - encrypt and prepare for storage
                auth_query_params_encrypted: Optional[Dict[str, str]] = None
                if auth_type == "query_param":
                    # Service-layer enforcement: Check feature flag
                    if not settings.insecure_allow_queryparam_auth:
                        raise PublicValidationError("Query parameter authentication is disabled. Set INSECURE_ALLOW_QUERYPARAM_AUTH=true to enable.")

                    # Service-layer enforcement: Check host allowlist
                    if settings.insecure_queryparam_auth_allowed_hosts:
                        parsed = urlparse(str(agent_data.endpoint_url))
                        hostname = (parsed.hostname or "").lower()
                        allowed_hosts = [h.lower() for h in settings.insecure_queryparam_auth_allowed_hosts]
                        if hostname not in allowed_hosts:
                            allowed = ", ".join(settings.insecure_queryparam_auth_allowed_hosts)
                            raise PublicValidationError(f"Host '{hostname}' is not in the allowed hosts for query param auth. Allowed: {allowed}")

                    # Extract and encrypt query param auth
                    param_key = getattr(agent_data, "auth_query_param_key", None)
                    param_value = getattr(agent_data, "auth_query_param_value", None)
                    if param_key and param_value:
                        # Handle SecretStr
                        if hasattr(param_value, "get_secret_value"):
                            raw_value = param_value.get_secret_value()
                        else:
                            raw_value = str(param_value)
                        # Encrypt for storage
                        encrypted_value = encode_auth({param_key: raw_value})
                        auth_query_params_encrypted = {param_key: encrypted_value}
                        # Query param auth doesn't use auth_value
                        auth_value = None

                # Generate UAID if requested
                uaid_metadata: Dict[str, Optional[str]] = {}

                if getattr(agent_data, "generate_uaid", False):
                    # First-Party
                    from mcpgateway.utils.uaid import generate_uaid  # pylint: disable=import-outside-toplevel

                    # ═══════════════════════════════════════════════════════════════════════════
                    # SECURITY: Validate endpoint domain and native_id BEFORE generating UAID
                    # ═══════════════════════════════════════════════════════════════════════════
                    # All validation runs OUTSIDE the try block so ValueError propagates
                    # (security rejections must not be silently swallowed).
                    _validate_uaid_endpoint_domain(agent_data.endpoint_url, operation_context="registration")

                    # Determine native_id for UAID:
                    # 1. Use uaid_native_id_override if provided (for cross-gateway routing scenarios)
                    # 2. Otherwise use endpoint_url (standard case)
                    native_id_source = getattr(agent_data, "uaid_native_id_override", None) or agent_data.endpoint_url

                    # Parse native_id consistently regardless of scheme presence
                    # Reject paths, query strings, and fragments in native_id to prevent SSRF
                    url_to_parse = native_id_source if native_id_source.startswith(("http://", "https://")) else f"https://{native_id_source}"
                    parsed = urlparse(url_to_parse)
                    native_id = parsed.netloc
                    if parsed.path and parsed.path != "/":
                        raise PublicValidationError(f"UAID native_id cannot contain path components: {native_id_source}")
                    if parsed.query:
                        raise PublicValidationError(f"UAID native_id cannot contain query strings: {native_id_source}")
                    if parsed.fragment:
                        raise PublicValidationError(f"UAID native_id cannot contain fragments: {native_id_source}")

                    # Validate the native_id against allowlist (if it's different from endpoint_url)
                    if native_id_source != agent_data.endpoint_url:
                        _validate_uaid_endpoint_domain(native_id_source, operation_context="UAID nativeId override")

                    try:
                        uaid = generate_uaid(
                            registry=getattr(agent_data, "uaid_registry", None) or "context-forge",
                            name=agent_data.name,
                            version=getattr(agent_data, "version", None) or "1.0.0",
                            protocol=getattr(agent_data, "uaid_protocol", None) or "a2a",
                            native_id=native_id,
                            skills=getattr(agent_data, "uaid_skills", None) or [],
                        )

                        # Store UAID in separate field, keep UUID for id (optimal indexing and URL routing)
                        # Note: uaid_native_id stores the original endpoint_url (with protocol) for display
                        uaid_metadata = {
                            "uaid": uaid,
                            "uaid_registry": getattr(agent_data, "uaid_registry", None) or "context-forge",
                            "uaid_proto": getattr(agent_data, "uaid_protocol", None) or "a2a",
                            "uaid_native_id": native_id_source,  # Store the routing address (may differ from endpoint_url)
                        }
                        logger.info("Generated UAID for agent %s: %r", agent_data.name, uaid)
                    except Exception as uaid_error:
                        logger.warning("Failed to generate UAID for agent %s: %s. Falling back to UUID only.", agent_data.name, uaid_error)
                        uaid_metadata = {}

                # Create new agent (id will be auto-generated as UUID)
                new_agent = DbA2AAgent(
                    name=agent_data.name,
                    **uaid_metadata,  # Add UAID fields if generated
                    description=agent_data.description,
                    endpoint_url=agent_data.endpoint_url,
                    agent_type=agent_data.agent_type,
                    protocol_binding=agent_data.protocol_binding,
                    protocol_version=agent_data.protocol_version,
                    capabilities=agent_data.capabilities,
                    skills=dump_agent_skills(agent_data.skills) if agent_data.skills is not None else None,
                    config=agent_data.config,
                    auth_type=auth_type,
                    auth_value=auth_value,  # This should be encrypted in practice
                    unverified=auth_type in _CARD_CREDENTIAL_AUTH_TYPES and bool(auth_value),
                    auth_query_params=auth_query_params_encrypted,  # Encrypted query param auth
                    oauth_config=oauth_config,
                    tags=agent_data.tags,
                    passthrough_headers=getattr(agent_data, "passthrough_headers", None),
                    # Team scoping fields - always use server-derived values to prevent
                    # clients from overriding ownership via request body fields.
                    team_id=team_id,
                    owner_email=owner_email or created_by,
                    # Endpoint visibility parameter takes precedence over schema default
                    visibility=visibility if visibility is not None else getattr(agent_data, "visibility", "public"),
                    created_by=created_by,
                    created_from_ip=created_from_ip,
                    created_via=created_via,
                    created_user_agent=created_user_agent,
                    import_batch_id=import_batch_id,
                    federation_source=federation_source,
                )

                db.add(new_agent)
                # Commit agent FIRST to ensure it persists even if tool creation fails
                # This is critical because ToolService.register_tool calls db.rollback()
                # on error, which would undo a pending (flushed but uncommitted) agent
                db.commit()
                db.refresh(new_agent)

                if fetched_card is not None:
                    self._store_agent_card(db, new_agent, fetched_card)

                # Invalidate caches since agent count changed
                # Wrapped in try/except to ensure cache failures don't fail the request
                # when the agent is already successfully committed
                try:
                    a2a_stats_cache.invalidate()
                    cache = _get_registry_cache()
                    await cache.invalidate_agents()
                    # Also invalidate tags cache since agent tags may have changed
                    # First-Party
                    from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

                    await admin_stats_cache.invalidate_tags()
                    # First-Party
                    from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

                    metrics_cache.invalidate("a2a")
                except Exception as cache_error:
                    logger.warning("Cache invalidation failed after agent commit: %s", cache_error)

                _schedule_a2a_invalidation(new_agent.name)

                # The agent is useless without its tool: a virtual server and an MCP client
                # invoke the tool. A tool failure therefore fails the registration.
                agent_id, agent_name = str(new_agent.id), new_agent.name
                try:
                    # First-Party
                    from mcpgateway.services.tool_service import tool_service

                    tool_db = await tool_service.create_tool_from_a2a_agent(
                        db=db,
                        agent=new_agent,
                        token_teams=token_teams,
                        user_email=owner_email,
                        created_by=created_by,
                        created_from_ip=created_from_ip,
                        created_via=created_via,
                        created_user_agent=created_user_agent,
                    )
                except Exception as tool_error:
                    removed = await self._abort_registration_without_tool(
                        db, new_agent, agent_id, agent_name, tool_error, created_by=created_by, created_from_ip=created_from_ip, created_user_agent=created_user_agent
                    )
                    if not removed:
                        raise A2ARegistrationCleanupError(
                            f"Agent '{agent_name}' (ID: {agent_id}) was registered without a tool and the gateway could not remove it. Update the agent to create the tool, or delete the agent."
                        ) from tool_error
                    # The tool error can describe a tool of another team, so the response omits it. The log and the audit entry keep it.
                    # First-Party
                    from mcpgateway.services.tool_service import ToolNameConflictError  # pylint: disable=import-outside-toplevel

                    if isinstance(tool_error, ToolNameConflictError):
                        raise A2ARegistrationToolConflictError(f"Agent '{agent_name}' was not registered because its tool name conflicts with an existing tool. Change the agent name.") from tool_error
                    raise A2ARegistrationToolError(f"Agent '{agent_name}' was not registered because the gateway could not create its tool. Try again or contact an administrator.") from tool_error

                db.refresh(new_agent)
                logger.info("Registered new A2A agent: %s (ID: %s) with tool ID: %s", new_agent.name, new_agent.id, tool_db.id)

                # Log A2A agent registration for lifecycle tracking
                structured_logger.info(
                    f"A2A agent '{new_agent.name}' registered successfully",  # noqa: G004
                    user_id=created_by,
                    user_email=owner_email,
                    team_id=team_id,
                    resource_type="a2a_agent",
                    resource_id=str(new_agent.id),
                    resource_action="create",
                    custom_fields={
                        "agent_name": new_agent.name,
                        "agent_type": new_agent.agent_type,
                        "protocol_version": new_agent.protocol_version,
                        "visibility": visibility,
                        "endpoint_url": new_agent.endpoint_url,
                    },
                )

                if span:
                    set_span_attribute(span, "success", True)
                    set_span_attribute(span, "a2a.agent.id", str(new_agent.id))
                return self.convert_agent_to_read(new_agent, db=db)

            except A2AAgentNameConflictError as ie:
                set_span_error(span, ie)
                db.rollback()
                raise ie
            except IntegrityError as ie:
                set_span_error(span, ie)
                db.rollback()
                logger.error("IntegrityErrors in group: %s", ie)
                raise ie
            except ValueError as ve:
                set_span_error(span, ve)
                raise ve
            except A2ARegistrationToolError as registration_error:
                set_span_error(span, registration_error)
                raise
            except Exception as e:
                set_span_error(span, e)
                db.rollback()
                raise A2AAgentError(f"Failed to register A2A agent: {unexpected_error_detail(e)}")

    async def _abort_registration_without_tool(
        self,
        db: Session,
        agent: DbA2AAgent,
        agent_id: str,
        agent_name: str,
        tool_error: Exception,
        created_by: Optional[str],
        created_from_ip: Optional[str],
        created_user_agent: Optional[str],
    ) -> bool:
        """Remove a committed agent whose tool creation failed and record the failure.

        The agent and any tool that tool creation committed before it failed are removed together.

        Args:
            db: Database session.
            agent: Agent committed by ``register_agent``.
            agent_id: ID of the agent.
            agent_name: Name of the agent.
            tool_error: Error raised by tool creation.
            created_by: Username that requested the registration.
            created_from_ip: IP address of the requester.
            created_user_agent: User agent of the requester.

        Returns:
            ``True`` when the agent was removed, ``False`` when the removal failed and the agent stays registered.
        """
        team_id, owner_email = agent.team_id, agent.owner_email
        logger.warning("Failed to create tool for A2A agent %s: %s", agent_name, tool_error)
        db.rollback()
        removed = True
        try:
            persisted_agent = db.get(DbA2AAgent, agent_id)
            if persisted_agent is not None:
                # First-Party
                from mcpgateway.services.tool_service import tool_service  # pylint: disable=import-outside-toplevel

                await tool_service.delete_tool_from_a2a_agent(db=db, agent=persisted_agent)
                db.delete(persisted_agent)
                db.commit()
        except Exception as cleanup_error:
            db.rollback()
            removed = False
            logger.error("Failed to remove A2A agent %s after tool creation failed; the agent has no tool: %s", agent_id, cleanup_error)
        await self._invalidate_after_agent_removal(agent_id, agent_name)
        get_audit_trail_service().log_action(
            user_id=created_by or "system",
            action="create_a2a_agent",
            resource_type="a2a_agent",
            resource_id=agent_id,
            resource_name=agent_name,
            user_email=owner_email,
            team_id=team_id,
            client_ip=created_from_ip,
            user_agent=created_user_agent,
            success=False,
            error_message=f"Tool creation failed: {tool_error}" + ("" if removed else ". The agent could not be removed and stays registered without a tool."),
        )
        return removed

    @staticmethod
    async def _invalidate_after_agent_removal(agent_id: str, agent_name: str) -> None:
        """Clear the caches and state that depend on an agent after the gateway removes it.

        A failure is logged and never raised, because the removal is already committed.

        Args:
            agent_id: ID of the removed agent.
            agent_name: Name of the removed agent.
        """
        try:
            a2a_stats_cache.invalidate()
            await _get_registry_cache().invalidate_agents()
            await get_service_token_cache().invalidate(agent_id, A2A_OAUTH_TOKEN_PURPOSE)
            forget_a2a_oauth_failures(agent_id)
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel
            from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

            await admin_stats_cache.invalidate_tags()
            metrics_cache.invalidate("a2a")
        except Exception as cache_error:
            logger.warning("Cache invalidation failed after removing A2A agent %s: %s", agent_id, cache_error)
        _schedule_a2a_invalidation(agent_name)

    @staticmethod
    async def _fetch_registration_card(
        card_url: Optional[str], auth_type: Optional[str] = None, auth_value: Optional[str] = None, endpoint_url: Optional[str] = None
    ) -> Optional[A2AFetchCardResponse]:
        """Fetch the Agent Card named by ``card_url`` before any write happens.

        The registration credentials of types ``basic``, ``bearer`` and ``authheaders`` go to the
        card URL only when it shares an origin with ``endpoint_url``. A mistyped or hostile
        ``card_url`` on another origin never receives them.

        Args:
            card_url: Agent endpoint or card URL from the registration request, or ``None``.
            auth_type: Authentication type of the registration request.
            auth_value: Encoded authentication value of the registration request.
            endpoint_url: Agent endpoint URL of the registration request.

        Returns:
            The fetched card, or ``None`` when registration names no card.

        Raises:
            A2AAgentError: If a card URL is given and no valid card is found there.
        """
        if not card_url:
            return None
        card_base_url = A2AFetchCardRequest(base_url=card_url).base_url
        headers: Optional[Dict[str, str]] = None
        if auth_type in ("basic", "bearer", "authheaders") and auth_value and same_origin(card_base_url, endpoint_url):
            headers = {str(key): str(value) for key, value in decode_auth(auth_value).items()}
        request = A2AFetchCardRequest(base_url=card_base_url, headers=headers)
        fetched = await fetch_agent_card(str(request.base_url), None, request.headers)
        if fetched.found:
            if fetched.extended_outcome == "auth_rejected":
                raise A2AAgentError("The agent rejected the credentials when the extended Agent Card was requested. Supply valid credentials.")
            return fetched
        if fetched.outcome == "auth_required":
            raise A2AAgentError("The Agent Card requires credentials. Supply valid credentials for the card URL.")
        if fetched.outcome == "unreachable":
            raise A2AAgentError("The Agent Card URL could not be reached")
        raise A2AAgentError("No A2A Agent Card was found at the given card URL")

    @staticmethod
    def _store_agent_card(db: Session, agent: DbA2AAgent, fetched: A2AFetchCardResponse) -> None:
        """Store the card as fetched as the next version for ``agent``.

        A storage failure is logged and does not undo the committed agent.

        Args:
            db: Database session.
            agent: The registered agent row.
            fetched: The fetched card. ``raw_card`` is ``None`` for a card already in the 1.0 shape, so ``card`` is the document as fetched.
        """
        try:
            latest = db.execute(select(func.max(A2AAgentCard.version)).where(A2AAgentCard.a2a_agent_id == agent.id)).scalar() or 0
            db.add(
                A2AAgentCard(
                    a2a_agent_id=agent.id,
                    version=latest + 1,
                    kind="public",
                    card=fetched.raw_card if fetched.raw_card is not None else fetched.card,
                    detected_version=fetched.detected_version,
                    source_url=fetched.source_url,
                    etag=fetched.etag,
                    max_age=fetched.max_age,
                )
            )
            if fetched.extended_outcome == "found" and fetched.extended_card is not None:
                db.add(
                    A2AAgentCard(
                        a2a_agent_id=agent.id,
                        version=latest + 2,
                        kind="extended",
                        card=fetched.extended_raw_card if fetched.extended_raw_card is not None else fetched.extended_card,
                        detected_version=fetched.detected_version,
                        source_url=fetched.source_url,
                        etag=fetched.extended_etag,
                        max_age=fetched.extended_max_age,
                    )
                )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("Failed to store Agent Card for A2A agent %s", agent.id, exc_info=True)

    def _reserve_card_refresh(self, agent_id: str) -> None:
        """Reserve a card re-fetch slot for ``agent_id`` or raise when the interval has not passed.

        Each re-fetch makes an outbound request, so one agent allows one attempt per
        ``a2a_card_refresh_min_interval`` seconds, failed attempts included. The limit holds per worker.

        Args:
            agent_id: Agent ID.

        Raises:
            A2ACardRefreshThrottledError: If the last attempt is younger than the minimum interval.
        """
        interval = settings.a2a_card_refresh_min_interval
        now = time.monotonic()
        attempts = self._card_refresh_attempts
        last = attempts.get(agent_id)
        if interval and last is not None and now - last < interval:
            raise A2ACardRefreshThrottledError(int(interval - (now - last)) + 1)
        attempts[agent_id] = now
        if len(attempts) > 10000:
            for key in [key for key, value in attempts.items() if now - value >= interval]:
                del attempts[key]

    @staticmethod
    def _card_credentials(agent: DbA2AAgent, url: str) -> Optional[Dict[str, str]]:
        """Return the stored agent credential as headers when ``url`` shares the origin of the endpoint.

        Args:
            agent: Registered agent row.
            url: Card URL about to be fetched.

        Returns:
            Credential headers, or ``None`` when the agent has none or ``url`` is another origin.
        """
        if agent.auth_type not in ("basic", "bearer", "authheaders") or not agent.auth_value:
            return None
        try:
            card_url = TypeAdapter(AnyHttpUrl).validate_python(url)
        except ValidationError:
            return None
        if not same_origin(card_url, agent.endpoint_url):
            return None
        return {str(key): str(value) for key, value in decode_auth(agent.auth_value).items()}

    async def _fetch_refresh_card(self, agent: DbA2AAgent, latest: Optional[A2AAgentCard], payload: A2ACardRefreshRequest) -> A2AFetchCardResponse:
        """Fetch the card from the first available URL: caller ``base_url``, stored ``source_url``, then the endpoint.

        Args:
            agent: Registered agent row.
            latest: Current stored card, or ``None``.
            payload: Caller request.

        Returns:
            The fetch result. The credential of the agent goes only to a URL on the endpoint origin.
        """
        if payload.base_url is not None:
            request = A2AFetchCardRequest(base_url=payload.base_url, headers=payload.headers)
            return await fetch_agent_card(str(request.base_url), None, request.headers)
        if latest is not None:
            fetched = await fetch_agent_card(latest.source_url, None, self._card_credentials(agent, latest.source_url), latest.etag)
            if fetched.outcome != "no_card":
                return fetched
        origin = _origin_of(agent.endpoint_url)
        if origin is None:
            return A2AFetchCardResponse(found=False, outcome="no_card")
        return await fetch_agent_card(origin, None, self._card_credentials(agent, origin))

    @staticmethod
    def _latest_card(db: Session, agent_id: str, kind: str = "public", status: str = "applied") -> Optional[A2AAgentCard]:
        """Return the highest stored card version of one kind and status for an agent.

        Args:
            db: Database session.
            agent_id: Agent ID.
            kind: ``public`` or ``extended``.
            status: ``applied`` for the current card, ``pending`` for the card waiting for a decision, or ``rejected``.

        Returns:
            The matching card row, or ``None``.
        """
        query = select(A2AAgentCard).where(A2AAgentCard.a2a_agent_id == agent_id, A2AAgentCard.kind == kind, A2AAgentCard.status == status)
        return db.execute(query.order_by(A2AAgentCard.version.desc()).limit(1)).scalar_one_or_none()

    async def refresh_card(
        self,
        db: Session,
        agent_id: str,
        payload: A2ACardRefreshRequest,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> A2ACardRefreshResponse:
        """Re-fetch the Agent Card of a registered agent and hold a changed card as a pending version.

        The caller must pass the ownership check first. The current card and the agent fields stay as they are
        until a caller applies the pending version. A failed fetch leaves the stored cards unchanged.

        Args:
            db: Database session.
            agent_id: Agent ID.
            payload: Optional ``base_url`` and request-only ``headers``.
            user_email: Requester email for visibility checks.
            token_teams: Token team scope for visibility checks.

        Returns:
            Whether the card is unchanged, pending, or created, with the dotted paths that changed.
        """
        await self.get_agent(db, agent_id, user_email=user_email, token_teams=token_teams)
        return await self._refresh_card(db, agent_id, payload)

    async def _refresh_card(self, db: Session, agent_id: str, payload: A2ACardRefreshRequest) -> A2ACardRefreshResponse:
        """Fetch the card and record the result. The caller has checked access.

        The database connection returns to the pool before the outbound fetch.

        Args:
            db: Database session.
            agent_id: Agent ID.
            payload: Optional ``base_url`` and request-only ``headers``.

        Returns:
            The refresh outcome.

        Raises:
            A2AAgentError: If no card could be fetched, or the stored card changed during the fetch.
        """
        row = db.execute(select(DbA2AAgent).where(DbA2AAgent.id == agent_id)).scalar_one()
        agent = SimpleNamespace(endpoint_url=row.endpoint_url, auth_type=row.auth_type, auth_value=row.auth_value)
        stored = self._latest_card(db, agent_id)
        latest = SimpleNamespace(version=stored.version, source_url=stored.source_url, etag=stored.etag, card=stored.card) if stored is not None else None
        db.commit()
        db.close()

        self._reserve_card_refresh(agent_id)
        fetched = await self._fetch_refresh_card(agent, latest, payload)
        if fetched.outcome == "auth_required":
            raise A2AAgentError("The Agent Card requires credentials")
        if fetched.outcome == "unreachable":
            raise A2AAgentError("The Agent Card URL could not be reached")
        if not fetched.found and fetched.outcome != "not_modified":
            raise A2AAgentError("No A2A Agent Card was found")
        if fetched.outcome == "not_modified" and latest is not None:
            result = await fetch_stored_extended_card(latest.card, latest.source_url, self._card_credentials(agent, latest.source_url))
            if result is not None:
                apply_extended_result(fetched, result)
        checked_url = fetched.source_url or (latest.source_url if latest is not None else "")
        # A public card endpoint ignores credentials, so sending them proves nothing. Only an extended card request
        # that the agent accepted shows that the stored credential is valid.
        credential_checked = payload.base_url is None and bool(checked_url) and self._card_credentials(agent, checked_url) is not None and fetched.extended_outcome == "found"
        result = self._record_card_check(db, agent_id, fetched, latest.version if latest is not None else None, credential_checked)
        try:
            cache = _get_registry_cache()
            await cache.invalidate_agents()
        except Exception as cache_error:  # pylint: disable=broad-except
            logger.warning("Cache invalidation failed after Agent Card refresh for A2A agent %s: %s", agent_id, cache_error)
        return result

    async def sync_cards(self) -> int:
        """Re-fetch the card of every enabled agent that has a stored card, for the scheduled re-sync.

        Each agent uses its own session and the per-agent minimum interval of the on-demand route.
        A failure on one agent does not stop the others. Changed cards become pending versions and are never applied.

        Returns:
            The number of agents whose check ran without error.
        """
        with fresh_db_session() as db:
            agent_ids = list(db.execute(select(DbA2AAgent.id).where(DbA2AAgent.enabled.is_(True), DbA2AAgent.id.in_(select(A2AAgentCard.a2a_agent_id).where(A2AAgentCard.kind == "public")))).scalars())
        checked = 0
        for agent_id in agent_ids:
            try:
                with fresh_db_session() as db:
                    await self._refresh_card(db, agent_id, A2ACardRefreshRequest())
                checked += 1
            except A2ACardRefreshThrottledError:
                continue
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Scheduled Agent Card re-sync failed for A2A agent %s: %s", SecurityValidator.sanitize_log_message(agent_id), SecurityValidator.sanitize_log_message(str(exc)))
        return checked

    def _store_refreshed_extended_card(self, db: Session, agent_id: str, fetched: A2AFetchCardResponse, now: Any) -> None:
        """Store a changed extended card as the next version, without committing.

        Args:
            db: Database session.
            agent_id: Agent ID.
            fetched: Fetch result. Only a ``found`` extended outcome stores a row.
            now: Time of the check.
        """
        if fetched.extended_outcome != "found" or fetched.extended_card is None:
            return
        document = fetched.extended_raw_card if fetched.extended_raw_card is not None else fetched.extended_card
        current = self._latest_card(db, agent_id, "extended")
        if current is not None and same_json(current.card, document):
            current.checked_at = now
            return
        top = db.execute(select(func.max(A2AAgentCard.version)).where(A2AAgentCard.a2a_agent_id == agent_id)).scalar() or 0
        db.add(
            A2AAgentCard(
                a2a_agent_id=agent_id,
                version=top + 1,
                kind="extended",
                card=document,
                detected_version=fetched.detected_version,
                source_url=fetched.source_url,
                etag=fetched.extended_etag,
                max_age=fetched.extended_max_age,
                fetched_at=now,
                checked_at=now,
            )
        )
        db.flush()
        self._prune_card_history(db, agent_id)

    @staticmethod
    def _prune_card_history(db: Session, agent_id: str) -> None:
        """Delete the oldest superseded and rejected public cards and the oldest extended cards beyond the retention limit.

        Each group keeps its newest ``a2a_card_retained_versions`` rows. Applied and pending public rows are never
        deleted, and the newest row of each group stays, so version numbers are never reused and a rejected
        card is still recognised when the remote serves it again.

        Args:
            db: Database session. The caller commits.
            agent_id: Agent ID.
        """
        keep = settings.a2a_card_retained_versions
        for kind, status in (("public", "superseded"), ("public", "rejected"), ("extended", "applied")):
            stale = (
                db.execute(
                    select(A2AAgentCard.id).where(A2AAgentCard.a2a_agent_id == agent_id, A2AAgentCard.kind == kind, A2AAgentCard.status == status).order_by(A2AAgentCard.version.desc()).offset(keep)
                )
                .scalars()
                .all()
            )
            if stale:
                db.execute(delete(A2AAgentCard).where(A2AAgentCard.id.in_(stale)))

    def _add_public_card(self, db: Session, agent_id: str, fetched: A2AFetchCardResponse, document: Dict[str, Any], status: str, now: Any) -> A2AAgentCard:
        """Add a public card row as the next version and flush it.

        Args:
            db: Database session.
            agent_id: Agent ID.
            fetched: Fetch result that carries the metadata.
            document: Card document as fetched.
            status: ``applied`` or ``pending``.
            now: Time of the check.

        Returns:
            The new row.
        """
        top = db.execute(select(func.max(A2AAgentCard.version)).where(A2AAgentCard.a2a_agent_id == agent_id)).scalar() or 0
        row = A2AAgentCard(
            a2a_agent_id=agent_id,
            version=top + 1,
            kind="public",
            status=status,
            card=document,
            detected_version=fetched.detected_version,
            source_url=fetched.source_url,
            etag=fetched.etag,
            max_age=fetched.max_age,
            fetched_at=now,
            checked_at=now,
        )
        db.add(row)
        db.flush()
        return row

    def _record_card_check(self, db: Session, agent_id: str, fetched: A2AFetchCardResponse, base_version: Optional[int] = None, credential_checked: bool = False) -> A2ACardRefreshResponse:
        """Record the check of the remote card against the current, pending and rejected cards.

        The first card is applied. A card that differs from the current one becomes the pending version and
        replaces an older pending version. A card equal to the current one drops the pending version and clears the
        drift flag. A card equal to a rejected one drops any other pending version, marks the agent drifted and creates no new pending version.

        Args:
            db: Database session.
            agent_id: Agent ID.
            fetched: Fetch result with outcome ``found`` or ``not_modified``.
            base_version: Version of the current card when the fetch started, or ``None`` when none existed.
            credential_checked: Whether the agent accepted the stored credential on the extended card request.

        Returns:
            The refresh outcome.

        Raises:
            A2AAgentError: If the write fails, or another refresh stored a card since the fetch started.
        """
        now = utc_now()
        try:
            agent = get_for_update(db, DbA2AAgent, agent_id)
            latest = self._latest_card(db, agent_id)
            if (latest.version if latest is not None else None) != base_version:
                db.rollback()
                raise A2AAgentError("The stored Agent Card changed during the refresh. Try again.")
            if credential_checked and agent is not None:
                agent.unverified = False
            document = (fetched.raw_card if fetched.raw_card is not None else fetched.card) or {}
            pending = self._latest_card(db, agent_id, status="pending")
            if latest is not None and (fetched.outcome == "not_modified" or same_json(latest.card, document)):
                if pending is not None:
                    pending.status = "superseded"
                    db.flush()
                    self._prune_card_history(db, agent_id)
                if agent is not None:
                    agent.drifted = False
                self._store_refreshed_extended_card(db, agent_id, fetched, now)
                latest.checked_at = now
                if fetched.outcome == "not_modified":
                    if fetched.etag:
                        latest.etag = fetched.etag
                    if fetched.max_age is not None:
                        latest.max_age = fetched.max_age
                else:
                    latest.source_url = fetched.source_url
                    latest.etag = fetched.etag
                    latest.max_age = fetched.max_age
                db.commit()
                return A2ACardRefreshResponse(status="unchanged", version=latest.version, source_url=latest.source_url, checked_at=now)
            if latest is None:
                created = self._add_public_card(db, agent_id, fetched, document, "applied", now)
                self._store_refreshed_extended_card(db, agent_id, fetched, now)
                db.commit()
                return A2ACardRefreshResponse(status="created", version=created.version, changed_keys=changed_card_paths({}, document), source_url=fetched.source_url, checked_at=now)
            changed = changed_card_paths(latest.card, document)
            drifted = bool(agent.drifted) if agent is not None else False
            if pending is not None and same_json(pending.card, document):
                pending.checked_at = now
                db.commit()
                return A2ACardRefreshResponse(
                    status="pending", version=latest.version, pending_version=pending.version, changed_keys=changed, drifted=drifted, source_url=pending.source_url, checked_at=now
                )
            rejected = self._latest_card(db, agent_id, status="rejected")
            if rejected is not None and rejected.version > latest.version and same_json(rejected.card, document):
                rejected.checked_at = now
                if pending is not None:
                    pending.status = "superseded"
                if agent is not None:
                    agent.drifted = True
                db.commit()
                return A2ACardRefreshResponse(status="unchanged", version=latest.version, drifted=True, source_url=latest.source_url, checked_at=now)
            if pending is not None:
                pending.status = "superseded"
            created = self._add_public_card(db, agent_id, fetched, document, "pending", now)
            self._store_refreshed_extended_card(db, agent_id, fetched, now)
            self._prune_card_history(db, agent_id)
            db.commit()
            return A2ACardRefreshResponse(
                status="pending", version=latest.version, pending_version=created.version, changed_keys=changed, drifted=drifted, source_url=fetched.source_url, checked_at=now
            )
        except A2AAgentError:
            raise
        except IntegrityError as exc:
            db.rollback()
            raise A2AAgentError("The stored Agent Card changed during the refresh. Try again.") from exc
        except Exception as exc:
            db.rollback()
            logger.warning("Failed to store refreshed Agent Card for A2A agent %s", agent_id, exc_info=True)
            raise A2AAgentError("Failed to store the Agent Card") from exc

    async def get_pending_card(self, db: Session, agent_id: str, user_email: Optional[str] = None, token_teams: Optional[List[str]] = None) -> Optional[A2APendingCardRead]:
        """Return the pending card beside the current card.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Requester email for visibility checks.
            token_teams: Token team scope for visibility checks.

        Returns:
            The pending and current cards with the paths that differ, or ``None`` when no card is pending.
        """
        await self.get_agent(db, agent_id, user_email=user_email, token_teams=token_teams)
        pending = self._latest_card(db, agent_id, status="pending")
        if pending is None:
            return None
        current = self._latest_card(db, agent_id)
        return A2APendingCardRead(
            current=A2AStoredCardRead.model_validate(current) if current is not None else None,
            pending=A2AStoredCardRead.model_validate(pending),
            changed_keys=changed_card_paths(current.card if current is not None else {}, pending.card),
        )

    async def list_card_versions(self, db: Session, agent_id: str, user_email: Optional[str] = None, token_teams: Optional[List[str]] = None) -> List[A2ACardVersionRead]:
        """List the applied versions of the public card, newest first.

        Pending and rejected versions are not listed. Their readers need ``a2a.update``.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Requester email for visibility checks.
            token_teams: Token team scope for visibility checks.

        Returns:
            One summary per applied version.
        """
        await self.get_agent(db, agent_id, user_email=user_email, token_teams=token_teams)
        query = select(A2AAgentCard).where(A2AAgentCard.a2a_agent_id == agent_id, A2AAgentCard.kind == "public", A2AAgentCard.status == "applied")
        return [A2ACardVersionRead.model_validate(row) for row in db.execute(query.order_by(A2AAgentCard.version.desc())).scalars()]

    def _card_agent_fields(self, card: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """Map a stored card onto the agent fields the gateway calls the agent with.

        Args:
            card: Stored card document.

        Returns:
            ``(fields, warnings)``. ``fields`` holds ``endpoint_url``, ``protocol_version``, ``capabilities`` and, when valid, ``skills``.

        Raises:
            A2AAgentError: If the card has no callable interface.
        """
        normalized = normalize_card(card)[0]
        try:
            suggested, suggestion_warnings = suggest_agent_fields(normalized)
        except (IndexError, KeyError, TypeError) as exc:
            raise A2AAgentError("The pending Agent Card declares no callable interface") from exc
        fields: Dict[str, Any] = {key: suggested[key] for key in ("endpoint_url", "protocol_version", "capabilities") if key in suggested}
        warnings = list(suggestion_warnings)
        try:
            fields["skills"] = dump_agent_skills([A2AAgentSkill.model_validate(skill) for skill in normalized.get("skills") or []])
        except ValidationError:
            warnings.append("The card skills do not match the skill format. The agent skills are unchanged.")
        return fields, warnings

    def _pending_for_decision(self, db: Session, agent_id: str, version: int) -> Tuple[DbA2AAgent, A2AAgentCard]:
        """Lock the agent row and return it with the pending card the caller reviewed.

        Args:
            db: Database session.
            agent_id: Agent ID.
            version: Pending version the caller reviewed.

        Returns:
            ``(agent, pending)``.

        Raises:
            A2ACardNotFoundError: If no card is pending.
            A2ACardConflictError: If the pending card has another version.
        """
        agent = get_for_update(db, DbA2AAgent, agent_id)
        pending = self._latest_card(db, agent_id, status="pending")
        if agent is None or pending is None:
            db.rollback()
            raise A2ACardNotFoundError("No Agent Card is pending for this agent")
        if pending.version != version:
            db.rollback()
            raise A2ACardConflictError(f"The pending Agent Card is version {pending.version}, not {version}")
        return agent, pending

    async def apply_pending_card(self, db: Session, agent_id: str, version: int, user_email: Optional[str] = None, token_teams: Optional[List[str]] = None) -> A2ACardDecisionResponse:
        """Apply the pending card: make it current and update the agent fields the gateway calls the agent with.

        An endpoint on another origin is refused when the agent holds credentials, so a changed card cannot send them elsewhere.
        The agent name, auth type and credentials are never changed. A UAID agent keeps the endpoint allowlist check. The linked tool follows the agent.

        Args:
            db: Database session.
            agent_id: Agent ID.
            version: Pending version the caller reviewed.
            user_email: Requester email for visibility checks.
            token_teams: Token team scope for visibility checks.

        Returns:
            The decision with the changed agent fields.

        Raises:
            A2ACardNotFoundError: If no card is pending.
            A2ACardConflictError: If the pending card has another version.
            A2ACardWriteError: If the database write fails.
            A2AAgentError: If the card endpoint is not allowed.
        """
        await self.get_agent(db, agent_id, user_email=user_email, token_teams=token_teams)
        agent, pending = self._pending_for_decision(db, agent_id, version)
        try:
            fields, warnings = self._card_agent_fields(pending.card)
            endpoint = fields.get("endpoint_url")
            if endpoint is not None and endpoint != agent.endpoint_url:
                try:
                    SecurityValidator.validate_url(endpoint, "Agent endpoint URL")
                    new_origin = TypeAdapter(AnyHttpUrl).validate_python(endpoint)
                except (ValueError, ValidationError) as exc:
                    raise A2AAgentError("The pending Agent Card declares an endpoint URL that is not allowed") from exc
                if agent.auth_type and not same_origin(new_origin, agent.endpoint_url):
                    raise A2AAgentError("The pending Agent Card moves the endpoint to another origin. Update the agent endpoint directly")
                if agent.uaid:
                    try:
                        _validate_uaid_endpoint_domain(endpoint, operation_context="Agent Card apply")
                    except ValueError as exc:
                        raise A2AAgentError(f"The pending Agent Card endpoint is not allowed for this UAID agent: {exc}") from exc
            applied = [name for name, value in fields.items() if (getattr(agent, name) or ([] if name == "skills" else None)) != value]
            for name in applied:
                setattr(agent, name, fields[name])
            pending.status = "applied"
            agent.drifted = False
            if applied:
                agent.version += 1
                agent.modified_by = user_email
                agent.modified_via = "a2a_card_apply"
            db.commit()
        except A2AAgentError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            logger.warning("Failed to apply the pending Agent Card of A2A agent %s", agent_id, exc_info=True)
            raise A2ACardWriteError("Failed to apply the Agent Card") from exc
        if applied:
            await self._sync_tool_after_card_apply(db, agent, user_email, token_teams)
            cache = _get_registry_cache()
            await cache.invalidate_agents()
            _schedule_a2a_invalidation(agent.name)
        return A2ACardDecisionResponse(status="applied", version=pending.version, drifted=False, applied_fields=sorted(applied), warnings=warnings)

    @staticmethod
    async def _sync_tool_after_card_apply(db: Session, agent: DbA2AAgent, user_email: Optional[str], token_teams: Optional[List[str]] = None) -> None:
        """Update the linked tool after a card apply, or create it when the agent has none. A failure is logged.

        Args:
            db: Database session.
            agent: The updated agent.
            user_email: User who applied the card.
            token_teams: Caller team scope.
        """
        try:
            # First-Party
            from mcpgateway.services.tool_service import tool_service  # pylint: disable=import-outside-toplevel

            await tool_service.update_tool_from_a2a_agent(db=db, agent=agent, modified_by=user_email, modified_via="a2a_card_apply", token_teams=token_teams, user_email=user_email)
        except Exception as tool_err:  # pylint: disable=broad-except
            logger.warning("Failed to sync tool for A2A agent %s after an Agent Card apply: %s. The tool may be out of sync.", agent.id, tool_err)

    async def reject_pending_card(self, db: Session, agent_id: str, version: int, user_email: Optional[str] = None, token_teams: Optional[List[str]] = None) -> A2ACardDecisionResponse:
        """Reject the pending card: keep the current card and mark the agent as drifted.

        Args:
            db: Database session.
            agent_id: Agent ID.
            version: Pending version the caller reviewed.
            user_email: Requester email for visibility checks.
            token_teams: Token team scope for visibility checks.

        Returns:
            The decision.

        Raises:
            A2ACardNotFoundError: If no card is pending.
            A2ACardConflictError: If the pending card has another version.
            A2ACardWriteError: If the database write fails.
        """
        await self.get_agent(db, agent_id, user_email=user_email, token_teams=token_teams)
        agent, pending = self._pending_for_decision(db, agent_id, version)
        try:
            pending.status = "rejected"
            agent.drifted = True
            db.flush()
            self._prune_card_history(db, agent_id)
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("Failed to reject the pending Agent Card of A2A agent %s", agent_id, exc_info=True)
            raise A2ACardWriteError("Failed to reject the Agent Card") from exc
        return A2ACardDecisionResponse(status="rejected", version=pending.version, drifted=True)

    async def get_stored_card(
        self,
        db: Session,
        agent_id: str,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        kind: str = "public",
        version: Optional[int] = None,
    ) -> Optional[A2AStoredCardRead]:
        """Return the current stored Agent Card of a visible agent, or one earlier applied version.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Requester email for visibility checks.
            token_teams: Token team scope for visibility checks.
            kind: ``public`` for the card read without credentials, ``extended`` for the authenticated extended card.
            version: Applied version to read instead of the current one.

        Returns:
            The highest applied card version of that kind, the requested version, or ``None`` when there is none.
        """
        await self.get_agent(db, agent_id, user_email=user_email, token_teams=token_teams)
        query = select(A2AAgentCard).where(A2AAgentCard.a2a_agent_id == agent_id, A2AAgentCard.kind == kind, A2AAgentCard.status == "applied")
        if version is not None:
            query = query.where(A2AAgentCard.version == version)
        row = db.execute(query.order_by(A2AAgentCard.version.desc()).limit(1)).scalar_one_or_none()
        return A2AStoredCardRead.model_validate(row) if row else None

    async def list_agents(
        self,
        db: Session,
        cursor: Optional[str] = None,
        include_inactive: bool = False,
        tags: Optional[List[str]] = None,
        limit: Optional[int] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        team_id: Optional[str] = None,
        visibility: Optional[str] = None,
    ) -> Union[tuple[List[A2AAgentRead], Optional[str]], Dict[str, Any]]:
        """List A2A agents with cursor pagination and optional team filtering.

        Args:
            db: Database session.
            cursor: Pagination cursor for keyset pagination.
            include_inactive: Whether to include inactive agents.
            tags: List of tags to filter by.
            limit: Maximum number of agents to return. None for default, 0 for unlimited.
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor.
            per_page: Items per page for page-based pagination. Defaults to pagination_default_page_size.
            user_email: Email of user for owner matching in visibility checks.
            token_teams: Teams from JWT token. None with user_email=None = anonymous admin bypass (public+team only);
                         None with user_email set = DB admin check (public+team+own-private);
                         [] = public-only; [...] = team-scoped access.
            team_id: Optional team ID to filter by specific team. Applies to every caller
                shape, including the admin and anonymous bypasses; globally-public rows
                from other teams remain visible.
            visibility: Optional visibility filter (private, team, public).

        Returns:
            If page is provided: Dict with {"data": [...], "pagination": {...}, "links": {...}}
            If cursor is provided or neither: tuple of (list of A2AAgentRead objects, next_cursor).

        Examples:
            >>> from mcpgateway.services.a2a_service import A2AAgentService
            >>> from unittest.mock import MagicMock
            >>> from mcpgateway.schemas import A2AAgentRead
            >>> import asyncio

            >>> service = A2AAgentService()
            >>> db = MagicMock()

            >>> # Mock a single agent object returned by the DB
            >>> agent_obj = MagicMock()
            >>> db.execute.return_value.scalars.return_value.all.return_value = [agent_obj]

            >>> # Mock the A2AAgentRead schema to return a masked string
            >>> mocked_agent_read = MagicMock()
            >>> mocked_agent_read.masked.return_value = 'agent_read'
            >>> A2AAgentRead.model_validate = MagicMock(return_value=mocked_agent_read)

            >>> # Run the service method
            >>> agents, cursor = asyncio.run(service.list_agents(db))
            >>> agents == ['agent_read'] and cursor is None
            True

            >>> # Test include_inactive parameter (same mock works)
            >>> agents_with_inactive, cursor = asyncio.run(service.list_agents(db, include_inactive=True))
            >>> agents_with_inactive == ['agent_read'] and cursor is None
            True

            >>> # Test empty result
            >>> db.execute.return_value.scalars.return_value.all.return_value = []
            >>> empty_agents, cursor = asyncio.run(service.list_agents(db))
            >>> empty_agents == [] and cursor is None
            True

        """
        # ══════════════════════════════════════════════════════════════════════
        # CACHE READ: Skip cache when ANY access filtering is applied
        # This prevents leaking admin-level results to filtered requests
        # Cache only when: user_email is None AND token_teams is None AND page is None
        # ══════════════════════════════════════════════════════════════════════
        cache = _get_registry_cache()
        if cursor is None and user_email is None and token_teams is None and page is None:
            filters_hash = cache.hash_filters(include_inactive=include_inactive, tags=sorted(tags) if tags else None, visibility=visibility, team_id=team_id)
            cached = await cache.get("agents", filters_hash)
            if cached is not None:
                # Reconstruct A2AAgentRead objects from cached dicts
                cached_agents = [A2AAgentRead.model_validate(a).masked() for a in cached["agents"]]
                return (cached_agents, cached.get("next_cursor"))

        # Build base query with ordering
        query = select(DbA2AAgent).order_by(desc(DbA2AAgent.created_at), desc(DbA2AAgent.id))

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbA2AAgent.enabled)

        query = await self._apply_access_control(query, db, user_email, token_teams, team_id)

        if visibility:
            query = query.where(DbA2AAgent.visibility == visibility)

        # Add tag filtering if tags are provided (supports both List[str] and List[Dict] formats)
        if tags:
            query = query.where(json_contains_tag_expr(db, DbA2AAgent.tags, tags, match_any=True))

        # Use unified pagination helper - handles both page and cursor pagination
        pag_result = await unified_paginate(
            db=db,
            query=query,
            page=page,
            per_page=per_page,
            cursor=cursor,
            limit=limit,
            base_url="/admin/a2a",  # Used for page-based links
            query_params={"include_inactive": include_inactive} if include_inactive else {},
        )

        next_cursor = None
        a2a_agents_db: List[DbA2AAgent]
        # Extract servers based on pagination type
        if page is not None:
            # Page-based: pag_result is a dict
            if not isinstance(pag_result, dict):
                raise TypeError("Page-based pagination must return a dict")
            a2a_agents_db = list(pag_result["data"])
        else:
            # Cursor-based: pag_result is a tuple
            if not isinstance(pag_result, tuple):
                raise TypeError("Cursor pagination must return a tuple")
            a2a_agents_db, next_cursor = pag_result

        # Fetch team names for the agents (common for both pagination types)
        team_ids_set = {s.team_id for s in a2a_agents_db if s.team_id}
        team_map = {}
        if team_ids_set:
            teams = db.execute(select(EmailTeam.id, EmailTeam.name).where(EmailTeam.id.in_(team_ids_set), EmailTeam.is_active.is_(True))).all()
            team_map = {team.id: team.name for team in teams}

        card_version_map = self.batch_get_card_versions(db, [s.id for s in a2a_agents_db])

        db.commit()  # Release transaction to avoid idle-in-transaction

        # Convert to A2AAgentRead (common for both pagination types)
        result = []
        for s in a2a_agents_db:
            try:
                s.team = team_map.get(s.team_id) if s.team_id else None
                result.append(self.convert_agent_to_read(s, include_metrics=False, db=db, team_map=team_map, card_version_map=card_version_map))
            except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                logger.exception("Failed to convert A2A agent %s (%s): %s", getattr(s, "id", "unknown"), getattr(s, "name", "unknown"), e)
                # Continue with remaining agents instead of failing completely

        # Return appropriate format based on pagination type
        if page is not None:
            # Page-based format
            return {
                "data": result,
                "pagination": pag_result["pagination"],
                "links": pag_result["links"],
            }

        # Cursor-based format

        # ══════════════════════════════════════════════════════════════════════
        # CACHE WRITE: Only cache admin-level results (matches read guard)
        # MUST check token_teams is None to prevent caching scoped responses
        # ══════════════════════════════════════════════════════════════════════
        if cursor is None and user_email is None and token_teams is None:
            try:
                cache_data = {"agents": [s.model_dump(mode="json") for s in result], "next_cursor": next_cursor}
                await cache.set("agents", cache_data, filters_hash)
            except AttributeError:
                pass  # Skip caching if result objects don't support model_dump (e.g., in doctests)

        return (result, next_cursor)

    async def list_agents_for_user(
        self, db: Session, user_info: Dict[str, Any], team_id: Optional[str] = None, visibility: Optional[str] = None, include_inactive: bool = False, skip: int = 0, limit: int = 100
    ) -> List[A2AAgentRead]:
        """
        DEPRECATED: Use list_agents() with user_email parameter instead.

        This method is maintained for backward compatibility but is no longer used.
        New code should call list_agents() with user_email, team_id, and visibility parameters.

        List A2A agents user has access to with team filtering.

        Args:
            db: Database session
            user_info: Object representing identity of the user who is requesting agents
            team_id: Optional team ID to filter by specific team
            visibility: Optional visibility filter (private, team, public)
            include_inactive: Whether to include inactive agents
            skip: Number of agents to skip for pagination
            limit: Maximum number of agents to return

        Returns:
            List[A2AAgentRead]: A2A agents the user has access to
        """

        # Handle case where user_info is a string (email) instead of dict (<0.7.0)
        if isinstance(user_info, str):
            user_email = str(user_info)
        else:
            email_value = user_info.get("email", "")
            # SECURITY: Ensure email is a string, not a nested dict or other object
            # This prevents passing entire user dicts to SQL queries
            if isinstance(email_value, str):
                user_email = email_value
            else:
                logger.warning("list_agents_for_user: user_info['email'] is non-string type %s, using empty string", type(email_value).__name__)
                user_email = ""

        # Build query following existing patterns from list_prompts()
        team_service = TeamManagementService(db)
        user_teams = await team_service.get_user_teams(user_email)
        team_ids = [team.id for team in user_teams]

        # Build query following existing patterns from list_agents()
        query = select(DbA2AAgent)

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbA2AAgent.enabled.is_(True))

        if team_id:
            if team_id not in team_ids:
                return []  # No access to team

            access_conditions = []
            # Filter by specific team
            access_conditions.append(and_(DbA2AAgent.team_id == team_id, DbA2AAgent.visibility.in_(["team", "public"])))

            access_conditions.append(and_(DbA2AAgent.team_id == team_id, DbA2AAgent.owner_email == user_email))

            query = query.where(or_(*access_conditions))
        else:
            # Get user's accessible teams
            # Build access conditions following existing patterns
            access_conditions = []
            # 1. User's personal resources (owner_email matches)
            access_conditions.append(DbA2AAgent.owner_email == user_email)
            # 2. Team A2A Agents where user is member
            if team_ids:
                access_conditions.append(and_(DbA2AAgent.team_id.in_(team_ids), DbA2AAgent.visibility.in_(["team", "public"])))
            # 3. Public resources (if visibility allows)
            access_conditions.append(DbA2AAgent.visibility == "public")

            query = query.where(or_(*access_conditions))

        # Apply visibility filter if specified
        if visibility:
            query = query.where(DbA2AAgent.visibility == visibility)

        # Apply pagination following existing patterns
        query = query.order_by(desc(DbA2AAgent.created_at))
        query = query.offset(skip).limit(limit)

        agents = db.execute(query).scalars().all()

        # Batch fetch team names to avoid N+1 queries
        team_ids = list({a.team_id for a in agents if a.team_id})
        team_map = self._batch_get_team_names(db, team_ids)
        card_version_map = self.batch_get_card_versions(db, [a.id for a in agents])

        db.commit()  # Release transaction to avoid idle-in-transaction

        # Skip metrics to avoid N+1 queries in list operations
        result = []
        for agent in agents:
            try:
                result.append(self.convert_agent_to_read(agent, include_metrics=False, db=db, team_map=team_map, card_version_map=card_version_map))
            except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                logger.exception("Failed to convert A2A agent %s (%s): %s", getattr(agent, "id", "unknown"), getattr(agent, "name", "unknown"), e)
                # Continue with remaining agents instead of failing completely

        return result

    async def get_agent(
        self,
        db: Session,
        agent_id: str,
        include_inactive: bool = True,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> A2AAgentRead:
        """Retrieve an A2A agent by ID.

        Args:
            db: Database session.
            agent_id: Agent ID.
            include_inactive: Whether to include inactive a2a agents.
            user_email: User's email for owner matching in visibility checks.
            token_teams: Teams from JWT token. None with user_email=None = anonymous admin bypass (public+team only);
                         None with user_email set = DB admin check (public+team+own-private);
                         [] = public-only; [...] = team-scoped access.

        Returns:
            Agent data.

        Raises:
            A2AAgentNotFoundError: If the agent is not found or user lacks access.

        Examples:
            >>> from unittest.mock import MagicMock
            >>> from datetime import datetime
            >>> import asyncio
            >>> from mcpgateway.schemas import A2AAgentRead
            >>> from mcpgateway.services.a2a_service import A2AAgentService, A2AAgentNotFoundError

            >>> service = A2AAgentService()
            >>> db = MagicMock()

            >>> # Create a mock agent
            >>> agent_mock = MagicMock()
            >>> agent_mock.enabled = True
            >>> agent_mock.id = "agent_id"
            >>> agent_mock.name = "Test Agent"
            >>> agent_mock.slug = "test-agent"
            >>> agent_mock.description = "A2A test agent"
            >>> agent_mock.endpoint_url = "https://example.com"
            >>> agent_mock.agent_type = "rest"
            >>> agent_mock.protocol_version = "v1"
            >>> agent_mock.capabilities = {}
            >>> agent_mock.config = {}
            >>> agent_mock.reachable = True
            >>> agent_mock.created_at = datetime.now()
            >>> agent_mock.updated_at = datetime.now()
            >>> agent_mock.last_interaction = None
            >>> agent_mock.tags = []
            >>> agent_mock.metrics = MagicMock()
            >>> agent_mock.metrics.success_rate = 1.0
            >>> agent_mock.metrics.failure_rate = 0.0
            >>> agent_mock.metrics.last_error = None
            >>> agent_mock.auth_type = None
            >>> agent_mock.auth_value = None
            >>> agent_mock.oauth_config = None
            >>> agent_mock.created_by = "user"
            >>> agent_mock.created_from_ip = "127.0.0.1"
            >>> agent_mock.created_via = "ui"
            >>> agent_mock.created_user_agent = "test-agent"
            >>> agent_mock.modified_by = "user"
            >>> agent_mock.modified_from_ip = "127.0.0.1"
            >>> agent_mock.modified_via = "ui"
            >>> agent_mock.modified_user_agent = "test-agent"
            >>> agent_mock.import_batch_id = None
            >>> agent_mock.federation_source = None
            >>> agent_mock.team_id = "team-1"
            >>> agent_mock.team = "Team 1"
            >>> agent_mock.owner_email = "owner@example.com"
            >>> agent_mock.visibility = "public"

            >>> db.get.return_value = agent_mock

            >>> # Mock convert_agent_to_read to simplify test
            >>> service.convert_agent_to_read = lambda db_agent, **kwargs: 'agent_read'

            >>> # Test with active agent
            >>> result = asyncio.run(service.get_agent(db, 'agent_id'))
            >>> result
            'agent_read'

            >>> # Test with inactive agent but include_inactive=True
            >>> agent_mock.enabled = False
            >>> result_inactive = asyncio.run(service.get_agent(db, 'agent_id', include_inactive=True))
            >>> result_inactive
            'agent_read'

        """
        query = select(DbA2AAgent).where(DbA2AAgent.id == agent_id)
        agent = db.execute(query).scalar_one_or_none()

        if not agent:
            raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")

        if not agent.enabled and not include_inactive:
            raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")

        # SECURITY: Check visibility/team access
        # Return 404 (not 403) to avoid leaking existence of private agents
        if not await self._check_agent_access(db, agent, user_email, token_teams):
            raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")

        # Delegate conversion and masking to convert_agent_to_read()
        return self.convert_agent_to_read(agent, db=db)

    async def get_agent_by_name(
        self,
        db: Session,
        agent_name: str,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> A2AAgentRead:
        """Retrieve an A2A agent by name with access control.

        Args:
            db: Database session.
            agent_name: Agent name.
            user_email: Email of the requesting user for access control.
                None combined with token_teams=None means admin bypass (public + team only, private excluded).
            token_teams: JWT-scoped team list. None=admin bypass ONLY when user_email is also None; []=public-only, [...]=team-scoped.

        Returns:
            Agent data.

        Raises:
            A2AAgentNotFoundError: If the agent is not found or access is denied.
        """
        query = select(DbA2AAgent).where(DbA2AAgent.name == agent_name)  # pylint: disable=comparison-with-callable
        agent = db.execute(query).scalar_one_or_none()

        if not agent:
            raise A2AAgentNotFoundError(f"A2A Agent not found with name: {agent_name}")

        if not await self._check_agent_access(db, agent, user_email, token_teams):
            raise A2AAgentNotFoundError(f"A2A Agent not found with name: {agent_name}")

        return self.convert_agent_to_read(agent, db=db)

    async def get_agent_card(
        self,
        db: Session,
        agent_name: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        caller_version: Optional[str] = None,
        *,
        agent_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Build an A2A v1 AgentCard dict for the named or identified agent.

        Queries the database for an enabled agent with the given name, or the
        given ID when ``agent_id`` is set, and returns a dict that conforms to the A2A AgentCard schema. Returns
        None when no matching enabled agent is found OR when the caller's
        scope cannot see the agent (PR #4341 invariant: admin bypass cannot
        read another user's private agent card).

        Args:
            db: Database session.
            agent_name: Name of the agent to look up. Ignored when ``agent_id`` is set.
            user_email: Caller's email for visibility scoping. Defaults to None,
                which combines with ``token_teams=None`` for anonymous admin
                bypass and denies private agents.
            token_teams: Caller's team scope for visibility filtering. ``None``
                means unrestricted (admin), ``[]`` means public-only, and
                ``[team_id, ...]`` means team-scoped. Defaults to None.
            caller_version: A2A version the caller speaks (its ``A2A-Version``
                header). A pre-1.0 value keeps the legacy card shape even for an
                agent stored as 1.x. Defaults to None, which follows the stored version.
            agent_id: ID of the agent to look up instead of ``agent_name``.

        Returns:
            AgentCard dict, or None if the agent is not found / disabled / denied.

        Examples:
            >>> import asyncio
            >>> from unittest.mock import MagicMock
            >>> from mcpgateway.services.a2a_service import A2AAgentService
            >>> service = A2AAgentService()
            >>> db = MagicMock()
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> asyncio.run(service.get_agent_card(db, "missing")) is None
            True
            >>> asyncio.run(service.get_agent_card(db, agent_id="missing")) is None
            True
        """
        match = DbA2AAgent.id == agent_id if agent_id is not None else DbA2AAgent.name == agent_name
        query = select(DbA2AAgent).where(match, DbA2AAgent.enabled.is_(True))
        agent = db.execute(query).scalar_one_or_none()
        if not agent:
            return None
        if not await self._check_agent_access(db, agent, user_email, token_teams):
            return None

        return self._build_agent_card(agent, caller_version)

    def _build_agent_card(self, agent: DbA2AAgent, caller_version: Optional[str] = None) -> Dict[str, Any]:
        """Dispatch card construction by the agent's declared protocol version.

        v0.3 agents keep the historical card shape so existing v0.3 callers see
        no behaviour change. v1.0+ agents get the corrected A2A 1.0 shape. Uses
        the same :func:`is_v1_a2a_protocol` gate as message/task normalization
        in ``a2a_protocol.py``, so the card and the wire format agree on which
        agents are v1.

        A caller that declares a pre-1.0 version always gets the legacy shape.

        Args:
            agent: The enabled, visibility-checked agent row.
            caller_version: A2A version the caller speaks, when it declared one.

        Returns:
            AgentCard dict, shaped per the agent's declared protocol version.
        """
        if is_v1_a2a_protocol(agent.protocol_version) and (not caller_version or is_v1_a2a_protocol(caller_version)):
            return self._build_v1_agent_card(agent)
        return self._build_legacy_agent_card(agent)

    def _build_legacy_agent_card(self, agent: DbA2AAgent) -> Dict[str, Any]:
        """Build the pre-1.0 AgentCard shape for a v0.3 agent.

        Preserved unchanged (aside from reading input/output modes from
        stored data) so existing v0.3 callers see no behaviour change.

        Args:
            agent: The enabled, visibility-checked agent row.

        Returns:
            AgentCard dict in the A2A v0.3 shape.
        """
        capabilities = agent.capabilities or {}
        return {
            "name": agent.name,
            "description": agent.description or "",
            "url": agent.endpoint_url,
            "version": str(agent.version),
            "protocolVersion": agent.protocol_version,
            "defaultInputModes": capabilities.get("defaultInputModes") or ["text"],
            "defaultOutputModes": capabilities.get("defaultOutputModes") or ["text"],
            "capabilities": {
                "streaming": bool(capabilities.get("streaming", False)),
                "pushNotifications": bool(capabilities.get("pushNotifications", False)),
                "stateTransitionHistory": bool(capabilities.get("stateTransitionHistory", False)),
            },
            "skills": get_agent_skills(agent),
            "supportsAuthenticatedExtendedCard": True,
        }

    def _build_v1_agent_card(self, agent: DbA2AAgent) -> Dict[str, Any]:
        """Build the A2A 1.0 AgentCard shape for a v1+ agent.

        Transport is reported through ``supportedInterfaces`` rather than a
        bare ``url``, ``capabilities.extendedAgentCard`` replaces the legacy
        ``supportsAuthenticatedExtendedCard``, and the non-1.0
        ``stateTransitionHistory`` capability is dropped. Fields with no
        stored source (``provider``, ``documentationUrl``, ``signatures``)
        are omitted rather than filled with placeholders.

        Args:
            agent: The enabled, visibility-checked agent row.

        Returns:
            AgentCard dict in the A2A 1.0 shape.
        """
        capabilities = agent.capabilities or {}

        # JSONRPC is the only binding ContextForge's A2A invocation path supports,
        # and extendedAgentCard reflects sidecar GetExtendedAgentCard support.
        interface: Dict[str, Any] = {
            "url": agent.endpoint_url,
            "protocolBinding": "JSONRPC",
            "protocolVersion": agent.protocol_version,
        }
        if agent.tenant:
            interface["tenant"] = agent.tenant

        card_capabilities: Dict[str, Any] = {
            "streaming": bool(capabilities.get("streaming", False)),
            "pushNotifications": bool(capabilities.get("pushNotifications", False)),
            "extendedAgentCard": True,
        }
        extensions = capabilities.get("extensions")
        if extensions:
            card_capabilities["extensions"] = extensions

        card: Dict[str, Any] = {
            "name": agent.name,
            "description": agent.description or "",
            "version": str(agent.version),
            "supportedInterfaces": [interface],
            "capabilities": card_capabilities,
            "defaultInputModes": capabilities.get("defaultInputModes") or ["text"],
            "defaultOutputModes": capabilities.get("defaultOutputModes") or ["text"],
            "skills": get_agent_skills(agent),
        }
        if agent.icon_url:
            card["iconUrl"] = agent.icon_url

        security_schemes, security_requirements = _build_security_scheme(agent)
        if security_schemes:
            card["securitySchemes"] = security_schemes
            card["securityRequirements"] = security_requirements
        return card

    async def update_agent(
        self,
        db: Session,
        agent_id: str,
        agent_data: A2AAgentUpdate,
        modified_by: Optional[str] = None,
        modified_from_ip: Optional[str] = None,
        modified_via: Optional[str] = None,
        modified_user_agent: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> A2AAgentRead:
        """Update an existing A2A agent.

        Args:
            db: Database session.
            agent_id: Agent ID.
            agent_data: Agent update data.
            modified_by: Username who modified this agent.
            modified_from_ip: IP address of modifier.
            modified_via: Modification method.
            modified_user_agent: User agent of modification request.
            user_email: Email of user performing update (for ownership check).
            token_teams: Teams from the caller's token. None means no token narrowing.

        Returns:
            Updated agent data.

        Raises:
            A2AAgentNotFoundError: If the agent is not found.
            PermissionError: If user doesn't own the agent or the agent is outside the token's team scope.
            A2AAgentNameConflictError: If name conflicts with another agent.
            A2AAgentToolSyncError: If the update is saved but the gateway cannot create the tool of an agent that has none.
            A2AAgentError: For other errors during update.
            IntegrityError: If a database integrity error occurs.
            ValueError: If query_param auth is disabled or host not in allowlist.
        """
        try:
            # Acquire row lock for update to avoid lost-update on `version` and other fields
            agent = get_for_update(db, DbA2AAgent, agent_id)

            if not agent:
                raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")

            await self._enforce_token_team_scope(db, agent, user_email, token_teams)

            # Check ownership if user_email provided
            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, agent):
                    raise PermissionError("Only the owner can update this agent")
            # Check for name conflict if name is being updated
            if agent_data.name and agent_data.name != agent.name:
                new_slug = slugify(agent_data.name)
                visibility = agent_data.visibility or agent.visibility
                team_id = agent_data.team_id or agent.team_id
                # Check for existing server with the same slug within the same team or public scope
                if visibility.lower() == "public":
                    # Check for existing public a2a agent with the same slug
                    existing_agent = get_for_update(db, DbA2AAgent, where=and_(DbA2AAgent.slug == new_slug, DbA2AAgent.visibility == "public"))
                    if existing_agent:
                        raise A2AAgentNameConflictError(name=new_slug, is_active=existing_agent.enabled, agent_id=existing_agent.id, visibility=existing_agent.visibility)
                elif visibility.lower() == "team" and team_id:
                    # Check for existing team a2a agent with the same slug
                    existing_agent = get_for_update(db, DbA2AAgent, where=and_(DbA2AAgent.slug == new_slug, DbA2AAgent.visibility == "team", DbA2AAgent.team_id == team_id))
                    if existing_agent:
                        raise A2AAgentNameConflictError(name=new_slug, is_active=existing_agent.enabled, agent_id=existing_agent.id, visibility=existing_agent.visibility)
                # Update the slug when name changes
                agent.slug = new_slug
            # Update fields
            # Avoid `model_dump()` here: tests use `model_construct()` to create intentionally invalid
            # payloads, and `model_dump()` emits serializer warnings when encountering unexpected types.
            update_data = {field: getattr(agent_data, field) for field in agent_data.model_fields_set}

            # Track original auth_type and endpoint_url before updates
            original_auth_type = agent.auth_type
            original_auth_value = agent.auth_value
            original_endpoint_url = agent.endpoint_url

            for field, value in update_data.items():
                if field == "passthrough_headers":
                    if value is not None:
                        if isinstance(value, list):
                            # Clean list: remove empty or whitespace-only entries
                            cleaned = [h.strip() for h in value if isinstance(h, str) and h.strip()]
                            agent.passthrough_headers = cleaned or None
                        elif isinstance(value, str):
                            # Parse comma-separated string and clean
                            parsed: List[str] = [h.strip() for h in value.split(",") if h.strip()]
                            agent.passthrough_headers = parsed or None
                        else:
                            raise A2AAgentError("Invalid passthrough_headers format: must be list[str] or comma-separated string")
                    else:
                        # Explicitly set to None if value is None
                        agent.passthrough_headers = None
                    continue

                # Skip query_param fields - handled separately below
                if field in ("auth_query_param_key", "auth_query_param_value"):
                    continue

                # auth_headers is on the schema but not the DB model; translate
                # it into auth_value, preserving masked placeholders from the
                # existing encrypted value so an unchanged edit does not
                # overwrite real credentials with the mask string.
                if field == "auth_headers" and value and isinstance(value, list):
                    existing_auth_raw = getattr(agent, "auth_value", None)
                    existing_auth: Dict[str, str] = {}
                    if isinstance(existing_auth_raw, str):
                        try:
                            existing_auth = decode_auth(existing_auth_raw)
                        except Exception:
                            logger.warning("Failed to decrypt existing auth_value for agent %s — preserving raw value", getattr(agent, "id", "?"))
                            existing_auth = {}
                    elif isinstance(existing_auth_raw, dict):
                        existing_auth = existing_auth_raw

                    header_dict: Dict[str, str] = {}
                    for header in value:
                        key = header.get("key")
                        if not key:
                            continue
                        hval = header.get("value", "")
                        if hval == settings.masked_auth_value and key in existing_auth:
                            header_dict[key] = existing_auth[key]
                        else:
                            header_dict[key] = hval

                    if header_dict:
                        agent.auth_value = encode_auth(header_dict)
                    continue

                if field == "oauth_config":
                    _require_secret_reentry_on_token_url_change(value, agent.oauth_config)
                    value = await protect_oauth_config_for_storage(value, existing_oauth_config=agent.oauth_config)

                # Validate team reassignment before persisting
                if field == "team_id" and value is not None and value != agent.team_id:
                    _validate_a2a_team_assignment(db, user_email, value)

                # Validate visibility transition to "team"
                if field == "visibility" and value == "team":
                    target_team_id = update_data.get("team_id", agent.team_id) if "team_id" in update_data else agent.team_id
                    _validate_a2a_team_assignment(db, user_email, target_team_id)

                if field == "owner_email":
                    continue  # ownership is set at creation; never overwritten by an update

                # auth_value is persisted by the credential block below, which preserves masked placeholders
                if field == "auth_value":
                    continue

                if field == "skills" and value is not None:
                    value = dump_agent_skills(value)

                if hasattr(agent, field):
                    setattr(agent, field, value)

            # Clear auth_value when auth_type is explicitly set to empty string
            if agent_data.auth_type is not None and agent_data.auth_type == "":
                agent.auth_value = ""

            # An update that sets auth_type or oauth_config must leave an OAuth agent with the credentials its token method needs.
            if agent.auth_type == "oauth" and ("auth_type" in update_data or "oauth_config" in update_data):
                missing_credential = first_missing_a2a_oauth_credential(agent.oauth_config)
                if missing_credential:
                    raise PublicValidationError(f"oauth_config.{missing_credential} is required for an agent that uses OAuth. Send it with this update.")

            # Persist basic/bearer/legacy-single-header credential updates.
            # `auth_value` is built by A2AAgentUpdate.create_auth_value from the component
            # fields. The Admin UI form also submits it (as "") so it can be in
            # `model_fields_set`; the generic loop skips it and this block owns the write.
            # A masked placeholder in a component field means the caller did not retype the
            # secret, so the stored credential is preserved (mirrors GatewayService.update_gateway).
            auth_headers_list_submitted = bool(agent_data.auth_headers) and isinstance(agent_data.auth_headers, list)
            if agent_data.auth_type in ("basic", "bearer", "authheaders") and not auth_headers_list_submitted:
                token = agent_data.auth_token
                password = agent_data.auth_password
                header_value = agent_data.auth_header_value
                if agent_data.auth_value and settings.masked_auth_value not in (token, password, header_value):
                    agent.auth_value = agent_data.auth_value
                elif agent_data.auth_type == "basic" and password == settings.masked_auth_value and agent_data.auth_username:
                    stored = decode_auth(agent.auth_value) if isinstance(agent.auth_value, str) and agent.auth_value else {}
                    rebuilt = rebuild_basic_auth_with_stored_password(stored, agent_data.auth_username)
                    if rebuilt is None:
                        raise PublicValidationError("auth_password is required when changing auth_username on an agent without stored basic credentials.")
                    if rebuilt != stored:
                        agent.auth_value = encode_auth(rebuilt)
                else:
                    logger.debug("Masked credential placeholder submitted for agent %s; preserving stored auth_value", agent.id)

            # Handle query_param auth updates
            # Clear auth_query_params when switching away from query_param auth
            if original_auth_type == "query_param" and agent_data.auth_type is not None and agent_data.auth_type != "query_param":
                agent.auth_query_params = None
                logger.debug("Cleared auth_query_params for agent %s (switched from query_param to %s)", agent.id, agent_data.auth_type)

            # Handle switching to query_param auth or updating existing query_param credentials
            is_switching_to_queryparam = agent_data.auth_type == "query_param" and original_auth_type != "query_param"
            is_updating_queryparam_creds = original_auth_type == "query_param" and (agent_data.auth_query_param_key is not None or agent_data.auth_query_param_value is not None)
            is_url_changing = agent_data.endpoint_url is not None and str(agent_data.endpoint_url) != original_endpoint_url

            if is_switching_to_queryparam or is_updating_queryparam_creds or (is_url_changing and original_auth_type == "query_param"):
                # Service-layer enforcement: Check feature flag
                if not settings.insecure_allow_queryparam_auth:
                    # Grandfather clause: Allow updates to existing query_param agents
                    # unless they're trying to change credentials
                    if is_switching_to_queryparam or is_updating_queryparam_creds:
                        raise PublicValidationError("Query parameter authentication is disabled. Set INSECURE_ALLOW_QUERYPARAM_AUTH=true to enable.")

                # Service-layer enforcement: Check host allowlist
                if settings.insecure_queryparam_auth_allowed_hosts:
                    check_url = str(agent_data.endpoint_url) if agent_data.endpoint_url else agent.endpoint_url
                    parsed = urlparse(check_url)
                    hostname = (parsed.hostname or "").lower()
                    allowed_hosts = [h.lower() for h in settings.insecure_queryparam_auth_allowed_hosts]
                    if hostname not in allowed_hosts:
                        allowed = ", ".join(settings.insecure_queryparam_auth_allowed_hosts)
                        raise PublicValidationError(f"Host '{hostname}' is not in the allowed hosts for query param auth. Allowed: {allowed}")

            if is_switching_to_queryparam or is_updating_queryparam_creds:
                # Get query param key and value
                param_key = getattr(agent_data, "auth_query_param_key", None)
                param_value = getattr(agent_data, "auth_query_param_value", None)

                # If no key provided but value is, reuse existing key (value-only rotation)
                existing_key = next(iter(agent.auth_query_params.keys()), None) if agent.auth_query_params else None
                if not param_key and param_value and existing_key:
                    param_key = existing_key

                if param_key:
                    # Check if value is masked (user didn't change it) or new value provided
                    is_masked_placeholder = False
                    if param_value and hasattr(param_value, "get_secret_value"):
                        raw_value = param_value.get_secret_value()
                        is_masked_placeholder = raw_value == settings.masked_auth_value
                    elif param_value:
                        raw_value = str(param_value)
                    else:
                        raw_value = None

                    if raw_value and not is_masked_placeholder:
                        # New value provided - encrypt for storage
                        encrypted_value = encode_auth({param_key: raw_value})
                        agent.auth_query_params = {param_key: encrypted_value}
                    elif agent.auth_query_params and is_masked_placeholder:
                        # Use existing encrypted value (user didn't change the password)
                        # But key may have changed, so preserve with new key if different
                        if existing_key and existing_key != param_key:
                            # Key changed but value is masked - decrypt and re-encrypt with new key
                            existing_encrypted = agent.auth_query_params.get(existing_key, "")
                            if existing_encrypted:
                                decrypted = decode_auth(existing_encrypted)
                                existing_value = decrypted.get(existing_key, "")
                                if existing_value:
                                    encrypted_value = encode_auth({param_key: existing_value})
                                    agent.auth_query_params = {param_key: encrypted_value}

                # Update auth_type if switching
                if is_switching_to_queryparam:
                    agent.auth_type = "query_param"
                    agent.auth_value = None  # Query param auth doesn't use auth_value

            # SECURITY: Re-validate allowlist when endpoint_url changes for existing UAID agents
            # This prevents SSRF via updating a UAID agent to point to a disallowed domain
            if getattr(agent, "uaid", None) and is_url_changing:
                _validate_uaid_endpoint_domain(agent_data.endpoint_url, operation_context="UAID agent endpoint_url update")

            # Generate UAID if requested and agent doesn't already have one (UAID is immutable)
            if getattr(agent_data, "generate_uaid", False) and not agent.uaid:
                # First-Party
                from mcpgateway.utils.uaid import generate_uaid  # pylint: disable=import-outside-toplevel

                # SECURITY: Validate endpoint domain and native_id BEFORE generating UAID
                # All validation runs OUTSIDE the try block so ValueError propagates
                # (security rejections must not be silently swallowed).
                _validate_uaid_endpoint_domain(agent.endpoint_url, operation_context="UAID generation during edit")

                # Determine native_id for UAID:
                # 1. Use uaid_native_id_override if provided (for cross-gateway routing scenarios)
                # 2. Otherwise use endpoint_url (standard case)
                native_id_source = getattr(agent_data, "uaid_native_id_override", None) or agent.endpoint_url

                # Parse native_id consistently regardless of scheme presence
                # Reject paths, query strings, and fragments in native_id to prevent SSRF
                url_to_parse = native_id_source if native_id_source.startswith(("http://", "https://")) else f"https://{native_id_source}"
                parsed = urlparse(url_to_parse)
                native_id = parsed.netloc
                if parsed.path and parsed.path != "/":
                    raise PublicValidationError(f"UAID native_id cannot contain path components: {native_id_source}")
                if parsed.query:
                    raise PublicValidationError(f"UAID native_id cannot contain query strings: {native_id_source}")
                if parsed.fragment:
                    raise PublicValidationError(f"UAID native_id cannot contain fragments: {native_id_source}")

                # Validate the native_id against allowlist (if it's different from endpoint_url)
                if native_id_source != agent.endpoint_url:
                    _validate_uaid_endpoint_domain(native_id_source, operation_context="UAID nativeId override during edit")

                try:
                    uaid = generate_uaid(
                        registry=getattr(agent_data, "uaid_registry", None) or "context-forge",
                        name=agent.name,  # Use current agent name
                        version=getattr(agent_data, "version", None) or "1.0.0",
                        protocol=getattr(agent_data, "uaid_protocol", None) or "a2a",
                        native_id=native_id,  # Use native_id without protocol
                        skills=[],  # Empty skills list for now
                    )

                    # Populate UAID fields (immutable once set)
                    agent.uaid = uaid
                    agent.uaid_registry = getattr(agent_data, "uaid_registry", None) or "context-forge"
                    agent.uaid_proto = getattr(agent_data, "uaid_protocol", None) or "a2a"
                    agent.uaid_native_id = native_id_source  # Store the routing address

                    logger.info("Generated UAID for existing agent %s (ID: %s): %r", agent.name, agent.id, uaid)
                except Exception as uaid_error:
                    logger.warning("Failed to generate UAID for agent %s: %s. Continuing without UAID.", agent.name, uaid_error)

            credential_stored = agent.auth_type in _CARD_CREDENTIAL_AUTH_TYPES and bool(agent.auth_value)
            if not credential_stored:
                agent.unverified = False
            elif agent.auth_type != original_auth_type or _credential_changed(agent.auth_value, original_auth_value):
                agent.unverified = True

            # Update metadata
            if modified_by:
                agent.modified_by = modified_by
            if modified_from_ip:
                agent.modified_from_ip = modified_from_ip
            if modified_via:
                agent.modified_via = modified_via
            if modified_user_agent:
                agent.modified_user_agent = modified_user_agent

            agent.version += 1

            db.commit()
            db.refresh(agent)

            # Invalidate cache after successful update
            cache = _get_registry_cache()
            await cache.invalidate_agents()
            # Also invalidate tags cache since agent tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await admin_stats_cache.invalidate_tags()

            _schedule_a2a_invalidation(agent.name)

            # Sync the associated tool, or create it when the agent has none. The agent update is
            # the primary operation, so a failure to sync an existing tool is only logged. A failure
            # to create a missing tool reaches the caller, because the agent is unusable without it.
            await self._sync_tool_after_update(
                db,
                agent,
                modified_by=modified_by,
                modified_from_ip=modified_from_ip,
                modified_via=modified_via,
                modified_user_agent=modified_user_agent,
                token_teams=token_teams,
                user_email=user_email,
            )

            logger.info("Updated A2A agent: %s (ID: %s)", agent.name, agent.id)
            return self.convert_agent_to_read(agent, db=db)
        except PermissionError:
            db.rollback()
            raise
        except A2AAgentNameConflictError as ie:
            db.rollback()
            raise ie
        except A2AAgentNotFoundError as nf:
            db.rollback()
            raise nf
        except A2AAgentToolSyncError:
            db.rollback()
            raise
        except IntegrityError as ie:
            db.rollback()
            logger.error("IntegrityErrors in group: %s", ie)
            raise ie
        except Exception as e:
            db.rollback()
            raise A2AAgentError(f"Failed to update A2A agent: {unexpected_error_detail(e)}")

    async def set_agent_state(
        self,
        db: Session,
        agent_id: str,
        activate: bool,
        reachable: Optional[bool] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> A2AAgentRead:
        """Set the activation status of an A2A agent.

        Args:
            db: Database session.
            agent_id: Agent ID.
            activate: True to activate, False to deactivate.
            reachable: Reachability to record on activation, with ``last_seen`` set to now. Ignored on deactivation, which clears ``reachable`` and ``last_seen``.
            user_email: Optional[str] The email of the user to check if the user has permission to modify.
            token_teams: Teams from the caller's token. None means no token narrowing.

        Returns:
            Updated agent data.

        Raises:
            A2AAgentNotFoundError: If the agent is not found.
            PermissionError: If user doesn't own the agent or the agent is outside the token's team scope.
        """
        with create_span(
            "a2a.state_change",
            {
                "a2a.agent.id": agent_id,
                "a2a.agent.activate": activate,
                "user.email": user_email,
            },
        ) as span:
            try:
                query = select(DbA2AAgent).where(DbA2AAgent.id == agent_id)
                agent = db.execute(query).scalar_one_or_none()

                if not agent:
                    raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")

                await self._enforce_token_team_scope(db, agent, user_email, token_teams)

                if user_email:
                    # First-Party
                    from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                    permission_service = PermissionService(db)
                    if not await permission_service.check_resource_ownership(user_email, agent):
                        raise PermissionError("Only the owner can activate the Agent" if activate else "Only the owner can deactivate the Agent")

                agent.enabled = activate
                if not activate:
                    agent.reachable = None
                    agent.last_seen = None
                else:
                    apply_observation(agent, reachable)

                db.commit()
                db.refresh(agent)

                # Invalidate caches since agent status changed
                a2a_stats_cache.invalidate()
                cache = _get_registry_cache()
                await cache.invalidate_agents()
                await get_service_token_cache().invalidate(agent_id, A2A_OAUTH_TOKEN_PURPOSE)
                forget_a2a_oauth_failures(agent_id)

                # Cascade: update associated tool's enabled status to match agent.
                # This mirrors gateway_service.set_gateway_state() which lets cascade
                # failures propagate so the caller knows the operation was incomplete.
                if agent.tool_id:
                    now = datetime.now(timezone.utc)
                    expected_agent_reference = json.dumps(agent.id)
                    # A tool the validation policy refused stays disabled.
                    tool_result = db.execute(
                        update(DbTool)
                        .where(DbTool.id == agent.tool_id, DbTool.integration_type == "A2A", cast(DbTool.annotations["a2a_agent_id"], String) == expected_agent_reference)
                        .where(DbTool.enabled != activate)
                        .values(enabled=case((DbTool.validation_refusal.is_(None), activate), else_=False), updated_at=now)
                    )
                    if tool_result.rowcount > 0:
                        db.commit()
                        await cache.invalidate_tools()
                        tool_lookup_cache = _get_tool_lookup_cache()
                        if agent.tool and agent.tool.name:
                            affected_server_ids: tuple[str, ...] = ()
                            if not agent.tool.gateway_id:
                                server_ids = db.execute(select(server_tool_association.c.server_id).where(server_tool_association.c.tool_id == agent.tool_id)).scalars().all()
                                affected_server_ids = tuple(str(server_id) for server_id in server_ids)
                            await tool_lookup_cache.invalidate(
                                agent.tool.name,
                                gateway_id=str(agent.tool.gateway_id) if agent.tool.gateway_id else None,
                                affected_server_ids=affected_server_ids,
                            )

                status = "activated" if activate else "deactivated"
                logger.info("A2A agent %s: %s (ID: %s)", status, agent.name, agent.id)

                structured_logger.log(
                    level="INFO",
                    message=f"A2A agent {status}",
                    event_type="a2a_agent_status_changed",
                    component="a2a_service",
                    user_email=user_email,
                    resource_type="a2a_agent",
                    resource_id=str(agent.id),
                    custom_fields={
                        "agent_name": agent.name,
                        "enabled": agent.enabled,
                        "reachable": agent.reachable,
                    },
                )

                result = self.convert_agent_to_read(agent, db=db)
                if span:
                    set_span_attribute(span, "success", True)
                return result
            except Exception as exc:
                set_span_error(span, exc)
                raise

    @staticmethod
    async def _sync_tool_after_update(
        db: Session,
        agent: DbA2AAgent,
        modified_by: Optional[str],
        modified_from_ip: Optional[str],
        modified_via: Optional[str],
        modified_user_agent: Optional[str],
        token_teams: Optional[List[str]],
        user_email: Optional[str],
    ) -> None:
        """Sync the tool of an updated agent, or create the tool the agent lacks.

        Args:
            db: Database session.
            agent: The updated and committed agent.
            modified_by: Username who modified the agent.
            modified_from_ip: IP address of the modifier.
            modified_via: Modification method.
            modified_user_agent: User agent of the modification request.
            token_teams: Caller team scope.
            user_email: Authenticated requester.

        Raises:
            A2AAgentToolSyncError: If the gateway cannot create the tool of an agent that had none.
        """
        agent_id, agent_name = str(agent.id), agent.name
        tool_id = getattr(agent, "tool_id", None)
        had_tool = bool(tool_id and db.get(DbTool, tool_id))
        try:
            # First-Party
            from mcpgateway.services.tool_service import tool_service  # pylint: disable=import-outside-toplevel

            await tool_service.update_tool_from_a2a_agent(
                db=db,
                agent=agent,
                modified_by=modified_by,
                modified_from_ip=modified_from_ip,
                modified_via=modified_via,
                modified_user_agent=modified_user_agent,
                token_teams=token_teams,
                user_email=user_email,
            )
        except Exception as tool_err:  # pylint: disable=broad-except
            logger.warning("Failed to sync tool for A2A agent %s: %s. Agent update succeeded but tool may be out of sync.", agent_id, tool_err)
            if not had_tool:
                raise A2AAgentToolSyncError(f"Agent '{agent_name}' was updated, but the gateway could not create its tool. Change the agent name or contact an administrator.") from tool_err

    async def delete_agent(self, db: Session, agent_id: str, user_email: Optional[str] = None, purge_metrics: bool = False, token_teams: Optional[List[str]] = None) -> None:
        """Delete an A2A agent.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Email of user performing delete (for ownership check).
            purge_metrics: If True, delete raw + rollup metrics for this agent.
            token_teams: Teams from the caller's token. None means no token narrowing.

        Raises:
            A2AAgentNotFoundError: If the agent is not found.
            PermissionError: If user doesn't own the agent or the agent is outside the token's team scope.
        """
        with create_span(
            "a2a.delete",
            {
                "a2a.agent.id": agent_id,
                "user.email": user_email,
                "purge_metrics": purge_metrics,
            },
        ) as span:
            try:
                query = select(DbA2AAgent).where(DbA2AAgent.id == agent_id)
                agent = db.execute(query).scalar_one_or_none()

                if not agent:
                    raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")

                await self._enforce_token_team_scope(db, agent, user_email, token_teams)

                # Check ownership if user_email provided
                if user_email:
                    # First-Party
                    from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                    permission_service = PermissionService(db)
                    if not await permission_service.check_resource_ownership(user_email, agent):
                        raise PermissionError("Only the owner can delete this agent")

                agent_name = agent.name

                # Delete the associated tool before deleting the agent
                # First-Party
                from mcpgateway.services.tool_service import tool_service

                await tool_service.delete_tool_from_a2a_agent(db=db, agent=agent, user_email=user_email, purge_metrics=purge_metrics)

                if purge_metrics:
                    with pause_rollup_during_purge(reason=f"purge_a2a_agent:{agent_id}"):
                        delete_metrics_in_batches(db, A2AAgentMetric, A2AAgentMetric.a2a_agent_id, agent_id)
                        delete_metrics_in_batches(db, A2AAgentMetricsHourly, A2AAgentMetricsHourly.a2a_agent_id, agent_id)
                db.delete(agent)
                db.commit()

                await self._invalidate_after_agent_removal(agent_id, agent_name)

                logger.info("Deleted A2A agent: %s (ID: %s)", agent_name, agent_id)

                structured_logger.log(
                    level="INFO",
                    message="A2A agent deleted",
                    event_type="a2a_agent_deleted",
                    component="a2a_service",
                    user_email=user_email,
                    resource_type="a2a_agent",
                    resource_id=str(agent_id),
                    custom_fields={
                        "agent_name": agent_name,
                        "purge_metrics": purge_metrics,
                    },
                )
                if span:
                    set_span_attribute(span, "success", True)
            except PermissionError:
                if span:
                    set_span_attribute(span, "error", True)
                db.rollback()
                raise

    @staticmethod
    def _prepare_header_flows(
        request_headers: Optional[Dict[str, str]],
        agent_passthrough_headers: Optional[List[str]],
    ) -> tuple[Dict[str, str], Dict[str, str]]:
        """
        Prepare header flows for plugin hooks vs downstream agent invocation.

        SECURITY: Plugin hooks ALWAYS receive sanitized headers (prevents credential leaks).
        Downstream headers respect the ENABLE_SENSITIVE_HEADER_PASSTHROUGH flag.

        Args:
            request_headers: Inbound request headers (already lowercased)
            agent_passthrough_headers: Whitelist of header names to forward

        Returns:
            Tuple of (plugin_headers, downstream_headers)
        """
        if not request_headers or not agent_passthrough_headers:
            return {}, {}

        # First-Party
        from mcpgateway.utils.verify_credentials import _resolve_auth_header_name  # pylint: disable=import-outside-toplevel

        auth_header = _resolve_auth_header_name(settings).lower()
        whitelist_lower = {h.lower() for h in agent_passthrough_headers}
        whitelist_lower.discard(auth_header)
        whitelisted_headers = {k: v for k, v in request_headers.items() if k in whitelist_lower}

        # Plugin hooks ALWAYS get sanitized headers (no sensitive headers ever)
        plugin_headers = _filter_sensitive_headers(whitelisted_headers)

        # Downstream headers respect the feature flag
        # Phase 1 (Issue #3621): When ENABLE_SENSITIVE_HEADER_PASSTHROUGH=false (default),
        # filter out sensitive headers even if whitelisted (backward compatible)
        if not settings.enable_sensitive_header_passthrough:
            downstream_headers = plugin_headers  # Same as plugins when flag OFF
        else:
            downstream_headers = whitelisted_headers  # Include sensitive when flag ON

        return plugin_headers, downstream_headers

    async def _load_accessible_agent(self, db: Session, agent_id: str, user_email: Optional[str], token_teams: Optional[List[str]]) -> DbA2AAgent:
        """Load an agent row once and enforce visibility.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Email used for visibility checks.
            token_teams: Teams from the token. None means admin bypass, [] means public-only.

        Returns:
            DbA2AAgent: The agent row.

        Raises:
            A2AAgentNotFoundError: If the agent is missing or the caller cannot see it.
        """
        agent = db.execute(select(DbA2AAgent).where(DbA2AAgent.id == agent_id)).scalar_one_or_none()
        if agent is None or not await self._check_agent_access(db, agent, user_email, token_teams):
            raise A2AAgentNotFoundError(f"A2A Agent not found with ID: {agent_id}")
        return agent

    @staticmethod
    def _test_failure(status_code: int, error: str, error_type: str, agent_id: str) -> A2ATestOutcome:
        """Build a failure outcome whose envelope is validated through ``A2ATestError``.

        Args:
            status_code: HTTP status of the outcome.
            error: Message returned to the caller.
            error_type: One of the ``A2ATestError.error_type`` values.
            agent_id: ID of the tested agent.

        Returns:
            A2ATestOutcome: Outcome carrying the validated failure envelope.
        """
        envelope = A2ATestError(error=error, error_type=error_type, agent_id=agent_id)  # type: ignore[arg-type]
        return A2ATestOutcome(status_code, envelope.model_dump())

    async def test_agent(
        self,
        db: Session,
        agent_id: str,
        *,
        query: Optional[str] = None,
        interaction_type: str = DEFAULT_A2A_TEST_INTERACTION_TYPE,
        user_email: Optional[str] = None,
        user_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        include_agent_error_detail: bool = False,
        hop_count: int = 0,
        bearer_token: Optional[str] = None,
        content_type: Optional[str] = None,
        request_headers: Optional[Dict[str, str]] = None,
    ) -> A2ATestOutcome:
        """Invoke an A2A agent with a test message and classify the outcome.

        Missing and inaccessible agents both classify as ``not_found`` so agent existence does not leak.
        The 404 and 502 responses carry fixed messages unless ``include_agent_error_detail`` is true. The service always logs the exception detail.

        Args:
            db: Database session.
            agent_id: Agent ID.
            query: Test message. Falls back to ``DEFAULT_A2A_TEST_MESSAGE`` when empty.
            interaction_type: Interaction source recorded for the invocation.
            user_email: Email used for visibility checks. None with ``token_teams`` None means admin bypass.
            user_id: Identity recorded for the invocation.
            token_teams: Teams from the token. None means admin bypass, [] means public-only.
            include_agent_error_detail: Return the exception text in the 404 and 502 responses. The Admin UI sets this so operators see the cause.
            hop_count: Federation hop counter from the inbound request.
            bearer_token: Bearer token to forward for cross-gateway calls.
            content_type: Content-Type of the inbound request.
            request_headers: Inbound request headers for passthrough and plugin context.

        Returns:
            A2ATestOutcome: HTTP status and response envelope.
        """
        log_agent_id = SecurityValidator.sanitize_log_message(agent_id)
        try:
            agent = await self._load_accessible_agent(db, agent_id, user_email, token_teams)
            message = query or DEFAULT_A2A_TEST_MESSAGE
            if agent.agent_type in ["generic", "jsonrpc"] or agent.endpoint_url.endswith("/"):
                test_params: Dict[str, Any] = {"query": message}
            else:
                test_params = {"query": message, "message": message, "test": True, "timestamp": int(time.time())}

            result = await self.invoke_agent(
                db,
                agent.name,
                test_params,
                interaction_type,
                agent_id=agent.id,
                user_email=user_email,
                user_id=user_id,
                token_teams=token_teams,
                hop_count=hop_count,
                bearer_token=bearer_token,
                content_type=content_type,
                request_headers=request_headers,
            )
            return A2ATestOutcome(200, {"success": True, "result": result, "agent_name": agent.name, "test_timestamp": time.time()})
        except A2AAgentNotFoundError as e:
            logger.warning("A2A agent not found or access denied for %s: %s", log_agent_id, SecurityValidator.sanitize_log_message(str(e)))
            return self._test_failure(404, str(e) if include_agent_error_detail else A2A_TEST_NOT_FOUND_MESSAGE, "not_found", agent_id)
        except A2AAgentDisabledError as e:
            logger.warning("A2A agent %s is disabled: %s", log_agent_id, SecurityValidator.sanitize_log_message(str(e)))
            if include_agent_error_detail:
                return self._test_failure(502, str(e), "agent_error", agent_id)
            return self._test_failure(502, A2A_TEST_AGENT_DISABLED_MESSAGE, "agent_disabled", agent_id)
        except A2AAgentError as e:
            logger.error("A2A agent error for %s: %s", log_agent_id, SecurityValidator.sanitize_log_message(str(e)))
            return self._test_failure(502, str(e) if include_agent_error_detail else A2A_TEST_AGENT_ERROR_MESSAGE, "agent_error", agent_id)
        except ValidationError as e:
            logger.warning("Validation error testing A2A agent %s: %s", log_agent_id, SecurityValidator.sanitize_log_message(str(e)))
            return self._test_failure(422, ErrorFormatter.format_validation_error(e)["message"], "validation_error", agent_id)
        except Exception as e:
            logger.error("Unexpected error testing A2A agent %s: %s", log_agent_id, SecurityValidator.sanitize_log_message(str(e)))
            return self._test_failure(500, unexpected_error_detail(e), "internal_error", agent_id)

    async def invoke_agent(
        self,
        db: Session,
        agent_name: str,
        parameters: Dict[str, Any],
        interaction_type: str = "query",
        *,
        agent_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        hop_count: int = 0,
        bearer_token: Optional[str] = None,
        content_type: Optional[str] = None,
        request_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Invoke an A2A agent by name or ID (UUID/UAID).

        Args:
            db: Database session.
            agent_name: Name of the agent to invoke.
            parameters: Parameters for the interaction.
            interaction_type: Type of interaction.
            agent_id: Optional agent ID (UUID or UAID format). If provided, takes precedence over agent_name.
            user_id: Identifier of the user initiating the call.
            user_email: Email of the user initiating the call.
            token_teams: Teams from JWT token. None with user_email=None = anonymous admin bypass (public+team only);
                         None with user_email set = DB admin check (public+team+own-private);
                         [] = public-only; [...] = team-scoped access.
            hop_count: Federation hop counter from the inbound
                `X-Contextforge-UAID-Hop` header. Calls at or above
                `settings.uaid_max_federation_hops` are rejected to break
                UAID cross-gateway loops (A->B->A and self-referential
                `endpoint_url`). Outbound calls stamp `hop_count + 1`.
            bearer_token: Bearer token to forward for RBAC enforcement in cross-gateway calls.
            content_type: Content-Type of the inbound request (for plugin context).
            request_headers: Inbound request headers (for plugin context in PRE_INVOKE hook).

        Returns:
            Agent response.

        Raises:
            A2AAgentNotFoundError: If the agent is not found or user lacks access.
            A2AAgentError: If the agent is disabled or invocation fails.
            A2ATaskOwnerError: If the agent reply names a task that another caller created and the caller does not manage the agent.
        """
        # Use agent_id if provided, otherwise use agent_name
        identifier = agent_id if agent_id else agent_name
        is_name_lookup = bool(not agent_id and agent_name)

        # ═══════════════════════════════════════════════════════════════════════════
        # FEDERATION LOOP GUARD
        # ═══════════════════════════════════════════════════════════════════════════
        # Every outbound cross-gateway invocation stamps
        # `X-Contextforge-UAID-Hop: N+1` on its request headers.  The entry
        # handler reads the header and forwards the integer here.  If we've
        # already traversed `uaid_max_federation_hops` hops, refuse.  This
        # check catches BOTH:
        #   (a) A→B→A style federation ping-pong (nativeId of a missing
        #       UAID points back at a peer that doesn't own it), and
        #   (b) self-referential `endpoint_url` loops where a locally-
        #       registered agent's endpoint routes right back into this
        #       handler.  A binary "is-federated" marker would miss (b)
        #       because the UAID still resolves locally on every hop.
        max_hops = settings.uaid_max_federation_hops
        if hop_count >= max_hops:
            logger.warning(
                "UAID federation hop limit reached: hop_count=%d >= max=%d for identifier %r",
                hop_count,
                max_hops,
                identifier,
            )
            raise A2AAgentNotFoundError(f"A2A Agent not found (federation hop limit reached): {identifier}")

        # ═══════════════════════════════════════════════════════════════════════════
        # UAID HANDLING: Check if identifier is UAID format
        # ═══════════════════════════════════════════════════════════════════════════
        # First-Party
        from mcpgateway.utils.uaid import is_uaid  # pylint: disable=import-outside-toplevel

        if is_uaid(identifier):
            # Try local lookup first (by id or uaid column)
            agent_row = db.execute(select(DbA2AAgent.id).where((DbA2AAgent.id == identifier) | (DbA2AAgent.uaid == identifier))).scalar_one_or_none()

            if not agent_row:
                # Not found locally — attempt cross-gateway routing.
                # Hop-count enforcement above already rejected requests
                # that came in at the limit, so this path is safe.
                logger.info("UAID agent not found locally, attempting cross-gateway routing: %r", identifier)
                return await self._invoke_remote_agent(
                    uaid=identifier,
                    parameters=parameters,
                    interaction_type=interaction_type,
                    user_id=user_id,
                    user_email=user_email,
                    token_teams=token_teams,
                    hop_count=hop_count,
                    bearer_token=bearer_token,
                )

            # Found locally - continue with normal invocation
            identifier = agent_row  # Use the actual ID for lookup
            is_name_lookup = False

        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 1: Acquire a short row lock to read `enabled` + `auth_value`,
        # then release the lock before performing the external HTTP call.
        # This avoids TOCTOU for the critical checks while not holding DB
        # connections during the potentially slow HTTP request.
        # ═══════════════════════════════════════════════════════════════════════════

        # Lookup the agent id, then lock the row by id using get_for_update
        if is_name_lookup:
            agent_row = db.execute(select(DbA2AAgent.id).where(DbA2AAgent.name == identifier)).scalar_one_or_none()  # pylint: disable=comparison-with-callable
            if not agent_row:
                raise A2AAgentNotFoundError(f"A2A Agent not found with name: {identifier}")

            # DB transaction lifecycle: get_for_update() acquires row lock within
            # request-scoped session (Depends(get_db)). Lock released on commit/rollback
            # at request completion. No explicit commit needed (read-only).
            agent = get_for_update(db, DbA2AAgent, agent_row)
            if not agent:
                raise A2AAgentNotFoundError(f"A2A Agent not found with name: {identifier}")
        else:
            agent_row = identifier
            agent = get_for_update(db, DbA2AAgent, agent_row)
            if not agent:
                raise A2AAgentNotFoundError(f"A2A Agent not found: {identifier}")

        # Use agent name for logging throughout
        agent_name = agent.name

        # ═══════════════════════════════════════════════════════════════════════════
        # SECURITY: Check visibility/team access WHILE ROW IS LOCKED
        # Return 404 (not 403) to avoid leaking existence of private agents
        # ═══════════════════════════════════════════════════════════════════════════
        if not await self._check_agent_access(db, agent, user_email, token_teams):
            if is_name_lookup:
                raise A2AAgentNotFoundError(f"A2A Agent not found with name: {identifier}")
            raise A2AAgentNotFoundError(f"A2A Agent not found: {identifier}")

        if not agent.enabled:
            raise A2AAgentDisabledError(f"A2A Agent '{agent_name}' is disabled")

        # Extract all needed data to local variables before releasing DB connection
        agent_id = agent.id
        agent_endpoint_url = agent.endpoint_url
        agent_type = agent.agent_type
        agent_protocol_binding = getattr(agent, "protocol_binding", None)
        agent_protocol_version = agent.protocol_version
        agent_auth_type = agent.auth_type
        agent_auth_value = agent.auth_value
        agent_auth_query_params = agent.auth_query_params
        agent_uaid = getattr(agent, "uaid", None)
        agent_uaid_native_id = getattr(agent, "uaid_native_id", None)
        agent_team_id = agent.team_id
        agent_visibility = agent.visibility
        agent_enabled = agent.enabled
        agent_tags = getattr(agent, "tags", [])
        agent_oauth_config = getattr(agent, "oauth_config", None)
        agent_passthrough_headers = getattr(agent, "passthrough_headers", None)

        # SECURITY: Split header flows for plugin hooks vs downstream agent
        # Plugin hooks ALWAYS receive sanitized headers (prevents credential leaks)
        # Downstream headers respect the ENABLE_SENSITIVE_HEADER_PASSTHROUGH flag
        plugin_headers, downstream_headers = self._prepare_header_flows(request_headers, agent_passthrough_headers)

        # SECURITY AUDIT: Record metrics for downstream header forwarding (Issue #3621 Phase 1)
        # Counter metric enables alerting/aggregation without log volume explosion.
        # Startup warning (setup_passthrough_headers) provides one-time visibility.
        if downstream_headers and settings.observability_enabled:
            try:
                obs_service = ObservabilityService()
                # Record counter metric with attributes for aggregation/filtering
                obs_service.record_metric(
                    name="a2a.downstream_headers.forwarded",
                    value=len(downstream_headers),
                    metric_type="counter",
                    unit="count",
                    resource_type="a2a_agent",
                    resource_id=agent_id,
                    attributes={
                        "agent_name": agent_name,
                        "agent_id": agent_id,
                        "user_email": user_email or "anonymous",
                        "sensitive_passthrough_enabled": settings.enable_sensitive_header_passthrough,
                    },
                )
            except Exception as metric_error:  # pragma: no cover
                # Best-effort metric recording - don't fail request on metric errors
                logger.debug("Failed to record downstream headers metric: %s", metric_error)

        # ═══════════════════════════════════════════════════════════════════════════
        # SECURITY: Validate UAID endpoint domain before invocation
        # ═══════════════════════════════════════════════════════════════════════════
        # For locally-registered agents with UAID (cross-gateway capable agents),
        # validate that the endpoint domain is in the allowlist BEFORE making the
        # HTTP call. This prevents SSRF via locally-registered agents pointing to
        # unauthorized external/internal endpoints.
        #
        # We validate BOTH uaid_native_id (the canonical endpoint from UAID) AND
        # endpoint_url (the actual HTTP target). If they diverge (e.g., attacker
        # updates endpoint_url after creation), both must be authorized.
        if agent_uaid:
            try:
                if agent_uaid_native_id:
                    _validate_uaid_endpoint_domain(agent_uaid_native_id, operation_context="invocation")
                # Always validate the actual HTTP target (endpoint_url) for UAID agents
                # to prevent endpoint_url divergence attacks
                if agent_endpoint_url:
                    _validate_uaid_endpoint_domain(agent_endpoint_url, operation_context="invocation")
            except ValueError as e:
                # Convert validation error to A2AAgentError for consistent error handling
                raise A2AAgentError(f"Agent '{agent_name}' invocation blocked: {unexpected_error_detail(e)}") from e

        # ═══════════════════════════════════════════════════════════════════════════
        # CRITICAL: Release DB connection back to pool BEFORE making HTTP calls
        # This prevents connection pool exhaustion during slow upstream requests.
        # ═══════════════════════════════════════════════════════════════════════════
        db.commit()  # End read-only transaction cleanly (commit not rollback to avoid inflating rollback stats)
        db.close()

        start_time = datetime.now(timezone.utc)
        success = False
        error_message = None
        reachable_observation: Optional[bool] = None
        observed_at: Optional[datetime] = None
        response = None

        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 2: Make HTTP call (no DB connection held)
        # ═══════════════════════════════════════════════════════════════════════════

        # First-Party
        from mcpgateway.utils.url_auth import sanitize_exception_message  # pylint: disable=import-outside-toplevel

        correlation_id = get_correlation_id()
        oauth_headers = await resolve_a2a_agent_oauth_headers(agent_id, agent_name, agent_endpoint_url, agent_auth_type, agent_oauth_config)

        try:
            prepared = prepare_a2a_invocation(
                agent_type=agent_type,
                endpoint_url=agent_endpoint_url,
                protocol_version=agent_protocol_version,
                parameters=parameters,
                interaction_type=interaction_type,
                auth_type=agent_auth_type,
                auth_value=agent_auth_value,
                auth_query_params=agent_auth_query_params,
                oauth_headers=oauth_headers,
                base_headers=downstream_headers,
                correlation_id=correlation_id,
                protocol_binding=agent_protocol_binding,
            )
        except Exception as e:
            if agent_auth_type in ("basic", "bearer", "authheaders") and agent_auth_value:
                raise A2AAgentError(f"Failed to decrypt authentication for agent '{agent_name}': {unexpected_error_detail(e)}") from e
            if agent_auth_type == "query_param" and agent_auth_query_params:
                raise A2AAgentError(f"Failed to decrypt query_param authentication for agent '{agent_name}': {unexpected_error_detail(e)}") from e
            raise A2AAgentError(f"Failed to prepare A2A invocation for agent '{agent_name}': {unexpected_error_detail(e)}") from e

        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 2b: Plugin context setup and PRE_INVOKE hook
        # ═══════════════════════════════════════════════════════════════════════════
        # Third-Party
        from cpex.framework import (
            AgentHookType,
            AgentPreInvokePayload,
            GlobalContext,
            HttpHeaderPayload,
            PluginViolationError,
        )

        # First-Party
        from mcpgateway.plugins.gateway_plugin_manager import make_agent_context_id, make_context_id  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import A2A_AGENT_METADATA, PydanticA2AAgent  # pylint: disable=import-outside-toplevel

        agent_context_id = make_agent_context_id(str(agent_team_id), agent_name) if agent_team_id else agent_id
        plugin_manager = await self._get_plugin_manager(agent_context_id)
        context_table: Dict[str, Any] = {}
        plugin_returned_headers: Optional[Dict[str, str]] = None

        # Build GlobalContext for plugin hooks
        global_context = GlobalContext(
            request_id=correlation_id or "",
            server_id=make_context_id(str(agent_team_id), agent_name) if agent_team_id else agent_id,
            tenant_id=agent_team_id if agent_team_id and isinstance(agent_team_id, str) else None,
            user=user_email,
        )

        if plugin_manager:
            try:
                agent_metadata = PydanticA2AAgent(
                    id=agent_id,
                    name=agent_name,
                    team_id=agent_team_id,
                    visibility=agent_visibility,
                    enabled=agent_enabled,
                    tags=agent_tags or [],
                    oauth_config=agent_oauth_config,
                    passthrough_headers=agent_passthrough_headers,
                    auth_type=agent_auth_type,
                    endpoint_url=agent_endpoint_url,
                )
                if content_type:
                    agent_metadata.content_type = content_type
                global_context.metadata[A2A_AGENT_METADATA] = agent_metadata
            except Exception as e:
                logger.warning("Failed to build A2A agent metadata for plugins: %s", e)

        # Fire pre-invoke hook — can modify parameters, headers, and agent metadata
        if plugin_manager and plugin_manager.has_hooks_for(AgentHookType.AGENT_PRE_INVOKE):
            try:
                pre_result, context_table = await plugin_manager.invoke_hook(
                    AgentHookType.AGENT_PRE_INVOKE,
                    payload=AgentPreInvokePayload(
                        agent_id=agent_id,
                        messages=[{"role": "user", "content": parameters}] if parameters else [],
                        headers=HttpHeaderPayload(root=plugin_headers),
                        parameters=parameters if isinstance(parameters, dict) else {},
                    ),
                    global_context=global_context,
                    local_contexts=context_table,
                    violations_as_exceptions=True,
                    extensions=build_request_extensions(),
                )
                record_plugin_metrics(current_trace_id.get(), pre_result.metadata)
                if pre_result.modified_payload:
                    if pre_result.modified_payload.parameters is not None:
                        parameters = pre_result.modified_payload.parameters
                    if pre_result.modified_payload.headers is not None:
                        plugin_returned = pre_result.modified_payload.headers.model_dump()
                        plugin_returned_headers = {str(key): str(value) for key, value in plugin_returned.items()}
            except PluginViolationError as e:
                logger.error("Plugin RBAC violation for A2A agent %s: %s", agent_id, e)
                raise A2AAgentError(f"Plugin RBAC violation: {unexpected_error_detail(e)}") from e
            except Exception as e:
                logger.error("Pre-invoke plugin error for A2A agent %s: %s", agent_id, e)
                raise A2AAgentError(f"Pre-invoke plugin error: {unexpected_error_detail(e)}") from e

        if plugin_returned_headers is not None:
            prepared.headers.clear()
            prepared.headers.update(
                resolve_a2a_headers(
                    caller_headers=prepared.caller_headers,
                    configured_headers=prepared.configured_headers,
                    plugin_input_headers=plugin_headers,
                    plugin_output_headers=plugin_returned_headers,
                    uses_jsonrpc=prepared.uses_jsonrpc,
                    protocol_version_header=prepared.protocol_version_header,
                    correlation_id=prepared.correlation_id,
                )
            )

        # Defense in depth: strip X-Vault-Tokens (case-insensitive) from outbound
        # headers. The Vault plugin removes this header when it processes the token,
        # but stripping unconditionally prevents leakage when the plugin is disabled,
        # errors in permissive mode, or the header is mistakenly in passthrough_headers.
        for existing_key in [hk for hk in prepared.headers if hk.lower() == "x-vault-tokens"]:
            del prepared.headers[existing_key]

        span_attributes = {
            "a2a.agent.name": agent_name,
            "a2a.agent.id": str(agent_id),
            "a2a.agent.url": prepared.sanitized_endpoint_url,
            "a2a.agent.type": agent_type,
            "a2a.interaction_type": interaction_type,
        }
        if is_input_capture_enabled("a2a.invoke"):
            span_attributes["langfuse.observation.input"] = serialize_trace_payload(parameters or {})

        # Stamp the outbound hop counter when the target is a known CF
        # peer — a locally-registered agent whose `endpoint_url` points
        # back at this gateway (misconfiguration or attack) would
        # otherwise loop without limit; the hop guard at the top of
        # `invoke_agent` catches the re-entry once this header arrives.
        #
        # Stamping responsibility depends on who actually emits the
        # outbound HTTP request:
        #   - Non-delegate (Python emits): stamp N+1 via `stamp_hop`
        #     so the downstream sees the incremented value.
        #   - Delegate to Rust runtime: pass N as-is (the inbound
        #     value).  Rust's `handle_invoke` reads it, re-checks the
        #     guard, and emits N+1 itself.  If Python also stamped,
        #     the counter would advance twice per logical hop and the
        #     guard would trip `max_hops/2` levels deep — breaking
        #     legitimate federation chains.  Stamping is unconditional:
        #     gating on `uaid_allowed_domains` would skip the header on
        #     any gateway reached via a host alias missing from the
        #     allowlist, and that path self-loops without bound.  The
        #     header is a ContextForge-internal marker and is safe for
        #     third-party agents to receive (they ignore it).
        # First-Party
        from mcpgateway.utils import uaid as uaid_utils  # pylint: disable=import-outside-toplevel

        uaid_utils.stamp_hop(prepared.headers, hop_count)

        with create_span("a2a.invoke", span_attributes) as span:
            try:
                prepared = replace(prepared, headers=inject_trace_context_headers(prepared.headers))
                # Log A2A external call start (with sanitized URL to prevent credential leakage)
                call_start_time = datetime.now(timezone.utc)
                structured_logger.log(
                    level="INFO",
                    message=f"A2A external call started: {agent_name}",
                    component="a2a_service",
                    user_id=user_id,
                    user_email=user_email,
                    correlation_id=correlation_id,
                    metadata={
                        "event": "a2a_call_started",
                        "agent_name": agent_name,
                        "agent_id": agent_id,
                        "endpoint_url": prepared.sanitized_endpoint_url,
                        "interaction_type": interaction_type,
                        "protocol_version": agent_protocol_version,
                        "runtime": "python",
                    },
                )

                try:
                    pinned = await prepare_pinned_a2a_invocation(prepared)
                except ValueError as validation_error:
                    error_message = "Outbound A2A URL blocked by URL policy"
                    validation_reason = SecurityValidator.sanitize_log_message(str(validation_error.__cause__ or validation_error))
                    logger.warning(
                        "A2A outbound URL validation failed for agent %s (%s), url=%s, correlation_id=%s: %s",
                        SecurityValidator.sanitize_log_message(agent_name),
                        SecurityValidator.sanitize_log_message(agent_id),
                        prepared.sanitized_endpoint_url,
                        correlation_id,
                        validation_reason,
                    )
                    raise A2AAgentError(error_message) from validation_error

                # Make HTTP request to the agent endpoint using an isolated SSRF-sensitive client.
                try:
                    async with get_isolated_http_client(follow_redirects=False) as client:
                        http_response = await client.post(pinned.endpoint_url, json=prepared.request_data, headers=pinned.headers, extensions=pinned.extensions)
                except Exception as post_error:
                    reachable_observation = observation_for(post_error)
                    observed_at = datetime.now(timezone.utc)
                    raise
                reachable_observation = observation_for()
                observed_at = datetime.now(timezone.utc)
                status_code = http_response.status_code
                response_json = http_response.json() if status_code == 200 else None
                response_text = http_response.text

                call_duration_ms = (datetime.now(timezone.utc) - call_start_time).total_seconds() * 1000

                if status_code == 200:
                    response = response_json if response_json is not None else {"response": response_text}
                    jsonrpc_error = jsonrpc_error_message(response)
                    if jsonrpc_error is not None:
                        success = False
                        error_message = sanitize_exception_message(jsonrpc_error, prepared.sensitive_query_param_names)[: settings.rest_response_text_max_length]
                    else:
                        success = True
                    if span and is_output_capture_enabled("a2a.invoke"):
                        set_span_attribute(span, "langfuse.observation.output", serialize_trace_payload(response))

                    # Persist task state so GetTask/ListTasks/CancelTask have data.
                    # The response may contain a task object (with id/status) or a
                    # JSON-RPC result wrapping one.
                    try:
                        task_data = response
                        if isinstance(task_data, dict) and "result" in task_data:
                            task_data = task_data["result"]
                        if isinstance(task_data, dict):
                            resp_task_id = task_data.get("id") or task_data.get("task_id")
                            resp_state = None
                            if isinstance(task_data.get("status"), dict):
                                resp_state = task_data["status"].get("state")
                            elif isinstance(task_data.get("state"), str):
                                resp_state = task_data["state"]
                            if resp_task_id and resp_state:
                                await self.upsert_task(
                                    db,
                                    agent_id,
                                    str(resp_task_id),
                                    resp_state,
                                    context_id=task_data.get("contextId"),
                                    latest_message=task_data.get("status", {}).get("message") if isinstance(task_data.get("status"), dict) else None,
                                    owner_email=user_email,
                                    token_teams=token_teams,
                                    create=_request_may_create_task(parameters),
                                    payload={"history": task_data.get("history"), "artifacts": task_data.get("artifacts")} if task_data.get("history") or task_data.get("artifacts") else None,
                                )
                            else:
                                logger.info(
                                    "A2A response for agent '%s' lacks extractable task_id or state; task not persisted. Keys: %s",
                                    agent_name,
                                    list(task_data.keys()),
                                )
                    except A2ATaskOwnerError as owner_error:
                        db.rollback()
                        # The agent ran, but the gateway refuses the reply. Record the call as a failure.
                        success = False
                        error_message = str(owner_error)
                        raise
                    except Exception:
                        # Rollback the failed persistence attempt; if rollback
                        # itself fails, mark the connection invalid so the
                        # pool discards it (matches main.py pattern).  A silent
                        # rollback failure here has caused ``task stuck in
                        # working`` with no operator-visible signal.
                        try:
                            db.rollback()
                        except Exception:
                            logger.error("Rollback failed after task persistence error for agent '%s'", agent_name, exc_info=True)
                            try:
                                db.invalidate()
                            except Exception:
                                logger.error("db.invalidate() also failed after rollback error for agent '%s'", agent_name, exc_info=True)
                        logger.warning("Failed to persist task state for agent '%s': task_id=%s", agent_name, locals().get("resp_task_id"), exc_info=True)

                    # Log successful A2A call
                    structured_logger.log(
                        level="INFO",
                        message=f"A2A external call completed: {agent_name}",
                        component="a2a_service",
                        user_id=user_id,
                        user_email=user_email,
                        correlation_id=correlation_id,
                        duration_ms=call_duration_ms,
                        metadata={"event": "a2a_call_completed", "agent_name": agent_name, "agent_id": agent_id, "status_code": status_code, "success": success},
                    )

                else:
                    # Sanitize error message to prevent URL secrets from leaking in logs
                    raw_error = f"HTTP {status_code}: {response_text}"
                    error_message = sanitize_exception_message(raw_error, prepared.sensitive_query_param_names)

                    # Log failed A2A call
                    structured_logger.log(
                        level="ERROR",
                        message=f"A2A external call failed: {agent_name}",
                        component="a2a_service",
                        user_id=user_id,
                        user_email=user_email,
                        correlation_id=correlation_id,
                        duration_ms=call_duration_ms,
                        error_details={"error_type": "A2AHTTPError", "error_message": error_message},
                        metadata={"event": "a2a_call_failed", "agent_name": agent_name, "agent_id": agent_id, "status_code": status_code},
                    )
                    raise A2AAgentError(error_message)

            except A2AAgentError:
                # Re-raise A2AAgentError without wrapping
                if span and error_message:
                    set_span_error(span, error_message)
                raise
            except Exception as e:
                # Sanitize error message to prevent URL secrets from leaking in logs
                error_message = sanitize_exception_message(str(e), prepared.sensitive_query_param_names)
                logger.error("Failed to invoke A2A agent '%s': %s", agent_name, error_message)
                if span:
                    set_span_error(span, error_message)
                raise A2AAgentError(f"Failed to invoke A2A agent: {error_message}")

            finally:
                # ═══════════════════════════════════════════════════════════════════════════
                # PHASE 3: Post-invoke plugin hook (non-blocking, errors do not fail request)
                # ═══════════════════════════════════════════════════════════════════════════
                if plugin_manager and plugin_manager.has_hooks_for(AgentHookType.AGENT_POST_INVOKE):
                    try:
                        # Third-Party
                        from cpex.framework import AgentPostInvokePayload  # pylint: disable=import-outside-toplevel

                        post_result, _ = await plugin_manager.invoke_hook(
                            AgentHookType.AGENT_POST_INVOKE,
                            payload=AgentPostInvokePayload(
                                agent_id=agent_id,
                                messages=[{"role": "assistant", "content": response}] if response and isinstance(response, dict) else [],
                                tool_calls=None,
                            ),
                            global_context=global_context,
                            local_contexts=context_table,
                            violations_as_exceptions=False,
                            extensions=build_request_extensions(),
                        )
                        record_plugin_metrics(current_trace_id.get(), post_result.metadata if post_result else None)
                        if post_result and post_result.retry_delay_ms > 0:
                            logger.info(
                                "Plugin requested retry for A2A agent %s after %sms",
                                agent_id,
                                post_result.retry_delay_ms,
                            )
                    except Exception as e:
                        logger.warning("Post-invoke plugin error for A2A agent %s: %s", agent_id, e)

                # ═══════════════════════════════════════════════════════════════════════════
                # PHASE 4: Record metrics via buffered service (batches writes for performance)
                # ═══════════════════════════════════════════════════════════════════════════
                end_time = datetime.now(timezone.utc)
                response_time = (end_time - start_time).total_seconds()

                try:
                    # First-Party
                    from mcpgateway.services.metrics_buffer_service import get_metrics_buffer_service  # pylint: disable=import-outside-toplevel

                    metrics_buffer = get_metrics_buffer_service()
                    metrics_buffer.record_a2a_agent_metric_with_duration(
                        a2a_agent_id=agent_id,
                        response_time=response_time,
                        success=success,
                        interaction_type=interaction_type,
                        error_message=error_message,
                    )
                except Exception as metrics_error:
                    logger.warning("Failed to record A2A metrics for '%s': %s", agent_name, metrics_error)

                # Update last interaction timestamp (quick separate write)
                try:
                    with fresh_db_session() as ts_db:
                        # Reacquire short lock and re-check enabled before writing
                        db_agent = get_for_update(ts_db, DbA2AAgent, agent_id)
                        if db_agent and getattr(db_agent, "enabled", False):
                            db_agent.last_interaction = end_time
                            apply_observation(db_agent, reachable_observation, observed_at)
                            ts_db.commit()
                except Exception as ts_error:
                    logger.warning("Failed to update last_interaction for '%s': %s", agent_name, ts_error)
                if span:
                    set_span_attribute(span, "success", success)
                    set_span_attribute(span, "duration.ms", response_time * 1000)

        return response or {"error": error_message}

    async def _invoke_remote_agent(
        self,
        uaid: str,
        parameters: Dict[str, Any],
        interaction_type: str = "query",
        *,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,  # pylint: disable=unused-argument
        hop_count: int = 0,
        bearer_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Invoke agent on remote gateway via UAID cross-gateway routing.

        Args:
            uaid: Universal Agent ID with embedded routing metadata
            parameters: Parameters for the interaction
            interaction_type: Type of interaction
            user_id: Identifier of the user initiating the call
            user_email: Email of the user initiating the call
            token_teams: Teams from JWT token
            hop_count: Current federation hop depth (from the inbound
                `X-Contextforge-UAID-Hop` header). The outbound request
                stamps `hop_count + 1` so the receiving gateway can
                enforce `uaid_max_federation_hops`.
            bearer_token: Bearer token to forward for RBAC enforcement on remote gateway

        Returns:
            Agent response from remote gateway

        Raises:
            A2AAgentError: If routing fails or remote invocation fails
            ValueError: If UAID parsing fails or endpoint not allowed
        """
        # First-Party
        from mcpgateway.utils.uaid import extract_routing_info  # pylint: disable=import-outside-toplevel

        try:
            routing = extract_routing_info(uaid)
            protocol = routing["protocol"]
            endpoint = routing["endpoint"]
            registry = routing.get("registry")

            logger.info("Cross-gateway routing: %r -> %s://%s", uaid, protocol, endpoint)

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY WARNING: Log cross-gateway authentication model on first call
            # ═══════════════════════════════════════════════════════════════════════════
            global _cross_gateway_auth_warning_logged  # pylint: disable=global-statement
            if not _cross_gateway_auth_warning_logged:
                logger.warning(
                    "⚠️  SECURITY: First cross-gateway UAID call detected. "
                    "Cross-gateway routing forwards bearer tokens when available for RBAC enforcement on remote gateways. "
                    "Both gateways must trust the same JWT issuer (shared JWT_SECRET_KEY or federated SSO). "
                    "Calls without bearer tokens will be unauthenticated on the remote gateway. "
                    "Ensure target gateways enforce AUTH_REQUIRED=true and configure UAID_ALLOWED_DOMAINS "
                    "to restrict routing to trusted domains only. "
                    "See documentation: docs/security/uaid-cross-gateway-auth.md for security model details."
                )
                _cross_gateway_auth_warning_logged = True

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY: SSRF Protection - Validate endpoint before URL construction
            # ═══════════════════════════════════════════════════════════════════════════
            # Reject endpoints with SSRF attack vectors:
            # 1. Protocol prefixes (file://, gopher://, etc.)
            # 2. User-info bypass (evil@127.0.0.1)
            # 3. Path injection (example.com/path)
            # 4. Port injection is allowed for legitimate use cases (gateway.example.com:8443)

            if "://" in endpoint:
                raise PublicValidationError(f"Cross-gateway routing to {endpoint!r} rejected: endpoint cannot contain protocol prefix (SSRF protection)")

            if "@" in endpoint:
                raise PublicValidationError(f"Cross-gateway routing to {endpoint!r} rejected: endpoint cannot contain @ character (SSRF protection)")

            # Parse to check for path components (after first slash)
            # Valid: "gateway.example.com", "gateway.example.com:8443"
            # Invalid: "gateway.example.com/path", "127.0.0.1/admin"
            # Also reject `?` and `#` — those would smuggle query/fragment
            # data into the constructed URL path and let an attacker
            # attach arbitrary params to the downstream `/a2a/{uaid}/invoke`
            # call.  The Rust parser already rejects the same characters
            # in `uaid::resolve_routing`; mirror that here.
            if "/" in endpoint or "?" in endpoint or "#" in endpoint:
                raise PublicValidationError(f"Cross-gateway routing to {endpoint!r} rejected: endpoint cannot contain path/query/fragment components (SSRF protection)")

            # Validate it's a valid hostname/IP by attempting to parse as URL
            # This catches malformed hostnames like "not..valid..hostname"
            try:
                parsed = urlparse(f"https://{endpoint}/test")
                if not parsed.netloc:
                    raise PublicValidationError("Empty netloc")
            except Exception as parse_error:
                raise PublicValidationError(f"Cross-gateway routing to {endpoint!r} rejected: invalid hostname format ({parse_error})")

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY: Fail-closed domain allowlist enforcement
            # ═══════════════════════════════════════════════════════════════════════════
            # Validate endpoint against UAID_ALLOWED_DOMAINS using centralized validation
            # This enforces fail-closed security and respects UAID_ALLOW_ALL_DOMAINS bypass flag
            _validate_uaid_endpoint_domain(endpoint, operation_context="cross-gateway routing")

            # Construct URL based on protocol (endpoint is now validated).
            # ContextForge-to-ContextForge federation: target the receiving
            # gateway's existing public invoke route so the UAID is routed
            # through the same `is_uaid()` branch on the other side.
            #
            # URL-encode the UAID before embedding it in the path so a
            # malformed identifier containing `/`, `?`, or `#` cannot
            # smuggle extra path segments or query/fragment data. The
            # parser already validates structure; this is defence in depth.
            #
            # Use HTTP for localhost/127.0.0.1 endpoints (development/testing),
            # HTTPS for all other endpoints (production security default).
            # Extract host for scheme selection, handling bracketed IPv6
            if endpoint.startswith("["):
                scheme_host = endpoint.split("]:")[0] + "]" if "]:" in endpoint else endpoint
            else:
                scheme_host = endpoint.split(":")[0]
            scheme = "http" if scheme_host in ("localhost", "127.0.0.1", "::1", "[::1]") else "https"

            if protocol == "a2a":
                # Use the body-based /a2a/invoke endpoint to avoid path parameter issues with UAIDs containing forward slashes
                url = f"{scheme}://{endpoint}/a2a/invoke"
            elif protocol == "mcp":
                url = f"{scheme}://{endpoint}/mcp/tools/call"
            else:
                raise PublicValidationError(f"Unsupported protocol in UAID: {protocol}")

            # Prepare request payload — for A2A, pass agent_id in body instead of URL path
            # to support UAIDs containing forward slashes (e.g., in nativeId component)
            request_data = {
                "agent_id": uaid,
                "parameters": parameters,
                "interaction_type": interaction_type,
            }

            # Stamp the outbound hop count so the receiving gateway can
            # enforce `uaid_max_federation_hops` and break recursion —
            # covers both A→B→A pingpong and self-referential
            # `endpoint_url` loops.  Uses the shared `stamp_hop` helper
            # so Python and Rust agree on header name and overflow
            # semantics.
            # First-Party
            from mcpgateway.utils import uaid as uaid_utils  # pylint: disable=import-outside-toplevel

            headers = {"Content-Type": "application/json"}
            uaid_utils.stamp_hop(headers, hop_count)

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY: Bearer token forwarding for cross-gateway RBAC enforcement
            # ═══════════════════════════════════════════════════════════════════════════
            # Forward JWT bearer tokens to remote gateway for RBAC enforcement.
            # Local opaque tokens (cf_sess_*, cf_pat_*) are NOT forwarded because
            # remote gateways cannot validate them.
            # If no token is available, request proceeds without Authorization header
            # (remote gateway's AUTH_REQUIRED setting determines whether to accept).
            #
            # Security Considerations:
            #   1. Token Trust: Forwarding assumes mutual trust between gateways.
            #      Only route to domains in UAID_ALLOWED_DOMAINS.
            #
            #   2. Token Validation: Remote gateway MUST validate token signature
            #      using shared JWT_SECRET_KEY or via JWKS endpoint.
            #
            #   3. Audit Trail: X-Contextforge-Source-* headers enable tracing
            #      cross-gateway call chains for security investigations.
            #
            #   4. Token Lifecycle: Forwarded token retains original expiry.
            #      If token expires mid-flight, remote gateway should reject.
            #
            # Future Enhancements:
            #   - Mutual TLS authentication (gateway certificates)
            #   - Token exchange protocol (gateway-specific tokens)
            #   - Trusted gateway registry with signature verification
            # ═══════════════════════════════════════════════════════════════════════════
            # Only forward JWT-shaped tokens; reject local opaque tokens
            if bearer_token and not _is_jwt_token(bearer_token):
                logger.info(
                    "Non-JWT token detected for cross-gateway call to %s. Not forwarding local opaque token. Remote gateway will receive unauthenticated request.",
                    uaid,
                )
                bearer_token = None

            if bearer_token and settings.uaid_forward_auth:
                headers["Authorization"] = f"Bearer {bearer_token}"
                # Add audit headers for tracing cross-gateway calls
                gateway_id = getattr(settings, "gateway_id", "unknown")
                headers["X-Contextforge-Source-Gateway"] = gateway_id
                # Include user email for audit trail (never include token in non-auth headers)
                if user_email:
                    headers["X-Contextforge-Source-User"] = user_email
            elif bearer_token and not settings.uaid_forward_auth:
                logger.info(
                    "UAID_FORWARD_AUTH disabled: not forwarding bearer token for cross-gateway call to %s. Remote gateway will receive unauthenticated request.",
                    uaid,
                )
            else:
                logger.warning(
                    "Cross-gateway call without bearer token: %s. Remote gateway will receive unauthenticated request. RBAC enforcement depends on remote gateway's AUTH_REQUIRED setting.",
                    uaid,
                )

            # Add correlation ID for distributed tracing
            correlation_id = get_correlation_id()
            if correlation_id:
                headers["X-Correlation-ID"] = correlation_id

            # Propagate the active W3C trace context so the receiving gateway
            # continues this trace instead of rooting a detached one. Runs
            # after bearer/hop stamping; the injector only owns the
            # traceparent/tracestate/baggage keys.
            headers = inject_trace_context_headers(headers)

            # Log cross-gateway call start
            call_start_time = datetime.now(timezone.utc)
            structured_logger.log(
                level="INFO",
                message=f"Cross-gateway call started: {uaid!r}",
                component="a2a_service",
                user_id=user_id,
                user_email=user_email,
                correlation_id=correlation_id,
                metadata={
                    "event": "cross_gateway_call_started",
                    "uaid": uaid,
                    "endpoint": endpoint,
                    "protocol": protocol,
                    "registry": registry,
                },
            )

            # Make request
            try:
                pinned_target = await resolve_pinned_target(url, "Cross-gateway URL")
            except ValueError as pin_exc:
                raise A2AAgentError(f"Cross-gateway URL blocked by URL policy: {pin_exc}") from pin_exc

            # An isolated client keeps this pinned request out of the shared pool. httpcore keys pooled
            # connections by origin and ignores sni_hostname, so a pinned IP shared with another hostname
            # would reuse a connection whose certificate was verified for that other name.
            async with get_isolated_http_client(follow_redirects=False) as client:
                http_response = await pinned_target.connect_async(
                    client,
                    "POST",
                    url,
                    json=request_data,
                    headers=headers,
                    timeout=30.0,
                )
            call_duration_ms = (datetime.now(timezone.utc) - call_start_time).total_seconds() * 1000

            # Any 2xx is success.  Restricting to status 200 would
            # spuriously reject legitimate 201/202/204 responses — an
            # A2A agent returning `201 Created` for an accepted task
            # would otherwise hit the failure sink below.
            if 200 <= http_response.status_code < 300:
                # Empty-body 2xx responses (most importantly `204 No
                # Content`, which is spec-forbidden from carrying a body,
                # and any 2xx that legitimately returns `Content-Length: 0`)
                # have nothing to parse.  Calling `.json()` on an empty
                # body raises `JSONDecodeError` and the block below would
                # then treat this as "2xx with unparseable body" — the
                # exact failure the stop-hook caught.  Short-circuit to
                # an empty dict so the call registers as a clean success
                # with no payload.
                if not http_response.content:
                    response = {}
                    structured_logger.log(
                        level="INFO",
                        message=f"Cross-gateway call completed: {uaid!r}",
                        component="a2a_service",
                        user_id=user_id,
                        user_email=user_email,
                        correlation_id=correlation_id,
                        duration_ms=call_duration_ms,
                        metadata={
                            "event": "cross_gateway_call_completed",
                            "uaid": uaid,
                            "endpoint": endpoint,
                            "status_code": http_response.status_code,
                            "success": True,
                            "empty_body": True,
                        },
                    )
                    return response
                # Wrap `.json()` so a 2xx-with-malformed-body lands in
                # the same dual-sink diagnostic block as a non-2xx
                # remote error.  Without this, JSONDecodeError would
                # skip the structured log + body-snippet capture and
                # land at the terse transport-error sink in the outer
                # except, losing operator-useful context (the advertised
                # 2xx status + the bytes that didn't parse).
                try:
                    response = http_response.json()
                except (json.JSONDecodeError, UnicodeDecodeError) as decode_error:
                    # `log_error_message` goes to the STRUCTURED log
                    # payload (operators filter on `error_message`) and
                    # so includes status prose for context.  The
                    # unstructured `logger.error` below passes the RAW
                    # `remote_body_snippet` so its `body=%r` field shape
                    # matches the non-200 sink at line 2358 — log parsers
                    # can key on `body=%r` uniformly across both paths.
                    remote_body_snippet = http_response.text[:2048] if http_response.text else ""
                    log_error_message = f"HTTP {http_response.status_code} but body failed to decode as JSON: {decode_error}"
                    logger.error("Cross-gateway HTTP %d from endpoint=%r uaid=%r body=%r", http_response.status_code, endpoint, uaid, remote_body_snippet)
                    structured_logger.log(
                        level="ERROR",
                        message=f"Cross-gateway call failed: {uaid!r}",
                        component="a2a_service",
                        user_id=user_id,
                        user_email=user_email,
                        correlation_id=correlation_id,
                        duration_ms=call_duration_ms,
                        error_details={"error_type": "CrossGatewayDecodeError", "error_message": log_error_message},
                        metadata={
                            "event": "cross_gateway_call_failed",
                            "uaid": uaid,
                            "endpoint": endpoint,
                            "status_code": http_response.status_code,
                        },
                    )
                    raise A2AAgentError(f"Cross-gateway routing failed: remote returned HTTP {http_response.status_code} with unparseable body") from decode_error

                # Log successful cross-gateway call
                structured_logger.log(
                    level="INFO",
                    message=f"Cross-gateway call completed: {uaid!r}",
                    component="a2a_service",
                    user_id=user_id,
                    user_email=user_email,
                    correlation_id=correlation_id,
                    duration_ms=call_duration_ms,
                    metadata={
                        "event": "cross_gateway_call_completed",
                        "uaid": uaid,
                        "endpoint": endpoint,
                        "status_code": http_response.status_code,
                        "success": True,
                    },
                )

                return response

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY: Authentication and authorization error handling
            # ═══════════════════════════════════════════════════════════════════════════
            # Provide clear diagnostics for authentication/authorization failures
            # to help operators debug cross-gateway JWT trust issues.
            if http_response.status_code == 401:
                remote_body_snippet = http_response.text[:2048] if http_response.text else ""
                logger.error("Cross-gateway authentication failed: HTTP 401 from endpoint=%r uaid=%r body=%r", endpoint, uaid, remote_body_snippet)
                structured_logger.log(
                    level="ERROR",
                    message=f"Cross-gateway authentication failed: {uaid!r}",
                    component="a2a_service",
                    user_id=user_id,
                    user_email=user_email,
                    correlation_id=correlation_id,
                    duration_ms=call_duration_ms,
                    error_details={"error_type": "CrossGatewayAuthenticationError", "error_message": f"HTTP 401: {remote_body_snippet}"},
                    metadata={
                        "event": "cross_gateway_call_failed",
                        "uaid": uaid,
                        "endpoint": endpoint,
                        "status_code": 401,
                    },
                )
                raise A2AAgentError(
                    "Cross-gateway routing failed: Remote gateway rejected authentication (HTTP 401). "
                    "Ensure both gateways trust the same JWT signing key (JWT_SECRET_KEY) "
                    "or configure JWKS endpoint for token validation."
                )

            if http_response.status_code == 403:
                remote_body_snippet = http_response.text[:2048] if http_response.text else ""
                logger.error("Cross-gateway authorization failed: HTTP 403 from endpoint=%r uaid=%r body=%r", endpoint, uaid, remote_body_snippet)
                structured_logger.log(
                    level="ERROR",
                    message=f"Cross-gateway authorization failed: {uaid!r}",
                    component="a2a_service",
                    user_id=user_id,
                    user_email=user_email,
                    correlation_id=correlation_id,
                    duration_ms=call_duration_ms,
                    error_details={"error_type": "CrossGatewayAuthorizationError", "error_message": f"HTTP 403: {remote_body_snippet}"},
                    metadata={
                        "event": "cross_gateway_call_failed",
                        "uaid": uaid,
                        "endpoint": endpoint,
                        "status_code": 403,
                    },
                )
                raise A2AAgentError(
                    "Cross-gateway routing failed: Remote gateway rejected authorization (HTTP 403). Verify token has required team memberships or roles for the target agent/resource."
                )

            # Capture the remote body for operator-side structured logging
            # (so failures can be diagnosed) but keep the body out of the
            # exception we raise to the caller: a cross-gateway response
            # may contain a stack trace, internal hostnames, or partially
            # trusted data, and surfacing that to the end user is a leak.
            # The public message exposes only the HTTP status.
            remote_body_snippet = http_response.text[:2048] if http_response.text else ""
            # `log_error_message` embeds status for the structured-log
            # payload (which operators may filter on the bare field);
            # the positional `%d` log below carries status separately so
            # we don't double-stamp it in the formatted string.
            log_error_message = f"HTTP {http_response.status_code}: {remote_body_snippet}"
            public_error_message = f"HTTP {http_response.status_code}"

            # Log failed cross-gateway call.  Dual-sink to both the
            # structured logger AND the standard `logger` so the body
            # snippet survives even if structured logging is disabled,
            # mocked out, or misconfigured.  The public exception
            # carries only the status; the body is operator-only.
            logger.error("Cross-gateway HTTP %d from endpoint=%r uaid=%r body=%r", http_response.status_code, endpoint, uaid, remote_body_snippet)
            structured_logger.log(
                level="ERROR",
                message=f"Cross-gateway call failed: {uaid!r}",
                component="a2a_service",
                user_id=user_id,
                user_email=user_email,
                correlation_id=correlation_id,
                duration_ms=call_duration_ms,
                error_details={"error_type": "CrossGatewayHTTPError", "error_message": log_error_message},
                metadata={
                    "event": "cross_gateway_call_failed",
                    "uaid": uaid,
                    "endpoint": endpoint,
                    "status_code": http_response.status_code,
                },
            )

            raise A2AAgentError(f"Cross-gateway routing failed: {public_error_message}")

        # `A2AAgentError` raised inside the try body (e.g., from the
        # 2xx-with-unparseable-body inner except) propagates naturally
        # because it's a direct `Exception` subclass and no handler
        # below catches a superclass of it.
        #
        # Order matters: `JSONDecodeError` and `UnicodeDecodeError` are
        # both subclasses of `ValueError`, so they must be handled
        # BEFORE the generic `ValueError` catch — otherwise they'd be
        # swallowed with the wrong error message.
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            # Stray decode failures from `http_response.text` on the
            # non-2xx path (the 2xx path's inner try already converts
            # these into `A2AAgentError`).  A remote that lies about
            # its Content-Type charset lands here.
            logger.error("Cross-gateway routing response decode failure: %s", e)
            raise A2AAgentError(f"Cross-gateway routing failed: response decode error: {unexpected_error_detail(e)}")
        except ValueError as e:
            logger.error("Failed to parse UAID or validate endpoint: %s", e)
            raise A2AAgentError(f"Invalid UAID or endpoint not allowed: {unexpected_error_detail(e)}")
        except (httpx.HTTPError, OSError) as e:
            # Narrowed from a bare `except Exception` so we no longer
            # swallow programmer errors (AttributeError, KeyError,
            # asyncio.CancelledError, etc.).  Covered failure modes:
            #   - httpx.HTTPError: parent of TransportError / TimeoutException
            #     / all httpx-level wire failures
            #   - OSError: underlying socket layer
            # Decode errors are caught by the dedicated handler above.
            # Programmer errors and asyncio.CancelledError deliberately
            # propagate.
            logger.error("Cross-gateway routing transport failure: %s", e)
            raise A2AAgentError(f"Cross-gateway routing failed: {unexpected_error_detail(e)}")

    async def aggregate_metrics(
        self,
        db: Session,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> A2AAgentAggregateMetrics:
        """Aggregate metrics for A2A agents visible to the caller.

        Combines recent raw metrics (within retention period) with historical
        hourly rollups for complete historical coverage. Uses in-memory caching
        (10s TTL) to reduce database load under high request rates.

        Calling with ``user_email`` and ``token_teams`` both None aggregates every agent
        and is reserved for callers already gated on ``admin.metrics``. Any other
        combination counts only the agents ``_visible_agent_ids`` returns for that
        caller, including disabled ones, and bypasses the shared cache.

        Args:
            db: Database session.
            user_email: Email of the caller for owner matching in visibility checks.
            token_teams: Teams from the token. [] = public-only, [...] = team-scoped,
                None with ``user_email`` set = admin context (public, team and own-private).

        Returns:
            A2AAgentAggregateMetrics: Aggregated metrics from raw + hourly rollup tables.
        """
        if user_email is not None or token_teams is not None:
            return self._aggregate_scoped_metrics(db, user_email, token_teams)

        # Check cache first (if enabled)
        # First-Party
        from mcpgateway.cache.metrics_cache import is_cache_enabled, metrics_cache  # pylint: disable=import-outside-toplevel

        if is_cache_enabled():
            cached = metrics_cache.get("a2a")
            if cached is not None and isinstance(cached, dict):
                return A2AAgentAggregateMetrics(**cached)

        # Get total/active agent counts from cache (avoids 2 COUNT queries per call)
        counts = a2a_stats_cache.get_counts(db)
        total_agents = counts["total"]
        active_agents = counts["active"]

        # Use combined raw + rollup query for full historical coverage
        # First-Party
        from mcpgateway.services.metrics_query_service import aggregate_metrics_combined  # pylint: disable=import-outside-toplevel

        result = aggregate_metrics_combined(db, "a2a_agent")

        metrics = self._build_aggregate_metrics(result, total_agents, active_agents)

        # Cache the result as dict for serialization compatibility (if enabled)
        if is_cache_enabled():
            metrics_cache.set("a2a", metrics.model_dump())

        return metrics

    def _aggregate_scoped_metrics(self, db: Session, user_email: Optional[str], token_teams: Optional[List[str]]) -> A2AAgentAggregateMetrics:
        """Aggregate metrics over the agents visible to the caller.

        Visibility stays in SQL as a subquery, so the statement size does not
        grow with the number of visible agents.

        Args:
            db: Database session.
            user_email: Email of the caller for owner matching.
            token_teams: Teams from the token.

        Returns:
            A2AAgentAggregateMetrics: Aggregated metrics for the visible agents.
        """
        # First-Party
        from mcpgateway.services.metrics_query_service import aggregate_metrics_combined  # pylint: disable=import-outside-toplevel

        filters = self._visible_agent_filters(db, user_email, token_teams, include_inactive=True)
        total_agents, active_agents = db.execute(
            select(func.count(DbA2AAgent.id), func.coalesce(func.sum(case((DbA2AAgent.enabled.is_(True), 1), else_=0)), 0)).where(*filters)  # pylint: disable=not-callable
        ).one()
        result = aggregate_metrics_combined(db, "a2a_agent", entity_ids=select(DbA2AAgent.id).where(*filters))
        return self._build_aggregate_metrics(result, total_agents, int(active_agents))

    @staticmethod
    def _build_aggregate_metrics(result: Any, total_agents: int, active_agents: int) -> A2AAgentAggregateMetrics:
        """Build the aggregate metrics model from a combined metrics result.

        Args:
            result: Combined raw and rollup metrics.
            total_agents: Number of agents counted.
            active_agents: Number of enabled agents counted.

        Returns:
            A2AAgentAggregateMetrics: The aggregate model.
        """
        total_interactions = result.total_executions
        successful_interactions = result.successful_executions
        return A2AAgentAggregateMetrics(
            total_agents=total_agents,
            active_agents=active_agents,
            total_interactions=total_interactions,
            successful_interactions=successful_interactions,
            failed_interactions=result.failed_executions,
            success_rate=(successful_interactions / total_interactions * 100) if total_interactions > 0 else 0.0,
            avg_response_time=float(result.avg_response_time or 0.0),
            min_response_time=float(result.min_response_time or 0.0),
            max_response_time=float(result.max_response_time or 0.0),
        )

    async def reset_metrics(self, db: Session, agent_id: Optional[str] = None) -> None:
        """Reset metrics for agents (raw + hourly rollups).

        Args:
            db: Database session.
            agent_id: Optional agent ID to reset metrics for specific agent.
        """
        if agent_id:
            db.execute(delete(A2AAgentMetric).where(A2AAgentMetric.a2a_agent_id == agent_id))
            db.execute(delete(A2AAgentMetricsHourly).where(A2AAgentMetricsHourly.a2a_agent_id == agent_id))
        else:
            db.execute(delete(A2AAgentMetric))
            db.execute(delete(A2AAgentMetricsHourly))
        db.commit()

        # Invalidate metrics cache
        # First-Party
        from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

        metrics_cache.invalidate("a2a")

        logger.info("Reset A2A agent metrics" + (f" for agent {agent_id}" if agent_id else ""))

    def _prepare_a2a_agent_for_read(self, agent: DbA2AAgent) -> DbA2AAgent:
        """Prepare a a2a agent object for A2AAgentRead validation.

        Ensures auth_value is in the correct format (encoded string) for the schema.

        Args:
            agent: A2A Agent database object

        Returns:
            A2A Agent object with properly formatted auth_value
        """
        # If auth_value is a dict, encode it to string for GatewayRead schema
        if isinstance(agent.auth_value, dict):
            agent.auth_value = encode_auth(agent.auth_value)
        return agent

    def convert_agent_to_read(
        self,
        db_agent: DbA2AAgent,
        include_metrics: bool = False,
        db: Optional[Session] = None,
        team_map: Optional[Dict[str, str]] = None,
        card_version_map: Optional[Dict[str, int]] = None,
    ) -> A2AAgentRead:
        """Convert database model to schema.

        Args:
            db_agent (DbA2AAgent): Database agent model.
            include_metrics (bool): Whether to include metrics in the result. Defaults to False.
                Set to False for list operations to avoid N+1 query issues.
            db (Optional[Session]): Database session. Only required if team name is not pre-populated
                on the db_agent object and team_map is not provided, and card_version_map is not provided.
            team_map (Optional[Dict[str, str]]): Pre-fetched team_id -> team_name mapping.
                If provided, avoids N+1 queries for team name lookups in list operations.
            card_version_map (Optional[Dict[str, int]]): Pre-fetched agent_id -> highest stored
                card version mapping. If provided, avoids N+1 queries for card versions in list
                operations. A missing key means the agent has no stored card.

        Returns:
            A2AAgentRead: Agent read schema.

        Raises:
            A2AAgentNotFoundError: If the provided agent is not found or invalid.

        """

        if not db_agent:
            raise A2AAgentNotFoundError("Agent not found")

        # Check if team attribute already exists (pre-populated in batch operations)
        # Otherwise use pre-fetched team map if available, otherwise query individually
        if not hasattr(db_agent, "team") or db_agent.team is None:
            team_id = getattr(db_agent, "team_id", None)
            if team_map is not None and team_id:
                team_name = team_map.get(team_id)
            elif db is not None:
                team_name = self._get_team_name(db, team_id)
            else:
                team_name = None
            setattr(db_agent, "team", team_name)

        # Compute metrics only if requested (avoids N+1 queries in list operations)
        if include_metrics:
            total_executions = len(db_agent.metrics)
            successful_executions = sum(1 for m in db_agent.metrics if m.is_success)
            failed_executions = total_executions - successful_executions
            failure_rate = (failed_executions / total_executions * 100) if total_executions > 0 else 0.0

            min_response_time = max_response_time = avg_response_time = last_execution_time = None
            if db_agent.metrics:
                response_times = [m.response_time for m in db_agent.metrics if m.response_time is not None]
                if response_times:
                    min_response_time = min(response_times)
                    max_response_time = max(response_times)
                    avg_response_time = sum(response_times) / len(response_times)
                last_execution_time = max((m.timestamp for m in db_agent.metrics), default=None)

            metrics = A2AAgentMetrics(
                total_executions=total_executions,
                successful_executions=successful_executions,
                failed_executions=failed_executions,
                failure_rate=failure_rate,
                min_response_time=min_response_time,
                max_response_time=max_response_time,
                avg_response_time=avg_response_time,
                last_execution_time=last_execution_time,
            )
        else:
            metrics = None

        # Build dict from ORM model
        agent_data = {k: (metrics if k == "metrics" else getattr(db_agent, k, None)) for k in A2AAgentRead.model_fields.keys()}
        agent_data["skills"] = get_agent_skills(db_agent)
        agent_data["team"] = getattr(db_agent, "team", None)
        # Include auth_query_params for the _mask_query_param_auth validator
        agent_data["auth_query_params"] = getattr(db_agent, "auth_query_params", None)

        if card_version_map is not None:
            agent_data["card_version"] = card_version_map.get(db_agent.id)
        elif db is not None:
            agent_data["card_version"] = self.batch_get_card_versions(db, [db_agent.id]).get(db_agent.id)
        else:
            logger.warning(
                "convert_agent_to_read omitted db and card_version_map; card_version is null and cannot be distinguished from an agent with no stored card (agent_id=%s)",
                getattr(db_agent, "id", "unknown"),
            )
            agent_data["card_version"] = None

        # Validate using Pydantic model
        validated_agent = A2AAgentRead.model_validate(agent_data)

        # Return masked version (like GatewayRead)
        return validated_agent.masked()

    @staticmethod
    def _task_to_wire(task: "A2ATask", include_details: bool = True) -> Dict[str, Any]:
        """Convert an A2ATask ORM row to the A2A v1 task wire format.

        The wire format uses ``id`` (not ``task_id``), ``status.state``
        (not a top-level ``state``), and optional ``history``/``artifacts``.
        ``include_details=False`` omits ``history`` and ``artifacts``.
        ``status.timestamp`` holds the state change time. ``metadata`` holds the
        ``severity``, ``createdAt`` and, for a terminal task, ``completedAt``.
        """
        wire: Dict[str, Any] = {
            "id": task.task_id,
            "contextId": task.context_id,
            "status": {"state": task.state},
            "metadata": {"severity": task_state_severity(task.state)},
        }
        updated_at = getattr(task, "updated_at", None)
        if isinstance(updated_at, datetime):
            wire["status"]["timestamp"] = _utc_isoformat(updated_at)
        created_at = getattr(task, "created_at", None)
        if isinstance(created_at, datetime):
            wire["metadata"]["createdAt"] = _utc_isoformat(created_at)
        completed_at = getattr(task, "completed_at", None)
        if isinstance(completed_at, datetime) and is_terminal_task_state(task.state):
            wire["metadata"]["completedAt"] = _utc_isoformat(completed_at)
        if task.latest_message:
            wire["status"]["message"] = task.latest_message
        if task.last_error and task.state == "failed":
            wire["status"]["message"] = {"role": "agent", "parts": [{"text": task.last_error}]}
        if include_details and task.payload and isinstance(task.payload, dict):
            if "history" in task.payload:
                wire["history"] = task.payload["history"]
            if "artifacts" in task.payload:
                wire["artifacts"] = task.payload["artifacts"]
        return wire

    async def upsert_task(
        self,
        db: Session,
        agent_id: str,
        task_id: str,
        state: str,
        *,
        context_id: Optional[str] = None,
        latest_message: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        last_error: Optional[str] = None,
        owner_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        create: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Create or update a task row and return the wire-format dict.

        Called after SendMessage / streaming calls to persist task state
        so that GetTask, ListTasks, and CancelTask have data to read back.

        The method reads the row once. ``owner_email`` is the caller whose call creates the row, and a later update never changes
        the owner. An update from a caller who is not the owner needs the manage check of the agent. A row without an owner,
        stored before the owner column existed, and a caller without an email both count as "no owner", so only a manager updates
        such a row.

        Two callers whose first replies name the same new task can both find no row. The unique constraint on the agent and the
        task rejects the second insert, so the first owner stays and the second caller's reply is not saved.

        Args:
            db: Database session.
            agent_id: ID of the agent that owns the task.
            task_id: Agent-side task ID.
            state: New task state.
            context_id: Context ID to store. The stored ID stays when this is ``None``.
            latest_message: Status message to store.
            payload: History and artifacts to store.
            last_error: Error text to store.
            owner_email: Email of the caller whose call produced the reply.
            token_teams: Teams of the caller, for the manage check.
            create: Create the row when none exists. A request that only reads or changes a task passes ``False``,
                so a caller cannot take a task ID that the gateway never stored.

        Returns:
            The task in wire format, or ``None`` when no row exists and ``create`` is false.

        Raises:
            A2ATaskOwnerError: If the row has another owner, or none, and the caller does not manage the agent.
        """
        task = db.query(A2ATask).filter(A2ATask.a2a_agent_id == agent_id, A2ATask.task_id == task_id).first()
        if task is None:
            if not create:
                logger.info("A2A task not stored: the request does not create a task, task_id=%s agent=%s", task_id, agent_id)
                return None
            task = A2ATask(a2a_agent_id=agent_id, task_id=task_id, state=state, context_id=context_id, owner_email=owner_email)
            db.add(task)
        elif (not task.owner_email or task.owner_email != owner_email) and not await self.check_agent_manage_access(db, agent_id, owner_email, token_teams):
            logger.warning("A2A task update refused: caller is not the owner of task_id=%s agent=%s", task_id, agent_id)
            raise A2ATaskOwnerError(f"The agent returned task '{task_id}', which another caller created")
        task.state = state
        if context_id is not None:
            task.context_id = context_id
        if latest_message is not None:
            task.latest_message = latest_message
        if payload is not None:
            task.payload = payload
        if last_error is not None:
            task.last_error = last_error
        if is_terminal_task_state(state):
            task.completed_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(task)
        return self._task_to_wire(task)

    async def get_task(
        self,
        db: Session,
        task_id: str,
        agent_id: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        owner_email: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve an A2A task by its task_id.

        Args:
            db: Database session.
            task_id: The agent-side task ID.
            agent_id: Optional agent ID filter.
            user_email: Caller's email for visibility scoping.
            token_teams: Caller's teams for visibility scoping.
                None = admin bypass ONLY when user_email is also None; [] = public-only.
            owner_email: When set, return only a task that this caller created.

        Returns:
            Task data as a dict, or None if not found or not visible.
        """
        task = self._resolve_unique_task(db, task_id, agent_id)
        if task is None:
            return None
        # Enforce agent visibility on the owning agent.
        agent = db.query(DbA2AAgent).filter(DbA2AAgent.id == task.a2a_agent_id).first()
        if agent is None or not await self._check_agent_access(db, agent, user_email, token_teams):
            return None
        if owner_email is not None and task.owner_email != owner_email:
            return None
        return self._task_to_wire(task)

    async def cancel_task(
        self,
        db: Session,
        task_id: str,
        agent_id: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        owner_email: Optional[str] = None,
        *,
        user_id: Optional[str] = None,
        hop_count: int = 0,
        bearer_token: Optional[str] = None,
        content_type: Optional[str] = None,
        request_headers: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Cancel an A2A task on the agent and in the gateway's task store.

        A JSON-RPC agent receives ``tasks/cancel`` (0.3) or ``CancelTask`` (1.0) through ``invoke_agent``,
        which stores the task state from the agent reply. When the agent refuses, does not answer, or does not
        speak JSON-RPC, the gateway cancels the task locally and stores the failure in ``last_error``.
        ``metadata.cancel`` on the returned task holds ``outcome`` (``agent`` or ``local``) and, for a local
        cancel, ``reason`` (``refused``, ``unreachable`` or ``unsupported``), the JSON-RPC or HTTP ``code``
        and the failure text in ``error``.
        A ``task_cancel_requested`` event records each attempt.

        A reply that finishes the task while the cancel is in flight wins: the local cancel only
        changes a task that is still not terminal.

        Args:
            db: Database session.
            task_id: The agent-side task ID.
            agent_id: Optional agent ID filter.
            user_email: Caller's email for visibility scoping.
            token_teams: Caller's teams for visibility scoping.
            owner_email: When set, cancel only a task that this caller created.
            user_id: Identifier of the user initiating the call.
            hop_count: Federation hop counter from the inbound request.
            bearer_token: Bearer token to forward for cross-gateway RBAC.
            content_type: Content-Type of the inbound request.
            request_headers: Inbound request headers for plugin context.

        Returns:
            Task data as a dict after cancellation, or None if not found/not visible.
            A task already in a terminal state is returned as stored, without a call to the agent.

        Raises:
            A2ATaskOwnerError: If the agent reply names a task the caller may not update.
        """
        task = self._resolve_unique_task(db, task_id, agent_id)
        if task is None:
            return None
        agent = db.query(DbA2AAgent).filter(DbA2AAgent.id == task.a2a_agent_id).first()
        if agent is None or not await self._check_agent_access(db, agent, user_email, token_teams):
            return None
        if owner_email is not None and task.owner_email != owner_email:
            return None
        if is_terminal_task_state(task.state):
            return self._task_to_wire(task)

        previous_state = task.state
        task_agent_id = task.a2a_agent_id
        cancel: Dict[str, Any] = {"outcome": "local", "reason": "unsupported"}
        error_text: Optional[str] = None
        if is_jsonrpc_a2a_agent(agent.agent_type, agent.endpoint_url, agent.protocol_binding):
            try:
                response = await self.invoke_agent(
                    db,
                    "",
                    {"method": "tasks/cancel", "params": {"id": task_id}},
                    "query",
                    agent_id=task_agent_id,
                    user_id=user_id,
                    user_email=user_email,
                    token_teams=token_teams,
                    hop_count=hop_count,
                    bearer_token=bearer_token,
                    content_type=content_type,
                    request_headers=request_headers,
                )
                cancel, error_text = self._cancel_outcome(response)
            except A2ATaskOwnerError:
                raise
            except A2AAgentError as exc:
                cancel, error_text = self._cancel_outcome(error=exc)
            # invoke_agent closed the session; read the row again.
            task = db.query(A2ATask).filter(A2ATask.a2a_agent_id == task_agent_id, A2ATask.task_id == task_id).first()
            if task is None:
                return None

        if cancel["outcome"] == "local":
            if not is_terminal_task_state(task.state):
                task.state = "canceled"
                task.completed_at = datetime.now(timezone.utc)
            task.last_error = error_text
            db.commit()
            db.refresh(task)

        if error_text:
            cancel["error"] = error_text
        event = {"previous_state": previous_state, "state": task.state, **cancel}
        try:
            self._record_task_event(db, task_agent_id, task_id, "task_cancel_requested", event)
        except Exception:
            db.rollback()
            logger.warning("Failed to record task_cancel_requested event for task_id=%s", task_id, exc_info=True)

        wire = self._task_to_wire(task)
        wire["metadata"]["cancel"] = cancel
        return wire

    @staticmethod
    def _cancel_outcome(response: Any = None, error: Optional[Exception] = None) -> Tuple[Dict[str, Any], Optional[str]]:
        """Classify the agent's answer to a cancel request.

        The failure text keeps the JSON-RPC ``message`` without ``data``, cut to ``rest_response_text_max_length``.

        Args:
            response: The agent response returned by ``invoke_agent``.
            error: The error ``invoke_agent`` raised instead of returning.

        Returns:
            The ``metadata.cancel`` value and the failure text, or ``None`` when the agent accepted.

        Examples:
            >>> A2AAgentService._cancel_outcome({"jsonrpc": "2.0", "result": {"id": "t1", "status": {"state": "canceled"}}})
            ({'outcome': 'agent'}, None)
            >>> A2AAgentService._cancel_outcome({"jsonrpc": "2.0", "error": {"code": -32002, "message": "Task cannot be canceled", "data": {"token": "s"}}})
            ({'outcome': 'local', 'reason': 'refused', 'code': -32002}, 'Task cannot be canceled')
            >>> A2AAgentService._cancel_outcome({"jsonrpc": "2.0", "result": {}})
            ({'outcome': 'local', 'reason': 'refused'}, 'The agent reply named no task state')
            >>> A2AAgentService._cancel_outcome(error=A2AAgentError("HTTP 503: down"))
            ({'outcome': 'local', 'reason': 'refused', 'code': 503}, 'HTTP 503: down')
            >>> A2AAgentService._cancel_outcome(error=A2AAgentError("Failed to invoke A2A agent: timed out"))
            ({'outcome': 'local', 'reason': 'unreachable'}, 'Failed to invoke A2A agent: timed out')
        """
        if error is not None:
            text = str(error)
            http_status = re.match(r"HTTP (\d{3}):", text)
            outcome: Dict[str, Any] = {"outcome": "local", "reason": "refused", "code": int(http_status.group(1))} if http_status else {"outcome": "local", "reason": "unreachable"}
            return outcome, text[: settings.rest_response_text_max_length]
        body = response if isinstance(response, dict) else {}
        rpc_error = body.get("error")
        if rpc_error:
            outcome = {"outcome": "local", "reason": "refused"}
            message = rpc_error
            if isinstance(rpc_error, dict):
                message = rpc_error.get("message") or "JSON-RPC error"
                if isinstance(rpc_error.get("code"), int):
                    outcome["code"] = rpc_error["code"]
            return outcome, str(message)[: settings.rest_response_text_max_length]
        result = body.get("result", body)
        status = result.get("status") if isinstance(result, dict) else None
        state = status.get("state") if isinstance(status, dict) else (result.get("state") if isinstance(result, dict) else None)
        if state:
            return {"outcome": "agent"}, None
        return {"outcome": "local", "reason": "refused"}, "The agent reply named no task state"

    async def continue_task(
        self,
        db: Session,
        agent_id: str,
        task_id: str,
        message: Dict[str, Any],
        *,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        owner_email: Optional[str] = None,
        hop_count: int = 0,
        bearer_token: Optional[str] = None,
        content_type: Optional[str] = None,
        request_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Send a follow-up message that belongs to an existing task.

        The message carries ``taskId`` and ``contextId`` in both A2A 0.3 and 1.0, so
        the agent receives it as part of the stored task. ``invoke_agent`` persists the
        task state from the agent response, and a ``task_continued`` event records the
        continuation. The event keeps the message ID and the kind and size of each part, never the
        content, because a reply to an ``auth-required`` task can carry credentials.

        Two concurrent follow-ups to one task can both pass the state check, and
        ``_record_task_event`` can then assign the same sequence number to both events.

        Args:
            db: Database session.
            agent_id: ID of the agent that owns the task.
            task_id: Agent-side task ID.
            message: A2A message object. The gateway sets ``taskId``, ``contextId``, ``role`` and ``messageId``.
            user_id: Identifier of the user initiating the call.
            user_email: Email of the user initiating the call.
            token_teams: Caller's teams for visibility scoping.
            owner_email: When set, continue only a task that this caller created.
            hop_count: Federation hop counter from the inbound request.
            bearer_token: Bearer token to forward for cross-gateway RBAC.
            content_type: Content-Type of the inbound request.
            request_headers: Inbound request headers for plugin context.

        Returns:
            The agent response.

        Raises:
            A2AAgentNotFoundError: If the task does not exist or is not visible.
            A2ATaskStateError: If the task is in a terminal state.
            A2AAgentError: If ``message.taskId`` or ``message.contextId`` differs from the stored task,
                or ``message.role`` is not a user role.
        """
        task = await self.get_task(db, task_id, agent_id=agent_id, user_email=user_email, token_teams=token_teams, owner_email=owner_email)
        if task is None:
            raise A2AAgentNotFoundError(f"Task '{task_id}' not found")
        previous_state = task["status"]["state"]
        if is_terminal_task_state(previous_state):
            raise A2ATaskStateError(f"Task '{task_id}' is in terminal state '{previous_state}' and cannot accept follow-up messages")
        follow_up = self._bind_follow_up_message(task, task_id, message)

        response = await self.invoke_agent(
            db,
            "",
            {"message": follow_up, "taskId": task_id},
            "query",
            agent_id=agent_id,
            user_id=user_id,
            user_email=user_email,
            token_teams=token_teams,
            hop_count=hop_count,
            bearer_token=bearer_token,
            content_type=content_type,
            request_headers=request_headers,
        )

        try:
            updated = await self.get_task(db, task_id, agent_id=agent_id, user_email=user_email, token_teams=token_teams)
            self._record_task_event(
                db,
                agent_id,
                task_id,
                "task_continued",
                {"message_id": follow_up["messageId"], "parts": self._summarize_message_parts(follow_up), "previous_state": previous_state, "state": updated["status"]["state"] if updated else None},
            )
        except Exception:
            db.rollback()
            logger.warning("Failed to record task_continued event for task_id=%s", task_id, exc_info=True)
        return response

    @staticmethod
    def _summarize_message_parts(message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Describe each part of a message by kind and size, without its content.

        Args:
            message: A2A message object.

        Returns:
            One ``{"kind", "length"}`` entry per part.

        Examples:
            >>> A2AAgentService._summarize_message_parts({"parts": [{"text": "secret"}, {"kind": "data", "data": {"a": 1}}, "odd"]})
            [{'kind': 'text', 'length': 6}, {'kind': 'data', 'length': 8}, {'kind': 'unknown', 'length': 0}]
        """
        summary: List[Dict[str, Any]] = []
        for part in message.get("parts") or []:
            if not isinstance(part, dict):
                summary.append({"kind": "unknown", "length": 0})
                continue
            kind = part.get("kind") or next((key for key in ("text", "raw", "url", "data", "file") if key in part), "unknown")
            summary.append({"kind": kind, "length": len(str(part.get(kind, "")))})
        return summary

    @staticmethod
    def _bind_follow_up_message(task: Dict[str, Any], task_id: str, message: Dict[str, Any]) -> Dict[str, Any]:
        """Build the follow-up message from the caller's message and the stored task.

        The gateway owns the identity fields. The stored task supplies ``taskId`` and ``contextId``,
        the gateway generates ``messageId``, and ``role`` is always the user role. A caller value
        for ``taskId`` or ``contextId`` that differs from the stored task, or a ``role`` other than
        the user role, is rejected. A caller ``messageId`` is replaced.

        Args:
            task: The stored task in wire format.
            task_id: Agent-side task ID from the request path.
            message: A2A message object from the caller.

        Returns:
            The message to send to the agent.

        Raises:
            A2AAgentError: If a caller value contradicts the stored task or the user role.
        """
        context_id = task.get("contextId")
        for field, expected in (("taskId", task_id), ("contextId", context_id)):
            supplied = message.get(field)
            if supplied is not None and supplied != expected:
                raise A2AAgentError(f"message.{field} does not match task '{task_id}'")
        role = message.get("role")
        if role is not None and str(role).strip().lower().removeprefix("role_") != "user":
            raise A2AAgentError("message.role must be the user role")

        follow_up = {**message, "messageId": f"contextforge-{uuid.uuid4().hex}", "role": "user", "taskId": task_id}
        if context_id:
            follow_up["contextId"] = context_id
        return follow_up

    @staticmethod
    def _record_task_event(db: Session, agent_id: str, task_id: str, event_type: str, payload: Dict[str, Any]) -> None:
        """Append an event to the task log with the next sequence number."""
        # First-Party
        from mcpgateway.db import A2ATaskEvent  # pylint: disable=import-outside-toplevel

        last_sequence = db.query(func.max(A2ATaskEvent.sequence)).filter(A2ATaskEvent.task_id == task_id, A2ATaskEvent.a2a_agent_id == agent_id).scalar()
        db.add(A2ATaskEvent(a2a_agent_id=agent_id, task_id=task_id, event_id=str(uuid.uuid4()), sequence=(last_sequence or 0) + 1, event_type=event_type, payload=payload))
        db.commit()

    @staticmethod
    def _resolve_unique_task(db: Session, task_id: str, agent_id: Optional[str]) -> Optional[A2ATask]:
        """Look up a task by ``task_id`` and refuse cross-agent ambiguity.

        ``a2a_tasks`` is only unique on ``(a2a_agent_id, task_id)``, so two
        agents may legitimately share the same agent-side ``task_id``.  When
        the caller does not supply ``agent_id`` we must refuse to guess which
        row they meant — returning an arbitrary ``.first()`` result would
        let a request read or cancel the wrong agent's task.
        """
        query = db.query(A2ATask).filter(A2ATask.task_id == task_id)
        if agent_id is not None:
            query = query.filter(A2ATask.a2a_agent_id == agent_id)
        matches = query.limit(2).all()
        if not matches:
            return None
        if len(matches) > 1:
            logger.warning(
                "Ambiguous task lookup for task_id=%s with no agent_id filter (matched across multiple agents); refusing to guess",
                task_id,
            )
            return None
        return matches[0]

    def list_tasks(
        self,
        db: Session,
        agent_id: Optional[str] = None,
        state: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """List A2A tasks with optional filtering.

        Args:
            db: Database session.
            agent_id: Optional agent ID filter.
            state: Optional task state filter.
            limit: Maximum number of results.
            offset: Pagination offset.
            user_email: Caller's email for visibility scoping.
            token_teams: Caller's teams for visibility scoping.
                None = admin bypass ONLY when user_email is also None; [] = public-only.

        Returns:
            List of task data dicts visible to the caller.
        """
        query = db.query(A2ATask)
        if agent_id is not None:
            query = query.filter(A2ATask.a2a_agent_id == agent_id)
        if state is not None:
            query = query.filter(A2ATask.state == state)
        # Filter to tasks owned by agents the caller can see.
        visible_agent_ids = self._visible_agent_ids(db, user_email, token_teams)
        if not visible_agent_ids:
            return []
        query = query.filter(A2ATask.a2a_agent_id.in_(visible_agent_ids))
        query = query.order_by(desc(A2ATask.updated_at), desc(A2ATask.id))
        query = query.limit(limit).offset(offset)
        return [self._task_to_wire(t) for t in query.all()]

    @staticmethod
    def _agent_task_filters(agent_id: str, owner_email: Optional[str]) -> List[Any]:
        """Return the row filters that scope task reads to one agent and, optionally, one creator.

        The task page and the state counts share this rule, so they always show the same rows.

        Args:
            agent_id: Agent whose tasks are read.
            owner_email: When not ``None``, keep only tasks that this caller created. An empty string matches no task.

        Returns:
            SQLAlchemy filter expressions to pass to ``Query.filter``.
        """
        filters = [A2ATask.a2a_agent_id == agent_id]
        if owner_email is not None:
            filters.append(A2ATask.owner_email == owner_email)
        return filters

    def list_tasks_page(
        self,
        db: Session,
        agent_id: str,
        state: Optional[str] = None,
        limit: int = 50,
        after: Optional[Tuple[datetime, str]] = None,
        owner_email: Optional[str] = None,
    ) -> List[Tuple[Dict[str, Any], datetime, str]]:
        """List one agent's tasks with keyset pagination, newest first.

        Rows order by ``(updated_at DESC, id DESC)``. The caller must have
        authorized access to ``agent_id`` before calling.

        Args:
            db: Database session.
            agent_id: Agent whose tasks are listed.
            state: Optional task state filter.
            limit: Maximum number of rows to return.
            after: ``(updated_at, id)`` of the last row of the previous page.
            owner_email: When set, return only tasks that this caller created.

        Returns:
            Tuples of ``(summary wire dict, updated_at, row id)``. The wire dict omits ``history`` and ``artifacts``.
        """
        query = db.query(A2ATask).filter(*self._agent_task_filters(agent_id, owner_email))
        if state is not None:
            query = query.filter(A2ATask.state == state)
        if after is not None:
            after_updated_at, after_id = after
            query = query.filter(or_(A2ATask.updated_at < after_updated_at, and_(A2ATask.updated_at == after_updated_at, A2ATask.id < after_id)))
        rows = query.order_by(desc(A2ATask.updated_at), desc(A2ATask.id)).limit(limit).all()
        return [(self._task_to_wire(t, include_details=False), t.updated_at, t.id) for t in rows]

    async def check_agent_visible(self, db: Session, agent_id: str, user_email: Optional[str], token_teams: Optional[List[str]]) -> bool:
        """Check that the agent exists and the caller can see it.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Caller's email.
            token_teams: Caller's token teams (Layer 1 visibility scope).

        Returns:
            True when the agent exists and is visible to the caller.
        """
        agent = db.query(DbA2AAgent).filter(DbA2AAgent.id == agent_id).first()
        return agent is not None and await self._check_agent_access(db, agent, user_email, token_teams)

    def count_tasks_by_state(self, db: Session, agent_id: str, owner_email: Optional[str] = None) -> Dict[str, int]:
        """Count one agent's tasks per stored state across all pages.

        The caller must have authorized access to ``agent_id`` before calling.

        Args:
            db: Database session.
            agent_id: Agent whose tasks are counted.
            owner_email: When set, count only tasks that this caller created.

        Returns:
            Map from stored task state to task count. A state without tasks has no key.
        """
        query = db.query(A2ATask.state, func.count(A2ATask.id)).filter(*self._agent_task_filters(agent_id, owner_email))  # pylint: disable=not-callable
        return dict(query.group_by(A2ATask.state).all())

    async def check_agent_manage_access(
        self,
        db: Session,
        agent_id: str,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> bool:
        """Check that the caller can see the agent and may manage its tasks and webhooks.

        A caller who manages the agent reads every task on it: the agent owner,
        a team owner for team agents, or a platform admin. Any other caller
        reads only the tasks they created.

        Args:
            db: Database session.
            agent_id: Agent ID.
            user_email: Caller's email.
            token_teams: Caller's token teams (Layer 1 visibility scope).

        Returns:
            True when the agent exists, is visible, and the caller may manage it.
        """
        agent = db.query(DbA2AAgent).filter(DbA2AAgent.id == agent_id).first()
        if agent is None or not await self._check_agent_access(db, agent, user_email, token_teams):
            return False
        if not user_email:
            return token_teams is None
        # First-Party
        from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

        return await PermissionService(db).check_resource_ownership(user_email, agent)

    # ---------------------------------------------------------------------------
    # Push notification config CRUD
    # ---------------------------------------------------------------------------

    def create_push_config(self, db: Session, config_data: Dict[str, Any]) -> Dict[str, Any]:
        """Create or update a push notification configuration (upsert on unique key).

        The unique constraint is ``(a2a_agent_id, task_id, webhook_url)``.  When a
        row already exists for that key, the mutable fields (``auth_token``,
        ``events``, ``enabled``) are updated **in place** so that re-registering a
        webhook with a rotated bearer secret or a narrowed event set actually
        takes effect — previously the stale row was returned verbatim, and a
        client attempting to rotate a leaked secret would silently keep using the
        old one.

        Idempotent retries (same URL + same mutable fields) remain a no-op: the
        existing row is returned unchanged and ``updated_at`` is not bumped.

        Args:
            db: Database session.
            config_data: Dict with fields for A2APushNotificationConfig.

        Returns:
            Created, updated, or already-matching config as a dict.
        """
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import A2APushNotificationConfigRead  # pylint: disable=import-outside-toplevel

        raw_auth_token = config_data.get("auth_token")
        desired_events = config_data.get("events")
        desired_enabled = config_data.get("enabled", True)

        existing = self._find_push_config_by_unique_key(db, config_data)
        if existing is not None:
            if self._apply_push_config_mutations(existing, raw_auth_token, desired_events, desired_enabled):
                db.commit()
                db.refresh(existing)
            return A2APushNotificationConfigRead.model_validate(existing).model_dump(mode="json")

        # Encrypt webhook bearer token at rest.  Rust push dispatch decrypts
        # via the shared AES-GCM secret; anyone with raw DB access or a
        # backup cannot recover webhook credentials.
        stored_auth_token = encode_auth({"token": raw_auth_token}) if raw_auth_token else None

        cfg = A2APushNotificationConfig(
            a2a_agent_id=config_data["a2a_agent_id"],
            task_id=config_data["task_id"],
            webhook_url=config_data["webhook_url"],
            auth_token=stored_auth_token,
            events=desired_events,
            enabled=desired_enabled,
        )
        db.add(cfg)
        try:
            db.commit()
        except Exception:
            # Race: another request inserted the same config between our
            # check and this insert.  Roll back and apply the same upsert
            # semantics to the winning row.
            db.rollback()
            existing = self._find_push_config_by_unique_key(db, config_data)
            if existing is not None:
                if self._apply_push_config_mutations(existing, raw_auth_token, desired_events, desired_enabled):
                    db.commit()
                    db.refresh(existing)
                return A2APushNotificationConfigRead.model_validate(existing).model_dump(mode="json")
            raise
        db.refresh(cfg)
        return A2APushNotificationConfigRead.model_validate(cfg).model_dump(mode="json")

    @staticmethod
    def _find_push_config_by_unique_key(db: Session, config_data: Dict[str, Any]):
        """Look up a push config row by the ``(agent, task, url)`` unique key."""
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel

        return (
            db.query(A2APushNotificationConfig)
            .filter(
                A2APushNotificationConfig.a2a_agent_id == config_data["a2a_agent_id"],
                A2APushNotificationConfig.task_id == config_data["task_id"],
                A2APushNotificationConfig.webhook_url == config_data["webhook_url"],
            )
            .first()
        )

    @staticmethod
    def _apply_push_config_mutations(existing, raw_auth_token: Optional[str], events, enabled: bool) -> bool:
        """Apply incoming mutable fields to ``existing``; return True if anything changed.

        ``auth_token`` is compared by plaintext (the stored value is encrypted
        with a fresh nonce each time, so raw-string comparison would always
        report a difference and force a re-encrypt on every retry).  When the
        existing ciphertext cannot be decrypted (rotated key, legacy data),
        we treat it as "different" and re-encrypt the incoming plaintext so
        the caller's rotation takes effect — including the rotate-to-None
        case where the caller wants to remove the token entirely.
        """
        changed = False

        # ``decrypt_failed`` distinguishes "existing row has no token" from
        # "existing row has an undecryptable token".  Without it, an incoming
        # ``raw_auth_token=None`` (caller clearing the token) would compare
        # equal to the ``None`` we fell back to on decrypt failure, and the
        # stale ciphertext would silently stay in the row — producing a
        # config that fails to dispatch bearer auth every time.
        current_plaintext: Optional[str] = None
        decrypt_failed = False
        if existing.auth_token:
            try:
                decoded = decode_auth(existing.auth_token)
                if isinstance(decoded, dict):
                    candidate = decoded.get("token")
                    current_plaintext = str(candidate) if candidate is not None else None
                else:
                    decrypt_failed = True
            except Exception:
                decrypt_failed = True

        if decrypt_failed or raw_auth_token != current_plaintext:
            existing.auth_token = encode_auth({"token": raw_auth_token}) if raw_auth_token else None
            changed = True

        if events != existing.events:
            existing.events = events
            changed = True

        if bool(enabled) != bool(existing.enabled):
            existing.enabled = bool(enabled)
            changed = True

        return changed

    def get_push_config(self, db: Session, task_id: str, agent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Retrieve a push notification config by task_id.

        Args:
            db: Database session.
            task_id: The task ID to look up.
            agent_id: Optional agent ID filter.

        Returns:
            Config data as a dict, or None if not found.
        """
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import A2APushNotificationConfigRead  # pylint: disable=import-outside-toplevel

        query = db.query(A2APushNotificationConfig).filter(A2APushNotificationConfig.task_id == task_id)
        if agent_id is not None:
            query = query.filter(A2APushNotificationConfig.a2a_agent_id == agent_id)
        # Without agent_id, two agents can share the same task_id.  Refuse to
        # guess which row the caller meant; require agent_id to disambiguate.
        matches = query.order_by(A2APushNotificationConfig.created_at).limit(2).all()
        if not matches:
            return None
        if len(matches) > 1:
            logger.warning(
                "Ambiguous push-config lookup for task_id=%s with no agent_id filter (matched across multiple agents); refusing to guess",
                task_id,
            )
            return None
        cfg = matches[0]
        if cfg is None:
            return None
        return A2APushNotificationConfigRead.model_validate(cfg).model_dump(mode="json")

    def list_push_configs(self, db: Session, agent_id: Optional[str] = None, task_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List push notification configs with optional filtering.

        Args:
            db: Database session.
            agent_id: Optional agent ID filter.
            task_id: Optional task ID filter.

        Returns:
            List of config data dicts.  ``auth_token`` is omitted via the
            read schema's ``exclude=True`` flag — use
            :meth:`list_push_configs_for_dispatch` for the Rust sidecar's
            webhook-dispatch path where the plaintext token is required.
        """
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import A2APushNotificationConfigRead  # pylint: disable=import-outside-toplevel

        query = db.query(A2APushNotificationConfig)
        if agent_id is not None:
            query = query.filter(A2APushNotificationConfig.a2a_agent_id == agent_id)
        if task_id is not None:
            query = query.filter(A2APushNotificationConfig.task_id == task_id)
        return [A2APushNotificationConfigRead.model_validate(c).model_dump(mode="json") for c in query.all()]

    def list_push_configs_for_dispatch(
        self,
        db: Session,
        agent_id: Optional[str] = None,
        task_id: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """List push configs with decrypted ``auth_token`` for webhook dispatch.

        Used only by the trusted ``/_internal/a2a/push/list`` endpoint that
        serves the Rust sidecar.  The token is decrypted on the fly and
        returned in plaintext so the sidecar can sign outbound webhook
        requests; at rest the DB column stays encrypted.

        Visibility scoping is pushed into SQL via ``_visible_agent_ids`` —
        the prior Python-side post-filter scanned every row regardless of
        access.  Admin bypass (``token_teams=None`` AND ``user_email=None``)
        returns public + team configs only (private excluded per PR #4341).
        """
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel

        query = db.query(A2APushNotificationConfig)
        if agent_id is not None:
            query = query.filter(A2APushNotificationConfig.a2a_agent_id == agent_id)
        if task_id is not None:
            query = query.filter(A2APushNotificationConfig.task_id == task_id)

        visible_agent_ids = self._visible_agent_ids(db, user_email, token_teams)
        if not visible_agent_ids:
            return []
        query = query.filter(A2APushNotificationConfig.a2a_agent_id.in_(visible_agent_ids))

        results: List[Dict[str, Any]] = []
        decrypt_failed_ids: List[str] = []
        for cfg in query.all():
            auth_token_plain: Optional[str] = None
            if cfg.auth_token:
                try:
                    decoded = decode_auth(cfg.auth_token)
                    if isinstance(decoded, dict):
                        candidate = decoded.get("token")
                        auth_token_plain = str(candidate) if candidate is not None else None
                    else:
                        decrypt_failed_ids.append(cfg.id)
                except Exception:
                    # A decrypt failure means the column holds either a
                    # legacy cleartext value or ciphertext encrypted with a
                    # rotated key.  In either case we refuse to fall back to
                    # the raw column value — sending ciphertext as a bearer
                    # token would leak it to the webhook endpoint.
                    logger.warning(
                        "Failed to decrypt push-config auth_token for config_id=%s; dispatch will proceed without bearer auth",
                        cfg.id,
                    )
                    auth_token_plain = None
                    decrypt_failed_ids.append(cfg.id)
            results.append(
                {
                    "id": cfg.id,
                    "a2a_agent_id": cfg.a2a_agent_id,
                    "task_id": cfg.task_id,
                    "webhook_url": cfg.webhook_url,
                    "auth_token": auth_token_plain,
                    "events": cfg.events,
                    "enabled": cfg.enabled,
                }
            )

        # Surface an aggregate signal for ops dashboards: a misconfigured
        # AUTH_ENCRYPTION_SECRET makes decrypt failures scale with total
        # dispatches, so we log total-and-count rather than relying on log
        # aggregation to count per-config warnings.
        if decrypt_failed_ids:
            logger.warning(
                "A2A push-config dispatch listing: %d of %d configs had undecryptable auth_token (likely rotated AUTH_ENCRYPTION_SECRET or corrupted rows)",
                len(decrypt_failed_ids),
                len(results),
            )
        return results

    def has_push_config(self, db: Session, agent_id: str, task_id: str, webhook_url: str) -> bool:
        """Return True when a config exists for the ``(agent, task, webhook_url)`` unique key."""
        return self._find_push_config_by_unique_key(db, {"a2a_agent_id": agent_id, "task_id": task_id, "webhook_url": webhook_url}) is not None

    def find_push_config(self, db: Session, agent_id: str, task_id: str, config_id: str) -> Optional[Dict[str, Any]]:
        """Look up one push config scoped by agent, task, and config ID.

        Args:
            db: Database session.
            agent_id: Owning agent ID.
            task_id: Agent-side task ID.
            config_id: Config record ID.

        Returns:
            The config dict (without ``auth_token``), or None if no config matches all three IDs.
        """
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import A2APushNotificationConfigRead  # pylint: disable=import-outside-toplevel

        cfg = (
            db.query(A2APushNotificationConfig)
            .filter(A2APushNotificationConfig.id == config_id, A2APushNotificationConfig.a2a_agent_id == agent_id, A2APushNotificationConfig.task_id == task_id)
            .first()
        )
        if cfg is None:
            return None
        return A2APushNotificationConfigRead.model_validate(cfg).model_dump(mode="json")

    def delete_push_config(self, db: Session, config_id: str, agent_id: Optional[str] = None, task_id: Optional[str] = None) -> bool:
        """Delete a push notification config by ID.

        Args:
            db: Database session.
            config_id: The config record ID to delete.
            agent_id: When set, the config must belong to this agent.
            task_id: When set, the config must belong to this task.

        Returns:
            True if deleted, False if not found.
        """
        # First-Party
        from mcpgateway.db import A2APushNotificationConfig  # pylint: disable=import-outside-toplevel

        query = db.query(A2APushNotificationConfig).filter(A2APushNotificationConfig.id == config_id)
        if agent_id is not None:
            query = query.filter(A2APushNotificationConfig.a2a_agent_id == agent_id)
        if task_id is not None:
            query = query.filter(A2APushNotificationConfig.task_id == task_id)
        cfg = query.first()
        if cfg is None:
            return False
        db.delete(cfg)
        db.commit()
        return True

    def flush_events(self, db: Session, events: List[Dict[str, Any]]) -> int:
        """Batch-insert task events to PG.

        Args:
            db: Database session.
            events: List of event dicts with task_id, event_id, sequence, event_type, and optional payload.

        Returns:
            Number of events inserted.
        """
        # First-Party
        from mcpgateway.db import A2ATaskEvent  # pylint: disable=import-outside-toplevel

        count = 0
        for event_data in events:
            event = A2ATaskEvent(
                a2a_agent_id=event_data.get("a2a_agent_id"),
                task_id=event_data["task_id"],
                event_id=event_data["event_id"],
                sequence=event_data["sequence"],
                event_type=event_data["event_type"],
                payload=event_data.get("payload"),
            )
            db.add(event)
            count += 1
        db.commit()
        return count

    def replay_events(self, db: Session, task_id: str, after_sequence: int, limit: int = 1000) -> List[Dict[str, Any]]:
        """Return events for task_id with sequence > after_sequence.

        Args:
            db: Database session.
            task_id: The task whose events to replay.
            after_sequence: Return only events with sequence greater than this value.
            limit: Maximum number of events to return (default 1000).

        Returns:
            List of serialized event dicts ordered by sequence.
        """
        # First-Party
        from mcpgateway.db import A2ATaskEvent  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import A2ATaskEventRead  # pylint: disable=import-outside-toplevel

        events = db.query(A2ATaskEvent).filter(A2ATaskEvent.task_id == task_id, A2ATaskEvent.sequence > after_sequence).order_by(A2ATaskEvent.sequence).limit(limit).all()
        return [A2ATaskEventRead.model_validate(e).model_dump(mode="json") for e in events]
