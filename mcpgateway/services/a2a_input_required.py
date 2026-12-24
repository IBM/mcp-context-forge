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
import binascii
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

# Third-Party
from mcp import types
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import A2ATask, fresh_db_session
from mcpgateway.services.a2a_protocol import is_waiting_task_state, normalize_task_state, task_from_response, task_state

logger = logging.getLogger(__name__)

REQUEST_STATE_TTL_SECONDS = 900
REPLY_FIELD = "reply"
_STATE_VERSION = 1
_PLACEHOLDER_SECRET_PREFIX = "__REPLACE_ME__"  # nosec B105 - marks an unset secret, not a credential
_CLAIMED_STATE = "working"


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
    raw_state = task_state(task)
    task_id = task.get("id") or task.get("task_id")
    if not is_waiting_task_state(raw_state) or not isinstance(task_id, str) or not task_id:
        return None
    status = task["status"] if isinstance(task.get("status"), dict) else {}
    message = status["message"] if isinstance(status.get("message"), dict) else {}
    parts: List[Any] = message["parts"] if isinstance(message.get("parts"), list) else []
    text = "\n".join(part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"])
    context_id = task.get("contextId") if isinstance(task.get("contextId"), str) else None
    return TaskWait(task_id=task_id, state=normalize_task_state(raw_state), context_id=context_id, message=text)


def _secret_text() -> str:
    """Return the text of the secret that signs ``requestState``."""
    secret = settings.auth_encryption_secret
    return secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)


def request_state_available(user: Optional[str]) -> bool:
    """Return True when the gateway can issue a ``requestState`` to this caller.

    A state binds to the caller's email, so a caller without one gets none. A deployment that left
    ``AUTH_ENCRYPTION_SECRET`` at its placeholder value gets none, because anyone who knows the placeholder could forge a state.

    Args:
        user: Email of the caller.

    Returns:
        Whether the gateway may sign a state for this caller.

    Examples:
        >>> request_state_available(None)
        False
    """
    return bool(user) and not _secret_text().startswith(_PLACEHOLDER_SECRET_PREFIX)


def _signing_key() -> bytes:
    """Return the key that signs ``requestState``, derived from the encryption secret and used for this purpose only."""
    return hashlib.sha256(b"a2a-request-state:" + _secret_text().encode()).digest()


def _b64(data: bytes) -> str:
    """Return URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    """Decode URL-safe base64 without padding."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_request_state(agent_id: str, wait: TaskWait, user: str, now: Optional[float] = None) -> str:
    """Sign the state that lets the caller continue a waiting task.

    The state holds the agent, the task, the context and the caller, so the retry needs no stored state.

    Args:
        agent_id: ID of the agent that owns the task.
        wait: The waiting task.
        user: Email of the caller.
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
    body = {"v": _STATE_VERSION, "agent": agent_id, "task": wait.task_id, "ctx": wait.context_id, "state": wait.state, "user": user, "exp": int(issued) + REQUEST_STATE_TTL_SECONDS}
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
    if not isinstance(token, str):
        raise A2ARequestStateError("The requestState is not valid")
    key = _signing_key()
    try:
        payload, signature = token.split(".")
        expected = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise A2ARequestStateError("The requestState is not valid")
        body = json.loads(_unb64(payload))
    except A2ARequestStateError:
        raise
    except (TypeError, ValueError, binascii.Error, UnicodeError) as error:
        raise A2ARequestStateError("The requestState is not valid") from error
    if not isinstance(body, dict) or body.get("v") != _STATE_VERSION:
        raise A2ARequestStateError("The requestState is not valid")
    if (time.time() if now is None else now) > body.get("exp", 0):
        raise A2ARequestStateError("The requestState has expired")
    if not user or body.get("user") != user:
        raise A2ARequestStateError("The requestState was not issued to this caller")
    if body.get("agent") != agent_id:
        raise A2ARequestStateError("The requestState was not issued for this agent")
    return {"task_id": body["task"], "context_id": body.get("ctx"), "state": body.get("state")}


def build_input_required(agent_id: str, wait: TaskWait, user: str) -> types.InputRequiredResult:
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
    if not isinstance(answer, dict):
        answer = {"action": getattr(answer, "action", None), "content": getattr(answer, "content", None)}
    content = answer.get("content")
    value = content.get(REPLY_FIELD) if isinstance(content, dict) else None
    return value if answer.get("action") == "accept" and isinstance(value, str) and value.strip() else None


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


def follow_up_from_retry(request_state: Any, agent_id: str, user: Optional[str], reply: Optional[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Check the ``requestState`` of a retry and build the invoke parameters that send the reply to the open task.

    Both the tool call and the test route use this one function, so they accept and refuse the same retries.

    Args:
        request_state: The ``requestState`` the client sent back.
        agent_id: ID of the agent the retried call targets.
        user: Email of the caller of the retry.
        reply: The text the caller answered. ``None`` or blank means the caller sent no reply.

    Returns:
        ``(parameters, state)``: invoke parameters with one user message bound to the task, and the verified state.

    Raises:
        A2ARequestStateError: If the state is not valid for this caller and agent, or the caller sent no reply.

    Examples:
        >>> wait = TaskWait("t1", "input-required", None, "")
        >>> follow_up_from_retry(sign_request_state("agent-1", wait, "a@example.com"), "agent-1", "a@example.com", " ")
        Traceback (most recent call last):
            ...
        mcpgateway.services.a2a_input_required.A2ARequestStateError: A reply is required with requestState
    """
    state = verify_request_state(request_state, agent_id, user)
    if not reply or not reply.strip():
        raise A2ARequestStateError("A reply is required with requestState")
    return follow_up_parameters(state, reply), state


@dataclass
class ReplyClaim:
    """A waiting task that one retry holds while the agent runs.

    Attributes:
        agent_id: ID of the agent that owns the task.
        task_id: Agent-side task ID.
        previous_state: Stored state before the claim.
        settled: True once the call stored a new state, or once the claim was released.
    """

    agent_id: str
    task_id: str
    previous_state: str
    settled: bool = False


def claim_reply(db: Session, agent_id: str, task_id: str) -> Optional[ReplyClaim]:
    """Take a waiting task for one retry, so no second retry can send a reply while the agent runs.

    One conditional UPDATE moves the task to ``working``. A task the gateway does not hold counts as open,
    because the agent then decides, and there is no row to claim.

    Args:
        db: Database session. The claim commits.
        agent_id: ID of the agent that owns the task.
        task_id: Agent-side task ID.

    Returns:
        The claim, or ``None`` when the gateway holds no row for the task.

    Raises:
        A2ARequestStateError: If the stored task does not wait for a reply, or another retry took it first.
    """
    task = (A2ATask.a2a_agent_id == agent_id, A2ATask.task_id == task_id)
    stored_state = db.query(A2ATask.state).filter(*task).scalar()
    if stored_state is None:
        return None
    changed = 0
    if is_waiting_task_state(stored_state):
        changed = db.query(A2ATask).filter(*task, A2ATask.state == stored_state).update({A2ATask.state: _CLAIMED_STATE}, synchronize_session=False)
        db.commit()
    if changed != 1:
        raise A2ARequestStateError("The task no longer waits for a reply")
    return ReplyClaim(agent_id=agent_id, task_id=task_id, previous_state=stored_state)


def release_reply(claim: Optional[ReplyClaim]) -> None:
    """Return a claimed task to its waiting state when the call stored no new state.

    A state that changed during the call, such as a cancel, stays. A failure is logged and does not
    replace the error of the call.

    Args:
        claim: The claim, or ``None``. A settled claim does nothing.
    """
    if claim is None or claim.settled:
        return
    claim.settled = True
    try:
        with fresh_db_session() as db:
            db.query(A2ATask).filter(A2ATask.a2a_agent_id == claim.agent_id, A2ATask.task_id == claim.task_id, A2ATask.state == _CLAIMED_STATE).update(
                {A2ATask.state: claim.previous_state}, synchronize_session=False
            )
            db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("Failed to release the reply claim for agent %s", SecurityValidator.sanitize_log_message(claim.agent_id), exc_info=True)


def verified_follow_up(db: Session, request_state: Any, agent_id: str, user: Optional[str], reply: Optional[str]) -> Tuple[Dict[str, Any], Optional[ReplyClaim]]:
    """Accept or refuse a retry, claim the task, and build the invoke parameters that send the reply.

    The tool call and the test route both use this function. A refusal is logged without the state or the reply.
    The caller must pass the claim to :func:`release_reply` when the call stores no new state.

    Args:
        db: Database session.
        request_state: The ``requestState`` the client sent back.
        agent_id: ID of the agent the retried call targets.
        user: Email of the caller of the retry.
        reply: The text the caller answered.

    Returns:
        ``(parameters, claim)``: invoke parameters with one user message bound to the task, and the claim.

    Raises:
        A2ARequestStateError: If the state or the reply is not valid, or the task no longer waits.
    """
    try:
        parameters, state = follow_up_from_retry(request_state, agent_id, user, reply)
        claim = claim_reply(db, agent_id, state["task_id"])
    except A2ARequestStateError as error:
        logger.warning("Refused an A2A task retry for agent %s from %s: %s", SecurityValidator.sanitize_log_message(agent_id), SecurityValidator.sanitize_log_message(str(user)), error)
        raise
    return parameters, claim


def input_required_for(agent_id: str, response: Any, user: Optional[str]) -> Optional[types.InputRequiredResult]:
    """Return the ``input_required`` result for an agent reply, when the reply waits and the caller can get a state.

    Args:
        agent_id: ID of the agent that owns the task.
        response: Agent reply.
        user: Email of the caller.

    Returns:
        The result, or ``None``.

    Examples:
        >>> input_required_for("agent-1", {"result": {"id": "t1", "status": {"state": "completed"}}}, "a@example.com") is None
        True
    """
    wait = find_task_wait(response)
    if wait is None or not user or not request_state_available(user):
        return None
    return build_input_required(agent_id, wait, user)
