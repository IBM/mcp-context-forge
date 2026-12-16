# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_protocol.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Helpers for preparing outbound A2A requests and reading A2A responses across protocol versions.
"""

# Future
from __future__ import annotations

# Standard
import binascii
from dataclasses import dataclass
import logging
from typing import Any, Dict, List, Mapping, Optional
import uuid

# Third-Party
from cryptography.exceptions import InvalidTag
import orjson

# First-Party
from mcpgateway.common.validators import pin_url_to_resolved_ip, SecurityValidator
from mcpgateway.config import settings
from mcpgateway.utils.services_auth import decode_auth
from mcpgateway.utils.trace_redaction import redact_sensitive_fields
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


_MIN_CREDENTIAL_ANSWER_LENGTH = 16
ANSWER_REDACTION = "[redacted]"


def is_auth_required_state(state: Any) -> bool:
    """Return True for the ``auth-required`` task state in the 0.3 or 1.0 spelling.

    Examples:
        >>> [is_auth_required_state(s) for s in ("auth-required", "TASK_STATE_AUTH_REQUIRED", "input-required", None)]
        [True, True, False, False]
    """
    normalized = str(state or "").strip().lower().removeprefix("task_state_").replace("_", "-")
    return normalized == "auth-required"


def answer_texts(message: Any) -> List[str]:
    """Return the non-empty text of each text part in a message the user sent.

    Examples:
        >>> answer_texts({"parts": [{"text": " s3cret "}, {"kind": "data", "data": {}}, {"text": ""}, "odd"]})
        ['s3cret']
    """
    parts = message.get("parts") if isinstance(message, dict) else None
    texts = [part["text"].strip() for part in parts or [] if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return [text for text in texts if text]


def _is_credential_like(text: str) -> bool:
    """Return True for a text that looks like a credential: long, and without whitespace.

    Examples:
        >>> _is_credential_like("FAKE-TOKEN-not-a-real-secret-0000"), _is_credential_like("Summarize the Q3 revenue report"), _is_credential_like("482913")
        (True, False, False)
    """
    return len(text) >= _MIN_CREDENTIAL_ANSWER_LENGTH and not any(char.isspace() for char in text)


def remove_answer_texts(value: Any, texts: List[str]) -> Any:
    """Return a copy of a JSON value without exact copies of a credential-like text the user sent.

    A string equal to such a text becomes ``[redacted]``, and a string that contains it has it replaced.
    A text with whitespace or fewer than 16 characters stays, because a sentence or a word such as
    ``yes`` would otherwise change unrelated text. Object keys stay as they are.

    Args:
        value: JSON-like value from the agent reply.
        texts: Texts the user sent, from :func:`answer_texts`.

    Returns:
        The value with the credential-like texts removed. The input is not changed.

    Examples:
        >>> remove_answer_texts({"a": "tok-1234567890abcdef", "b": ["got tok-1234567890abcdef ok", "yes, I got it"], "c": 1}, ["tok-1234567890abcdef", "yes"])
        {'a': '[redacted]', 'b': ['got [redacted] ok', 'yes, I got it'], 'c': 1}
        >>> remove_answer_texts("Summarize the Q3 revenue report", ["Summarize the Q3 revenue report"])
        'Summarize the Q3 revenue report'
    """
    credentials = [text for text in texts if _is_credential_like(text)]
    if not credentials:
        return value
    if isinstance(value, str):
        if value.strip() in credentials:
            return ANSWER_REDACTION
        for text in credentials:
            value = value.replace(text, ANSWER_REDACTION)
        return value
    if isinstance(value, dict):
        return {key: remove_answer_texts(item, credentials) for key, item in value.items()}
    if isinstance(value, list):
        return [remove_answer_texts(item, credentials) for item in value]
    return value


SENSITIVE_INPUT_EXTENSION_URI = "https://ibm.github.io/mcp-context-forge/extensions/sensitive-input/v1"


def marked_sensitive(message: Any) -> bool:
    """Return True when a message part carries the sensitive-input mark in its ``metadata``.

    The mark is ``{SENSITIVE_INPUT_EXTENSION_URI: {"sensitive": true}}``. A2A keys extension data by a
    versioned URI, so the mark cannot collide with the keys of another implementation. The screen that
    collected a credential sets it, so the gateway withholds the turn even when the task is not in the
    ``auth-required`` state.

    Args:
        message: A2A message object from the caller.

    Returns:
        Whether a part of the message carries the mark with a true value.

    Examples:
        >>> uri = SENSITIVE_INPUT_EXTENSION_URI
        >>> marked_sensitive({"parts": [{"text": "x", "metadata": {uri: {"sensitive": True}}}]})
        True
        >>> marked_sensitive({"parts": [{"text": "x", "metadata": {uri: {"sensitive": False}}}, "odd", {"text": "y"}]})
        False
        >>> marked_sensitive({"parts": [{"text": "x", "metadata": {"contextforge": {"sensitive": True}}}]})
        False
        >>> marked_sensitive(None)
        False
    """
    parts = message.get("parts") if isinstance(message, dict) else None
    for part in parts if isinstance(parts, list) else []:
        metadata = part.get("metadata") if isinstance(part, dict) else None
        marker = metadata.get(SENSITIVE_INPUT_EXTENSION_URI) if isinstance(metadata, dict) else None
        if isinstance(marker, dict) and marker.get("sensitive") is True:
            return True
    return False


def declare_sensitive_input_extension(message: Dict[str, Any]) -> Dict[str, Any]:
    """Return the message with the sensitive-input extension URI in ``extensions`` when a part carries the mark.

    A part has no ``extensions`` field, so the message declares the extension that its parts use.

    Args:
        message: A2A message object that the gateway builds.

    Returns:
        The message, with the URI added once to ``extensions`` when a part is marked. Any other message is returned unchanged.

    Examples:
        >>> uri = SENSITIVE_INPUT_EXTENSION_URI
        >>> declare_sensitive_input_extension({"parts": [{"text": "x", "metadata": {uri: {"sensitive": True}}}], "extensions": ["urn:other"]})["extensions"] == ["urn:other", uri]
        True
        >>> declare_sensitive_input_extension({"parts": [{"text": "x", "metadata": {uri: {"sensitive": True}}}], "extensions": [uri]})["extensions"] == [uri]
        True
        >>> declare_sensitive_input_extension({"parts": [{"text": "x"}]})
        {'parts': [{'text': 'x'}]}
    """
    if not marked_sensitive(message):
        return message
    extensions = message.get("extensions")
    declared = [item for item in extensions if isinstance(item, str)] if isinstance(extensions, list) else []
    if SENSITIVE_INPUT_EXTENSION_URI not in declared:
        declared.append(SENSITIVE_INPUT_EXTENSION_URI)
    return {**message, "extensions": declared}


def _redact_part_fields(holder: Any) -> Any:
    """Return a message or an artifact with its part ``data`` and ``metadata`` redacted by field name and secret pattern."""
    if not isinstance(holder, dict) or not isinstance(holder.get("parts"), list):
        return holder
    parts = []
    for part in holder["parts"]:
        if isinstance(part, dict):
            part = {key: redact_sensitive_fields(value) if key in ("data", "metadata") else value for key, value in part.items()}
        parts.append(part)
    return {**holder, "parts": parts}


def redact_task_part_fields(task: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of a task whose part ``data`` and ``metadata`` hide secret fields before the gateway saves them.

    A key such as ``api_key`` or ``password`` keeps its name and gets the value ``***``. Part ``text`` and every
    protocol field stay as the agent sent them.

    Examples:
        >>> task = {"id": "t", "history": [{"role": "agent", "parts": [{"kind": "data", "data": {"api_key": "abc", "city": "Paris"}}, {"text": "hi"}]}]}
        >>> redact_task_part_fields(task)["history"][0]["parts"]
        [{'kind': 'data', 'data': {'api_key': '***', 'city': 'Paris'}}, {'text': 'hi'}]
    """
    redacted = dict(task)
    status = redacted.get("status")
    if isinstance(status, dict) and "message" in status:
        redacted["status"] = {**status, "message": _redact_part_fields(status["message"])}
    for field in ("history", "artifacts"):
        if isinstance(redacted.get(field), list):
            redacted[field] = [_redact_part_fields(item) for item in redacted[field]]
    return redacted


def request_message(parameters: Any) -> Optional[Dict[str, Any]]:
    """Return the message a caller sent in invoke parameters, in any shape the gateway accepts.

    Args:
        parameters: Invoke parameters: ``{"message"}``, a JSON-RPC request with ``params.message``,
            or the ``query`` or ``text`` shorthand.

    Returns:
        The message object, a message built from the shorthand text, or ``None``.

    Examples:
        >>> request_message({"message": {"parts": [{"text": "a"}]}})
        {'parts': [{'text': 'a'}]}
        >>> request_message({"jsonrpc": "2.0", "params": {"message": {"parts": [{"text": "b"}]}}})
        {'parts': [{'text': 'b'}]}
        >>> request_message({"query": "c"})
        {'parts': [{'text': 'c'}]}
        >>> request_message({"other": 1}) is None
        True
    """
    if not isinstance(parameters, dict):
        return None
    params = parameters.get("params")
    for holder in (parameters, params if isinstance(params, dict) else {}):
        if isinstance(holder.get("message"), dict):
            return holder["message"]
    for key in ("query", "text"):
        if isinstance(parameters.get(key), str):
            return {"parts": [{"text": parameters[key]}]}
    return None


def request_task_id(parameters: Any) -> Optional[str]:
    """Return the task a request refers to, from the message or from the request itself.

    Args:
        parameters: Invoke parameters, as for :func:`request_message`.

    Returns:
        The task ID, or ``None``.

    Examples:
        >>> request_task_id({"message": {"taskId": "t1"}}), request_task_id({"params": {"taskId": "t2"}}), request_task_id({"taskId": "t3"})
        ('t1', 't2', 't3')
        >>> request_task_id({"message": {}}) is None
        True
    """
    if not isinstance(parameters, dict):
        return None
    params = parameters.get("params")
    message = request_message(parameters) or {}
    for holder in (message, parameters, params if isinstance(params, dict) else {}):
        task_id = holder.get("taskId")
        if isinstance(task_id, str) and task_id:
            return task_id
    return None


def jsonrpc_error_message(response: Any) -> Optional[str]:
    """Describe a JSON-RPC error carried in an A2A response.

    A2A runs JSON-RPC over HTTP, so an agent can reject a call while the
    transport still answers 200. Returns None for a response without an error.

    Args:
        response: The decoded A2A response body.

    Returns:
        A human-readable error message, or None when the response is not a
        JSON-RPC error.
    """
    if not isinstance(response, dict):
        return None
    if response.get("jsonrpc") != "2.0":
        return None
    error = response.get("error")
    if not error:
        return None
    detail = None
    if isinstance(error, dict):
        detail = error.get("message")
        if not detail and "code" in error:
            detail = f"code {error['code']}"
    elif isinstance(error, str):
        detail = error
    return f"A2A agent returned a JSON-RPC error: {detail or 'unknown error'}"


_TASK_STATE_SEVERITY = {
    "completed": "success",
    "failed": "error",
    "rejected": "error",
    "input_required": "warning",
    "auth_required": "warning",
    "submitted": "info",
    "working": "info",
    "canceled": "info",
}


def task_state_severity(state: Any) -> str:
    """Return the app status severity for an A2A task state in the 0.3 or 1.0 spelling.

    The severity is one of ``success``, ``info``, ``warning`` and ``error``. An unknown state maps to ``info``.
    """
    normalized = str(state or "").strip().lower().removeprefix("task_state_").replace("-", "_").replace("cancelled", "canceled")
    return _TASK_STATE_SEVERITY.get(normalized, "info")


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
