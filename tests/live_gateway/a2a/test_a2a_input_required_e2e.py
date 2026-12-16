# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_input_required_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that an MCP client can continue an A2A task that waits for input (#7785).

The caller reaches the agent through a virtual server and does not own the agent.
"""

# Standard
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.a2a.test_a2a_fetch_card_e2e import gateway  # noqa: F401  # pylint: disable=unused-import

pytestmark = pytest.mark.e2e

_RUN = uuid.uuid4().hex[:8]
OWNER = "admin@example.com"
CALLER = f"other-admin-{_RUN}@example.com"
ANOTHER_CALLER = f"third-admin-{_RUN}@example.com"
MEMBER = f"member-{_RUN}@example.com"
NO_ROLE = f"no-role-{_RUN}@example.com"
ANSWER = "Paris-fixture-answer"  # pragma: allowlist secret
MODERN = "2026-07-28"


class _Agent(BaseHTTPRequestHandler):
    """Answer a new message with a task that waits for input, and a message in that task with a final answer."""

    received = []

    def do_POST(self):  # noqa: N802
        """Return the task for the message in the request."""
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        message = (body.get("params") or {}).get("message") or {}
        type(self).received.append(message)
        if message.get("taskId"):
            status = {"state": "completed", "message": {"role": "agent", "parts": [{"text": "It is sunny"}]}}
        elif "login" in json.dumps(message):
            status = {"state": "auth-required", "message": {"role": "agent", "parts": [{"text": "Sign in to continue"}]}}
        else:
            status = {"state": "input-required", "message": {"role": "agent", "parts": [{"text": "Which city?"}]}}
        result = {"id": f"task-{uuid.uuid4().hex[:8]}" if not message.get("taskId") else message["taskId"], "contextId": "ctx-1", "status": status}
        payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        """Keep the stub quiet."""


@pytest.fixture(scope="module")
def stub_agent():
    """Serve a stub agent on a loopback port; yield its URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Agent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/rpc"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def _clear_received():
    """Start each test with no recorded agent messages."""
    _Agent.received.clear()


def _request(gateway, method, path, *, email=OWNER, **kwargs):  # noqa: F811
    """Send one REST request to the gateway as a platform admin."""
    base, key = gateway
    token = make_test_jwt(email, is_admin=True, teams=None, secret=key, algorithm="HS256")
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        return client.request(method, path, headers=make_auth_headers(token), **kwargs)


@pytest.fixture(scope="module")
def callers(gateway):  # noqa: F811
    """Create two more platform admins and two non-admin users. None of them owns an agent. Only ``MEMBER`` may run tools."""
    for email, is_admin in ((CALLER, True), (ANOTHER_CALLER, True), (MEMBER, False), (NO_ROLE, False)):
        password = "A9!" + "-".join(secrets.token_urlsafe(1) for _ in range(16))  # pragma: allowlist secret
        created = _request(gateway, "POST", "/auth/email/admin/users", json={"email": email, "password": password, "full_name": email, "is_admin": is_admin})
        assert created.status_code in (200, 201), created.text
    role = _request(gateway, "POST", "/rbac/roles", json={"name": f"tool-runner-{_RUN}", "description": "Run tools", "scope": "global", "permissions": ["tools.execute", "servers.use"]})
    assert role.status_code == 200, role.text
    granted = _request(gateway, "POST", f"/rbac/users/{MEMBER}/roles", json={"role_id": role.json()["id"], "scope": "global"})
    assert granted.status_code == 200, granted.text


@pytest.fixture
def agent_server(gateway, stub_agent, callers):  # noqa: F811
    """Register the stub agent, put its tool on a virtual server, and yield ``(agent, server_id, tool_name)``. Delete both at the end."""
    body = {"name": f"e2e-mrtr-{uuid.uuid4().hex[:8]}", "endpoint_url": stub_agent, "agent_type": "generic", "protocol_version": "1.0", "capabilities": {}}
    agent = _request(gateway, "POST", "/a2a", json={"agent": body, "visibility": "public"})
    assert agent.status_code == 201, agent.text
    agent = agent.json()
    server = _request(gateway, "POST", "/servers", json={"server": {"name": f"e2e-srv-{uuid.uuid4().hex[:8]}", "associated_a2a_agents": [agent["id"]]}, "visibility": "public"})
    assert server.status_code == 201, server.text
    yield agent, server.json()["id"], f"a2a_{agent['slug']}"
    _request(gateway, "DELETE", f"/servers/{server.json()['id']}")
    _request(gateway, "DELETE", f"/a2a/{agent['id']}")


def _call_tool(gateway, server_id, tool_name, *, email=CALLER, capabilities=None, query="weather", member=False, **params):  # noqa: F811
    """Send a modern ``tools/call`` to the virtual server and return the JSON-RPC response.

    A ``member`` call uses a non-admin, public-only token that holds the permission to run the tool and nothing else.
    """
    base, key = gateway
    if member:
        token = make_test_jwt(email, is_admin=False, teams=[], scopes={"permissions": ["tools.execute", "servers.use"]}, secret=key, algorithm="HS256")
    else:
        token = make_test_jwt(email, is_admin=True, teams=None, secret=key, algorithm="HS256")
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}} if capabilities is None else capabilities}
    headers = {
        **make_auth_headers(token),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": "tools/call",
        "Mcp-Name": tool_name,
    }
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {"query": query}, "_meta": meta, **params}}
    response = httpx.post(f"{base}/servers/{server_id}/mcp", headers=headers, json=payload, timeout=30, trust_env=False)
    assert response.status_code == 200, response.text
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    return next(json.loads(line[len("data:") :].strip()) for line in response.text.splitlines() if line.startswith("data:"))


def _answer(request_state):
    return {"inputResponses": {"reply": {"action": "accept", "content": {"reply": ANSWER}}}, "requestState": request_state}


def test_input_required_result_then_a_retry_finishes_the_task(gateway, agent_server):  # noqa: F811
    """The caller gets the agent question, answers it on the retry, and receives the final result."""
    agent, server_id, tool_name = agent_server

    first = _call_tool(gateway, server_id, tool_name)["result"]
    assert first["resultType"] == "input_required", first
    question = first["inputRequests"]["reply"]["params"]
    assert question["message"] == "Which city?"
    assert isinstance(first["requestState"], str) and first["requestState"]

    final = _call_tool(gateway, server_id, tool_name, **_answer(first["requestState"]))["result"]

    assert final.get("resultType", "complete") == "complete", final
    assert final["isError"] is False and "sunny" in json.dumps(final["content"])
    follow_up = _Agent.received[-1]
    assert follow_up["role"] in {"user", "ROLE_USER"} and [part["text"] for part in follow_up["parts"]] == [ANSWER]
    assert follow_up["taskId"] and follow_up["contextId"] == "ctx-1"

    task = _request(gateway, "GET", f"/v1/a2a/{agent['id']}/tasks/{follow_up['taskId']}")
    assert task.status_code == 200, task.text
    assert task.json()["status"]["state"] == "completed"
    assert ANSWER not in task.text, "the task row does not store the reply"


def test_another_caller_cannot_continue_the_task(gateway, agent_server):  # noqa: F811
    """A requestState issued to one caller does not work for another caller, and the agent is not called again."""
    _, server_id, tool_name = agent_server
    state = _call_tool(gateway, server_id, tool_name, email=CALLER)["result"]["requestState"]
    calls_before = len(_Agent.received)

    refused = _call_tool(gateway, server_id, tool_name, email=ANOTHER_CALLER, **_answer(state))

    assert refused["result"]["isError"] is True, refused
    assert "was not issued to this caller" in json.dumps(refused["result"]["content"]), refused
    assert len(_Agent.received) == calls_before


def test_altered_request_state_is_refused(gateway, agent_server):  # noqa: F811
    """A changed requestState does not continue any task."""
    _, server_id, tool_name = agent_server
    state = _call_tool(gateway, server_id, tool_name)["result"]["requestState"]
    calls_before = len(_Agent.received)

    refused = _call_tool(gateway, server_id, tool_name, **_answer(state[:-4] + "AAAA"))

    assert refused["result"]["isError"] is True, refused
    assert "The requestState is not valid" in json.dumps(refused["result"]["content"]), refused
    assert len(_Agent.received) == calls_before


def test_caller_that_cannot_answer_a_form_gets_the_ordinary_result(gateway, agent_server):  # noqa: F811
    """A caller that did not declare elicitation keeps the current result, with the task state in the text."""
    _, server_id, tool_name = agent_server

    result = _call_tool(gateway, server_id, tool_name, capabilities={})["result"]

    assert result.get("resultType", "complete") == "complete"
    assert result["isError"] is False and "input-required" in json.dumps(result["content"])


def test_a_declined_question_does_not_reach_the_agent(gateway, agent_server):  # noqa: F811
    """A caller who declines the question gets an error, and the gateway sends nothing to the agent."""
    _, server_id, tool_name = agent_server
    state = _call_tool(gateway, server_id, tool_name)["result"]["requestState"]
    calls_before = len(_Agent.received)

    refused = _call_tool(gateway, server_id, tool_name, inputResponses={"reply": {"action": "decline"}}, requestState=state)

    assert refused["result"]["isError"] is True and "reply is required" in json.dumps(refused["result"]["content"]), refused
    assert len(_Agent.received) == calls_before


def test_an_auth_required_task_returns_the_same_input_required_result(gateway, agent_server):  # noqa: F811
    """A task in the auth-required state asks the caller for the reply in the same way."""
    _, server_id, tool_name = agent_server

    first = _call_tool(gateway, server_id, tool_name, query="login")["result"]

    assert first["resultType"] == "input_required", first
    assert first["inputRequests"]["reply"]["params"]["message"] == "Sign in to continue"


def test_a_replayed_state_for_a_finished_task_is_refused(gateway, agent_server):  # noqa: F811
    """After the task completes, the same requestState does not reach the agent again."""
    _, server_id, tool_name = agent_server
    state = _call_tool(gateway, server_id, tool_name)["result"]["requestState"]
    assert _call_tool(gateway, server_id, tool_name, **_answer(state))["result"]["isError"] is False
    calls_before = len(_Agent.received)

    replay = _call_tool(gateway, server_id, tool_name, **_answer(state))

    assert replay["result"]["isError"] is True and "no longer waits" in json.dumps(replay["result"]["content"]), replay
    assert len(_Agent.received) == calls_before


def test_a_non_admin_caller_with_only_the_tool_permission_continues_the_task(gateway, agent_server):  # noqa: F811
    """The caller needs the permission to run the tool. The caller does not need to own the agent or to be an admin."""
    _, server_id, tool_name = agent_server

    first = _call_tool(gateway, server_id, tool_name, email=MEMBER, member=True)["result"]
    assert first["resultType"] == "input_required", first
    final = _call_tool(gateway, server_id, tool_name, email=MEMBER, member=True, **_answer(first["requestState"]))["result"]

    assert final["isError"] is False and "sunny" in json.dumps(final["content"])


def test_a_raw_task_id_in_a_tool_call_does_not_create_a_task_for_the_caller(gateway, agent_server):  # noqa: F811
    """A tools/call that names a task the gateway never stored does not give the caller that task."""
    agent, server_id, tool_name = agent_server
    base, key = gateway
    token = make_test_jwt(CALLER, is_admin=True, teams=None, secret=key, algorithm="HS256")
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}}
    headers = {
        **make_auth_headers(token),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": "tools/call",
        "Mcp-Name": tool_name,
    }
    arguments = {"message": {"taskId": "foreign-task-1", "parts": [{"text": "take over"}]}}
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments, "_meta": meta}}

    response = httpx.post(f"{base}/servers/{server_id}/mcp", headers=headers, json=payload, timeout=30, trust_env=False)

    assert response.status_code == 200, response.text
    assert _request(gateway, "GET", f"/v1/a2a/{agent['id']}/tasks/foreign-task-1").status_code == 404


def test_test_route_returns_input_required_then_continues_and_refuses_another_caller(gateway, agent_server):  # noqa: F811
    """POST /v1/a2a/{agent_id}/test returns inputRequired for a waiting task and continues it with the reply."""
    agent, _server_id, _tool_name = agent_server
    url = f"/v1/a2a/{agent['id']}/test"

    first = _request(gateway, "POST", url, email=CALLER, json={"query": "weather"})
    assert first.status_code == 200, first.text
    required = first.json()["inputRequired"]
    assert required["resultType"] == "input_required" and required["inputRequests"]["reply"]["params"]["message"] == "Which city?"

    stranger = _request(gateway, "POST", url, email=ANOTHER_CALLER, json={"requestState": required["requestState"], "reply": ANSWER})
    assert stranger.status_code == 422 and "not issued to this caller" in stranger.text

    without_state = _request(gateway, "POST", url, email=CALLER, json={"reply": ANSWER})
    assert without_state.status_code == 422, without_state.text
    assert isinstance(without_state.json()["detail"], list), "body validation returns the FastAPI error list"

    final = _request(gateway, "POST", url, email=CALLER, json={"requestState": required["requestState"], "reply": ANSWER})
    assert final.status_code == 200, final.text
    assert "inputRequired" not in final.json() and "sunny" in json.dumps(final.json()["result"])


def test_a_non_admin_caller_without_the_tool_permission_cannot_run_the_tool(gateway, agent_server):  # noqa: F811
    """A caller who holds no role with tools.execute gets an error and the agent is never called."""
    _, server_id, tool_name = agent_server

    refused = _call_tool(gateway, server_id, tool_name, email=NO_ROLE, member=True)

    assert "error" in refused or refused["result"].get("isError") is True, refused
    assert "result" not in refused or refused["result"].get("resultType") != "input_required"
    assert _Agent.received == []
