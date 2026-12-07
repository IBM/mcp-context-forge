# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_protocol.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Helpers for preparing outbound A2A requests across protocol versions.
"""

# Future
from __future__ import annotations

# Standard
import binascii
from dataclasses import dataclass
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional
import uuid

# Third-Party
from cryptography.exceptions import InvalidTag
import orjson

# First-Party
from mcpgateway.common.validators import pin_url_to_resolved_ip, SecurityValidator
from mcpgateway.config import settings
from mcpgateway.utils.services_auth import decode_auth
from mcpgateway.utils.url_auth import apply_query_param_auth, sanitize_url_for_logging

logger = logging.getLogger(__name__)

_A2A_VERSION_HEADER = "A2A-Version"
_V1_DEFAULT_VERSION = "1.0"
_LEGACY_DEFAULT_VERSION = "0.3"
_V1_SEND_MESSAGE_METHOD = "SendMessage"
_LEGACY_SEND_MESSAGE_METHOD = "message/send"

_LEGACY_TO_V1_METHODS = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/list": "ListTasks",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
    "tasks/pushNotificationConfig/set": "CreateTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/get": "GetTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/list": "ListTaskPushNotificationConfigs",
    "tasks/pushNotificationConfig/delete": "DeleteTaskPushNotificationConfig",
    "agent/getAuthenticatedExtendedCard": "GetExtendedAgentCard",
    "agent/getExtendedCard": "GetExtendedAgentCard",
}
_V1_TO_LEGACY_METHODS = {value: key for key, value in _LEGACY_TO_V1_METHODS.items()}
_V1_TO_LEGACY_METHODS["GetExtendedAgentCard"] = "agent/getAuthenticatedExtendedCard"

# v1 wraps each stream event in a `payload` oneof; the legacy event name is the
# kebab-case form of that wrapper. Field names and wrappers follow
# `lf.a2a.v1.StreamResponse` in the A2A 1.x protobuf schema.
_V1_STREAM_TO_LEGACY_EVENT = {
    "task": "task",
    "message": "message",
    "statusUpdate": "status-update",
    "artifactUpdate": "artifact-update",
}

_LEGACY_ROLE_TO_V1 = {"user": "ROLE_USER", "agent": "ROLE_AGENT", "system": "ROLE_SYSTEM"}
_V1_ROLE_TO_LEGACY = {value: key for key, value in _LEGACY_ROLE_TO_V1.items()}
# v0.3 spells these states with hyphens; underscore forms are also accepted on input for peers that send them.
_LEGACY_TASK_STATE_TO_V1 = {
    "submitted": "TASK_STATE_SUBMITTED",
    "working": "TASK_STATE_WORKING",
    "input-required": "TASK_STATE_INPUT_REQUIRED",
    "input_required": "TASK_STATE_INPUT_REQUIRED",
    "completed": "TASK_STATE_COMPLETED",
    "canceled": "TASK_STATE_CANCELED",
    "cancelled": "TASK_STATE_CANCELED",
    "failed": "TASK_STATE_FAILED",
    "auth-required": "TASK_STATE_AUTH_REQUIRED",
    "auth_required": "TASK_STATE_AUTH_REQUIRED",
    "rejected": "TASK_STATE_REJECTED",
}
_V1_TASK_STATE_TO_LEGACY = {
    "TASK_STATE_SUBMITTED": "submitted",
    "TASK_STATE_WORKING": "working",
    "TASK_STATE_INPUT_REQUIRED": "input-required",
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_CANCELED": "canceled",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_AUTH_REQUIRED": "auth-required",
    "TASK_STATE_REJECTED": "rejected",
}

_TERMINAL_TASK_STATES = frozenset({"completed", "failed", "canceled", "rejected"})


def is_terminal_task_state(state: Any) -> bool:
    """Return True when ``state`` is a terminal A2A task state in the 0.3 or 1.0 spelling."""
    normalized = str(state or "").strip().lower().removeprefix("task_state_").replace("-", "_")
    return normalized.replace("cancelled", "canceled") in _TERMINAL_TASK_STATES


@dataclass(frozen=True)
class PreparedA2AInvocation:
    """Prepared outbound A2A invocation payload.

    ``endpoint_url`` is the logical target after auth/query preparation. Do not
    post it directly; local A2A egress must pass through
    ``prepare_pinned_a2a_invocation`` immediately before outbound I/O.
    """

    endpoint_url: str
    sanitized_endpoint_url: str
    headers: Dict[str, str]
    request_data: Dict[str, Any]
    protocol_version_header: str
    uses_jsonrpc: bool
    sensitive_query_param_names: Optional[Dict[str, str]] = None
    # Raw encrypted auth values for Rust-side decryption (never decrypted in Python when Rust delegates).
    base_endpoint_url: Optional[str] = None
    auth_value_encrypted: Optional[str] = None
    auth_query_params_encrypted: Optional[Dict[str, str]] = None
    caller_headers: Optional[Dict[str, str]] = None
    configured_headers: Optional[Dict[str, str]] = None
    correlation_id: Optional[str] = None


@dataclass(frozen=True)
class PinnedA2AInvocation:
    """A prepared A2A invocation target after connection-time URL pinning."""

    endpoint_url: str
    headers: Dict[str, str]
    extensions: Dict[str, str]


def _normalize_headers(headers: Optional[Mapping[str, str]]) -> Dict[str, tuple[str, str]]:
    """Return one header per case-insensitive name, keeping the final value."""
    normalized: Dict[str, tuple[str, str]] = {}
    for key, value in (headers or {}).items():
        header_name = str(key)
        normalized[header_name.lower()] = (header_name, str(value))
    return normalized


def _header_dict(headers: Dict[str, tuple[str, str]]) -> Dict[str, str]:
    """Convert normalized headers to an HTTP header mapping."""
    return dict(headers.values())


def _set_header(headers: Dict[str, tuple[str, str]], name: str, value: str) -> None:
    """Set a header with case-insensitive replacement."""
    headers[name.lower()] = (name, value)


def resolve_a2a_headers(
    *,
    caller_headers: Optional[Mapping[str, str]],
    configured_headers: Optional[Mapping[str, str]],
    plugin_input_headers: Optional[Mapping[str, str]],
    plugin_output_headers: Optional[Mapping[str, str]],
    uses_jsonrpc: bool,
    protocol_version_header: str,
    correlation_id: Optional[str],
) -> Dict[str, str]:
    """Resolve outbound A2A headers from caller, agent, plugin, and protocol sources."""
    caller = _normalize_headers(caller_headers)
    configured = _normalize_headers(configured_headers)
    plugin = _normalize_headers(plugin_output_headers)

    if plugin_output_headers is not None:
        for header_name in _normalize_headers(plugin_input_headers):
            returned = plugin.get(header_name)
            if returned is None or returned[1] == "":
                caller.pop(header_name, None)

    headers = dict(caller)
    headers.update(configured)

    if plugin_output_headers is not None:
        authorization = plugin.get("authorization")
        authorization_removed = authorization is not None and authorization[1] == ""
        for header_name, (name, value) in plugin.items():
            if value:
                headers[header_name] = (name, value)
        if authorization_removed:
            headers.pop("authorization", None)

    _set_header(headers, "Content-Type", "application/json")
    if correlation_id:
        _set_header(headers, "X-Correlation-ID", correlation_id)
    if uses_jsonrpc:
        _set_header(headers, _A2A_VERSION_HEADER, protocol_version_header)
        headers.setdefault("accept", ("Accept", "application/json, text/event-stream"))

    headers.pop("x-vault-tokens", None)
    return _header_dict(headers)


async def prepare_pinned_a2a_invocation(prepared: PreparedA2AInvocation, field_name: str = "A2A agent URL") -> PinnedA2AInvocation:
    """Validate and IP-pin a prepared A2A invocation immediately before I/O.

    Args:
        prepared: Prepared A2A invocation containing the final logical URL.
        field_name: Human-readable URL field name for validator errors.

    Returns:
        Pinned outbound URL, headers, and HTTPX request extensions.

    Raises:
        ValueError: If the outbound A2A target is blocked by URL policy.
    """
    try:
        validated_target = await SecurityValidator.validate_url_for_connection_pinning(prepared.endpoint_url, field_name)
    except ValueError as exc:
        raise ValueError("Outbound A2A URL blocked by URL policy") from exc

    resolved_ip = validated_target.get("resolved_ip")
    original_hostname = validated_target.get("hostname")
    original_authority = validated_target.get("original_authority")
    if settings.ssrf_protection_enabled and not (resolved_ip and original_hostname and original_authority):
        raise ValueError("Outbound A2A URL blocked by URL policy")

    if not (resolved_ip and original_hostname and original_authority):
        return PinnedA2AInvocation(endpoint_url=prepared.endpoint_url, headers=dict(prepared.headers), extensions={})

    headers = {key: value for key, value in prepared.headers.items() if key.lower() != "host"}
    # HTTPX/httpcore maps Host to HTTP/2 :authority, so keep the original
    # authority here even when the pinned URL uses the resolved IP.
    headers["Host"] = original_authority
    return PinnedA2AInvocation(
        endpoint_url=pin_url_to_resolved_ip(prepared.endpoint_url, resolved_ip),
        headers=headers,
        extensions={"sni_hostname": original_hostname},
    )


def _strip_version_prefix(version: str) -> str:
    """Strip a leading ``v`` or ``V`` prefix from a version string."""
    if version and version[0] in ("v", "V"):
        return version[1:]
    return version


def is_v1_a2a_protocol(protocol_version: Optional[str]) -> bool:
    """Return whether the configured protocol version should use A2A v1 semantics."""
    normalized = _strip_version_prefix(str(protocol_version or "").strip())
    if not normalized:
        return True
    parts = [part for part in normalized.split(".") if part != ""]
    if not parts:
        return True
    try:
        return int(parts[0]) >= 1
    except ValueError:
        return normalized.startswith("1")


def normalize_a2a_version_header(protocol_version: Optional[str]) -> str:
    """Return the canonical A2A-Version header value for the target protocol."""
    normalized = _strip_version_prefix(str(protocol_version or "").strip())
    if not normalized:
        return _V1_DEFAULT_VERSION

    parts = [part for part in normalized.split(".") if part != ""]
    if not parts:
        return _V1_DEFAULT_VERSION
    if len(parts) == 1:
        if parts[0].isdigit():
            return f"{parts[0]}.0"
        return normalized
    return f"{parts[0]}.{parts[1]}"


def is_jsonrpc_a2a_agent(agent_type: Optional[str], endpoint_url: Optional[str], protocol_binding: Optional[str] = None) -> bool:
    """Return whether the registered agent should be invoked as JSON-RPC A2A.

    A stored ``protocol_binding`` decides. Agents without one fall back to the ``agent_type`` and trailing slash heuristic.

    Args:
        agent_type: Registered agent type.
        endpoint_url: Registered endpoint URL.
        protocol_binding: Stored binding, ``jsonrpc`` or ``http_json``, or ``None`` when not set.

    Returns:
        bool: True when the agent is invoked with a JSON-RPC body.
    """
    if protocol_binding in {"jsonrpc", "http_json"}:
        return protocol_binding == "jsonrpc"
    return str(agent_type or "").lower() in {"generic", "jsonrpc"} or str(endpoint_url or "").endswith("/")


def normalize_a2a_method(method: Optional[str], protocol_version: Optional[str]) -> str:
    """Map method names between A2A v0.3 and v1."""
    candidate = str(method or "").strip()
    if not candidate:
        return _V1_SEND_MESSAGE_METHOD if is_v1_a2a_protocol(protocol_version) else _LEGACY_SEND_MESSAGE_METHOD

    if is_v1_a2a_protocol(protocol_version):
        return _LEGACY_TO_V1_METHODS.get(candidate, candidate)
    return _V1_TO_LEGACY_METHODS.get(candidate, candidate)


def _normalize_role(role: Any, protocol_version: Optional[str]) -> Any:
    """Normalize an A2A message role between v1 and legacy protocol forms."""
    value = str(role or "").strip()
    if not value:
        return role
    if is_v1_a2a_protocol(protocol_version):
        return _LEGACY_ROLE_TO_V1.get(value.lower(), value)
    return _V1_ROLE_TO_LEGACY.get(value, value.lower())


def _normalize_part(part: Any, protocol_version: Optional[str]) -> Any:
    """Normalize an A2A message part between v1 and legacy protocol forms."""
    if not isinstance(part, Mapping):
        return part

    source = dict(part)
    discriminator = source.pop("kind", None) or source.pop("type", None)
    if is_v1_a2a_protocol(protocol_version):
        # V1 uses protobuf oneof — field presence is the discriminator.
        # No explicit "kind" or "type" field in the wire format.
        return source

    target = dict(source)
    if discriminator:
        target["kind"] = discriminator
        return target
    if "text" in target:
        target["kind"] = "text"
    elif "data" in target:
        target["kind"] = "data"
    elif any(key in target for key in ("file", "fileId", "uri", "url")):
        target["kind"] = "file"
    return target


def _normalize_task_state(state: Any, protocol_version: Optional[str]) -> Any:
    """Normalize an A2A task state between v1 and legacy protocol forms.

    Unknown states (not in the spec FSM) are passed through unchanged for
    forward-compatibility with future spec additions, but we log a warning
    so operators can see drift.  Per CLAUDE.md the domain-level
    ``A2ATaskState`` enum defines the canonical set.
    """
    value = str(state or "").strip()
    if not value:
        return state
    if is_v1_a2a_protocol(protocol_version):
        mapped = _LEGACY_TASK_STATE_TO_V1.get(value.lower())
        if mapped is None:
            logger.warning("Unknown A2A legacy task state %r — passing through unchanged", value)
            return value
        return mapped
    mapped = _V1_TASK_STATE_TO_LEGACY.get(value)
    if mapped is None:
        logger.warning("Unknown A2A v1 task state %r — passing through unchanged", value)
        return value.lower()
    return mapped


def _normalize_message(message: Any, protocol_version: Optional[str]) -> Any:
    """Normalize an A2A message object for the target protocol version."""
    if not isinstance(message, Mapping):
        return message

    target = dict(message)
    if is_v1_a2a_protocol(protocol_version):
        target.pop("kind", None)
    else:
        target.setdefault("kind", "message")
    if "role" in target:
        target["role"] = _normalize_role(target["role"], protocol_version)
    if isinstance(target.get("parts"), list):
        target["parts"] = [_normalize_part(part, protocol_version) for part in target["parts"]]
    return target


def _normalize_task_status(status: Any, protocol_version: Optional[str]) -> Any:
    """Normalize an A2A task status for the target protocol version."""
    if isinstance(status, str):
        return _normalize_task_state(status, protocol_version)
    if not isinstance(status, Mapping):
        return status

    target = dict(status)
    if "state" in target:
        target["state"] = _normalize_task_state(target["state"], protocol_version)
    if "message" in target:
        target["message"] = _normalize_message(target["message"], protocol_version)
    return target


def _normalize_task(task: Any, protocol_version: Optional[str]) -> Any:
    """Normalize an A2A task object for the target protocol version."""
    if not isinstance(task, Mapping):
        return task

    target = dict(task)
    if is_v1_a2a_protocol(protocol_version):
        target.pop("kind", None)
    else:
        target.setdefault("kind", "task")
    if "status" in target:
        target["status"] = _normalize_task_status(target["status"], protocol_version)
    if isinstance(target.get("history"), list):
        target["history"] = [_normalize_message(item, protocol_version) if isinstance(item, Mapping) else item for item in target["history"]]
    if isinstance(target.get("artifacts"), list):
        normalized_artifacts = []
        for artifact in target["artifacts"]:
            if not isinstance(artifact, Mapping):
                normalized_artifacts.append(artifact)
                continue
            normalized_artifact = dict(artifact)
            if is_v1_a2a_protocol(protocol_version):
                normalized_artifact.pop("kind", None)
            else:
                normalized_artifact.setdefault("kind", "artifact")
            if isinstance(normalized_artifact.get("parts"), list):
                normalized_artifact["parts"] = [_normalize_part(part, protocol_version) for part in normalized_artifact["parts"]]
            normalized_artifacts.append(normalized_artifact)
        target["artifacts"] = normalized_artifacts
    return target


def normalize_a2a_params(params: Any, protocol_version: Optional[str]) -> Any:
    """Normalize A2A request params for the target protocol version."""
    if not isinstance(params, Mapping):
        return params

    normalized: Dict[str, Any] = {}
    for key, value in dict(params).items():
        if key == "message":
            normalized[key] = _normalize_message(value, protocol_version)
        elif key in {"history", "messages"} and isinstance(value, list):
            normalized[key] = [_normalize_message(item, protocol_version) if isinstance(item, Mapping) else item for item in value]
        elif key == "task":
            normalized[key] = _normalize_task(value, protocol_version)
        elif key == "status":
            normalized[key] = _normalize_task_status(value, protocol_version)
        else:
            normalized[key] = value
    return normalized


def _build_default_message(query: str, protocol_version: Optional[str], message_id: Optional[str] = None) -> Dict[str, Any]:
    """Build a default user message in the appropriate protocol format."""
    target_message_id = message_id or f"contextforge-{uuid.uuid4().hex}"
    if is_v1_a2a_protocol(protocol_version):
        return {
            "messageId": target_message_id,
            "role": "ROLE_USER",
            "parts": [{"text": query}],
        }
    return {
        "kind": "message",
        "messageId": target_message_id,
        "role": "user",
        "parts": [{"kind": "text", "text": query}],
    }


def build_a2a_jsonrpc_request(parameters: Dict[str, Any], protocol_version: Optional[str]) -> Dict[str, Any]:
    """Build a JSON-RPC A2A request body for the target protocol version."""
    payload = dict(parameters or {})
    request_id = payload.pop("id", 1)

    if "jsonrpc" in payload and "method" in payload:
        method = normalize_a2a_method(payload.get("method"), protocol_version)
        params = normalize_a2a_params(payload.get("params", {}), protocol_version)
        return {"jsonrpc": "2.0", "method": method, "params": params, "id": request_id}

    explicit_params = payload.pop("params", None)
    explicit_message = payload.pop("message", None)
    method = normalize_a2a_method(payload.pop("method", None), protocol_version)

    if explicit_params is not None:
        params = explicit_params
    elif explicit_message is not None:
        params = {"message": explicit_message}
    elif isinstance(payload.get("query"), str):
        query = str(payload.pop("query"))
        message_id = str(payload.pop("messageId", "")) or None
        params = dict(payload)
        params["message"] = _build_default_message(query, protocol_version, message_id=message_id)
    elif isinstance(payload.get("text"), str):
        text = str(payload.pop("text"))
        message_id = str(payload.pop("messageId", "")) or None
        params = dict(payload)
        params["message"] = _build_default_message(text, protocol_version, message_id=message_id)
    else:
        params = payload

    return {
        "jsonrpc": "2.0",
        "method": method,
        "params": normalize_a2a_params(params, protocol_version),
        "id": request_id,
    }


def prepare_a2a_invocation(
    *,
    agent_type: Optional[str],
    endpoint_url: str,
    protocol_version: Optional[str],
    parameters: Optional[Dict[str, Any]],
    interaction_type: str,
    auth_type: Optional[str] = None,
    auth_value: Any = None,
    auth_query_params: Optional[Dict[str, str]] = None,
    oauth_headers: Optional[Mapping[str, str]] = None,
    base_headers: Optional[Mapping[str, str]] = None,
    plugin_input_headers: Optional[Mapping[str, str]] = None,
    plugin_output_headers: Optional[Mapping[str, str]] = None,
    correlation_id: Optional[str] = None,
    protocol_binding: Optional[str] = None,
) -> PreparedA2AInvocation:
    """Prepare endpoint, headers, and request body for an outbound A2A invocation."""
    caller_headers = {str(key): str(value) for key, value in dict(base_headers or {}).items()}
    configured_headers: Dict[str, str] = {}

    if auth_type in {"basic", "bearer", "authheaders", "api_key"} and auth_value:
        if isinstance(auth_value, str):
            if auth_type == "api_key":
                # For api_key, try to decode from base64 first, but fall back to using raw value
                try:
                    decoded = decode_auth(auth_value)
                    if isinstance(decoded, Mapping):
                        # Extract the actual key value from the decoded dict
                        api_key = next(iter(decoded.values())) if decoded else auth_value
                        configured_headers["Authorization"] = f"Bearer {api_key}"
                    else:
                        # Fallback if decode returns a string directly
                        configured_headers["Authorization"] = f"Bearer {decoded}"
                except (InvalidTag, binascii.Error, orjson.JSONDecodeError, IndexError, ValueError):
                    # If decoding fails (corrupted data, wrong key, invalid encoding, truncated input,
                    # or invalid nonce/cipher parameters), use the raw value as the API key
                    #
                    # Keep backward compatibility with older raw API key rows.
                    configured_headers["Authorization"] = f"Bearer {auth_value}"
            else:
                decoded = decode_auth(auth_value)
                if not isinstance(decoded, Mapping):
                    raise ValueError("Decoded A2A authentication payload must be a mapping")
                configured_headers.update({str(key): str(value) for key, value in decoded.items()})
        elif isinstance(auth_value, Mapping):
            if auth_type == "api_key":
                # Extract the actual key value from the mapping
                api_key = next(iter(auth_value.values()), "") if auth_value else ""
                configured_headers["Authorization"] = f"Bearer {api_key}"
            else:
                configured_headers.update({str(key): str(value) for key, value in auth_value.items()})

    if oauth_headers:
        configured_headers.update({str(key): str(value) for key, value in oauth_headers.items()})

    auth_query_params_decrypted: Dict[str, str] = {}
    target_endpoint_url = endpoint_url
    if auth_type == "query_param" and auth_query_params:
        for param_key, encrypted_value in auth_query_params.items():
            if not encrypted_value:
                continue
            try:
                decrypted = decode_auth(encrypted_value)
                auth_query_params_decrypted[str(param_key)] = str(decrypted.get(param_key, ""))
            except (InvalidTag, binascii.Error, orjson.JSONDecodeError, IndexError, ValueError) as exc:
                # Fail closed: matches the header-path behavior in a2a_service.invoke_agent.
                # Silently dropping the credential and sending the request unauthenticated
                # can reach the agent as an anonymous call with unpredictable results.
                logger.warning("Failed to decrypt query param %r for A2A agent invocation", param_key)
                raise ValueError(f"Failed to decrypt query_param authentication for {param_key!r}") from exc
        if auth_query_params_decrypted:
            target_endpoint_url = apply_query_param_auth(target_endpoint_url, auth_query_params_decrypted)

    uses_jsonrpc = is_jsonrpc_a2a_agent(agent_type, endpoint_url, protocol_binding)
    protocol_version_header = normalize_a2a_version_header(protocol_version)
    headers = resolve_a2a_headers(
        caller_headers=caller_headers,
        configured_headers=configured_headers,
        plugin_input_headers=plugin_input_headers,
        plugin_output_headers=plugin_output_headers,
        uses_jsonrpc=uses_jsonrpc,
        protocol_version_header=protocol_version_header,
        correlation_id=correlation_id,
    )
    if uses_jsonrpc:
        request_data = build_a2a_jsonrpc_request(parameters or {}, protocol_version)
    else:
        request_data = {
            "interaction_type": interaction_type,
            "parameters": parameters or {},
            "protocol_version": protocol_version or (_V1_DEFAULT_VERSION if is_v1_a2a_protocol(protocol_version) else _LEGACY_DEFAULT_VERSION),
        }

    sanitized_endpoint_url = sanitize_url_for_logging(target_endpoint_url, auth_query_params_decrypted or None)
    return PreparedA2AInvocation(
        endpoint_url=target_endpoint_url,
        sanitized_endpoint_url=sanitized_endpoint_url,
        headers=headers,
        request_data=request_data,
        protocol_version_header=protocol_version_header,
        uses_jsonrpc=uses_jsonrpc,
        sensitive_query_param_names=auth_query_params_decrypted or None,
        base_endpoint_url=endpoint_url,
        auth_value_encrypted=auth_value if isinstance(auth_value, str) and auth_type in {"basic", "bearer", "authheaders", "api_key"} else None,
        auth_query_params_encrypted=dict(auth_query_params) if auth_type == "query_param" and auth_query_params else None,
        caller_headers=caller_headers,
        configured_headers=configured_headers,
        correlation_id=correlation_id,
    )


def is_event_stream(content_type: Optional[str]) -> bool:
    """Report whether a response content type carries an SSE stream.

    Args:
        content_type: Value of the response ``Content-Type`` header.

    Returns:
        bool: True for ``text/event-stream``, ignoring any charset or parameters.

    Examples:
        >>> is_event_stream("text/event-stream")
        True
        >>> is_event_stream("text/event-stream; charset=utf-8")
        True
        >>> is_event_stream("application/json")
        False
        >>> is_event_stream(None)
        False
    """
    return str(content_type or "").split(";", 1)[0].strip().lower() == "text/event-stream"


def decode_sse_event(payload: str) -> Optional[Dict[str, Any]]:
    """Decode the JSON payload of one SSE ``data:`` event.

    A malformed or non-JSON frame is skipped rather than aborting the stream, so a
    single bad event from an agent cannot destroy an answer already received.

    Args:
        payload: Text following the ``data:`` field, or an empty string.

    Returns:
        Optional[Dict[str, Any]]: Decoded event, or ``None`` when empty or not a JSON object.

    Examples:
        >>> decode_sse_event('{"a": 1}')
        {'a': 1}
        >>> decode_sse_event("[1, 2]") is None
        True
        >>> decode_sse_event("not json") is None
        True
    """
    payload = str(payload or "").strip()
    if not payload:
        return None
    try:
        event = orjson.loads(payload)
    except orjson.JSONDecodeError:
        logger.debug("Skipping non-JSON A2A SSE data frame")
        return None
    return event if isinstance(event, dict) else None


def parse_sse_events(lines: Iterable[str]) -> List[Dict[str, Any]]:
    """Decode the ``data:`` payloads of an SSE body into JSON events.

    A blank line terminates an event, and the SSE specification joins the ``data:``
    lines of one event with newlines, so they are reassembled before parsing.
    Comment lines (``:``, used for keep-alives) and the redundant ``event:``/``id:``
    fields are skipped because A2A names the event inside its payload. A frame that
    does not decode to a JSON object is dropped rather than aborting the read, so one
    malformed event cannot destroy an answer already received.

    Args:
        lines: The raw lines of an SSE body, in order.

    Returns:
        List[Dict[str, Any]]: Decoded payloads in the order they arrived.

    Examples:
        >>> parse_sse_events(['data: {"a": 1}', '', ': keep-alive', 'data: {"b": 2}', ''])
        [{'a': 1}, {'b': 2}]
        >>> parse_sse_events(['data: {"a":', 'data:  1}', ''])
        [{'a': 1}]
        >>> parse_sse_events(['event: status-update', 'data: {"a": 1}', ''])
        [{'a': 1}]
        >>> parse_sse_events(["data: not json", ""])
        []
    """
    events: List[Dict[str, Any]] = []
    pending_data: List[str] = []

    def flush() -> None:
        """Decode the payload accumulated for one event."""
        payload = "\n".join(pending_data)
        event = decode_sse_event(payload)
        if event:
            events.append(event)
        elif len(pending_data) > 1:
            # A stream that omits the blank-line separator puts each JSON object on
            # its own data line, which the joined payload cannot decode. Decode those
            # lines individually rather than discarding an answer that did arrive.
            events.extend(chunk for chunk in (decode_sse_event(line) for line in pending_data) if chunk)
        pending_data.clear()

    for line in lines:
        line = str(line or "")
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            pending_data.append(line[5:].strip())
            continue
        if not line.strip() and pending_data:
            flush()

    if pending_data:
        flush()
    return events


def dump_agent_skills(skills: Any) -> list[Dict[str, Any]]:
    """Serialize validated skill models into the dicts stored on the agent row.

    Args:
        skills: Iterable of ``A2AAgentSkill`` models.

    Returns:
        list[Dict[str, Any]]: One dict per skill, including extra fields.

    Examples:
        >>> from mcpgateway.schemas import A2AAgentSkill
        >>> dump_agent_skills([A2AAgentSkill(id="a", name="n", description="d", tags=[])])
        [{'id': 'a', 'name': 'n', 'description': 'd', 'tags': []}]
    """
    return [skill.model_dump() for skill in skills]


def get_agent_skills(agent: Any) -> list[Dict[str, Any]]:
    """Return the skills an agent publishes.

    Reads the ``skills`` column first. Agents created before the column existed
    keep their skills in ``capabilities["skills"]``, which serves as the fallback.
    An explicit empty ``skills`` list is authoritative: the agent publishes no
    skills and the fallback does not apply. A non-list value logs a warning and
    yields an empty list.

    Args:
        agent: Agent row with ``skills`` and ``capabilities`` attributes.

    Returns:
        list[Dict[str, Any]]: Skill entries in ``A2AAgentSkill`` shape, or an empty list when none are declared.

    Examples:
        >>> from types import SimpleNamespace
        >>> get_agent_skills(SimpleNamespace(skills=[{"id": "a"}], capabilities={"skills": [{"id": "b"}]}))
        [{'id': 'a'}]
        >>> get_agent_skills(SimpleNamespace(skills=None, capabilities={"skills": [{"id": "b"}]}))
        [{'id': 'b'}]
        >>> get_agent_skills(SimpleNamespace(skills=None, capabilities=None))
        []
    """
    skills = getattr(agent, "skills", None)
    if isinstance(skills, list):
        return skills
    capabilities = getattr(agent, "capabilities", None)
    legacy = capabilities.get("skills") if isinstance(capabilities, dict) else None
    if isinstance(legacy, list):
        return legacy
    if skills is not None or legacy is not None:
        logger.warning("Ignoring malformed skills value for A2A agent %s", getattr(agent, "id", None))
    return []


def _normalize_stream_event(event: Mapping[str, Any], protocol_version: Optional[str]) -> Optional[Dict[str, Any]]:
    """Normalize one A2A stream event to the legacy event shape used for aggregation.

    Args:
        event: Decoded SSE event from the agent.
        protocol_version: Protocol version the request was sent with.

    Returns:
        Optional[Dict[str, Any]]: Normalized event, or ``None`` when there is nothing to fold in.
    """
    if not isinstance(event, Mapping):
        return None
    if not is_v1_a2a_protocol(protocol_version):
        return dict(event)
    for wrapper, kind in _V1_STREAM_TO_LEGACY_EVENT.items():
        if wrapper in event:
            normalized = {key: value for key, value in event.items() if key != wrapper}
            payload = event[wrapper]
            normalized.update(payload if isinstance(payload, Mapping) else {})
            normalized["kind"] = kind
            return normalized
    return dict(event)


def aggregate_a2a_stream(
    events: List[Dict[str, Any]],
    *,
    request_id: Any = 1,
    protocol_version: Optional[str] = None,
    fallback_state: str = "completed",
) -> Dict[str, Any]:
    """Fold A2A stream events into one JSON-RPC response envelope.

    Streaming agents answer with incremental events. A ``task`` event is a full
    snapshot and supersedes what came before it. Status events set the task state and
    may carry their own message parts; artifact events append to, or with
    ``append: false`` replace, the parts of the artifact they name. The result is a
    single Task (or the final Message when the agent streamed a message and never
    opened a task) so downstream handling matches a non-streaming reply.

    Args:
        events: Decoded SSE payloads, in arrival order. JSON-RPC error events are ignored.
        request_id: JSON-RPC id to echo back on the aggregated response.
        protocol_version: Protocol version the request was sent with.
        fallback_state: State to report when no status event arrived.

    Returns:
        Dict[str, Any]: JSON-RPC envelope wrapping the aggregated Task or Message.

    Examples:
        >>> aggregate_a2a_stream([], request_id=7)["result"]["task"]["status"]["state"]
        'completed'
        >>> aggregate_a2a_stream([], request_id=7)["id"]
        7
        >>> aggregate_a2a_stream([], request_id=7, protocol_version="0.3")["result"]["status"]["state"]
        'completed'
    """
    message: Optional[Dict[str, Any]] = None
    task_id: Optional[str] = None
    context_id: Optional[str] = None
    artifacts: Dict[str, Dict[str, Any]] = {}
    artifact_order: List[str] = []
    status_messages: List[Dict[str, Any]] = []
    history: List[Any] = []
    state = fallback_state
    is_v1 = is_v1_a2a_protocol(protocol_version)
    stream_error: Optional[Dict[str, Any]] = None

    for raw_event in events:
        if not isinstance(raw_event, Mapping):
            continue
        if isinstance(raw_event.get("error"), Mapping):
            stream_error = dict(raw_event["error"])
            logger.warning("Ignoring JSON-RPC error event received on the A2A stream")
            continue
        event = _normalize_stream_event(raw_event.get("result") or raw_event, protocol_version)
        if not event:
            continue

        task_id = event.get("taskId") or event.get("task_id") or event.get("id") or task_id
        context_id = event.get("contextId") or event.get("context_id") or context_id

        kind = str(event.get("kind") or "").strip().lower()
        if kind == "task":
            # A full Task snapshot supersedes the incremental events before it.
            artifacts.clear()
            artifact_order.clear()
            history = list(event.get("history") or [])
            for snapshot in event.get("artifacts") or []:
                if isinstance(snapshot, Mapping):
                    snapshot_id = str(snapshot.get("artifactId") or snapshot.get("artifact_id") or len(artifact_order))
                    artifacts[snapshot_id] = dict(snapshot)
                    artifact_order.append(snapshot_id)
        elif kind == "message":
            message = {key: value for key, value in event.items() if key != "kind"}
            message.setdefault("kind", "message")
        else:
            artifact = event.get("artifact")
            if isinstance(artifact, Mapping):
                artifact_id = str(artifact.get("artifactId") or artifact.get("artifact_id") or len(artifact_order))
                if artifact_id not in artifacts:
                    artifacts[artifact_id] = {key: value for key, value in artifact.items() if key not in {"artifactId", "artifact_id", "parts"}}
                    artifacts[artifact_id]["artifactId"] = artifact_id
                    artifacts[artifact_id]["parts"] = []
                    artifact_order.append(artifact_id)
                parts = artifact.get("parts") or []
                if artifact.get("append", event.get("append", True)) is False:
                    artifacts[artifact_id]["parts"] = list(parts)
                else:
                    artifacts[artifact_id]["parts"].extend(parts)

        status = event.get("status")
        if isinstance(status, Mapping):
            if status.get("state"):
                state = status["state"]
            status_message = status.get("message")
            if isinstance(status_message, Mapping):
                status_messages.append(dict(status_message))

    if task_id is None and message is None and stream_error is not None:
        # The stream carried only an error, e.g. an agent that does not support
        # streaming. Surface the agent's own error rather than fabricating an empty
        # task that would read as a successful answer with no content.
        return {"jsonrpc": "2.0", "error": stream_error, "id": request_id}

    if task_id is None and message is not None:
        if is_v1:
            message.pop("kind", None)
            # A 1.x SendMessageResponse is a oneof: the payload is named by its field.
            message = {"message": message}
        return {"jsonrpc": "2.0", "result": message, "id": request_id}

    result: Dict[str, Any] = {
        "id": task_id,
        "contextId": context_id,
        "status": {"state": state},
        "artifacts": [artifacts[artifact_id] for artifact_id in artifact_order],
    }
    if not is_v1:
        result["kind"] = "task"
    history.extend(status_messages)
    if history:
        result["history"] = history
    if is_v1:
        # A 1.x SendMessageResponse is a oneof, so the non-streaming path returns
        # {"task": {...}}. Wrap the aggregated task the same way, otherwise the
        # same agent answers with two different shapes depending on the method.
        result = {"task": result}
    return {"jsonrpc": "2.0", "result": result, "id": request_id}


# JSON-RPC methods that answer with an event stream. The A2A specification names
# the streaming method ``message/stream``; the gRPC-derived SDKs spell it
# ``SendStreamingMessage``, and ``tasks/resubscribe`` is the streaming
# counterpart of ``tasks/get``. The gateway forwards whichever spelling the
# client used, so every alias has to be recognized here.
STREAMING_A2A_METHODS = frozenset({"message/stream", "sendstreamingmessage", "tasks/resubscribe"})


def is_streaming_method(method: Optional[str]) -> bool:
    """Report whether a JSON-RPC method is answered with an event stream.

    Args:
        method: The JSON-RPC ``method`` value from the inbound request.

    Returns:
        bool: True when the agent replies with ``text/event-stream``.

    Examples:
        >>> is_streaming_method("message/stream")
        True
        >>> is_streaming_method("SendStreamingMessage")
        True
        >>> is_streaming_method("tasks/resubscribe")
        True
        >>> is_streaming_method("message/send")
        False
        >>> is_streaming_method(None)
        False
    """
    return str(method or "").strip().lower() in STREAMING_A2A_METHODS


def format_sse_frame(payload: Any) -> bytes:
    r"""Encode one JSON payload as an SSE ``data:`` frame.

    Used to put a reply that arrived as a single JSON body onto a stream, and to
    report an error once the response headers have already been sent.

    Args:
        payload: JSON-serializable object to send.

    Returns:
        bytes: The frame, terminated by the blank line that ends an SSE event.

    Examples:
        >>> format_sse_frame({"a": 1})
        b'data: {"a":1}\n\n'
    """
    return b"data: " + orjson.dumps(payload) + b"\n\n"


def format_sse_error(code: int, message: str, request_id: Any = None) -> bytes:
    r"""Encode a JSON-RPC error as an SSE frame.

    A streaming response commits its ``200`` status and headers with the first
    byte, so a failure discovered afterwards can only be reported in-band.

    Args:
        code: JSON-RPC error code.
        message: Human-readable error message.
        request_id: JSON-RPC id to echo back; omitted for notifications.

    Returns:
        bytes: The frame, terminated by the blank line that ends an SSE event.

    Examples:
        >>> format_sse_error(-32001, "gone", 7)
        b'data: {"jsonrpc":"2.0","error":{"code":-32001,"message":"gone"},"id":7}\n\n'
        >>> b'"id"' in format_sse_error(-32603, "boom")
        False
    """
    error: Dict[str, Any] = {"jsonrpc": "2.0", "error": {"code": code, "message": message}}
    if request_id is not None:
        error["id"] = request_id
    return format_sse_frame(error)
