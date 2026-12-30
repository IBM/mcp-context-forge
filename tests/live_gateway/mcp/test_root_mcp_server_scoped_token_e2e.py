# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_root_mcp_server_scoped_token_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that a server-scoped token stays on its virtual server at the root transports.

The gateway runs as a subprocess with a private SQLite DB. The test registers two virtual servers,
each with its own tool, resource and prompt, and one tool that belongs to no server.
A token scoped to S1 must see and call only S1 content on root ``/mcp``, on ``/servers/{id}/mcp``,
on ``/rpc``, and through a root ``/sse`` session. An unscoped token keeps the gateway-wide view.
"""

# Standard
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_PROTOCOL_VERSION = "2025-03-26"
LABELS = ("s1", "s2", "free")


def _free_port() -> int:
    """Return an ephemeral loopback port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class _Gateway:
    """The running gateway and what the test registered on it."""

    def __init__(self, base_url: str, signing_key: str, admin: httpx.Client) -> None:
        """Keep the connection details and an admin client."""
        self.base_url, self.signing_key, self.admin = base_url, signing_key, admin
        self.server_ids: dict[str, str] = {}

    def scoped_token(self, label: str) -> str:
        """Return an admin token whose scope is limited to the virtual server of ``label``."""
        return make_test_jwt("admin@example.com", is_admin=True, teams=None, scopes={"server_id": self.server_ids[label]}, secret=self.signing_key, algorithm="HS256")

    def unscoped_token(self) -> str:
        """Return an admin token with no server scope."""
        return make_test_jwt("admin@example.com", is_admin=True, teams=None, scopes={"server_id": None}, secret=self.signing_key, algorithm="HS256")


def _create(admin: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST ``body`` to ``path`` as admin and return the created record."""
    response = admin.post(path, json={**body, "visibility": "public"})
    assert response.status_code in (200, 201), f"{path}: {response.text}"
    return response.json()


def _register(admin: httpx.Client, label: str) -> tuple[str, str, str]:
    """Register one tool, one resource and one prompt for ``label``; return their IDs."""
    tool = _create(admin, "/tools", {"tool": {"name": f"{label}-tool", "url": "https://example.com/unused", "integration_type": "REST", "request_type": "GET"}})
    resource = _create(admin, "/resources", {"resource": {"uri": f"file:///{label}-doc.txt", "name": f"{label}-doc", "content": "d"}})
    prompt = _create(admin, "/prompts", {"prompt": {"name": f"{label}-prompt", "template": "x", "arguments": []}})
    return str(tool["id"]), str(resource["id"]), str(prompt["id"])


@pytest.fixture(scope="module")
def gateway(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Gateway]:
    """Start a gateway with two virtual servers and one server-less tool; yield a handle."""
    tmp_path = tmp_path_factory.mktemp("root-mcp-scope-gateway")
    port = _free_port()
    signing_key = secrets.token_urlsafe(48)
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), *[str(Path(path).resolve()) for path in os.getenv("PYTHONPATH", "").split(os.pathsep) if path]]),
        "PORT": str(port),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'gateway.db'}",
        "CACHE_TYPE": "database",
        "REDIS_URL": "",
        "JWT_SECRET_KEY": signing_key,
        "AUTH_ENCRYPTION_SECRET": secrets.token_urlsafe(48),
        "PLATFORM_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "DEFAULT_USER_PASSWORD": secrets.token_urlsafe(32),
        "PLATFORM_ADMIN_EMAIL": "admin@example.com",
        "AUTH_REQUIRED": "true",
        "REQUIRE_USER_IN_DB": "false",
        "MCPGATEWAY_ADMIN_API_ENABLED": "true",
        "MCPGATEWAY_UI_ENABLED": "false",
        "PLUGINS_ENABLED": "false",
        "OBSERVABILITY_ENABLED": "false",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }
    admin_token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key, algorithm="HS256")
    log_path = tmp_path / "gateway.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            base_url = f"http://127.0.0.1:{port}"
            with httpx.Client(base_url=base_url, headers=make_auth_headers(admin_token), timeout=15, trust_env=False) as admin:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()[-5000:]
                    try:
                        if admin.get("/health").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail(f"Gateway startup timed out: {log_path.read_text()[-5000:]}")

                handle = _Gateway(base_url, signing_key, admin)
                try:
                    for label in LABELS:
                        tool_id, resource_id, prompt_id = _register(admin, label)
                        if label != "free":
                            server = _create(
                                admin,
                                "/servers",
                                {
                                    "server": {
                                        "name": f"{label}-server",
                                        "associated_tools": [tool_id],
                                        "associated_resources": [resource_id],
                                        "associated_prompts": [prompt_id],
                                    }
                                },
                            )
                            handle.server_ids[label] = server["id"]
                except Exception as exc:
                    pytest.fail(f"Gateway fixture setup failed: {exc}\n{log_path.read_text()[-5000:]}")
                yield handle
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def _headers(token: str, session_id: str | None = None) -> dict[str, str]:
    """Return streamable HTTP request headers for ``token``."""
    headers = {**make_auth_headers(token), "Accept": "application/json, text/event-stream", "Content-Type": "application/json", "mcp-protocol-version": MCP_PROTOCOL_VERSION}
    if session_id:
        headers["mcp-session-id"] = session_id
    return headers


def _body(response: httpx.Response) -> dict[str, Any]:
    """Return the JSON-RPC body of a JSON or SSE response."""
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line.removeprefix("data:").strip() for line in response.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])
    return response.json()


def _mcp(gateway: _Gateway, path: str, token: str, method: str, params: dict[str, Any] | None = None) -> httpx.Response:
    """Send ``method`` to the streamable HTTP endpoint at ``path`` on a fresh session and return the response."""
    url = f"{gateway.base_url}{path}"
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "scope-e2e", "version": "1"}}}
    opened = httpx.post(url, headers=_headers(token), json=init, timeout=20)
    session_id = opened.headers.get("mcp-session-id")
    if opened.status_code == 200 and session_id:
        httpx.post(url, headers=_headers(token, session_id), json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, timeout=20)
    return httpx.post(url, headers=_headers(token, session_id), json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}, timeout=20)


def _names(response: httpx.Response, key: str) -> list[str]:
    """Return the item names listed by a successful ``*/list`` response."""
    assert response.status_code == 200, response.text
    body = _body(response)
    assert "error" not in body, body
    return sorted(item["name"] for item in body["result"][key])


def _only(names: list[str], label: str) -> bool:
    """Return True when every name in ``names`` belongs to ``label``."""
    return bool(names) and all(label in name for name in names)


def _rejected(response: httpx.Response) -> bool:
    """Return True when the response is an HTTP error, a JSON-RPC error or a tool error result."""
    if response.status_code >= 400:
        return True
    try:
        body = _body(response)
        return "error" in body or body.get("result", {}).get("isError") is True
    except Exception:
        return True


# --- baseline ---------------------------------------------------------------------------------


def test_unscoped_token_on_root_mcp_lists_the_whole_catalog(gateway: _Gateway) -> None:
    """Without a server scope, root /mcp lists tools from every server and the server-less tool."""
    names = _names(_mcp(gateway, "/mcp/", gateway.unscoped_token(), "tools/list"), "tools")

    assert any("s1-tool" in name for name in names)
    assert any("s2-tool" in name for name in names)
    assert any("free-tool" in name for name in names)


# --- the bypass: server-scoped token on root /mcp ---------------------------------------------


@pytest.mark.parametrize(("method", "key"), [("tools/list", "tools"), ("prompts/list", "prompts"), ("resources/list", "resources")])
def test_server_scoped_token_on_root_mcp_lists_only_its_server(gateway: _Gateway, method: str, key: str) -> None:
    """A token scoped to S1 lists only S1 content on root /mcp."""
    names = _names(_mcp(gateway, "/mcp/", gateway.scoped_token("s1"), method), key)

    assert _only(names, "s1"), names


@pytest.mark.parametrize("label", ["s2", "free"])
def test_server_scoped_token_on_root_mcp_cannot_call_out_of_scope_tool(gateway: _Gateway, label: str) -> None:
    """A token scoped to S1 cannot call the S2 tool or the server-less tool on root /mcp."""
    names = _names(_mcp(gateway, "/mcp/", gateway.unscoped_token(), "tools/list"), "tools")
    target = next(name for name in names if f"{label}-tool" in name)

    response = _mcp(gateway, "/mcp/", gateway.scoped_token("s1"), "tools/call", {"name": target, "arguments": {}})

    assert _rejected(response), response.text


def test_server_scoped_token_on_root_mcp_cannot_read_out_of_scope_resource(gateway: _Gateway) -> None:
    """A token scoped to S1 cannot read an S2 resource on root /mcp."""
    response = _mcp(gateway, "/mcp/", gateway.scoped_token("s1"), "resources/read", {"uri": "file:///s2-doc.txt"})

    assert _rejected(response), response.text


def test_server_scoped_token_on_root_mcp_cannot_get_out_of_scope_prompt(gateway: _Gateway) -> None:
    """A token scoped to S1 cannot get an S2 prompt on root /mcp."""
    response = _mcp(gateway, "/mcp/", gateway.scoped_token("s1"), "prompts/get", {"name": "s2-prompt", "arguments": {}})

    assert _rejected(response), response.text


# --- paths that already enforced the scope keep working ---------------------------------------


def test_server_scoped_token_on_its_own_server_path_lists_its_tools(gateway: _Gateway) -> None:
    """A token scoped to S1 lists the S1 tool on /servers/S1/mcp."""
    names = _names(_mcp(gateway, f"/servers/{gateway.server_ids['s1']}/mcp/", gateway.scoped_token("s1"), "tools/list"), "tools")

    assert _only(names, "s1"), names


def test_server_scoped_token_is_denied_on_another_server_path(gateway: _Gateway) -> None:
    """A token scoped to S1 is denied on /servers/S2/mcp."""
    response = _mcp(gateway, f"/servers/{gateway.server_ids['s2']}/mcp/", gateway.scoped_token("s1"), "tools/list")

    assert response.status_code == 403, response.text


def test_server_scoped_token_on_rpc_lists_only_its_server(gateway: _Gateway) -> None:
    """A token scoped to S1 lists only S1 tools on /rpc."""
    with httpx.Client(base_url=gateway.base_url, headers=make_auth_headers(gateway.scoped_token("s1")), timeout=15, trust_env=False) as client:
        response = client.post("/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

    assert response.status_code == 200, response.text
    assert _only(sorted(tool["name"] for tool in response.json()["result"]["tools"]), "s1")


# --- root /sse --------------------------------------------------------------------------------


def _sse_post_endpoint(gateway: _Gateway, token: str) -> str:
    """Open root /sse with ``token`` and return the message endpoint URL announced by the gateway."""
    try:
        with httpx.stream("GET", f"{gateway.base_url}/sse", headers=make_auth_headers(token), timeout=20) as stream:
            assert stream.status_code == 200, f"SSE connection failed with status {stream.status_code}: {stream.text}"
            event = None
            for line in stream.iter_lines():
                if line.startswith("event:"):
                    event = line.removeprefix("event:").strip()
                elif line.startswith("data:") and event == "endpoint":
                    return line.removeprefix("data:").strip()
    except httpx.ReadTimeout:
        pytest.fail("SSE connection timed out waiting for endpoint announcement")
    pytest.fail("Gateway did not announce an SSE message endpoint")


def test_server_scoped_token_on_root_sse_is_opened(gateway: _Gateway) -> None:
    """Root /sse accepts a server-scoped token and announces a session endpoint."""
    endpoint = _sse_post_endpoint(gateway, gateway.scoped_token("s1"))

    assert "session_id=" in endpoint


def _sse_tool_names(gateway: _Gateway, token: str) -> list[str]:
    """Open root /sse with ``token``, POST ``tools/list`` to the announced endpoint, and return the tool names streamed back."""
    request_id = 7
    event = None
    sent = False
    deadline = time.monotonic() + 30
    try:
        with httpx.stream("GET", f"{gateway.base_url}/sse", headers=make_auth_headers(token), timeout=20) as stream:
            assert stream.status_code == 200, f"SSE connection failed with status {stream.status_code}: {stream.text}"
            for line in stream.iter_lines():
                if time.monotonic() > deadline:
                    pytest.fail("Timed out waiting for the tools/list response on /sse")
                if line.startswith("event:"):
                    event = line.removeprefix("event:").strip()
                elif line.startswith("data:"):
                    data = line.removeprefix("data:").strip()
                    if event == "endpoint" and not sent:
                        endpoint = data if data.startswith("http") else f"{gateway.base_url}{data}"
                        posted = httpx.post(endpoint, headers=make_auth_headers(token), json={"jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": {}}, timeout=20)
                        assert posted.status_code in (200, 202), posted.text
                        sent = True
                    elif event == "message" and json.loads(data).get("id") == request_id:
                        body = json.loads(data)
                        assert "error" not in body, body
                        return sorted(tool["name"] for tool in body["result"]["tools"])
    except httpx.ReadTimeout:
        pytest.fail("SSE connection timed out waiting for the tools/list response")
    pytest.fail("Gateway closed the SSE stream without a tools/list response")


def test_server_scoped_token_on_root_sse_lists_only_its_server(gateway: _Gateway) -> None:
    """A token scoped to S1 lists only S1 tools through a root /sse session."""
    names = _sse_tool_names(gateway, gateway.scoped_token("s1"))

    assert _only(names, "s1"), names


def test_malformed_server_scoped_token_on_root_sse_is_denied(gateway: _Gateway) -> None:
    """Root /sse rejects a token with a malformed server scope with 403."""
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, scopes={"server_id": ""}, secret=gateway.signing_key, algorithm="HS256")
    with httpx.stream("GET", f"{gateway.base_url}/sse", headers=make_auth_headers(token), timeout=20) as stream:
        assert stream.status_code == 403
