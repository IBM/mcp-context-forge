# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_resource_prompt_extension_headers.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify that pre-fetch plugins set upstream headers for resource reads and prompt gets.

Start the gateway with these settings:

- ``PLUGINS_ENABLED=true``
- ``PLUGINS_CONFIG_FILE=tests/live_gateway/fixtures/extension_headers_config.yaml``

Set MCP_CLI_BASE_URL and JWT_SECRET_KEY for the gateway under test.
Set MCP_EXTHEADERS_UPSTREAM_HOST=host.docker.internal for a gateway running in Docker.
The module skips when the gateway does not run the ``ExtensionHeadersE2E`` plugin.
"""

# Standard
from collections.abc import Iterator
from dataclasses import dataclass, field
import os
import socket
import threading
import time
import uuid

# Third-Party
import httpx
from mcp.server.mcpserver import MCPServer
import pytest
import uvicorn

# Local
from tests.helpers.auth import make_test_jwt
from tests.live_gateway.fixtures.extension_headers import HEADER_NAME, HEADER_VALUE
from tests.live_gateway.helpers.mcp_test_helpers import ADMIN_EMAIL, BASE_URL, JWT_SECRET, skip_no_gateway

pytestmark = [pytest.mark.e2e, skip_no_gateway]


@dataclass
class Upstream:
    """Upstream fixture state: the gateway client, the registered item IDs, and what the upstream saw."""

    client: httpx.Client
    resource_ids: dict[str, str]
    prompt_names: dict[str, str]
    headers: list[dict[str, str]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)

    def caller_header_seen(self) -> bool:
        """Return whether any upstream request carried the plugin header."""
        return any(seen.get(HEADER_NAME.lower()) == HEADER_VALUE for seen in self.headers)


class _HeaderRecorder:
    """ASGI middleware that records the headers of each upstream HTTP request."""

    def __init__(self, app, seen: list[dict[str, str]]):
        self.app = app
        self.seen = seen

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self.seen.append({key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]})
        await self.app(scope, receive, send)


def _plugin_loaded(client: httpx.Client) -> bool:
    """Return whether the admin plugin registry lists the e2e plugin."""
    response = client.get("/admin/plugins", params={"search": "ExtensionHeadersE2E"})
    if response.status_code != 200:
        return False
    payload = response.json()
    plugins = payload["plugins"] if isinstance(payload, dict) else payload
    return any(plugin.get("name") == "ExtensionHeadersE2E" for plugin in plugins)


@pytest.fixture(scope="module")
def upstream() -> Iterator[Upstream]:
    """Register an upstream with allowed and refused resources and prompts, and clean it up."""
    name = f"extheaders{uuid.uuid4().hex[:10]}"
    server = MCPServer(name)
    calls: list[str] = []

    @server.resource(f"test://{name}/allowed")
    def allowed() -> str:
        """Return a fixed text for the allowed resource."""
        calls.append("resource:allowed")
        return "allowed"

    @server.resource(f"test://{name}/refuse")
    def refused() -> str:
        """Return a fixed text for the refused resource."""
        calls.append("resource:refuse")
        return "refused"

    @server.prompt(name="extheaders_allowed")
    def allowed_prompt() -> str:
        """Return a fixed text for the allowed prompt."""
        calls.append("prompt:allowed")
        return "allowed prompt"

    @server.prompt(name="extheaders_refuse")
    def refused_prompt() -> str:
        """Return a fixed text for the refused prompt."""
        calls.append("prompt:refuse")
        return "refused prompt"

    seen: list[dict[str, str]] = []
    host = os.getenv("MCP_EXTHEADERS_UPSTREAM_HOST", "127.0.0.1")
    bind_host = "127.0.0.1" if host in {"127.0.0.1", "localhost"} else "0.0.0.0"  # nosec B104 - Test upstream for a containerized gateway.
    app = _HeaderRecorder(server.streamable_http_app(host=bind_host, stateless_http=True, json_response=True), seen)
    token = make_test_jwt(ADMIN_EMAIL, is_admin=True, teams=None, secret=JWT_SECRET)
    with socket.socket() as listener, httpx.Client(base_url=BASE_URL, headers={"Authorization": f"Bearer {token}"}, timeout=30) as client:
        if not _plugin_loaded(client):
            pytest.skip("Gateway does not run the ExtensionHeadersE2E plugin; see the module docstring.")
        listener.bind((bind_host, 0))
        port = listener.getsockname()[1]
        uv_server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=uv_server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        gateway_id = None
        try:
            deadline = time.monotonic() + 10
            while not uv_server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert uv_server.started, "Upstream failed to start"
            response = client.post("/gateways", json={"name": name, "url": f"http://{host}:{port}/mcp/", "transport": "STREAMABLEHTTP"})
            response.raise_for_status()
            gateway_id = response.json()["id"]
            response = client.get("/resources", params={"gateway_id": gateway_id})
            response.raise_for_status()
            resource_ids = {item["uri"].rsplit("/", 1)[-1]: item["id"] for item in response.json() if item.get("gatewayId") == gateway_id}
            response = client.get("/prompts", params={"gateway_id": gateway_id})
            response.raise_for_status()
            prompt_names = {item["originalName"].rsplit("_", 1)[-1]: item["name"] for item in response.json() if item.get("gatewayId") == gateway_id}
            assert set(resource_ids) == {"allowed", "refuse"}, resource_ids
            assert set(prompt_names) == {"allowed", "refuse"}, prompt_names
            yield Upstream(client=client, resource_ids=resource_ids, prompt_names=prompt_names, headers=seen, calls=calls)
        finally:
            if gateway_id:
                client.delete(f"/gateways/{gateway_id}").raise_for_status()
            uv_server.should_exit = True
            thread.join(timeout=10)


def test_resource_read_sends_plugin_header_upstream(upstream: Upstream) -> None:
    """A resource_pre_fetch plugin header reaches the upstream resources/read request."""
    upstream.headers.clear()
    response = upstream.client.get(f"/resources/{upstream.resource_ids['allowed']}")
    response.raise_for_status()
    assert response.json()["text"] == "allowed"
    assert "resource:allowed" in upstream.calls
    assert upstream.caller_header_seen(), upstream.headers


def test_refused_resource_read_makes_no_upstream_call(upstream: Upstream) -> None:
    """A refusing resource_pre_fetch plugin returns a JSON-RPC error body, and the upstream sees no request."""
    upstream.headers.clear()
    response = upstream.client.get(f"/resources/{upstream.resource_ids['refuse']}")
    assert "error" in response.json(), response.text
    assert "EXTHEADERS_REFUSED" in response.text
    assert "resource:refuse" not in upstream.calls
    assert upstream.headers == []


def test_prompt_get_sends_plugin_header_upstream(upstream: Upstream) -> None:
    """A prompt_pre_fetch plugin header reaches the upstream prompts/get request."""
    upstream.headers.clear()
    response = upstream.client.post(f"/prompts/{upstream.prompt_names['allowed']}", json={})
    response.raise_for_status()
    assert "allowed prompt" in response.text
    assert "prompt:allowed" in upstream.calls
    assert upstream.caller_header_seen(), upstream.headers


def test_refused_prompt_get_makes_no_upstream_call(upstream: Upstream) -> None:
    """A refusing prompt_pre_fetch plugin returns HTTP 422, and the upstream sees no request."""
    upstream.headers.clear()
    response = upstream.client.post(f"/prompts/{upstream.prompt_names['refuse']}", json={})
    assert response.status_code == 422, response.text
    assert "EXTHEADERS_REFUSED" in response.text
    assert "prompt:refuse" not in upstream.calls
    assert upstream.headers == []
