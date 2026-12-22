# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/tool_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tool Service Implementation.
This module implements tool management and invocation according to the MCP specification.
It handles:
- Tool registration and validation
- Tool invocation with schema validation
- Tool federation across gateways
- Event notifications for tool changes
- Active/inactive tool management
"""

# Standard
import asyncio
import base64
import binascii
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json  # NOTE: httpx uses stdlib json, not orjson, so response.json() raises json.JSONDecodeError
import logging
import os
import re
import time
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Awaitable, Callable, Collection, Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit, urlunsplit
import uuid

# Third-Party
import anyio
from cpex.framework import (
    GlobalContext,
    HttpHeaderPayload,
    PluginContextTable,
    PluginError,
    PluginMode,
    PluginViolationError,
    ToolHookType,
    ToolPostInvokePayload,
    ToolPreInvokePayload,
)
from cpex.framework.constants import GATEWAY_METADATA, TOOL_METADATA
import httpx
import httpx2
import jsonschema
from jsonschema import Draft4Validator, Draft6Validator, Draft7Validator, validators
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import x_mcp_header_map
import mcp_types as types
import meteorjson as orjson
from pydantic import BaseModel, ValidationError
import referencing.exceptions
from sqlalchemy import and_, delete, desc, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import joinedload, selectinload, Session

# First-Party
from mcpgateway.cache.global_config_cache import global_config_cache
from mcpgateway.common.models import Gateway as PydanticGateway
from mcpgateway.common.models import TextContent, ToolAnnotations, ToolResult
from mcpgateway.common.models import Tool as PydanticTool
from mcpgateway.common.validators import pin_url_to_resolved_ip, SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import fresh_db_session, get_for_update, Permissions, server_tool_association, ToolMetric, ToolMetricsHourly
from mcpgateway.db import Gateway as DbGateway
from mcpgateway.db import Tool as DbTool
from mcpgateway.observability import create_child_span, create_span, inject_trace_context_headers, set_span_attribute, set_span_error, set_span_ok, upstream_request_context
from mcpgateway.plugins.control_telemetry import ControlTelemetryAccumulator, record_control_telemetry
from mcpgateway.plugins.utils import build_request_extensions, record_plugin_metrics
from mcpgateway.schemas import (
    AuthenticationValues,
    mask_sigv4_config,
    RESPONSE_FILTER_VARIABLE,
    ToolCreate,
    ToolMetrics,
    ToolPreviewResponse,
    ToolPreviewTarget,
    ToolPreviewWarning,
    ToolRead,
    ToolUpdate,
    TopPerformer,
)
from mcpgateway.services.a2a_oauth import resolve_a2a_agent_oauth_headers
from mcpgateway.services.a2a_protocol import jsonrpc_error_message, prepare_a2a_invocation, prepare_pinned_a2a_invocation
from mcpgateway.services.a2a_reachability import observation_for, record_a2a_reachability
from mcpgateway.services.audit_trail_service import get_audit_trail_service
from mcpgateway.services.base_service import BaseService
from mcpgateway.services.content_security import ContentSecurityService
from mcpgateway.services.dataplane_publisher.dataplane_publisher import notify_dataplane
from mcpgateway.services.encryption_service import protect_sigv4_config_sync
from mcpgateway.services.event_service import EventService
from mcpgateway.services.http_client_service import get_isolated_http_client
from mcpgateway.services.import_effects import after_import_commit, after_import_commit_sync
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.mcp_apps import is_app_visible_tool, is_model_visible_tool, mcp_apps_enabled, optional_extension_metadata, validate_extension_metadata
from mcpgateway.services.metrics_buffer_service import get_metrics_buffer_service
from mcpgateway.services.metrics_cleanup_service import delete_metrics_in_batches, pause_rollup_during_purge
from mcpgateway.services.metrics_query_service import get_top_performers_combined
from mcpgateway.services.oauth_manager import OAuthManager
from mcpgateway.services.observability_service import current_trace_id, ObservabilityService
from mcpgateway.services.performance_tracker import get_performance_tracker
from mcpgateway.services.structured_logger import get_structured_logger
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.services.token_backends.vault_backend import VaultAuthError, VaultConnectionError
from mcpgateway.services.token_exchange_actor import exchange_cache_variant, exchange_mode, invalidate_actor_token, resolve_actor_token
from mcpgateway.services.token_exchange_cache import TokenExchangeCache
from mcpgateway.services.tool_validation_policy import admit_stored_tool, admit_tool, apply_refusal, check_policy_permission, policy_changed, policy_text, record_policy_change
from mcpgateway.services.upstream_session_registry import downstream_session_id_from_request_context, get_upstream_session_registry, RegistryNotInitializedError, TransportType
from mcpgateway.transports.context import UserContext
from mcpgateway.utils.admin_check import a2a_tool_references_agent, agent_visible_to, is_admin_bypass_granted, is_user_admin
from mcpgateway.utils.cel_runner import CelBusy, CelError, CelSyntaxError, CelTimeout, evaluate_value
from mcpgateway.utils.correlation_id import get_correlation_id
from mcpgateway.utils.create_slug import build_gateway_tool_invocation_name, slugify
from mcpgateway.utils.display_name import generate_display_name
from mcpgateway.utils.error_formatter import PublicValidationError, unexpected_error_detail
from mcpgateway.utils.gateway_access import build_gateway_auth_headers, check_gateway_access, extract_gateway_id_from_headers, GatewayAccessTarget
from mcpgateway.utils.header_filtering import filter_sensitive_headers, is_sensitive_tool_header_name, is_tool_credential_header_name
from mcpgateway.utils.identity_propagation import build_identity_headers, build_identity_meta, IdentitySigningError
from mcpgateway.utils.log_sanitizer import sanitize_for_log
from mcpgateway.utils.mcp_proxy_client import mcp_proxy_client
from mcpgateway.utils.metrics_common import build_top_performers
from mcpgateway.utils.pagination import decode_cursor, encode_cursor, unified_paginate
from mcpgateway.utils.passthrough_headers import compute_passthrough_headers_cached, GATEWAY_MANAGED_AUTH_TYPES
from mcpgateway.utils.portable_credentials import without_file_credentials
from mcpgateway.utils.retry_manager import ResilientHttpClient
from mcpgateway.utils.safe_jsonschema import validate_safely
from mcpgateway.utils.security_cookies import without_gateway_auth_cookies
from mcpgateway.utils.services_auth import decode_auth, encode_auth
from mcpgateway.utils.sigv4 import build_stored_sigv4_auth, build_stored_sigv4_httpx_auth, has_query_signature, sigv4_audit_values, SigV4ConfigError, with_sigv4_auth
from mcpgateway.utils.sqlalchemy_modifier import json_contains_tag_expr
from mcpgateway.utils.ssl_context_cache import build_client_ssl_context, get_cached_ssl_context
from mcpgateway.utils.ssrf_pinning import resolve_pinned_target
from mcpgateway.utils.streamable_http_compat import UpstreamSessionInfo
from mcpgateway.utils.subject_token import extract_inbound_bearer, looks_like_jwt
from mcpgateway.utils.token_exchange_audit import audit_token_exchange
from mcpgateway.utils.trace_context import format_trace_team_scope
from mcpgateway.utils.trace_redaction import is_input_capture_enabled, is_output_capture_enabled, serialize_trace_payload
from mcpgateway.utils.url_auth import apply_query_param_auth, sanitize_exception_message, sanitize_url_for_logging
from mcpgateway.utils.validate_signature import validate_signature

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


# NOTE: downstream session-id extraction lives in upstream_session_registry so
# tool_service, prompt_service, and resource_service share one implementation.
_downstream_session_id_from_request = downstream_session_id_from_request_context


def _get_tool_lookup_cache() -> Any:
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


# Initialize logging service first
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)

_W3C_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def _extract_tenant_id_from_payload(team_id: Any) -> Optional[str]:
    """Extract a valid tenant id from a raw tool payload team_id value.

    Empty strings are treated as absent (None): a zero-length tenant prefix
    would collapse tenant-scoped Redis keys onto the unscoped layout.
    """
    if team_id is not None and not isinstance(team_id, str):
        logger.debug("Ignoring non-string team_id in tool payload: type=%s, value=%r", type(team_id).__name__, team_id)
        return None
    return team_id if team_id else None


def _apply_tool_payload_to_global_context(
    global_context: "GlobalContext",
    tool_gateway_id: Optional[str],
    app_user_email: Optional[str],
    payload_tenant_id: Optional[str],
) -> None:
    """Set upstream catalog identity and fill absent user and tenant values.

    Args:
        global_context: Context reused from middleware or an earlier invocation.
        tool_gateway_id: Upstream MCP catalog UUID, when the tool has a gateway.
        app_user_email: Authenticated caller email.
        payload_tenant_id: Team identity from the resolved tool payload.
    """
    global_context.server_id = tool_gateway_id if tool_gateway_id and isinstance(tool_gateway_id, str) else "unknown"
    if not global_context.user and app_user_email and isinstance(app_user_email, str):
        global_context.user = app_user_email
    if not global_context.tenant_id and payload_tenant_id:
        global_context.tenant_id = payload_tenant_id


def _is_valid_w3c_traceparent(traceparent: str) -> bool:
    """Return whether a traceparent value is safe to propagate into MCP _meta."""
    match = _W3C_TRACEPARENT_RE.fullmatch(traceparent)
    if not match:
        return False

    version, trace_id, span_id, _trace_flags = match.groups()
    if version != "00":
        return False
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return False
    return True


def _sync_meta_traceparent(
    meta_data: Optional[Dict[str, Any]],
    request_headers: Mapping[str, str],
) -> Optional[Dict[str, Any]]:
    """Return metadata whose traceparent matches the final outbound header."""
    traceparent = request_headers.get("traceparent")
    if not traceparent:
        for key, value in request_headers.items():
            if key.lower() == "traceparent" and value:
                traceparent = value
                break
    if not traceparent:
        return meta_data
    if not _is_valid_w3c_traceparent(traceparent):
        return meta_data

    updated_meta = dict(meta_data or {})
    updated_meta["traceparent"] = traceparent
    return updated_meta


def _upstream_call_meta(meta_data: Optional[Dict[str, Any]], carrier: Mapping[str, str]) -> Optional[Dict[str, Any]]:
    """Copy metadata and replace propagation fields with this call's context.

    A caller field is removed only when the carrier supplies its replacement.
    Caller ``baggage`` is always removed, because it bypasses the ``OTEL_BAGGAGE_*`` policy.
    A carrier ``traceparent`` also replaces the caller ``tracestate`` that belongs to it.

    Args:
        meta_data: Caller metadata to preserve without mutation.
        carrier: Current outbound propagation fields.

    Returns:
        Metadata with current trace context and policy-filtered baggage.
    """
    propagation_fields = {"traceparent", "tracestate", "baggage"}
    normalized = {key.lower(): value for key, value in carrier.items() if key.lower() in propagation_fields}
    replaced = {"baggage", *normalized}
    if "traceparent" in normalized:
        replaced.add("tracestate")
    metadata = {key: value for key, value in (meta_data or {}).items() if key.lower() not in replaced}
    metadata = _sync_meta_traceparent(metadata, normalized) or {}
    if "traceparent" in metadata:
        metadata.update(normalized)
    return metadata or None


def _build_pinned_rest_http_client(auth: Optional[httpx.Auth] = None) -> ResilientHttpClient:
    """Build an isolated client for one REST invocation.

    The client reuses the cached default SSL context, so a call does not reload the trust store.

    Args:
        auth: Optional httpx auth attached to the client, such as the SigV4 signer.

    Returns:
        ResilientHttpClient: A single-connection client the caller must close.
    """
    client_args: Dict[str, Any] = {
        "timeout": settings.federation_timeout,
        "verify": False if settings.skip_ssl_verify else get_cached_ssl_context(None),
        "limits": httpx.Limits(max_connections=1, max_keepalive_connections=0),
        "cookies": {},
    }
    if auth is not None:
        client_args["auth"] = auth
    return ResilientHttpClient(client_args=client_args)


# Initialize performance tracker, structured logger, audit trail, and metrics buffer for tool operations
perf_tracker = get_performance_tracker()
structured_logger = get_structured_logger("tool_service")
audit_trail = get_audit_trail_service()
metrics_buffer = get_metrics_buffer_service()

SYSTEM_ACTOR = "system"

_ENCRYPTED_TOOL_HEADER_VALUE_KEY = "_mcpgateway_encrypted_header_value_v1"
_TOOL_HEADER_DATA_KEY = "data"
_TOOL_HEADER_LEGACY_VALUE_KEY = "value"


def _mapping_keys(value: Any) -> Optional[list[str]]:
    """Return sorted mapping keys for diagnostics without exposing values."""
    if isinstance(value, Mapping):
        return sorted(sanitize_for_log(key) for key in value.keys())
    if isinstance(value, BaseModel):
        fields = getattr(value.__class__, "model_fields", None) or getattr(value, "__fields__", None)
        if fields:
            return sorted(sanitize_for_log(key) for key in fields.keys())
        return sorted(sanitize_for_log(key) for key in value.model_dump().keys())
    return None


def _header_payload_keys(value: Any) -> Optional[list[str]]:
    """Return sorted header keys from a CPEX header payload or plain mapping."""
    if value is None:
        return None
    root = getattr(value, "root", value)
    return _mapping_keys(root)


def _log_tool_pre_invoke_result(tool_name: str, original_args: Any, original_headers: Any, pre_result: Any) -> None:
    """Log sanitized TOOL_PRE_INVOKE output shape for plugin diagnostics."""
    try:
        if not logger.isEnabledFor(logging.DEBUG):
            return

        sanitized_tool_name = sanitize_for_log(tool_name)
        modified_payload = getattr(pre_result, "modified_payload", None)
        before_arg_keys = _mapping_keys(original_args)
        before_header_keys = _header_payload_keys(original_headers)

        if modified_payload is None:
            logger.debug(
                "tool_pre_invoke completed for %s: modified_payload=None, arg_keys_before=%s, header_keys_before=%s",
                sanitized_tool_name,
                before_arg_keys,
                before_header_keys,
            )
            return

        after_arg_keys = _mapping_keys(getattr(modified_payload, "args", None))
        after_header_keys = _header_payload_keys(getattr(modified_payload, "headers", None))
        before_arg_set = set(before_arg_keys or [])
        after_arg_set = set(after_arg_keys or [])
        before_header_set = set(before_header_keys or [])
        after_header_set = set(after_header_keys or [])
        modified_name = sanitize_for_log(getattr(modified_payload, "name", None))

        logger.debug(
            "tool_pre_invoke completed for %s: modified_payload=True, modified_name=%s, "
            "arg_keys_before=%s, arg_keys_after=%s, removed_arg_keys=%s, added_arg_keys=%s, "
            "header_keys_before=%s, header_keys_after=%s, removed_header_keys=%s, added_header_keys=%s",
            sanitized_tool_name,
            modified_name,
            before_arg_keys,
            after_arg_keys,
            sorted(before_arg_set - after_arg_set),
            sorted(after_arg_set - before_arg_set),
            before_header_keys,
            after_header_keys,
            sorted(before_header_set - after_header_set),
            sorted(after_header_set - before_header_set),
        )
    except Exception:  # noqa: BLE001
        try:
            logger.debug("tool_pre_invoke diagnostic logging failed", exc_info=False)
        except Exception:  # noqa: BLE001  # nosec B110
            pass


def _gateway_bind_check_needed(tool: Any, url: Any, auth: Any, integration_type: Optional[str], endpoint: Optional[str] = None) -> bool:
    """Return True when a change to a gateway-bound tool must pass the gateway bind check again.

    Args:
        tool: Stored tool.
        url: New URL, or None when unchanged.
        auth: New auth, or None when unchanged.
        integration_type: New integration type, or None when unchanged.
        endpoint: New gateway-relative endpoint, or None when unchanged.

    Returns:
        True when the change sets the auth, changes the URL, changes the endpoint, or changes the integration type.

    Examples:
        >>> from types import SimpleNamespace
        >>> stored = SimpleNamespace(url="https://a.example/x", integration_type="REST")
        >>> _gateway_bind_check_needed(stored, "https://a.example/x", None, "REST")
        False
        >>> _gateway_bind_check_needed(stored, "https://b.example/x", None, None)
        True
        >>> _gateway_bind_check_needed(stored, None, None, "MCP")
        True
        >>> _gateway_bind_check_needed(SimpleNamespace(url=None, endpoint="/a", integration_type="REST"), None, None, None, "/b")
        True
    """
    return (
        (url is not None and str(url) != tool.url)
        or (endpoint is not None and endpoint != getattr(tool, "endpoint", None))
        or auth is not None
        or (integration_type is not None and integration_type != tool.integration_type)
    )


def _delegation_bind_flags(inherits_credential: bool, uses_endpoint: bool) -> Dict[str, bool]:
    """Return the gateway bind check flags that a delegating tool sets.

    Args:
        inherits_credential: The tool inherits the credential of its gateway.
        uses_endpoint: The tool resolves a relative endpoint against its gateway URL.

    Returns:
        The ``require_inheritable`` and ``require_url`` flags that apply. Flags that do not apply are omitted.

    Examples:
        >>> _delegation_bind_flags(False, False)
        {}
        >>> _delegation_bind_flags(True, True)
        {'require_inheritable': True, 'require_url': True}
    """
    flags: Dict[str, bool] = {}
    if inherits_credential:
        flags["require_inheritable"] = True
    if uses_endpoint:
        flags["require_url"] = True
    return flags


def _inherits_gateway_sigv4(tool_auth_type: Optional[str], tool_sigv4_config: Any, gateway_auth_type: Optional[str]) -> bool:
    """Return whether the tool uses the gateway's SigV4 configuration."""
    return tool_auth_type == "sigv4" and not tool_sigv4_config and gateway_auth_type == "sigv4"


def _gateway_credential_at_stake(gateway_auth_type: Optional[str], gateway_oauth_config: Optional[Dict[str, Any]], inherits_gateway_sigv4: bool, identity_propagation: Any) -> bool:
    """Return True when a REST tool would receive a gateway credential at its own URL.

    The three credentials are the token-exchange retry, the inherited SigV4 signature,
    and identity claims with the gateway as audience.

    Args:
        gateway_auth_type: Gateway auth type.
        gateway_oauth_config: Gateway OAuth config.
        inherits_gateway_sigv4: The tool signs with the gateway SigV4 credential.
        identity_propagation: Gateway identity propagation config. Without one, the global setting applies.

    Returns:
        True when at least one gateway credential applies to the call.

    Examples:
        >>> _gateway_credential_at_stake("bearer", None, False, {"enabled": False})
        False
        >>> _gateway_credential_at_stake("oauth", {"grant_type": "token-exchange"}, False, None)
        True
        >>> _gateway_credential_at_stake("oauth", {"grant_type": "client_credentials"}, False, {"enabled": False})
        False
        >>> _gateway_credential_at_stake(None, None, True, None)
        True
        >>> _gateway_credential_at_stake(None, None, False, {"enabled": True})
        True
    """
    token_exchange = gateway_auth_type == "oauth" and isinstance(gateway_oauth_config, dict) and gateway_oauth_config.get("grant_type") == "token-exchange"
    identity_enabled = (identity_propagation or {}).get("enabled", settings.identity_propagation_enabled)
    return token_exchange or inherits_gateway_sigv4 or bool(identity_enabled)


_WITHHELD_CACHE_CAPACITY = 1024
_DENIAL_CACHE_TTL = 5.0
_withheld_credential_logged: OrderedDict[Tuple[str, str], None] = OrderedDict()
_credential_denials: OrderedDict[Tuple[str, str], Tuple[float, Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]]] = OrderedDict()


def _log_gateway_credential_withheld(tool_id: str, gateway_id: str) -> None:
    """Log a withheld credential; eviction permits a later log for the same pair.

    Args:
        tool_id: Tool id.
        gateway_id: Gateway id.
    """
    key = (tool_id, gateway_id)
    if key in _withheld_credential_logged:
        _withheld_credential_logged.move_to_end(key)
        return
    _withheld_credential_logged[key] = None
    if len(_withheld_credential_logged) > _WITHHELD_CACHE_CAPACITY:
        _withheld_credential_logged.popitem(last=False)
    logger.info(
        "Gateway credential withheld from REST tool %s: its owner may not use gateway %s",
        SecurityValidator.sanitize_log_message(tool_id),
        SecurityValidator.sanitize_log_message(gateway_id),
    )


def _identity_signing_failure(audience: Any, exc: IdentitySigningError) -> "ToolInvocationError":
    """Log an identity signing failure and map it to a tool invocation error.

    Args:
        audience: Gateway or tool identifier the claims were signed for.
        exc: The signing failure.

    Returns:
        The error to raise.
    """
    logger.error("Identity claim signing is misconfigured for %s: %s", audience, exc)
    return ToolInvocationError("Identity claim signing is misconfigured for the tool gateway")


def _is_encrypted_tool_header_value(value: Any) -> bool:
    """Return whether a header value uses encrypted envelope format.

    Args:
        value: Header value candidate.

    Returns:
        ``True`` when value is an encrypted envelope mapping.
    """
    return isinstance(value, dict) and isinstance(value.get(_ENCRYPTED_TOOL_HEADER_VALUE_KEY), str)


def _encrypt_tool_header_value(value: Any, existing_value: Any = None) -> Any:
    """Encrypt a single sensitive tool header value.

    Args:
        value: Incoming header value from payload.
        existing_value: Existing stored value used for masked-value merges.

    Returns:
        Encrypted envelope, preserved existing value, or ``None`` when cleared.
    """
    if value is None or value == "":
        return value

    if value == settings.masked_auth_value:
        if _is_encrypted_tool_header_value(existing_value):
            return existing_value
        if existing_value in (None, ""):
            return None
        return _encrypt_tool_header_value(existing_value, None)

    if _is_encrypted_tool_header_value(value):
        return value

    encrypted = encode_auth({_TOOL_HEADER_DATA_KEY: str(value)})
    return {_ENCRYPTED_TOOL_HEADER_VALUE_KEY: encrypted}


def _protect_tool_headers_for_storage(headers: Optional[Dict[str, Any]], existing_headers: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Encrypt sensitive tool header values before persistence.

    Args:
        headers: Incoming tool headers payload.
        existing_headers: Existing stored headers used for masked-value merges.

    Returns:
        Header mapping with sensitive values protected for storage, or ``None``.
    """
    if headers is None:
        return None
    if not isinstance(headers, dict):
        return None

    existing_by_lower: Dict[str, Any] = {}
    if isinstance(existing_headers, dict):
        for key, existing_value in existing_headers.items():
            existing_by_lower[str(key).strip().lower()] = existing_value

    protected: Dict[str, Any] = {}
    for key, value in headers.items():
        if is_sensitive_tool_header_name(key):
            existing_value = existing_by_lower.get(str(key).strip().lower())
            protected[key] = _encrypt_tool_header_value(value, existing_value)
        else:
            protected[key] = value
    return protected


def _decrypt_tool_header_value(value: Any) -> Any:
    """Decrypt a single tool header envelope when possible.

    Args:
        value: Stored header value, possibly encrypted.

    Returns:
        Decrypted plain value when envelope is valid, else original value.
    """
    if not _is_encrypted_tool_header_value(value):
        return value

    encrypted_payload = value.get(_ENCRYPTED_TOOL_HEADER_VALUE_KEY)
    if not encrypted_payload:
        return value

    try:
        decoded = decode_auth(encrypted_payload)
        if isinstance(decoded, dict):
            if _TOOL_HEADER_DATA_KEY in decoded:
                return decoded[_TOOL_HEADER_DATA_KEY]
            if _TOOL_HEADER_LEGACY_VALUE_KEY in decoded:
                return decoded[_TOOL_HEADER_LEGACY_VALUE_KEY]
    except Exception as exc:
        logger.warning("Failed to decrypt tool header value: %s", exc)
    return value


def _decrypt_tool_headers_for_runtime(headers: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Decrypt tool header map for runtime outbound requests.

    Args:
        headers: Stored header mapping.

    Returns:
        Header mapping with encrypted values decrypted where possible.
    """
    if not isinstance(headers, dict):
        return {}
    # Strip invisible Unicode format characters left over in a header value stored
    # before this validation existed, so runtime outbound requests self-heal without
    # requiring a manual re-save.
    return {key: SecurityValidator.sanitize_credential_value(_decrypt_tool_header_value(value)) for key, value in headers.items()}


def _mask_a2a_tool_headers(headers: Dict[str, Any]) -> Dict[str, Any]:
    """Return the header values callers can send back for a derived tool."""
    return {key: settings.masked_auth_value if is_sensitive_tool_header_name(key) or _is_encrypted_tool_header_value(value) else value for key, value in headers.items()}


#: Top-level keys that the MCP ``CallToolResult`` envelope admits (including
#: the gateway's internal snake-case aliases). Any dict with keys outside
#: this set is treated as a business payload rather than an MCP envelope.
#: See :func:`_looks_like_mcp_envelope`.
_MCP_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "content",
        "isError",
        "is_error",
        "structuredContent",
        "structured_content",
        "_meta",
        "meta",
    }
)


def _looks_like_mcp_envelope(payload: dict) -> bool:
    """Return ``True`` when a dict strongly resembles an MCP ``CallToolResult`` envelope.

    Used by :meth:`ToolService._coerce_to_tool_result` to decide whether a
    raw dict should be promoted to a ``ToolResult`` via
    ``ToolResult.model_validate``. The check has two layers:

    1. **No unknown top-level keys.** ``ToolResult`` inherits
       ``BaseModelWithConfigDict``, which uses Pydantic's default
       ``extra="ignore"`` — any sibling field not declared on the model
       is **silently dropped** at validation time. Without this first
       check, a REST payload like
       ``{"content": [{"type": "text", "text": "ok"}], "isError": false,
       "recognitionId": "rec-1"}`` would model-validate cleanly and lose
       ``recognitionId`` without warning (Codex-flagged regression).
       So we reject any dict whose keys aren't a subset of
       :data:`_MCP_ENVELOPE_KEYS`.

    2. **At least one positive MCP signal.** Even when the key set is a
       valid subset, we require at least one MCP-specific marker —
       either ``isError``/``is_error``, ``structuredContent``/
       ``structured_content``, or ``content`` holding MCP ``ContentBlock``-
       shaped items (dicts with a string ``type``). This stops a
       minimal ``{"content": "plain text"}`` shape, which *could* be a
       REST payload that coincidentally uses an allowed key name, from
       being interpreted as MCP.

    Both checks must pass. A REST business payload like
    ``{"content": [{"widget": "x"}], "id": 1}`` fails check (1) (``id`` is
    not an MCP envelope key); a minimal ``{"content": "hello"}`` fails
    check (2) (no positive marker); both are therefore correctly treated
    as opaque JSON by the caller.

    Args:
        payload: The dict candidate.

    Returns:
        ``True`` if the dict is confidently an MCP envelope and safe to
        round-trip through ``ToolResult.model_validate`` without losing
        sibling fields, else ``False``.
    """
    keys = payload.keys()
    # Layer 1: reject if there are any keys outside the envelope schema.
    # This is what guards against silent field-dropping for business payloads
    # that happen to include ``content`` / ``isError`` among other fields.
    if not keys <= _MCP_ENVELOPE_KEYS:
        return False
    # Layer 2: require a positive MCP signal so we don't misclassify
    # anonymous REST bodies that merely happen to use a subset of allowed keys.
    if "isError" in keys or "is_error" in keys:
        return True
    if "structuredContent" in keys or "structured_content" in keys:
        return True
    content = payload.get("content")
    if isinstance(content, list) and content and all(isinstance(item, dict) and isinstance(item.get("type"), str) for item in content):
        return True
    return False


def _safe_type_name(obj: Any) -> str:
    """Return ``type(obj).__name__``, or a sentinel if that itself raises.

    Used inside :meth:`ToolService._coerce_to_tool_result`'s last-resort
    fallback so logging and diagnostic text on a pathological object
    (broken proxy, ``__class__`` descriptor that raises, etc.) cannot
    themselves raise and escape the "always returns a valid
    ``ToolResult``" invariant.
    """
    try:
        return type(obj).__name__
    except Exception:  # pylint: disable=broad-except
        return "<untypeable>"


def _safe_text_repr(obj: Any, fallback_type: str) -> str:
    """Coerce an arbitrary object to a non-raising text representation.

    Tries ``str(obj)``, then ``repr(obj)``, then ``f"<{fallback_type}
    object>"``, and finally a fixed sentinel. Used by the opaque-JSON
    last-resort branch of
    :meth:`ToolService._coerce_to_tool_result` — neither ``str`` nor
    ``repr`` is guaranteed to succeed on arbitrary Python objects (a
    class can override either to raise), and without this staged
    fallback a malicious or simply buggy payload could escape the
    helper and break the "never raises" contract downstream code relies
    on.

    Args:
        obj: The payload to stringify.
        fallback_type: Pre-computed type name used in the third-tier
            sentinel; keeps ``type().__name__`` out of this function's
            hot path since it has its own :func:`_safe_type_name`
            guard upstream.

    Returns:
        A ``str``. Never raises.
    """
    try:
        text = str(obj)
        if isinstance(text, str):
            return text
    except Exception:  # pylint: disable=broad-except  # nosec B110
        pass
    try:
        text = repr(obj)
        if isinstance(text, str):
            return text
    except Exception:  # pylint: disable=broad-except  # nosec B110
        pass
    # ``fallback_type`` came from ``_safe_type_name`` so it's
    # guaranteed to be a ``str`` already.
    return f"<{fallback_type} object (unrepresentable)>"


def _handle_json_parse_error(response, error, is_error_response: bool = False) -> list[TextContent]:
    """Build the error content reported when a REST response body is not valid JSON.

    Logs the failure and returns a single ``TextContent`` describing the parse error
    and the (possibly truncated) body. Callers use the result directly as
    ``ToolResult.content`` with ``is_error=True``. On the 2xx success path that only
    happens when the tool declares an ``outputSchema``; otherwise the raw text is
    passed through as a successful result. Never pass the result to
    ``apply_response_filter``: ``TextContent`` is not JSON-serializable, so the filter
    fails and replaces this message with a generic jsonpath error.

    Args:
        response: The HTTP response object with .text attribute
        error: The exception that was raised during JSON parsing
        is_error_response: If True, logs as "error response", else "response"

    Returns:
        A one-element list holding the error ``TextContent``; the body is truncated
        to ``REST_RESPONSE_TEXT_MAX_LENGTH`` characters.
    """
    msg = "error response" if is_error_response else "response"
    if not response.text:
        logger.warning("Failed to parse JSON %s: %s. Response body was empty.", msg, error)
        return [TextContent(type="text", text="Empty response body")]

    max_length = settings.rest_response_text_max_length
    text = response.text[:max_length] if len(response.text) > max_length else response.text

    if len(response.text) > max_length:
        logger.warning("Failed to parse JSON %s: %s. Response truncated from %s to %s characters.", msg, error, len(response.text), max_length)
        error_message = f"Response body is not valid JSON: {error}. Showing the first {max_length} of {len(response.text)} characters:\n{text}"
    else:
        logger.warning("Failed to parse JSON %s: %s", msg, error)
        error_message = f"Response body is not valid JSON: {error}.\n{text}"

    return [TextContent(type="text", text=error_message)]


# SECURITY: JSON Schemas validated here are tool-controlled data — a federated tool ships its
# own input/output schema — and jsonschema's default registry resolves remote ``$ref`` URIs by
# fetching them with ``urllib.request.urlopen``. That is an SSRF primitive reachable from the
# preview route and from every live invocation. Two layers close it: non-local refs are refused
# outright, by ``_assert_local_refs_only`` below, before any validator sees the schema; and
# ``validate_safely`` (``mcpgateway.utils.safe_jsonschema``) builds every validator — inline and
# inside the sandbox worker — against the module-level ``_NO_RETRIEVE_REGISTRY``, an empty
# ``referencing.Registry()`` that holds only the bundled metaschemas and has no ``retrieve``
# callable, so any residual resolution attempt raises ``referencing.exceptions.Unresolvable``
# instead of hitting the network.

# Every keyword whose value is a reference URI, across the drafts we accept.
_REFERENCE_KEYWORDS = ("$ref", "$dynamicRef", "$recursiveRef")


def _assert_local_refs_only(schema: Any) -> None:
    """Refuse a schema that references anything outside its own document.

    Walks the whole schema (iteratively, so a deeply nested schema cannot exhaust the
    stack) and rejects any reference keyword whose value is not a same-document pointer,
    anchor, or the empty self-reference. Anything else — ``https://``, ``file://``, or a
    relative path resolved against a base URI — would make validation fetch a URL.

    Args:
        schema: The parsed JSON Schema (or any sub-node of one).

    Raises:
        jsonschema.exceptions.SchemaError: If a non-local reference is present.
    """
    stack: List[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            for keyword in _REFERENCE_KEYWORDS:
                ref = node.get(keyword)
                if isinstance(ref, str) and ref and not ref.startswith("#"):
                    raise jsonschema.exceptions.SchemaError(f"Refusing to resolve non-local {keyword} '{ref}': only same-document references (starting with '#') are supported.")
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


@lru_cache(maxsize=128)
def _get_validator_class_and_check(schema_json: str) -> Tuple[type, dict]:
    """Cache schema validation and validator class selection.

    This caches the expensive operations:
    1. Deserializing the schema
    2. Selecting the appropriate validator class based on $schema
    3. Checking the schema is valid

    Supports multiple JSON Schema drafts by using fallback validators when the
    auto-detected validator fails. This handles schemas using older draft features
    (e.g., Draft 4 style exclusiveMinimum: true) that are invalid in newer drafts.

    Args:
        schema_json: Canonical JSON string of the schema (used as cache key).

    Returns:
        Tuple of (validator_class, schema_dict) ready for instantiation.

    Raises:
        jsonschema.exceptions.SchemaError: If the schema references anything outside its
            own document (see :func:`_assert_local_refs_only`) or no validator accepts it.
    """
    schema = orjson.loads(schema_json)

    # Refuse non-local $refs before any validator sees the schema (SSRF guard).
    _assert_local_refs_only(schema)

    # First try auto-detection based on $schema
    validator_cls = validators.validator_for(schema)
    try:
        validator_cls.check_schema(schema)
        return validator_cls, schema
    except jsonschema.exceptions.SchemaError:
        pass

    # Fallback: try older drafts that may accept schemas with legacy features
    # (e.g., Draft 4/6 style boolean exclusiveMinimum/exclusiveMaximum)
    for fallback_cls in [Draft7Validator, Draft6Validator, Draft4Validator]:
        try:
            fallback_cls.check_schema(schema)
            return fallback_cls, schema
        except jsonschema.exceptions.SchemaError:
            continue

    # If no validator accepts the schema, use the original and let it fail
    # with a clear error message during validation
    validator_cls.check_schema(schema)
    return validator_cls, schema


def _canonicalize_schema(schema: dict) -> str:
    """Create a canonical JSON string of a schema for use as a cache key.

    Args:
        schema: The JSON Schema dictionary.

    Returns:
        Canonical JSON string with sorted keys.
    """
    return orjson.dumps(schema, option=orjson.OPT_SORT_KEYS).decode()


def _validate_with_cached_schema(instance: Any, schema: dict) -> None:
    """Validate instance against schema using the cached validator class.

    Reuses the cached validator class and schema check, then delegates the actual
    validation to ``validate_safely``, which runs it inline for a regex-free schema and
    behind a killable sandbox process for a schema that carries a regex keyword.

    Args:
        instance: The data to validate.
        schema: The JSON Schema to validate against.

    Raises:
        jsonschema.exceptions.ValidationError: If validation fails, or if the sandbox path
            could not complete safely (timeout, busy pool, broken pool, an oversized
            instance, unserializable input, or the sandbox being unavailable) — ``validate_safely``
            never fails open.
        jsonschema.exceptions.SchemaError: If the schema itself is invalid or carries a
            non-local ``$ref``.
        referencing.exceptions.Unresolvable: If a reference cannot be resolved from the
            in-memory registry (never fetched over the network).
    """
    schema_json = _canonicalize_schema(schema)
    validator_cls, checked_schema = _get_validator_class_and_check(schema_json)
    # Validation runs behind a process boundary when the schema carries a regex keyword,
    # because jsonschema reaches Python's backtracking engine from several places and a
    # non-terminating match holds the GIL for the whole worker.
    validate_safely(instance, checked_schema, validator_cls)


def _validate_tool_input_arguments(arguments: Dict[str, Any], input_schema: Optional[Dict[str, Any]]) -> Optional[str]:
    """Validate candidate arguments against a tool's input schema.

    Shared by ``ToolService.invoke_tool`` (live invocation) and
    ``ToolService.preview_tool_invocation`` (dry-run, #5629) via
    ``ToolService._resolve_tool_for_invocation`` so the two can never disagree about
    whether a given set of arguments is acceptable.

    Schemas are tool-controlled, so this fails closed on a schema that reaches outside its
    own document: a non-local ``$ref`` is rejected up front and an unresolvable reference
    is reported as a validation failure rather than being fetched over the network.

    Args:
        arguments: Candidate arguments to validate.
        input_schema: The tool's JSON input schema, if any.

    Returns:
        None if ``arguments`` validate cleanly (or there is no schema to check against),
        otherwise the ``str()`` of the ``jsonschema``/``referencing`` validation, schema,
        or reference-resolution error.
    """
    if not input_schema:
        return None
    try:
        _validate_with_cached_schema(arguments, input_schema)
    except (jsonschema.exceptions.ValidationError, jsonschema.exceptions.SchemaError, referencing.exceptions.Unresolvable) as exc:
        return str(exc)
    return None


class ResponseFilterError(Exception):
    """A tool's response filter produced no result.

    ``str(exc)`` is the message to return to the caller. ``detail`` is the engine's
    reason, for the log only. ``warning`` marks the retryable cases, a timeout and a
    busy sandbox, which are logged at WARNING rather than ERROR.
    """

    def __init__(self, message: str, detail: str = "", warning: bool = False) -> None:
        """Record the caller-facing message and the log-only detail.

        Args:
            message: Text safe to return to the caller.
            detail: The engine's reason, kept out of the response.
            warning: True when the failure is transient and worth retrying.
        """
        super().__init__(message)
        self.detail = detail
        self.warning = warning


def apply_response_filter(data, expression=""):
    """Apply a tool's response filter, a CEL expression, to its response.

    The expression sees the response as ``response`` and may return any JSON
    value. It runs in the sandboxed CEL runner, which owns compilation, caching
    and the worker pool.

    Args:
        data (str, dict, list): The response. A string is parsed as JSON first.
        expression (str): The CEL expression.

    Returns:
        The value the expression produced, or ``data`` unchanged when there is no filter.

    Raises:
        ResponseFilterError: If the response is not JSON data, or the filter times out,
            does not compile, or fails to evaluate.

    Examples:
        >>> apply_response_filter('{"a": 1, "b": 2}', 'response.a')
        1
        >>> apply_response_filter({'a': 1, 'b': 2}, 'response.b')
        2
        >>> apply_response_filter('[{"a": 1}, {"a": 2}]', 'response.map(x, x.a)')
        [1, 2]
        >>> apply_response_filter('not a json', 'response.a')
        Traceback (most recent call last):
        ...
        mcpgateway.services.tool_service.ResponseFilterError: Invalid JSON string provided.
        >>> apply_response_filter({'a': 1}, '')
        {'a': 1}
    """
    expression = str(expression or "").strip()
    if not expression:
        return data
    if isinstance(data, str):
        try:
            data = orjson.loads(data)
        except orjson.JSONDecodeError as exc:
            raise ResponseFilterError("Invalid JSON string provided.") from exc
    elif not isinstance(data, (dict, list)):
        raise ResponseFilterError("Input data must be a JSON string, dictionary, or list.")
    try:
        return evaluate_value(expression, {RESPONSE_FILTER_VARIABLE: data})
    except CelTimeout as exc:
        raise ResponseFilterError("jsonpath filter exceeded the execution time limit", detail=str(exc), warning=True) from exc
    except CelBusy as exc:
        raise ResponseFilterError("jsonpath filter sandbox is busy, try again", detail=str(exc), warning=True) from exc
    except CelSyntaxError as exc:
        raise ResponseFilterError("jsonpath filter is not a valid CEL expression", detail=str(exc)) from exc
    except CelError as exc:
        raise ResponseFilterError("Error applying jsonpath filter", detail=str(exc)) from exc


def _filter_error_content(exc: ResponseFilterError, tool_name: str) -> list:
    """Log a failed response filter against its tool and return the error content for the caller.

    Args:
        exc: The failure raised by ``apply_response_filter``.
        tool_name: The tool whose filter failed.

    Returns:
        A single ``TextContent`` holding the caller-safe message.
    """
    log = logger.warning if exc.warning else logger.error
    log("Response filter of tool %s failed: %s. %s", sanitize_for_log(tool_name), exc, sanitize_for_log(exc.detail))
    return [TextContent(type="text", text=str(exc))]


def _as_content_blocks(value: Any) -> list:
    """Turn a filter result into MCP content blocks.

    ``ToolResult.content`` must be a list of content blocks. A result that
    already is a list is returned as is. Any other value becomes one text block
    holding the value as JSON.

    Args:
        value: The value the filter returned.

    Returns:
        A list of content blocks.
    """
    if isinstance(value, list) and value:
        try:
            return ToolResult(content=value).content
        except ValidationError:
            pass
    return [TextContent(type="text", text=orjson.dumps(value).decode())]


_VALID_HTTP_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.0-9A-Z^_`a-z|~]+$")


_INVALID_HEADER_VALUE_CHARS = re.compile(r"[\r\n\x00]")


def _validate_mapping_contents(mapping: dict, label: str, tool_name: str) -> dict[str, str]:
    """Validate that a mapping dict contains only string keys and string values.

    Raises:
        ToolInvocationError: If the mapping contains non-string keys or values.
    """
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()):
        raise ToolInvocationError(f"Tool '{tool_name}' has invalid {label}: non-string keys or values. Check the tool's {label} configuration.")
    return mapping


def _substitute_url_template(tool_url: str, payload: dict[str, Any]) -> str:
    """Fill ``{param}`` placeholders in a REST tool URL with percent-encoded argument values.

    Each value becomes one path segment or one query value. The helper removes every
    substituted key from ``payload``.

    Args:
        tool_url: URL template that can hold ``{param}`` placeholders.
        payload: Tool arguments. The helper pops each substituted key.

    Returns:
        The URL with every placeholder replaced.

    Raises:
        ToolInvocationError: If an argument is missing, holds a dot segment, or already holds a percent-encoded sequence.

    Examples:
        >>> _substitute_url_template("https://h/v1/users/{id}/public", {"id": "42#"})
        'https://h/v1/users/42%23/public'
    """
    if "{" not in tool_url or "}" not in tool_url:
        return tool_url
    final_url = tool_url
    for param in dict.fromkeys(re.findall(r"\{(\w+)\}", tool_url)):
        if param not in payload:
            raise ToolInvocationError(f"Required URL parameter '{param}' not found in arguments")
        text = str(payload.pop(param))
        if any(part in (".", "..") for part in re.split(r"[/\\]", text)):
            raise ToolInvocationError(f"URL parameter '{param}' must not contain dot segments")
        if unquote(text) != text:
            raise ToolInvocationError(f"URL parameter '{param}' must not contain percent-encoded sequences")
        final_url = final_url.replace(f"{{{param}}}", quote(text, safe=""))
    return final_url


_INHERITABLE_GATEWAY_AUTH_TYPES = frozenset({"basic", "bearer", "authheaders", "oauth"})
_INHERITABLE_OAUTH_GRANT_TYPES = frozenset({"client_credentials", "password"})


def gateway_supports_credential_inheritance(auth_type: Optional[str], oauth_config: Optional[dict]) -> bool:
    """Tell whether a REST tool can inherit the credential of a gateway.

    A tool inherits a static header credential or an OAuth token that the gateway fetches
    without a user. Query-parameter, SigV4, token-exchange and authorization-code
    credentials are not inheritable.

    Args:
        auth_type: Authentication type of the gateway.
        oauth_config: OAuth configuration of the gateway.

    Returns:
        True when the gateway credential can serve a REST tool.

    Examples:
        >>> gateway_supports_credential_inheritance("bearer", None)
        True
        >>> gateway_supports_credential_inheritance("oauth", {"grant_type": "client_credentials"})
        True
        >>> gateway_supports_credential_inheritance("oauth", {})
        True
        >>> gateway_supports_credential_inheritance("oauth", {"grant_type": "authorization_code"})
        False
        >>> gateway_supports_credential_inheritance("sigv4", None)
        False
        >>> gateway_supports_credential_inheritance(None, None)
        False
    """
    if auth_type not in _INHERITABLE_GATEWAY_AUTH_TYPES:
        return False
    if auth_type == "oauth":
        grant_type = oauth_config.get("grant_type", "client_credentials") if isinstance(oauth_config, dict) else "client_credentials"
        return grant_type in _INHERITABLE_OAUTH_GRANT_TYPES
    return True


def _resolve_gateway_endpoint(gateway_url: Optional[str], endpoint: str) -> str:
    """Join a gateway-relative tool endpoint to the gateway URL.

    The gateway path stays as a prefix. The endpoint query stays on the result.

    Args:
        gateway_url: URL of the gateway that owns the tool.
        endpoint: Validated endpoint path, with an optional query.

    Returns:
        The absolute tool URL.

    Raises:
        ToolInvocationError: If the gateway URL is missing, relative, or holds a query or fragment.

    Examples:
        >>> _resolve_gateway_endpoint("https://api.example.com", "/v1/items/{id}")
        'https://api.example.com/v1/items/{id}'
        >>> _resolve_gateway_endpoint("https://api.example.com/base/", "/v1/items?expand=true")
        'https://api.example.com/base/v1/items?expand=true'
        >>> _resolve_gateway_endpoint("https://api.example.com/?k=v", "/v1")
        Traceback (most recent call last):
            ...
        mcpgateway.services.tool_service.ToolInvocationError: The gateway URL must not hold a query or fragment when a tool uses an endpoint
        >>> _resolve_gateway_endpoint(None, "/v1")
        Traceback (most recent call last):
            ...
        mcpgateway.services.tool_service.ToolInvocationError: The gateway has no URL to resolve the tool endpoint against
    """
    if not gateway_url:
        raise ToolInvocationError("The gateway has no URL to resolve the tool endpoint against")
    base = urlsplit(gateway_url)
    if not base.scheme or not base.netloc:
        raise ToolInvocationError("The gateway URL is not absolute")
    if base.query or base.fragment:
        raise ToolInvocationError("The gateway URL must not hold a query or fragment when a tool uses an endpoint")
    endpoint_path, _, endpoint_query = endpoint.partition("?")
    return urlunsplit((base.scheme, base.netloc, base.path.rstrip("/") + endpoint_path, endpoint_query, ""))


def _declared_endpoint(tool: Any) -> Optional[str]:
    """Return the gateway-relative endpoint that a tool payload declares.

    Args:
        tool: Tool create or update payload.

    Returns:
        The endpoint when it is a string, otherwise None.

    Examples:
        >>> from types import SimpleNamespace
        >>> _declared_endpoint(SimpleNamespace(endpoint="/v1/items"))
        '/v1/items'
        >>> _declared_endpoint(SimpleNamespace(endpoint=None)) is None
        True
        >>> _declared_endpoint(object()) is None
        True
    """
    endpoint = getattr(tool, "endpoint", None)
    return endpoint if isinstance(endpoint, str) else None


def _validate_header_mapping_targets(mapping: dict[str, str], tool_name: str) -> None:
    """Validate that header mapping target names are safe and well-formed.

    Raises:
        ToolInvocationError: If any target header name is sensitive or malformed.
    """
    for target_header in mapping.values():
        if is_sensitive_tool_header_name(target_header):
            raise ToolInvocationError(f"header_mapping for tool '{tool_name}' targets sensitive header {repr(target_header[:64])}")
        if not _VALID_HTTP_HEADER_NAME.match(target_header):
            raise ToolInvocationError(f"header_mapping for tool '{tool_name}' contains invalid header name {repr(target_header[:64])}")


def apply_mapping_into_target(data_obj: dict, mapping_obj: dict | None, target_obj: dict | None = None) -> dict:
    """Map fields from data_obj whose keys appear in mapping_obj, renaming them per mapping_obj's values, and merge into target_obj.

    Only data_obj keys present in mapping_obj are included; unmapped keys are excluded from the result.
    If mapping_obj is None or empty, returns target_obj unchanged.
    If no target_obj is provided, an empty dict is used as the base.

    Args:
        data_obj: Source data whose keys may be mapped.
        mapping_obj: Key-renaming map (old_key -> new_key), or None/empty to skip mapping.
        target_obj: Base dict to merge mapped entries into. Mapped entries overwrite on collision.

    Returns:
        A new dict containing all entries from target_obj plus renamed entries from data_obj.
    """

    if target_obj is None:
        target_obj = {}

    if not mapping_obj:
        return target_obj

    if logger.isEnabledFor(logging.DEBUG):
        dropped = {k for k in data_obj if k not in mapping_obj}
        if dropped:
            structured_logger.log(level="DEBUG", message=f"apply_mapping_into_target: unmapped keys excluded: {sorted(dropped)}", component="tool_service")

    return {**target_obj, **{mapping_obj[k]: v for k, v in data_obj.items() if k in mapping_obj}}


# Result ``_meta`` key under which the gateway reports the JSON-RPC error code of the
# failure its upstream call raised: the code the upstream answered with, or the one the
# SDK client made up for a transport fault (the result text says which). The failure
# itself is still an ``isError`` result (one shape for every tool failure, in both eras).
TOOL_ERROR_CODE = "io.contextforge/errorCode"


class ToolError(Exception):
    """Base class for tool-related errors.

    Examples:
        >>> from mcpgateway.services.tool_service import ToolError
        >>> err = ToolError("Something went wrong")
        >>> str(err)
        'Something went wrong'
    """


class ToolNotFoundError(ToolError):
    """Raised when a requested tool is not found.

    Examples:
        >>> from mcpgateway.services.tool_service import ToolNotFoundError
        >>> err = ToolNotFoundError("Tool xyz not found")
        >>> str(err)
        'Tool xyz not found'
        >>> isinstance(err, ToolError)
        True
    """


class ToolNameConflictError(ToolError):
    """Raised when a tool name conflicts with existing (active or inactive) tool."""

    def __init__(self, name: str, enabled: bool = True, tool_id: str | int | None = None, visibility: str = "public"):
        """Initialize the error with tool information.

        Args:
            name: The conflicting tool name.
            enabled: Whether the existing tool is enabled or not.
            tool_id: ID of the existing tool if available.
            visibility: The visibility of the tool ("public" or "team").

        Examples:
            >>> from mcpgateway.services.tool_service import ToolNameConflictError
            >>> err = ToolNameConflictError('test_tool', enabled=False, tool_id=123)
            >>> str(err)
            'Public Tool already exists with name: test_tool (currently inactive, ID: 123)'
            >>> err.name
            'test_tool'
            >>> err.enabled
            False
            >>> err.tool_id
            123
        """
        self.name = name
        self.enabled = enabled
        self.tool_id = tool_id
        if visibility == "team":
            vis_label = "Team-level"
        elif visibility == "private":
            vis_label = "Private"
        else:
            vis_label = "Public"
        message = f"{vis_label} Tool already exists with name: {name}"
        if not enabled:
            message += f" (currently inactive, ID: {tool_id})"
        super().__init__(message)


class ToolLockConflictError(ToolError):
    """Raised when a tool row is locked by another transaction."""


class ToolValidationError(ToolError):
    """Raised when tool validation fails.

    Examples:
        >>> from mcpgateway.services.tool_service import ToolValidationError
        >>> err = ToolValidationError("Invalid tool configuration")
        >>> str(err)
        'Invalid tool configuration'
        >>> isinstance(err, ToolError)
        True
    """


def guard_a2a_tool_update(
    tool: DbTool,
    update: ToolUpdate,
    *,
    portable: bool = False,
    agent: Optional[DbA2AAgent] = None,
    clear_credentials: bool = False,
) -> ToolUpdate:
    """Validate an A2A tool update and retain storage values for unchanged fields.

    Args:
        tool: Stored tool.
        update: Requested edit.
        portable: Compare the URL and headers against their portable representations.
        agent: Agent performing a trusted sync.
        clear_credentials: Whether the caller requests removal of stored credentials.

    Returns:
        The update with protected fields omitted when they match storage.

    Raises:
        ToolValidationError: If the request changes a protected field.
    """
    requested_type = update.integration_type
    existing_type = getattr(tool, "integration_type", None)
    if requested_type is not None and requested_type != existing_type and "A2A" in (requested_type, existing_type):
        raise ToolValidationError("Cannot change A2A tool integration type")
    if existing_type != "A2A":
        return update
    if update.annotations is not None:
        if not isinstance(tool.annotations, dict) or update.annotations.get("a2a_agent_id") != tool.annotations.get("a2a_agent_id"):
            raise ToolValidationError("Cannot change A2A tool binding")
    if update.visibility not in (None, tool.visibility) or update.gateway_id not in (None, tool.gateway_id):
        raise ToolValidationError("Cannot change A2A tool scope")
    if agent is not None:
        if agent.tool_id != tool.id or not a2a_tool_references_agent(tool, agent.id):
            raise ToolValidationError("Cannot sync an unlinked A2A tool")
        return update

    stored_url = tool.url
    stored_headers = tool.headers or {}
    if portable:
        stored_transport, _ = without_file_credentials({"url": stored_url, "headers": stored_headers})
        stored_url = stored_transport["url"]
        stored_headers = stored_transport["headers"]
    elif update.headers is not None:
        stored_headers = _mask_a2a_tool_headers(stored_headers)

    if update.url is not None and str(update.url) != stored_url or update.request_type not in (None, tool.request_type) or update.headers not in (None, stored_headers):
        raise ToolValidationError("Cannot change A2A tool transport")
    auth = update.auth
    if clear_credentials or update.sigv4_config is not None or auth is not None and (auth.auth_type not in (None, tool.auth_type) or auth.auth_value not in (None, settings.masked_auth_value)):
        raise ToolValidationError("Cannot change A2A tool credentials")
    return update.model_copy(update=dict.fromkeys(("url", "request_type", "headers", "visibility", "auth", "sigv4_config")))


class ToolInvocationError(ToolError):
    """Raised when tool invocation fails.

    Examples:
        >>> from mcpgateway.services.tool_service import ToolInvocationError
        >>> err = ToolInvocationError("Tool execution failed")
        >>> str(err)
        'Tool execution failed'
        >>> isinstance(err, ToolError)
        True
        >>> # Test with detailed error
        >>> detailed_err = ToolInvocationError("Network timeout after 30 seconds")
        >>> "timeout" in str(detailed_err)
        True
        >>> isinstance(err, ToolError)
        True
    """


class ToolTimeoutError(ToolInvocationError):
    """Raised when tool invocation times out.

    This subclass is used to distinguish timeout errors from other invocation errors.
    Timeout handlers call tool_post_invoke before raising this, so the generic exception
    handler should skip calling post_invoke again to avoid double-counting failures.

    Attributes:
        retry_delay_ms: Delay in milliseconds requested by the retry plugin.
            0 (default) means no retry.  Set by the timeout handler after
            invoking the post-invoke hook so the outer catch block can honour
            the signal without calling post_invoke a second time.
    """

    def __init__(self, message: str, retry_delay_ms: int = 0) -> None:
        """Initialise with an optional retry delay from the post-invoke hook.

        Args:
            message: Human-readable error description.
            retry_delay_ms: Milliseconds the gateway should wait before retrying.
        """
        super().__init__(message)
        self.retry_delay_ms = retry_delay_ms


def _coerce_retry_policy_int(raw_value: Any, *, default: int, minimum: int) -> int:
    """Normalize retry policy integer settings from plugin config."""
    if raw_value is None:
        return default
    value = int(raw_value)
    if value < minimum:
        raise PublicValidationError(f"Retry policy integer must be >= {minimum}")
    return value


def _coerce_retry_policy_statuses(raw_value: Any) -> List[int]:
    """Normalize retryable status codes from plugin config."""
    if raw_value is None:
        return [429, 500, 502, 503, 504]
    if isinstance(raw_value, (str, bytes)) or not isinstance(raw_value, (list, tuple, set)):
        raise PublicValidationError("Retry policy retry_on_status must be a sequence of integers")
    return [int(code) for code in raw_value]


def _coerce_retry_policy_bool(raw_value: Any, *, default: bool) -> bool:
    """Normalize retry policy booleans using explicit string parsing."""
    if raw_value is None:
        return default
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)) and raw_value in (0, 1):
        return bool(raw_value)
    if isinstance(raw_value, str):
        normalized = raw_value.strip().lower()
        if normalized in {"1", "true", "t", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "f", "no", "n", "off"}:
            return False
    raise PublicValidationError("Retry policy boolean must be a bool-like value")


def _build_retry_policy_config(raw_cfg: Optional[Dict[str, Any]], tool_name: str) -> Dict[str, Any]:
    """Build a gateway-owned retry policy view from plugin config."""
    cfg = raw_cfg or {}
    if not isinstance(cfg, dict):
        raise PublicValidationError("Retry policy config must be a mapping")
    effective_cfg: Dict[str, Any] = {
        "max_retries": _coerce_retry_policy_int(cfg.get("max_retries"), default=2, minimum=0),
        "backoff_base_ms": _coerce_retry_policy_int(cfg.get("backoff_base_ms"), default=200, minimum=1),
        "max_backoff_ms": _coerce_retry_policy_int(cfg.get("max_backoff_ms"), default=5000, minimum=1),
        "retry_on_status": _coerce_retry_policy_statuses(cfg.get("retry_on_status")),
        "jitter": _coerce_retry_policy_bool(cfg.get("jitter"), default=True),
        "check_text_content": _coerce_retry_policy_bool(cfg.get("check_text_content"), default=False),
    }

    tool_overrides = cfg.get("tool_overrides") or {}
    if not isinstance(tool_overrides, dict):
        raise PublicValidationError("Retry policy tool_overrides must be a mapping")

    overrides = tool_overrides.get(tool_name)
    if overrides:
        if not isinstance(overrides, dict):
            raise PublicValidationError("Retry policy tool override must be a mapping")
        effective_cfg.update({key: value for key, value in overrides.items() if key in effective_cfg})
        effective_cfg["max_retries"] = _coerce_retry_policy_int(effective_cfg.get("max_retries"), default=2, minimum=0)
        effective_cfg["backoff_base_ms"] = _coerce_retry_policy_int(effective_cfg.get("backoff_base_ms"), default=200, minimum=1)
        effective_cfg["max_backoff_ms"] = _coerce_retry_policy_int(effective_cfg.get("max_backoff_ms"), default=5000, minimum=1)
        effective_cfg["retry_on_status"] = _coerce_retry_policy_statuses(effective_cfg.get("retry_on_status"))
        effective_cfg["jitter"] = _coerce_retry_policy_bool(effective_cfg.get("jitter"), default=True)
        effective_cfg["check_text_content"] = _coerce_retry_policy_bool(effective_cfg.get("check_text_content"), default=False)

    effective_cfg["max_retries"] = min(effective_cfg["max_retries"], settings.max_tool_retries)

    return effective_cfg


class ToolInputRequired(Exception):
    """Control-flow signal: upstream returned an InputRequiredResult (2026 MRTR).

    Carries the raw result up to the transport, which returns it to the
    modern downstream client so the client can answer and retry.
    """

    def __init__(self, result: Any):
        """Wrap the upstream InputRequiredResult.

        Args:
            result: The InputRequiredResult received from the upstream server.
        """
        super().__init__("input required")
        self.result = result


@dataclass
class ResolvedTool:
    """Result of resolving and authorizing a tool name for invocation.

    Shared return type of ``ToolService._resolve_tool_for_invocation``, called by both
    ``invoke_tool`` (live invocation) and ``preview_tool_invocation`` (dry-run, #5629) so
    tool lookup, RBAC, and visibility rules can never drift between the two paths.

    Attributes:
        is_direct_proxy: True when resolved via the X-Context-Forge-Gateway-Id direct-proxy
            header (no DB tool row involved).
        tool: ORM Tool row when resolved via a DB/cache-miss lookup; None on a cache hit or
            in direct-proxy mode.
        gateway: ORM Gateway row eager-loaded alongside ``tool``; None when the tool has no
            gateway, on a cache hit, or in direct-proxy mode.
        tool_payload: Flattened tool fields, from a cache hit, a cache-miss ORM conversion,
            or direct-proxy synthesis. Always populated.
        gateway_payload: Flattened gateway fields, or None when the tool has no gateway.
        schema_validation_error: ``str()`` of the ``jsonschema`` error when the caller's
            ``arguments`` fail the tool's input schema, via ``_validate_tool_input_arguments``
            (#5629); None when arguments validate, no schema exists, or no ``arguments`` were
            passed to resolution. Never raised from resolution itself -- each caller decides
            how to react (``invoke_tool`` raises ``ToolInvocationError``;
            ``preview_tool_invocation`` reports ``validated=False`` plus a warning) since a
            dry-run must not turn a schema mismatch into an HTTP error.
    """

    is_direct_proxy: bool
    tool: Optional[DbTool]
    gateway: Optional[DbGateway]
    tool_payload: Dict[str, Any]
    gateway_payload: Optional[Dict[str, Any]]
    schema_validation_error: Optional[str] = None


async def _call_upstream_tool(
    session: Any,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    input_schema: Optional[Dict[str, Any]],
    meta: Optional[Dict[str, Any]],
    progress_callback: Optional[Any],
    input_responses: Optional[Any],
    request_state: Optional[str],
) -> Any:
    """Invoke a tool on an upstream SDK session with x-mcp-header mirroring in place"""
    session._x_mcp_header_maps[tool_name] = x_mcp_header_map(input_schema or {})  # pylint: disable=protected-access
    with upstream_request_context():
        return await session.call_tool(
            tool_name,
            arguments,
            meta=meta,
            progress_callback=progress_callback,
            allow_input_required=True,
            input_responses=input_responses,
            request_state=request_state,
        )


async def tool_visible_to(
    db: Session,
    tool_payload: Dict[str, Any],
    user_email: Optional[str],
    token_teams: Optional[List[str]],
    *,
    resolve_team_ids: Callable[[], Collection[str]] | None = None,
) -> bool:
    """Check if user has access to a tool based on visibility rules.

    Implements the same access control logic as list_tools() for consistency.

    Access Rules:
    - Public tools: Accessible by all authenticated users
    - Team tools: Accessible by team members (team_id in user's teams)
    - Private tools: Accessible only by owner (owner_email matches)

    Args:
        db: Database session for team membership lookup if needed.
        tool_payload: Tool data dict with visibility, team_id, owner_email.
        user_email: Email of the requesting user (None = unauthenticated).
        token_teams: List of team IDs from token.
            - None = unrestricted admin access
            - [] = public-only token
            - [...] = team-scoped token

        resolve_team_ids: Optional caller-local lookup that does not commit the write transaction.

    Returns:
        True if access is allowed, False otherwise.
    """
    visibility = tool_payload.get("visibility", "public")
    tool_team_id = tool_payload.get("team_id")
    tool_owner_email = tool_payload.get("owner_email")

    # Public tools are accessible by everyone
    if visibility == "public":
        return True

    # Admin bypass (PR #4341 invariant): never reveal another user's private rows.
    # Anonymous bypass sees public + team only; a DB-resolved admin session
    # additionally sees their own private rows. Matches a2a_service._visible_agent_ids.
    if token_teams is None and user_email is None:
        return visibility != "private"
    if token_teams is None and user_email and is_user_admin(db, user_email):
        return visibility != "private" or tool_owner_email == user_email

    # No user context (but not admin) = deny access to non-public tools
    if not user_email:
        return False

    # Public-only tokens (empty teams array) can ONLY access public tools
    is_public_only_token = token_teams is not None and len(token_teams) == 0
    if is_public_only_token:
        return False  # Already checked public above

    # Owner can access their own private tools
    if visibility == "private" and tool_owner_email and tool_owner_email == user_email:
        return True

    # Team tools: check team membership (matches list_tools behavior)
    if tool_team_id:
        # Use token_teams if provided, otherwise look up from DB
        team_ids: Collection[str]
        if token_teams is not None:
            team_ids = token_teams
        elif resolve_team_ids is not None:
            team_ids = resolve_team_ids()
        else:
            team_service = TeamManagementService(db)
            user_teams = await team_service.get_user_teams(user_email)
            team_ids = [team.id for team in user_teams]

        # Team/public visibility allows access if user is in the team
        if visibility in ["team", "public"] and tool_team_id in team_ids:
            return True

    return False


class ToolService(BaseService):
    """Service for managing and invoking tools.

    Handles:
    - Tool registration and deregistration.
    - Tool invocation and validation.
    - Tool federation.
    - Event notifications.
    - Active/inactive tool management.
    """

    _visibility_model_cls = DbTool

    def __init__(self) -> None:
        """Initialize the tool service.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> service = ToolService()
            >>> isinstance(service._event_service, EventService)
            True
            >>> hasattr(service, '_http_client')
            True
        """
        self._event_service = EventService(channel_name="mcpgateway:tool_events")
        self._http_client = ResilientHttpClient(client_args={"timeout": settings.federation_timeout, "verify": not settings.skip_ssl_verify})
        self.oauth_manager = OAuthManager(
            request_timeout=int(settings.oauth_request_timeout if hasattr(settings, "oauth_request_timeout") else 30),
            max_retries=int(settings.oauth_max_retries if hasattr(settings, "oauth_max_retries") else 3),
        )
        self._content_security = ContentSecurityService()
        self._token_exchange_cache = TokenExchangeCache(redis_url=getattr(settings, "redis_url", None))

    async def initialize(self) -> None:
        """Initialize the service.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> service = ToolService()
            >>> import asyncio
            >>> asyncio.run(service.initialize())  # Should log "Initializing tool service"
        """
        logger.info("Initializing tool service")
        await self._event_service.initialize()

    async def shutdown(self) -> None:
        """Shutdown the service.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> service = ToolService()
            >>> import asyncio
            >>> asyncio.run(service.shutdown())  # Should log "Tool service shutdown complete"
        """
        await self._http_client.aclose()
        await self._event_service.shutdown()
        logger.info("Tool service shutdown complete")

    async def get_top_tools(self, db: Session, limit: Optional[int] = 5, include_deleted: bool = False) -> List[TopPerformer]:
        """Retrieve the top-performing tools based on execution count.

        Queries the database to get tools with their metrics, ordered by the number of executions
        in descending order. Returns a list of TopPerformer objects containing tool details and
        performance metrics. Results are cached for performance.

        Args:
            db (Session): Database session for querying tool metrics.
            limit (Optional[int]): Maximum number of tools to return. Defaults to 5.
            include_deleted (bool): Whether to include deleted tools from rollups.

        Returns:
            List[TopPerformer]: A list of TopPerformer objects, each containing:
                - id: Tool ID.
                - name: Tool name.
                - execution_count: Total number of executions.
                - avg_response_time: Average response time in seconds, or None if no metrics.
                - success_rate: Success rate percentage, or None if no metrics.
                - last_execution: Timestamp of the last execution, or None if no metrics.
        """
        # Check cache first (if enabled)
        # First-Party
        from mcpgateway.cache.metrics_cache import is_cache_enabled, metrics_cache  # pylint: disable=import-outside-toplevel

        effective_limit = limit or 5
        cache_key = f"top_tools:{effective_limit}:include_deleted={include_deleted}"

        if is_cache_enabled():
            cached = metrics_cache.get(cache_key)
            if cached is not None:
                return cached

        # Use combined query that includes both raw metrics and rollup data
        results = get_top_performers_combined(
            db,
            metric_type="tool",
            entity_model=DbTool,
            limit=effective_limit,
            include_deleted=include_deleted,
        )
        top_performers = build_top_performers(results)

        # Cache the result (if enabled)
        if is_cache_enabled():
            metrics_cache.set(cache_key, top_performers)

        return top_performers

    def _build_tool_cache_payload(self, tool: DbTool, gateway: Optional[DbGateway]) -> Dict[str, Any]:
        """Build cache payload for tool lookup by name.

        Args:
            tool: Tool ORM instance.
            gateway: Optional gateway ORM instance.

        Returns:
            Cache payload dict for tool lookup.
        """
        tool_payload = {
            "id": str(tool.id),
            "name": tool.name,
            "original_name": tool.original_name,
            "url": tool.url,
            "endpoint": getattr(tool, "endpoint", None),
            "description": tool.description,
            "original_description": tool.original_description,
            "integration_type": tool.integration_type,
            "request_type": tool.request_type,
            "headers": tool.headers or {},
            "input_schema": tool.input_schema or {"type": "object", "properties": {}},
            "output_schema": tool.output_schema,
            "annotations": tool.annotations or {},
            "tool_validation_policy": tool.tool_validation_policy,
            "validation_refusal": tool.validation_refusal,
            "extension_metadata": optional_extension_metadata(getattr(tool, "extension_metadata", None)),
            "auth_type": tool.auth_type,
            "jsonpath_filter": tool.jsonpath_filter,
            "custom_name": tool.custom_name,
            "custom_name_slug": tool.custom_name_slug,
            "display_name": tool.display_name,
            "gateway_id": str(tool.gateway_id) if tool.gateway_id else None,
            "grpc_service_id": str(tool.grpc_service_id) if tool.grpc_service_id else None,
            "enabled": bool(tool.enabled),
            "deprecated": bool(tool.deprecated),
            "reachable": bool(tool.reachable),
            "tags": tool.tags or [],
            "team_id": tool.team_id,
            "owner_email": tool.owner_email,
            "visibility": tool.visibility,
            "query_mapping": tool.query_mapping,
            "header_mapping": tool.header_mapping,
        }

        gateway_payload = None
        if gateway:
            gateway_payload = {
                "id": str(gateway.id),
                "name": gateway.name,
                "url": gateway.url,
                "description": gateway.description,
                "slug": gateway.slug,
                "transport": gateway.transport,
                "capabilities": gateway.capabilities or {},
                # Older workers read this list from Redis and lack the inherited credential filter.
                "passthrough_headers": gateway.passthrough_headers or [],
                "inherits_passthrough_headers": gateway.passthrough_headers is None,
                "auth_type": gateway.auth_type,
                "ca_certificate": getattr(gateway, "ca_certificate", None),
                "ca_certificate_sig": getattr(gateway, "ca_certificate_sig", None),
                "enabled": bool(gateway.enabled),
                "reachable": bool(gateway.reachable),
                "team_id": gateway.team_id,
                "owner_email": gateway.owner_email,
                "visibility": gateway.visibility,
                "tags": gateway.tags or [],
                "gateway_mode": getattr(gateway, "gateway_mode", "cache"),  # Gateway mode for direct proxy support
                "client_cert": getattr(gateway, "client_cert", None),
                "client_key": getattr(gateway, "client_key", None),
                "auth_value": getattr(gateway, "auth_value", None),
                "identity_propagation": getattr(gateway, "identity_propagation", None),
            }

        return {"status": "active", "tool": tool_payload, "gateway": gateway_payload}

    def _pydantic_tool_from_payload(self, tool_payload: Dict[str, Any]) -> Optional[PydanticTool]:
        """Build Pydantic tool metadata from cache payload.

        Args:
            tool_payload: Cached tool payload dict.

        Returns:
            Pydantic tool metadata or None if validation fails.
        """
        try:
            return PydanticTool.model_validate(tool_payload)
        except Exception as exc:
            logger.debug("Failed to build PydanticTool from cache payload: %s", exc)
            return None

    def _pydantic_gateway_from_payload(self, gateway_payload: Dict[str, Any]) -> Optional[PydanticGateway]:
        """Build Pydantic gateway metadata from cache payload.

        Args:
            gateway_payload: Cached gateway payload dict.

        Returns:
            Pydantic gateway metadata or None if validation fails.
        """
        try:
            return PydanticGateway.model_validate(gateway_payload)
        except Exception as exc:
            logger.debug("Failed to build PydanticGateway from cache payload: %s", exc)
            return None

    async def _check_tool_access(
        self,
        db: Session,
        tool_payload: Dict[str, Any],
        user_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> bool:
        """Apply the shared tool read-side visibility rule."""
        return await tool_visible_to(db, tool_payload, user_email, token_teams)

    async def _cached_tool_is_usable(
        self,
        db: Session,
        tool_payload: Dict[str, Any],
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        server_id: Optional[str],
        require_app_visible: bool = False,
        require_model_visible: bool = False,
    ) -> bool:
        """Return whether a cached tool can satisfy this exact invocation scope.

        Cache entries are performance hints, not authorization decisions. A
        stale or differently scoped entry must fall through to the scoped DB
        lookup instead of terminating resolution.

        Args:
            db: Database session used by visibility checks.
            tool_payload: Cached tool metadata.
            user_email: Effective caller email.
            token_teams: Effective caller team scope.
            server_id: Optional virtual-server scope.
            require_app_visible: Require MCP Apps visibility.
            require_model_visible: Require model visibility.

        Returns:
            True when the cache entry is safe to use for this invocation.
        """
        if not tool_payload:
            return False
        if server_id:
            tool_id = tool_payload.get("id")
            if not tool_id:
                return False
            server_match = db.execute(
                select(server_tool_association.c.tool_id).where(
                    server_tool_association.c.server_id == server_id,
                    server_tool_association.c.tool_id == tool_id,
                )
            ).first()
            if not server_match:
                return False
        if not await self._check_tool_access(db, tool_payload, user_email, token_teams):
            return False
        if require_app_visible and not is_app_visible_tool(tool_payload):
            return False
        if require_model_visible and not is_model_visible_tool(tool_payload):
            return False
        return True

    @staticmethod
    def _negative_cache_caller_scope(
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        require_app_visible: bool = False,
        require_model_visible: bool = False,
    ) -> str:
        """Return an opaque digest for caller-dependent tool resolution.

        Args:
            user_email: Effective caller email.
            token_teams: Effective caller team scope.
            require_app_visible: Require MCP Apps visibility.
            require_model_visible: Require model visibility.

        Returns:
            SHA-256 digest of caller visibility inputs.
        """
        scope = {
            "user_email": user_email,
            "token_teams": None if token_teams is None else sorted(str(team_id) for team_id in token_teams),
            "require_app_visible": require_app_visible,
            "require_model_visible": require_model_visible,
        }
        return hashlib.sha256(orjson.dumps(scope, option=orjson.OPT_SORT_KEYS)).hexdigest()

    @staticmethod
    def _raise_for_negative_tool_status(name: str, status: Optional[str]) -> None:
        """Raise the error represented by a negative tool cache status.

        Args:
            name: Requested tool name.
            status: Cached negative status.

        Raises:
            ToolNotFoundError: If the tool is missing, inactive, or offline.
            ToolInvocationError: If the tool is deprecated.

        Unknown statuses are ignored and resolution continues against the database.
        """
        if status == "missing":
            raise ToolNotFoundError(f"Tool not found: {name}")
        if status == "inactive":
            raise ToolNotFoundError(f"Tool '{name}' exists but is inactive")
        if status == "offline":
            raise ToolNotFoundError(f"Tool '{name}' exists but is currently offline. Please verify if it is running.")
        if status == "deprecated":
            raise ToolInvocationError(f"Tool '{name}' is deprecated and cannot be executed. Please update your agent to use an alternative tool.")
        logger.warning("Ignoring unknown negative tool cache status %r for tool %s", status, name)

    @staticmethod
    def _server_ids_for_tool_cache_invalidation(db: Session, tool_id: str, gateway_id: Optional[Any]) -> tuple[str, ...]:
        """Return server IDs that need invalidation for a local tool.

        Args:
            db: Database session.
            tool_id: Tool ID.
            gateway_id: Gateway ID, when the tool belongs to a gateway.

        Returns:
            Server IDs for a local tool, or an empty tuple for a gateway tool.
        """
        if gateway_id:
            return ()
        server_ids = db.execute(select(server_tool_association.c.server_id).where(server_tool_association.c.tool_id == tool_id)).scalars().all()
        return tuple(str(server_id) for server_id in server_ids)

    @staticmethod
    def _server_ids_for_tool_names_cache_invalidation(db: Session, names: set[str]) -> tuple[str, ...]:
        """Return server IDs associated with local tools matching given names.

        Args:
            db: Database session.
            names: Tool names changed by a bulk operation.

        Returns:
            Server IDs associated with matching local tools.
        """
        if not names:
            return ()
        server_ids = (
            db.execute(
                select(server_tool_association.c.server_id)
                .join(DbTool, DbTool.id == server_tool_association.c.tool_id)
                .where(DbTool.gateway_id.is_(None), or_(DbTool.name.in_(names), DbTool.original_name.in_(names), DbTool.custom_name.in_(names)))
                .distinct()
            )
            .scalars()
            .all()
        )
        return tuple(str(server_id) for server_id in server_ids)

    def convert_tool_to_read(
        self,
        tool: DbTool,
        include_metrics: bool = False,
        include_auth: bool = True,
        requesting_user_email: Optional[str] = None,
        requesting_user_is_admin: bool = False,
        requesting_user_team_roles: Optional[Dict[str, str]] = None,
    ) -> ToolRead:
        """Converts a DbTool instance into a ToolRead model, including aggregated metrics and
        new API gateway fields: request_type and authentication credentials (masked).

        Args:
            tool (DbTool): The ORM instance of the tool.
            include_metrics (bool): Whether to include metrics in the result. Defaults to False.
            include_auth (bool): Whether to decode and include auth details. Defaults to True.
                When False, skips expensive AES-GCM decryption and returns minimal auth info.
            requesting_user_email (Optional[str]): Email of the requesting user for header masking.
            requesting_user_is_admin (bool): Whether the requester is an admin.
            requesting_user_team_roles (Optional[Dict[str, str]]): {team_id: role} for the requester.

        Returns:
            ToolRead: The Pydantic model representing the tool, including aggregated metrics and new fields.
        """
        # NOTE: This serves two purposes:
        #   1. It determines whether to decode auth (used later)
        #   2. It forces the tool object to lazily evaluate (required before copy)
        has_encrypted_auth = tool.auth_type and tool.auth_value
        has_sigv4_auth = tool.auth_type == "sigv4"

        # Copy the dict from the tool
        tool_dict = tool.__dict__.copy()
        tool_dict.pop("_sa_instance_state", None)

        # Compute metrics in a single pass (matches server/resource/prompt service pattern)
        if include_metrics:
            metrics = tool.metrics_summary  # Single-pass computation
            tool_dict["metrics"] = metrics
            tool_dict["execution_count"] = metrics["total_executions"]
        else:
            tool_dict["metrics"] = None
            tool_dict["execution_count"] = None

        tool_dict["request_type"] = tool.request_type
        tool_dict["annotations"] = tool.annotations or {}
        tool_dict["extension_metadata"] = optional_extension_metadata(getattr(tool, "extension_metadata", None))

        # SigV4 credentials live in sigv4_config, never in auth_value; reads always mask the secrets.
        tool_dict["sigv4_config"] = mask_sigv4_config(tool_dict.get("sigv4_config")) if has_sigv4_auth else None

        # Only decode auth if include_auth=True AND we have encrypted credentials
        if has_sigv4_auth:
            tool_dict["auth"] = {"auth_type": "sigv4"}
        elif tool.auth_type == "inherit":
            tool_dict["auth"] = {"auth_type": "inherit"}
        elif include_auth and has_encrypted_auth:
            decoded_auth_value = decode_auth(tool.auth_value)
            if tool.auth_type == "basic":
                decoded_bytes = base64.b64decode(decoded_auth_value["Authorization"].split("Basic ")[1])
                username, password = decoded_bytes.decode("utf-8").split(":")
                tool_dict["auth"] = {
                    "auth_type": "basic",
                    "username": username,
                    "password": settings.masked_auth_value if password else None,
                }
            elif tool.auth_type == "bearer":
                tool_dict["auth"] = {
                    "auth_type": "bearer",
                    "token": settings.masked_auth_value if decoded_auth_value["Authorization"] else None,
                }
            elif tool.auth_type == "authheaders":
                # Support multi-header format (list of {key, value} dicts)
                if decoded_auth_value:
                    # Convert decoded dict to list format for frontend
                    auth_headers = [
                        {
                            "key": key,
                            "value": settings.masked_auth_value if value else None,
                        }
                        for key, value in decoded_auth_value.items()
                    ]
                    # Also include legacy single-header fields for backward compatibility
                    first_key = next(iter(decoded_auth_value))
                    tool_dict["auth"] = {
                        "auth_type": "authheaders",
                        "authHeaders": auth_headers,  # Multi-header format (masked)
                        "auth_header_key": first_key,  # Legacy format
                        "auth_header_value": settings.masked_auth_value if decoded_auth_value[first_key] else None,  # Legacy format
                    }
                else:
                    tool_dict["auth"] = None
            else:
                tool_dict["auth"] = None
        elif not include_auth and has_encrypted_auth:
            # LIST VIEW: Minimal auth info without decryption
            # Only show auth_type for tools that have encrypted credentials
            tool_dict["auth"] = {"auth_type": tool.auth_type}
        else:
            # No encrypted auth (includes OAuth tools where auth_value=None)
            # Behavior unchanged from current implementation
            tool_dict["auth"] = None

        tool_dict["name"] = tool.name
        # Handle displayName with fallback and None checks
        display_name = getattr(tool, "display_name", None)
        custom_name = getattr(tool, "custom_name", tool.original_name)
        tool_dict["displayName"] = display_name or custom_name
        tool_dict["custom_name"] = custom_name
        tool_dict["gateway_slug"] = getattr(tool, "gateway_slug", "") or ""
        tool_dict["custom_name_slug"] = getattr(tool, "custom_name_slug", "") or ""
        tool_dict["tags"] = getattr(tool, "tags", []) or []
        tool_dict["team"] = getattr(tool, "team", None)

        # Mask custom headers unless the requester is allowed to modify this tool.
        # Safe default: if no requester context is provided, mask everything.
        headers = tool_dict.get("headers")
        if headers:
            can_view = requesting_user_is_admin
            if not can_view and getattr(tool, "owner_email", None) == requesting_user_email:
                can_view = True
            if (
                not can_view
                and getattr(tool, "visibility", None) == "team"
                and getattr(tool, "team_id", None) is not None
                and requesting_user_team_roles
                and requesting_user_team_roles.get(str(tool.team_id)) == "owner"
            ):
                can_view = True
            if not can_view:
                tool_dict["headers"] = {k: settings.masked_auth_value for k in headers}
            elif tool.integration_type == "A2A":
                tool_dict["headers"] = _mask_a2a_tool_headers(headers)
            else:
                tool_dict["headers"] = _decrypt_tool_headers_for_runtime(headers)

        return ToolRead.model_validate(tool_dict)

    async def _record_tool_metric(self, db: Session, tool: DbTool, start_time: float, success: bool, error_message: Optional[str]) -> None:
        """
        Records a metric for a tool invocation.

        This function calculates the response time using the provided start time and records
        the metric details (including whether the invocation was successful and any error message)
        into the database. The metric is then committed to the database.

        Args:
            db (Session): The SQLAlchemy database session.
            tool (DbTool): The tool that was invoked.
            start_time (float): The monotonic start time of the invocation.
            success (bool): True if the invocation succeeded; otherwise, False.
            error_message (Optional[str]): The error message if the invocation failed, otherwise None.
        """
        end_time = time.monotonic()
        response_time = end_time - start_time
        metric = ToolMetric(
            tool_id=tool.id,
            response_time=response_time,
            is_success=success,
            error_message=error_message,
        )
        db.add(metric)
        db.commit()

    def _record_tool_metric_by_id(
        self,
        db: Session,
        tool_id: str,
        start_time: float,
        success: bool,
        error_message: Optional[str],
    ) -> None:
        """Record tool metric using tool ID instead of ORM object.

        This method is designed to be used with a fresh database session after the main
        request session has been released. It avoids requiring the ORM tool object,
        which may have been detached from the session.

        Args:
            db: A fresh database session (not the request session).
            tool_id: The UUID string of the tool.
            start_time: The monotonic start time of the invocation.
            success: True if the invocation succeeded; otherwise, False.
            error_message: The error message if the invocation failed, otherwise None.
        """
        end_time = time.monotonic()
        response_time = end_time - start_time
        metric = ToolMetric(
            tool_id=tool_id,
            response_time=response_time,
            is_success=success,
            error_message=error_message,
        )
        db.add(metric)
        db.commit()

    def _record_tool_metric_sync(
        self,
        tool_id: str,
        start_time: float,
        success: bool,
        error_message: Optional[str],
    ) -> None:
        """Synchronous helper to record tool metrics with its own session.

        This method creates a fresh database session, records the metric, and closes
        the session. Designed to be called via asyncio.to_thread() to avoid blocking
        the event loop.

        Args:
            tool_id: The UUID string of the tool.
            start_time: The monotonic start time of the invocation.
            success: True if the invocation succeeded; otherwise, False.
            error_message: The error message if the invocation failed, otherwise None.
        """
        with fresh_db_session() as db_metrics:
            self._record_tool_metric_by_id(
                db_metrics,
                tool_id=tool_id,
                start_time=start_time,
                success=success,
                error_message=error_message,
            )

    def _extract_and_validate_structured_content(self, tool: DbTool, tool_result: "ToolResult") -> bool:
        """
        Extract structured content (if any) and validate it against ``tool.output_schema``.

        This method is one of **three** output-schema validation layers the
        gateway relies on. Understanding where each fires — and, crucially,
        where each is *skipped* — is essential when reasoning about
        ContextForge #4202 (https://github.com/IBM/mcp-context-forge/issues/4202)
        and its successors. See
        ``docs/docs/architecture/tool-invocation-and-validation.md`` for the
        full flow diagram; a summary follows.

        Tool invocation flow (downstream client → gateway → upstream tool → back):

        1. **Downstream ingress (server SDK, inbound request)** — not a
           validator; just decodes the ``tools/call`` JSON-RPC into
           ``CallToolRequestParam`` and dispatches to the gateway's
           handler at
           ``mcpgateway/transports/streamablehttp_transport.py::call_tool``.

        2. **Gateway dispatch** — ``call_tool`` routes based on the tool's
           ``integration_type`` in the DB. Federation-backed MCP tools take
           the MCP client SDK path (step 3). REST, OpenAPI, A2A and
           admin-registered tools take the direct HTTP path (step 4).

        3. **Validator A — MCP Python client SDK (federation only)**.
           Upstream MCP calls go through ``mcp.ClientSession``, whose
           ``ClientSession._validate_tool_result`` in the installed
           ``mcp`` package
           validates ``structuredContent`` against the *upstream-advertised*
           output schema. Rules: (a) **skipped when ``isError=True``** —
           this is what the MCP spec's "Error Handling" section mandates,
           and why #4202 only surfaced on the gateway's own layer;
           (b) raises ``RuntimeError`` on violation, which the gateway
           catches at ``tool_service.py::invoke_tool`` and re-wraps as a
           ``Tool invocation failed: ...`` error.

        4. **Validator B — this method, ``_extract_and_validate_structured_content``**.
           Currently invoked **only** from the REST branch of
           ``invoke_tool`` (search for ``_extract_and_validate_structured_content(``).
           The MCP federation branch relies on Validator A; the A2A
           branch has **no gateway-side output-schema enforcement today**
           — a known gap tracked alongside the option-B pipeline unification
           refactor (see the issue below). Rules when Validator B does run:
           - Skip when ``is_error=True`` or ``isError=True`` — the
             ContextForge #4202 fix. Without this early return the gateway
             would clobber the upstream's original error message with a
             schema-mismatch dict.
           - Accept any JSON value as ``structured_content`` (the 2026 spec
             lifted the 2025 object-only rule); the schema alone decides
             validity, and the transport drops non-objects for 2025-era callers.
           - Otherwise best-effort promote the first parseable
             ``TextContent`` item to ``structured_content`` (tolerates
             both dict and Pydantic shapes, which matters because
             ``_coerce_to_tool_result`` wraps REST JSON bodies into
             Pydantic ``TextContent``).
           - When no schema is declared, or no structured data can be
             obtained and ``is_error=False``, return ``True`` — currently a
             *lenient* deviation from the spec's "servers MUST provide
             conforming structured output" rule, tracked in
             https://github.com/IBM/mcp-context-forge/issues/4208.
           - On schema violation, mutate ``tool_result`` in place:
             replace ``content`` with a deterministic validation-error
             TextContent and set ``is_error=True``.

        5. **Validator C — MCP Python server SDK (downstream egress)**.
           The gateway's ``call_tool`` handler in
           ``mcpgateway/transports/streamablehttp_transport.py`` returns
           either a raw ``list``/``tuple`` shape (success path) or a
           fully-formed ``types.CallToolResult`` (``isError=True`` path).
           The server SDK (``mcp.server.lowlevel.server``)
           validates the list/tuple shape against the gateway's *own*
           advertised output schema, but **short-circuits when the
           handler returns a ``CallToolResult`` directly** (via the
           ``isinstance(results, types.CallToolResult)`` check in its
           ``_call_tool`` dispatch). We
           exploit that short-circuit to preserve #4202 on the egress —
           otherwise the server SDK's "Output validation error:
           outputSchema defined but no structured output returned" message
           would re-clobber the payload after Validator B had correctly
           preserved it.

        Net effect across paths:

        - MCP-federated tool, success: Validators A + C both run; this
          method does not.
        - MCP-federated tool, error (``isError=True``): Validators A and C
          both skip; this method does not run (no ingress invocation for
          MCP branch).
        - **REST** (incl. OpenAPI-imported) tool, success: this method
          runs (B); Validator C runs on the way out.
        - **REST** tool, error: this method skips (B early-return per
          #4202); Validator C short-circuits because the egress handler
          returns ``CallToolResult``.
        - **A2A** tool, any outcome: this method is **not invoked**
          today; Validator C runs (success) or short-circuits (error).
          Wiring A2A through the unified post-invoke pipeline is part of
          the option-B refactor and the A2A-specific validation gap.

        End-to-end coverage for non-MCP paths (REST/OpenAPI/A2A) is
        tracked in https://github.com/IBM/mcp-context-forge/issues/4207.
        The A2A Validator B gap and the broader "single post-invoke
        pipeline" refactor (option B) are tracked as a separate chore
        issue — see ``docs/docs/architecture/tool-invocation-and-validation.md``
        for the current per-path table.

        Args:
            tool: The tool with an optional output schema to validate against.
            tool_result: The tool result containing content to validate.

        Behavior:
        - Per MCP specification, validation is skipped for error responses (isError: true).
          Error responses with isError=true do not require structured content.
        - When ``tool_result.structured_content`` is present it must be a JSON object and is used as the structured payload.
        - Otherwise the method will try to parse the first ``TextContent`` item in
            ``tool_result.content`` as JSON and use that as the candidate.
        - If no output schema is declared on the tool the method returns True (nothing to validate).
        - On successful validation the parsed value is attached to ``tool_result.structured_content``.
            When structured content is present and valid callers may drop textual ``content`` in favour
            of the structured payload.
        - On validation failure the method sets ``tool_result.content`` to a single ``TextContent``
            containing a compact JSON object describing the validation error, sets
            ``tool_result.is_error = True`` and returns False.

        Returns:
                True when the structured content is valid or when no schema is declared.
                False when validation fails.

        Examples:
                >>> from mcpgateway.services.tool_service import ToolService
                >>> from mcpgateway.common.models import TextContent, ToolResult
                >>> import json
                >>> service = ToolService()
                >>> # No schema declared -> nothing to validate
                >>> tool = type("T", (object,), {"output_schema": None})()
                >>> r = ToolResult(content=[TextContent(type="text", text='{"a":1}')])
                >>> service._extract_and_validate_structured_content(tool, r)
                True

                >>> # Valid candidate provided -> attaches structured_content and returns True
                >>> tool = type(
                ...     "T",
                ...     (object,),
                ...     {"output_schema": {"type": "object", "properties": {"foo": {"type": "string"}}, "required": ["foo"]}},
                ... )()
                >>> r = ToolResult(content=[])
                >>> r = ToolResult(content=[], structured_content={"foo": "bar"})
                >>> service._extract_and_validate_structured_content(tool, r)
                True
                >>> r.structured_content == {"foo": "bar"}
                True

                >>> # Invalid candidate -> returns False, marks result as error and emits details
                >>> tool = type(
                ...     "T",
                ...     (object,),
                ...     {"output_schema": {"type": "object", "properties": {"foo": {"type": "string"}}, "required": ["foo"]}},
                ... )()
                >>> r = ToolResult(content=[])
                >>> r = ToolResult(content=[], structured_content={"foo": 123})
                >>> ok = service._extract_and_validate_structured_content(tool, r)
                >>> ok
                False
                >>> r.is_error
                True
                >>> details = orjson.loads(r.content[0].text)
                >>> "received" in details
                True
        """
        try:
            # Error responses do not require structured content per MCP spec:
            # https://modelcontextprotocol.io/specification/2025-11-25/server/tools#error-handling
            is_error = getattr(tool_result, "is_error", False) or getattr(tool_result, "isError", False)
            if is_error:
                # Lazy %-formatting + SecurityValidator.sanitize_log_message to
                # prevent log injection via tool names containing control
                # characters. ``or "<unknown>"`` guards against explicit
                # ``tool.name = None`` on partially-hydrated ORM rows — plain
                # ``getattr(..., "<unknown>")`` would return ``None`` and the
                # sanitizer would collapse it to an empty string, losing the
                # diagnostic signal.
                logger.debug(
                    "Skipping output schema validation for error response from tool %s",
                    SecurityValidator.sanitize_log_message(getattr(tool, "name", None) or "<unknown>"),
                )
                return True

            output_schema = getattr(tool, "output_schema", None)
            # Nothing to do if the tool doesn't declare a schema
            if not output_schema:
                return True

            structured: Optional[Any] = None
            # Prefer normalized structured content already attached to the result
            structured = getattr(tool_result, "structured_content", None)
            if structured is None:
                structured = getattr(tool_result, "structuredContent", None)

            # Any JSON value is allowed here (the 2026 spec lifted the object-only rule): the
            # schema decides what is valid, and the transport drops non-objects for 2025-era callers.
            # An explicit null is a value the schema must accept; an absent field is nothing to validate.
            explicit_null = structured is None and "structured_content" in getattr(tool_result, "model_fields_set", ())
            if structured is None and not explicit_null:
                # Try to parse first TextContent text payload as JSON. Content
                # items may be raw dicts (MCP wire shape) or pydantic objects
                # (e.g. TextContent synthesized by _coerce_to_tool_result
                # for REST responses); support both.
                for c in getattr(tool_result, "content", []) or []:
                    try:
                        c_type = c.get("type") if isinstance(c, dict) else getattr(c, "type", None)
                        c_text = c.get("text") if isinstance(c, dict) else getattr(c, "text", None)
                        if c_type == "text" and c_text is not None:
                            structured = orjson.loads(c_text)
                            break
                    except (orjson.JSONDecodeError, TypeError, ValueError):
                        # ignore JSON parse errors and continue
                        continue

            # If no structured data found, treat as valid (nothing to validate)
            if structured is None and not explicit_null:
                return True

            # Attach structured content. A frozen or slotted ``tool_result``
            # that refuses the assignment is a genuine contract violation —
            # downstream code relies on ``structured_content`` being
            # populated — so surface at WARNING with a stack trace rather
            # than swallowing silently at DEBUG.
            try:
                setattr(tool_result, "structured_content", structured)
            except Exception:
                logger.warning(
                    "Failed to set structured_content on ToolResult for tool %s",
                    SecurityValidator.sanitize_log_message(getattr(tool, "name", None) or "<unknown>"),
                    exc_info=True,
                )

            # Validate using cached schema validator
            try:
                _validate_with_cached_schema(structured, output_schema)
                return True
            except jsonschema.exceptions.ValidationError as e:
                details = {
                    "code": getattr(e, "validator", "validation_error"),
                    "expected": e.schema.get("type") if isinstance(e.schema, dict) and "type" in e.schema else None,
                    "received": type(e.instance).__name__.lower() if e.instance is not None else None,
                    "path": list(e.absolute_path) if hasattr(e, "absolute_path") else list(e.path or []),
                    "message": e.message,
                }
                try:
                    tool_result.content = [TextContent(type="text", text=orjson.dumps(details).decode())]
                except Exception:
                    tool_result.content = [TextContent(type="text", text=str(details))]
                tool_result.is_error = True
                logger.debug(
                    "structured_content validation failed for tool %s: %s",
                    SecurityValidator.sanitize_log_message(getattr(tool, "name", None) or "<unknown>"),
                    details,
                )
                return False
        except Exception as exc:  # pragma: no cover - defensive
            # Defensive catch for unexpected validator failures (schema
            # compilation crash, attribute errors on malformed ``tool_result``,
            # orjson edge cases). Log with exc_info=True so the stack trace
            # reaches ops — without it, the method just returns False with no
            # diagnostic trail, which is a six-months-from-now debugging
            # nightmare.
            logger.error(
                "Error extracting/validating structured_content for tool %s: %s",
                SecurityValidator.sanitize_log_message(getattr(tool, "name", None) or "<unknown>"),
                exc,
                exc_info=True,
            )
            return False

    def _coerce_to_tool_result(self, payload: Any) -> ToolResult:
        """Coerce any tool-result-shaped payload into the gateway's canonical ``ToolResult``.

        Single source of truth for turning heterogeneous upstream
        responses into one canonical internal type. Funnelling every
        integration branch through here gives us uniform ``is_error`` and
        ``structured_content`` semantics regardless of source, which is
        the foundation of #4202's fix across multiple integration types
        (see https://github.com/IBM/mcp-context-forge/issues/4202) and
        the first structural step toward the option-B "single
        canonical-ToolResult pipeline" refactor tracked separately.

        Accepted inputs:

        - ``ToolResult`` → returned as-is (fast path).
        - MCP SDK ``CallToolResult`` (or any other Pydantic model whose
          ``model_dump(by_alias=True)`` emits an MCP-shaped envelope) →
          round-tripped through ``ToolResult.model_validate`` so
          camelCase ``isError`` / ``structuredContent`` map cleanly onto
          the gateway's snake-cased aliases. This path is what closes the
          direct-proxy egress regression Codex flagged: previously the
          egress ``is_error`` check only recognised snake-case and
          silently re-clobbered error responses coming back from
          ``session.call_tool(...)``.
        - A raw dict that looks *strongly* like an MCP envelope —
          presence of ``isError`` / ``is_error`` / ``structuredContent`` /
          ``structured_content`` keys, or a ``content`` list whose items
          carry a string ``type`` field (i.e. MCP ``ContentBlock`` shape).
          A dict with merely a top-level ``content`` key is **not**
          enough: a REST business payload like
          ``{"content": [{"widget": "x"}], "recognitionId": "rec-1"}``
          must not be reinterpreted as an MCP envelope with its sibling
          fields silently discarded (Codex P2).
        - Anything else → JSON-serialised into a single ``TextContent``.

        Args:
            payload: The upstream response in whatever shape the
                integration branch happens to produce.

        Returns:
            A canonical ``ToolResult`` instance.
        """
        # Fast path — already canonical.
        if isinstance(payload, ToolResult):
            return payload

        # MCP SDK CallToolResult (or any Pydantic model exposing
        # MCP-shaped fields via by-alias dump). The MCP SDK emits
        # ``isError`` / ``structuredContent`` in camelCase; our
        # ``ToolResult`` declares those as aliases, so the dump feeds
        # straight into ``model_validate`` without a bespoke mapper.
        if isinstance(payload, BaseModel) and hasattr(payload, "content"):
            try:
                dump = payload.model_dump(by_alias=True, mode="json")
                if "structured_content" not in payload.model_fields_set:
                    # an absent structuredContent stays absent; only a value the upstream set (null included) is one
                    dump.pop("structuredContent", None)
                return ToolResult.model_validate(dump)
            except ValidationError:
                # User-visible reshape: an MCP-looking Pydantic upstream
                # result is about to be downgraded to an opaque text blob.
                # Log at WARNING so operators notice protocol or schema
                # drift between the gateway and the upstream SDK.
                logger.warning(
                    "%s did not validate as ToolResult; falling back to text serialisation",
                    type(payload).__name__,
                    exc_info=True,
                )

        # Raw dict — only treat as MCP-shaped when strong markers are
        # present. Without this guard a REST payload that coincidentally
        # contains a top-level ``content`` field would be misread as an
        # MCP envelope and its sibling business fields silently dropped
        # (Codex P2 regression).
        if isinstance(payload, dict) and _looks_like_mcp_envelope(payload):
            try:
                return ToolResult.model_validate(payload)
            except ValidationError:
                # User-visible reshape: the heuristic admitted a dict as
                # an MCP envelope but the strict ToolResult model then
                # rejected it. Surface at WARNING so the non-conforming
                # upstream gets flagged in ops logs rather than silently
                # downgraded to text.
                logger.warning(
                    "Dict payload matched MCP-envelope heuristics but failed ToolResult validation; falling back to text serialisation",
                    exc_info=True,
                )

        # Last resort — opaque JSON body. Preserves the payload for the
        # caller to inspect while keeping the rest of the pipeline on a
        # uniform ``ToolResult`` contract. The helper's invariant is
        # "always returns a valid ``ToolResult``, never raises", so every
        # step below must be guarded — both ``BaseModel.model_dump`` and
        # ``orjson.dumps`` can raise on pathological inputs (custom
        # serialisers that throw, ``PydanticSerializationError`` —
        # ``ValueError`` subclass, not ``TypeError`` — fields holding
        # non-representable objects), and even ``str()`` / ``repr()`` /
        # ``type().__name__`` can fail on sufficiently broken proxy
        # objects.
        payload_type = _safe_type_name(payload)
        logger.debug("Coercing %s payload to opaque text content", payload_type)
        try:
            serializable_payload = payload.model_dump(mode="json", by_alias=True) if isinstance(payload, BaseModel) else payload
            serialized = orjson.dumps(serializable_payload, option=orjson.OPT_INDENT_2)
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "Payload of type %s could not be JSON-serialised; using textual fallback",
                payload_type,
                exc_info=True,
            )
            return ToolResult(content=[TextContent(type="text", text=_safe_text_repr(payload, payload_type))])
        return ToolResult(content=[TextContent(type="text", text=serialized.decode())])

    def _gateway_tool_validation_policies(self, db: Session, gateway_ids: Iterable[Any]) -> Dict[str, str]:
        """Return the stored tool validation policies of several gateways in one query.

        Args:
            db: Database session.
            gateway_ids: Gateway ids; anything that is not a non-empty string is skipped.

        Returns:
            The policy text per gateway id, for gateways that hold one.
        """
        wanted = {gateway_id for gateway_id in gateway_ids if isinstance(gateway_id, str) and gateway_id}
        if not wanted:
            return {}
        rows = db.execute(select(DbGateway.id, DbGateway.tool_validation_policy).where(DbGateway.id.in_(wanted))).all()
        return {str(gateway_id): policy for gateway_id, policy in rows if isinstance(policy, str)}

    def _gateway_tool_validation_policy(self, db: Session, gateway_id: Optional[str]) -> Optional[str]:
        """Return the stored tool validation policy of one gateway, or None."""
        if not isinstance(gateway_id, str) or not gateway_id:
            return None
        policy = db.execute(select(DbGateway.tool_validation_policy).where(DbGateway.id == gateway_id)).scalar_one_or_none()
        return policy if isinstance(policy, str) else None

    async def _require_gateway_bind_access(
        self,
        db: Session,
        gateway_id: Optional[str],
        requester_email: Optional[str],
        token_teams: Optional[List[str]] = None,
        require_sigv4: bool = False,
        require_inheritable: bool = False,
        require_url: bool = False,
    ) -> None:
        """Reject a tool binding to a gateway whose credentials the requester cannot use.

        Security: a tool bound to a gateway uses the gateway credentials. A REST tool also sends
        them to its own URL. Visibility of the gateway is not enough: the requester must own the
        gateway, be an owner of the team of a team-visibility gateway, or be a platform admin.
        The token narrowing of the requester applies as well. The rule covers every integration
        type. An unknown gateway and a hidden gateway return the same error.

        Args:
            db: Database session.
            gateway_id: Gateway the tool binds to. Without one, the check passes unless a delegation flag is set.
            requester_email: Identity that creates or changes the tool. Without one, the check fails closed.
            token_teams: Token team scope of the requester. None means admin bypass, [] means public-only.
            require_sigv4: The tool inherits the SigV4 credential of the gateway, so the gateway must use SigV4.
            require_inheritable: The tool inherits the credential of the gateway, so the gateway must use an inheritable authentication type.
            require_url: The tool resolves its endpoint against the gateway URL, so the gateway must have one.

        Raises:
            ToolError: If a delegation flag is set and the tool has no gateway, or the gateway cannot serve the delegation.
            PermissionError: If the requester is unknown, cannot access the gateway, or does not own it.
        """
        if not gateway_id:
            if require_inheritable:
                raise ToolError("A tool must belong to a gateway to inherit its credential")
            if require_url:
                raise ToolError("A tool must belong to a gateway to use an endpoint")
            return
        if not requester_email:
            raise PermissionError("A requester identity is required to bind a tool to a gateway")
        gateway = db.get(DbGateway, gateway_id)
        if gateway is None or not await check_gateway_access(db, gateway, requester_email, token_teams):
            raise PermissionError("No access to the gateway the tool would bind to")
        if require_sigv4 and gateway.auth_type != "sigv4":
            raise ToolError("The gateway does not use SigV4 authentication")
        # First-Party
        from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

        if not await PermissionService(db).check_resource_ownership(requester_email, gateway):
            raise PermissionError("Only the owner of the gateway can bind tools to it")
        if require_inheritable and not gateway_supports_credential_inheritance(gateway.auth_type, gateway.oauth_config):
            raise ToolError("The gateway does not use an authentication type that tools can inherit")
        if require_url and not gateway.url:
            raise ToolError("The gateway has no URL to resolve the tool endpoint against")

    async def owner_may_use_gateway_credential(self, db: Session, owner_email: Optional[str], gateway: GatewayAccessTarget) -> bool:
        """Decide whether the owner of a tool may use the credentials of its gateway.

        Security: gateway credentials follow ownership, not ``gateway_id``. A tool that a non-owner
        bound to the gateway, before the bind check existed, gets no gateway credential.

        Args:
            db: Database session.
            owner_email: Stored owner of the tool. A tool without an owner fails closed.
            gateway: Gateway, or a snapshot of its ``owner_email``, ``team_id`` and ``visibility``.

        Returns:
            True when the tool owner passes the gateway bind check.
        """
        if not owner_email:
            return False
        if not await check_gateway_access(db, gateway, owner_email, None):
            return False
        # First-Party
        from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

        return await PermissionService(db).check_resource_ownership(owner_email, gateway)

    async def _invocation_owner_may_use_gateway_credential(self, db: Session, tool_id: str, gateway_id: Optional[str], owner_email: Optional[str], gateway: GatewayAccessTarget) -> bool:
        """Cache denied invocation decisions for a short time.

        Args:
            db: Database session.
            tool_id: Tool ID.
            gateway_id: Gateway ID, if available.
            owner_email: Tool owner.
            gateway: Gateway ownership snapshot.

        Returns:
            True when the owner may use the credential.
        """
        if gateway_id is None:
            return await self.owner_may_use_gateway_credential(db, owner_email, gateway)
        key = (tool_id, gateway_id)
        snapshot = (owner_email, gateway.owner_email, gateway.team_id, gateway.visibility)
        now = time.monotonic()
        entry = _credential_denials.get(key)
        if entry and entry[0] > now and entry[1] == snapshot:
            _credential_denials.move_to_end(key)
            return False
        _credential_denials.pop(key, None)
        allowed = await self.owner_may_use_gateway_credential(db, owner_email, gateway)
        if not allowed:
            _credential_denials[key] = (time.monotonic() + _DENIAL_CACHE_TTL, snapshot)
            _credential_denials.move_to_end(key)
            if len(_credential_denials) > _WITHHELD_CACHE_CAPACITY:
                _credential_denials.popitem(last=False)
        return allowed

    async def find_tools_without_gateway_credential(self, db: Session) -> List[str]:
        """Find REST tools whose owners cannot use gateway credentials.

        Args:
            db: Database session.

        Returns:
            Tool IDs in deterministic order.
        """
        candidate_query = (
            select(DbTool.id, DbTool.owner_email, DbTool.auth_type, DbTool.sigv4_config, DbGateway)
            .join(DbGateway, DbGateway.id == DbTool.gateway_id)
            .where(DbTool.integration_type == "REST", or_(DbTool.owner_email.is_(None), DbGateway.owner_email.is_(None), DbTool.owner_email != DbGateway.owner_email))
            .order_by(DbTool.id)
        )
        decisions: dict[tuple[Optional[str], str], bool] = {}
        tool_ids = []
        for tool_id, owner_email, auth_type, sigv4_config, gateway in db.execute(candidate_query).all():
            inherits_sigv4 = _inherits_gateway_sigv4(auth_type, sigv4_config, gateway.auth_type)
            if not _gateway_credential_at_stake(gateway.auth_type, gateway.oauth_config, inherits_sigv4, gateway.identity_propagation):
                continue
            key = (owner_email, gateway.id)
            if key not in decisions:
                decisions[key] = await self.owner_may_use_gateway_credential(db, owner_email, gateway)
            if not decisions[key]:
                tool_ids.append(tool_id)
        return tool_ids

    @staticmethod
    def _update_auth_type(tool: DbTool, tool_update: ToolUpdate, clear_credentials: bool) -> Optional[str]:
        """Return the ``auth_type`` of the tool after the update.

        Args:
            tool: Stored tool, before the update.
            tool_update: Requested changes.
            clear_credentials: The update clears the stored credentials first.

        Returns:
            The requested auth type, else the stored one, else None when the update clears credentials.
        """
        if tool_update.auth is not None and tool_update.auth.auth_type is not None:
            return tool_update.auth.auth_type
        return None if clear_credentials else tool.auth_type

    @classmethod
    def _update_inherits_sigv4(cls, tool: DbTool, tool_update: ToolUpdate, clear_credentials: bool) -> bool:
        """Return True when the tool signs with the gateway SigV4 credential after the update.

        Args:
            tool: Stored tool, before the update.
            tool_update: Requested changes.
            clear_credentials: The update clears the stored credentials first.

        Returns:
            True when the updated tool has ``auth_type`` sigv4 and no ``sigv4_config`` of its own.
        """
        auth_type = cls._update_auth_type(tool, tool_update, clear_credentials)
        update_sigv4_config = getattr(tool_update, "sigv4_config", None)
        sigv4_config = update_sigv4_config if isinstance(update_sigv4_config, dict) else (None if clear_credentials else tool.sigv4_config)
        return auth_type == "sigv4" and not sigv4_config

    async def _build_inherited_gateway_auth_headers(
        self,
        *,
        has_gateway: bool,
        gateway_name: Optional[str],
        gateway_auth_type: Optional[str],
        gateway_auth_value: Optional[str],
        gateway_oauth_config: Optional[dict],
        gateway_ca_cert: Optional[str],
        gateway_client_cert: Optional[str],
        gateway_client_key: Optional[str],
    ) -> Dict[str, str]:
        """Build the request headers of a REST tool that inherits the credential of its gateway.

        Args:
            has_gateway: Whether the tool belongs to a gateway.
            gateway_name: Gateway name, for error text.
            gateway_auth_type: Authentication type of the gateway.
            gateway_auth_value: Encoded credential of the gateway.
            gateway_oauth_config: OAuth configuration of the gateway.
            gateway_ca_cert: CA certificate of the gateway.
            gateway_client_cert: Client certificate of the gateway.
            gateway_client_key: Client key of the gateway.

        Returns:
            Headers that carry the gateway credential.

        Raises:
            ToolInvocationError: If the gateway has no credential that a tool can inherit, or the OAuth token request fails.
        """
        if not has_gateway or not gateway_supports_credential_inheritance(gateway_auth_type, gateway_oauth_config):
            raise ToolInvocationError("The tool cannot inherit a credential from its gateway")
        if gateway_auth_type == "oauth":
            try:
                access_token = await self.oauth_manager.get_access_token(
                    gateway_oauth_config,
                    ca_certificate=gateway_ca_cert,
                    client_cert=gateway_client_cert,
                    client_key=gateway_client_key,
                )
            except Exception as e:
                logger.error("Failed to obtain OAuth access token from gateway %s for an inheriting tool: %s", SecurityValidator.sanitize_log_message(gateway_name or ""), e)
                raise ToolInvocationError(f"OAuth authentication failed: {unexpected_error_detail(e)}")
            return {"Authorization": f"Bearer {access_token}"}
        credentials = decode_auth(gateway_auth_value) if gateway_auth_value else {}
        credentials = {k: SecurityValidator.sanitize_credential_value(v) for k, v in credentials.items()}
        return {k: v for k, v in credentials.items() if k and v}

    async def register_tool(
        self,
        db: Session,
        tool: ToolCreate,
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
        import_batch_id: Optional[str] = None,
        federation_source: Optional[str] = None,
        team_id: Optional[str] = None,
        owner_email: Optional[str] = None,
        visibility: str = None,
        user_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        *,
        a2a_agent: Optional[DbA2AAgent] = None,
        a2a_requester_email: Optional[str] = None,
    ) -> ToolRead:
        """Register a new tool with team support.

        Args:
            db: Database session.
            tool: Tool creation schema.
            created_by: Username who created this tool.
            created_from_ip: IP address of creator.
            created_via: Creation method (ui, api, import, federation).
            created_user_agent: User agent of creation request.
            import_batch_id: UUID for bulk import operations.
            federation_source: Source gateway for federated tools.
            team_id: Optional team ID to assign tool to.
            owner_email: Optional owner email for tool ownership.
            visibility: Tool visibility (private, team, public).
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.
            token_teams: Token team scope of the requester, used for the gateway bind check. None means admin bypass, [] means public-only.
            a2a_agent: Persisted agent for a gateway-managed A2A tool.
            a2a_requester_email: Authenticated requester for agent visibility checks.

        Returns:
            Created tool information.

        Raises:
            IntegrityError: If there is a database integrity error.
            ToolNameConflictError: If a tool with the same name and visibility public exists.
            ToolError: For other tool registration errors.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock, AsyncMock
            >>> from mcpgateway.schemas import ToolRead
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool = MagicMock()
            >>> tool.name = 'test'
            >>> tool.extension_metadata = None
            >>> tool.gateway_id = None
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> mock_gateway = MagicMock()
            >>> mock_gateway.name = 'test_gateway'
            >>> db.add = MagicMock()
            >>> db.commit = MagicMock()
            >>> def mock_refresh(obj):
            ...     obj.gateway = mock_gateway
            >>> db.refresh = MagicMock(side_effect=mock_refresh)
            >>> service._notify_tool_added = AsyncMock()
            >>> service.convert_tool_to_read = MagicMock(return_value='tool_read')
            >>> ToolRead.model_validate = MagicMock(return_value='tool_read')
            >>> import asyncio
            >>> asyncio.run(service.register_tool(db, tool))
            'tool_read'
        """
        try:
            persisted_agent = None
            if tool.integration_type == "A2A":
                persisted_agent = db.get(DbA2AAgent, a2a_agent.id, populate_existing=True, with_for_update=True) if a2a_agent is not None else None
                if persisted_agent is None or persisted_agent.tool_id or not agent_visible_to(db, persisted_agent, a2a_requester_email or created_by, token_teams):
                    raise ToolValidationError("A2A tools must be created from an accessible agent")
                team_id, owner_email, visibility = persisted_agent.team_id, persisted_agent.owner_email, persisted_agent.visibility
                tool = tool.model_copy(update={"annotations": {**(tool.annotations or {}), "a2a_agent_id": persisted_agent.id}})
            elif a2a_agent is not None:
                raise ToolValidationError("Agent binding requires an A2A tool")
            if tool.auth is None:
                auth_type = None
                auth_value = None
            else:
                auth_type = tool.auth.auth_type
                auth_value = tool.auth.auth_value
            tool_sigv4_config = protect_sigv4_config_sync(tool.sigv4_config) if auth_type == "sigv4" and tool.sigv4_config else None
            tool_endpoint = _declared_endpoint(tool)
            await self._require_gateway_bind_access(
                db,
                tool.gateway_id,
                owner_email or created_by,
                token_teams,
                require_sigv4=auth_type == "sigv4" and not tool_sigv4_config,
                **_delegation_bind_flags(auth_type == "inherit", bool(tool_endpoint)),
            )

            if visibility is None:
                visibility = tool.visibility or "public"

            tool_extension_metadata = optional_extension_metadata(getattr(tool, "extension_metadata", None))
            validate_extension_metadata(tool_extension_metadata)

            if policy_text(tool.tool_validation_policy):
                await check_policy_permission(db, owner_email or created_by, resource_type="tools", team_id=team_id)
            refusal = admit_tool(
                description=tool.description,
                tool_name=tool.name,
                tool_policy=tool.tool_validation_policy,
                gateway_policy=self._gateway_tool_validation_policy(db, tool.gateway_id),
                context="register_tool",
            )
            if refusal:
                raise ToolValidationError(f"Tool {tool.name!r} {refusal}")

            # Validate tool content for malicious patterns (CWE-20 fix - Issue #6)
            # Scan tool name, description, and inputSchema
            # Convert to string to handle both string and non-string inputs
            if tool.name:
                self._content_security.detect_malicious_patterns(
                    content=str(tool.name),
                    content_type="Tool name",
                    user_email=owner_email or created_by,
                    ip_address=created_from_ip,
                )
            if tool.description:
                self._content_security.detect_malicious_patterns(
                    content=str(tool.description),
                    content_type="Tool description",
                    user_email=owner_email or created_by,
                    ip_address=created_from_ip,
                )
            if tool.input_schema:
                # Convert inputSchema to string for pattern scanning
                # Handle both dict objects and test mocks gracefully
                try:
                    schema_str = orjson.dumps(tool.input_schema).decode()
                    self._content_security.detect_malicious_patterns(
                        content=schema_str,
                        content_type="Tool inputSchema",
                        user_email=owner_email or created_by,
                        ip_address=created_from_ip,
                    )
                except (TypeError, ValueError):
                    # Skip validation if schema is not JSON-serializable (e.g., test mocks)
                    pass

            # Check for existing tool with the same name and visibility
            if visibility.lower() == "public":
                # Check for existing public tool with the same name
                existing_tool = db.execute(select(DbTool).where(DbTool.name == tool.name, DbTool.visibility == "public")).scalar_one_or_none()  # pylint: disable=comparison-with-callable
                if existing_tool:
                    raise ToolNameConflictError(existing_tool.name, enabled=existing_tool.enabled, tool_id=existing_tool.id, visibility=existing_tool.visibility)
            elif visibility.lower() == "team" and team_id:
                # Check for existing team tool with the same name, team_id
                existing_tool = db.execute(
                    select(DbTool).where(DbTool.name == tool.name, DbTool.visibility == "team", DbTool.team_id == team_id)  # pylint: disable=comparison-with-callable
                ).scalar_one_or_none()
                if existing_tool:
                    raise ToolNameConflictError(existing_tool.name, enabled=existing_tool.enabled, tool_id=existing_tool.id, visibility=existing_tool.visibility)

            db_tool = DbTool(
                original_name=tool.name,
                custom_name=tool.name,
                custom_name_slug=slugify(tool.name),
                display_name=tool.displayName or tool.name,
                title=tool.title,
                url=str(tool.url) if tool.url is not None else None,
                endpoint=tool_endpoint,
                description=tool.description,
                original_description=tool.description,
                integration_type=tool.integration_type,
                request_type=tool.request_type,
                headers=_protect_tool_headers_for_storage(tool.headers),
                input_schema=tool.input_schema,
                output_schema=tool.output_schema,
                annotations=tool.annotations,
                tool_validation_policy=tool.tool_validation_policy,
                extension_metadata=tool_extension_metadata,
                jsonpath_filter=tool.jsonpath_filter,
                auth_type=auth_type,
                auth_value=auth_value,
                sigv4_config=tool_sigv4_config,
                gateway_id=tool.gateway_id,
                tags=tool.tags or [],
                # Metadata fields
                created_by=created_by,
                created_from_ip=created_from_ip,
                created_via=created_via,
                created_user_agent=created_user_agent,
                import_batch_id=import_batch_id,
                federation_source=federation_source,
                version=1,
                # Team scoping fields
                team_id=team_id,
                owner_email=owner_email or created_by,
                visibility=visibility,
                # passthrough REST tools fields
                base_url=tool.base_url if tool.integration_type == "REST" else None,
                path_template=tool.path_template if tool.integration_type == "REST" else None,
                query_mapping=tool.query_mapping if tool.integration_type == "REST" else None,
                header_mapping=tool.header_mapping if tool.integration_type == "REST" else None,
                timeout_ms=tool.timeout_ms if tool.integration_type == "REST" else None,
                expose_passthrough=(tool.expose_passthrough if tool.integration_type == "REST" and tool.expose_passthrough is not None else True) if tool.integration_type == "REST" else None,
                allowlist=tool.allowlist if tool.integration_type == "REST" else None,
                plugin_chain_pre=tool.plugin_chain_pre if tool.integration_type == "REST" else None,
                plugin_chain_post=tool.plugin_chain_post if tool.integration_type == "REST" else None,
            )
            db.add(db_tool)
            if persisted_agent is not None:
                persisted_agent.tool = db_tool
            db.commit()
            db.refresh(db_tool)
            after_import_commit_sync(notify_dataplane)
            await after_import_commit(self._notify_tool_added, db_tool)
            if db_tool.tool_validation_policy:
                after_import_commit_sync(
                    record_policy_change,
                    resource_type="tool",
                    resource_id=db_tool.id,
                    resource_name=db_tool.name,
                    team_id=db_tool.team_id,
                    user_email=owner_email or created_by,
                    old=None,
                    new=db_tool.tool_validation_policy,
                )

            # Structured logging: Audit trail for tool creation
            after_import_commit_sync(
                audit_trail.log_action,
                user_id=user_id or created_by or SYSTEM_ACTOR,
                action="create_tool",
                resource_type="tool",
                resource_id=db_tool.id,
                resource_name=db_tool.name,
                user_email=owner_email,
                team_id=team_id,
                client_ip=created_from_ip,
                user_agent=created_user_agent,
                new_values={
                    "name": db_tool.name,
                    "display_name": db_tool.display_name,
                    "visibility": visibility,
                    "integration_type": db_tool.integration_type,
                    **sigv4_audit_values(getattr(db_tool, "sigv4_config", None), registration=True),
                },
                context={
                    "created_via": created_via,
                    "import_batch_id": import_batch_id,
                    "federation_source": federation_source,
                },
            )

            # Structured logging: Log successful tool creation
            structured_logger.log(
                level="INFO",
                message="Tool created successfully",
                event_type="tool_created",
                component="tool_service",
                user_id=created_by,
                user_email=owner_email,
                team_id=team_id,
                resource_type="tool",
                resource_id=db_tool.id,
                custom_fields={
                    "tool_name": db_tool.name,
                    "visibility": visibility,
                    "integration_type": db_tool.integration_type,
                },
            )

            # Refresh db_tool after logging commits (they expire the session objects)
            db.refresh(db_tool)

            # Invalidate cache after successful creation
            cache = _get_registry_cache()
            await after_import_commit(cache.invalidate_tools)
            tool_lookup_cache = _get_tool_lookup_cache()
            await after_import_commit(tool_lookup_cache.invalidate, db_tool.name, gateway_id=str(db_tool.gateway_id) if db_tool.gateway_id else None)
            # Also invalidate tags cache since tool tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await after_import_commit(admin_stats_cache.invalidate_tags)

            return self.convert_tool_to_read(db_tool, requesting_user_email=getattr(db_tool, "owner_email", None))
        except IntegrityError as ie:
            db.rollback()
            logger.error("IntegrityError during tool registration: %s", ie)

            # Structured logging: Log database integrity error
            structured_logger.log(
                level="ERROR",
                message="Tool creation failed due to database integrity error",
                event_type="tool_creation_failed",
                component="tool_service",
                user_id=created_by,
                user_email=owner_email,
                error=ie,
                custom_fields={
                    "tool_name": tool.name,
                },
            )
            raise ie
        except ToolNameConflictError as tnce:
            db.rollback()
            logger.error("ToolNameConflictError during tool registration: %s", tnce)

            # Structured logging: Log name conflict error
            structured_logger.log(
                level="WARNING",
                message="Tool creation failed due to name conflict",
                event_type="tool_name_conflict",
                component="tool_service",
                user_id=created_by,
                user_email=owner_email,
                custom_fields={
                    "tool_name": tool.name,
                    "visibility": visibility,
                },
            )
            raise tnce
        except (PermissionError, ToolValidationError):
            db.rollback()
            raise
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic tool creation failure
            structured_logger.log(
                level="ERROR",
                message="Tool creation failed",
                event_type="tool_creation_failed",
                component="tool_service",
                user_id=created_by,
                user_email=owner_email,
                error=e,
                custom_fields={
                    "tool_name": tool.name,
                },
            )
            raise ToolError(f"Failed to register tool: {unexpected_error_detail(e)}")

    async def register_tools_bulk(
        self,
        db: Session,
        tools: List[ToolCreate],
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
        import_batch_id: Optional[str] = None,
        federation_source: Optional[str] = None,
        team_id: Optional[str] = None,
        owner_email: Optional[str] = None,
        visibility: Optional[str] = "public",
        conflict_strategy: str = "skip",
        user_email: Optional[str] = None,
        user_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Register multiple tools in bulk with a single commit.

        This method provides significant performance improvements over individual
        tool registration by:
        - Using db.add_all() instead of individual db.add() calls
        - Performing a single commit for all tools
        - Batch conflict detection
        - Chunking for very large imports (>500 items)

        Args:
            db: Database session
            tools: List of tool creation schemas
            created_by: Username who created these tools
            created_from_ip: IP address of creator
            created_via: Creation method (ui, api, import, federation)
            created_user_agent: User agent of creation request
            import_batch_id: UUID for bulk import operations
            federation_source: Source gateway for federated tools
            team_id: Team ID to assign the tools to
            owner_email: Email of the user who owns these tools
            visibility: Tool visibility level (private, team, public)
            conflict_strategy: How to handle conflicts (skip, update, rename, fail)
            user_email: Email of the authenticated caller. The "update" strategy modifies
                an existing tool only when this caller owns it. Without it, no existing
                tool is modified.
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.
            token_teams: Token team scope of the requester, used for the gateway bind check. None means admin bypass, [] means public-only.

        Returns:
            Dict with statistics:
                - created: Number of tools created
                - updated: Number of tools updated
                - skipped: Number of tools skipped
                - failed: Number of tools that failed
                - errors: List of error messages

        Raises:
            ToolError: If bulk registration fails critically

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tools = [MagicMock(), MagicMock()]
            >>> import asyncio
            >>> try:
            ...     result = asyncio.run(service.register_tools_bulk(db, tools))
            ... except Exception:
            ...     pass
        """
        if not tools:
            return {"created": 0, "updated": 0, "skipped": 0, "failed": 0, "errors": []}

        stats = {"created": 0, "updated": 0, "skipped": 0, "failed": 0, "errors": []}

        may_set_policy = False
        if any(policy_text(getattr(tool, "tool_validation_policy", None)) for tool in tools):
            try:
                await check_policy_permission(db, user_email or owner_email or created_by, resource_type="tools", team_id=team_id)
                may_set_policy = True
            except PermissionError as exc:
                logger.info("Bulk import by %r: rows that set a tool validation policy will fail: %s", user_email or created_by, exc)

        # Process in chunks to avoid memory issues and SQLite parameter limits
        chunk_size = 500

        for chunk_start in range(0, len(tools), chunk_size):
            chunk, denied_errors = await self._drop_unauthorized_gateway_binds(db, tools[chunk_start : chunk_start + chunk_size], user_email or owner_email or created_by, token_teams)
            stats["failed"] += len(denied_errors)
            stats["errors"].extend(denied_errors)
            if not chunk:
                continue
            existing_tools_map, unowned_names = await self._load_authorized_tool_conflicts(db, chunk, conflict_strategy, visibility, team_id, owner_email, created_by, user_email, token_teams)
            chunk_stats = self._process_tool_chunk(
                db,
                chunk=chunk,
                conflict_strategy=conflict_strategy,
                visibility=visibility,
                team_id=team_id,
                owner_email=owner_email,
                created_by=created_by,
                created_from_ip=created_from_ip,
                created_via=created_via,
                created_user_agent=created_user_agent,
                import_batch_id=import_batch_id,
                federation_source=federation_source,
                unowned_names=unowned_names,
                existing_tools_map=existing_tools_map,
                may_set_policy=may_set_policy,
                user_id=user_id,
            )

            # Aggregate stats
            for key, value in chunk_stats.items():
                if key == "errors":
                    stats[key].extend(value)
                else:
                    stats[key] += value

            if chunk_stats["created"] or chunk_stats["updated"]:
                cache = _get_registry_cache()
                await cache.invalidate_tools()
                tool_lookup_cache = _get_tool_lookup_cache()
                tool_name_map: Dict[str, Optional[str]] = {}
                for tool in chunk:
                    name = getattr(tool, "name", None)
                    if not name:
                        continue
                    gateway_id = getattr(tool, "gateway_id", None)
                    tool_name_map[name] = str(gateway_id) if gateway_id else tool_name_map.get(name)
                local_server_ids = self._server_ids_for_tool_names_cache_invalidation(db, {name for name, gateway_id in tool_name_map.items() if gateway_id is None})
                for tool_name, gateway_id in tool_name_map.items():
                    await tool_lookup_cache.invalidate(tool_name, gateway_id=gateway_id, affected_server_ids=local_server_ids if gateway_id is None else None)
                # Also invalidate tags cache since tool tags may have changed
                # First-Party
                from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

                await admin_stats_cache.invalidate_tags()

        return stats

    async def _drop_unauthorized_gateway_binds(
        self,
        db: Session,
        chunk: List[ToolCreate],
        requester_email: Optional[str],
        token_teams: Optional[List[str]],
    ) -> tuple:
        """Split a bulk chunk into tools the requester may register and error messages for the rest.

        A tool with a ``gateway_id`` needs the gateway bind check. A tool with ``auth_type`` sigv4,
        a ``gateway_id`` and no ``sigv4_config`` inherits the gateway credential and also needs a SigV4 gateway.
        A tool with ``auth_type`` inherit needs a gateway with an inheritable credential. A tool with an
        ``endpoint`` needs a gateway with a URL. Each distinct check is run once per chunk.

        Args:
            db: Database session.
            chunk: Tools to register.
            requester_email: Identity of the requester. Without one, every tool with a gateway is dropped.
            token_teams: Token team scope of the requester.

        Returns:
            Tuple of the tools that may be registered and the error messages of the dropped tools.
        """
        allowed: List[ToolCreate] = []
        errors: List[str] = []
        decisions: Dict[Tuple[Optional[str], bool, bool, bool], Optional[Exception]] = {}
        for tool in chunk:
            auth_type = tool.auth.auth_type if tool.auth is not None else None
            inherits_sigv4 = auth_type == "sigv4" and not tool.sigv4_config
            inherits_credential = auth_type == "inherit"
            uses_endpoint = bool(_declared_endpoint(tool))
            if not tool.gateway_id and not (inherits_credential or uses_endpoint):
                allowed.append(tool)
                continue
            key = (tool.gateway_id, inherits_sigv4, inherits_credential, uses_endpoint)
            if key not in decisions:
                try:
                    await self._require_gateway_bind_access(db, key[0], requester_email, token_teams, require_sigv4=key[1], **_delegation_bind_flags(key[2], key[3]))
                    decisions[key] = None
                except (PermissionError, ToolError) as exc:
                    decisions[key] = exc
            if decisions[key] is None:
                allowed.append(tool)
            else:
                errors.append(f"Tool {tool.name!r}: {decisions[key]}")
        return allowed, errors

    @staticmethod
    def _existing_tools_query(tool_names: List[str], visibility: str, team_id: Optional[str], owner_email: Optional[str], created_by: Optional[str]):
        """Build the conflict lookup for bulk registration within the requested scope.

        Args:
            tool_names: Tool names to look up.
            visibility: Tool visibility level ("public", "team", or "private").
            team_id: Team ID for team-scoped tools.
            owner_email: Email of the tool owner.
            created_by: Email of the user creating the tools.

        Returns:
            Select statement matching existing tools by name within the scope.
        """
        if visibility.lower() == "public":
            return select(DbTool).where(DbTool.name.in_(tool_names), DbTool.visibility == "public")
        if visibility.lower() == "team" and team_id:
            return select(DbTool).where(DbTool.name.in_(tool_names), DbTool.visibility == "team", DbTool.team_id == team_id)
        # Private tools - check by owner
        return select(DbTool).where(DbTool.name.in_(tool_names), DbTool.visibility == "private", DbTool.owner_email == (owner_email or created_by))

    async def _load_authorized_tool_conflicts(
        self,
        db: Session,
        chunk: List[ToolCreate],
        conflict_strategy: str,
        visibility: str,
        team_id: Optional[str],
        owner_email: Optional[str],
        created_by: Optional[str],
        user_email: Optional[str],
        token_teams: Optional[List[str]] = None,
    ) -> tuple:
        """Load the existing tools for a chunk once and decide which the caller may not modify.

        The chunk processor mutates exactly the rows returned here. A tool that appears after
        this query is not in the map, so it can never be updated without an ownership decision.

        Args:
            db: The SQLAlchemy database session.
            chunk: List of ToolCreate objects to process.
            conflict_strategy: Strategy for handling conflicts ("skip", "update", "rename", or "fail").
            visibility: Tool visibility level ("public", "team", or "private").
            team_id: Team ID for team-scoped tools.
            owner_email: Email of the tool owner.
            created_by: Email of the user creating the tools.
            user_email: Email of the authenticated caller. When empty, every existing tool is unowned.
            token_teams: Token team scope of the caller, for the gateway bind check of existing tools.

        Returns:
            Tuple of the existing tools map keyed by name and the frozen set of names the caller must not modify.
        """
        tool_names = [name for name in (getattr(tool, "name", None) for tool in chunk) if name]
        existing_tools = db.execute(self._existing_tools_query(tool_names, visibility, team_id, owner_email, created_by)).scalars().all()
        existing_tools_map = {tool.name: tool for tool in existing_tools}
        if conflict_strategy != "update":
            return existing_tools_map, frozenset()
        if not user_email:
            return existing_tools_map, frozenset(existing_tools_map)

        # First-Party
        from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

        permission_service = PermissionService(db)
        bind_allowed: Dict[str, bool] = {}
        unowned = []
        for name, tool in existing_tools_map.items():
            if not await permission_service.check_resource_ownership(user_email, tool):
                unowned.append(name)
                continue
            # A chunk can repeat a name, and every item with that name updates the same row.
            if not tool.gateway_id or not any(
                _gateway_bind_check_needed(tool, incoming.url, incoming.auth, incoming.integration_type, _declared_endpoint(incoming)) for incoming in chunk if incoming.name == name
            ):
                continue
            if tool.gateway_id not in bind_allowed:
                try:
                    await self._require_gateway_bind_access(db, tool.gateway_id, user_email, token_teams)
                    bind_allowed[tool.gateway_id] = True
                except PermissionError:
                    bind_allowed[tool.gateway_id] = False
            if not bind_allowed[tool.gateway_id]:
                logger.info("Bulk update denied for tool %s: no bind access to gateway %s", SecurityValidator.sanitize_log_message(name), SecurityValidator.sanitize_log_message(str(tool.gateway_id)))
                unowned.append(name)
        return existing_tools_map, frozenset(unowned)

    def _process_tool_chunk(
        self,
        db: Session,
        chunk: List[ToolCreate],
        conflict_strategy: str,
        visibility: str,
        team_id: Optional[int],
        owner_email: Optional[str],
        created_by: str,
        created_from_ip: Optional[str],
        created_via: Optional[str],
        created_user_agent: Optional[str],
        import_batch_id: Optional[str],
        federation_source: Optional[str],
        unowned_names: frozenset = frozenset(),
        existing_tools_map: Optional[dict] = None,
        may_set_policy: bool = False,
        user_id: Optional[str] = None,
    ) -> dict:
        """Process a chunk of tools for bulk import.

        Args:
            db: The SQLAlchemy database session.
            chunk: List of ToolCreate objects to process.
            conflict_strategy: Strategy for handling conflicts ("skip", "update", or "fail").
            visibility: Tool visibility level ("public", "team", or "private").
            team_id: Team ID for team-scoped tools.
            owner_email: Email of the tool owner.
            created_by: Email of the user creating the tools.
            created_from_ip: IP address of the request origin.
            created_via: Source of the creation (e.g., "api", "ui").
            created_user_agent: User agent string from the request.
            import_batch_id: Batch identifier for bulk imports.
            federation_source: Source identifier for federated tools.
            unowned_names: Names of existing tools the caller may not modify.
            existing_tools_map: Conflicting tools already loaded and authorized by the caller. When
                given, no second conflict query runs, so only checked rows can be modified.
            may_set_policy: Whether the caller holds the permission to set a tool validation policy.
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.

        Returns:
            dict: Statistics dictionary with keys "created", "updated", "skipped", "failed", and "errors".
        """
        stats = {"created": 0, "updated": 0, "skipped": 0, "failed": 0, "errors": []}

        try:
            if existing_tools_map is None:
                tool_names = [tool.name for tool in chunk]
                existing_tools_query = self._existing_tools_query(tool_names, visibility, team_id, owner_email, created_by)
                existing_tools = db.execute(existing_tools_query).scalars().all()
                existing_tools_map = {tool.name: tool for tool in existing_tools}
                unowned_names = frozenset(existing_tools_map)

            tools_to_add = []
            tools_to_update = []
            previous_sigv4_configs: dict[int, Any] = {}
            gateway_policies = self._gateway_tool_validation_policies(db, (tool.gateway_id for tool in chunk))

            for tool in chunk:
                result = self._process_single_tool_for_bulk(
                    tool=tool,
                    existing_tools_map=existing_tools_map,
                    conflict_strategy=conflict_strategy,
                    visibility=visibility,
                    team_id=team_id,
                    owner_email=owner_email,
                    created_by=created_by,
                    created_from_ip=created_from_ip,
                    created_via=created_via,
                    created_user_agent=created_user_agent,
                    import_batch_id=import_batch_id,
                    federation_source=federation_source,
                    unowned_names=unowned_names,
                    gateway_policy=gateway_policies.get(tool.gateway_id),
                    may_set_policy=may_set_policy,
                )

                if result["status"] == "add":
                    tools_to_add.append(result["tool"])
                    stats["created"] += 1
                elif result["status"] == "update":
                    tools_to_update.append(result["tool"])
                    previous_sigv4_configs[id(result["tool"])] = result.get("previous_sigv4_config")
                    stats["updated"] += 1
                elif result["status"] == "skip":
                    stats["skipped"] += 1
                elif result["status"] == "fail":
                    stats["failed"] += 1
                    stats["errors"].append(result["error"])

            if conflict_strategy == "update" and tools_to_add:
                # A tool committed after the authorized load is a new collision. Reject it; never modify it.
                added_names = [db_tool.name for db_tool in tools_to_add]
                late_names = {row.name for row in db.execute(self._existing_tools_query(added_names, visibility, team_id, owner_email, created_by)).scalars().all()}
                rejected = [db_tool for db_tool in tools_to_add if db_tool.name in late_names]
                if rejected:
                    tools_to_add = [db_tool for db_tool in tools_to_add if db_tool.name not in late_names]
                    stats["created"] -= len(rejected)
                    stats["failed"] += len(rejected)
                    stats["errors"].extend(f"Tool name conflict: {db_tool.name}" for db_tool in rejected)

            # Bulk add new tools
            if tools_to_add:
                db.add_all(tools_to_add)

            audit_counts: dict[str | None, dict[str, int]] = {}
            audit_sigv4_fingerprints: dict[str | None, set[str]] = {}
            audit_sigv4_changes: list[tuple[Any, dict[str, Any]]] = []
            for operation, tools in (("created", tools_to_add), ("updated", tools_to_update)):
                for db_tool in tools:
                    counts = audit_counts.setdefault(db_tool.team_id, {"created": 0, "updated": 0})
                    counts[operation] += 1
                    current_sigv4_config = getattr(db_tool, "sigv4_config", None)
                    fingerprint = sigv4_audit_values(current_sigv4_config, registration=True).get("sigv4_key_fingerprint")
                    if fingerprint:
                        audit_sigv4_fingerprints.setdefault(db_tool.team_id, set()).add(fingerprint)
                    if operation == "created":
                        change = sigv4_audit_values(current_sigv4_config, registration=True)
                    else:
                        change = sigv4_audit_values(current_sigv4_config, previous_sigv4_configs.get(id(db_tool)))
                    if change:
                        audit_sigv4_changes.append((db_tool, change))

            # Commit the chunk
            db.commit()
            notify_dataplane()

            # Refresh tools for notifications and audit trail
            for db_tool in tools_to_add:
                db.refresh(db_tool)
                # Notify subscribers (sync call in async context handled by caller)

            audit_sigv4_tools: dict[str | None, list[dict[str, Any]]] = {}
            for db_tool, change in audit_sigv4_changes:
                audit_sigv4_tools.setdefault(db_tool.team_id, []).append({"tool_id": getattr(db_tool, "id", None), "name": getattr(db_tool, "name", None), **change})

            for audit_team_id, counts in audit_counts.items():
                audit_trail.log_action(
                    user_id=user_id or created_by or SYSTEM_ACTOR,
                    action="bulk_create_tools" if counts["created"] else "bulk_update_tools",
                    resource_type="tool",
                    resource_id=None,
                    team_id=audit_team_id,
                    details={
                        "count": sum(counts.values()),
                        "import_batch_id": import_batch_id,
                        **({"sigv4_key_fingerprints": sorted(audit_sigv4_fingerprints[audit_team_id])} if audit_team_id in audit_sigv4_fingerprints else {}),
                        **({"sigv4_tools": audit_sigv4_tools[audit_team_id]} if audit_team_id in audit_sigv4_tools else {}),
                    },
                )

        except Exception as e:
            db.rollback()
            logger.error("Failed to process tool chunk: %s", str(e))
            stats["failed"] += len(chunk)
            stats["errors"].append(f"Chunk processing failed: {unexpected_error_detail(e)}")

        return stats

    def _process_single_tool_for_bulk(
        self,
        tool: ToolCreate,
        existing_tools_map: dict,
        conflict_strategy: str,
        visibility: str,
        team_id: Optional[int],
        owner_email: Optional[str],
        created_by: str,
        created_from_ip: Optional[str],
        created_via: Optional[str],
        created_user_agent: Optional[str],
        import_batch_id: Optional[str],
        federation_source: Optional[str],
        unowned_names: frozenset = frozenset(),
        gateway_policy: Optional[str] = None,
        may_set_policy: bool = False,
    ) -> dict:
        """Process a single tool for bulk import.

        Args:
            tool: ToolCreate object to process.
            existing_tools_map: Dictionary mapping tool names to existing DbTool objects.
            conflict_strategy: Strategy for handling conflicts ("skip", "update", or "fail").
            visibility: Tool visibility level ("public", "team", or "private").
            team_id: Team ID for team-scoped tools.
            owner_email: Email of the tool owner.
            created_by: Email of the user creating the tool.
            created_from_ip: IP address of the request origin.
            created_via: Source of the creation (e.g., "api", "ui").
            created_user_agent: User agent string from the request.
            import_batch_id: Batch identifier for bulk imports.
            federation_source: Source identifier for federated tools.
            unowned_names: Names of existing tools the caller may not modify.
            gateway_policy: Tool validation policy of the tool's gateway, or None.
            may_set_policy: Whether the caller holds the permission to set a tool validation policy.

        Returns:
            dict: Result dictionary with "status" key ("add", "update", "skip", or "fail")
                and either "tool" (DbTool object) or "error" (error message). An "update" result also carries
                "previous_sigv4_config", the stored SigV4 configuration before the overwrite.
        """
        try:
            # Same three US-3 malicious-pattern scans that register_tool() runs.
            # Keep these in lock-step with the single-tool path.
            if tool.name:
                self._content_security.detect_malicious_patterns(
                    content=str(tool.name),
                    content_type="Tool name",
                    user_email=owner_email or created_by,
                    ip_address=created_from_ip,
                )
            if tool.description:
                self._content_security.detect_malicious_patterns(
                    content=str(tool.description),
                    content_type="Tool description",
                    user_email=owner_email or created_by,
                    ip_address=created_from_ip,
                )
            if tool.input_schema:
                try:
                    schema_str = orjson.dumps(tool.input_schema).decode()
                    self._content_security.detect_malicious_patterns(
                        content=schema_str,
                        content_type="Tool inputSchema",
                        user_email=owner_email or created_by,
                        ip_address=created_from_ip,
                    )
                except (TypeError, ValueError):
                    # Mirror register_tool(): skip scan when inputSchema isn't JSON-serializable
                    # (e.g. MagicMock in tests). Don't hide actual violations - only this narrow
                    # pre-scan serialization step.
                    pass

            if policy_text(tool.tool_validation_policy) and not may_set_policy:
                return {"status": "fail", "error": f"Tool {tool.name!r} sets a tool validation policy, which requires the {Permissions.VALIDATION_POLICY_MANAGE} permission"}
            refusal = admit_tool(
                description=tool.description,
                tool_name=tool.name,
                tool_policy=tool.tool_validation_policy,
                gateway_policy=gateway_policy,
                context="register_tools_bulk",
            )
            if refusal:
                return {"status": "fail", "error": f"Tool {tool.name!r} {refusal}"}

            if tool.integration_type == "A2A":
                return {"status": "fail", "error": "A2A tools must be created from an accessible agent"}

            # Extract auth information
            if tool.auth is None:
                auth_type = None
                auth_value = None
            else:
                auth_type = tool.auth.auth_type
                auth_value = tool.auth.auth_value

            tool_team_id = team_id
            tool_owner_email = owner_email or created_by
            tool_visibility = visibility if visibility is not None else (getattr(tool, "visibility", None) or "public")

            existing_tool = existing_tools_map.get(tool.name)

            if existing_tool:
                # Handle conflict based on strategy
                if conflict_strategy == "skip":
                    return {"status": "skip"}
                if conflict_strategy == "update":
                    if tool.name in unowned_names:
                        return {"status": "fail", "error": f"Permission denied: cannot update tool {tool.name}"}
                    if existing_tool.integration_type == "A2A":
                        return {"status": "fail", "error": f"Cannot overwrite A2A tool {tool.name}"}
                    if (auth_type == "inherit" or _declared_endpoint(tool)) and existing_tool.gateway_id != tool.gateway_id:
                        return {"status": "fail", "error": f"Tool {tool.name!r} belongs to a different gateway than the imported tool"}
                    previous_sigv4_config = getattr(existing_tool, "sigv4_config", None)
                    # Update existing tool
                    existing_tool.display_name = tool.displayName or tool.name
                    existing_tool.title = tool.title
                    existing_tool.url = str(tool.url) if tool.url is not None else None
                    existing_tool.endpoint = _declared_endpoint(tool)
                    existing_tool.description = tool.description
                    if getattr(existing_tool, "original_description", None) is None:
                        existing_tool.original_description = tool.description
                    existing_tool.integration_type = tool.integration_type
                    existing_tool.request_type = tool.request_type
                    existing_tool.headers = _protect_tool_headers_for_storage(tool.headers, existing_headers=existing_tool.headers)
                    existing_tool.input_schema = tool.input_schema
                    existing_tool.output_schema = tool.output_schema
                    existing_tool.annotations = tool.annotations
                    existing_tool.jsonpath_filter = tool.jsonpath_filter
                    existing_tool.auth_type = auth_type
                    existing_tool.auth_value = auth_value
                    existing_tool.sigv4_config = protect_sigv4_config_sync(tool.sigv4_config, existing_tool.sigv4_config) if auth_type == "sigv4" else None
                    existing_tool.tags = tool.tags or []
                    existing_tool.modified_by = created_by
                    existing_tool.modified_from_ip = created_from_ip
                    existing_tool.modified_via = created_via
                    existing_tool.modified_user_agent = created_user_agent
                    existing_tool.updated_at = datetime.now(timezone.utc)
                    existing_tool.version = (existing_tool.version or 1) + 1

                    # Update REST-specific fields if applicable
                    if tool.integration_type == "REST":
                        existing_tool.base_url = tool.base_url
                        existing_tool.path_template = tool.path_template
                        existing_tool.query_mapping = tool.query_mapping
                        existing_tool.header_mapping = tool.header_mapping
                        existing_tool.timeout_ms = tool.timeout_ms
                        existing_tool.expose_passthrough = tool.expose_passthrough if tool.expose_passthrough is not None else True
                        existing_tool.allowlist = tool.allowlist
                        existing_tool.plugin_chain_pre = tool.plugin_chain_pre
                        existing_tool.plugin_chain_post = tool.plugin_chain_post

                    return {"status": "update", "tool": existing_tool, "previous_sigv4_config": previous_sigv4_config}

                if conflict_strategy == "rename":
                    # Create with renamed tool
                    new_name = f"{tool.name}_imported_{int(datetime.now().timestamp())}"
                    db_tool = self._create_tool_object(
                        tool,
                        new_name,
                        auth_type,
                        auth_value,
                        tool_team_id,
                        tool_owner_email,
                        tool_visibility,
                        created_by,
                        created_from_ip,
                        created_via,
                        created_user_agent,
                        import_batch_id,
                        federation_source,
                    )
                    return {"status": "add", "tool": db_tool}

                if conflict_strategy == "fail":
                    return {"status": "fail", "error": f"Tool name conflict: {tool.name}"}

            # Create new tool
            db_tool = self._create_tool_object(
                tool,
                tool.name,
                auth_type,
                auth_value,
                tool_team_id,
                tool_owner_email,
                tool_visibility,
                created_by,
                created_from_ip,
                created_via,
                created_user_agent,
                import_batch_id,
                federation_source,
            )
            return {"status": "add", "tool": db_tool}

        except Exception as e:
            logger.warning("Failed to process tool %s in bulk operation: %s", tool.name, str(e))
            return {"status": "fail", "error": f"Failed to process tool {tool.name}: {unexpected_error_detail(e)}"}

    def _create_tool_object(
        self,
        tool: ToolCreate,
        name: str,
        auth_type: Optional[str],
        auth_value: Optional[str],
        tool_team_id: Optional[int],
        tool_owner_email: Optional[str],
        tool_visibility: str,
        created_by: str,
        created_from_ip: Optional[str],
        created_via: Optional[str],
        created_user_agent: Optional[str],
        import_batch_id: Optional[str],
        federation_source: Optional[str],
    ) -> DbTool:
        """Create a DbTool object from ToolCreate schema.

        Args:
            tool: ToolCreate schema object containing tool data.
            name: Name of the tool.
            auth_type: Authentication type for the tool.
            auth_value: Authentication value/credentials for the tool.
            tool_team_id: Team ID for team-scoped tools.
            tool_owner_email: Email of the tool owner.
            tool_visibility: Tool visibility level ("public", "team", or "private").
            created_by: Email of the user creating the tool.
            created_from_ip: IP address of the request origin.
            created_via: Source of the creation (e.g., "api", "ui").
            created_user_agent: User agent string from the request.
            import_batch_id: Batch identifier for bulk imports.
            federation_source: Source identifier for federated tools.

        Returns:
            DbTool: Database model instance ready to be added to the session.
        """
        tool_extension_metadata = optional_extension_metadata(getattr(tool, "extension_metadata", None))
        validate_extension_metadata(tool_extension_metadata)
        return DbTool(
            original_name=name,
            custom_name=name,
            custom_name_slug=slugify(name),
            display_name=tool.displayName or name,
            title=tool.title,
            url=str(tool.url) if tool.url is not None else None,
            endpoint=_declared_endpoint(tool),
            description=tool.description,
            original_description=tool.description,
            integration_type=tool.integration_type,
            request_type=tool.request_type,
            headers=_protect_tool_headers_for_storage(tool.headers),
            input_schema=tool.input_schema,
            output_schema=tool.output_schema,
            annotations=tool.annotations,
            extension_metadata=tool_extension_metadata,
            jsonpath_filter=tool.jsonpath_filter,
            auth_type=auth_type,
            auth_value=auth_value,
            sigv4_config=protect_sigv4_config_sync(tool.sigv4_config) if auth_type == "sigv4" else None,
            gateway_id=tool.gateway_id,
            tags=tool.tags or [],
            created_by=created_by,
            created_from_ip=created_from_ip,
            created_via=created_via,
            created_user_agent=created_user_agent,
            import_batch_id=import_batch_id,
            federation_source=federation_source,
            version=1,
            team_id=tool_team_id,
            owner_email=tool_owner_email,
            visibility=tool_visibility,
            base_url=tool.base_url if tool.integration_type == "REST" else None,
            path_template=tool.path_template if tool.integration_type == "REST" else None,
            query_mapping=tool.query_mapping if tool.integration_type == "REST" else None,
            header_mapping=tool.header_mapping if tool.integration_type == "REST" else None,
            timeout_ms=tool.timeout_ms if tool.integration_type == "REST" else None,
            expose_passthrough=((tool.expose_passthrough if tool.integration_type == "REST" and tool.expose_passthrough is not None else True) if tool.integration_type == "REST" else None),
            allowlist=tool.allowlist if tool.integration_type == "REST" else None,
            plugin_chain_pre=tool.plugin_chain_pre if tool.integration_type == "REST" else None,
            plugin_chain_post=tool.plugin_chain_post if tool.integration_type == "REST" else None,
        )

    async def list_tools(
        self,
        db: Session,
        include_inactive: bool = False,
        cursor: Optional[str] = None,
        tags: Optional[List[str]] = None,
        gateway_id: Optional[str] = None,
        limit: Optional[int] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        user_email: Optional[str] = None,
        team_id: Optional[str] = None,
        visibility: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        _request_headers: Optional[Dict[str, str]] = None,
        requesting_user_email: Optional[str] = None,
        requesting_user_is_admin: bool = False,
        requesting_user_team_roles: Optional[Dict[str, str]] = None,
    ) -> Union[tuple[List[ToolRead], Optional[str]], Dict[str, Any]]:
        """
        Retrieve a list of registered tools from the database with pagination support.

        Args:
            db (Session): The SQLAlchemy database session.
            include_inactive (bool): If True, include inactive tools in the result.
                Defaults to False.
            cursor (Optional[str], optional): An opaque cursor token for pagination.
                Opaque base64-encoded string containing last item's ID.
            tags (Optional[List[str]]): Filter tools by tags. If provided, only tools with at least one matching tag will be returned.
            gateway_id (Optional[str]): Filter tools by gateway ID. Accepts the literal value 'null' to match NULL gateway_id.
            limit (Optional[int]): Maximum number of tools to return. Use 0 for all tools (no limit).
                If not specified, uses pagination_default_page_size.
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor.
            per_page: Items per page for page-based pagination. Defaults to pagination_default_page_size.
            user_email (Optional[str]): User email for team-based access control. If None, no access control is applied.
            team_id (Optional[str]): Filter by specific team ID. Applies to every caller shape,
                including the admin and anonymous bypasses; globally-public rows from other
                teams remain visible.
            visibility (Optional[str]): Filter by visibility (private, team, public).
            token_teams (Optional[List[str]]): Override DB team lookup with token's teams. Used for MCP/API token access
                where the token scope should be respected instead of the user's full team memberships.
            _request_headers (Optional[Dict[str, str]], optional): Headers from the request to pass through.
                Currently unused but kept for API consistency. Defaults to None.
            requesting_user_email (Optional[str]): Email of the requesting user for header masking.
            requesting_user_is_admin (bool): Whether the requester is an admin.
            requesting_user_team_roles (Optional[Dict[str, str]]): {team_id: role} for the requester.

        Returns:
            tuple[List[ToolRead], Optional[str]]: Tuple containing:
                - List of tools for current page
                - Next cursor token if more results exist, None otherwise

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool_read = MagicMock()
            >>> service.convert_tool_to_read = MagicMock(return_value=tool_read)
            >>> db.execute.return_value.scalars.return_value.all.return_value = [MagicMock()]
            >>> import asyncio
            >>> tools, next_cursor = asyncio.run(service.list_tools(db))
            >>> isinstance(tools, list)
            True
        """
        with create_span(
            "tool.list",
            {
                "include_inactive": include_inactive,
                "tags.count": len(tags) if tags else 0,
                "gateway_id": gateway_id,
                "limit": limit,
                "page": page,
                "per_page": per_page,
                "user.email": user_email,
                "team.scope": format_trace_team_scope(token_teams) if token_teams is not None else None,
                "team.filter": team_id,
                "visibility": visibility,
            },
        ):
            # Check cache for first page only (cursor=None)
            # Skip caching when:
            # - user_email is provided (team-filtered results are user-specific)
            # - token_teams is set (scoped access, e.g., public-only or team-scoped tokens)
            # - page-based pagination is used
            # This prevents cache poisoning where admin results could leak to public-only requests
            cache = _get_registry_cache()
            filters_hash = None
            # Only use the cache when using the real converter. In unit tests we often patch
            # convert_tool_to_read() to exercise error handling, and a warm cache would bypass it.
            try:
                converter_is_default = self.convert_tool_to_read.__func__ is ToolService.convert_tool_to_read  # type: ignore[attr-defined]
            except Exception:
                converter_is_default = False

            if cursor is None and user_email is None and token_teams is None and page is None and converter_is_default:
                # Include visibility and team_id in the cache hash so admin requests that
                # include an explicit filter don't get served stale results from a
                # previously cached unfiltered admin request. Omitting team_id would let a
                # warm cross-team entry satisfy a team-scoped request, bypassing the
                # team_id narrowing applied in _apply_access_control below.
                filters_hash = cache.hash_filters(
                    include_inactive=include_inactive,
                    tags=sorted(tags) if tags else None,
                    gateway_id=gateway_id,
                    limit=limit,
                    visibility=visibility,
                    team_id=team_id,
                )
                cached = await cache.get("tools", filters_hash)
                if cached is not None:
                    # Reconstruct ToolRead objects from cached dicts
                    cached_tools = [ToolRead.model_validate(t) for t in cached["tools"]]
                    return (cached_tools, cached.get("next_cursor"))

            # Build base query with ordering and eager load gateway + email_team to avoid N+1
            query = select(DbTool).options(joinedload(DbTool.gateway), joinedload(DbTool.email_team)).order_by(desc(DbTool.created_at), desc(DbTool.id))

            # Apply active/inactive filter
            if not include_inactive:
                query = query.where(DbTool.enabled)
            query = await self._apply_access_control(query, db, user_email, token_teams, team_id)

            if visibility:
                query = query.where(DbTool.visibility == visibility)

            # Add gateway_id filtering if provided
            if gateway_id:
                if gateway_id.lower() == "null":
                    query = query.where(DbTool.gateway_id.is_(None))
                else:
                    query = query.where(DbTool.gateway_id == gateway_id)

            # Add tag filtering if tags are provided (supports both List[str] and List[Dict] formats)
            if tags:
                query = query.where(json_contains_tag_expr(db, DbTool.tags, tags, match_any=True))

            # Use unified pagination helper - handles both page and cursor pagination
            pag_result = await unified_paginate(
                db,
                query=query,
                page=page,
                per_page=per_page,
                cursor=cursor,
                limit=limit,
                base_url="/admin/tools",  # Used for page-based links
                query_params={"include_inactive": include_inactive} if include_inactive else {},
            )

            next_cursor = None
            # Extract servers based on pagination type
            if page is not None:
                # Page-based: pag_result is a dict
                tools_db = pag_result["data"]
            else:
                # Cursor-based: pag_result is a tuple
                tools_db, next_cursor = pag_result

            db.commit()  # Release transaction to avoid idle-in-transaction

            # Convert to ToolRead (common for both pagination types)
            # Team names are loaded via joinedload(DbTool.email_team)
            result = []
            for s in tools_db:
                try:
                    result.append(
                        self.convert_tool_to_read(
                            s,
                            include_metrics=False,
                            include_auth=False,
                            requesting_user_email=requesting_user_email,
                            requesting_user_is_admin=requesting_user_is_admin,
                            requesting_user_team_roles=requesting_user_team_roles,
                        )
                    )
                except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                    logger.exception("Failed to convert tool %s (%s): %s", getattr(s, "id", "unknown"), getattr(s, "name", "unknown"), e)
                    # Continue with remaining tools instead of failing completely

            # Return appropriate format based on pagination type
            if page is not None:
                # Page-based format
                return {
                    "data": result,
                    "pagination": pag_result["pagination"],
                    "links": pag_result["links"],
                }

            # Cursor-based format

            # Cache first page results - only for non-user-specific/non-scoped queries
            # Must match the same conditions as cache lookup to prevent cache poisoning
            if filters_hash is not None and cursor is None and user_email is None and token_teams is None and page is None and converter_is_default:
                try:
                    cache_data = {"tools": [s.model_dump(mode="json") for s in result], "next_cursor": next_cursor}
                    await cache.set("tools", cache_data, filters_hash)
                except AttributeError:
                    pass  # Skip caching if result objects don't support model_dump (e.g., in doctests)

            return (result, next_cursor)

    async def list_server_tools(
        self,
        db: Session,
        server_id: str,
        include_inactive: bool = False,
        include_metrics: bool = False,
        cursor: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        _request_headers: Optional[Dict[str, str]] = None,
        requesting_user_email: Optional[str] = None,
        requesting_user_is_admin: bool = False,
        requesting_user_team_roles: Optional[Dict[str, str]] = None,
    ) -> List[ToolRead]:
        """
        Retrieve a list of registered tools from the database.

        Args:
            db (Session): The SQLAlchemy database session.
            server_id (str): Server ID
            include_inactive (bool): If True, include inactive tools in the result.
                Defaults to False.
            include_metrics (bool): If True, all tool metrics included in result otherwise null.
                Defaults to False.
            cursor (Optional[str], optional): An opaque cursor token for pagination. Currently,
                this parameter is ignored. Defaults to None.
            user_email (Optional[str]): User email for visibility filtering. If None, no filtering applied.
            token_teams (Optional[List[str]]): Override DB team lookup with token's teams. Used for MCP/API
                token access where the token scope should be respected.
            _request_headers (Optional[Dict[str, str]], optional): Headers from the request to pass through.
                Currently unused but kept for API consistency. Defaults to None.
            requesting_user_email (Optional[str]): Email of the requesting user for header masking.
            requesting_user_is_admin (bool): Whether the requester is an admin.
            requesting_user_team_roles (Optional[Dict[str, str]]): {team_id: role} for the requester.

        Returns:
            List[ToolRead]: A list of registered tools represented as ToolRead objects.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool_read = MagicMock()
            >>> service.convert_tool_to_read = MagicMock(return_value=tool_read)
            >>> db.execute.return_value.scalars.return_value.all.return_value = [MagicMock()]
            >>> import asyncio
            >>> result = asyncio.run(service.list_server_tools(db, 'server1'))
            >>> isinstance(result, list)
            True
        """

        with create_span(
            "tool.list",
            {
                "server_id": server_id,
                "include_inactive": include_inactive,
                "include_metrics": include_metrics,
                "user.email": user_email,
                "team.scope": format_trace_team_scope(token_teams) if token_teams is not None else None,
            },
        ):
            if include_metrics:
                query = (
                    select(DbTool)
                    .options(joinedload(DbTool.gateway), joinedload(DbTool.email_team))
                    .options(selectinload(DbTool.metrics))
                    .options(selectinload(DbTool.metrics_hourly))
                    .join(server_tool_association, DbTool.id == server_tool_association.c.tool_id)
                    .where(server_tool_association.c.server_id == server_id)
                )
            else:
                query = (
                    select(DbTool)
                    .options(joinedload(DbTool.gateway), joinedload(DbTool.email_team))
                    .join(server_tool_association, DbTool.id == server_tool_association.c.tool_id)
                    .where(server_tool_association.c.server_id == server_id)
                )

            cursor = None  # Placeholder for pagination; ignore for now
            logger.debug("Listing server tools for server_id=%s with include_inactive=%s, cursor=%s", server_id, include_inactive, cursor)

            if not include_inactive:
                query = query.where(DbTool.enabled)

            # Admin bypass: skip visibility filtering entirely for unrestricted admin calls
            if is_admin_bypass_granted(db, user_email, token_teams):
                pass  # No visibility filter — admin sees all tools
            elif user_email is not None or token_teams is not None:  # empty-string user_email -> public-only filtering (secure default)
                # Use token_teams if provided (for MCP/API token access), otherwise look up from DB
                if token_teams is not None:
                    team_ids = token_teams
                elif user_email:
                    team_service = TeamManagementService(db)
                    user_teams = await team_service.get_user_teams(user_email)
                    team_ids = [team.id for team in user_teams]
                else:
                    team_ids = []

                # Check if this is a public-only token (empty teams array)
                # Public-only tokens can ONLY see public resources - no owner access
                is_public_only_token = token_teams is not None and len(token_teams) == 0

                access_conditions = [
                    DbTool.visibility == "public",
                ]
                # Only include owner access for non-public-only tokens with user_email
                if not is_public_only_token and user_email:
                    access_conditions.append(DbTool.owner_email == user_email)
                if team_ids:
                    access_conditions.append(and_(DbTool.team_id.in_(team_ids), DbTool.visibility.in_(["team", "public"])))
                query = query.where(or_(*access_conditions))

            # Execute the query - team names are loaded via joinedload(DbTool.email_team)
            tools = db.execute(query).scalars().all()

            db.commit()  # Release transaction to avoid idle-in-transaction

            result = []
            for tool in tools:
                try:
                    result.append(
                        self.convert_tool_to_read(
                            tool,
                            include_metrics=include_metrics,
                            include_auth=False,
                            requesting_user_email=requesting_user_email,
                            requesting_user_is_admin=requesting_user_is_admin,
                            requesting_user_team_roles=requesting_user_team_roles,
                        )
                    )
                except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                    logger.exception("Failed to convert tool %s (%s): %s", getattr(tool, "id", "unknown"), getattr(tool, "name", "unknown"), e)
                    # Continue with remaining tools instead of failing completely

            return result

    async def list_server_mcp_tool_definitions(
        self,
        db: Session,
        server_id: str,
        *,
        include_inactive: bool = False,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Return complete server-scoped MCP tool definitions for compatibility callers.

        Registered MCP adapters use ``list_catalog_page()``.
        This helper preserves the complete-list contract for existing imports.

        Args:
            db: Active database session.
            server_id: Virtual server identifier used to scope the tool listing.
            include_inactive: Whether disabled tools should be included.
            user_email: Requester email for owner-scoped visibility checks.
            token_teams: Normalized team scope from the caller token.

        Returns:
            A list of MCP-compatible tool definition dictionaries.
        """
        with create_span(
            "tool.list",
            {
                "server_id": server_id,
                "include_inactive": include_inactive,
                "user.email": user_email,
                "team.scope": format_trace_team_scope(token_teams) if token_teams is not None else None,
                "mcp.definition_mode": True,
            },
        ):
            name_column = DbTool.__table__.c.name
            query = (
                select(
                    name_column.label("name"),
                    DbTool.title.label("title"),
                    DbTool.description.label("description"),
                    DbTool.input_schema.label("input_schema"),
                    DbTool.output_schema.label("output_schema"),
                    DbTool.annotations.label("annotations"),
                    DbTool.extension_metadata.label("extension_metadata"),
                    DbTool.owner_email.label("owner_email"),
                    DbTool.team_id.label("team_id"),
                    DbTool.visibility.label("visibility"),
                )
                .join(server_tool_association, DbTool.id == server_tool_association.c.tool_id)
                .where(server_tool_association.c.server_id == server_id)
            )

            if not include_inactive:
                query = query.where(DbTool.enabled)

            if user_email is not None or token_teams is not None:
                team_ids = token_teams if token_teams is not None else []
                is_public_only_token = token_teams is not None and len(token_teams) == 0

                access_conditions = [DbTool.visibility == "public"]
                if not is_public_only_token and user_email:
                    access_conditions.append(DbTool.owner_email == user_email)
                if team_ids:
                    access_conditions.append(and_(DbTool.team_id.in_(team_ids), DbTool.visibility.in_(["team", "public"])))
                query = query.where(or_(*access_conditions))

            rows = db.execute(query).mappings().all()
            db.commit()

            result: List[Dict[str, Any]] = []
            for row in rows:
                extension_metadata = optional_extension_metadata(row.get("extension_metadata"))
                payload: Dict[str, Any] = {
                    "name": row["name"],
                    "description": row["description"],
                    "inputSchema": row["input_schema"] or {"type": "object", "properties": {}},
                    "annotations": row["annotations"] or {},
                }
                if row["title"] is not None:
                    payload["title"] = row["title"]
                if extension_metadata is not None:
                    payload["extensionMetadata"] = extension_metadata
                if mcp_apps_enabled() and not is_model_visible_tool(payload):
                    continue
                if row["output_schema"] is not None:
                    payload["outputSchema"] = row["output_schema"]
                result.append(payload)

            return result

    async def list_tools_for_user(
        self,
        db: Session,
        user_email: str,
        team_id: Optional[str] = None,
        visibility: Optional[str] = None,
        include_inactive: bool = False,
        _skip: int = 0,
        _limit: int = 100,
        *,
        cursor: Optional[str] = None,
        gateway_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: Optional[int] = None,
    ) -> tuple[List[ToolRead], Optional[str]]:
        """
        DEPRECATED: Use list_tools() with user_email parameter instead.

        List tools user has access to with team filtering and cursor pagination.

        This method is maintained for backward compatibility but is no longer used.
        New code should call list_tools() with user_email, team_id, and visibility parameters.

        Args:
            db: Database session
            user_email: Email of the user requesting tools
            team_id: Optional team ID to filter by specific team
            visibility: Optional visibility filter (private, team, public)
            include_inactive: Whether to include inactive tools
            _skip: Number of tools to skip for pagination (deprecated)
            _limit: Maximum number of tools to return (deprecated)
            cursor: Opaque cursor token for pagination
            gateway_id: Filter tools by gateway ID. Accepts literal 'null' for NULL gateway_id.
            tags: Filter tools by tags (match any)
            limit: Maximum number of tools to return. Use 0 for all tools (no limit).
                If not specified, uses pagination_default_page_size.

        Returns:
            tuple[List[ToolRead], Optional[str]]: Tools the user has access to and optional next_cursor
        """
        # Determine page size based on limit parameter
        # limit=None: use default, limit=0: no limit (all), limit>0: use specified (capped)
        if limit is None:
            page_size = settings.pagination_default_page_size
        elif limit == 0:
            page_size = None  # No limit - fetch all
        else:
            page_size = min(limit, settings.pagination_max_page_size)

        # Decode cursor to get last_id if provided
        last_id = None
        if cursor:
            try:
                cursor_data = decode_cursor(cursor)
                last_id = cursor_data.get("id")
                logger.debug("Decoded cursor: last_id=%s", last_id)
            except ValueError as e:
                logger.warning("Invalid cursor, ignoring: %s", e)

        # Build query following existing patterns from list_tools()
        team_service = TeamManagementService(db)
        user_teams = await team_service.get_user_teams(user_email)
        team_ids = [team.id for team in user_teams]

        # Eager load gateway and email_team to avoid N+1 when accessing gateway_slug and team name
        query = select(DbTool).options(joinedload(DbTool.gateway), joinedload(DbTool.email_team))

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbTool.enabled.is_(True))

        if team_id:
            if team_id not in team_ids:
                return ([], None)  # No access to team

            access_conditions = [
                and_(DbTool.team_id == team_id, DbTool.visibility.in_(["team", "public"])),
                and_(DbTool.team_id == team_id, DbTool.owner_email == user_email),
            ]
            query = query.where(or_(*access_conditions))
        else:
            access_conditions = [
                DbTool.owner_email == user_email,
                DbTool.visibility == "public",
            ]
            if team_ids:
                access_conditions.append(and_(DbTool.team_id.in_(team_ids), DbTool.visibility.in_(["team", "public"])))

            query = query.where(or_(*access_conditions))

        # Apply visibility filter if specified
        if visibility:
            query = query.where(DbTool.visibility == visibility)

        if gateway_id:
            if gateway_id.lower() == "null":
                query = query.where(DbTool.gateway_id.is_(None))
            else:
                query = query.where(DbTool.gateway_id == gateway_id)

        if tags:
            query = query.where(json_contains_tag_expr(db, DbTool.tags, tags, match_any=True))

        # Apply cursor filter (WHERE id > last_id)
        if last_id:
            query = query.where(DbTool.id > last_id)

        # Execute query - team names are loaded via joinedload(DbTool.email_team)
        if page_size is not None:
            tools = db.execute(query.limit(page_size + 1)).scalars().all()
        else:
            tools = db.execute(query).scalars().all()

        db.commit()  # Release transaction to avoid idle-in-transaction

        # Check if there are more results (only when paginating)
        has_more = page_size is not None and len(tools) > page_size
        if has_more:
            tools = tools[:page_size]

        # Convert to ToolRead objects
        result = []
        for tool in tools:
            try:
                result.append(self.convert_tool_to_read(tool, include_metrics=False, include_auth=False, requesting_user_email=user_email, requesting_user_is_admin=False))
            except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                logger.exception("Failed to convert tool %s (%s): %s", getattr(tool, "id", "unknown"), getattr(tool, "name", "unknown"), e)
                # Continue with remaining tools instead of failing completely

        next_cursor = None
        # Generate cursor if there are more results (cursor-based pagination)
        if has_more and tools:
            last_tool = tools[-1]
            next_cursor = encode_cursor({"created_at": last_tool.created_at.isoformat(), "id": last_tool.id})

        return (result, next_cursor)

    async def get_tool(
        self,
        db: Session,
        tool_id: str,
        requesting_user_email: Optional[str] = None,
        requesting_user_is_admin: bool = False,
        requesting_user_team_roles: Optional[Dict[str, str]] = None,
        token_teams: Optional[List[str]] = None,
    ) -> ToolRead:
        """
        Retrieve a tool by its ID with access control.

        Args:
            db (Session): The SQLAlchemy database session.
            tool_id (str): The unique identifier of the tool.
            requesting_user_email (Optional[str]): Email of the requesting user for access control.
            requesting_user_is_admin (bool): Whether the requester is an admin.
            requesting_user_team_roles (Optional[Dict[str, str]]): {team_id: role} for the requester.
                Used only for response masking (``convert_tool_to_read``), not for visibility.
            token_teams (Optional[List[str]]): JWT-scoped team list used for visibility checks.
                ``None`` means unrestricted admin (paired with ``requesting_user_email=None``).
                ``[]`` means public-only scope. ``[...]`` means team-scoped.
                This is kept separate from ``requesting_user_team_roles`` to avoid the Layer 1
                visibility check silently widening a scoped token to full DB team membership.

        Returns:
            ToolRead: The tool object.

        Raises:
            ToolNotFoundError: If the tool is not found or access is denied.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool = MagicMock()
            >>> db.get.return_value = tool
            >>> service.convert_tool_to_read = MagicMock(return_value='tool_read')
            >>> import asyncio
            >>> asyncio.run(service.get_tool(db, 'tool_id'))
            'tool_read'
        """
        tool = db.get(DbTool, tool_id)
        if not tool:
            raise ToolNotFoundError(f"Tool not found: {tool_id}")

        # SECURITY (Layer 1): forward JWT-scoped token_teams; DO NOT widen to DB team roles.
        is_admin_bypass = requesting_user_is_admin and requesting_user_email is None
        access_user_email = None if is_admin_bypass else requesting_user_email
        access_token_teams = None if is_admin_bypass else token_teams

        tool_payload = {
            "visibility": tool.visibility,
            "team_id": tool.team_id,
            "owner_email": tool.owner_email,
        }

        if not await self._check_tool_access(db, tool_payload, access_user_email, access_token_teams):
            structured_logger.log(
                level="INFO",
                message="Tool access denied",
                event_type="tool_access_denied",
                component="tool_service",
                resource_type="tool",
                resource_id=str(tool.id),
                team_id=getattr(tool, "team_id", None),
                user_email=requesting_user_email,
                custom_fields={
                    "visibility": tool.visibility,
                    "admin_bypass": is_admin_bypass,
                },
            )
            raise ToolNotFoundError(f"Tool not found: {tool_id}")

        tool_read = self.convert_tool_to_read(
            tool,
            requesting_user_email=requesting_user_email,
            requesting_user_is_admin=requesting_user_is_admin,
            requesting_user_team_roles=requesting_user_team_roles,
        )

        structured_logger.log(
            level="INFO",
            message="Tool retrieved successfully",
            event_type="tool_viewed",
            component="tool_service",
            team_id=getattr(tool, "team_id", None),
            resource_type="tool",
            resource_id=str(tool.id),
            custom_fields={
                "tool_name": tool.name,
                "include_metrics": bool(getattr(tool_read, "metrics", {})),
            },
        )

        return tool_read

    async def delete_tool(self, db: Session, tool_id: str, user_email: Optional[str] = None, purge_metrics: bool = False, user_id: Optional[str] = None) -> None:
        """
        Delete a tool by its ID.

        Args:
            db (Session): The SQLAlchemy database session.
            tool_id (str): The unique identifier of the tool.
            user_email (Optional[str]): Email of user performing delete (for ownership check).
            purge_metrics (bool): If True, delete raw + rollup metrics for this tool.
            user_id (Optional[str]): Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.

        Raises:
            ToolNotFoundError: If the tool is not found.
            PermissionError: If user doesn't own the tool.
            ToolError: For other deletion errors.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock, AsyncMock
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool = MagicMock()
            >>> db.get.return_value = tool
            >>> db.delete = MagicMock()
            >>> db.commit = MagicMock()
            >>> service._notify_tool_deleted = AsyncMock()
            >>> import asyncio
            >>> asyncio.run(service.delete_tool(db, 'tool_id'))
        """
        try:
            tool = db.get(DbTool, tool_id)
            if not tool:
                raise ToolNotFoundError(f"Tool not found: {tool_id}")

            # Check ownership if user_email provided
            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, tool):
                    raise PermissionError("Only the owner can delete this tool")

            tool_info = {"id": tool.id, "name": tool.name}
            tool_name = tool.name
            tool_team_id = tool.team_id
            tool_gateway_id = tool.gateway_id

            if purge_metrics:
                with pause_rollup_during_purge(reason=f"purge_tool:{tool_id}"):
                    delete_metrics_in_batches(db, ToolMetric, ToolMetric.tool_id, tool_id)
                    delete_metrics_in_batches(db, ToolMetricsHourly, ToolMetricsHourly.tool_id, tool_id)

            # Clean up server_tool_association rows referencing this tool.
            # The association table FK has no ondelete cascade, so rows must
            # be removed explicitly before the tool row can be deleted.
            association_result = db.execute(delete(server_tool_association).where(server_tool_association.c.tool_id == tool_id).returning(server_tool_association.c.server_id))
            affected_server_ids = () if tool_gateway_id else tuple(str(server_id) for server_id in association_result.scalars().all())

            # Use DELETE with rowcount check for database-agnostic atomic delete
            stmt = delete(DbTool).where(DbTool.id == tool_id)
            result = db.execute(stmt)
            if result.rowcount == 0:
                # Tool was already deleted by another concurrent request
                raise ToolNotFoundError(f"Tool not found: {tool_id}")

            db.commit()
            notify_dataplane()
            await self._notify_tool_deleted(tool_info)
            logger.info("Permanently deleted tool: %s", tool_info["name"])

            # Structured logging: Audit trail for tool deletion
            audit_trail.log_action(
                user_id=user_id or user_email or SYSTEM_ACTOR,
                action="delete_tool",
                resource_type="tool",
                resource_id=tool_info["id"],
                resource_name=tool_name,
                user_email=user_email,
                team_id=tool_team_id,
                old_values={
                    "name": tool_name,
                },
            )

            # Structured logging: Log successful tool deletion
            structured_logger.log(
                level="INFO",
                message="Tool deleted successfully",
                event_type="tool_deleted",
                component="tool_service",
                user_email=user_email,
                team_id=tool_team_id,
                resource_type="tool",
                resource_id=tool_info["id"],
                custom_fields={
                    "tool_name": tool_name,
                    "purge_metrics": purge_metrics,
                },
            )

            # Invalidate cache after successful deletion
            cache = _get_registry_cache()
            await cache.invalidate_tools()
            tool_lookup_cache = _get_tool_lookup_cache()
            await tool_lookup_cache.invalidate(tool_name, gateway_id=str(tool_gateway_id) if tool_gateway_id else None, affected_server_ids=affected_server_ids)
            # Also invalidate tags cache since tool tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await admin_stats_cache.invalidate_tags()
            # Invalidate top performers cache
            # First-Party
            from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

            metrics_cache.invalidate_prefix("top_tools:")
            metrics_cache.invalidate("tools")
        except PermissionError as pe:
            db.rollback()

            # Structured logging: Log permission error
            structured_logger.log(
                level="WARNING",
                message="Tool deletion failed due to permission error",
                event_type="tool_delete_permission_denied",
                component="tool_service",
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=pe,
            )
            raise
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic tool deletion failure
            structured_logger.log(
                level="ERROR",
                message="Tool deletion failed",
                event_type="tool_deletion_failed",
                component="tool_service",
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=e,
            )
            raise ToolError(f"Failed to delete tool: {unexpected_error_detail(e)}")

    async def set_tool_state(
        self, db: Session, tool_id: str, activate: bool, reachable: bool, user_email: Optional[str] = None, skip_cache_invalidation: bool = False, user_id: Optional[str] = None
    ) -> ToolRead:
        """
        Set the activation status of a tool.

        Args:
            db (Session): The SQLAlchemy database session.
            tool_id (str): The unique identifier of the tool.
            activate (bool): True to activate, False to deactivate.
            reachable (bool): True if the tool is reachable.
            user_email: Optional[str] The email of the user to check if the user has permission to modify.
            skip_cache_invalidation: If True, skip cache invalidation (used for batch operations).
            user_id: Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.

        Returns:
            ToolRead: The updated tool object.

        Raises:
            ToolNotFoundError: If the tool is not found.
            ToolLockConflictError: If the tool row is locked by another transaction.
            ToolValidationError: If the tool is disabled by the validation policy and activate is True.
            ToolError: For other errors.
            PermissionError: If user doesn't own the agent.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock, AsyncMock
            >>> from mcpgateway.schemas import ToolRead
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool = MagicMock()
            >>> tool.validation_refusal = None
            >>> db.get.return_value = tool
            >>> db.commit = MagicMock()
            >>> db.refresh = MagicMock()
            >>> service._notify_tool_activated = AsyncMock()
            >>> service._notify_tool_deactivated = AsyncMock()
            >>> service.convert_tool_to_read = MagicMock(return_value='tool_read')
            >>> ToolRead.model_validate = MagicMock(return_value='tool_read')
            >>> import asyncio
            >>> asyncio.run(service.set_tool_state(db, 'tool_id', True, True))
            'tool_read'
        """
        try:
            # Use nowait=True to fail fast if row is locked, preventing lock contention under high load
            try:
                tool = get_for_update(db, DbTool, tool_id, nowait=True)
            except OperationalError as lock_err:
                # Row is locked by another transaction - fail fast with 409
                db.rollback()
                raise ToolLockConflictError(f"Tool {tool_id} is currently being modified by another request") from lock_err
            if not tool:
                raise ToolNotFoundError(f"Tool not found: {tool_id}")

            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, tool):
                    raise PermissionError("Only the owner can activate the Tool" if activate else "Only the owner can deactivate the Tool")

            if activate and isinstance(tool.validation_refusal, str):
                raise ToolValidationError(f"Tool {tool.original_name!r} cannot be enabled: {tool.validation_refusal}. Change the validation policy, then refresh the gateway.")

            is_activated = is_reachable = False
            if tool.enabled != activate:
                tool.enabled = activate
                is_activated = True

            if tool.reachable != reachable:
                tool.reachable = reachable
                is_reachable = True

            if is_activated or is_reachable:
                tool.updated_at = datetime.now(timezone.utc)
                affected_server_ids = self._server_ids_for_tool_cache_invalidation(db, tool.id, tool.gateway_id)

                db.commit()
                db.refresh(tool)
                notify_dataplane()

                # Invalidate cache after status change (skip for batch operations)
                if not skip_cache_invalidation:
                    cache = _get_registry_cache()
                    await cache.invalidate_tools()
                    tool_lookup_cache = _get_tool_lookup_cache()
                    await tool_lookup_cache.invalidate(
                        tool.name,
                        gateway_id=str(tool.gateway_id) if tool.gateway_id else None,
                        affected_server_ids=affected_server_ids,
                    )

                if not tool.enabled:
                    # Inactive
                    await self._notify_tool_deactivated(tool)
                elif tool.enabled and not tool.reachable:
                    # Offline
                    await self._notify_tool_offline(tool)
                else:
                    # Active
                    await self._notify_tool_activated(tool)

                logger.info("Tool: %s is %s%s", tool.name, "enabled" if activate else "disabled", " and accessible" if reachable else " but inaccessible")

                # Structured logging: Audit trail for tool state change
                audit_trail.log_action(
                    user_id=user_id or user_email or SYSTEM_ACTOR,
                    action="set_tool_state",
                    resource_type="tool",
                    resource_id=tool.id,
                    resource_name=tool.name,
                    user_email=user_email,
                    team_id=tool.team_id,
                    new_values={
                        "enabled": tool.enabled,
                        "reachable": tool.reachable,
                    },
                    context={
                        "action": "activate" if activate else "deactivate",
                    },
                )

                # Structured logging: Log successful tool state change
                structured_logger.log(
                    level="INFO",
                    message=f"Tool {'activated' if activate else 'deactivated'} successfully",
                    event_type="tool_state_changed",
                    component="tool_service",
                    user_email=user_email,
                    team_id=tool.team_id,
                    resource_type="tool",
                    resource_id=tool.id,
                    custom_fields={
                        "tool_name": tool.name,
                        "enabled": tool.enabled,
                        "reachable": tool.reachable,
                    },
                )

            return self.convert_tool_to_read(tool, requesting_user_email=getattr(tool, "owner_email", None))
        except PermissionError as e:
            # Structured logging: Log permission error
            structured_logger.log(
                level="WARNING",
                message="Tool state change failed due to permission error",
                event_type="tool_state_change_permission_denied",
                component="tool_service",
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=e,
            )
            raise e
        except ToolLockConflictError:
            # Re-raise lock conflicts without wrapping - allows 409 response
            raise
        except ToolNotFoundError:
            # Re-raise not found without wrapping - allows 404 response
            raise
        except ToolValidationError:
            db.rollback()
            raise
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic tool state change failure
            structured_logger.log(
                level="ERROR",
                message="Tool state change failed",
                event_type="tool_state_change_failed",
                component="tool_service",
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=e,
            )
            raise ToolError(f"Failed to set tool state: {unexpected_error_detail(e)}")

    @staticmethod
    def _make_mcp_tool_error(
        sanitized_message: str,
        structured_content: Optional[Dict[str, Any]] = None,
        error_code: Optional[int] = None,
    ) -> "types.CallToolResult":
        """Build a CallToolResult with isError=True.

        Args:
            sanitized_message: Pre-sanitized error text to include in the result.
            structured_content: Optional dict attached to the result (e.g. ``{"status_code": 429}``
                for retry-plugin status matching).
            error_code: JSON-RPC error code of the failure the upstream call raised, if it was a
                JSON-RPC error. Reported under ``TOOL_ERROR_CODE`` in the result's ``_meta``; the
                text next to it says whether the upstream sent it or the SDK client made it up.

        Returns:
            A ``CallToolResult`` that conforms to the MCP protocol error shape.

        """
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"MCP server error: {sanitized_message}")],
            isError=True,
            structuredContent=structured_content,
            _meta={TOOL_ERROR_CODE: {"code": error_code}} if error_code is not None else None,
        )

    async def invoke_tool_direct(
        self,
        gateway_id: str,
        name: str,
        arguments: Dict[str, Any],
        request_headers: Optional[Dict[str, str]] = None,
        meta_data: Optional[Dict[str, Any]] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        user_context: Optional[UserContext] = None,
        progress_callback: ProgressFnT | None = None,
    ) -> types.CallToolResult:
        """
        Invoke a tool directly on a remote MCP gateway in direct_proxy mode.

        This bypasses all gateway processing (caching, plugins, validation) and forwards
        the tool call directly to the remote MCP server, returning the raw result.

        Args:
            gateway_id: Gateway ID to invoke the tool on.
            name: Name of tool to invoke.
            arguments: Tool arguments.
            request_headers: Headers from the request to pass through.
            meta_data: Optional metadata dictionary for additional context (e.g., request ID).
            user_email: Email of the requesting user for access control.
            token_teams: Team IDs from the user's token for access control.
            user_context: Optional UserContext for identity propagation.
            progress_callback: Optional callback that receives upstream progress notifications.

        Returns:
            CallToolResult from the remote MCP server (as-is, no normalization).
            Returns a CallToolResult with isError=True if the tool invocation fails at runtime.

        Raises:
            ToolNotFoundError: If gateway not found or access denied.
            ToolInvocationError: If gateway is not in direct_proxy mode.
        """
        logger.info("Direct proxy tool invocation: %s via gateway %s", name, SecurityValidator.sanitize_log_message(gateway_id))
        # Look up gateway
        # Use a fresh session for this lookup
        with fresh_db_session() as db:
            gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id)).scalar_one_or_none()
            if not gateway:
                raise ToolNotFoundError(f"Gateway {gateway_id} not found")

            if getattr(gateway, "gateway_mode", "cache") != "direct_proxy" or not settings.mcpgateway_direct_proxy_enabled:
                raise ToolInvocationError(f"Gateway {gateway_id} is not in direct_proxy mode")

            # SECURITY: Defensive access check — callers should also check,
            # but enforce here to prevent RBAC bypass if called from a new context.
            if not await check_gateway_access(db, gateway, user_email, token_teams):
                raise ToolNotFoundError(f"Tool not found: {name}")

            # Prepare headers with gateway auth
            headers = build_gateway_auth_headers(gateway)
            _gw_auth_type = getattr(gateway, "auth_type", None)

            # Forward passthrough headers if configured
            if gateway.passthrough_headers and request_headers:
                # First-Party
                from mcpgateway.utils.verify_credentials import _resolve_auth_header_name  # pylint: disable=import-outside-toplevel

                excluded_headers = {_resolve_auth_header_name(settings).lower()}
                if _gw_auth_type in GATEWAY_MANAGED_AUTH_TYPES or any(key.lower() == "authorization" for key in headers):
                    excluded_headers.add("authorization")
                for header_name in gateway.passthrough_headers:
                    header_lower = header_name.lower()
                    if header_lower in excluded_headers:
                        continue
                    header_value = request_headers.get(header_lower) or request_headers.get(header_name)
                    if header_value:
                        headers[header_name] = header_value

            # Inject identity propagation headers
            if user_context:
                try:
                    headers.update(build_identity_headers(user_context, gateway))
                    meta_data = build_identity_meta(user_context, meta_data, gateway)
                except IdentitySigningError as signing_exc:
                    raise _identity_signing_failure(gateway_id, signing_exc) from signing_exc

            gateway_url = gateway.url

            # SigV4 gateways sign every upstream request; build the signer while the ORM row is loaded.
            direct_proxy_sigv4_auth = None
            if _gw_auth_type == "sigv4":
                try:
                    direct_proxy_sigv4_auth = build_stored_sigv4_auth(getattr(gateway, "sigv4_config", None))
                except SigV4ConfigError as sigv4_exc:
                    raise ToolInvocationError("Stored SigV4 credentials could not be loaded") from sigv4_exc
                if direct_proxy_sigv4_auth is None:
                    raise ToolInvocationError("SigV4 gateway has no stored credentials")

            # Snapshot auth_query_params while the ORM session is still open so
            # sanitize_exception_message can redact secrets if the downstream call fails.
            _gw_auth_query_params: Optional[Dict[str, str]] = None
            if _gw_auth_type == "query_param":
                raw_qp = getattr(gateway, "auth_query_params", None)
                if isinstance(raw_qp, dict):
                    _gw_auth_query_params = {}
                    for _pk, _ev in raw_qp.items():
                        if _ev:
                            try:
                                _gw_auth_query_params[_pk] = decode_auth(_ev).get(_pk, "")
                            except Exception:  # noqa: S110
                                logger.debug("Failed to decrypt query param '%s' for direct proxy error sanitization", _pk)

            # Resolve the original (unprefixed) tool name for the remote server.
            # Tools registered via gateways are stored as "{gateway_slug}{separator}{slugified_name}",
            # but the remote server only knows the original name (e.g. "get_system_time" not "get-system-time").
            # Look up the tool's original_name from the DB; fall back to the prefixed name if not found
            # (e.g. when calling a tool that exists on the remote but hasn't been cached locally).
            remote_name = name
            tool_row = db.execute(select(DbTool).where(DbTool.name == name, DbTool.gateway_id == gateway_id)).scalar_one_or_none()  # pylint: disable=comparison-with-callable
            if tool_row and tool_row.original_name:
                remote_name = tool_row.original_name
            else:
                # Fallback: strip the slug prefix (best-effort for tools not yet in DB)
                gateway_slug = getattr(gateway, "slug", None) or ""
                if gateway_slug:
                    prefix = f"{gateway_slug}{settings.gateway_tool_name_separator}"
                    if name.startswith(prefix):
                        remote_name = name[len(prefix) :]

        # Use MCP SDK to connect and call tool
        try:
            try:
                pinned_target = await resolve_pinned_target(gateway_url, "Tool URL")
            except ValueError as pin_exc:
                raise ToolInvocationError("Outbound URL blocked by URL policy") from pin_exc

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
                # First-Party
                from mcpgateway.services.http_client_service import get_default_verify, get_httpx2_timeout  # pylint: disable=import-outside-toplevel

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

            session_info = UpstreamSessionInfo()
            with create_span(
                "mcp.client.call",
                {
                    "mcp.tool.name": remote_name,
                    "contextforge.gateway_id": str(gateway.id),
                    "contextforge.runtime": "python",
                    "contextforge.transport": "streamablehttp",
                    "network.protocol.name": "mcp",
                    "server.address": urlparse(gateway_url).hostname,
                    "server.port": urlparse(gateway_url).port,
                    "url.path": urlparse(gateway_url).path or "/",
                    "url.full": sanitize_url_for_logging(gateway_url, {}),
                },
            ) as call_span:
                traced_headers = inject_trace_context_headers(headers)
                async with mcp_proxy_client(
                    url=gateway_url,
                    headers=traced_headers,
                    timeout=settings.mcpgateway_direct_proxy_timeout,
                    httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, direct_proxy_sigv4_auth),
                    pinned_target=pinned_target,
                    session_info=session_info,
                ) as client:
                    session_info.annotate(call_span)
                    with create_span(
                        "mcp.client.request",
                        {
                            "mcp.tool.name": remote_name,
                            "contextforge.gateway_id": str(gateway.id),
                            "contextforge.runtime": "python",
                        },
                    ) as request_span:
                        session_info.annotate(request_span)
                        request_meta_data = _upstream_call_meta(meta_data, traced_headers)
                        with upstream_request_context():
                            if request_meta_data:
                                logger.debug("Forwarding _meta to remote gateway: %s", request_meta_data)
                                tool_result = await client.call_tool(name=remote_name, arguments=arguments, meta=request_meta_data, progress_callback=progress_callback)
                            else:
                                tool_result = await client.call_tool(name=remote_name, arguments=arguments, progress_callback=progress_callback)
                        failed = bool(getattr(tool_result, "is_error", False) or getattr(tool_result, "isError", False))
                        if failed:
                            set_span_error(call_span, "Upstream tool returned an error")
                            set_span_error(request_span, "Upstream tool returned an error")
                    with create_span(
                        "mcp.client.response",
                        {
                            "mcp.tool.name": remote_name,
                            "contextforge.gateway_id": str(gateway.id),
                            "contextforge.runtime": "python",
                            "upstream.response.success": not getattr(tool_result, "is_error", False) and not getattr(tool_result, "isError", False),
                        },
                    ) as response_span:
                        session_info.annotate(call_span, response_span)
                        if failed:
                            set_span_error(response_span, "Upstream tool returned an error")

                    logger.info(
                        "[INVOKE TOOL] Using direct_proxy mode for gateway %s (from X-Context-Forge-Gateway-Id header). Meta Attached: %s",
                        SecurityValidator.sanitize_log_message(gateway.id),
                        meta_data is not None,
                    )
                    return tool_result
        except Exception as e:
            logger.exception("Direct proxy tool invocation failed for %s: %s", name, e)
            # The SDK's task group wraps the failure; report the root cause, as the catalog path does.
            root_cause: BaseException = e
            if isinstance(e, BaseExceptionGroup):
                while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:
                    root_cause = root_cause.exceptions[0]
            # Sanitize before returning — exception text may contain auth tokens embedded in
            # gateway URLs (CWE-209).  Matches the SSE/StreamableHTTP error paths.
            sanitized = sanitize_exception_message(str(root_cause), _gw_auth_query_params)
            error_code = root_cause.code if isinstance(root_cause, MCPError) else None
            return self._make_mcp_tool_error(sanitized, error_code=error_code)

    # Conservative TTL when the AS omits expires_in (RFC 8693 makes it optional, L1).
    # pylint: disable=duplicate-code
    # Mirrors GatewayService's token-exchange helpers below for API parity (both fully tested).
    _TOKEN_EXCHANGE_FALLBACK_TTL = 60

    async def _resolve_token_exchange_header(
        self,
        oauth_config: dict,
        gateway_id: str,
        gateway_name: str,
        app_user_email: str,
        request_headers: dict,
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> dict:
        """Return the exchanged token cached for this subject JWT, or resolve a fresh token.

        Calls ``OAuthManager.token_exchange`` directly (not ``get_access_token``)
        so the real ``expires_in`` drives the cache TTL (B1).

        Args:
            oauth_config: Gateway OAuth configuration (grant_type == "token-exchange").
            gateway_id: Gateway identifier used as a cache key component.
            gateway_name: Gateway display name, used in error messages and logs.
            app_user_email: Authenticated end-user email, used as a cache key component.
            request_headers: Incoming request headers, used to resolve the subject token
                and for forensic correlation (X-Correlation-ID / X-Request-ID).
            ca_certificate: Optional custom CA certificate for the token endpoint (PEM format).
            client_cert: Optional client certificate for mTLS to the token endpoint.
            client_key: Optional client private key for mTLS to the token endpoint.

        Returns:
            A dict with a single ``Authorization`` header carrying the exchanged token.

        Raises:
            ToolInvocationError: If no usable subject token exists or the exchange fails.
        """
        audience = oauth_config.get("target_audience")
        # Fail closed: cache key is (gateway_id, user, audience, subject JWT). Without a user
        # identity there is no "behalf" to act on, and an empty key component
        # would let unrelated principals share one delegated token.
        if not app_user_email:
            raise ToolInvocationError("Token exchange requires an authenticated user identity. Contact your administrator.")
        user_key = app_user_email
        # Resolve and validate the inbound JWT before any cache access. Opaque
        # credentials must neither receive nor influence a cached exchange.
        subject_token = extract_inbound_bearer(request_headers)
        if subject_token and not looks_like_jwt(subject_token):
            subject_token = None
        if not subject_token:
            raise ToolInvocationError(f"User authentication required for token-exchange gateway '{gateway_name}'.")
        # L3: forensic correlation. Pull request/correlation ids from inbound headers when present.
        rh = request_headers or {}
        correlation_id = rh.get("x-correlation-id") or rh.get("X-Correlation-ID")
        request_id = rh.get("x-request-id") or rh.get("X-Request-ID")
        sec_logger = get_structured_logger("tool_service")

        def _coerce_ttl(raw):
            """Coerce the AS-provided ``expires_in`` into a positive int TTL.

            Args:
                raw: The raw ``expires_in`` value returned by the authorization server.

            Returns:
                int: ``raw`` as an integer, or the fallback TTL if ``raw`` is missing
                or cannot be coerced to ``int`` (L8: never let a non-numeric AS
                expires_in crash the request).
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

        # P4: short-circuit while a recent failure is still negatively cached (no AS hammering).
        if await self._token_exchange_cache.is_failed(gateway_id, user_key, audience, subject_token=subject_token, variant=variant):
            # L6: record the degraded-mode denial so an outage burst is observable.
            logger.debug("token-exchange short-circuited by negative cache for gateway %s", gateway_name, extra={"gateway_id": gateway_id, "correlation_id": correlation_id})
            raise ToolInvocationError(f"Token exchange unavailable for gateway '{gateway_name}'. Contact your administrator.")

        # P1: single-flight. Only one coroutine exchanges per {gw,user,aud,subject}; the rest
        # await the lock and read the freshly-cached token via the double-check below.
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
                # H1: caller gets a generic message; AS detail never echoed out.
                safe_reason = SecurityValidator.sanitize_log_message(str(e))
                await invalidate_actor_token(gateway_id, oauth_config, e)
                await self._token_exchange_cache.set_failure(gateway_id, user_key, audience, subject_token=subject_token, variant=variant)  # P4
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
                # L1: message stays sanitized. exc_info is intentionally omitted -- the traceback's
                # final line renders str(e) unredacted regardless of how sanitized safe_reason is,
                # which would re-leak AS response content into the log record (CWE-532).
                logger.warning("Token exchange failed for gateway %s: %s", gateway_name, safe_reason, extra={"gateway_id": gateway_id, "correlation_id": correlation_id})
                raise ToolInvocationError(f"Token exchange failed for gateway '{gateway_name}'. Contact your administrator.") from None

            exchanged = response["access_token"]
            expires_in = _coerce_ttl(response.get("expires_in"))  # L8/L1/B1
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

    @staticmethod
    def _sanitize_passthrough_for_token_exchange(passthrough_allowed: Optional[List[str]], grant_type: Optional[str]) -> Optional[List[str]]:
        """Drop ``authorization`` from passthrough when token-exchange owns the header (B3).

        When ``grant_type`` is ``"token-exchange"``, the gateway's exchanged
        ``Authorization`` header must not be overridden by the inbound caller's
        JWT, even if ``authorization`` is in the gateway's ``passthrough_allowed``
        list. Removing it from the allow-list ensures the exchanged token always
        wins in ``compute_passthrough_headers_cached``.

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

    async def _invalidate_token_exchange_on_unauthorized(self, status_code: int, oauth_config: Optional[dict], gateway_id: str, app_user_email: Optional[str], request_headers: Optional[dict]) -> None:
        """Evict the cached exchanged token on an upstream 401 (B2).

        A 401 from the upstream means the cached exchanged token is no longer
        valid (revoked, expired early, or wrong audience). Evicting it forces
        the next ``_resolve_token_exchange_header`` call to re-exchange.

        Args:
            status_code: The HTTP status code returned by the upstream call.
            oauth_config: Gateway OAuth configuration; a no-op unless
                ``grant_type == "token-exchange"``.
            gateway_id: Gateway identifier used as a cache key component.
            app_user_email: Authenticated end-user email, used as a cache key component.
            request_headers: Incoming headers used to identify the cached subject JWT.
        """
        if status_code != 401:
            return
        if not oauth_config or oauth_config.get("grant_type") != "token-exchange":
            return
        if not app_user_email:
            # No identity to invalidate under -- _resolve_token_exchange_header never
            # caches anonymous callers, so there is nothing to evict here either.
            return
        subject_token = extract_inbound_bearer(request_headers)
        if not looks_like_jwt(subject_token):
            return
        await self._token_exchange_cache.invalidate(gateway_id, app_user_email, oauth_config.get("target_audience"), subject_token=subject_token, variant=exchange_cache_variant(oauth_config))

    async def _send_with_token_exchange_retry(
        self,
        send: Callable[[dict], Awaitable[Any]],
        headers: dict,
        oauth_config: Optional[dict],
        gateway_id: str,
        gateway_name: str,
        app_user_email: Optional[str],
        request_headers: dict,
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> Any:
        """Send the upstream request, retrying exactly once on a 401 from a token-exchange gateway (B2).

        On a 401 response from a ``grant_type == "token-exchange"`` gateway, the
        cached exchanged token is invalidated and a fresh token is resolved via
        ``_resolve_token_exchange_header``, then the request is retried once with
        the fresh ``Authorization`` header. For all other gateways/grant types,
        or non-401 responses, this is a single send with no retry.

        Args:
            send: An async callable taking a headers dict and returning a response
                object exposing ``.status_code``. Kept generic so the retry policy
                is testable without a live upstream connection.
            headers: The initial headers to send (including any cached/exchanged
                ``Authorization`` header).
            oauth_config: Gateway OAuth configuration; retry only applies when
                ``grant_type == "token-exchange"``.
            gateway_id: Gateway identifier used for cache invalidation and re-exchange.
            gateway_name: Gateway display name, used in error messages and logs.
            app_user_email: Authenticated end-user email, used for cache keys.
            request_headers: Incoming request headers, forwarded to
                ``_resolve_token_exchange_header`` to resolve a fresh subject token.
            ca_certificate: Optional custom CA certificate for the token endpoint,
                forwarded to the re-exchange so a retry doesn't silently fall back
                to the system CA store.
            client_cert: Optional client certificate for mTLS to the token endpoint.
            client_key: Optional client private key for mTLS to the token endpoint.

        Returns:
            The response object from ``send``, either from the first attempt or
            the single retry.
        """
        resp = await send(headers)
        if getattr(resp, "status_code", None) != 401:
            return resp
        if not oauth_config or oauth_config.get("grant_type") != "token-exchange":
            return resp
        await self._invalidate_token_exchange_on_unauthorized(401, oauth_config, gateway_id, app_user_email, request_headers)
        fresh = await self._resolve_token_exchange_header(
            oauth_config, gateway_id, gateway_name, app_user_email, request_headers, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key
        )
        return await send({**headers, **fresh})  # single retry; no loop -- preserve original headers, only Authorization changes

    @staticmethod
    async def _send_with_resign_retry(send: Callable[[dict], Awaitable[Any]], headers: dict, tool_id: Optional[str] = None) -> Any:
        """Send a SigV4 request, retrying exactly once on a 401.

        The signing auth object runs on every send and replaces the earlier signature
        headers, so the retry carries a fresh ``x-amz-date`` and a new signature. A 403 is
        not retried. The caller bounds the total time of both sends.

        Args:
            send: Async callable taking a headers dict and returning a response with ``.status_code``.
            headers: The headers to send. They never carry a signature.
            tool_id: Tool ID for the debug log of a re-sign.

        Returns:
            The response of the first attempt, or of the single retry after a 401.
        """
        resp = await send(headers)
        if getattr(resp, "status_code", None) != 401:
            return resp
        logger.debug("SigV4 request of tool %s returned 401; signing again once", tool_id)
        return await send(headers)

    # pylint: enable=duplicate-code

    async def _resolve_vault_auth_headers(
        self,
        app_user_email: Optional[str],
        token_teams: Optional[List[str]],
        gateway_id_str: str,
        gateway_name: str,
        jwt_teams_claim: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return per-user Vault auth headers for non-OAuth gateways, or None.

        ICA writes a plain ``{header: value}`` dict under the ``headers`` field
        of the per-user Vault path.  Only the Vault backend implements
        ``get_user_auth_headers``; the DB backend's base-class default returns
        ``None``, so this method guards with ``settings.oauth_token_backend ==
        "vault"`` to avoid the DB round-trip on every non-OAuth tool invocation
        when Vault is not in use.

        Args:
            app_user_email: Authenticated end-user email.
            token_teams: JWT-scoped team list from the caller token.
            gateway_id_str: Gateway UUID string.
            gateway_name: Gateway display name (for log messages only).
            jwt_teams_claim: Raw JWT teams claim for Vault path hint on admin bypass.

        Returns:
            Dict of ``{header: value}`` pairs if found, otherwise ``None``.
        """
        if not app_user_email or settings.oauth_token_backend != "vault":  # nosec B105 - config discriminator, not a password
            return None
        try:
            # First-Party
            from mcpgateway.services.token_storage_service import build_token_user_context, TokenStorageService  # pylint: disable=import-outside-toplevel

            with fresh_db_session() as token_db:
                token_storage_context = build_token_user_context(token_db, app_user_email, token_teams, jwt_teams_claim)
                token_storage = TokenStorageService(token_db, user_context=token_storage_context)
                user_headers = await token_storage.get_user_auth_headers(gateway_id_str, app_user_email)
            if user_headers:
                logger.info(
                    "Using per-user Vault auth headers for gateway '%s' (user=%s)",
                    SecurityValidator.sanitize_log_message(gateway_name),
                    SecurityValidator.sanitize_log_message(app_user_email),
                )
                return user_headers
        except (VaultConnectionError, VaultAuthError):
            # Vault is unreachable or authentication failed — fail closed rather than
            # silently degrade per-user credential isolation by falling back to the
            # gateway's shared credentials.  The caller should surface a 503 instead
            # of using a different user's (or a shared) token.
            raise
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                "Per-user Vault auth-header lookup failed for gateway %s: %s; falling back to gateway auth",
                gateway_name,
                e,
            )
        return None

    def _get_dispatchable_hook_refs(self, plugin_manager: Optional[Any], hook_type: str, payload: Any, global_context: Any) -> List[Any]:
        """Return hook refs cpex's own live dispatch (``_group_by_mode``) would consider eligible.

        cpex's aggregate ``invoke_hook`` path applies three gates before running a hook:
        ``PluginMode.DISABLED``, runtime-disabled (auto-tripped after repeated ``on_error:
        disable`` errors), and unmatched ``conditions``. ``invoke_hook_for_plugin`` (the
        single-plugin bypass) and a raw ``_registry.get_hook_refs_for_hook`` call apply none
        of them. This method reproduces all three so any caller invoking hooks outside the
        normal aggregate path stays consistent with what live traffic would actually run.

        Reaches into ``PluginManager._registry``/``._runtime_disabled`` (private, no public
        equivalent exists in cpex as of this writing); wrapped so a future cpex internal-shape
        change degrades to "no hooks known" (a debug log line, not a test failure or alert)
        rather than crashing the caller. Longer-term this eligibility logic belongs in cpex
        itself as a real dry-run/preview primitive on ``PluginManager``, not reimplemented
        (and re-drifted, per #5629 review) from outside it -- this method is a stopgap.

        Args:
            plugin_manager: The resolved plugin manager, or None.
            hook_type: The hook type to look up (e.g. ``ToolHookType.TOOL_PRE_INVOKE``).
            payload: The payload to evaluate ``conditions`` against.
            global_context: The context to evaluate ``conditions`` against.

        Returns:
            List[Any]: Hook refs (cpex ``HookRef``) cpex's live dispatch would also consider.
        """
        if plugin_manager is None:
            return []
        try:
            # Third-Party
            from cpex.framework.utils import payload_matches  # pylint: disable=import-outside-toplevel

            all_refs = plugin_manager._registry.get_hook_refs_for_hook(hook_type)  # pylint: disable=protected-access
            runtime_disabled = getattr(plugin_manager, "_runtime_disabled", frozenset())  # pylint: disable=protected-access
            eligible = []
            for ref in all_refs:
                if ref.plugin_ref.mode == PluginMode.DISABLED:
                    continue
                if ref.plugin_ref.name in runtime_disabled:
                    continue
                if ref.plugin_ref.conditions and not payload_matches(payload, hook_type, ref.plugin_ref.conditions, global_context):
                    continue
                eligible.append(ref)
            return eligible
        except Exception:  # pylint: disable=broad-except  # noqa: S110 - see docstring: degrade to no-hooks-known
            logger.debug("Unable to enumerate dispatchable hooks for %s; treating as none", hook_type, exc_info=True)
            return []

    def _derive_plugin_context_id(self, tool_payload: Dict[str, Any], name: str, server_id: Optional[str]) -> Optional[str]:
        """Resolve the per-tool/team plugin ``context_id`` used to look up a scoped plugin manager.

        Team-scoped tools bind via ``make_context_id(team_id, tool_name)`` so team-scoped
        ``ToolPluginBinding``s apply; tools with no team fall back to ``server_id``. Single
        source of truth for this derivation keeps ``invoke_tool`` and
        ``preview_tool_invocation`` aligned (#5629 review).

        Args:
            tool_payload: Flattened tool payload (from ``_resolve_tool_for_invocation`` or
                the tool cache).
            name: The name the caller looked the tool up by (fallback binding key).
            server_id: Virtual server ID, used when the tool has no team.

        Returns:
            Optional[str]: The ``context_id`` to pass to ``_get_plugin_manager``.
        """
        # First-Party
        from mcpgateway.plugins.gateway_plugin_manager import make_context_id  # pylint: disable=import-outside-toplevel

        tool_team_id = tool_payload.get("team_id")
        # Use name (the gateway-scoped unique identifier), not original_name: original_name is
        # only unique per gateway, so two gateways in the same team could share one, making it
        # an ambiguous binding key. name is enforced unique per team by a DB constraint.
        binding_tool_name = tool_payload.get("name") or name
        return make_context_id(str(tool_team_id), binding_tool_name) if tool_team_id else server_id

    def _load_invocable_tools(self, db: Session, name: str, server_id: Optional[str] = None, *, match_original_name: bool = False) -> List[DbTool]:
        """Load exact-name or original-name candidates for invocation.

        Args:
            db: Active database session.
            name: Tool name to resolve.
            server_id: Optional virtual server identifier used to constrain results.
            match_original_name: Match ``DbTool.original_name`` instead of
                ``DbTool.name``. Used only for server-scoped fallback resolution.

        Returns:
            A list of candidate tool ORM rows matching the request.
        """
        name_filter = DbTool.original_name == name if match_original_name else DbTool.name == name  # pylint: disable=comparison-with-callable
        query = select(DbTool).options(joinedload(DbTool.gateway)).where(name_filter)
        if server_id:
            query = query.join(server_tool_association, DbTool.id == server_tool_association.c.tool_id).where(server_tool_association.c.server_id == server_id)
        return list(db.execute(query).scalars().all())

    async def _select_invocable_tool(
        self,
        db: Session,
        name: str,
        *,
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        server_id: Optional[str],
    ) -> Tuple[DbTool, bool]:
        """Select an accessible invocation target using exact then scoped fallback lookup.

        Exact-name candidates retain the existing visibility-priority behavior. A
        server-scoped ``original_name`` fallback is valid only when exactly one
        accessible attached tool matches, because visibility cannot disambiguate
        tools exposed by different gateways under the same upstream name.

        Args:
            db: Active database session.
            name: Tool name requested by the caller.
            user_email: Effective requester email for visibility checks.
            token_teams: Team scope from the caller token.
            server_id: Optional virtual server identifier restricting candidates.

        Returns:
            The selected tool and whether its resolution depends on caller-visible
            candidates and therefore must not be shared through the lookup cache.

        Raises:
            ToolNotFoundError: If no accessible candidate exists.
            ToolInvocationError: If the highest-priority exact match or the scoped
                original-name fallback is ambiguous.
        """

        async def accessible_tools(candidates: List[DbTool]) -> List[DbTool]:
            """Return candidates visible to the caller."""
            accessible: List[DbTool] = []
            for candidate in candidates:
                tool_dict = {
                    "visibility": candidate.visibility,
                    "team_id": candidate.team_id,
                    "owner_email": candidate.owner_email,
                }
                if await self._check_tool_access(db, tool_dict, user_email, token_teams):
                    accessible.append(candidate)
            return accessible

        exact_candidates = self._load_invocable_tools(db, name, server_id=server_id)
        if not server_id and len(exact_candidates) == 1:
            # Preserve direct invocation's existing state-check and access-check
            # ordering. The access-first behavior below is required specifically
            # to decide whether scoped original-name fallback may run.
            return exact_candidates[0], False

        accessible_exact = await accessible_tools(exact_candidates)
        if accessible_exact:
            caller_dependent_resolution = len(exact_candidates) > 1
            visibility_priority = {"team": 0, "private": 1, "public": 2}
            best_priority = min(visibility_priority.get(candidate.visibility, 99) for candidate in accessible_exact)
            best_tools = [candidate for candidate in accessible_exact if visibility_priority.get(candidate.visibility, 99) == best_priority]
            if len(best_tools) > 1:
                raise ToolInvocationError(f"Multiple tools found with name '{name}' at same priority level. Tool name is ambiguous.")
            return best_tools[0], caller_dependent_resolution

        if server_id:
            fallback_candidates = self._load_invocable_tools(db, name, server_id=server_id, match_original_name=True)
            accessible_fallback = await accessible_tools(fallback_candidates)
            if len(accessible_fallback) > 1:
                raise ToolInvocationError(f"Multiple tools attached to this server share the upstream name '{name}'. Use a qualified tool name to select one.")
            if accessible_fallback:
                # Even an inaccessible exact-name candidate makes this fallback
                # caller-dependent. Caching it would let a later caller who can
                # access the exact candidate incorrectly reuse the fallback.
                return accessible_fallback[0], bool(exact_candidates) or len(fallback_candidates) > 1

        raise ToolNotFoundError(f"Tool not found: {name}")

    # ------------------------------------------------------------------
    # Retry helpers (used by invoke_tool)
    # ------------------------------------------------------------------

    async def _run_timeout_post_invoke(
        self,
        name: str,
        effective_timeout: float,
        global_context: Any,
        context_table: Any,
        plugin_manager: Any = None,
        ctl_acc: Optional["ControlTelemetryAccumulator"] = None,
    ) -> None:
        """Invoke post-invoke plugins after a timeout and raise with retry signal if requested.

        Called from each transport-specific timeout handler so the retry plugin
        can record the failure and (optionally) request a retry.  If the plugin
        sets ``retry_delay_ms > 0``, a ``ToolTimeoutError`` carrying the delay
        is raised immediately; otherwise this method returns normally and the
        caller must raise a plain ``ToolTimeoutError`` to reach the outer
        ``invoke_tool`` handler.

        Args:
            name: Tool name.
            effective_timeout: Timeout duration in seconds.
            global_context: Plugin global context for cross-hook state.
            context_table: Plugin local context table for per-plugin state.
            plugin_manager: Optional pre-fetched plugin manager to avoid redundant lookups.
            ctl_acc: Optional invocation-local control-telemetry accumulator.  When provided,
                the post-invoke hook's execution records are added here so they are included
                in the telemetry emitted on the timeout path.

        Raises:
            ToolTimeoutError: When the retry plugin requests a delayed retry.
        """
        if context_table:
            for ctx in context_table.values():
                ctx.set_state("cb_timeout_failure", True)

        if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_POST_INVOKE):
            timeout_error_result = ToolResult(content=[TextContent(type="text", text=f"Tool invocation timed out after {effective_timeout}s")], is_error=True)
            timeout_post_result, _ = await plugin_manager.invoke_hook(
                ToolHookType.TOOL_POST_INVOKE,
                payload=ToolPostInvokePayload(name=name, result=timeout_error_result.model_dump(by_alias=True)),
                global_context=global_context,
                local_contexts=context_table,
                violations_as_exceptions=False,
                extensions=build_request_extensions(),
            )
            record_plugin_metrics(current_trace_id.get(), timeout_post_result.metadata if timeout_post_result else None)
            if ctl_acc is not None:
                ctl_acc.add(timeout_post_result, hook="post")
            if timeout_post_result and timeout_post_result.retry_delay_ms > 0:
                raise ToolTimeoutError(f"Tool invocation timed out after {effective_timeout}s", retry_delay_ms=timeout_post_result.retry_delay_ms)

    async def _retry_tool_invocation(
        self,
        delay_ms: int,
        retry_attempt: int,
        name: str,
        arguments: Dict[str, Any],
        request_headers: Any,
        app_user_email: Optional[str],
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        jwt_teams_claim: Optional[List[str]],
        server_id: Optional[str],
        context_table: Any,
        global_context: Any,
        meta_data: Optional[Dict[str, Any]],
        *,
        skip_pre_invoke: bool,
        require_app_visible: bool,
        require_model_visible: bool,
        path_label: str,
        progress_callback: Optional[Any] = None,
        allow_input_required: bool = False,
        input_responses: Optional[Any] = None,
        request_state: Optional[str] = None,
    ) -> "ToolResult":
        """Sleep for the plugin-requested delay, then recursively re-invoke the tool.

        The sleep is cancellation-aware: if the calling task is cancelled (e.g.
        client disconnect) the ``CancelledError`` propagates immediately instead
        of wasting time on a retry that nobody will consume.

        Args:
            delay_ms: Backoff delay in milliseconds before retrying.
            retry_attempt: Current zero-based retry counter.
            name: Tool name to re-invoke.
            arguments: Tool arguments to forward.
            request_headers: Original request headers.
            app_user_email: ContextForge user email for OAuth.
            user_email: User email for authorization.
            token_teams: Team IDs from JWT token.
            jwt_teams_claim: Raw JWT teams claim forwarded for Vault path hint.
            server_id: Virtual server ID for scoping.
            context_table: Plugin local context table.
            global_context: Plugin global context.
            meta_data: Optional metadata dictionary.
            skip_pre_invoke: Whether to skip pre-invoke hooks.
            require_app_visible: Whether the retried invocation must resolve an app-visible tool.
            require_model_visible: Whether the retried invocation must resolve a model-visible tool.
            path_label: Label for log messages (success/timeout/exception).
            progress_callback: Optional callback forwarded to the retried invocation for progress notifications.
            allow_input_required: Whether the retried invocation may return an InputRequiredResult (MRTR).
            input_responses: Client responses to a prior InputRequiredResult, forwarded on retry.
            request_state: Opaque server state echoed back with input_responses on retry.

        Returns:
            ToolResult from the retried invocation.
        """
        logger.debug(
            "tool_service: retry requested (%s) for tool=%s attempt=%d/%d delay_ms=%d",
            path_label,
            name,
            retry_attempt + 1,
            settings.max_tool_retries,
            delay_ms,
        )
        await asyncio.sleep(delay_ms / 1000)
        with fresh_db_session() as retry_db:
            return await self.invoke_tool(
                db=retry_db,
                name=name,
                arguments=arguments,
                request_headers=request_headers,
                app_user_email=app_user_email,
                user_email=user_email,
                token_teams=token_teams,
                jwt_teams_claim=jwt_teams_claim,
                server_id=server_id,
                plugin_context_table=context_table,
                plugin_global_context=global_context,
                meta_data=meta_data,
                skip_pre_invoke=skip_pre_invoke,
                require_app_visible=require_app_visible,
                require_model_visible=require_model_visible,
                retry_attempt=retry_attempt + 1,
                progress_callback=progress_callback,
                allow_input_required=allow_input_required,
                input_responses=input_responses,
                request_state=request_state,
            )

    async def _resolve_tool_for_invocation(
        self,
        db: Session,
        name: str,
        request_headers: Optional[Dict[str, str]],
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        server_id: Optional[str],
        require_app_visible: bool,
        require_model_visible: bool,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> ResolvedTool:
        """Resolve a tool name to an authorized, invocable target.

        Side-effect-free (beyond cache reads/writes and the read-only DB queries already
        required to answer "is this tool invocable by this caller"): no network call, no
        plugin hook, no dispatch. Extracted from ``invoke_tool`` (#5629) so the live
        invocation path and the dry-run preview path (``preview_tool_invocation``) share
        one resolution/RBAC/schema-validation implementation and cannot silently drift apart.

        Args:
            db: Database session.
            name: Name of tool to resolve.
            request_headers: Headers from the request (used for X-Context-Forge-Gateway-Id
                direct-proxy detection).
            user_email: User email for authorization checks. None = unauthenticated request.
            token_teams: Team IDs from JWT token for authorization. None = unrestricted admin,
                [] = public-only, [...] = team-scoped.
            server_id: Virtual server ID for server scoping enforcement. If provided, tool
                must be attached to this server.
            require_app_visible: When True, deny resolution unless the tool is MCP Apps
                app-visible.
            require_model_visible: When True, deny resolution unless the tool is model-visible.
            arguments: Candidate arguments to validate against the resolved tool's input
                schema (#5629). None skips schema validation entirely -- the direct-proxy
                path has no schema, and validation errors surface via
                ``ResolvedTool.schema_validation_error`` rather than being raised here, so
                callers that don't pass ``arguments`` see no schema check applied at all.

        Returns:
            ResolvedTool: The resolved, authorized tool (or direct-proxy target).

        Raises:
            ToolNotFoundError: If tool not found, inaccessible, or fails a visibility gate.
            ToolInvocationError: If the tool name is ambiguous or the tool is deprecated.
        """
        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 1: Check for X-Context-Forge-Gateway-Id header for direct_proxy mode (no DB lookup)
        # ═══════════════════════════════════════════════════════════════════════════
        gateway_id_from_header = extract_gateway_id_from_headers(request_headers)
        if server_id and gateway_id_from_header:
            logger.warning("Rejecting gateway routing override for server-scoped tool '%s'", name)
            raise ToolNotFoundError(f"Tool not found: {name}")

        # If X-Context-Forge-Gateway-Id header is present, check if gateway is in direct_proxy mode
        is_direct_proxy = False
        tool = None
        gateway = None
        tool_lookup_cache = _get_tool_lookup_cache()
        tool_membership_verified = False
        negative_cache_allowed = False
        negative_cache_caller_scope = self._negative_cache_caller_scope(
            user_email,
            token_teams,
            require_app_visible=require_app_visible,
            require_model_visible=require_model_visible,
        )
        tool_payload: Dict[str, Any] = {}
        gateway_payload: Optional[Dict[str, Any]] = None

        if gateway_id_from_header:
            # Look up gateway to check if it's in direct_proxy mode
            gateway = db.execute(select(DbGateway).where(DbGateway.id == gateway_id_from_header)).scalar_one_or_none()
            if gateway and gateway.gateway_mode == "direct_proxy" and settings.mcpgateway_direct_proxy_enabled and not require_app_visible:
                # SECURITY: Check gateway access before allowing direct proxy
                # This prevents RBAC bypass where any authenticated user could invoke tools
                # on any gateway just by knowing the gateway ID
                if not await check_gateway_access(db, gateway, user_email, token_teams):
                    logger.warning("Access denied to gateway %s in direct_proxy mode for user %s", gateway_id_from_header, SecurityValidator.sanitize_log_message(user_email))
                    raise ToolNotFoundError(f"Tool not found: {name}")

                is_direct_proxy = True
                # Build minimal gateway payload for direct proxy (no tool lookup needed)
                gateway_payload = {
                    "id": str(gateway.id),
                    "name": gateway.name,
                    "url": gateway.url,
                    "auth_type": gateway.auth_type,
                    # DbGateway.auth_value is JSON (dict); downstream code expects an encoded str.
                    "auth_value": encode_auth(gateway.auth_value) if isinstance(gateway.auth_value, dict) else gateway.auth_value,
                    "auth_query_params": gateway.auth_query_params,
                    "oauth_config": gateway.oauth_config,
                    "sigv4_config": getattr(gateway, "sigv4_config", None),
                    "ca_certificate": gateway.ca_certificate,
                    "ca_certificate_sig": gateway.ca_certificate_sig,
                    "passthrough_headers": gateway.passthrough_headers,
                    "gateway_mode": gateway.gateway_mode,
                    "identity_propagation": getattr(gateway, "identity_propagation", None),
                }
                # Create minimal tool payload for direct proxy (no DB tool needed)
                tool_payload = {
                    "id": None,  # No tool ID in direct proxy mode
                    "name": name,
                    "original_name": name,
                    "enabled": True,
                    "reachable": True,
                    "integration_type": "MCP",
                    "request_type": "streamablehttp",  # Default to streamablehttp
                    "gateway_id": str(gateway.id),
                }
                logger.info("Direct proxy mode via X-Context-Forge-Gateway-Id header: passing tool '%s' directly to remote MCP server at %s", name, gateway.url)
            elif gateway:
                logger.debug("Gateway %s found but not in direct_proxy mode (mode: %s), using normal lookup", gateway_id_from_header, gateway.gateway_mode)
            else:
                logger.warning("Gateway %s specified in X-Context-Forge-Gateway-Id header not found", gateway_id_from_header)

        # Normal mode: look up tool in database/cache
        if not is_direct_proxy:
            cached_payload = await tool_lookup_cache.get(name, server_id=server_id) if tool_lookup_cache.enabled else None

            if cached_payload and cached_payload.get("status", "active") == "active":
                cached_tool_payload = cached_payload.get("tool") or {}
                if await self._cached_tool_is_usable(
                    db,
                    cached_tool_payload,
                    user_email,
                    token_teams,
                    server_id,
                    require_app_visible=require_app_visible,
                    require_model_visible=require_model_visible,
                ):
                    tool_membership_verified = bool(server_id)
                    negative_cache_allowed = True
                    tool_payload = cached_tool_payload
                    gateway_payload = cached_payload.get("gateway")

            if not tool_payload and tool_lookup_cache.enabled:
                negative_payload = await tool_lookup_cache.get_negative(name, negative_cache_caller_scope, server_id)
                if negative_payload:
                    self._raise_for_negative_tool_status(name, negative_payload.get("status"))

        if not tool_payload:
            # Each resolution stage eager-loads the gateway and uses scalars().all()
            # so duplicate names across teams remain deterministic.
            tool, caller_dependent_resolution = await self._select_invocable_tool(
                db,
                name,
                user_email=user_email,
                token_teams=token_teams,
                server_id=server_id,
            )
            tool_membership_verified = bool(server_id)
            negative_cache_allowed = not caller_dependent_resolution

            if not tool.enabled:
                raise ToolNotFoundError(f"Tool '{name}' exists but is inactive")

            if not tool.reachable:
                if negative_cache_allowed:
                    tool_gateway_id = getattr(tool, "gateway_id", None)
                    await tool_lookup_cache.set_negative(
                        name,
                        "offline",
                        negative_cache_caller_scope,
                        gateway_id=str(tool_gateway_id) if tool_gateway_id else None,
                        server_id=server_id,
                    )
                raise ToolNotFoundError(f"Tool '{name}' exists but is currently offline. Please verify if it is running.")

            gateway = tool.gateway
            cache_payload = self._build_tool_cache_payload(tool, gateway)
            tool_payload = cache_payload.get("tool") or {}
            gateway_payload = cache_payload.get("gateway")
            # Skip caching when candidate visibility makes resolution caller-dependent;
            # a shared result could route a later caller to the wrong tool.
            if not caller_dependent_resolution and (server_id or tool_payload.get("visibility") == "public"):
                gateway_id = tool_payload.get("gateway_id")
                if server_id:
                    await tool_lookup_cache.set(name, cache_payload, gateway_id=gateway_id, server_id=server_id)
                else:
                    await tool_lookup_cache.set(name, cache_payload, gateway_id=gateway_id)

        if gateway_payload and gateway_payload.get("inherits_passthrough_headers") is True:
            gateway_payload = {**gateway_payload, "passthrough_headers": None}

        if tool_payload.get("enabled") is False:
            raise ToolNotFoundError(f"Tool '{name}' exists but is inactive")
        if tool_payload.get("reachable") is False:
            raise ToolNotFoundError(f"Tool '{name}' exists but is currently offline. Please verify if it is running.")

        # ═══════════════════════════════════════════════════════════════════════════
        # SECURITY: Check tool access based on visibility and team membership
        # Skip these checks for direct_proxy mode (no tool in database)
        # ═══════════════════════════════════════════════════════════════════════════
        if not is_direct_proxy:
            if not await self._check_tool_access(db, tool_payload, user_email, token_teams):
                # Don't reveal tool existence - return generic "not found"
                raise ToolNotFoundError(f"Tool not found: {name}")

            # Check deprecated status after RBAC to avoid leaking tool existence
            if tool_payload.get("deprecated") is True:
                # Cache the deprecated status to avoid repeated DB queries
                if negative_cache_allowed:
                    await tool_lookup_cache.set_negative(
                        name,
                        "deprecated",
                        negative_cache_caller_scope,
                        gateway_id=tool_payload.get("gateway_id"),
                        server_id=server_id,
                    )
                raise ToolInvocationError(f"Tool '{name}' is deprecated and cannot be executed. Please update your agent to use an alternative tool.")

            # ═══════════════════════════════════════════════════════════════════════════
            # SECURITY: Enforce server scoping if server_id is provided
            # Tool must be attached to the specified virtual server
            # ═══════════════════════════════════════════════════════════════════════════
            if server_id and not tool_membership_verified:
                tool_id_for_check = tool_payload.get("id")
                if not tool_id_for_check:
                    # Cannot verify server membership without tool ID - deny access
                    # This should not happen with properly cached tools, but fail safe
                    logger.warning("Tool '%s' has no ID in payload, cannot verify server membership", name)
                    raise ToolNotFoundError(f"Tool not found: {name}")

                server_match = db.execute(
                    select(server_tool_association.c.tool_id).where(
                        server_tool_association.c.server_id == server_id,
                        server_tool_association.c.tool_id == tool_id_for_check,
                    )
                ).first()
                if not server_match:
                    raise ToolNotFoundError(f"Tool not found: {name}")

        if require_app_visible:
            if is_direct_proxy or not is_app_visible_tool(tool_payload):
                raise ToolNotFoundError(f"Tool not found: {name}")
        elif require_model_visible and not is_direct_proxy and not is_model_visible_tool(tool_payload):
            raise ToolNotFoundError(f"Tool not found: {name}")

        # Input-schema validation (#5629): shared by invoke_tool and preview_tool_invocation
        # so the two can never disagree about whether a given set of arguments is acceptable.
        # Reported, not raised -- see ResolvedTool.schema_validation_error.
        #
        # Offloaded to a thread because a regex-bearing schema blocks on
        # SandboxPool.submit().result(), which is a synchronous wait on the worker
        # process. Without this, a hostile request holds the event loop for the
        # sandbox's timeout budget instead of returning to it immediately.
        schema_validation_error = await asyncio.to_thread(_validate_tool_input_arguments, arguments, tool_payload.get("input_schema")) if arguments is not None else None

        return ResolvedTool(
            is_direct_proxy=is_direct_proxy,
            tool=tool,
            gateway=gateway,
            tool_payload=tool_payload,
            gateway_payload=gateway_payload,
            schema_validation_error=schema_validation_error,
        )

    async def invoke_tool(
        self,
        db: Session,
        name: str,
        arguments: Dict[str, Any],
        request_headers: Optional[Dict[str, str]] = None,
        app_user_email: Optional[str] = None,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        jwt_teams_claim: Optional[List[str]] = None,
        server_id: Optional[str] = None,
        plugin_context_table: Optional[PluginContextTable] = None,
        plugin_global_context: Optional[GlobalContext] = None,
        meta_data: Optional[Dict[str, Any]] = None,
        skip_pre_invoke: bool = False,
        require_app_visible: bool = False,
        require_model_visible: bool = False,
        retry_attempt: int = 0,
        *,
        progress_callback: Optional[Any] = None,
        allow_input_required: bool = False,
        input_responses: Optional[Any] = None,
        request_state: Optional[str] = None,
    ) -> ToolResult:
        """
        Invoke a registered tool and record execution metrics, except for a call cancelled before a failure is known.

        Args:
            db: Database session.
            name: Name of tool to invoke.
            arguments: Tool arguments.
            request_headers (Optional[Dict[str, str]], optional): Headers from the request to pass through.
                Defaults to None.
            app_user_email (Optional[str], optional): ContextForge user email for OAuth token retrieval.
                Required for OAuth-protected gateways.
            user_email (Optional[str], optional): User email for authorization checks.
                None = unauthenticated request.
            token_teams (Optional[List[str]], optional): Team IDs from JWT token for authorization.
                None = unrestricted admin, [] = public-only, [...] = team-scoped.
            jwt_teams_claim (Optional[List[str]], optional): Raw JWT ``teams`` claim forwarded
                from ``request.state.jwt_teams_claim``.  Used ONLY as a Vault path hint for
                admin bypass (token_teams=None) — never for access-control decisions.  Default None.
            server_id (Optional[str], optional): Virtual server ID for server scoping enforcement.
                If provided, tool must be attached to this server.
            plugin_context_table: Optional plugin context table from previous hooks for cross-hook state sharing.
            plugin_global_context: Optional global context from middleware for consistency across hooks.
            meta_data: Optional metadata dictionary for additional context (e.g., request ID).
            skip_pre_invoke: When True, skip TOOL_PRE_INVOKE hooks (used by trusted Rust fallback path).
            require_app_visible: When True, deny execution unless the resolved tool is MCP Apps app-visible.
            require_model_visible: When True, deny execution unless the resolved tool is model-visible.
            retry_attempt: Zero-based retry counter; 0 = original call.  Incremented by the retry
                loop and compared against ``settings.max_tool_retries``.
            progress_callback: Optional async callable (progress, total, message) invoked for
                each progress update the upstream server emits during the call.
            allow_input_required: When True, an upstream InputRequiredResult (2026 MRTR)
                is surfaced via ToolInputRequired instead of failing the call.
            input_responses: Client answers to a prior InputRequiredResult, forwarded upstream.
            request_state: Opaque state echoed from a prior InputRequiredResult, forwarded upstream.

        Returns:
            Tool invocation result.

        Raises:
            ToolNotFoundError: If tool not found or access denied.
            ToolInvocationError: If invocation fails, A2A authentication decryption fails,
                or arguments fail the tool's input schema (#5629; same validator preview uses).
            ToolTimeoutError: If tool invocation times out.
            PluginViolationError: If plugin blocks tool invocation.
            PluginError: If encounters issue with plugin.
            asyncio.CancelledError: Propagated unchanged. A call cancelled before a failure is
                known logs at INFO and records no execution metric.

        Examples:
            >>> # Note: This method requires extensive mocking of SQLAlchemy models,
            >>> # database relationships, and caching infrastructure, which is not
            >>> # suitable for doctests. See tests/unit/mcpgateway/services/test_tool_service.py
            >>> pass  # doctest: +SKIP
        """
        # pylint: disable=comparison-with-callable
        logger.info("Invoking tool: %s with arguments: %s and headers: %s, server_id=%s", name, arguments.keys() if arguments else None, request_headers.keys() if request_headers else None, server_id)
        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 0: Set request_headers_var ContextVar so downstream_session_id_from_request_context() can access it
        # This is needed for upstream session registry to work correctly
        # ═══════════════════════════════════════════════════════════════════════════
        # First-Party
        from mcpgateway.transports.context import request_headers_var  # pylint: disable=import-outside-toplevel

        if request_headers:
            request_headers_var.set(request_headers)
        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 1: Resolve tool name to an authorized, invocable target.
        # Shared with preview_tool_invocation (#5629) via _resolve_tool_for_invocation
        # so tool lookup, RBAC, visibility rules, and input-schema validation cannot
        # drift between the two paths.
        # ═══════════════════════════════════════════════════════════════════════════
        resolved = await self._resolve_tool_for_invocation(db, name, request_headers, user_email, token_teams, server_id, require_app_visible, require_model_visible, arguments=arguments)
        is_direct_proxy = resolved.is_direct_proxy
        tool = resolved.tool
        gateway = resolved.gateway
        tool_payload = resolved.tool_payload
        gateway_payload = resolved.gateway_payload

        # Extract A2A-related data from annotations (will be used after db.close() if A2A tool)
        tool_annotations = tool_payload.get("annotations") or {}
        tool_integration_type = tool_payload.get("integration_type")
        a2a_agent = None
        if tool_integration_type == "A2A":
            agent_id = tool_annotations.get("a2a_agent_id") if isinstance(tool_annotations, dict) else None
            local_tool_id = tool_payload.get("id") or (str(tool.id) if tool else None)
            if settings.mcpgateway_a2a_enabled and isinstance(agent_id, str) and agent_id and local_tool_id:
                a2a_agent = db.execute(select(DbA2AAgent).where(DbA2AAgent.id == agent_id).execution_options(populate_existing=True)).scalar_one_or_none()
            if not a2a_agent or not a2a_agent.enabled or not a2a_agent.tool_id or str(a2a_agent.tool_id) != str(local_tool_id) or not agent_visible_to(db, a2a_agent, user_email, token_teams):
                raise ToolNotFoundError(f"Tool not found: {name}")

        if resolved.schema_validation_error:
            raise ToolInvocationError(f"Invalid arguments for tool '{name}': {resolved.schema_validation_error}")

        # Get passthrough headers from in-memory cache (Issue #1715)
        # This eliminates 42,000+ redundant DB queries under load
        passthrough_allowed = global_config_cache.get_passthrough_headers(db, settings.default_passthrough_headers)

        # Access gateway now (already eager-loaded) to prevent later lazy load
        if tool is not None:
            gateway = tool.gateway

        # ═══════════════════════════════════════════════════════════════════════════
        # PHASE 2: Extract all needed data to local variables before network I/O
        # This allows us to release the DB session before making HTTP calls
        # ═══════════════════════════════════════════════════════════════════════════
        tool_id = tool_payload.get("id") or (str(tool.id) if tool else "")
        tool_name_original = tool_payload.get("original_name") or tool_payload.get("name") or name
        tool_name_computed = tool_payload.get("name") or name
        tool_url = tool_payload.get("url")
        tool_endpoint = tool_payload.get("endpoint")
        tool_integration_type = tool_payload.get("integration_type")
        tool_request_type = tool_payload.get("request_type")
        tool_headers = _decrypt_tool_headers_for_runtime(tool_payload.get("headers") or {})
        tool_auth_type = tool_payload.get("auth_type")
        tool_auth_value = tool_payload.get("auth_value")
        if tool is not None:
            runtime_tool_auth_value = getattr(tool, "auth_value", None)
            if isinstance(runtime_tool_auth_value, str):
                tool_auth_value = runtime_tool_auth_value
        if not isinstance(tool_auth_value, str):
            tool_auth_value = None
        tool_jsonpath_filter = tool_payload.get("jsonpath_filter")
        tool_output_schema = tool_payload.get("output_schema")
        tool_oauth_config = tool_payload.get("oauth_config") if isinstance(tool_payload.get("oauth_config"), dict) else None
        if tool is not None:
            runtime_tool_oauth_config = getattr(tool, "oauth_config", None)
            if isinstance(runtime_tool_oauth_config, dict):
                tool_oauth_config = runtime_tool_oauth_config
        tool_sigv4_config = None
        if tool is not None:
            runtime_tool_sigv4_config = getattr(tool, "sigv4_config", None)
            if isinstance(runtime_tool_sigv4_config, dict):
                tool_sigv4_config = runtime_tool_sigv4_config
        tool_gateway_id = tool_payload.get("gateway_id")
        tool_grpc_service_id = tool_payload.get("grpc_service_id")
        tool_query_mapping = tool_payload.get("query_mapping") if isinstance(tool_payload.get("query_mapping"), dict) else None
        if tool_query_mapping is not None:
            tool_query_mapping = _validate_mapping_contents(tool_query_mapping, "query_mapping", name)
        tool_header_mapping = tool_payload.get("header_mapping") if isinstance(tool_payload.get("header_mapping"), dict) else None
        if tool_header_mapping is not None:
            tool_header_mapping = _validate_mapping_contents(tool_header_mapping, "header_mapping", name)

        # Get effective timeout: per-tool timeout_ms (in seconds) or global fallback
        # timeout_ms is stored in milliseconds, convert to seconds
        tool_timeout_ms = tool_payload.get("timeout_ms")
        effective_timeout = (tool_timeout_ms / 1000) if tool_timeout_ms else settings.tool_timeout

        # Save gateway existence as local boolean BEFORE db.close()
        # to avoid checking ORM object truthiness after session is closed
        has_gateway = gateway_payload is not None
        gateway_url = gateway_payload.get("url") if has_gateway else None
        gateway_name = gateway_payload.get("name") if has_gateway else None
        gateway_auth_type = gateway_payload.get("auth_type") if has_gateway else None
        gateway_auth_value = gateway_payload.get("auth_value") if has_gateway and isinstance(gateway_payload.get("auth_value"), str) else None
        gateway_auth_query_params = gateway_payload.get("auth_query_params") if has_gateway and isinstance(gateway_payload.get("auth_query_params"), dict) else None
        gateway_oauth_config = gateway_payload.get("oauth_config") if has_gateway and isinstance(gateway_payload.get("oauth_config"), dict) else None
        gateway_sigv4_config = gateway_payload.get("sigv4_config") if has_gateway and isinstance(gateway_payload.get("sigv4_config"), dict) else None
        if has_gateway and gateway is not None:
            runtime_gateway_auth_value = getattr(gateway, "auth_value", None)
            if isinstance(runtime_gateway_auth_value, dict):
                gateway_auth_value = encode_auth(runtime_gateway_auth_value)
            elif isinstance(runtime_gateway_auth_value, str):
                gateway_auth_value = runtime_gateway_auth_value
            runtime_gateway_query_params = getattr(gateway, "auth_query_params", None)
            if isinstance(runtime_gateway_query_params, dict):
                gateway_auth_query_params = runtime_gateway_query_params
            runtime_gateway_oauth_config = getattr(gateway, "oauth_config", None)
            if isinstance(runtime_gateway_oauth_config, dict):
                gateway_oauth_config = runtime_gateway_oauth_config
            runtime_gateway_sigv4_config = getattr(gateway, "sigv4_config", None)
            if isinstance(runtime_gateway_sigv4_config, dict):
                gateway_sigv4_config = runtime_gateway_sigv4_config
        # MCP invoke path: cert params come from the serialized gateway_payload dict
        # (the ORM session that produced the gateway object may already be closed).
        gateway_ca_cert = gateway_payload.get("ca_certificate") if has_gateway else None
        gateway_ca_cert_sig = gateway_payload.get("ca_certificate_sig") if has_gateway else None
        gateway_client_cert = gateway_payload.get("client_cert") if has_gateway else None
        gateway_client_key = gateway_payload.get("client_key") if has_gateway else None
        gateway_passthrough = gateway_payload.get("passthrough_headers") if has_gateway else None
        gateway_id_str = gateway_payload.get("id") if has_gateway else None
        gateway_identity_propagation = gateway_payload.get("identity_propagation") if has_gateway else None

        # Cache payload intentionally excludes sensitive auth material. For cache hits
        # (tool is None), hydrate auth-related fields from DB only when needed.
        if tool is None:
            requires_tool_auth_hydration = tool_auth_type in {"basic", "bearer", "authheaders", "oauth", "sigv4"}
            requires_gateway_auth_hydration = has_gateway and gateway_auth_type in {"basic", "bearer", "authheaders", "oauth", "query_param", "sigv4"}
            if requires_tool_auth_hydration or requires_gateway_auth_hydration:
                tool_id_for_hydration = tool_payload.get("id")
                if tool_id_for_hydration:
                    tool_auth_row = db.execute(select(DbTool).options(joinedload(DbTool.gateway)).where(DbTool.id == tool_id_for_hydration)).scalar_one_or_none()
                    if tool_auth_row:
                        hydrated_tool_auth_value = getattr(tool_auth_row, "auth_value", None)
                        if isinstance(hydrated_tool_auth_value, str):
                            tool_auth_value = hydrated_tool_auth_value
                        hydrated_tool_oauth_config = getattr(tool_auth_row, "oauth_config", None)
                        if isinstance(hydrated_tool_oauth_config, dict):
                            tool_oauth_config = hydrated_tool_oauth_config
                        hydrated_tool_sigv4_config = getattr(tool_auth_row, "sigv4_config", None)
                        if isinstance(hydrated_tool_sigv4_config, dict):
                            tool_sigv4_config = hydrated_tool_sigv4_config
                        if has_gateway and tool_auth_row.gateway:
                            hydrated_gateway_auth_value = getattr(tool_auth_row.gateway, "auth_value", None)
                            if isinstance(hydrated_gateway_auth_value, dict):
                                gateway_auth_value = encode_auth(hydrated_gateway_auth_value)
                            elif isinstance(hydrated_gateway_auth_value, str):
                                gateway_auth_value = hydrated_gateway_auth_value
                            hydrated_gateway_query_params = getattr(tool_auth_row.gateway, "auth_query_params", None)
                            if isinstance(hydrated_gateway_query_params, dict):
                                gateway_auth_query_params = hydrated_gateway_query_params
                            hydrated_gateway_oauth_config = getattr(tool_auth_row.gateway, "oauth_config", None)
                            if isinstance(hydrated_gateway_oauth_config, dict):
                                gateway_oauth_config = hydrated_gateway_oauth_config
                            hydrated_gateway_sigv4_config = getattr(tool_auth_row.gateway, "sigv4_config", None)
                            if isinstance(hydrated_gateway_sigv4_config, dict):
                                gateway_sigv4_config = hydrated_gateway_sigv4_config

        if tool_integration_type == "REST" and not tool_url and tool_endpoint:
            tool_url = _resolve_gateway_endpoint(gateway_url if has_gateway else None, tool_endpoint)

        # Decrypt and apply query param auth to URL if applicable
        gateway_auth_query_params_decrypted: Optional[Dict[str, str]] = None
        if gateway_auth_type == "query_param" and gateway_auth_query_params:
            # Decrypt the query param values
            gateway_auth_query_params_decrypted = {}
            for param_key, encrypted_value in gateway_auth_query_params.items():
                if encrypted_value:
                    try:
                        decrypted = decode_auth(encrypted_value)
                        gateway_auth_query_params_decrypted[param_key] = decrypted.get(param_key, "")
                    except Exception:  # noqa: S110 - intentionally skip failed decryptions
                        # Silently skip params that fail decryption (may be corrupted or use old key)
                        logger.debug("Failed to decrypt query param '%s' for tool invocation", param_key)
            # Apply query params to gateway URL
            if gateway_auth_query_params_decrypted and gateway_url:
                gateway_url = apply_query_param_auth(gateway_url, gateway_auth_query_params_decrypted)

        # SigV4 gateways sign each upstream request; the signer lives for this invocation only.
        gateway_sigv4_auth = None
        if has_gateway and gateway_auth_type == "sigv4" and tool_integration_type != "REST":
            try:
                gateway_sigv4_auth = build_stored_sigv4_auth(gateway_sigv4_config)
            except SigV4ConfigError as sigv4_exc:
                raise ToolInvocationError("Stored SigV4 credentials could not be loaded") from sigv4_exc
            if gateway_sigv4_auth is None:
                raise ToolInvocationError("SigV4 gateway has no stored credentials")

        inherits_gateway_sigv4 = _inherits_gateway_sigv4(tool_auth_type, tool_sigv4_config, gateway_auth_type)
        rest_gateway_credentials_allowed = has_gateway and (
            tool_integration_type != "REST"
            or not (tool_auth_type == "inherit" or _gateway_credential_at_stake(gateway_auth_type, gateway_oauth_config, inherits_gateway_sigv4, gateway_identity_propagation))
            or bool(tool_payload.get("owner_email") and tool_payload.get("owner_email") == gateway_payload.get("owner_email"))
            or await self._invocation_owner_may_use_gateway_credential(
                db,
                tool_id,
                gateway_id_str,
                tool_payload.get("owner_email"),
                SimpleNamespace(owner_email=gateway_payload.get("owner_email"), team_id=gateway_payload.get("team_id"), visibility=gateway_payload.get("visibility")),
            )
        )
        if has_gateway and not rest_gateway_credentials_allowed:
            _log_gateway_credential_withheld(tool_id, gateway_id_str)
            if tool_integration_type == "REST" and tool_auth_type == "inherit":
                raise ToolInvocationError("Gateway credential withheld: the tool owner may not use the gateway")

        # Only a REST tool with auth_type "sigv4" signs. It uses its own sigv4_config first, then the gateway sigv4_config.
        rest_sigv4_auth = None
        if tool_integration_type == "REST" and tool_auth_type == "sigv4":
            rest_sigv4_config = tool_sigv4_config or (gateway_sigv4_config if rest_gateway_credentials_allowed and gateway_auth_type == "sigv4" else None)
            if inherits_gateway_sigv4 and not rest_gateway_credentials_allowed:
                raise ToolInvocationError("SigV4 gateway credential withheld: the tool owner may not use the gateway")
            if not rest_sigv4_config:
                logger.warning("SigV4 REST tool %s has no stored credentials", SecurityValidator.sanitize_log_message(tool_id))
                raise ToolInvocationError("SigV4 tool has no stored credentials")
            try:
                rest_sigv4_auth = build_stored_sigv4_httpx_auth(rest_sigv4_config)
            except SigV4ConfigError as sigv4_exc:
                logger.warning("SigV4 REST tool %s credentials could not be loaded: %s", SecurityValidator.sanitize_log_message(tool_id), type(sigv4_exc).__name__)
                raise ToolInvocationError("Stored SigV4 credentials could not be loaded") from sigv4_exc

        # Create Pydantic models for plugins BEFORE HTTP calls (use ORM objects while still valid)
        # This prevents lazy loading during HTTP calls
        tool_metadata: Optional[PydanticTool] = None
        gateway_metadata: Optional[PydanticGateway] = None
        # team_id also feeds payload_tenant_id below (post-db.close()), independent of context_id.
        _tool_team_id = tool_payload.get("team_id")
        plugin_context_id = self._derive_plugin_context_id(tool_payload, name, server_id)
        plugin_manager = await self._get_plugin_manager(plugin_context_id)
        logger.debug("invoke_tool: plugin_context_id=%r plugin_manager=%r", plugin_context_id, plugin_manager)
        if plugin_manager:
            if tool is not None:
                tool_metadata = PydanticTool.model_validate(tool)
                if has_gateway and gateway is not None:
                    gateway_metadata = PydanticGateway.model_validate(gateway)
            else:
                tool_metadata = self._pydantic_tool_from_payload(tool_payload)
                if has_gateway and gateway_payload:
                    gateway_metadata = self._pydantic_gateway_from_payload(gateway_payload)

        tool_for_validation = tool if tool is not None else SimpleNamespace(output_schema=tool_output_schema, name=tool_name_computed)

        # ═══════════════════════════════════════════════════════════════════════════
        # A2A Agent Data Extraction (must happen before db.close())
        # Extract all A2A agent data to local variables so HTTP call can happen after db.close()
        # ═══════════════════════════════════════════════════════════════════════════
        a2a_agent_name: Optional[str] = None
        a2a_agent_endpoint_url: Optional[str] = None
        a2a_agent_type: Optional[str] = None
        a2a_agent_protocol_binding: Optional[str] = None
        a2a_agent_protocol_version: Optional[str] = None
        a2a_agent_auth_type: Optional[str] = None
        a2a_agent_auth_value: Optional[str] = None
        a2a_agent_auth_query_params: Optional[Dict[str, str]] = None
        a2a_agent_id_value: Optional[str] = None
        a2a_agent_oauth_config: Optional[Dict[str, Any]] = None
        a2a_agent_passthrough_headers: Optional[List[str]] = None

        if a2a_agent is not None:
            a2a_agent_id = a2a_agent.id

            # Extract all needed data to local variables before db.close()
            a2a_agent_name = a2a_agent.name
            a2a_agent_endpoint_url = a2a_agent.endpoint_url
            a2a_agent_type = a2a_agent.agent_type
            a2a_agent_protocol_binding = getattr(a2a_agent, "protocol_binding", None)
            a2a_agent_protocol_version = a2a_agent.protocol_version
            a2a_agent_auth_type = a2a_agent.auth_type
            a2a_agent_auth_value = a2a_agent.auth_value
            a2a_agent_auth_query_params = a2a_agent.auth_query_params
            a2a_agent_id_value = a2a_agent_id
            a2a_agent_oauth_config = getattr(a2a_agent, "oauth_config", None)
            a2a_agent_passthrough_headers = a2a_agent.passthrough_headers

        # ═══════════════════════════════════════════════════════════════════════════
        # CRITICAL: Release DB connection back to pool BEFORE making HTTP calls
        # This prevents connection pool exhaustion during slow upstream requests.
        # All needed data has been extracted to local variables above.
        # The session will be closed again by FastAPI's get_db() finally block (safe no-op).
        # ═══════════════════════════════════════════════════════════════════════════
        db.commit()  # End read-only transaction cleanly (commit not rollback to avoid inflating rollback stats)
        db.close()

        # Plugin hook: tool pre-invoke
        # Use existing context_table from previous hooks if available
        context_table = plugin_context_table

        # Reuse existing global_context from middleware or create new one
        # IMPORTANT: Use local variables (tool_gateway_id) instead of ORM object access
        # Derive tenant_id from the tool payload so by_tenant rate limiting
        # and other tenant-scoped plugin behaviour works on the fallback
        # path where middleware didn't run. Non-string values are ignored.
        payload_tenant_id = _extract_tenant_id_from_payload(_tool_team_id)

        if plugin_global_context:
            global_context = plugin_global_context
            _apply_tool_payload_to_global_context(global_context, tool_gateway_id, app_user_email, payload_tenant_id)
        else:
            # Create new context (fallback when middleware didn't run)
            # Use correlation ID from context if available, otherwise generate new one
            request_id = get_correlation_id() or uuid.uuid4().hex
            context_server_id = tool_gateway_id if tool_gateway_id and isinstance(tool_gateway_id, str) else "unknown"
            content_type = request_headers.get("content-type") if request_headers else None
            global_context = GlobalContext(request_id=request_id, server_id=context_server_id, tenant_id=payload_tenant_id, user=app_user_email, content_type=content_type)

        # Per-invocation accumulator for CPEX control-execution telemetry.
        # Declared here (before the try/with block) so it survives into the
        # exception handlers and the finally block for partial pre-deny telemetry.
        _ctl_acc = ControlTelemetryAccumulator()
        # Tracks which hook a PluginError propagated from so mark_plugin_error(hook=)
        # can report the correct enforcement point even when no records were appended.
        # Updated to "post" immediately before each post-hook invoke_hook call.
        _ctl_last_hook: str = "pre"

        def _emit_ctl_telemetry() -> None:
            """Flush CPEX control-execution telemetry for this invocation (best-effort).

            Thin wrapper that captures the invocation-local ``_ctl_acc``, ``name``,
            and identity fields so all five exit paths (normal return, PluginViolationError,
            PluginError, ToolTimeoutError, BaseException) call a single canonical site.
            Identity mapping is provisional — see issue #5785 follow-on for a dedicated
            agent-identity model:
              agent_id     = app_user_email ?? user_email  (authenticated caller email)
              binding_name = gateway_name ?? server_id     (closest proxy for binding context)
            """
            record_control_telemetry(
                trace_id=current_trace_id.get(),
                accumulator=_ctl_acc,
                tool_name=name,
                agent_id=app_user_email or user_email or "",
                binding_name=gateway_name or server_id or "",
            )

        start_time = time.monotonic()
        success = False
        cancelled = False
        # Every upstream path that observes a failure must set this before its next await,
        # or a later cancel records that failure as a cancellation.
        upstream_failed = False
        error_message = None
        tool_result: Optional[ToolResult] = None
        tool_team_scope = format_trace_team_scope(token_teams)

        # Get trace_id from context for database span creation
        trace_id = current_trace_id.get()
        db_span_id = None
        db_span_ended = False
        observability_service = ObservabilityService() if trace_id else None

        # Create database span for observability_spans table
        if trace_id and observability_service:
            try:
                # start_span creates its own independent session (issue #3883)
                db_span_id = observability_service.start_span(
                    trace_id=trace_id,
                    name="tool.invoke",
                    kind="client",
                    resource_type="tool",
                    resource_name=name,
                    resource_id=tool_id,
                    attributes={
                        "tool.name": name,
                        "tool.id": tool_id,
                        "tool.integration_type": tool_integration_type,
                        "tool.gateway_id": tool_gateway_id,
                        "arguments_count": len(arguments) if arguments else 0,
                        "has_headers": bool(request_headers),
                    },
                )
                logger.debug("✓ Created tool.invoke span: %s for tool: %s", db_span_id, name)
            except Exception as e:
                logger.warning("Failed to start observability span for tool invocation: %s", e)
                db_span_id = None

        # Create a trace span for OpenTelemetry export (Jaeger, Zipkin, etc.)
        span_attributes = {
            "tool.name": name,
            "tool.id": tool_id,
            "tool.integration_type": tool_integration_type,
            "tool.gateway_id": tool_gateway_id,
            "arguments_count": len(arguments) if arguments else 0,
            "has_headers": bool(request_headers),
            "user.email": user_email or app_user_email or "anonymous",
            "team.scope": tool_team_scope,
            "server_id": server_id,
        }
        if is_input_capture_enabled("tool.invoke"):
            span_attributes["langfuse.observation.input"] = serialize_trace_payload(arguments or {})

        with create_span("tool.invoke", span_attributes) as span:
            try:
                # Create a lightweight lookup child span so Langfuse shows the invoke breakdown.
                with create_child_span(
                    "tool.lookup",
                    {
                        "tool.name": name,
                        "tool.id": tool_id,
                        "tool.integration_type": tool_integration_type,
                    },
                ):
                    headers = tool_headers.copy()

                # B2: gateway grant type, used to decide whether upstream 401s should
                # trigger a single re-exchange-and-retry (REST and MCP branches below).
                gateway_grant_type = None
                if has_gateway and gateway_auth_type == "oauth" and isinstance(gateway_oauth_config, dict) and gateway_oauth_config:
                    gateway_grant_type = gateway_oauth_config.get("grant_type", "client_credentials")

                if tool_integration_type == "REST":
                    if tool_auth_type == "inherit":
                        headers.update(
                            await self._build_inherited_gateway_auth_headers(
                                has_gateway=has_gateway,
                                gateway_name=gateway_name,
                                gateway_auth_type=gateway_auth_type,
                                gateway_auth_value=gateway_auth_value,
                                gateway_oauth_config=gateway_oauth_config,
                                gateway_ca_cert=gateway_ca_cert,
                                gateway_client_cert=gateway_client_cert,
                                gateway_client_key=gateway_client_key,
                            )
                        )
                    # Handle OAuth authentication for REST tools
                    elif tool_auth_type == "oauth" and isinstance(tool_oauth_config, dict) and tool_oauth_config:
                        try:
                            # REST invoke path: gateway ORM object is still attached to the
                            # active session, so attribute access is safe here.
                            access_token = await self.oauth_manager.get_access_token(
                                tool_oauth_config,
                                ca_certificate=gateway.ca_certificate if gateway else None,
                                client_cert=gateway.client_cert if gateway else None,
                                client_key=gateway.client_key if gateway else None,
                            )
                            headers["Authorization"] = f"Bearer {access_token}"
                        except Exception as e:
                            logger.error("Failed to obtain OAuth access token for tool %s: %s", tool_name_computed, e)
                            raise ToolInvocationError(f"OAuth authentication failed: {unexpected_error_detail(e)}")
                    elif rest_sigv4_auth is None:
                        credentials = decode_auth(tool_auth_value) if tool_auth_value else {}
                        # Strip invisible Unicode format characters left over in a credential
                        # stored before this validation existed, so tool invocation self-heals
                        # without requiring a manual re-save.
                        credentials = {k: SecurityValidator.sanitize_credential_value(v) for k, v in credentials.items()}
                        # Filter out empty header names/values to avoid "Illegal header name" errors
                        filtered_credentials = {k: v for k, v in credentials.items() if k and v}
                        headers.update(filtered_credentials)

                    # Use cached passthrough headers (no DB query needed)
                    if request_headers:
                        # Pass the effective auth type so X-Upstream-Authorization cannot override
                        # a credential already set in headers for managed auth types.
                        if tool_auth_type == "inherit":
                            passthrough_auth_type = gateway_auth_type
                        else:
                            passthrough_auth_type = "sigv4" if rest_sigv4_auth is not None else tool_auth_type
                        headers = compute_passthrough_headers_cached(
                            request_headers,
                            headers,
                            passthrough_allowed,
                            gateway_auth_type=passthrough_auth_type,
                            gateway_passthrough_headers=None,  # REST tools don't use gateway auth here
                        )
                        # Read MCP-Session-Id from downstream client (MCP protocol header)
                        # and normalize to x-mcp-session-id for our internal session affinity logic
                        # The pool will strip this before sending to upstream
                        # Check both mcp-session-id (direct client) and x-mcp-session-id (forwarded requests)
                        request_headers_lower = {k.lower(): v for k, v in request_headers.items()}
                        mcp_session_id = request_headers_lower.get("mcp-session-id") or request_headers_lower.get("x-mcp-session-id")
                        if mcp_session_id:
                            headers["x-mcp-session-id"] = mcp_session_id

                            worker_id = str(os.getpid())
                            session_short = mcp_session_id[:8] if len(mcp_session_id) >= 8 else mcp_session_id
                            logger.debug("[AFFINITY] Worker %s | Session %s... | Tool: %s | Normalized MCP-Session-Id → x-mcp-session-id for pool affinity", worker_id, session_short, name)

                    # Inject identity propagation headers for REST tools
                    if global_context and global_context.user_context and (gateway_identity_propagation or {}).get("enabled") is not False:
                        try:
                            headers.update(
                                build_identity_headers(
                                    global_context.user_context,
                                    identity_propagation=gateway_identity_propagation if rest_gateway_credentials_allowed else None,
                                    audience=(gateway_id_str if rest_gateway_credentials_allowed else None) or tool_id,
                                )
                            )
                        except IdentitySigningError as signing_exc:
                            raise _identity_signing_failure(gateway_id_str or tool_id, signing_exc) from signing_exc

                    if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_PRE_INVOKE) and not skip_pre_invoke:
                        # Use pre-created Pydantic model from Phase 2 (no ORM access)
                        if tool_metadata:
                            global_context.metadata[TOOL_METADATA] = tool_metadata
                        pre_invoke_headers = HttpHeaderPayload(root=headers)
                        try:
                            pre_result, context_table = await plugin_manager.invoke_hook(
                                ToolHookType.TOOL_PRE_INVOKE,
                                payload=ToolPreInvokePayload(name=name, args=arguments, headers=pre_invoke_headers),
                                global_context=global_context,
                                local_contexts=context_table,  # Pass context from previous hooks
                                violations_as_exceptions=True,
                                extensions=build_request_extensions(),
                            )
                        except PluginViolationError as exc:
                            # Deliberate policy denial: mark so telemetry emits result.allowed=False.
                            # PluginError (outage) is not caught here — it propagates to the outer
                            # except PluginError handler without mark_denied(), keeping enforcement
                            # denials and plugin crashes distinguishable in downstream dashboards.
                            _ctl_acc.add_violation(exc, hook="pre")
                            raise
                        record_plugin_metrics(current_trace_id.get(), pre_result.metadata)
                        _ctl_acc.add(pre_result, hook="pre")
                        _log_tool_pre_invoke_result(name, arguments, pre_invoke_headers, pre_result)
                        if pre_result.modified_payload:
                            payload = pre_result.modified_payload
                            name = payload.name
                            arguments = payload.args
                            if payload.headers is not None:
                                headers = payload.headers.model_dump()

                    # Build the payload based on integration type
                    payload = arguments.copy()

                    final_url = _substitute_url_template(tool_url, payload)

                    # --- Extract query params from URL if query_mapping or header_mapping is used ---
                    # When mappings are present (not None/empty), we strip query params from URL and apply transformations.
                    # When mappings are absent (None/empty), preserve query params in URL for signed URLs.
                    query_params = {}
                    # Treat empty dict same as None (no mapping configured)
                    has_query_mapping = tool_query_mapping is not None and tool_query_mapping != {}
                    has_header_mapping = tool_header_mapping is not None and tool_header_mapping != {}

                    if has_query_mapping or has_header_mapping:
                        parsed = urlparse(final_url)
                        final_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                        query_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}

                        if tool_query_mapping:
                            # Only mapped payload keys (renamed) are kept, merged on top of URL query params.
                            # Unmapped payload keys are intentionally dropped (mapping acts as an allowlist).
                            payload = apply_mapping_into_target(payload, tool_query_mapping, query_params)
                            # Reject non-scalar values that would be inappropriate as query parameters.
                            for qk, qv in payload.items():
                                if isinstance(qv, (dict, list)):
                                    raise ToolInvocationError(f"Tool '{name}': query_mapping produced non-scalar value for parameter '{qk}'")

                        # Headers are mapped from the original arguments (not the path-param-reduced payload)
                        # to preserve all available data for header injection.
                        if tool_header_mapping:
                            _validate_header_mapping_targets(tool_header_mapping, name)
                            headers = apply_mapping_into_target(arguments.copy(), tool_header_mapping, headers)
                            # Reject header values containing CRLF or null bytes to prevent header injection.
                            for hdr_name, hdr_val in headers.items():
                                if isinstance(hdr_val, str) and _INVALID_HEADER_VALUE_CHARS.search(hdr_val):
                                    raise ToolInvocationError(f"Tool '{name}': header_mapping produced value with illegal characters for header '{hdr_name}'")

                    # Use the tool's request_type rather than defaulting to POST (using local variable)
                    method = tool_request_type.upper() if tool_request_type else "POST"
                    _url_query_params = query_params if not tool_query_mapping else None

                    # Detect body encoding from the final Content-Type header (after auth/plugin/mapping modifications).
                    # Supports application/x-www-form-urlencoded and multipart/form-data in addition to the default JSON.
                    _ct_base = next((v for k, v in headers.items() if k.lower() == "content-type"), "").lower().split(";")[0].strip()

                    # For non-GET form-urlencoded and multipart requests without mappings,
                    # extract URL query params so they are forwarded via params= (query string)
                    # rather than being silently embedded in the URL or lost.  GET has its own
                    # extraction below; JSON POST intentionally preserves query params in the URL
                    # for signed-URL support.
                    if method != "GET" and not has_query_mapping and not has_header_mapping and _ct_base in ("application/x-www-form-urlencoded", "multipart/form-data"):
                        parsed = urlparse(final_url)
                        if parsed.query:
                            final_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                            _url_query_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}

                    rest_request_extensions: dict[str, str] = {}
                    rest_http_client = self._http_client
                    pinned_rest_http_client: Optional[ResilientHttpClient] = None
                    try:
                        validated_target = await SecurityValidator.validate_url_for_connection_pinning(final_url, "Tool URL")
                    except ValueError as validation_error:
                        safe_url = sanitize_url_for_logging(final_url)
                        logger.warning(
                            "REST tool outbound URL validation failed for tool %s (%s), url=%s, correlation_id=%s: %s",
                            SecurityValidator.sanitize_log_message(tool_name_computed),
                            SecurityValidator.sanitize_log_message(tool_id),
                            safe_url,
                            get_correlation_id(),
                            SecurityValidator.sanitize_log_message(str(validation_error)),
                        )
                        raise ToolInvocationError("Outbound URL blocked by URL policy") from validation_error

                    resolved_ip = validated_target.get("resolved_ip")
                    original_hostname = validated_target.get("hostname")
                    original_authority = validated_target.get("original_authority")
                    if settings.ssrf_protection_enabled and not (resolved_ip and original_hostname and original_authority):
                        safe_url = sanitize_url_for_logging(final_url)
                        logger.warning(
                            "REST tool outbound URL validation did not return a pinned target for tool %s (%s), url=%s, correlation_id=%s",
                            SecurityValidator.sanitize_log_message(tool_name_computed),
                            SecurityValidator.sanitize_log_message(tool_id),
                            safe_url,
                            get_correlation_id(),
                        )
                        raise ToolInvocationError("Outbound URL blocked by URL policy")
                    if resolved_ip and original_hostname and original_authority:
                        final_url = pin_url_to_resolved_ip(final_url, resolved_ip)
                        headers = {hk: hv for hk, hv in headers.items() if hk.lower() != "host"}
                        headers["Host"] = original_authority
                        rest_request_extensions["sni_hostname"] = original_hostname
                    if (resolved_ip and original_hostname and original_authority) or rest_sigv4_auth is not None:
                        # Pinned and SigV4 calls never use the shared client; the signer belongs to this invocation.
                        pinned_rest_http_client = _build_pinned_rest_http_client(auth=rest_sigv4_auth) if rest_sigv4_auth is not None else _build_pinned_rest_http_client()
                        rest_http_client = pinned_rest_http_client

                    with create_child_span("tool.gateway_call", {"tool.name": name, "tool.id": tool_id, "tool.integration_type": "REST"}):
                        rest_start_time = time.time()

                        async def _send(call_headers: dict) -> Any:
                            """Issue the REST upstream call with the given headers (B2 retry hook)."""
                            request_options = {"headers": call_headers}
                            if rest_request_extensions:
                                request_options["extensions"] = rest_request_extensions
                            if method == "GET":
                                return await asyncio.wait_for(
                                    rest_http_client.get(final_url, params=payload, **request_options),
                                    timeout=effective_timeout,
                                )
                            if _ct_base == "application/x-www-form-urlencoded":
                                # NOTE: Intentional asymmetry with the JSON/default path below.
                                # Form-encoded bodies use params= to keep URL query params on the
                                # query string (semantically correct for form encoding), whereas
                                # the JSON path merges them into the body via payload.update() for
                                # backward compatibility and signed-URL support.
                                form_payload = {k: self._form_value_to_str(v) for k, v in payload.items()}
                                return await asyncio.wait_for(
                                    rest_http_client.request(
                                        method,
                                        final_url,
                                        data=form_payload,
                                        params=_url_query_params,
                                        **request_options,
                                    ),
                                    timeout=effective_timeout,
                                )
                            if _ct_base == "multipart/form-data":
                                # Strip Content-Type so httpx can set it with the correct boundary parameter.
                                # URL query params forwarded via params= (same asymmetry as form-urlencoded above).
                                headers_mp = {k: v for k, v in call_headers.items() if k.lower() != "content-type"}
                                multipart_request_options = {"headers": headers_mp}
                                if rest_request_extensions:
                                    multipart_request_options["extensions"] = rest_request_extensions
                                files_payload = {k: (None, self._form_value_to_str(v)) for k, v in payload.items()}
                                return await asyncio.wait_for(
                                    rest_http_client.request(
                                        method,
                                        final_url,
                                        files=files_payload,
                                        params=_url_query_params,
                                        **multipart_request_options,
                                    ),
                                    timeout=effective_timeout,
                                )
                            # For POST/PUT/PATCH/DELETE (JSON body, default path)
                            return await asyncio.wait_for(
                                rest_http_client.request(method, final_url, json=payload, **request_options),
                                timeout=effective_timeout,
                            )

                        try:
                            if method == "GET":
                                # For GET: Extract and merge URL query params with input arguments
                                if not has_query_mapping and not has_header_mapping:
                                    # When no mappings (None or empty), extract query params from URL
                                    parsed = urlparse(final_url)
                                    final_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                                    query_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}

                                    conflicts = set(payload.keys()) & set(query_params.keys())
                                    if conflicts:
                                        logger.warning(
                                            "REST tool GET request has conflicting parameters between URL and input arguments. URL query params will take precedence for: %s. Tool: %s",
                                            ", ".join(sorted(conflicts)),
                                            name,
                                        )

                                payload.update(query_params)
                            elif has_query_mapping or has_header_mapping:
                                # When mappings are used (not None/empty), query params were already extracted and mapped
                                # Merge them into the JSON body for backward compatibility with mapped tools
                                payload.update(query_params)
                            # else: No mappings (None or empty) - preserve query params in URL for signed URL support
                            # (Azure SAS, AWS presigned URLs, webhook signatures, etc.)

                            try:
                                if rest_sigv4_auth is not None:
                                    response = await asyncio.wait_for(self._send_with_resign_retry(_send, headers, tool_id), timeout=effective_timeout)
                                else:
                                    response = await self._send_with_token_exchange_retry(
                                        _send,
                                        headers,
                                        gateway_oauth_config if (rest_gateway_credentials_allowed and gateway_grant_type == "token-exchange") else None,
                                        gateway_id_str,
                                        gateway_name,
                                        app_user_email,
                                        request_headers or {},
                                        ca_certificate=gateway_ca_cert,
                                        client_cert=gateway_client_cert,
                                        client_key=gateway_client_key,
                                    )
                            finally:
                                if pinned_rest_http_client is not None:
                                    await pinned_rest_http_client.aclose()
                        except (asyncio.TimeoutError, httpx.TimeoutException):
                            upstream_failed = True
                            rest_elapsed_ms = (time.time() - rest_start_time) * 1000
                            structured_logger.log(
                                level="WARNING",
                                message=f"REST tool invocation timed out: {tool_name_computed}",
                                component="tool_service",
                                correlation_id=get_correlation_id(),
                                duration_ms=rest_elapsed_ms,
                                metadata={"event": "tool_timeout", "tool_name": tool_name_computed, "timeout_seconds": effective_timeout},
                            )

                            # Manually trigger circuit breaker (or other plugins) on timeout
                            try:
                                # First-Party
                                from mcpgateway.services.metrics import tool_timeout_counter  # pylint: disable=import-outside-toplevel

                                tool_timeout_counter.labels(tool_name=name).inc()
                            except Exception as exc:
                                logger.debug(
                                    "Failed to increment tool_timeout_counter for %s: %s",
                                    name,
                                    exc,
                                    exc_info=True,
                                )
                            if plugin_manager:
                                await self._run_timeout_post_invoke(name, effective_timeout, global_context, context_table, plugin_manager, ctl_acc=_ctl_acc)

                            raise ToolTimeoutError(f"Tool invocation timed out after {effective_timeout}s")
                        try:
                            response.raise_for_status()
                        except httpx.HTTPStatusError:
                            # Non-2xx response — parse body (may be HTML, plain text, XML, etc.)
                            try:
                                result = response.json()
                                # JSON parsed successfully - format as error message
                                if isinstance(result, dict) and "error" in result:
                                    error_val = result["error"]
                                else:
                                    error_val = f"HTTP {response.status_code}: {response.text[: settings.rest_response_text_max_length]}"
                                # A non-string "error" value is serialized fresh here and was never
                                # bounded by _handle_json_parse_error, so bound it to the same limit.
                                serialized_error = error_val if isinstance(error_val, str) else orjson.dumps(error_val).decode()[: settings.rest_response_text_max_length]
                                content = [TextContent(type="text", text=serialized_error)]
                            except (json.JSONDecodeError, orjson.JSONDecodeError, UnicodeDecodeError, AttributeError) as e:
                                # JSON parse failed - get error TextContent from handler
                                error_content = _handle_json_parse_error(response, e, is_error_response=True)
                                # Prefix the parse-error text with the HTTP status
                                first_text = error_content[0].text if error_content else ""
                                content = [TextContent(type="text", text=f"HTTP {response.status_code}: {first_text}")]

                            tool_result = ToolResult(
                                content=content,
                                is_error=True,
                                structured_content={"status_code": response.status_code},
                            )
                            # Don't mark as successful — success remains False

                        # Handle 204 No Content responses that have no body
                        if tool_result is not None and tool_result.is_error:
                            pass  # Already handled by HTTPStatusError above
                        elif response.status_code == 204:
                            tool_result = ToolResult(content=[TextContent(type="text", text="Request completed successfully (No Content)")])
                            success = True
                        elif response.status_code not in [200, 201, 202, 206]:
                            # Non-standard 2xx codes (203, 205, 207, etc.) treated as errors
                            try:
                                result = response.json()
                                # JSON parsed successfully - extract error message
                                error_val = result["error"] if isinstance(result, dict) and "error" in result else "Tool error encountered"
                                serialized_error = error_val if isinstance(error_val, str) else orjson.dumps(error_val).decode()[: settings.rest_response_text_max_length]
                                content = [TextContent(type="text", text=serialized_error)]
                            except (json.JSONDecodeError, orjson.JSONDecodeError, UnicodeDecodeError, AttributeError) as e:
                                # JSON parse failed - get error TextContent from handler
                                content = _handle_json_parse_error(response, e, is_error_response=True)

                            tool_result = ToolResult(
                                content=content,
                                is_error=True,
                            )
                            # Don't mark as successful for error responses - success remains False
                        else:
                            parse_error = None
                            try:
                                result = response.json()
                            except (json.JSONDecodeError, orjson.JSONDecodeError, UnicodeDecodeError, AttributeError) as e:
                                parse_error = _handle_json_parse_error(response, e, is_error_response=False)
                                # Without an outputSchema, a non-JSON body is still a valid result.
                                # Pass the truncated raw text through as the tool output.
                                result = {"response_text": response.text[: settings.rest_response_text_max_length]} if response.text else {"error": "Empty response body"}
                            if parse_error is not None and tool_output_schema:
                                # A non-JSON body cannot satisfy outputSchema, so report the parse error.
                                # Skip the filter here: TextContent is not JSON-serializable.
                                tool_result = ToolResult(content=parse_error, is_error=True)
                            else:
                                logger.debug("REST API tool response: %s", result)
                                try:
                                    filtered_response = await asyncio.to_thread(apply_response_filter, result, tool_jsonpath_filter)
                                except ResponseFilterError as exc:
                                    tool_result = ToolResult(content=_filter_error_content(exc, name), is_error=True)
                                    success = False
                                else:
                                    tool_result = self._coerce_to_tool_result(filtered_response)
                            # If output schema is present, validate and attach structured content.
                            # The validator skips for isError=true (per #4202) and, on validation
                            # failure, mutates tool_result in place with is_error=True, so the
                            # single post-validation read below covers all cases uniformly.
                            #
                            # Offloaded to a thread: _extract_and_validate_structured_content is
                            # entirely synchronous, and a regex-bearing output_schema blocks on
                            # SandboxPool.submit().result() inside it. Running it directly here
                            # would hold the event loop for the sandbox's timeout budget instead
                            # of returning to it immediately -- the method itself is unchanged.
                            if tool_output_schema:
                                await asyncio.to_thread(self._extract_and_validate_structured_content, tool_for_validation, tool_result)
                            # ``success`` must reflect both upstream ``isError`` *and* any
                            # validator-imposed error state. Previously this path set
                            # ``success = bool(valid)``, which clobbered an upstream
                            # ``is_error=True`` back to ``success=True`` because the
                            # validator skips (returns True) for error responses.
                            success = not getattr(tool_result, "is_error", False)
                elif tool_integration_type == "MCP":
                    transport = tool_request_type.lower() if tool_request_type else "sse"

                    # Tracks whether we entered the OAuth authorization_code "no DB token" branch.
                    # When True, the auth requirement is deferred to AFTER tool_pre_invoke hooks
                    # run so plugins (e.g. Vault) can inject auth. The deny-path check below the
                    # plugin invocation enforces the requirement locally with an actionable error.
                    oauth_authcode_no_db_token = False

                    # Handle OAuth authentication for the gateway (using local variables)
                    # NOTE: Use has_gateway instead of gateway to avoid accessing detached ORM object
                    # gateway_grant_type was already computed above (shared with the REST branch for B2).
                    if has_gateway and gateway_auth_type == "oauth" and isinstance(gateway_oauth_config, dict) and gateway_oauth_config:
                        grant_type = gateway_oauth_config.get("grant_type", "client_credentials")

                        if grant_type == "authorization_code":
                            # For Authorization Code flow, try to get stored tokens
                            # NOTE: Use fresh_db_session() since the original db was closed
                            try:
                                # First-Party
                                from mcpgateway.services.token_storage_service import TokenStorageService  # pylint: disable=import-outside-toplevel

                                # Get user-specific OAuth token
                                if not app_user_email:
                                    raise ToolInvocationError(f"User authentication required for OAuth-protected gateway '{gateway_name}'. Please ensure you are authenticated.")

                                with fresh_db_session() as token_db:
                                    # First-Party
                                    from mcpgateway.services.token_storage_service import build_token_user_context, TokenStorageService  # pylint: disable=import-outside-toplevel

                                    # build_token_user_context uses token_teams as-is (JWT sole authority)
                                    # and only queries DB for the non-scoped is_admin flag.
                                    token_storage_context = build_token_user_context(token_db, app_user_email, token_teams, jwt_teams_claim)
                                    token_storage = TokenStorageService(token_db, user_context=token_storage_context)
                                    access_token = await token_storage.get_user_token(gateway_id_str, app_user_email)

                                if access_token:
                                    headers = {"Authorization": f"Bearer {access_token}"}
                                else:
                                    # No DB-stored OAuth token. Defer the auth requirement to after
                                    # tool_pre_invoke hooks run so plugins (e.g. Vault) can inject
                                    # auth headers. The post-hook check below enforces the requirement
                                    # locally with an actionable error if no plugin provides auth.
                                    oauth_authcode_no_db_token = True
                                    headers = {}
                                    logger.info(
                                        "OAuth authorization_code gateway '%s' invoked without DB-stored token; deferring auth check to allow plugin injection",
                                        gateway_name,
                                        extra={"gateway_id": gateway_id_str, "user": app_user_email or "<unknown>"},
                                    )
                            except Exception as e:
                                logger.error("Failed to obtain stored OAuth token for gateway %s: %s", gateway_name, e)
                                raise ToolInvocationError(f"OAuth token retrieval failed for gateway: {unexpected_error_detail(e)}")
                        elif grant_type == "token-exchange":
                            headers = await self._resolve_token_exchange_header(
                                gateway_oauth_config,
                                gateway_id_str,
                                gateway_name,
                                app_user_email,
                                request_headers,
                                ca_certificate=gateway_ca_cert,
                                client_cert=gateway_client_cert,
                                client_key=gateway_client_key,
                            )
                        else:
                            # For Client Credentials flow, get token directly (no DB needed)
                            try:
                                access_token = await self.oauth_manager.get_access_token(
                                    gateway_oauth_config, ca_certificate=gateway_ca_cert, client_cert=gateway_client_cert, client_key=gateway_client_key
                                )
                                headers = {"Authorization": f"Bearer {access_token}"}
                            except Exception as e:
                                logger.error("Failed to obtain OAuth access token for gateway %s: %s", gateway_name, e)
                                raise ToolInvocationError(f"OAuth authentication failed for gateway: {unexpected_error_detail(e)}")
                    else:
                        # Non-OAuth: per-user Vault creds FIRST, then gateway-wide static auth.
                        try:
                            vault_headers = await self._resolve_vault_auth_headers(app_user_email, token_teams, gateway_id_str, gateway_name, jwt_teams_claim)
                        except (VaultConnectionError, VaultAuthError) as vault_err:
                            # Vault is down or auth failed — surface a clear error rather than
                            # falling back to shared credentials (CWE-284 credential isolation).
                            logger.warning(
                                "Vault unavailable for gateway '%s': %s — failing closed",
                                SecurityValidator.sanitize_log_message(gateway_name),
                                SecurityValidator.sanitize_log_message(str(vault_err)),
                            )
                            raise ToolInvocationError(f"Credential storage unavailable for gateway '{gateway_name}'. Tool invocation refused to protect per-user credential isolation.") from vault_err
                        headers = vault_headers or (decode_auth(gateway_auth_value) if gateway_auth_value else {})
                        # Strip invisible Unicode format characters left over in a credential
                        # stored before this validation existed, so tool invocation self-heals
                        # without requiring a manual re-save.
                        headers = {k: SecurityValidator.sanitize_credential_value(v) for k, v in headers.items()}

                    # Use cached passthrough headers (no DB query needed)
                    if request_headers:
                        if gateway_passthrough is None and not settings.enable_sensitive_header_passthrough:
                            passthrough_allowed = [name for name in passthrough_allowed if not is_tool_credential_header_name(name)]
                        # B3: when the gateway uses token-exchange, the exchanged Authorization header
                        # must win over any inbound user JWT that the passthrough config would otherwise
                        # forward verbatim.
                        effective_passthrough_allowed = self._sanitize_passthrough_for_token_exchange(passthrough_allowed, gateway_grant_type)
                        effective_gateway_passthrough = self._sanitize_passthrough_for_token_exchange(gateway_passthrough, gateway_grant_type)
                        headers = compute_passthrough_headers_cached(
                            without_gateway_auth_cookies(request_headers),
                            headers,
                            effective_passthrough_allowed,
                            gateway_auth_type=gateway_auth_type,
                            gateway_passthrough_headers=effective_gateway_passthrough,
                            is_token_exchange=(gateway_grant_type == "token-exchange"),
                        )
                        # Read MCP-Session-Id from downstream client (MCP protocol header)
                        # and normalize to x-mcp-session-id for our internal session affinity logic
                        # The pool will strip this before sending to upstream
                        # Check both mcp-session-id (direct client) and x-mcp-session-id (forwarded requests)
                        request_headers_lower = {k.lower(): v for k, v in request_headers.items()}
                        mcp_session_id = request_headers_lower.get("mcp-session-id") or request_headers_lower.get("x-mcp-session-id")
                        if mcp_session_id:
                            headers["x-mcp-session-id"] = mcp_session_id

                            worker_id = str(os.getpid())
                            session_short = mcp_session_id[:8] if len(mcp_session_id) >= 8 else mcp_session_id
                            logger.debug(
                                "[AFFINITY] Worker %s | Session %s... | Tool: %s | Normalized MCP-Session-Id → x-mcp-session-id for pool affinity (MCP transport)", worker_id, session_short, name
                            )

                    # Inject identity propagation headers and meta for MCP tools
                    if global_context and global_context.user_context:
                        try:
                            headers.update(build_identity_headers(global_context.user_context, identity_propagation=gateway_identity_propagation, audience=gateway_id_str))
                            meta_data = build_identity_meta(global_context.user_context, meta_data, identity_propagation=gateway_identity_propagation, audience=gateway_id_str)
                        except IdentitySigningError as signing_exc:
                            raise _identity_signing_failure(gateway_id_str, signing_exc) from signing_exc

                    # mTLS client cert/key: resolve from payload, then override with runtime gateway if available
                    client_cert_from_payload = gateway_payload.get("client_cert") if has_gateway else None
                    client_key_from_payload = gateway_payload.get("client_key") if has_gateway else None

                    # Resolve client cert/key: payload values take precedence, runtime values override if present
                    gateway_client_cert = client_cert_from_payload
                    gateway_client_key = client_key_from_payload
                    if has_gateway and gateway is not None:
                        runtime_gateway_client_cert = getattr(gateway, "client_cert", None)
                        runtime_gateway_client_key = getattr(gateway, "client_key", None)
                        if runtime_gateway_client_cert:
                            gateway_client_cert = runtime_gateway_client_cert
                        if runtime_gateway_client_key:
                            gateway_client_key = runtime_gateway_client_key

                    # Decrypt client_key if stored encrypted
                    if gateway_client_key:
                        try:
                            # First-Party
                            from mcpgateway.services.encryption_service import get_encryption_service  # pylint: disable=import-outside-toplevel

                            _enc = get_encryption_service(settings.auth_encryption_secret)
                            gateway_client_key = _enc.decrypt_secret_or_plaintext(gateway_client_key)
                        except Exception as _dec_exc:
                            logger.debug("client_key decryption skipped, using as-is: %s", _dec_exc)

                    # Capture mTLS client cert/key values for passing to nested function
                    _client_cert_value = gateway_client_cert
                    _client_key_value = gateway_client_key

                    if gateway_url is None:
                        raise ToolInvocationError("Outbound URL blocked by URL policy")
                    try:
                        pinned_target = await resolve_pinned_target(gateway_url, "Tool URL")
                    except ValueError as pin_exc:
                        raise ToolInvocationError("Outbound URL blocked by URL policy") from pin_exc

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

                        Raises:
                            Exception: If CA certificate signature is invalid
                        """
                        # Use captured client cert/key values from closure
                        client_cert_value = _client_cert_value
                        client_key_value = _client_key_value
                        # Use local variables instead of ORM objects (captured from outer scope)
                        valid = False
                        if gateway_ca_cert:
                            if settings.enable_ed25519_signing:
                                public_key_pem = settings.ed25519_public_key
                                valid = validate_signature(gateway_ca_cert.encode(), gateway_ca_cert_sig, public_key_pem)
                            else:
                                valid = True
                        # First-Party
                        from mcpgateway.services.http_client_service import get_default_verify, get_httpx2_timeout  # pylint: disable=import-outside-toplevel

                        ctx = build_client_ssl_context(
                            gateway_url,
                            gateway_ca_cert,
                            client_cert=client_cert_value,
                            client_key=client_key_value,
                            ca_signature_valid=valid,
                        )

                        # Use effective_timeout for read operations if not explicitly overridden by caller
                        # This ensures the underlying client waits at least as long as the tool configuration requires
                        factory_timeout = timeout if timeout else get_httpx2_timeout(read_timeout=effective_timeout)

                        return httpx2.AsyncClient(
                            follow_redirects=False,
                            headers=headers,
                            timeout=factory_timeout,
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

                    async def invoke_mcp_transport(server_url: str, headers: Dict[str, str], transport_type: TransportType, correlation_id: Optional[str]) -> Any:
                        """Invoke one MCP call with connection reuse and isolated trace metadata.

                        Args:
                            server_url: Upstream transport endpoint.
                            headers: Prepared authentication and passthrough headers.
                            transport_type: Upstream MCP transport.
                            correlation_id: Current request correlation ID.

                        Returns:
                            The upstream tool result.
                        """
                        attributes = {
                            "mcp.tool.name": tool_name_original,
                            "contextforge.tool.id": tool_id,
                            "contextforge.gateway_id": tool_gateway_id,
                            "contextforge.runtime": "python",
                            "contextforge.transport": transport_type.value,
                            "network.protocol.name": "mcp",
                            "server.address": urlparse(server_url).hostname,
                            "server.port": urlparse(server_url).port,
                            "url.path": urlparse(server_url).path or "/",
                            "url.full": sanitize_url_for_logging(server_url, gateway_auth_query_params_decrypted),
                        }
                        downstream_session_id = _downstream_session_id_from_request()
                        registry = None
                        if downstream_session_id and gateway_id_str:
                            try:
                                registry = get_upstream_session_registry()
                            except RegistryNotInitializedError:
                                pass

                        session_info = UpstreamSessionInfo()
                        with create_span("mcp.client.call", attributes) as call_span:
                            try:
                                if registry is not None and downstream_session_id and gateway_id_str:
                                    connection = registry.acquire(
                                        downstream_session_id=downstream_session_id,
                                        gateway_id=gateway_id_str,
                                        url=server_url,
                                        headers=headers,
                                        transport_type=transport_type,
                                        httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, gateway_sigv4_auth),
                                    )
                                    request_headers = None
                                else:
                                    request_headers = inject_trace_context_headers(headers)
                                    if correlation_id:
                                        request_headers["X-Correlation-ID"] = correlation_id
                                    connection = mcp_proxy_client(
                                        url=server_url,
                                        headers=request_headers,
                                        timeout=effective_timeout,
                                        httpx_client_factory=with_sigv4_auth(get_httpx_client_factory, gateway_sigv4_auth),
                                        pinned_target=pinned_target,
                                        transport="sse" if transport_type is TransportType.SSE else "streamablehttp",
                                        session_info=session_info,
                                    )
                                async with connection as upstream:
                                    if registry is not None:
                                        session_info.session_id = getattr(upstream, "upstream_session_id", None)
                                    session_info.annotate(span, call_span)
                                    with create_span("mcp.client.request", attributes) as request_span:
                                        try:
                                            carrier = inject_trace_context_headers({}) if registry is not None else request_headers
                                            request_meta = _upstream_call_meta(meta_data, carrier or {})
                                            with anyio.fail_after(effective_timeout):
                                                result = await _call_upstream_tool(
                                                    upstream.session,
                                                    tool_name_original,
                                                    arguments,
                                                    input_schema=tool_payload.get("input_schema"),
                                                    meta=request_meta,
                                                    progress_callback=progress_callback,
                                                    input_responses=input_responses,
                                                    request_state=request_state,
                                                )
                                            if isinstance(result, types.InputRequiredResult):
                                                if allow_input_required:
                                                    raise ToolInputRequired(result)
                                                raise ToolInvocationError("Elicitation not supported")
                                            failed = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
                                            set_span_attribute(request_span, "upstream.response.success", not failed)
                                            if failed:
                                                for operation_span in (span, call_span, request_span):
                                                    set_span_error(operation_span, "Upstream tool returned an error")
                                        finally:
                                            if registry is not None:
                                                session_info.session_id = getattr(upstream, "upstream_session_id", None)
                                            session_info.annotate(span, call_span, request_span)
                                    with create_span("mcp.client.response", {**attributes, "upstream.response.success": not failed}) as response_span:
                                        session_info.annotate(response_span)
                                        if failed:
                                            set_span_error(response_span, "Upstream tool returned an error")
                                    return result
                            except Exception:
                                set_span_error(span, "Upstream MCP call failed")
                                raise
                            finally:
                                session_info.annotate(span, call_span)

                    async def connect_to_sse_server(server_url: str, headers: dict = headers):
                        """Connect to an MCP server running with SSE transport.

                        Args:
                            server_url: MCP Server SSE URL
                            headers: HTTP headers to include in the request

                        Returns:
                            CallToolResult: Result of tool call. Returns ``isError=True`` on
                            timeouts, connection errors, and communication failures instead of
                            raising, so the MCP protocol ``content`` contract is always satisfied.

                        Raises:
                            asyncio.CancelledError: Propagated without wrapping.
                            SystemExit, GeneratorExit, KeyboardInterrupt: Propagated without wrapping.

                        """
                        nonlocal upstream_failed
                        # Get correlation ID for distributed tracing
                        correlation_id = get_correlation_id()

                        # Log MCP call start (using local variables)
                        # Sanitize server_url to redact sensitive query params from logs
                        server_url_sanitized = sanitize_url_for_logging(server_url, gateway_auth_query_params_decrypted)
                        mcp_start_time = time.time()
                        structured_logger.log(
                            level="INFO",
                            message=f"MCP tool call started: {tool_name_original}",
                            component="tool_service",
                            correlation_id=correlation_id,
                            metadata={"event": "mcp_call_started", "tool_name": tool_name_original, "tool_id": tool_id, "server_url": server_url_sanitized, "transport": "sse"},
                        )

                        try:
                            tool_call_result = await invoke_mcp_transport(server_url, headers, TransportType.SSE, correlation_id)

                            # Log successful MCP call
                            mcp_duration_ms = (time.time() - mcp_start_time) * 1000
                            structured_logger.log(
                                level="INFO",
                                message=f"MCP tool call completed: {tool_name_original}",
                                component="tool_service",
                                correlation_id=correlation_id,
                                duration_ms=mcp_duration_ms,
                                metadata={"event": "mcp_call_completed", "tool_name": tool_name_original, "tool_id": tool_id, "transport": "sse", "success": True},
                            )

                            return tool_call_result
                        except (asyncio.TimeoutError, httpx.TimeoutException):
                            upstream_failed = True
                            # Handle timeout specifically - log and return MCP-compliant error
                            mcp_duration_ms = (time.time() - mcp_start_time) * 1000
                            structured_logger.log(
                                level="WARNING",
                                message=f"MCP SSE tool invocation timed out: {tool_name_original}",
                                component="tool_service",
                                correlation_id=correlation_id,
                                duration_ms=mcp_duration_ms,
                                metadata={"event": "tool_timeout", "tool_name": tool_name_original, "tool_id": tool_id, "transport": "sse", "timeout_seconds": effective_timeout},
                            )

                            # Manually trigger circuit breaker (or other plugins) on timeout
                            try:
                                # First-Party
                                from mcpgateway.services.metrics import tool_timeout_counter  # pylint: disable=import-outside-toplevel

                                tool_timeout_counter.labels(tool_name=name).inc()
                            except Exception as exc:
                                logger.debug(
                                    "Failed to increment tool_timeout_counter for %s: %s",
                                    name,
                                    exc,
                                    exc_info=True,
                                )

                            if plugin_manager:
                                await self._run_timeout_post_invoke(name, effective_timeout, global_context, context_table, plugin_manager, ctl_acc=_ctl_acc)

                            # Raise ToolTimeoutError so the outer handler at the invoke_tool level
                            # fires TOOL_POST_INVOKE exactly once.  Using return here would fall
                            # through into the post-process block and fire it a second time.
                            # _run_timeout_post_invoke already raised if retry_delay_ms > 0, so
                            # this raise carries no retry signal (retry_delay_ms=0).
                            raise ToolTimeoutError(f"Tool invocation timed out after {effective_timeout}s")
                        except asyncio.CancelledError:
                            # Cancellation must propagate; do not wrap it as a tool failure.
                            raise
                        except ToolInputRequired:
                            # 2026 MRTR control flow, not a failure - let the transport handle it.
                            raise
                        except (SystemExit, GeneratorExit, KeyboardInterrupt):
                            # Process-control signals must propagate; they are not tool failures.
                            # Mirrors the CancelledError guard above — see PR #3202 review B7.
                            raise
                        except BaseException as e:
                            # Extract root cause from ExceptionGroup (Python 3.11+)
                            # MCP SDK uses TaskGroup which wraps exceptions in ExceptionGroup
                            root_cause = e
                            if isinstance(e, BaseExceptionGroup):
                                while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:
                                    root_cause = root_cause.exceptions[0]
                            if isinstance(root_cause, ToolInputRequired):
                                # 2026 MRTR control flow arrived wrapped in a task-group ExceptionGroup.
                                raise root_cause
                            # Log failed MCP call (using local variables)
                            mcp_duration_ms = (time.time() - mcp_start_time) * 1000
                            # Sanitize error message to prevent URL secrets from leaking in logs
                            sanitized_error = sanitize_exception_message(str(root_cause), gateway_auth_query_params_decrypted)
                            structured_logger.log(
                                level="ERROR",
                                message=f"MCP tool call failed: {tool_name_original}",
                                component="tool_service",
                                correlation_id=correlation_id,
                                duration_ms=mcp_duration_ms,
                                error_details={"error_type": type(root_cause).__name__, "error_message": sanitized_error},
                                metadata={"event": "mcp_call_failed", "tool_name": tool_name_original, "tool_id": tool_id, "transport": "sse"},
                            )
                            # Include HTTP status code in structured_content so the retry plugin can
                            # honour retry_on_status (e.g. 429, 503) on this transport.
                            exc_structured: Optional[Dict[str, Any]] = None
                            if isinstance(root_cause, httpx.HTTPStatusError):
                                exc_structured = {"status_code": root_cause.response.status_code}
                            # A JSON-RPC error keeps the same isError shape; its code is reported in _meta.
                            error_code = root_cause.code if isinstance(root_cause, MCPError) else None
                            return self._make_mcp_tool_error(sanitized_error, structured_content=exc_structured, error_code=error_code)

                    async def connect_to_streamablehttp_server(server_url: str, headers: dict = headers):
                        """Connect to an MCP server running with Streamable HTTP transport.

                        Args:
                            server_url: MCP Server URL
                            headers: HTTP headers to include in the request

                        Returns:
                            CallToolResult: Result of tool call. Returns ``isError=True`` on
                            timeouts, connection errors, and communication failures instead of
                            raising, so the MCP protocol ``content`` contract is always satisfied.

                        Raises:
                            asyncio.CancelledError: Propagated without wrapping.
                            SystemExit, GeneratorExit, KeyboardInterrupt: Propagated without wrapping.

                        """
                        nonlocal upstream_failed
                        # Get correlation ID for distributed tracing
                        correlation_id = get_correlation_id()

                        # Log MCP call start (using local variables)
                        # Sanitize server_url to redact sensitive query params from logs
                        server_url_sanitized = sanitize_url_for_logging(server_url, gateway_auth_query_params_decrypted)
                        mcp_start_time = time.time()
                        structured_logger.log(
                            level="INFO",
                            message=f"MCP tool call started: {tool_name_original}",
                            component="tool_service",
                            correlation_id=correlation_id,
                            metadata={"event": "mcp_call_started", "tool_name": tool_name_original, "tool_id": tool_id, "server_url": server_url_sanitized, "transport": "streamablehttp"},
                        )

                        try:
                            tool_call_result = await invoke_mcp_transport(server_url, headers, TransportType.STREAMABLE_HTTP, correlation_id)

                            # Log successful MCP call
                            mcp_duration_ms = (time.time() - mcp_start_time) * 1000
                            structured_logger.log(
                                level="INFO",
                                message=f"MCP tool call completed: {tool_name_original}",
                                component="tool_service",
                                correlation_id=correlation_id,
                                duration_ms=mcp_duration_ms,
                                metadata={"event": "mcp_call_completed", "tool_name": tool_name_original, "tool_id": tool_id, "transport": "streamablehttp", "success": True},
                            )

                            return tool_call_result
                        except (asyncio.TimeoutError, httpx.TimeoutException):
                            upstream_failed = True
                            # Handle timeout specifically - log and return MCP-compliant error
                            mcp_duration_ms = (time.time() - mcp_start_time) * 1000
                            structured_logger.log(
                                level="WARNING",
                                message=f"MCP StreamableHTTP tool invocation timed out: {tool_name_original}",
                                component="tool_service",
                                correlation_id=correlation_id,
                                duration_ms=mcp_duration_ms,
                                metadata={"event": "tool_timeout", "tool_name": tool_name_original, "tool_id": tool_id, "transport": "streamablehttp", "timeout_seconds": effective_timeout},
                            )

                            # Manually trigger circuit breaker (or other plugins) on timeout
                            try:
                                # First-Party
                                from mcpgateway.services.metrics import tool_timeout_counter  # pylint: disable=import-outside-toplevel

                                tool_timeout_counter.labels(tool_name=name).inc()
                            except Exception as exc:
                                logger.debug(
                                    "Failed to increment tool_timeout_counter for %s: %s",
                                    name,
                                    exc,
                                    exc_info=True,
                                )

                            if plugin_manager:
                                await self._run_timeout_post_invoke(name, effective_timeout, global_context, context_table, plugin_manager, ctl_acc=_ctl_acc)

                            # Raise ToolTimeoutError so the outer handler at the invoke_tool level
                            # fires TOOL_POST_INVOKE exactly once.  Using return here would fall
                            # through into the post-process block and fire it a second time.
                            # _run_timeout_post_invoke already raised if retry_delay_ms > 0, so
                            # this raise carries no retry signal (retry_delay_ms=0).
                            raise ToolTimeoutError(f"Tool invocation timed out after {effective_timeout}s")
                        except asyncio.CancelledError:
                            # Cancellation must propagate; do not wrap it as a tool failure.
                            raise
                        except ToolInputRequired:
                            # 2026 MRTR control flow, not a failure - let the transport handle it.
                            raise
                        except (SystemExit, GeneratorExit, KeyboardInterrupt):
                            # Process-control signals must propagate; they are not tool failures.
                            # Mirrors the CancelledError guard above — see PR #3202 review B7.
                            raise
                        except BaseException as e:
                            # Extract root cause from ExceptionGroup (Python 3.11+)
                            # MCP SDK uses TaskGroup which wraps exceptions in ExceptionGroup
                            root_cause = e
                            if isinstance(e, BaseExceptionGroup):
                                while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:
                                    root_cause = root_cause.exceptions[0]
                            if isinstance(root_cause, ToolInputRequired):
                                # 2026 MRTR control flow arrived wrapped in a task-group ExceptionGroup.
                                raise root_cause
                            # Log failed MCP call
                            mcp_duration_ms = (time.time() - mcp_start_time) * 1000
                            # Sanitize error message to prevent URL secrets from leaking in logs
                            sanitized_error = sanitize_exception_message(str(root_cause), gateway_auth_query_params_decrypted)
                            structured_logger.log(
                                level="ERROR",
                                message=f"MCP tool call failed: {tool_name_original}",
                                component="tool_service",
                                correlation_id=correlation_id,
                                duration_ms=mcp_duration_ms,
                                error_details={"error_type": type(root_cause).__name__, "error_message": sanitized_error},
                                metadata={"event": "mcp_call_failed", "tool_name": tool_name_original, "tool_id": tool_id, "transport": "streamablehttp"},
                            )
                            # Include HTTP status code in structured_content so the retry plugin can
                            # honour retry_on_status (e.g. 429, 503) on this transport.
                            exc_structured: Optional[Dict[str, Any]] = None
                            if isinstance(root_cause, httpx.HTTPStatusError):
                                exc_structured = {"status_code": root_cause.response.status_code}
                            # A JSON-RPC error keeps the same isError shape; its code is reported in _meta.
                            error_code = root_cause.code if isinstance(root_cause, MCPError) else None
                            return self._make_mcp_tool_error(sanitized_error, structured_content=exc_structured, error_code=error_code)

                    # REMOVED: Redundant gateway query - gateway already eager-loaded via joinedload
                    # tool_gateway = db.execute(select(DbGateway).where(DbGateway.id == tool_gateway_id)...)

                    plugin_manager = await self._get_plugin_manager(plugin_context_id)
                    if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_PRE_INVOKE) and not skip_pre_invoke:
                        # Use pre-created Pydantic models from Phase 2 (no ORM access)
                        if tool_metadata:
                            global_context.metadata[TOOL_METADATA] = tool_metadata
                        if gateway_metadata:
                            global_context.metadata[GATEWAY_METADATA] = gateway_metadata
                        pre_invoke_headers = HttpHeaderPayload(root=headers)
                        try:
                            pre_result, context_table = await plugin_manager.invoke_hook(
                                ToolHookType.TOOL_PRE_INVOKE,
                                payload=ToolPreInvokePayload(name=name, args=arguments, headers=pre_invoke_headers),
                                global_context=global_context,
                                local_contexts=None,
                                violations_as_exceptions=True,
                                extensions=build_request_extensions(),
                            )
                        except PluginViolationError as exc:
                            # Deliberate policy denial: mark so telemetry emits result.allowed=False.
                            # PluginError propagates to the outer handler without mark_denied().
                            _ctl_acc.add_violation(exc, hook="pre")
                            raise
                        record_plugin_metrics(current_trace_id.get(), pre_result.metadata)
                        _ctl_acc.add(pre_result, hook="pre")
                        _log_tool_pre_invoke_result(name, arguments, pre_invoke_headers, pre_result)
                        if pre_result.modified_payload:
                            payload = pre_result.modified_payload
                            name = payload.name
                            arguments = payload.args
                            if payload.headers is not None:
                                headers = payload.headers.model_dump()

                    # Defense in depth: strip X-Vault-Tokens (case-insensitive) from outbound
                    # headers. The Vault plugin removes this header when it processes the token,
                    # but stripping unconditionally prevents leakage when the plugin is disabled,
                    # errors in permissive mode, or the header is mistakenly in passthrough_allowed.
                    headers = {hk: hv for hk, hv in headers.items() if hk.lower() != "x-vault-tokens"}

                    # OAuth authorization_code deny-path: if we entered the no-DB-token branch
                    # above and no plugin (or other auth source) injected an Authorization header,
                    # fail locally with an actionable error rather than relying on upstream 401.
                    # This restores the original UX directing the user to /oauth/authorize/{id}
                    # while still allowing legitimate plugin-injected auth (e.g. Vault) to satisfy
                    # the requirement.
                    if oauth_authcode_no_db_token and not any(hk.lower() == "authorization" for hk in headers):
                        raise ToolInvocationError(f"Please authorize {gateway_name} first. Visit /oauth/authorize/{gateway_id_str} to complete OAuth flow.")

                    with create_child_span("tool.gateway_call", {"tool.name": name, "tool.id": tool_id, "tool.integration_type": "MCP"}):
                        tool_call_result = ToolResult(content=[TextContent(text="", type="text")])
                        if transport == "sse":
                            tool_call_result = await connect_to_sse_server(gateway_url, headers=headers)
                        elif transport == "streamablehttp":
                            tool_call_result = await connect_to_streamablehttp_server(gateway_url, headers=headers)

                        # In direct proxy mode, preserve the upstream response verbatim
                        # (no jsonpath filtering, no structured/unstructured split) but
                        # still route through the canonical coercion so the egress sees
                        # a ``ToolResult`` with snake-case ``is_error`` rather than a
                        # raw MCP SDK ``CallToolResult`` with camelCase ``isError``
                        # (#4202 egress regression on the direct-proxy path).
                        if is_direct_proxy:
                            tool_result = self._coerce_to_tool_result(tool_call_result)
                            success = not tool_result.is_error
                            logger.debug("Direct proxy mode: using tool result as-is: %s", tool_result)
                        else:
                            dump = tool_call_result.model_dump(by_alias=True, mode="json")
                            logger.debug("Tool call result dump: %s", dump)
                            content = dump.get("content", [])
                            # Accept both alias and pythonic names for structured content
                            # Use explicit None check to preserve empty dicts (valid MCP responses)
                            structured = dump.get("structuredContent")
                            if structured is None:
                                structured = dump.get("structured_content")
                            is_err = getattr(tool_call_result, "is_error", None)
                            if is_err is None:
                                is_err = getattr(tool_call_result, "isError", False)
                            upstream_failed = bool(is_err)
                            try:
                                filtered_response = await asyncio.to_thread(apply_response_filter, content, tool_jsonpath_filter)
                            except ResponseFilterError as exc:
                                # A failed filter is a failed invocation, never tool output.
                                filtered_response = _filter_error_content(exc, name)
                                is_err = True
                                structured = None
                            else:
                                if tool_jsonpath_filter:
                                    # The filter replaces the whole response, structured content included.
                                    filtered_response = _as_content_blocks(filtered_response)
                                    structured = None
                            tool_result = ToolResult(content=filtered_response, structured_content=structured, is_error=is_err, meta=getattr(tool_call_result, "meta", None))
                            success = not is_err
                            logger.debug("Final tool_result: %s", tool_result)

                elif tool_integration_type == "A2A" and a2a_agent_endpoint_url:
                    # A2A tool invocation using pre-extracted agent data (extracted in Phase 2 before db.close())
                    a2a_allowlist = a2a_agent_passthrough_headers or []
                    headers = {"Content-Type": "application/json"}
                    if request_headers:
                        # Pass a2a_agent_auth_type so X-Upstream-Authorization cannot inject
                        # an Authorization header into A2A calls with agent-managed credentials.
                        headers = compute_passthrough_headers_cached(
                            request_headers,
                            headers,
                            passthrough_allowed,
                            gateway_auth_type=a2a_agent_auth_type,
                            gateway_passthrough_headers=a2a_allowlist,
                        )
                        if not settings.enable_sensitive_header_passthrough:
                            headers = filter_sensitive_headers(headers)
                    # Plugins always see filtered headers for security reasons
                    plugin_headers = filter_sensitive_headers(headers)
                    plugin_returned_headers = None

                    # Plugin hook: tool pre-invoke for A2A
                    plugin_manager = await self._get_plugin_manager(plugin_context_id)
                    if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_PRE_INVOKE) and not skip_pre_invoke:
                        if tool_metadata:
                            global_context.metadata[TOOL_METADATA] = tool_metadata
                        pre_invoke_headers = HttpHeaderPayload(root=plugin_headers)
                        try:
                            pre_result, context_table = await plugin_manager.invoke_hook(
                                ToolHookType.TOOL_PRE_INVOKE,
                                payload=ToolPreInvokePayload(name=name, args=arguments, headers=pre_invoke_headers),
                                global_context=global_context,
                                local_contexts=context_table,
                                violations_as_exceptions=True,
                                extensions=build_request_extensions(),
                            )
                        except PluginViolationError as exc:
                            # Deliberate policy denial: mark so telemetry emits result.allowed=False.
                            # PluginError propagates to the outer handler without mark_denied().
                            _ctl_acc.add_violation(exc, hook="pre")
                            raise
                        record_plugin_metrics(current_trace_id.get(), pre_result.metadata)
                        _ctl_acc.add(pre_result, hook="pre")
                        _log_tool_pre_invoke_result(name, arguments, pre_invoke_headers, pre_result)
                        if pre_result.modified_payload:
                            payload = pre_result.modified_payload
                            name = payload.name
                            arguments = payload.args
                            if payload.headers is not None:
                                plugin_returned_headers = payload.headers.model_dump()

                    # Defense in depth: strip X-Vault-Tokens (case-insensitive) from outbound
                    # headers. The Vault plugin removes this header when it processes the token,
                    # but stripping unconditionally prevents leakage when the plugin is disabled,
                    # errors in permissive mode, or the header is mistakenly in passthrough_allowed.
                    headers = {hk: hv for hk, hv in headers.items() if hk.lower() != "x-vault-tokens"}

                    a2a_oauth_headers = await resolve_a2a_agent_oauth_headers(a2a_agent_id_value, a2a_agent_name, a2a_agent_endpoint_url, a2a_agent_auth_type, a2a_agent_oauth_config)

                    prepared = prepare_a2a_invocation(
                        agent_type=a2a_agent_type,
                        endpoint_url=a2a_agent_endpoint_url,
                        protocol_version=a2a_agent_protocol_version,
                        parameters=arguments if isinstance(arguments, dict) else {},
                        interaction_type=str(arguments.get("interaction_type", "query")) if isinstance(arguments, dict) else "query",
                        auth_type=a2a_agent_auth_type,
                        auth_value=a2a_agent_auth_value,
                        auth_query_params=a2a_agent_auth_query_params,
                        oauth_headers=a2a_oauth_headers,
                        base_headers=headers,
                        plugin_input_headers=plugin_headers,
                        plugin_output_headers=plugin_returned_headers,
                        correlation_id=get_correlation_id(),
                        protocol_binding=a2a_agent_protocol_binding,
                    )
                    for existing_key in [hk for hk in prepared.headers if hk.lower() == "x-vault-tokens"]:
                        del prepared.headers[existing_key]

                    with create_child_span("tool.gateway_call", {"tool.name": name, "tool.id": tool_id, "tool.integration_type": "A2A"}):
                        # Make HTTP request with timeout enforcement
                        logger.info("Calling A2A agent '%s' at %s", a2a_agent_name, prepared.sanitized_endpoint_url)
                        a2a_start_time = time.time()
                        try:
                            try:
                                pinned = await prepare_pinned_a2a_invocation(prepared)
                            except ValueError as validation_error:
                                validation_reason = SecurityValidator.sanitize_log_message(str(validation_error.__cause__ or validation_error))
                                logger.warning(
                                    "A2A tool outbound URL validation failed for tool %s (%s), agent=%s, url=%s, correlation_id=%s: %s",
                                    SecurityValidator.sanitize_log_message(name),
                                    SecurityValidator.sanitize_log_message(tool_id),
                                    SecurityValidator.sanitize_log_message(a2a_agent_name or ""),
                                    prepared.sanitized_endpoint_url,
                                    get_correlation_id(),
                                    validation_reason,
                                )
                                raise ToolInvocationError("Outbound A2A URL blocked by URL policy") from validation_error

                            async with get_isolated_http_client(follow_redirects=False) as client:
                                http_response = await asyncio.wait_for(
                                    client.post(
                                        pinned.endpoint_url,
                                        json=prepared.request_data,
                                        headers=pinned.headers,
                                        extensions=pinned.extensions,
                                    ),
                                    timeout=effective_timeout,
                                )
                            record_a2a_reachability(a2a_agent_id_value, observation_for())
                            status_code = http_response.status_code
                            response_data = http_response.json() if status_code == 200 else None
                            response_text = http_response.text
                        except (asyncio.TimeoutError, httpx.TimeoutException) as timeout_error:
                            record_a2a_reachability(a2a_agent_id_value, observation_for(timeout_error))
                            upstream_failed = True
                            a2a_elapsed_ms = (time.time() - a2a_start_time) * 1000
                            structured_logger.log(
                                level="WARNING",
                                message=f"A2A tool invocation timed out: {name}",
                                component="tool_service",
                                correlation_id=get_correlation_id(),
                                duration_ms=a2a_elapsed_ms,
                                metadata={"event": "tool_timeout", "tool_name": name, "a2a_agent": a2a_agent_name, "timeout_seconds": effective_timeout},
                            )

                            # Increment timeout counter
                            try:
                                # First-Party
                                from mcpgateway.services.metrics import tool_timeout_counter  # pylint: disable=import-outside-toplevel

                                tool_timeout_counter.labels(tool_name=name).inc()
                            except Exception as exc:
                                logger.debug("Failed to increment tool_timeout_counter for %s: %s", name, exc, exc_info=True)

                            # Trigger circuit breaker on timeout
                            if plugin_manager:
                                await self._run_timeout_post_invoke(name, effective_timeout, global_context, context_table, plugin_manager, ctl_acc=_ctl_acc)

                            raise ToolTimeoutError(f"Tool invocation timed out after {effective_timeout}s")
                        except httpx.TransportError as transport_error:
                            record_a2a_reachability(a2a_agent_id_value, observation_for(transport_error))
                            raise
                        if status_code == 200:
                            if isinstance(response_data, dict) and "response" in response_data:
                                val = response_data["response"]
                                content = [TextContent(type="text", text=val if isinstance(val, str) else orjson.dumps(val).decode())]
                            elif response_data is not None:
                                content = [TextContent(type="text", text=response_data if isinstance(response_data, str) else orjson.dumps(response_data).decode())]
                            else:
                                content = [TextContent(type="text", text=response_text)]
                            jsonrpc_error = jsonrpc_error_message(response_data)
                            is_error = jsonrpc_error is not None
                            if is_error:
                                error_message = sanitize_exception_message(jsonrpc_error, prepared.sensitive_query_param_names)[: settings.rest_response_text_max_length]
                            tool_result = ToolResult(content=content, is_error=is_error)
                            success = not is_error
                        else:
                            error_message = f"HTTP {status_code}: {response_text}"
                            content = [TextContent(type="text", text=f"A2A agent error: {error_message}")]
                            tool_result = ToolResult(content=content, is_error=True)
                            success = False
                elif tool_integration_type == "gRPC" and tool_grpc_service_id:
                    # gRPC tool invocation using the registered gRPC service
                    try:
                        # First-Party
                        # NOTE: lazy import to avoid circular dependency
                        from mcpgateway.services.grpc_service import GrpcService as GrpcServiceManager  # pylint: disable=import-outside-toplevel

                        grpc_manager = GrpcServiceManager()
                        with fresh_db_session() as grpc_db:
                            response = await asyncio.wait_for(
                                grpc_manager.invoke_method(grpc_db, tool_grpc_service_id, tool_name_original, arguments or {}, timeout=effective_timeout),
                                timeout=effective_timeout,
                            )
                        serialized = orjson.dumps(response, option=orjson.OPT_INDENT_2)
                        tool_result = ToolResult(content=[TextContent(type="text", text=serialized.decode())])
                        success = True
                    except asyncio.CancelledError:  # pylint: disable=try-except-raise
                        # Re-raise so the LATER ``except Exception`` below cannot swallow cancellation.
                        # Removing this clause would re-introduce the swallowed-cancellation bug from
                        # PR #3202 review B7.
                        raise
                    except (asyncio.TimeoutError, ToolTimeoutError) as timeout_err:
                        upstream_failed = True
                        logger.warning("gRPC tool invocation timed out for %s after %ss", tool_name_original, effective_timeout, exc_info=True)
                        if plugin_manager:
                            await self._run_timeout_post_invoke(name, effective_timeout, global_context, context_table, plugin_manager, ctl_acc=_ctl_acc)
                        raise ToolTimeoutError(f"Tool invocation timed out after {effective_timeout}s") from timeout_err
                    except Exception as grpc_err:
                        logger.error("gRPC tool invocation failed for %s: %s", tool_name_original, grpc_err, exc_info=True)
                        tool_result = ToolResult(content=[TextContent(type="text", text=f"gRPC invocation error: {grpc_err}")], is_error=True)
                else:
                    tool_result = ToolResult(content=[TextContent(type="text", text="Invalid tool type")], is_error=True)

                with create_child_span("tool.post_process", {"tool.name": name, "tool.id": tool_id}):
                    post_result = None
                    # Plugin hook: tool post-invoke
                    plugin_manager = await self._get_plugin_manager(plugin_context_id)
                    if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_POST_INVOKE):
                        _ctl_last_hook = "post"  # update hook tracker before the call
                        try:
                            post_result, _ = await plugin_manager.invoke_hook(
                                ToolHookType.TOOL_POST_INVOKE,
                                payload=ToolPostInvokePayload(name=name, result=tool_result.model_dump(by_alias=True)),
                                global_context=global_context,
                                local_contexts=context_table,
                                violations_as_exceptions=True,
                                extensions=build_request_extensions(),
                            )
                        except PluginViolationError as exc:
                            # Deliberate policy denial: mark so telemetry emits result.allowed=False.
                            # PluginError propagates to the outer handler without mark_denied().
                            _ctl_acc.add_violation(exc, hook="post")
                            raise
                        record_plugin_metrics(current_trace_id.get(), post_result.metadata)
                        _ctl_acc.add(post_result, hook="post")
                        # Use modified payload if provided
                        if post_result.modified_payload:
                            # Reconstruct ToolResult from modified result
                            modified_result = post_result.modified_payload.result
                            if isinstance(modified_result, dict) and "content" in modified_result:
                                # Safely obtain structured content using .get() to avoid KeyError when
                                # plugins provide only the content without structured content fields.
                                structured = modified_result.get("structuredContent") if "structuredContent" in modified_result else modified_result.get("structured_content")
                                is_error = modified_result.get("isError") if "isError" in modified_result else modified_result.get("is_error", tool_result.is_error)
                                # Keep the result's _meta (e.g. the preserved upstream error code) unless the plugin set its own.
                                meta = modified_result.get("_meta") if "_meta" in modified_result else modified_result.get("meta", getattr(tool_result, "meta", None))

                                tool_result = ToolResult(content=modified_result["content"], structured_content=structured, is_error=is_error, meta=meta)
                            else:
                                # If result is not in expected format, convert it to text content
                                try:
                                    tool_result = ToolResult(content=[TextContent(type="text", text=modified_result if isinstance(modified_result, str) else orjson.dumps(modified_result).decode())])
                                except Exception:
                                    tool_result = ToolResult(content=[TextContent(type="text", text=str(modified_result))])

                    # Retry: if the plugin requested a delayed retry and we haven't hit the gateway ceiling.
                    # retry_attempt is 0-based (0 = original call).  The condition allows retry_attempt
                    # values 0..max_tool_retries-1, meaning up to max_tool_retries *retry* attempts on
                    # top of the original call (total attempts = max_tool_retries + 1).
                    if post_result is not None and post_result.retry_delay_ms > 0 and retry_attempt < settings.max_tool_retries:
                        return await self._retry_tool_invocation(
                            post_result.retry_delay_ms,
                            retry_attempt,
                            name,
                            arguments,
                            request_headers,
                            app_user_email,
                            user_email,
                            token_teams,
                            jwt_teams_claim,
                            server_id,
                            context_table,
                            global_context,
                            meta_data,
                            skip_pre_invoke=skip_pre_invoke,
                            require_app_visible=require_app_visible,
                            require_model_visible=require_model_visible,
                            path_label="success",
                            progress_callback=progress_callback,
                            allow_input_required=allow_input_required,
                            input_responses=input_responses,
                            request_state=request_state,
                        )

                # Emit CPEX control-execution telemetry for this invocation (best-effort).
                # Placed here on the normal-return path so both pre and post records are
                # accumulated before emitting.  Exception paths below also call this helper
                # so partial pre-deny / error telemetry is never lost.
                # Identity mapping rationale: see _emit_ctl_telemetry() docstring above.
                _emit_ctl_telemetry()
                return tool_result
            except PluginViolationError:
                # Deliberate policy denial — emit partial telemetry so the summary span captures
                # result.allowed=False and any pre-denial execution records.
                # The hook-level handlers add CPEX's execution records and, when available,
                # its immutable safe denial outcome before this outer handler flushes them.
                _emit_ctl_telemetry()
                raise
            except PluginError:
                # Plugin outage (crash/timeout/misconfiguration) — mark the accumulator so
                # the summary span carries cpex.control.plugin_error=True, emit partial
                # telemetry (even when the accumulator is empty, e.g. first-plugin failure),
                # and do NOT treat this as a policy denial (effective_allowed stays True).
                # hook= is derived from _ctl_last_hook which is "pre" by default and updated
                # to "post" immediately before the post-hook invoke_hook call.
                _ctl_acc.mark_plugin_error(hook=_ctl_last_hook)
                _emit_ctl_telemetry()
                raise
            except ToolTimeoutError as e:
                # ToolTimeoutError is raised by timeout handlers which already called tool_post_invoke.
                # Do NOT call post_invoke again — the retry_delay_ms signal is carried on the exception.
                # Emit partial telemetry before retrying or re-raising so timeout records are not lost.
                _emit_ctl_telemetry()
                error_message = str(e)
                if span:
                    set_span_error(span, error_message)

                # Retry if the post-invoke hook (called by the timeout handler) requested it.
                if e.retry_delay_ms > 0 and retry_attempt < settings.max_tool_retries:
                    return await self._retry_tool_invocation(
                        e.retry_delay_ms,
                        retry_attempt,
                        name,
                        arguments,
                        request_headers,
                        app_user_email,
                        user_email,
                        token_teams,
                        jwt_teams_claim,
                        server_id,
                        context_table,
                        global_context,
                        meta_data,
                        skip_pre_invoke=skip_pre_invoke,
                        require_app_visible=require_app_visible,
                        require_model_visible=require_model_visible,
                        path_label="timeout",
                        progress_callback=progress_callback,
                        allow_input_required=allow_input_required,
                        input_responses=input_responses,
                        request_state=request_state,
                    )
                raise
            except asyncio.CancelledError:
                # Never wrap a cancellation as a ToolInvocationError.
                # A failure known before the cancel stays a failure; otherwise the call is a cancellation.
                cancelled = not (upstream_failed or (tool_result is not None and tool_result.is_error))
                success = False
                raise
            except ToolInputRequired:
                # 2026 MRTR control flow, not a failure - let the transport handle it.
                raise
            except BaseException as e:
                # Extract root cause from ExceptionGroup (Python 3.11+)
                # MCP SDK uses TaskGroup which wraps exceptions in ExceptionGroup
                root_cause = e
                if isinstance(e, BaseExceptionGroup):
                    while isinstance(root_cause, BaseExceptionGroup) and root_cause.exceptions:
                        root_cause = root_cause.exceptions[0]
                if isinstance(root_cause, ToolInputRequired):
                    # 2026 MRTR control flow arrived wrapped in a task-group ExceptionGroup.
                    raise root_cause
                error_message = str(root_cause)
                # Set span error status
                if span:
                    set_span_error(span, error_message)

                # Notify plugins of the failure so circuit breaker / retry plugin can track it.
                # Capture the result so we can honour a retry_delay_ms signal from the retry plugin.
                # When the exception carries an HTTP status code (e.g. httpx.HTTPStatusError),
                # include it in structuredContent so the retry plugin can honour retry_on_status
                # instead of blindly retrying every exception.
                exc_post_result = None
                plugin_manager = await self._get_plugin_manager(plugin_context_id)
                if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_POST_INVOKE):
                    try:
                        exc_structured: Optional[Dict[str, Any]] = None
                        if isinstance(root_cause, httpx.HTTPStatusError):
                            exc_structured = {"status_code": root_cause.response.status_code}
                        exception_error_result = ToolResult(content=[TextContent(type="text", text=f"Tool invocation failed: {error_message}")], is_error=True, structured_content=exc_structured)
                        exc_post_result, _ = await plugin_manager.invoke_hook(
                            ToolHookType.TOOL_POST_INVOKE,
                            payload=ToolPostInvokePayload(name=name, result=exception_error_result.model_dump(by_alias=True)),
                            global_context=global_context,
                            local_contexts=context_table,
                            violations_as_exceptions=False,  # Don't let plugin errors mask the original exception
                            extensions=build_request_extensions(),
                        )
                        record_plugin_metrics(current_trace_id.get(), exc_post_result.metadata if exc_post_result else None)
                        _ctl_acc.add(exc_post_result, hook="post")
                    except Exception as plugin_exc:
                        logger.debug("Failed to invoke post-invoke plugins on exception: %s", plugin_exc)

                # Emit partial telemetry for unhandled exceptions (post-hook records already added above).
                _emit_ctl_telemetry()

                # Retry if the plugin requested a delayed retry and we haven't hit the ceiling.
                # Same counting convention as the success path: retry_attempt is 0-based,
                # so this allows up to max_tool_retries retry attempts beyond the original call.
                if exc_post_result is not None and exc_post_result.retry_delay_ms > 0 and retry_attempt < settings.max_tool_retries:
                    return await self._retry_tool_invocation(
                        exc_post_result.retry_delay_ms,
                        retry_attempt,
                        name,
                        arguments,
                        request_headers,
                        app_user_email,
                        user_email,
                        token_teams,
                        jwt_teams_claim,
                        server_id,
                        context_table,
                        global_context,
                        meta_data,
                        skip_pre_invoke=skip_pre_invoke,
                        require_app_visible=require_app_visible,
                        require_model_visible=require_model_visible,
                        path_label="exception",
                        progress_callback=progress_callback,
                        allow_input_required=allow_input_required,
                        input_responses=input_responses,
                        request_state=request_state,
                    )

                raise ToolInvocationError(f"Tool invocation failed: {error_message}")
            finally:
                # Calculate duration
                duration_ms = (time.monotonic() - start_time) * 1000

                # End database span for observability_spans table
                # end_span creates its own independent session (issue #3883)
                if db_span_id and observability_service and not db_span_ended:
                    try:
                        observability_service.end_span(
                            span_id=db_span_id,
                            status="cancelled" if cancelled else ("ok" if success else "error"),
                            status_message=error_message if error_message else None,
                            attributes={
                                "success": success,
                                "cancelled": cancelled,
                                "duration_ms": duration_ms,
                            },
                        )
                        db_span_ended = True
                        logger.debug("✓ Ended tool.invoke span: %s", db_span_id)
                    except Exception as e:
                        logger.warning("Failed to end observability span for tool invocation: %s", e)

                # Add final span attributes for OpenTelemetry
                if span:
                    set_span_attribute(span, "success", success)
                    set_span_attribute(span, "cancelled", cancelled)
                    if cancelled:
                        set_span_ok(span)
                    set_span_attribute(span, "duration.ms", duration_ms)
                    if success and tool_result and is_output_capture_enabled("tool.invoke"):
                        set_span_attribute(span, "langfuse.observation.output", serialize_trace_payload(tool_result))

                # ═══════════════════════════════════════════════════════════════════════════
                # PHASE 4: Record metrics via buffered service (batches writes for performance)
                # ═══════════════════════════════════════════════════════════════════════════
                # Only record metrics if tool_id is valid (skip for direct_proxy mode).
                # ToolMetric and ServerMetric have no cancelled outcome, so a cancellation records no metric.
                if tool_id and not cancelled:
                    try:
                        metrics_buffer.record_tool_metric(
                            tool_id=tool_id,
                            start_time=start_time,
                            success=success,
                            error_message=error_message,
                        )
                    except Exception as metric_error:
                        logger.warning("Failed to record tool metric: %s", metric_error)

                # Record server metrics ONLY when invoked through a specific virtual server
                # When server_id is provided, it means the tool was called via a virtual server endpoint
                # Direct tool calls via /rpc should NOT populate server metrics
                if tool_id and server_id and not cancelled:
                    try:
                        # Record server metric only for the specific virtual server being accessed
                        metrics_buffer.record_server_metric(
                            server_id=server_id,
                            start_time=start_time,
                            success=success,
                            error_message=error_message,
                        )
                    except Exception as metric_error:
                        logger.warning("Failed to record server metric: %s", metric_error)

                # Log structured message with performance tracking (using local variables)
                if cancelled:
                    structured_logger.info(
                        f"Tool '{name}' invocation cancelled",  # noqa: G004
                        user_id=app_user_email,
                        resource_type="tool",
                        resource_id=tool_id,
                        resource_action="invoke",
                        duration_ms=duration_ms,
                        custom_fields={"tool_name": name, "integration_type": tool_integration_type, "cancelled": True},
                    )
                elif success:
                    structured_logger.info(
                        f"Tool '{name}' invoked successfully",  # noqa: G004
                        user_id=app_user_email,
                        resource_type="tool",
                        resource_id=tool_id,
                        resource_action="invoke",
                        duration_ms=duration_ms,
                        custom_fields={"tool_name": name, "integration_type": tool_integration_type, "arguments_count": len(arguments) if arguments else 0},
                    )
                else:
                    structured_logger.error(
                        f"Tool '{name}' invocation failed",  # noqa: G004
                        error=Exception(error_message) if error_message else None,
                        user_id=app_user_email,
                        resource_type="tool",
                        resource_id=tool_id,
                        resource_action="invoke",
                        duration_ms=duration_ms,
                        custom_fields={"tool_name": name, "integration_type": tool_integration_type, "error_message": error_message},
                    )

                # Track performance with threshold checking
                with perf_tracker.track_operation("tool_invocation", name):
                    pass  # Duration already captured above

    @staticmethod
    def _is_preview_safe(hook_ref: Any) -> bool:
        """True when a hook ref's plugin is tagged ``preview_safe`` (#5629).

        No plugin ships with this tag today, so callers filtering by this predicate get
        an empty result in practice until a plugin author opts in — that is expected,
        not a bug; see plugins/AGENTS.md.

        Args:
            hook_ref: A cpex ``HookRef`` as returned by :meth:`_get_dispatchable_hook_refs`.

        Returns:
            bool: True if the hook's plugin config declares the ``preview_safe`` tag.
        """
        return "preview_safe" in (hook_ref.plugin_ref.tags or [])

    @staticmethod
    def _has_elicit_hook(plugin_manager: Optional[Any], plugin_name: str) -> bool:
        """True if ``plugin_name`` also registers the ``elicit`` hook a future cpex release adds (#5629).

        A future cpex release (not yet available as of this writing; see
        https://contextforge-org.github.io/cpex/docs/apl/elicitation/) adds an ``elicit`` hook
        type through which a plugin drives a Dispatch/Check/Validate human-in-the-loop approval
        flow, e.g. ``hooks: [elicit]`` with ``kind: elicitation/ciba`` in ``plugins/config.yaml``.
        The installed cpex here (0.1.x) has no such hook type and no plugin registers one, so
        this returns ``False`` in practice today -- expected, not a bug.

        Checked by the literal future hook-type name ``"elicit"`` (not a name this project
        invented) via ``PluginInstanceRegistry.get_plugin_hook_by_name``, so this keeps working
        unchanged once that future cpex release ships: a plugin author who adds ``elicit`` to a
        ``preview_safe`` plugin's ``hooks`` list today (which requires implementing an
        ``elicit`` method on the plugin class -- cpex's ``HookRef`` construction raises
        ``PluginError`` at registration time for a hook name with no matching method) already
        gets this behavior for free, no mcp-context-forge change required when that future cpex
        release lands.

        Args:
            plugin_manager: The resolved plugin manager, or None.
            plugin_name: The plugin's name, as registered in its ``PluginConfig``.

        Returns:
            bool: True if the named plugin has an ``elicit`` hook registered.
        """
        if plugin_manager is None:
            return False
        try:
            return plugin_manager._registry.get_plugin_hook_by_name(plugin_name, "elicit") is not None  # pylint: disable=protected-access
        except Exception as exc:  # pylint: disable=broad-except  # degrade to "no elicit hook known", same as other hook-lookup helpers
            logger.debug("Elicit-hook lookup failed for plugin '%s' (treating as no elicit hook): %s", plugin_name, exc)
            return False

    async def preview_tool_invocation(
        self,
        db: Session,
        name: str,
        arguments: Dict[str, Any],
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        server_id: Optional[str] = None,
        request_headers: Optional[Dict[str, str]] = None,
    ) -> ToolPreviewResponse:
        """Validate and resolve a tool invocation without executing it (#5629).

        Dry-run counterpart to :meth:`invoke_tool`, sharing its resolution/RBAC/input-schema
        validation path via :meth:`_resolve_tool_for_invocation` so the two can never disagree
        about whether a tool exists, is accessible, or whether given arguments would pass
        live invocation's own schema check (#5629 -- previously the two diverged: only preview
        checked the input schema, so ``validated: true`` here did not guarantee the live path
        would accept the same arguments). Never dispatches: no REST/MCP/A2A/gRPC call is made
        (federated tools -- including a direct-proxy target selected by the caller's
        ``X-Context-Forge-Gateway-Id`` header -- resolve to ``target.kind == "federated"`` with no
        wire call to the remote gateway, regardless of the tool's annotations), and
        TOOL_POST_INVOKE never runs.

        Only plugins tagged ``preview_safe`` have their TOOL_PRE_INVOKE hook actually run, and
        only when they'd also be dispatch-eligible live (see :meth:`_get_dispatchable_hook_refs`
        for the three gates applied: not statically disabled, not runtime-disabled, and matching
        ``conditions``); every other hook that clears those same three gates is reported in
        ``warnings`` instead (see :meth:`_is_preview_safe` and plugins/AGENTS.md). A
        ``preview_safe`` plugin that also registers the ``elicit`` hook a future cpex release
        adds (see :meth:`_has_elicit_hook`) is not run at all and is reported as an ``elicitation_skipped``
        warning instead, since it may need to gather user input live.

        No audit trail entry is written for a preview (v1 scope, #5629): the spec's "isolates
        preview metrics and audit rows from production tool traffic by route" describes keeping
        them separate from live rows, not that no rows exist at all. Today that separation is
        simply "no rows" rather than "preview-tagged rows" -- a defensible v1 call, but a preview
        activity view would need audit rows here, tagged as preview, not the live-invocation audit
        call reused as-is. Tracked in
        https://github.com/IBM/mcp-context-forge/issues/6722.

        Args:
            db: Database session.
            name: Name of tool to preview.
            arguments: Candidate arguments to validate against the tool's input schema.
            user_email: User email for authorization checks. None = unauthenticated request.
            token_teams: Team IDs from JWT token for authorization. None = unrestricted admin,
                [] = public-only, [...] = team-scoped.
            server_id: Virtual server ID for server scoping enforcement, if previewing through
                a virtual server context.
            request_headers: The caller's inbound request headers, sensitive ones (Authorization,
                Cookie, API keys -- see ``filter_sensitive_headers``) already stripped by the
                caller. Used for the same ``X-Context-Forge-Gateway-Id`` direct-proxy detection
                live invocation performs (gateway access is still RBAC-checked in
                :meth:`_resolve_tool_for_invocation`), and forwarded into the ``preview_safe``
                hook payload for condition/logic evaluation. This is *not* equivalent to what a
                live dispatch would see: it also excludes tool-configured static headers, resolved
                auth headers, and passthrough-merged headers, since building those would require
                preview to resolve gateway/tool secrets it otherwise never touches (#5629
                federation policy).

        Returns:
            ToolPreviewResponse: The dry-run envelope described in #5629.

        Raises:
            ToolNotFoundError: If tool not found or access denied (same as invoke_tool).
        """
        # Headers are forwarded so X-Context-Forge-Gateway-Id direct-proxy detection resolves
        # exactly as it does live -- withholding them made a direct-proxy tool preview as
        # not-found while the same call invoked fine.
        resolved = await self._resolve_tool_for_invocation(db, name, request_headers, user_email, token_teams, server_id, False, False, arguments=arguments)
        tool_payload = resolved.tool_payload
        warnings: List[ToolPreviewWarning] = []

        # Input-schema validation (#5629): _resolve_tool_for_invocation ran the same
        # validator invoke_tool uses (_validate_tool_input_arguments, tool_service.py) against
        # this tool's input schema. Report it as validated=False + a warning rather than
        # raising -- a dry-run must surface a schema mismatch in the envelope, not as an
        # HTTP error, unlike invoke_tool which raises ToolInvocationError for the same check.
        validated = resolved.schema_validation_error is None
        if resolved.schema_validation_error:
            warnings.append(ToolPreviewWarning(code="invalid_arguments", message=resolved.schema_validation_error))

        # Federation policy (#5629): local dry-run only, regardless of annotations.
        # Never surface the gateway's URL, transport, or credentials -- name only.
        gateway_id = tool_payload.get("gateway_id")
        if gateway_id:
            gateway_name = (resolved.gateway_payload or {}).get("name")
            target = ToolPreviewTarget(kind="federated", gateway_name=gateway_name)
        else:
            target = ToolPreviewTarget(kind="local")

        annotations = ToolAnnotations.model_validate(tool_payload.get("annotations") or {})

        # Plugin pre-invoke hooks: only preview_safe-tagged plugins that are also
        # dispatch-eligible (not disabled, not runtime-disabled, conditions match) actually
        # run; every other dispatch-eligible hook is reported as a warning instead.
        pre_hooks_run: List[str] = []
        _tool_team_id = tool_payload.get("team_id")
        plugin_context_id = self._derive_plugin_context_id(tool_payload, name, server_id)
        plugin_manager = await self._get_plugin_manager(plugin_context_id)
        if plugin_manager and plugin_manager.has_hooks_for(ToolHookType.TOOL_PRE_INVOKE):
            # server_id mirrors invoke_tool's fallback-context derivation so server-scoped
            # plugin conditions evaluate the same way in preview as they would live.
            context_server_id = gateway_id if gateway_id and isinstance(gateway_id, str) else "unknown"
            global_context = GlobalContext(request_id=get_correlation_id() or uuid.uuid4().hex, server_id=context_server_id, tenant_id=_extract_tenant_id_from_payload(_tool_team_id), user=user_email)
            payload = ToolPreInvokePayload(name=name, args=arguments, headers=HttpHeaderPayload(root=request_headers) if request_headers else None)

            all_refs = self._get_dispatchable_hook_refs(plugin_manager, ToolHookType.TOOL_PRE_INVOKE, payload, global_context)
            preview_safe_refs = [ref for ref in all_refs if self._is_preview_safe(ref)]
            skipped_refs = [ref for ref in all_refs if not self._is_preview_safe(ref)]

            for ref in preview_safe_refs:
                # A plugin that also registers the `elicit` hook a future cpex release adds may
                # need to gather user input live -- don't let it run to completion in preview (#5629).
                if self._has_elicit_hook(plugin_manager, ref.plugin_ref.name):
                    warnings.append(
                        ToolPreviewWarning(
                            code="elicitation_skipped",
                            hook=ref.plugin_ref.name,
                            message=f"Plugin '{ref.plugin_ref.name}' registers an elicit hook; live invocation may request user input that preview did not exercise.",
                        )
                    )
                    continue
                try:
                    await plugin_manager.invoke_hook_for_plugin(
                        name=ref.plugin_ref.name, hook_type=ToolHookType.TOOL_PRE_INVOKE, payload=payload, context=global_context, violations_as_exceptions=True
                    )
                    pre_hooks_run.append(ref.plugin_ref.name)
                except PluginViolationError as exc:
                    warnings.append(ToolPreviewWarning(code="preview_hook_violation", hook=ref.plugin_ref.name, message=unexpected_error_detail(exc)))
                except PluginError as exc:
                    warnings.append(ToolPreviewWarning(code="preview_hook_error", hook=ref.plugin_ref.name, message=unexpected_error_detail(exc)))

            for ref in skipped_refs:
                warnings.append(
                    ToolPreviewWarning(
                        code="hook_not_previewed",
                        hook=ref.plugin_ref.name,
                        message=f"Plugin '{ref.plugin_ref.name}' is not tagged preview_safe; live invocation will run this hook but preview did not.",
                    )
                )

        # No db.commit()/close() here -- no HTTP call follows, and the session belongs to the caller.

        # resolved_arguments mirrors the input as-is; hook modified_payload is not applied back.
        return ToolPreviewResponse(
            validated=validated,
            resolved_arguments=arguments,
            target=target,
            annotations=annotations,
            pre_hooks_run=pre_hooks_run,
            warnings=warnings,
        )

    @staticmethod
    def _form_value_to_str(v: Any) -> str:
        """Coerce a payload value to string for form/multipart encoding."""
        if v is None:
            return ""
        if isinstance(v, (dict, list, bool)):
            return orjson.dumps(v).decode()
        return str(v)

    @staticmethod
    def _check_tool_name_conflict(db: Session, custom_name: str, visibility: str, tool_id: str, team_id: Optional[str] = None, owner_email: Optional[str] = None) -> None:
        """Raise ToolNameConflictError if another tool with the same name exists in the target visibility scope.

        Args:
            db: The SQLAlchemy database session.
            custom_name: The custom name to check for conflicts.
            visibility: The target visibility scope (``public``, ``team``, or ``private``).
            tool_id: The ID of the tool being updated (excluded from the conflict search).
            team_id: Required when *visibility* is ``team``; scopes the uniqueness check to this team.
            owner_email: Required when *visibility* is ``private``; scopes the uniqueness check to this owner.

        Raises:
            ToolNameConflictError: If a conflicting tool already exists in the target scope.
        """
        if visibility == "public":
            existing_tool = get_for_update(
                db,
                DbTool,
                where=and_(
                    DbTool.custom_name == custom_name,
                    DbTool.visibility == "public",
                    DbTool.id != tool_id,
                ),
            )
        elif visibility == "team" and team_id:
            existing_tool = get_for_update(
                db,
                DbTool,
                where=and_(
                    DbTool.custom_name == custom_name,
                    DbTool.visibility == "team",
                    DbTool.team_id == team_id,
                    DbTool.id != tool_id,
                ),
            )
        elif visibility == "private" and owner_email:
            existing_tool = get_for_update(
                db,
                DbTool,
                where=and_(
                    DbTool.custom_name == custom_name,
                    DbTool.visibility == "private",
                    DbTool.owner_email == owner_email,
                    DbTool.id != tool_id,
                ),
            )
        else:
            logger.warning("Skipping conflict check for tool %s: visibility=%r requires %s but none provided", tool_id, visibility, "team_id" if visibility == "team" else "owner_email")
            return
        if existing_tool:
            raise ToolNameConflictError(existing_tool.custom_name, enabled=existing_tool.enabled, tool_id=existing_tool.id, visibility=existing_tool.visibility)

    @staticmethod
    def _check_gateway_tool_invocation_name_conflict(db: Session, invocation_name: str, visibility: str, tool_id: str, team_id: Optional[str] = None, owner_email: Optional[str] = None) -> None:
        """Raise ToolNameConflictError for a conflicting persisted gateway-tool name.

        Args:
            db: The SQLAlchemy database session.
            invocation_name: The final gateway-prefixed invocation name.
            visibility: The target visibility scope.
            tool_id: The tool being updated, excluded from the conflict search.
            team_id: Team namespace identity for team-visible tools.
            owner_email: Owner namespace identity for private tools.

        Raises:
            ToolNameConflictError: If another tool occupies the target namespace.
        """
        if visibility == "public":
            existing_tool = get_for_update(
                db,
                DbTool,
                where=and_(DbTool.name == invocation_name, DbTool.visibility == "public", DbTool.id != tool_id),  # pylint: disable=comparison-with-callable
            )
        elif visibility == "team" and team_id:
            existing_tool = get_for_update(
                db,
                DbTool,
                where=and_(DbTool.name == invocation_name, DbTool.visibility == "team", DbTool.team_id == team_id, DbTool.id != tool_id),  # pylint: disable=comparison-with-callable
            )
        elif visibility == "private" and owner_email:
            existing_tool = get_for_update(
                db,
                DbTool,
                where=and_(DbTool.name == invocation_name, DbTool.visibility == "private", DbTool.owner_email == owner_email, DbTool.id != tool_id),  # pylint: disable=comparison-with-callable
            )
        else:
            logger.warning("Skipping gateway-tool conflict check for tool %s: visibility=%r requires %s but none provided", tool_id, visibility, "team_id" if visibility == "team" else "owner_email")
            return
        if existing_tool:
            raise ToolNameConflictError(existing_tool.name, enabled=existing_tool.enabled, tool_id=existing_tool.id, visibility=existing_tool.visibility)

    async def update_tool(
        self,
        db: Session,
        tool_id: str,
        tool_update: ToolUpdate,
        modified_by: Optional[str] = None,
        modified_from_ip: Optional[str] = None,
        modified_via: Optional[str] = None,
        modified_user_agent: Optional[str] = None,
        user_email: Optional[str] = None,
        user_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        import_clear_credentials: bool = False,
        import_platform_admin: bool = False,
        *,
        a2a_sync_agent: Optional[DbA2AAgent] = None,
    ) -> ToolRead:
        """
        Update an existing tool.

        Args:
            db (Session): The SQLAlchemy database session.
            tool_id (str): The unique identifier of the tool.
            tool_update (ToolUpdate): Tool update schema with new data.
            modified_by (Optional[str]): Username who modified this tool.
            modified_from_ip (Optional[str]): IP address of modifier.
            modified_via (Optional[str]): Modification method (ui, api).
            modified_user_agent (Optional[str]): User agent of modification request.
            user_email (Optional[str]): Email of user performing update (for ownership check).
            user_id (Optional[str]): Canonical user ID recorded as the audit actor. Falls back to the e-mail values when omitted.
            token_teams (Optional[List[str]]): Token team scope of the requester, used for the gateway bind check. None means admin bypass, [] means public-only.
            import_platform_admin: Verified unrestricted administrator for this import update.
            import_clear_credentials: Clear credentials tied to the previous origin.
            a2a_sync_agent: Agent that owns a trusted derived-tool sync.

        Returns:
            The updated ToolRead object.

        Raises:
            ToolNotFoundError: If the tool is not found.
            PermissionError: If user doesn't own the tool.
            IntegrityError: If there is a database integrity error.
            ToolNameConflictError: If a tool with the same name already exists.
            ToolError: For other update errors.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock, AsyncMock
            >>> from mcpgateway.schemas import ToolRead
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> tool = MagicMock()
            >>> tool.gateway_id = None
            >>> db.get.return_value = tool
            >>> db.commit = MagicMock()
            >>> db.refresh = MagicMock()
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> service._notify_tool_updated = AsyncMock()
            >>> service.convert_tool_to_read = MagicMock(return_value='tool_read')
            >>> ToolRead.model_validate = MagicMock(return_value='tool_read')
            >>> import asyncio
            >>> tool_update = MagicMock()
            >>> tool_update.extension_metadata = None
            >>> asyncio.run(service.update_tool(db, 'tool_id', tool_update))
            'tool_read'
        """
        try:
            tool = get_for_update(db, DbTool, tool_id)

            if not tool:
                raise ToolNotFoundError(f"Tool not found: {tool_id}")

            old_tool_name = tool.name
            old_gateway_id = tool.gateway_id
            affected_server_ids = self._server_ids_for_tool_cache_invalidation(db, tool.id, old_gateway_id)

            # Check ownership if user_email provided
            if user_email and not import_platform_admin:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, tool):
                    raise PermissionError("Only the owner can update this tool")

            tool_update = guard_a2a_tool_update(tool, tool_update, agent=a2a_sync_agent, clear_credentials=import_clear_credentials)
            # The bind check commits through its team lookups, so it runs before any field changes.
            update_endpoint = _declared_endpoint(tool_update)
            if _gateway_bind_check_needed(tool, tool_update.url, tool_update.auth, tool_update.integration_type, update_endpoint):
                await self._require_gateway_bind_access(
                    db,
                    tool.gateway_id,
                    user_email or modified_by,
                    token_teams,
                    require_sigv4=self._update_inherits_sigv4(tool, tool_update, import_clear_credentials),
                    **_delegation_bind_flags(self._update_auth_type(tool, tool_update, import_clear_credentials) == "inherit", update_endpoint is not None),
                )

            # Validate tool content for malicious patterns (CWE-20 fix - Issue #6)
            # Convert to string to handle both string and non-string inputs
            if tool_update.name:
                self._content_security.detect_malicious_patterns(
                    content=str(tool_update.name),
                    content_type="Tool name",
                    user_email=user_email or modified_by,
                    ip_address=modified_from_ip,
                )
            if tool_update.description:
                self._content_security.detect_malicious_patterns(
                    content=str(tool_update.description),
                    content_type="Tool description",
                    user_email=user_email or modified_by,
                    ip_address=modified_from_ip,
                )
            if tool_update.input_schema:
                # Convert inputSchema to string for pattern scanning
                # Handle both dict objects and test mocks gracefully
                try:
                    schema_str = orjson.dumps(tool_update.input_schema).decode()
                    self._content_security.detect_malicious_patterns(
                        content=schema_str,
                        content_type="Tool inputSchema",
                        user_email=user_email or modified_by,
                        ip_address=modified_from_ip,
                    )
                except (TypeError, ValueError):
                    # Skip validation if schema is not JSON-serializable (e.g., test mocks)
                    pass

            # Track whether a name change occurred (before tool.name is mutated)
            name_is_changing = bool(tool_update.name and tool_update.name != tool.name)

            visibility_is_changing = tool_update.visibility is not None and tool_update.visibility.lower() != tool.visibility
            gateway_id = getattr(tool, "gateway_id", None)
            gateway_name = getattr(getattr(tool, "gateway", None), "name", None)
            gateway_collision_check = isinstance(gateway_id, str) and bool(gateway_id) and isinstance(gateway_name, str) and (tool_update.custom_name is not None or visibility_is_changing)
            if gateway_collision_check:
                final_custom_name = tool.custom_name if tool_update.custom_name is None else tool_update.custom_name
                invocation_name = build_gateway_tool_invocation_name(gateway_name, final_custom_name)
                tool_visibility_ref = tool.visibility if tool_update.visibility is None else tool_update.visibility.lower()
                self._check_gateway_tool_invocation_name_conflict(
                    db,
                    invocation_name,
                    tool_visibility_ref,
                    tool.id,
                    team_id=tool.team_id,
                    owner_email=tool.owner_email,
                )

            # Check for name change and ensure uniqueness
            if name_is_changing:
                # Always derive ownership fields from the DB record — never trust client-provided team_id/owner_email
                tool_visibility_ref = tool.visibility if tool_update.visibility is None else tool_update.visibility.lower()
                if tool_update.custom_name is not None:
                    custom_name_ref = tool_update.custom_name
                elif tool.name == tool.custom_name:
                    custom_name_ref = tool_update.name  # custom_name will track the rename
                else:
                    custom_name_ref = tool.custom_name  # custom_name stays unchanged
                if not gateway_collision_check:
                    self._check_tool_name_conflict(db, custom_name_ref, tool_visibility_ref, tool.id, team_id=tool.team_id, owner_email=tool.owner_email)
                if tool_update.custom_name is None and tool.name == tool.custom_name:
                    tool.custom_name = tool_update.name
                tool.name = tool_update.name

            # Check for conflicts when visibility changes without a name change
            if tool_update.visibility is not None and tool_update.visibility.lower() != tool.visibility and not name_is_changing and not gateway_collision_check:
                new_visibility = tool_update.visibility.lower()
                self._check_tool_name_conflict(db, tool.custom_name, new_visibility, tool.id, team_id=tool.team_id, owner_email=tool.owner_email)

            if tool_update.custom_name is not None:
                tool.custom_name = tool_update.custom_name
            if tool_update.displayName is not None:
                tool.display_name = tool_update.displayName
            if tool_update.url is not None:
                tool.url = str(tool_update.url)
                tool.endpoint = None
            if update_endpoint is not None:
                if tool.integration_type != "REST":
                    raise PublicValidationError("endpoint requires a REST tool")
                tool.endpoint = update_endpoint
                tool.url = None
            if tool_update.description is not None:
                tool.description = tool_update.description
            old_policy = tool.tool_validation_policy
            policy_was_changed = "tool_validation_policy" in getattr(tool_update, "model_fields_set", ()) and policy_changed(old_policy, tool_update.tool_validation_policy)
            if policy_was_changed:
                await check_policy_permission(db, user_email or modified_by, resource_type="tools", team_id=tool.team_id)
                tool.tool_validation_policy = tool_update.tool_validation_policy
            if tool_update.description is not None or policy_was_changed:
                # The policy decides the tool's state, never whether the edit saves, exactly as a refresh does.
                apply_refusal(tool, admit_stored_tool(tool, self._gateway_tool_validation_policy(db, tool.gateway_id), context="update_tool"))
            if tool_update.title is not None:
                tool.title = tool_update.title
            if tool_update.integration_type is not None:
                tool.integration_type = tool_update.integration_type
            if tool_update.request_type is not None:
                tool.request_type = tool_update.request_type
            original_sigv4_config = tool.sigv4_config
            if import_clear_credentials:
                tool.auth_type = None
                tool.auth_value = None
                tool.sigv4_config = None
                tool.headers = {key: value for key, value in (tool.headers or {}).items() if not is_tool_credential_header_name(key)}
            if tool_update.headers is not None:
                tool.headers = _protect_tool_headers_for_storage(tool_update.headers, existing_headers=tool.headers)
            if tool_update.input_schema is not None:
                tool.input_schema = tool_update.input_schema
            if tool_update.output_schema is not None:
                tool.output_schema = tool_update.output_schema
            if tool_update.annotations is not None:
                tool.annotations = tool_update.annotations
            tool_update_extension_metadata = optional_extension_metadata(getattr(tool_update, "extension_metadata", None))
            if tool_update_extension_metadata is not None:
                validate_extension_metadata(tool_update_extension_metadata)
                tool.extension_metadata = tool_update_extension_metadata
            if tool_update.jsonpath_filter is not None:
                tool.jsonpath_filter = tool_update.jsonpath_filter
            if tool_update.visibility is not None:
                tool.visibility = tool_update.visibility

            if tool_update.auth is not None:
                if tool_update.auth.auth_type is not None:
                    if tool.auth_type == "sigv4" and tool_update.auth.auth_type != "sigv4":
                        tool.sigv4_config = None
                    tool.auth_type = tool_update.auth.auth_type
                if tool_update.auth.auth_value is not None:
                    tool.auth_value = tool_update.auth.auth_value
                if tool.auth_type in ("sigv4", "inherit"):
                    tool.auth_value = None
            update_sigv4_config = getattr(tool_update, "sigv4_config", None)
            if isinstance(update_sigv4_config, dict):
                if tool.auth_type != "sigv4":
                    raise PublicValidationError("sigv4_config requires auth_type 'sigv4'")
                tool.sigv4_config = protect_sigv4_config_sync(dict(update_sigv4_config), tool.sigv4_config)
            elif tool.auth_type == "sigv4" and not tool.sigv4_config and not tool.gateway_id:
                raise PublicValidationError("auth_type 'sigv4' requires sigv4_config when the tool has no gateway")
            if tool.auth_type == "sigv4" and has_query_signature(tool.url):
                raise PublicValidationError("A presigned URL cannot be combined with auth_type 'sigv4'")
            if tool.auth_type == "inherit" and tool.integration_type != "REST":
                raise PublicValidationError("auth_type 'inherit' requires a REST tool")

            # Update tags if provided
            if tool_update.tags is not None:
                tool.tags = tool_update.tags

            # Update modification metadata
            if modified_by is not None:
                tool.modified_by = modified_by
            if modified_from_ip is not None:
                tool.modified_from_ip = modified_from_ip
            if modified_via is not None:
                tool.modified_via = modified_via
            if modified_user_agent is not None:
                tool.modified_user_agent = modified_user_agent

            # Increment version
            if hasattr(tool, "version") and tool.version is not None:
                tool.version += 1
            else:
                tool.version = 1
            logger.info("Update tool: %s (output_schema: %s)", tool.name, tool.output_schema)

            tool.updated_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(tool)
            after_import_commit_sync(notify_dataplane)
            await after_import_commit(self._notify_tool_updated, tool)
            logger.info("Updated tool: %s", tool.name)
            if policy_was_changed:
                after_import_commit_sync(
                    record_policy_change,
                    resource_type="tool",
                    resource_id=tool.id,
                    resource_name=tool.name,
                    team_id=tool.team_id,
                    user_email=user_email or modified_by,
                    old=old_policy,
                    new=tool.tool_validation_policy,
                )

            # Structured logging: Audit trail for tool update
            changes = []
            if tool_update.name:
                changes.append(f"name: {tool_update.name}")
            if tool_update.visibility:
                changes.append(f"visibility: {tool_update.visibility}")
            if tool_update.description:
                changes.append("description updated")

            after_import_commit_sync(
                audit_trail.log_action,
                user_id=user_id or user_email or modified_by or SYSTEM_ACTOR,
                action="update_tool",
                resource_type="tool",
                resource_id=tool.id,
                resource_name=tool.name,
                user_email=user_email,
                team_id=tool.team_id,
                client_ip=modified_from_ip,
                user_agent=modified_user_agent,
                new_values={
                    "name": tool.name,
                    "display_name": tool.display_name,
                    "version": tool.version,
                    **sigv4_audit_values(tool.sigv4_config, original_sigv4_config),
                },
                context={
                    "modified_via": modified_via,
                    "changes": ", ".join(changes) if changes else "metadata only",
                },
            )

            # Structured logging: Log successful tool update
            structured_logger.log(
                level="INFO",
                message="Tool updated successfully",
                event_type="tool_updated",
                component="tool_service",
                user_id=modified_by,
                user_email=user_email,
                team_id=tool.team_id,
                resource_type="tool",
                resource_id=tool.id,
                custom_fields={
                    "tool_name": tool.name,
                    "version": tool.version,
                },
            )

            # Invalidate cache after successful update
            cache = _get_registry_cache()
            await after_import_commit(cache.invalidate_tools)
            tool_lookup_cache = _get_tool_lookup_cache()
            await after_import_commit(tool_lookup_cache.invalidate, old_tool_name, gateway_id=str(old_gateway_id) if old_gateway_id else None, affected_server_ids=affected_server_ids)
            await after_import_commit(tool_lookup_cache.invalidate, tool.name, gateway_id=str(tool.gateway_id) if tool.gateway_id else None, affected_server_ids=affected_server_ids)
            # Also invalidate tags cache since tool tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await after_import_commit(admin_stats_cache.invalidate_tags)

            return self.convert_tool_to_read(tool, requesting_user_email=getattr(tool, "owner_email", None))
        except PermissionError as pe:
            db.rollback()

            # Structured logging: Log permission error
            structured_logger.log(
                level="WARNING",
                message="Tool update failed due to permission error",
                event_type="tool_update_permission_denied",
                component="tool_service",
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=pe,
            )
            raise
        except IntegrityError as ie:
            db.rollback()
            logger.error("IntegrityError during tool update: %s", ie)

            # Structured logging: Log database integrity error
            structured_logger.log(
                level="ERROR",
                message="Tool update failed due to database integrity error",
                event_type="tool_update_failed",
                component="tool_service",
                user_id=modified_by,
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=ie,
            )
            raise ie
        except ToolNotFoundError as tnfe:
            db.rollback()
            logger.error("Tool not found during update: %s", tnfe)

            # Structured logging: Log not found error
            structured_logger.log(
                level="ERROR",
                message="Tool update failed - tool not found",
                event_type="tool_not_found",
                component="tool_service",
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=tnfe,
            )
            raise tnfe
        except ToolNameConflictError as tnce:
            db.rollback()
            logger.error("Tool name conflict during update: %s", tnce)

            # Structured logging: Log name conflict error
            structured_logger.log(
                level="WARNING",
                message="Tool update failed due to name conflict",
                event_type="tool_name_conflict",
                component="tool_service",
                user_id=modified_by,
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=tnce,
            )
            raise tnce
        except ToolValidationError:
            db.rollback()
            raise
        except Exception as ex:
            db.rollback()

            # Structured logging: Log generic tool update failure
            structured_logger.log(
                level="ERROR",
                message="Tool update failed",
                event_type="tool_update_failed",
                component="tool_service",
                user_id=modified_by,
                user_email=user_email,
                resource_type="tool",
                resource_id=tool_id,
                error=ex,
            )
            raise ToolError(f"Failed to update tool: {unexpected_error_detail(ex)}")

    async def _notify_tool_updated(self, tool: DbTool) -> None:
        """
        Notify subscribers of tool update.

        Args:
            tool: Tool updated
        """
        event = {
            "type": "tool_updated",
            "data": {"id": tool.id, "name": tool.name, "url": tool.url, "description": tool.description, "enabled": tool.enabled},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_tool_activated(self, tool: DbTool) -> None:
        """
        Notify subscribers of tool activation.

        Args:
            tool: Tool activated
        """
        event = {
            "type": "tool_activated",
            "data": {"id": tool.id, "name": tool.name, "enabled": tool.enabled, "reachable": tool.reachable},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_tool_deactivated(self, tool: DbTool) -> None:
        """
        Notify subscribers of tool deactivation.

        Args:
            tool: Tool deactivated
        """
        event = {
            "type": "tool_deactivated",
            "data": {"id": tool.id, "name": tool.name, "enabled": tool.enabled, "reachable": tool.reachable},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_tool_offline(self, tool: DbTool) -> None:
        """
        Notify subscribers that tool is offline.

        Args:
            tool: Tool database object
        """
        event = {
            "type": "tool_offline",
            "data": {
                "id": tool.id,
                "name": tool.name,
                "enabled": True,
                "reachable": False,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_tool_deleted(self, tool_info: Dict[str, Any]) -> None:
        """
        Notify subscribers of tool deletion.

        Args:
            tool_info: Dictionary on tool deleted
        """
        event = {
            "type": "tool_deleted",
            "data": tool_info,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def subscribe_events(self) -> AsyncGenerator[Dict[str, Any], None]:
        """Subscribe to tool events via the EventService.

        Yields:
            Tool event messages.
        """
        async for event in self._event_service.subscribe_events():
            yield event

    async def _notify_tool_added(self, tool: DbTool) -> None:
        """
        Notify subscribers of tool addition.

        Args:
            tool: Tool added
        """
        event = {
            "type": "tool_added",
            "data": {
                "id": tool.id,
                "name": tool.name,
                "url": tool.url,
                "description": tool.description,
                "enabled": tool.enabled,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_tool_removed(self, tool: DbTool) -> None:
        """
        Notify subscribers of tool removal (soft delete/deactivation).

        Args:
            tool: Tool removed
        """
        event = {
            "type": "tool_removed",
            "data": {"id": tool.id, "name": tool.name, "enabled": tool.enabled},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _publish_event(self, event: Dict[str, Any]) -> None:
        """
        Publish event to all subscribers via the EventService.

        Args:
            event: Event to publish
        """
        await self._event_service.publish_event(event)

    async def _validate_tool_url(self, url: str) -> None:
        """Validate tool URL is accessible.

        Args:
            url: URL to validate.

        Raises:
            ToolValidationError: If URL validation fails.
        """
        try:
            response = await self._http_client.get(url)
            response.raise_for_status()
        except Exception as e:
            raise ToolValidationError(f"Failed to validate tool URL: {unexpected_error_detail(e)}")

    async def _check_tool_health(self, tool: DbTool) -> bool:
        """Check if tool endpoint is healthy.

        Args:
            tool: Tool to check.

        Returns:
            True if tool is healthy.
        """
        try:
            response = await self._http_client.get(tool.url)
            return response.is_success
        except Exception:
            return False

    # async def event_generator(self) -> AsyncGenerator[Dict[str, Any], None]:
    #     """Generate tool events for SSE.

    #     Yields:
    #         Tool events.
    #     """
    #     queue: asyncio.Queue = asyncio.Queue()
    #     self._event_subscribers.append(queue)
    #     try:
    #         while True:
    #             event = await queue.get()
    #             yield event
    #     finally:
    #         self._event_subscribers.remove(queue)

    # --- Metrics ---
    async def aggregate_metrics(self, db: Session) -> ToolMetrics:
        """
        Aggregate metrics for all tool invocations across all tools.

        Combines recent raw metrics (within retention period) with historical
        hourly rollups for complete historical coverage. Uses in-memory caching
        (10s TTL) to reduce database load under high request rates.

        Args:
            db: Database session

        Returns:
            ToolMetrics: Aggregated metrics computed from raw ToolMetric + ToolMetricsHourly.

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> service = ToolService()
            >>> # Method exists and is callable
            >>> callable(service.aggregate_metrics)
            True
        """
        # Check cache first (if enabled)
        # First-Party
        from mcpgateway.cache.metrics_cache import is_cache_enabled, metrics_cache  # pylint: disable=import-outside-toplevel

        if is_cache_enabled():
            cached = metrics_cache.get("tools")
            if cached is not None:
                return ToolMetrics(**cached)

        # Use combined raw + rollup query for full historical coverage
        # First-Party
        from mcpgateway.services.metrics_query_service import aggregate_metrics_combined  # pylint: disable=import-outside-toplevel

        result = aggregate_metrics_combined(db, "tool")
        metrics = ToolMetrics(
            total_executions=result.total_executions,
            successful_executions=result.successful_executions,
            failed_executions=result.failed_executions,
            failure_rate=result.failure_rate,
            min_response_time=result.min_response_time,
            max_response_time=result.max_response_time,
            avg_response_time=result.avg_response_time,
            last_execution_time=result.last_execution_time,
        )

        # Cache the result as dict for serialization compatibility (if enabled)
        if is_cache_enabled():
            metrics_cache.set("tools", metrics.model_dump())

        return metrics

    async def reset_metrics(self, db: Session, tool_id: Optional[int] = None) -> None:
        """
        Reset all tool metrics by deleting raw and hourly rollup records.

        Args:
            db: Database session
            tool_id: Optional tool ID to reset metrics for a specific tool

        Examples:
            >>> from mcpgateway.services.tool_service import ToolService
            >>> from unittest.mock import MagicMock
            >>> service = ToolService()
            >>> db = MagicMock()
            >>> db.execute = MagicMock()
            >>> db.commit = MagicMock()
            >>> import asyncio
            >>> asyncio.run(service.reset_metrics(db))
        """

        if tool_id:
            db.execute(delete(ToolMetric).where(ToolMetric.tool_id == tool_id))
            db.execute(delete(ToolMetricsHourly).where(ToolMetricsHourly.tool_id == tool_id))
        else:
            db.execute(delete(ToolMetric))
            db.execute(delete(ToolMetricsHourly))
        db.commit()

        # Invalidate metrics cache
        # First-Party
        from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

        metrics_cache.invalidate("tools")
        metrics_cache.invalidate_prefix("top_tools:")

    @staticmethod
    def _a2a_tool_name_holder(db: Session, agent: DbA2AAgent, stored_name: str) -> Optional[DbTool]:
        """Return a tool that already holds the stored tool name in the visibility scope of an agent.

        A public agent conflicts with any public tool. A team agent conflicts with a team tool of the same team.
        The stored tool name is slugified, so ``a2a_router`` and ``a2a-router`` are the same name.
        Only the agent's own visibility scope is checked, the same rule as ``register_tool`` and ``update_tool``:
        a team or private agent does not conflict with a public tool of the same name.

        Args:
            db: Database session.
            agent: A2A agent that needs a tool.
            stored_name: Slugified tool name of the agent.

        Returns:
            The tool that holds the name, or ``None`` when the name is free.

        Examples:
            >>> from unittest.mock import MagicMock
            >>> ToolService._a2a_tool_name_holder(MagicMock(), MagicMock(visibility="private"), "a2a-router") is None
            True
        """
        if agent.visibility == "public":
            query = select(DbTool).where(DbTool.name == stored_name, DbTool.visibility == "public")  # pylint: disable=comparison-with-callable
        elif agent.visibility == "team" and agent.team_id:
            query = select(DbTool).where(DbTool.name == stored_name, DbTool.visibility == "team", DbTool.team_id == agent.team_id)  # pylint: disable=comparison-with-callable
        else:
            return None
        return db.execute(query.limit(1)).scalar_one_or_none()

    async def create_tool_from_a2a_agent(
        self,
        db: Session,
        agent: DbA2AAgent,
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        *,
        user_email: Optional[str] = None,
    ) -> DbTool:
        """Create a tool entry from an A2A agent for virtual server integration.

        Args:
            db: Database session.
            agent: A2A agent to create tool from.
            created_by: Username who created this tool.
            created_from_ip: IP address of creator.
            created_via: Creation method.
            created_user_agent: User agent of creation request.
            token_teams: Caller team scope.
            user_email: Authenticated requester for agent visibility checks.

        Returns:
            The created tool database object.

        Raises:
            ToolNameConflictError: If another tool holds the tool name in the team and owner of the agent, or in its visibility scope.
            ToolError: If the caller cannot see the agent.
        """
        persisted_agent = db.get(DbA2AAgent, agent.id, populate_existing=True, with_for_update=True)
        requester_email = user_email or created_by
        if persisted_agent is None or not agent_visible_to(db, persisted_agent, requester_email, token_teams):
            raise ToolError("A2A tools must be created from an accessible agent")
        agent = persisted_agent

        tool_name = f"a2a_{agent.slug}"
        stored_name = slugify(tool_name)
        # Agent names are unique per team and owner only. Look up the agent's own tool in that scope,
        # so an agent never binds to the tool, endpoint and credentials of another team or owner.
        # original_name also finds the agent's tool after a rename of its custom_name, which changes DbTool.name.
        existing_query = select(DbTool).where(
            or_(DbTool.name == stored_name, DbTool.original_name == tool_name),  # pylint: disable=comparison-with-callable
            DbTool.gateway_id.is_(None),
            DbTool.team_id == agent.team_id,
            DbTool.owner_email == agent.owner_email,
        )
        # The name is not unique in this scope when team_id is NULL, so several rows can match.
        scoped_tools = db.execute(existing_query).scalars().all()
        own_tool = next((tool for tool in scoped_tools if a2a_tool_references_agent(tool, agent.id)), None)
        # A renamed tool that is not this agent's only matches on original_name and no longer holds the name, so it is no conflict.
        # Any conflicting row will do: only the generic error uses it.
        existing_tool = own_tool or next((tool for tool in scoped_tools if tool.name == stored_name), None)

        if existing_tool:
            if (
                not a2a_tool_references_agent(existing_tool, agent.id)
                or existing_tool.owner_email != agent.owner_email
                or existing_tool.team_id != agent.team_id
                or existing_tool.visibility != agent.visibility
                or (agent.tool_id and agent.tool_id != existing_tool.id)
            ):
                raise ToolNameConflictError(existing_tool.name, enabled=existing_tool.enabled, tool_id=existing_tool.id, visibility=existing_tool.visibility)
            agent.tool = existing_tool
            db.commit()
            return existing_tool

        name_holder = self._a2a_tool_name_holder(db, agent, stored_name)
        if name_holder:
            raise ToolNameConflictError(name_holder.name, enabled=name_holder.enabled, tool_id=name_holder.id, visibility=name_holder.visibility)

        # Create tool entry for the A2A agent
        logger.debug("agent.tags: %s for agent: %s (ID: %s)", agent.tags, agent.name, agent.id)

        # Normalize tags: if agent.tags contains dicts like {'id':..,'label':..},
        # extract the human-friendly label. If tags are already strings, keep them.
        normalized_tags: list[str] = []
        for t in agent.tags or []:
            if isinstance(t, dict):
                # Prefer 'label', fall back to 'id' or stringified dict
                normalized_tags.append(t.get("label") or t.get("id") or str(t))
            elif hasattr(t, "label"):
                normalized_tags.append(getattr(t, "label"))
            else:
                normalized_tags.append(str(t))

        # Ensure we include identifying A2A tags
        normalized_tags = normalized_tags + ["a2a", "agent"]

        tool_data = ToolCreate.model_validate(
            {
                "name": tool_name,
                "displayName": generate_display_name(agent.name),
                "url": agent.endpoint_url,
                "description": f"A2A Agent: {agent.description or agent.name}",
                "integration_type": "A2A",
                "request_type": "POST",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "User query", "default": "Hello from ContextForge Admin UI test!"},
                    },
                    "required": ["query"],
                },
                "annotations": {
                    "title": f"A2A Agent: {agent.name}",
                    "a2a_agent_id": agent.id,
                    "a2a_agent_type": agent.agent_type,
                },
                "auth_type": agent.auth_type,
                "auth_value": agent.auth_value,
                "tags": normalized_tags,
            },
            context={"trusted_a2a_agent": True},
        )

        tool_read = await self.register_tool(
            db,
            tool_data,
            created_by=created_by,
            created_from_ip=created_from_ip,
            created_via=created_via or "a2a_integration",
            created_user_agent=created_user_agent,
            team_id=agent.team_id,
            owner_email=agent.owner_email,
            visibility=agent.visibility,
            token_teams=token_teams,
            a2a_agent=agent,
            a2a_requester_email=requester_email,
        )

        # Return the DbTool object for relationship assignment
        tool_db = db.get(DbTool, tool_read.id)
        if tool_db is None:
            raise ToolNotFoundError(f"Tool not found: {tool_name}")
        return tool_db

    async def update_tool_from_a2a_agent(
        self,
        db: Session,
        agent: DbA2AAgent,
        modified_by: Optional[str] = None,
        modified_from_ip: Optional[str] = None,
        modified_via: Optional[str] = None,
        modified_user_agent: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        user_email: Optional[str] = None,
    ) -> Optional[ToolRead]:
        """Update the tool associated with an A2A agent when the agent is updated.

        An agent without a tool, or with a ``tool_id`` that points to no tool, gets a new tool.

        Args:
            db: Database session.
            agent: Updated A2A agent.
            modified_by: Username who modified this tool.
            modified_from_ip: IP address of modifier.
            modified_via: Modification method.
            modified_user_agent: User agent of modification request.
            token_teams: Caller team scope, used when the tool is created.
            user_email: Authenticated requester, used when the tool is created.

        Returns:
            The updated or newly created tool. ``None`` when the linked tool does not reference this agent and is left unchanged.
        """
        tool = db.get(DbTool, agent.tool_id) if agent.tool_id else None
        if not tool:
            if agent.tool_id:
                logger.warning("Tool %s not found for A2A agent %s, creating a new tool", agent.tool_id, agent.id)
                agent.tool_id = None
            tool = await self.create_tool_from_a2a_agent(
                db,
                agent,
                created_by=modified_by,
                created_from_ip=modified_from_ip,
                created_via=modified_via,
                created_user_agent=modified_user_agent,
                token_teams=token_teams,
                user_email=user_email,
            )
            return self.convert_tool_to_read(tool)
        if not a2a_tool_references_agent(tool, agent.id):
            logger.warning("Ignoring invalid tool binding for A2A agent %s", agent.id)
            return None

        # Normalize tags: if agent.tags contains dicts like {'id':..,'label':..},
        # extract the human-friendly label. If tags are already strings, keep them.
        normalized_tags: list[str] = []
        for t in agent.tags or []:
            if isinstance(t, dict):
                # Prefer 'label', fall back to 'id' or stringified dict
                normalized_tags.append(t.get("label") or t.get("id") or str(t))
            elif hasattr(t, "label"):
                normalized_tags.append(getattr(t, "label"))
            else:
                normalized_tags.append(str(t))

        # Ensure we include identifying A2A tags
        normalized_tags = normalized_tags + ["a2a", "agent"]

        # Prepare update data matching the agent's current state
        # IMPORTANT: Preserve the existing tool's visibility to avoid unintentionally
        # making private/team tools public (ToolUpdate defaults to "public")
        # Note: team_id is not a field on ToolUpdate schema, so team assignment is preserved
        # implicitly by not changing visibility (team tools stay team-scoped)
        new_tool_name = f"a2a_{agent.slug}"
        tool_update = ToolUpdate(
            name=new_tool_name,
            custom_name=new_tool_name,  # Also set custom_name to ensure name update works
            displayName=generate_display_name(agent.name),
            url=agent.endpoint_url,
            description=f"A2A Agent: {agent.description or agent.name}",
            auth=AuthenticationValues(auth_type=agent.auth_type, auth_value=agent.auth_value) if agent.auth_type else None,
            tags=normalized_tags,
            visibility=tool.visibility,  # Preserve existing visibility
        )

        # Update the tool
        return await self.update_tool(
            db,
            tool_id=tool.id,
            tool_update=tool_update,
            modified_by=modified_by,
            modified_from_ip=modified_from_ip,
            modified_via=modified_via or "a2a_sync",
            modified_user_agent=modified_user_agent,
            a2a_sync_agent=agent,
        )

    async def delete_tool_from_a2a_agent(self, db: Session, agent: DbA2AAgent, user_email: Optional[str] = None, purge_metrics: bool = False) -> None:
        """Delete the tool associated with an A2A agent when the agent is deleted.

        Args:
            db: Database session.
            agent: The A2A agent being deleted.
            user_email: Email of user performing delete (for ownership check).
            purge_metrics: If True, delete raw + rollup metrics for this tool.
        """
        # Use the tool_id from the agent for efficient lookup
        if not agent.tool_id:
            logger.debug("No tool_id found for A2A agent %s, skipping tool deletion", agent.id)
            return

        tool = db.get(DbTool, agent.tool_id)
        if not tool:
            logger.warning("Tool %s not found for A2A agent %s", agent.tool_id, agent.id)
            return
        if not a2a_tool_references_agent(tool, agent.id):
            logger.warning("Ignoring invalid tool binding for A2A agent %s", agent.id)
            return

        # Delete the tool
        await self.delete_tool(db=db, tool_id=tool.id, user_email=user_email, purge_metrics=purge_metrics)
        logger.info("Deleted tool %s associated with A2A agent %s", tool.id, agent.id)

    async def _call_a2a_agent(self, agent: DbA2AAgent, parameters: Dict[str, Any]):
        """Call an A2A agent directly.

        Args:
            agent: The A2A agent to call.
            parameters: Parameters for the interaction.

        Returns:
            Response from the A2A agent.

        Raises:
            ToolInvocationError: If authentication decryption fails.
            Exception: If the call fails.
        """
        logger.info("Calling A2A agent '%s' at %s with arguments: %s", agent.name, agent.endpoint_url, parameters)

        oauth_headers = await resolve_a2a_agent_oauth_headers(agent.id, agent.name, agent.endpoint_url, agent.auth_type, agent.oauth_config)

        prepared = prepare_a2a_invocation(
            agent_type=agent.agent_type,
            endpoint_url=agent.endpoint_url,
            protocol_version=agent.protocol_version,
            parameters=parameters,
            interaction_type=str(parameters.get("interaction_type", "query")) if isinstance(parameters, dict) else "query",
            auth_type=agent.auth_type,
            auth_value=agent.auth_value,
            auth_query_params=agent.auth_query_params,
            oauth_headers=oauth_headers,
            correlation_id=get_correlation_id(),
            protocol_binding=getattr(agent, "protocol_binding", None),
        )
        logger.info("invoke tool request_data prepared: %s", prepared.request_data)

        try:
            pinned = await prepare_pinned_a2a_invocation(prepared)
        except ValueError as validation_error:
            validation_reason = SecurityValidator.sanitize_log_message(str(validation_error.__cause__ or validation_error))
            logger.warning(
                "A2A helper outbound URL validation failed for agent %s, url=%s, correlation_id=%s: %s",
                SecurityValidator.sanitize_log_message(agent.name),
                prepared.sanitized_endpoint_url,
                get_correlation_id(),
                validation_reason,
            )
            raise ToolInvocationError("Outbound A2A URL blocked by URL policy") from validation_error

        # Make HTTP request to the agent endpoint using an isolated SSRF-sensitive client.
        try:
            async with get_isolated_http_client(follow_redirects=False) as client:
                http_response = await client.post(pinned.endpoint_url, json=prepared.request_data, headers=pinned.headers, extensions=pinned.extensions)
        except Exception as post_error:
            record_a2a_reachability(agent.id, observation_for(post_error))
            raise
        record_a2a_reachability(agent.id, observation_for())

        if http_response.status_code == 200:
            return http_response.json()

        raise Exception(f"HTTP {http_response.status_code}: {http_response.text}")


# Lazy singleton - created on first access, not at module import time.
# This avoids instantiation when only exception classes are imported.
_tool_service_instance = None  # pylint: disable=invalid-name


def __getattr__(name: str):
    """Module-level __getattr__ for lazy singleton creation.

    Args:
        name: The attribute name being accessed.

    Returns:
        The tool_service singleton instance if name is "tool_service".

    Raises:
        AttributeError: If the attribute name is not "tool_service".
    """
    global _tool_service_instance  # pylint: disable=global-statement
    if name == "tool_service":
        if _tool_service_instance is None:
            _tool_service_instance = ToolService()
        return _tool_service_instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
