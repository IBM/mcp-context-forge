# -*- coding: utf-8 -*-
# Copyright contributors to the MCP-CONTEXT-FORGE project
# SPDX-License-Identifier: Apache-2.0
"""Verify partial tool updates that send only the request type against a live gateway."""

# Future
from __future__ import annotations

# Standard
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import threading
from typing import Any

# Third-Party
import psutil
import pytest

# Local
from tests.live_gateway.e2e.test_candidate_credential_handshake import (
    _DualStackThreadingHTTPServer,
    _GatewayFixture,
    _request_json,
    isolated_gateway,  # noqa: F401  pylint: disable=unused-import
)

pytestmark = pytest.mark.e2e

_MCP_TOOL_NAME = "request-type-probe"


@pytest.fixture
def gateway_environment(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Configure the isolated gateway and clean up its Windows worker processes."""
    yield {
        "PAGINATION_DEFAULT_PAGE_SIZE": "2",
        "GATEWAY_ASYNC_LIFECYCLE_ENABLED": "false",
        "MCP_CLIENT_CONNECT_MODE": "legacy",
        "AUTO_CREATE_PERSONAL_TEAMS": "false",
        "LLMCHAT_ENABLED": "false",
        "PYTHONUTF8": "1",
        "RATE_LIMITING_ENABLED": "false",
        "ARGON2ID_TIME_COST": "1",
        "ARGON2ID_MEMORY_COST": "1024",
        "TMP": str(tmp_path),
        "TEMP": str(tmp_path),
        "TMPDIR": str(tmp_path),
        **{key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ},
    }
    if os.name == "nt":
        # TerminateProcess skips the gateway's lifespan cleanup on Windows.
        workers = []
        for process in psutil.process_iter(["name"]):
            try:
                if "python" in (process.info["name"] or "").lower() and Path(process.cwd()) == tmp_path:
                    process.terminate()
                    workers.append(process)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        _, alive = psutil.wait_procs(workers, timeout=5)
        for process in alive:
            process.kill()
        _, alive = psutil.wait_procs(alive, timeout=5)
        assert not alive, "Gateway workers did not exit"


@pytest.fixture
def upstream() -> Iterator[str]:
    """Serve one MCP tool over real Streamable HTTP connections."""

    class Handler(BaseHTTPRequestHandler):
        """Expose a single-tool MCP catalog."""

        def do_POST(self) -> None:  # noqa: N802
            """Initialize legacy clients, acknowledge notifications, and return the tool list."""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            response: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"]}
            if body["method"] == "initialize":
                response["result"] = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "request-type-upstream", "version": "1"}}
            elif body["method"] == "tools/list":
                response["result"] = {"tools": [{"name": _MCP_TOOL_NAME, "description": "probe", "inputSchema": {"type": "object", "properties": {}}}]}
            elif body["method"] == "ping":
                response["result"] = {}
            else:
                response["error"] = {"code": -32601, "message": "Method not found"}
            encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            """Reject optional SSE listening on this stateless upstream."""
            self.send_response(405)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            """Suppress fixture HTTP logs."""

    server = _DualStackThreadingHTTPServer(("::", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://localhost:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def test_rest_tool_accepts_request_type_only_update(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """A REST tool stores a method sent without its integration type."""
    admin, _, base_url, _ = isolated_gateway
    created = _request_json(
        admin,
        "POST",
        "/tools",
        json={"tool": {"name": "request-type-rest", "url": f"{base_url}/rest", "integration_type": "REST", "request_type": "GET"}},
    )
    tool_id = created["id"]

    updated = _request_json(admin, "PUT", f"/tools/{tool_id}", json={"request_type": "PUT"})
    assert updated["requestType"] == "PUT"
    assert updated["integrationType"] == "REST"
    assert _request_json(admin, "GET", f"/tools/{tool_id}")["requestType"] == "PUT"

    explicit = _request_json(admin, "PUT", f"/tools/{tool_id}", json={"integration_type": "REST", "request_type": "PATCH"})
    assert explicit["requestType"] == "PATCH"

    rejected = admin.put(f"/tools/{tool_id}", json={"integration_type": "REST", "request_type": "SSE"})
    assert rejected.status_code == 422, rejected.text


def test_mcp_tool_rejects_request_type_only_update(isolated_gateway: _GatewayFixture, upstream: str) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """A method-only update cannot replace the transport of a gateway-managed MCP tool."""
    admin, _, _, _ = isolated_gateway
    gateway = _request_json(admin, "POST", "/gateways", json={"name": "request-type-gateway", "url": upstream, "transport": "STREAMABLEHTTP", "visibility": "public"}, timeout=30)
    tools = _request_json(admin, "GET", "/tools", params={"include_inactive": "true", "limit": 0})
    managed = [tool for tool in tools if tool.get("integrationType") == "MCP" and tool.get("gatewayId") == gateway["id"]]
    assert len(managed) == 1, tools
    tool_id = managed[0]["id"]
    stored_transport = managed[0]["requestType"]

    rejected = admin.put(f"/tools/{tool_id}", json={"request_type": "GET"})
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["detail"] == "Request type 'GET' not allowed for MCP integration"
    assert _request_json(admin, "GET", f"/tools/{tool_id}")["requestType"] == stored_transport
