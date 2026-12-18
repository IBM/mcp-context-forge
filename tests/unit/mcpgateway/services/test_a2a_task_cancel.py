# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_task_cancel.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Cancelling an A2A task reaches the agent (issue #7798).
"""

# Standard
from unittest.mock import AsyncMock

# Third-Party
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import A2ATask, A2ATaskEvent, Base
from mcpgateway.services.a2a_protocol import build_a2a_jsonrpc_request
from mcpgateway.services.a2a_service import A2AAgentError, A2AAgentService, A2ATaskOwnerError


@pytest.fixture
def db():
    """In-memory database with one JSON-RPC agent and one working task."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(DbA2AAgent(id="agent-1", name="agent", slug="agent", endpoint_url="https://agent.example.com/", owner_email="o@test.com", visibility="public"))
    session.add(A2ATask(a2a_agent_id="agent-1", task_id="t1", state="working", owner_email="o@test.com"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _agent_reply(db, state=None, reply=None):
    """Stub invoke_agent: store the agent's state like the real one, then close the session."""

    async def invoke(session, *_args, **_kwargs):
        if state:
            row = session.query(A2ATask).filter_by(task_id="t1").one()
            row.state = state
            session.commit()
        session.close()
        return reply if reply is not None else {"jsonrpc": "2.0", "id": 1, "result": {"id": "t1", "status": {"state": state}}}

    return AsyncMock(side_effect=invoke)


@pytest.fixture
def service():
    svc = A2AAgentService()
    svc._check_agent_access = AsyncMock(return_value=True)
    return svc


def _row(db):
    return db.query(A2ATask).filter_by(task_id="t1").one()


def _events(db):
    return [e.payload for e in db.query(A2ATaskEvent).filter_by(task_id="t1", event_type="task_cancel_requested").all()]


@pytest.mark.parametrize("version, method", [("0.3", "tasks/cancel"), ("1.0", "CancelTask")])
def test_cancel_request_uses_the_agent_protocol_method(version, method):
    """The parameters cancel_task sends become tasks/cancel for 0.3 and CancelTask for 1.0."""
    body = build_a2a_jsonrpc_request({"method": "tasks/cancel", "params": {"id": "t1"}}, version)
    assert body["method"] == method and body["params"] == {"id": "t1"}


@pytest.mark.asyncio
async def test_agent_accepts_and_its_state_is_stored(service, db):
    service.invoke_agent = _agent_reply(db, state="canceled")
    wire = await service.cancel_task(db, "t1", agent_id="agent-1", user_email="o@test.com", bearer_token="jwt", hop_count=2)

    assert service.invoke_agent.call_args.args[2] == {"method": "tasks/cancel", "params": {"id": "t1"}}
    kwargs = service.invoke_agent.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["bearer_token"], kwargs["hop_count"]) == ("agent-1", "jwt", 2)
    assert wire["status"]["state"] == "canceled" and wire["metadata"]["cancel"] == {"outcome": "agent"}
    assert _row(db).last_error is None
    assert _events(db) == [{"previous_state": "working", "state": "canceled", "outcome": "agent"}]


@pytest.mark.asyncio
async def test_agent_state_wins_over_canceled(service, db):
    """An agent that finished first answers with completed, and the store follows it."""
    service.invoke_agent = _agent_reply(db, state="completed")
    wire = await service.cancel_task(db, "t1", agent_id="agent-1")
    assert wire["status"]["state"] == "completed" and wire["metadata"]["cancel"] == {"outcome": "agent"}


@pytest.mark.asyncio
async def test_jsonrpc_refusal_cancels_locally(service, db):
    reply = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Task cannot be canceled", "data": {"api_key": "s3cret"}}}  # pragma: allowlist secret
    service.invoke_agent = _agent_reply(db, reply=reply)
    wire = await service.cancel_task(db, "t1", agent_id="agent-1")

    assert wire["status"]["state"] == "canceled"
    assert wire["metadata"]["cancel"] == {"outcome": "local", "reason": "refused", "code": -32002, "error": "Task cannot be canceled"}
    assert _row(db).last_error == "Task cannot be canceled"
    assert _events(db)[0]["error"] == "Task cannot be canceled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, cancel",
    [
        (A2AAgentError("HTTP 500: boom"), {"outcome": "local", "reason": "refused", "code": 500}),
        (A2AAgentError("Failed to invoke A2A agent: ReadTimeout"), {"outcome": "local", "reason": "unreachable"}),
    ],
)
async def test_agent_failure_cancels_locally(service, db, error, cancel):
    service.invoke_agent = AsyncMock(side_effect=error)
    wire = await service.cancel_task(db, "t1", agent_id="agent-1")
    assert wire["status"]["state"] == "canceled" and wire["metadata"]["cancel"] == {**cancel, "error": str(error)}
    assert _row(db).last_error == str(error)
    assert _events(db)[0]["outcome"] == "local"


@pytest.mark.asyncio
async def test_non_jsonrpc_agent_is_not_called(service, db):
    db.query(DbA2AAgent).filter_by(id="agent-1").one().protocol_binding = "http_json"
    db.commit()
    service.invoke_agent = AsyncMock()
    wire = await service.cancel_task(db, "t1", agent_id="agent-1")
    service.invoke_agent.assert_not_awaited()
    assert wire["status"]["state"] == "canceled" and wire["metadata"]["cancel"] == {"outcome": "local", "reason": "unsupported"}


@pytest.mark.asyncio
async def test_terminal_task_sends_nothing(service, db):
    _row(db).state = "completed"
    db.commit()
    service.invoke_agent = AsyncMock()
    wire = await service.cancel_task(db, "t1", agent_id="agent-1")
    service.invoke_agent.assert_not_awaited()
    assert wire["status"]["state"] == "completed" and "cancel" not in wire["metadata"]
    assert _events(db) == []


@pytest.mark.asyncio
async def test_reply_that_finished_the_task_meanwhile_is_kept(service, db):
    """A task completed while the cancel was in flight stays completed after a failed cancel."""

    async def finish_then_fail(session, *_args, **_kwargs):
        _row(session).state = "completed"
        session.commit()
        raise A2AAgentError("Failed to invoke A2A agent: ReadTimeout")

    service.invoke_agent = AsyncMock(side_effect=finish_then_fail)
    wire = await service.cancel_task(db, "t1", agent_id="agent-1")
    assert wire["status"]["state"] == "completed"
    assert wire["metadata"]["cancel"]["reason"] == "unreachable"


@pytest.mark.asyncio
async def test_other_callers_task_never_reaches_the_agent(service, db):
    service.invoke_agent = AsyncMock()
    assert await service.cancel_task(db, "t1", agent_id="agent-1", owner_email="other@test.com") is None
    service.invoke_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_error_propagates(service, db):
    service.invoke_agent = AsyncMock(side_effect=A2ATaskOwnerError("not yours"))
    with pytest.raises(A2ATaskOwnerError):
        await service.cancel_task(db, "t1", agent_id="agent-1")
