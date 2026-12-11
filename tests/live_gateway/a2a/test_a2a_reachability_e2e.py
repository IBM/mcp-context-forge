# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_reachability_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that calls to an A2A agent set reachable and last_seen (#7603).
"""

# Standard
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.a2a.test_a2a_fetch_card_e2e import gateway  # noqa: F401  # pylint: disable=unused-import

pytestmark = pytest.mark.e2e

ANSWER = {"jsonrpc": "2.0", "id": "1", "result": {"output": "ok"}}
JSONRPC_ERROR = {"jsonrpc": "2.0", "id": "1", "error": {"code": -32000, "message": "agent rejected the task"}}


class _Handler(BaseHTTPRequestHandler):
    """Answer every call with HTTP 200, with a JSON-RPC error when the path asks for one."""

    def do_POST(self):
        """Return the answer for the request path."""
        body = json.dumps(JSONRPC_ERROR if self.path.endswith("/error") else ANSWER).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        """Keep the stub server quiet."""


@pytest.fixture(scope="module")
def stub_agent():
    """Serve a stub agent on a loopback port; yield its base URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def closed_port_url():
    """Return an endpoint on a loopback port where nothing listens."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/rpc"


def _request(gateway, method, path, **kwargs):  # noqa: F811
    """Send one request to the gateway with an admin token."""
    base, key = gateway
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=key, algorithm="HS256")
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        return client.request(method, path, headers=make_auth_headers(token), **kwargs)


def _register(gateway, endpoint_url):  # noqa: F811
    """Register an agent at ``endpoint_url`` and return its read body."""
    body = {"name": f"e2e-seen-{uuid.uuid4().hex[:8]}", "endpoint_url": endpoint_url, "agent_type": "generic", "protocol_version": "1.0", "capabilities": {}}
    created = _request(gateway, "POST", "/a2a", json={"agent": body, "visibility": "public"})
    assert created.status_code == 201, created.text
    return created.json()


def _observation(gateway, agent_id):  # noqa: F811
    """Return the reachable and lastSeen values the API reports for the agent."""
    read = _request(gateway, "GET", f"/a2a/{agent_id}").json()
    return read["reachable"], read["lastSeen"]


def _call_tool(gateway, tool_id):  # noqa: F811
    """Call the agent through its MCP tool and return the JSON-RPC response."""
    tool_name = _request(gateway, "GET", f"/tools/{tool_id}").json()["name"]
    return _request(gateway, "POST", "/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {"query": "hello"}}})


def test_agent_nobody_has_called_reports_no_observation(gateway, stub_agent):  # noqa: F811
    """A new agent is neither reachable nor unreachable until the gateway calls it."""
    agent = _register(gateway, f"{stub_agent}/rpc")

    assert agent["reachable"] is None
    assert agent["lastSeen"] is None


def test_invoke_api_records_reachable_for_an_answer_and_a_jsonrpc_error(gateway, stub_agent):  # noqa: F811
    """An answer, including a JSON-RPC error, marks the agent reachable through the A2A API."""
    for path in ("rpc", "error"):
        agent = _register(gateway, f"{stub_agent}/{path}")

        invoked = _request(gateway, "POST", f"/a2a/{agent['name']}/invoke", json={"parameters": {"query": "hello"}, "interaction_type": "query"})
        assert invoked.status_code == 200, invoked.text

        reachable, last_seen = _observation(gateway, agent["id"])
        assert reachable is True
        assert last_seen


def test_invoke_api_records_unreachable_on_a_transport_failure(gateway, closed_port_url):  # noqa: F811
    """A refused connection marks the agent unreachable through the A2A API."""
    agent = _register(gateway, closed_port_url)

    _request(gateway, "POST", f"/a2a/{agent['name']}/invoke", json={"parameters": {"query": "hello"}, "interaction_type": "query"})

    reachable, last_seen = _observation(gateway, agent["id"])
    assert reachable is False
    assert last_seen


def test_mcp_tool_call_records_reachability(gateway, stub_agent, closed_port_url):  # noqa: F811
    """An MCP tool call sets the observation, as the A2A API does."""
    answering = _register(gateway, f"{stub_agent}/rpc")
    refusing = _register(gateway, closed_port_url)

    assert _call_tool(gateway, answering["toolId"]).status_code == 200
    _call_tool(gateway, refusing["toolId"])

    answered, answered_at = _observation(gateway, answering["id"])
    assert answered is True
    assert answered_at
    reachable, last_seen = _observation(gateway, refusing["id"])
    assert reachable is False
    assert last_seen


def test_disabled_agent_reports_no_observation(gateway, stub_agent):  # noqa: F811
    """Disabling an agent clears its observation."""
    agent = _register(gateway, f"{stub_agent}/rpc")
    _request(gateway, "POST", f"/a2a/{agent['name']}/invoke", json={"parameters": {"query": "hello"}, "interaction_type": "query"})
    assert _observation(gateway, agent["id"])[0] is True

    toggled = _request(gateway, "POST", f"/a2a/{agent['id']}/state", params={"activate": "false"})
    assert toggled.status_code == 200, toggled.text

    assert _observation(gateway, agent["id"]) == (None, None)
