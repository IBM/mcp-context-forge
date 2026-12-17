# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_tool_rename.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Check tool renames through an isolated gateway's HTTP API.
"""

# Standard
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

# Third-Party
import pytest

# Local
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = pytest.mark.e2e


class _Upstream(BaseHTTPRequestHandler):
    """Serve a local MCP discovery response without tools."""

    def do_POST(self):  # noqa: N802
        """Return empty capabilities for the local test gateway."""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = request.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "rename-test", "version": "1"}}
        elif method == "server/discover":
            result = {"resultType": "complete", "supportedVersions": ["2026-07-28"], "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "rename-test", "version": "1"}}}
        elif method in ("tools/list", "resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        """Suppress local server request logs."""


@pytest.mark.parametrize("isolated_gateway", [{"GATEWAY_ASYNC_LIFECYCLE_ENABLED": "false"}], indirect=True)
def test_name_only_rename_uses_gateway_prefix(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Allow distinct prefixed names and reject a duplicate in the same gateway."""
    client, _token, _base_url, _key = isolated_gateway
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{upstream.server_port}"
    try:
        gateways = []
        for name in ("rename-first", "rename-second"):
            response = client.post("/gateways", json={"name": name, "url": f"{url}/{name}", "transport": "STREAMABLEHTTP", "visibility": "public"})
            assert response.status_code in (200, 201), response.text
            gateways.append(response.json()["id"])

        tools = []
        for name, gateway_id in (("list_users", gateways[0]), ("fetch_users", gateways[1]), ("occupied", gateways[0])):
            response = client.post("/tools", json={"tool": {"name": name, "url": f"{url}/users", "integration_type": "REST", "request_type": "GET", "gateway_id": gateway_id}, "visibility": "public"})
            assert response.status_code in (200, 201), response.text
            tools.append(response.json()["id"])

        response = client.put(f"/tools/{tools[0]}", json={"name": "fetch_users"})
        assert response.status_code == 200, response.text
        assert response.json()["name"] == "rename-first-fetch-users"
        stored = client.get(f"/tools/{tools[0]}")
        assert stored.status_code == 200, stored.text
        assert stored.json()["name"] == "rename-first-fetch-users"

        response = client.put(f"/tools/{tools[0]}", json={"name": "occupied"})
        assert response.status_code == 400, response.text
        assert "rename-first-occupied" in response.json()["detail"]
        stored = client.get(f"/tools/{tools[0]}")
        assert stored.status_code == 200, stored.text
        assert stored.json()["name"] == "rename-first-fetch-users"
    finally:
        upstream.shutdown()
        upstream.server_close()
        worker.join(timeout=5)
