# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_input_required.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

MCP ``input_required`` results for A2A tasks that wait for the caller (#7785).

An A2A agent can answer a tool call with a task in the ``input-required`` or ``auth-required``
state. This module finds such a task in the agent reply, builds the MCP ``input_required``
result that asks the caller for the reply, and signs the ``requestState`` that carries the
task on the retry. The signature binds the state to the agent, the task and the caller, so
another caller cannot continue the task.
"""

# Standard
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Dict, Optional
import uuid

# Third-Party
from mcp import types

# First-Party
from mcpgateway.config import settings
from mcpgateway.db import A2ATask, fresh_db_session
from mcpgateway.services.a2a_protocol import is_terminal_task_state

logger = logging.getLogger(__name__)

REQUEST_STATE_TTL_SECONDS = 900
REPLY_FIELD = "reply"
_WAITING_STATES = ("input-required", "auth-required")
_STATE_VERSION = 1


class A2ARequestStateError(ValueError):
    """The ``requestState`` is missing, altered, expired or issued for another agent or caller."""


@dataclass(frozen=True)
class TaskWait:
    """A task that waits for the caller.

    Attributes:
        task_id: Agent-side task ID.
        state: ``input-required`` or ``auth-required``.
        context_id: Context ID of the task, if the agent sent one.
        message: Text of the agent message that says what the task needs.
    """

    task_id: str
    state: str
    context_id: Optional[str]
    message: str


def _normalize_state(state: Any) -> str:
    """Return a task state in the lower-case ``input-required`` spelling, whatever the protocol version."""
    return str(state or "").strip().lower().removeprefix("task_state_").replace("_", "-")


def task_from_response(response: Any) -> Optional[Dict[str, Any]]:
    """Return the task object of an agent reply, or ``None``.

    Args:
        response: Agent reply, as a task or as a JSON-RPC response that wraps one.

    Returns:
        The task dict, or ``None`` when the reply holds no task.

    Examples:
        >>> task_from_response({"jsonrpc": "2.0", "result": {"id": "t"}})
        {'id': 't'}
        >>> task_from_response({"id": "t"})
        {'id': 't'}
        >>> task_from_response("text") is None
        True
    """
    task = response.get("result") if isinstance(response, dict) and "result" in response else response
    return task if isinstance(task, dict) else None


def task_state(task: Dict[str, Any]) -> Optional[str]:
    """Return the raw state string of a task, or ``None``."""
    status = task.get("status")
    if isinstance(status, dict) and isinstance(status.get("state"), str):
        return status["state"]
    return task["state"] if isinstance(task.get("state"), str) else None


def find_task_wait(response: Any) -> Optional[TaskWait]:
    """Find a task in the ``input-required`` or ``auth-required`` state in an agent reply.

    Args:
        response: Agent reply, as a task or as a JSON-RPC response that wraps one.

    Returns:
        The waiting task, or ``None`` for any other reply, including a JSON-RPC error and a terminal task.

    Examples:
        >>> wait = find_task_wait({"result": {"id": "t1", "contextId": "c1", "status": {"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "Which city?"}]}}}})
        >>> (wait.task_id, wait.state, wait.context_id, wait.message)
        ('t1', 'input-required', 'c1', 'Which city?')
        >>> find_task_wait({"result": {"id": "t1", "status": {"state": "completed"}}}) is None
        True
        >>> find_task_wait({"error": {"code": -1, "message": "x"}}) is None
        True
    """
    task = task_from_response(response)
    if task is None:
        return None
    state = _normalize_state(task_state(task))
    task_id = task.get("id") or task.get("task_id")
    if state not in _WAITING_STATES or not isinstance(task_id, str) or not task_id:
        return None
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    message = status.get("message") if isinstance(status.get("message"), dict) else {}
    parts = message.get("parts") if isinstance(message.get("parts"), list) else []
    text = "\n".join(part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"])
    context_id = task.get("contextId") if isinstance(task.get("contextId"), str) else None
    return TaskWait(task_id=task_id, state=state, context_id=context_id, message=text)


def _signing_key() -> bytes:
    """Return the key that signs ``requestState``, derived from the JWT secret and used for this purpose only."""
    secret = settings.jwt_secret_key
    secret_text = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)
    return hashlib.sha256(b"a2a-request-state:" + secret_text.encode()).digest()


def _b64(data: bytes) -> str:
    """Return URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    """Decode URL-safe base64 without padding."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_request_state(agent_id: str, wait: TaskWait, user: Optional[str], now: Optional[float] = None) -> str:
    """Sign the state that lets the caller continue a waiting task.

    The state holds the agent, the task, the context and the caller, so the retry needs no stored state.

    Args:
        agent_id: ID of the agent that owns the task.
        wait: The waiting task.
        user: Email of the caller. ``None`` binds the state to a caller without an email.
        now: Current time in seconds. Defaults to the clock. Tests set it.

    Returns:
        An opaque ``<payload>.<signature>`` string.

    Examples:
        >>> wait = TaskWait("t1", "input-required", "c1", "Which city?")
        >>> token = sign_request_state("agent-1", wait, "a@example.com")
        >>> verify_request_state(token, "agent-1", "a@example.com")["task_id"]
        't1'
    """
    issued = time.time() if now is None else now
    body = {"v": _STATE_VERSION, "agent": agent_id, "task": wait.task_id, "ctx": wait.context_id, "state": wait.state, "user": user or "", "exp": int(issued) + REQUEST_STATE_TTL_SECONDS}
    payload = _b64(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    signature = _b64(hmac.new(_signing_key(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{signature}"


def verify_request_state(token: Any, agent_id: str, user: Optional[str], now: Optional[float] = None) -> Dict[str, Any]:
    """Check a ``requestState`` and return its content.

    Args:
        token: The ``requestState`` the client sent back.
        agent_id: ID of the agent the retried call targets.
        user: Email of the caller of the retry.
        now: Current time in seconds. Defaults to the clock. Tests set it.

    Returns:
        A dict with ``task_id``, ``context_id`` and ``state``.

    Raises:
        A2ARequestStateError: If the state is malformed, altered, expired, or issued for another agent or caller.

    Examples:
        >>> wait = TaskWait("t1", "auth-required", None, "")
        >>> token = sign_request_state("agent-1", wait, "a@example.com")
        >>> verify_request_state(token, "agent-1", "b@example.com")
        Traceback (most recent call last):
            ...
        mcpgateway.services.a2a_input_required.A2ARequestStateError: The requestState was not issued to this caller
    """
    try:
        payload, signature = token.split(".")
        expected = _b64(hmac.new(_signing_key(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise A2ARequestStateError("The requestState is not valid")
        body = json.loads(_unb64(payload))
    except A2ARequestStateError:
        raise
    except Exception as error:  # noqa: BLE001 - every malformed form is one error for the caller
        raise A2ARequestStateError("The requestState is not valid") from error
    if not isinstance(body, dict) or body.get("v") != _STATE_VERSION:
        raise A2ARequestStateError("The requestState is not valid")
    if (time.time() if now is None else now) > body.get("exp", 0):
        raise A2ARequestStateError("The requestState has expired")
    if body.get("user") != (user or ""):
        raise A2ARequestStateError("The requestState was not issued to this caller")
    if body.get("agent") != agent_id:
        raise A2ARequestStateError("The requestState was not issued for this agent")
    return {"task_id": body["task"], "context_id": body.get("ctx"), "state": body.get("state")}


def build_input_required(agent_id: str, wait: TaskWait, user: Optional[str]) -> types.InputRequiredResult:
    """Build the MCP ``input_required`` result that asks the caller for the reply to a waiting task.

    Args:
        agent_id: ID of the agent that owns the task.
        wait: The waiting task.
        user: Email of the caller.

    Returns:
        A result with one form question that holds the agent message, and the signed ``requestState``.

    Examples:
        >>> result = build_input_required("agent-1", TaskWait("t1", "input-required", None, "Which city?"), "a@example.com")
        >>> result.input_requests[REPLY_FIELD].params.message
        'Which city?'
        >>> result.result_type
        'input_required'
    """
    prompt = wait.message or ("The agent needs you to authenticate." if wait.state == "auth-required" else "The agent needs more input.")
    question = types.ElicitRequest(
        params=types.ElicitRequestFormParams(message=prompt, requested_schema={"type": "object", "properties": {REPLY_FIELD: {"type": "string"}}, "required": [REPLY_FIELD]})
    )
    return types.InputRequiredResult(input_requests={REPLY_FIELD: question}, request_state=sign_request_state(agent_id, wait, user))


def reply_text(input_responses: Any) -> Optional[str]:
    """Return the text the caller answered, or ``None``.

    Args:
        input_responses: ``inputResponses`` of the retried call.

    Returns:
        The reply text when the caller accepted the question, otherwise ``None``.

    Examples:
        >>> reply_text({"reply": types.ElicitResult(action="accept", content={"reply": "Paris"})})
        'Paris'
        >>> reply_text({"reply": types.ElicitResult(action="decline")}) is None
        True
        >>> reply_text({"reply": {"action": "accept", "content": {"reply": "Rome"}}})
        'Rome'
        >>> reply_text(None) is None
        True
    """
    answer = input_responses.get(REPLY_FIELD) if isinstance(input_responses, dict) else None
    action = getattr(answer, "action", None) if not isinstance(answer, dict) else answer.get("action")
    content = getattr(answer, "content", None) if not isinstance(answer, dict) else answer.get("content")
    value = content.get(REPLY_FIELD) if isinstance(content, dict) else None
    return value if action == "accept" and isinstance(value, str) and value.strip() else None


def follow_up_parameters(state: Dict[str, Any], reply: str) -> Dict[str, Any]:
    """Build the invoke parameters that send the reply to the open task.

    The gateway sets the identity fields from the verified state, never from the caller.

    Args:
        state: Content returned by :func:`verify_request_state`.
        reply: The text the caller answered.

    Returns:
        Invoke parameters with one user message bound to the task.

    Examples:
        >>> params = follow_up_parameters({"task_id": "t1", "context_id": "c1"}, "Paris")
        >>> (params["message"]["taskId"], params["message"]["contextId"], params["message"]["role"], params["message"]["parts"])
        ('t1', 'c1', 'user', [{'text': 'Paris'}])
    """
    message: Dict[str, Any] = {"messageId": f"contextforge-{uuid.uuid4().hex}", "role": "user", "taskId": state["task_id"], "parts": [{"text": reply}]}
    if state.get("context_id"):
        message["contextId"] = state["context_id"]
    return {"message": message}


def record_task_state(agent_id: str, response: Any, owner_email: Optional[str] = None) -> None:
    """Save the task of an agent reply as a state-only task row.

    The row holds the task ID, the state, the context ID and the caller who created it. It never holds the
    agent message, the history, the artifacts or the caller reply, because a reply to an ``auth-required``
    task can carry a credential. A row that another caller created, or that has no creator, stays unchanged.
    A failure to save is logged and does not fail the tool call.

    Args:
        agent_id: ID of the agent that owns the task.
        response: Agent reply, as a task or as a JSON-RPC response that wraps one.
        owner_email: Caller whose call produced the reply. A new row records this caller as its creator.
    """
    task = task_from_response(response)
    task_id = (task.get("id") or task.get("task_id")) if task else None
    state = task_state(task) if task else None
    if not isinstance(task_id, str) or not task_id or not state:
        return
    context_id = task.get("contextId") if isinstance(task.get("contextId"), str) else None
    try:
        with fresh_db_session() as db:
            row = db.query(A2ATask).filter(A2ATask.a2a_agent_id == agent_id, A2ATask.task_id == task_id).first()
            if row is None:
                row = A2ATask(a2a_agent_id=agent_id, task_id=task_id, state=state, context_id=context_id, owner_email=owner_email)
                db.add(row)
            elif not owner_email or row.owner_email != owner_email:
                logger.warning("Skipped the state of A2A task %s for agent %s, because another caller created it", task_id, agent_id)
                return
            row.state = state
            if context_id is not None:
                row.context_id = context_id
            if is_terminal_task_state(state):
                row.completed_at = datetime.now(timezone.utc)
            db.commit()
    except Exception:  # noqa: BLE001 - saving the row must not fail the call
        logger.warning("Failed to save the state of A2A task %s for agent %s", task_id, agent_id, exc_info=True)
