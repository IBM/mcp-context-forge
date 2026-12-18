# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_gateway_header_inheritance.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify gateway header inheritance through real MCP tool calls.

The deny-path tests run once each, outside the allowlist parametrization: a call
without an ``Authorization`` header, a token without ``tools.execute``, and a
caller from another team never reach the upstream tool.
"""

# Standard
from http.server import BaseHTTPRequestHandler
import json
import threading
from types import SimpleNamespace
from typing import Any
import uuid

# Third-Party
import pytest

# Local
from tests.helpers.auth import make_test_jwt, make_test_password
from tests.live_gateway.helpers.isolated_gateway import DualStackThreadingHTTPServer
from tests.live_gateway.plugins._helpers import wait_for_gateway_tools

pytestmark = pytest.mark.e2e


@pytest.fixture
def gateway_environment(request, tmp_path):
    """Configure global forwarding independently of each gateway allowlist.

    Tests that do not parametrize it get passthrough on and sensitive headers off.
    """
    passthrough_enabled, sensitive_enabled = getattr(request, "param", (True, False))
    return {
        "TMPDIR": str(tmp_path),
        "AUTH_CACHE_ENABLED": "false",
        "ENABLE_HEADER_PASSTHROUGH": str(passthrough_enabled).lower(),
        "ENABLE_SENSITIVE_HEADER_PASSTHROUGH": str(sensitive_enabled).lower(),
        "PASSTHROUGH_HEADERS_SOURCE": "env",
        "DEFAULT_PASSTHROUGH_HEADERS": '["X-Tenant-Id", "Cookie", "X-API-Key"]',
        "MCP_CLIENT_CONNECT_MODE": "legacy",
        "GATEWAY_ASYNC_LIFECYCLE_ENABLED": "false",
    }


@pytest.fixture
def upstream():
    """Serve a real MCP tool that reports the headers it receives."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        """Implement the MCP methods needed for registration and invocation."""

        def do_POST(self):  # noqa: N802
            """Handle MCP requests and record tool invocation headers."""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = body["method"]
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            result: dict[str, Any]
            if method == "initialize":
                result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "echo", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": "echo", "description": "Echo headers", "inputSchema": {"type": "object", "properties": {}}}]}
            elif method == "tools/call":
                headers = {key.lower(): value for key, value in self.headers.items()}
                calls.append(headers)
                result = {"content": [{"type": "text", "text": json.dumps(headers)}], "isError": False}
            else:
                result = {}
            response = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def do_GET(self):  # noqa: N802
            """Reject optional SSE listening on this stateless upstream."""
            self.send_response(405)
            self.end_headers()

        def log_message(self, format, *args):
            """Suppress fixture HTTP logs."""

    server = DualStackThreadingHTTPServer(("::", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://localhost:{server.server_port}/mcp", calls
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def _register_echo_tool(client, url: str, **gateway: Any) -> dict[str, Any]:
    """Register the echo upstream as a gateway and return a ``tools/call`` payload for its tool."""
    response = client.post("/gateways", json={"name": f"header-echo-{uuid.uuid4().hex[:8]}", "url": url, "transport": "STREAMABLEHTTP", **gateway})
    assert response.status_code in (200, 201), response.text
    tool = wait_for_gateway_tools(client, response.json()["id"])[0]
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": {}}}


@pytest.mark.parametrize(
    "gateway_environment, allowlist, expected",
    [
        ((True, False), None, {"x-tenant-id"}),
        ((True, True), None, {"x-tenant-id", "cookie", "x-api-key"}),
        ((True, False), ["X-Other", "Cookie", "X-API-Key"], {"x-other", "cookie", "x-api-key"}),
        ((True, True), [], set()),
        ((False, False), None, set()),
        ((False, False), ["X-Other", "Cookie", "X-API-Key"], set()),
        ((False, False), [], set()),
    ],
    indirect=["gateway_environment"],
    ids=["inherited", "inherited-sensitive", "explicit-sensitive", "empty", "disabled-inherited", "disabled-explicit", "disabled-empty"],
)
def test_gateway_header_inheritance(isolated_gateway, gateway_environment, upstream, allowlist, expected):
    """Preserve allowlist semantics across cold and warm tool lookups."""
    client, _, _, _ = isolated_gateway
    url, calls = upstream
    payload = _register_echo_tool(client, url, passthrough_headers=allowlist)
    headers = dict.fromkeys(["X-Tenant-Id", "X-Other", "X-Unlisted", "x-aPi-kEy"], "fixture")
    headers["Cookie"] = "probe=fixture"
    for _ in range(2):
        response = client.post("/rpc", json=payload, headers=headers)
        assert response.status_code == 200, response.text
        assert "error" not in response.json(), response.text
        assert not response.json()["result"].get("isError"), response.text
        forwarded = json.loads(response.json()["result"]["content"][0]["text"])
        for header, value in headers.items():
            assert forwarded.get(header.lower()) == (value if header.lower() in expected else None)
    assert len(calls) == 2


def test_tool_call_without_authorization_header_is_unauthorized(isolated_gateway, upstream):
    """A call that omits the Authorization header is rejected before the tool runs."""
    client, _, _, _ = isolated_gateway
    url, calls = upstream
    payload = _register_echo_tool(client, url)
    request = client.build_request("POST", "/rpc", json=payload)
    del request.headers["Authorization"]
    response = client.send(request)
    assert response.status_code == 401, response.text
    assert not calls


@pytest.fixture
def team_tool(isolated_gateway, upstream):
    """Register the echo tool as a team resource, with a member and an outsider from another team."""
    client, _, _, signing_key = isolated_gateway
    url, calls = upstream
    suffix = uuid.uuid4().hex[:8]
    member = f"header-member-{suffix}@example.com"
    outsider = f"header-outsider-{suffix}@example.com"
    teams = {}
    for label, email in (("owner", member), ("other", outsider)):
        response = client.post(
            "/auth/email/admin/users",
            json={"email": email, "password": make_test_password(), "full_name": "Header Deny Path", "is_admin": False, "is_active": True, "password_change_required": False},
        )
        assert response.status_code in (200, 201), response.text
        response = client.post("/teams/", json={"name": f"header-{label}-{suffix}", "visibility": "private"})
        assert response.status_code in (200, 201), response.text
        teams[label] = response.json()["id"]
        response = client.post(f"/teams/{teams[label]}/members", json={"email": email, "role": "member"})
        assert response.status_code in (200, 201), response.text
    payload = _register_echo_tool(client, url, team_id=teams["owner"], visibility="team")

    def token(email: str, team: str | None, permissions: list[str] | None = None, is_admin: bool = False) -> dict[str, str]:
        """Return Authorization headers for a caller scoped to one team (or, for an admin, all teams)."""
        scopes = {"permissions": permissions} if permissions is not None else None
        jwt = make_test_jwt(email, is_admin=is_admin, teams=[team] if team else None, scopes=scopes, secret=signing_key, include_email_claim=True)
        return {"Authorization": f"Bearer {jwt}"}

    return SimpleNamespace(client=client, payload=payload, calls=calls, token=token, member=member, outsider=outsider, teams=teams)


def test_team_member_can_call_team_tool(team_tool):
    """A non-admin member of the owning team reaches the tool, so the denials below are about permissions."""
    response = team_tool.client.post("/rpc", json=team_tool.payload, headers=team_tool.token(team_tool.member, team_tool.teams["owner"]))
    assert response.status_code == 200, response.text
    assert "error" not in response.json(), response.text
    assert len(team_tool.calls) == 1


@pytest.mark.parametrize("caller", ["admin", "member"])
def test_token_without_tools_execute_is_denied(team_tool, caller):
    """A token scoped to ``tools.read`` gets JSON-RPC ``-32003``, whether the caller is an admin or a team member."""
    if caller == "admin":
        headers = team_tool.token("admin@example.com", None, permissions=["tools.read"], is_admin=True)
    else:
        headers = team_tool.token(team_tool.member, team_tool.teams["owner"], permissions=["tools.read"])
    response = team_tool.client.post("/rpc", json=team_tool.payload, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["error"]["code"] == -32003, response.text
    assert not team_tool.calls


def test_wrong_team_caller_cannot_call_team_tool(team_tool):
    """A non-admin from another team cannot call a team-visible tool, and the upstream is never reached."""
    response = team_tool.client.post("/rpc", json=team_tool.payload, headers=team_tool.token(team_tool.outsider, team_tool.teams["other"]))
    assert response.status_code == 200, response.text
    assert response.json()["error"]["code"] == -32601, response.text
    assert not team_tool.calls
