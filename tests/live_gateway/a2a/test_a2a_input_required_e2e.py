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

OWNER = "admin@example.com"
CALLER = "other-admin@example.com"
ANOTHER_CALLER = "third-admin@example.com"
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
    """Create two more platform admins who own no agent."""
    for email in (CALLER, ANOTHER_CALLER):
        password = "A9!" + "-".join(secrets.token_urlsafe(1) for _ in range(16))  # pragma: allowlist secret
        created = _request(gateway, "POST", "/auth/email/admin/users", json={"email": email, "password": password, "full_name": email, "is_admin": True})
        assert created.status_code in (200, 201), created.text


@pytest.fixture
def agent_server(gateway, stub_agent, callers):  # noqa: F811
    """Register the stub agent, put its tool on a virtual server, and return ``(agent, server_id, tool_name)``."""
    body = {"name": f"e2e-mrtr-{uuid.uuid4().hex[:8]}", "endpoint_url": stub_agent, "agent_type": "generic", "protocol_version": "1.0", "capabilities": {}}
    agent = _request(gateway, "POST", "/a2a", json={"agent": body, "visibility": "public"})
    assert agent.status_code == 201, agent.text
    agent = agent.json()
    server = _request(gateway, "POST", "/servers", json={"server": {"name": f"e2e-srv-{uuid.uuid4().hex[:8]}", "associated_a2a_agents": [agent["id"]]}, "visibility": "public"})
    assert server.status_code == 201, server.text
    return agent, server.json()["id"], f"a2a_{agent['slug']}"


def _call_tool(gateway, server_id, tool_name, *, email=CALLER, capabilities=None, **params):  # noqa: F811
    """Send a modern ``tools/call`` to the virtual server and return the JSON-RPC response."""
    base, key = gateway
    token = make_test_jwt(email, is_admin=True, teams=None, secret=key, algorithm="HS256")
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}} if capabilities is None else capabilities}
    headers = {**make_auth_headers(token), "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/call", "Mcp-Name": tool_name}
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {"query": "weather"}, "_meta": meta, **params}}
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

    body = json.dumps(refused)
    assert "not issued to this caller" in body or "requestState" in body, refused
    assert len(_Agent.received) == calls_before


def test_altered_request_state_is_refused(gateway, agent_server):  # noqa: F811
    """A changed requestState does not continue any task."""
    _, server_id, tool_name = agent_server
    state = _call_tool(gateway, server_id, tool_name)["result"]["requestState"]
    calls_before = len(_Agent.received)

    refused = _call_tool(gateway, server_id, tool_name, **_answer(state[:-4] + "AAAA"))

    assert "not valid" in json.dumps(refused) or refused.get("error") or refused["result"].get("isError"), refused
    assert len(_Agent.received) == calls_before


def test_caller_that_cannot_answer_a_form_gets_the_ordinary_result(gateway, agent_server):  # noqa: F811
    """A caller that did not declare elicitation keeps the current result, with the task state in the text."""
    _, server_id, tool_name = agent_server

    result = _call_tool(gateway, server_id, tool_name, capabilities={})["result"]

    assert result.get("resultType", "complete") == "complete"
    assert result["isError"] is False and "input-required" in json.dumps(result["content"])
