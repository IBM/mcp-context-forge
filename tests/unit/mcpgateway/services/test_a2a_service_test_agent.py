# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_service_test_agent.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for A2AAgentService.test_agent.
"""

# Standard
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Third-Party
from pydantic import BaseModel, SecretStr, ValidationError
import pytest

# First-Party
from mcpgateway.services.a2a_service import (
    A2A_TEST_AGENT_ERROR_MESSAGE,
    A2A_TEST_NOT_FOUND_MESSAGE,
    A2A_TEST_AGENT_DISABLED_MESSAGE,
    A2AAgentDisabledError,
    A2AAgentError,
    A2AAgentNotFoundError,
    A2AAgentService,
    DEFAULT_A2A_TEST_MESSAGE,
)


@pytest.fixture(autouse=True)
def _signing_secret(monkeypatch):
    """Set a real secret, because the gateway issues no requestState under the placeholder."""
    monkeypatch.setattr("mcpgateway.services.a2a_input_required.settings.auth_encryption_secret", SecretStr("a-real-secret-value-for-the-tests-0000"))  # pragma: allowlist secret


def _db(stored_state=None):
    """Return a session whose task lookup finds ``stored_state``, or no row when it is ``None``."""
    db = MagicMock()
    db.query.return_value.filter.return_value.scalar.return_value = stored_state
    db.query.return_value.filter.return_value.update.return_value = 1
    return db


def _service(agent_type="custom", endpoint="http://agent.example.com/api", invoke=None):
    service = A2AAgentService()
    service._load_accessible_agent = AsyncMock(return_value=SimpleNamespace(id="a1", name="Agent", agent_type=agent_type, endpoint_url=endpoint))
    service.invoke_agent = invoke or AsyncMock(return_value={"ok": True})
    return service


@pytest.mark.asyncio
async def test_success_uses_default_message_and_extended_params():
    service = _service()
    outcome = await service.test_agent(MagicMock(), "a1", user_email="u@x.com", token_teams=[])
    assert outcome.status_code == 200
    assert outcome.body["success"] is True
    assert outcome.body["agent_name"] == "Agent"
    assert "test_timestamp" in outcome.body
    params = service.invoke_agent.call_args.args[2]
    assert params["query"] == DEFAULT_A2A_TEST_MESSAGE
    assert params["test"] is True
    assert "admin" not in DEFAULT_A2A_TEST_MESSAGE.lower()
    assert service.invoke_agent.call_args.args[3] == "test"
    assert service.invoke_agent.call_args.kwargs["agent_id"] == "a1"


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_type,endpoint", [("generic", "http://a/api"), ("jsonrpc", "http://a/api"), ("custom", "http://a/")])
async def test_minimal_params_for_generic_jsonrpc_and_trailing_slash(agent_type, endpoint):
    service = _service(agent_type, endpoint)
    await service.test_agent(MagicMock(), "a1", query="hi")
    assert service.invoke_agent.call_args.args[2] == {"query": "hi"}


@pytest.mark.asyncio
async def test_custom_interaction_type_and_scope_forwarded():
    service = _service()
    await service.test_agent(MagicMock(), "a1", interaction_type="x", user_email="u@x.com", user_id="id", token_teams=["t1"])
    assert service.invoke_agent.call_args.args[3] == "x"
    kwargs = service.invoke_agent.call_args.kwargs
    assert (kwargs["user_email"], kwargs["user_id"], kwargs["token_teams"]) == ("u@x.com", "id", ["t1"])


@pytest.mark.asyncio
async def test_request_context_forwarded_to_invoke():
    service = _service()
    headers = {"x-trace": "abc"}
    await service.test_agent(MagicMock(), "a1", hop_count=2, bearer_token="tok", content_type="application/json", request_headers=headers)
    kwargs = service.invoke_agent.call_args.kwargs
    assert (kwargs["hop_count"], kwargs["bearer_token"], kwargs["content_type"], kwargs["request_headers"]) == (2, "tok", "application/json", headers)


@pytest.mark.asyncio
async def test_empty_query_falls_back_to_default_message():
    service = _service()
    await service.test_agent(MagicMock(), "a1", query="")
    assert service.invoke_agent.call_args.args[2]["query"] == DEFAULT_A2A_TEST_MESSAGE


@pytest.mark.asyncio
async def test_agent_id_is_sanitized_in_logs(caplog):
    service = _service()
    service._load_accessible_agent = AsyncMock(side_effect=A2AAgentNotFoundError("missing"))
    with caplog.at_level("WARNING"):
        await service.test_agent(MagicMock(), "a1\nforged log line")
    assert "\n" not in "".join(record.getMessage() for record in caplog.records)


def test_failure_envelope_rejects_unknown_error_type():
    with pytest.raises(ValidationError):
        A2AAgentService._test_failure(500, "boom", "not_a_type", "a1")


@pytest.mark.asyncio
async def test_not_found_classified_404():
    service = _service()
    service._load_accessible_agent = AsyncMock(side_effect=A2AAgentNotFoundError("missing"))
    outcome = await service.test_agent(MagicMock(), "a1")
    assert outcome.status_code == 404
    assert outcome.body == {"success": False, "error": A2A_TEST_NOT_FOUND_MESSAGE, "error_type": "not_found", "agent_id": "a1"}


@pytest.mark.asyncio
async def test_not_found_detail_returned_when_requested():
    service = _service()
    service._load_accessible_agent = AsyncMock(side_effect=A2AAgentNotFoundError("A2A Agent not found with ID: a1"))
    outcome = await service.test_agent(MagicMock(), "a1", include_agent_error_detail=True)
    assert (outcome.status_code, outcome.body["error"]) == (404, "A2A Agent not found with ID: a1")


@pytest.mark.asyncio
async def test_missing_and_inaccessible_agents_return_identical_404_body():
    missing = _service()
    missing._load_accessible_agent = AsyncMock(side_effect=A2AAgentNotFoundError("A2A Agent not found with ID: a1"))
    inaccessible = _service()
    inaccessible._load_accessible_agent = AsyncMock(side_effect=A2AAgentNotFoundError("Agent not found"))
    missing_outcome = await missing.test_agent(MagicMock(), "a1")
    inaccessible_outcome = await inaccessible.test_agent(MagicMock(), "a1")
    assert missing_outcome == inaccessible_outcome
    assert missing_outcome.status_code == 404


@pytest.mark.asyncio
async def test_agent_error_classified_502_without_upstream_detail():
    service = _service(invoke=AsyncMock(side_effect=A2AAgentError("HTTP 503: connect to internal-host.corp:8443 refused")))
    outcome = await service.test_agent(MagicMock(), "a1")
    assert (outcome.status_code, outcome.body["error_type"]) == (502, "agent_error")
    assert outcome.body["error"] == A2A_TEST_AGENT_ERROR_MESSAGE
    assert "internal-host" not in outcome.body["error"]


@pytest.mark.asyncio
async def test_disabled_agent_gets_distinct_502_code():
    service = _service(invoke=AsyncMock(side_effect=A2AAgentDisabledError("A2A Agent 'Agent' is disabled")))
    outcome = await service.test_agent(MagicMock(), "a1")
    assert (outcome.status_code, outcome.body["error_type"], outcome.body["error"]) == (502, "agent_disabled", A2A_TEST_AGENT_DISABLED_MESSAGE)


@pytest.mark.asyncio
async def test_disabled_agent_keeps_admin_contract():
    service = _service(invoke=AsyncMock(side_effect=A2AAgentDisabledError("A2A Agent 'Agent' is disabled")))
    outcome = await service.test_agent(MagicMock(), "a1", include_agent_error_detail=True)
    assert (outcome.body["error_type"], outcome.body["error"]) == ("agent_error", "A2A Agent 'Agent' is disabled")


@pytest.mark.asyncio
async def test_agent_error_detail_returned_when_requested():
    service = _service(invoke=AsyncMock(side_effect=A2AAgentError("HTTP 503: Service Unavailable")))
    outcome = await service.test_agent(MagicMock(), "a1", include_agent_error_detail=True)
    assert (outcome.status_code, outcome.body["error_type"]) == (502, "agent_error")
    assert outcome.body["error"] == "HTTP 503: Service Unavailable"


@pytest.mark.asyncio
async def test_validation_error_classified_422():
    class M(BaseModel):
        x: int

    try:
        M(x="bad")
    except ValidationError as exc:
        err = exc
    service = _service(invoke=AsyncMock(side_effect=err))
    outcome = await service.test_agent(MagicMock(), "a1")
    assert (outcome.status_code, outcome.body["error_type"]) == (422, "validation_error")


@pytest.mark.asyncio
async def test_unexpected_error_classified_500_and_sanitized():
    service = _service(invoke=AsyncMock(side_effect=RuntimeError("secret-token-123")))
    outcome = await service.test_agent(MagicMock(), "a1")
    assert (outcome.status_code, outcome.body["error_type"]) == (500, "internal_error")
    assert "secret-token-123" not in outcome.body["error"]


@pytest.mark.asyncio
async def test_agents_sharing_a_name_resolve_by_id():
    """Two team agents with one name must not raise MultipleResultsFound."""
    # Third-Party
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    # First-Party
    from mcpgateway.db import A2AAgent, Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    for agent_id, team in (("dup-a", "team-a"), ("dup-b", "team-b")):
        db.add(A2AAgent(id=agent_id, name="shared-name", slug=f"shared-name-{team}", endpoint_url="https://example.com/a", visibility="team", team_id=team, enabled=False))
    db.commit()

    outcome = await A2AAgentService().test_agent(db, "dup-b", user_email="u@x.com", token_teams=["team-b"])

    assert (outcome.status_code, outcome.body["error_type"]) == (502, "agent_disabled")
    db.close()


@pytest.mark.asyncio
async def test_public_only_token_gets_404_for_private_agent():
    """A public-only caller sees the same 404 for a private agent as for a missing one."""
    # Third-Party
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    # First-Party
    from mcpgateway.db import A2AAgent, Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(A2AAgent(id="priv", name="priv", slug="priv", endpoint_url="https://example.com/a", visibility="private", owner_email="owner@x.com", enabled=True))
    db.commit()

    service = A2AAgentService()
    hidden = await service.test_agent(db, "priv", user_email="other@x.com", token_teams=[])
    missing = await service.test_agent(db, "nope", user_email="other@x.com", token_teams=[])

    assert hidden.status_code == 404
    assert hidden.body["error"] == missing.body["error"] == A2A_TEST_NOT_FOUND_MESSAGE
    db.close()


@pytest.mark.asyncio
async def test_owner_refusal_is_a_502_agent_error_without_the_task_id():
    """The test route maps the owner refusal to the fixed agent_error body, so the task ID of another caller stays out of it (#7790)."""
    # First-Party
    from mcpgateway.services.a2a_service import A2ATaskOwnerError

    service = _service("generic", invoke=AsyncMock(side_effect=A2ATaskOwnerError("The agent returned task 'secret-task', which another caller created")))

    outcome = await service.test_agent(MagicMock(), "a1", user_email="u@x.com")

    assert outcome.status_code == 502
    assert outcome.body["error_type"] == "agent_error"
    assert "secret-task" not in json.dumps(outcome.body)


def _waiting_task(state="input-required"):
    return {"jsonrpc": "2.0", "id": 1, "result": {"id": "t1", "contextId": "ctx-1", "status": {"state": state, "message": {"role": "agent", "parts": [{"text": "Which city?"}]}}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["input-required", "auth-required"])
async def test_waiting_task_adds_the_input_required_result_for_the_caller(state):
    """The test route returns the same MCP result as a tool call, with a state bound to the caller."""
    # First-Party
    from mcpgateway.services.a2a_input_required import verify_request_state

    service = _service("generic", invoke=AsyncMock(return_value=_waiting_task(state)))

    outcome = await service.test_agent(MagicMock(), "a1", user_email="u@x.com")

    required = outcome.body["inputRequired"]
    assert required["resultType"] == "input_required"
    assert required["inputRequests"]["reply"]["params"]["message"] == "Which city?"
    assert verify_request_state(required["requestState"], "a1", "u@x.com")["task_id"] == "t1"
    assert outcome.body["result"] == _waiting_task(state), "the agent reply stays unchanged"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"ok": True}, {"result": {"id": "t1", "status": {"state": "completed"}}}])
async def test_other_replies_have_no_input_required_result(reply):
    outcome = await _service("generic", invoke=AsyncMock(return_value=reply)).test_agent(MagicMock(), "a1")

    assert "inputRequired" not in outcome.body


@pytest.mark.asyncio
async def test_reply_with_a_valid_state_continues_the_task():
    """The follow-up message goes into the open task, and the final reply is an ordinary result."""
    # First-Party
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required("a1", TaskWait("t1", "input-required", "ctx-1", ""), "u@x.com").request_state
    service = _service("generic", invoke=AsyncMock(return_value={"result": {"id": "t1", "status": {"state": "completed"}}}))

    outcome = await service.test_agent(_db(), "a1", user_email="u@x.com", request_state=state, reply="Paris")

    message = service.invoke_agent.call_args.args[2]["message"]
    assert (message["taskId"], message["contextId"], message["role"], message["parts"]) == ("t1", "ctx-1", "user", [{"text": "Paris"}])
    assert outcome.status_code == 200 and "inputRequired" not in outcome.body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,reply,message",
    [("other@x.com", "Paris", "not issued to this caller"), ("u@x.com", None, "A reply is required"), ("u@x.com", "   ", "A reply is required")],
    ids=["other-caller", "no-reply", "blank-reply"],
)
async def test_continuation_that_is_not_valid_is_422_and_does_not_reach_the_agent(caller, reply, message):
    # First-Party
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required("a1", TaskWait("t1", "input-required", None, ""), "u@x.com").request_state
    service = _service("generic")

    outcome = await service.test_agent(_db(), "a1", user_email=caller, request_state=state, reply=reply)

    assert outcome.status_code == 422
    assert outcome.body["error_type"] == "validation_error" and message in outcome.body["error"]
    service.invoke_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reply_without_a_request_state_is_422_and_does_not_reach_the_agent():
    service = _service("generic")

    outcome = await service.test_agent(_db(), "a1", user_email="u@x.com", reply="Paris")

    assert outcome.status_code == 422 and "requestState is required" in outcome.body["error"]
    service.invoke_agent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["completed", "canceled", "working", "TASK_STATE_FAILED"])
async def test_a_replayed_state_for_a_task_that_no_longer_waits_is_422_and_does_not_reach_the_agent(stored):
    # First-Party
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required("a1", TaskWait("t1", "input-required", None, ""), "u@x.com").request_state
    service = _service("generic")

    outcome = await service.test_agent(_db(stored), "a1", user_email="u@x.com", request_state=state, reply="Paris")

    assert outcome.status_code == 422 and "no longer waits" in outcome.body["error"]
    service.invoke_agent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["input-required", "TASK_STATE_AUTH_REQUIRED", None])
async def test_a_task_that_still_waits_or_is_not_stored_takes_the_reply(stored):
    # First-Party
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required("a1", TaskWait("t1", "input-required", None, ""), "u@x.com").request_state
    service = _service("generic", invoke=AsyncMock(return_value={"result": {"id": "t1", "status": {"state": "completed"}}}))

    outcome = await service.test_agent(_db(stored), "a1", user_email="u@x.com", request_state=state, reply="Paris")

    assert outcome.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("issued_agent, now_offset, message", [("other-agent", 0, "not issued for this agent"), ("a1", 10_000, "expired")])
async def test_a_state_for_another_agent_or_an_expired_state_is_422(monkeypatch, issued_agent, now_offset, message):
    # First-Party
    from mcpgateway.services import a2a_input_required as module
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required(issued_agent, TaskWait("t1", "input-required", None, ""), "u@x.com").request_state
    real_time = module.time.time
    monkeypatch.setattr(module.time, "time", lambda: real_time() + now_offset)
    service = _service("generic")

    outcome = await service.test_agent(_db(), "a1", user_email="u@x.com", request_state=state, reply="Paris")

    assert outcome.status_code == 422 and message in outcome.body["error"]
    service.invoke_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_caller_without_an_email_gets_no_input_required_result():
    service = _service("generic", invoke=AsyncMock(return_value=_waiting_task("input-required")))

    outcome = await service.test_agent(_db(), "a1", user_email=None)

    assert "inputRequired" not in outcome.body


@pytest.mark.asyncio
async def test_a_caller_who_cannot_see_the_agent_is_refused_before_a_state_is_checked():
    """The agent lookup runs first, so a caller without access learns nothing about the state."""
    state = "anything"
    service = _service("generic")
    service._load_accessible_agent = AsyncMock(side_effect=A2AAgentNotFoundError("Agent a1 not found"))

    outcome = await service.test_agent(_db(), "a1", user_email="u@x.com", token_teams=["wrong-team"], request_state=state, reply="Paris")

    assert outcome.status_code == 404
    service.invoke_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_a_continuation_tells_invoke_to_keep_the_content_out_of_the_task():
    """A follow-up reply can come back in the agent history, so the continuation saves the state only."""
    # First-Party
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required("a1", TaskWait("t1", "input-required", None, ""), "u@x.com").request_state
    service = _service("generic", invoke=AsyncMock(return_value={"result": {"id": "t1", "status": {"state": "completed"}}}))

    await service.test_agent(_db(), "a1", user_email="u@x.com")
    assert service.invoke_agent.call_args.kwargs["save_task_content"] is True

    await service.test_agent(_db(), "a1", user_email="u@x.com", request_state=state, reply="Paris")
    assert service.invoke_agent.call_args.kwargs["save_task_content"] is False


@pytest.mark.asyncio
async def test_a_refused_retry_is_logged_without_the_state_or_the_reply(caplog):
    # First-Party
    from mcpgateway.services.a2a_input_required import build_input_required, TaskWait

    state = build_input_required("a1", TaskWait("t1", "input-required", None, ""), "u@x.com").request_state

    with caplog.at_level(logging.WARNING):
        await _service("generic").test_agent(_db(), "a1", user_email="other@x.com", request_state=state, reply="secret-reply")

    assert "Refused an A2A task retry" in caplog.text and "not issued to this caller" in caplog.text
    assert state not in caplog.text and "secret-reply" not in caplog.text
