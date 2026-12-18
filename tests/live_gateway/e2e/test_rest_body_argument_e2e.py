# -*- coding: utf-8 -*-
# pylint: disable=redefined-outer-name
"""Location: ./tests/live_gateway/e2e/test_rest_body_argument_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check that a REST tool with ``body_argument`` sends that argument as the
whole JSON request body.

Starts a private gateway subprocess, registers a POST REST tool that points at a
local recording HTTP server, then calls the tool over the virtual server's MCP
transport:

- A JSON array argument arrives as the whole body, and the path argument fills
  the URL.
- An argument without a location returns an MCP error result, and the upstream
  receives no request.
- A ``body_argument`` set by ``PUT /tools/{id}`` on a tool registered without
  one is stored, and the next call sends that argument as the whole body.
"""

from __future__ import annotations

# Standard
import contextlib
from http.server import ThreadingHTTPServer
import json
import threading

# Third-Party
import pytest

# First-Party
from tests.live_gateway.e2e.test_rest_non_json_output_schema_e2e import _RecordingHandler, isolated_gateway  # noqa: F401  pylint: disable=unused-import
from tests.live_gateway.plugins._helpers import create_virtual_server, initialize_session, mcp_headers

pytestmark = pytest.mark.e2e


class _BodyHandler(_RecordingHandler):
    """Record the path and JSON body of each POST request."""

    requests: list = []
    body = b"{}"

    def do_POST(self):  # noqa: N802  pylint: disable=invalid-name
        """Record the request, then return 200 with the configured body."""
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self.requests.append((self.command, self.path, json.loads(raw) if raw else None))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)


@contextlib.contextmanager
def _call_body_tool(client, token, arguments, *, tool_name):
    """Register a POST REST tool with ``body_argument``, then call it via MCP.

    Cleanup (deleting the server/tool, stopping the upstream) always runs on
    exit, including when the caller's assertions raise.

    Args:
        client: Authenticated client for the isolated gateway.
        token: Bearer token for the gateway's MCP transport.
        arguments: Arguments of the ``tools/call`` request.
        tool_name: Unique tool name for this scenario.

    Yields:
        The decoded MCP ``result`` of the ``tools/call`` request.
    """
    _BodyHandler.requests.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _BodyHandler)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    tool_id = None
    server_id = None
    try:
        response = client.post(
            "/tools",
            json={
                "tool": {
                    "name": tool_name,
                    "description": "Whole-body probe",
                    "integration_type": "REST",
                    "url": f"http://127.0.0.1:{upstream.server_port}/v1/lists/{{list_id}}/items",
                    "request_type": "POST",
                    "visibility": "public",
                    "input_schema": {"type": "object", "properties": {"list_id": {"type": "string"}, "items": {"type": "array"}, "note": {"type": "string"}}},
                    "body_argument": "items",
                },
                "team_id": None,
            },
        )
        assert response.status_code == 200, response.text
        tool = response.json()
        tool_id = tool["id"]
        assert tool["bodyArgument"] == "items"

        server_id = create_virtual_server(client, name=f"{tool_name}_server", tool_ids=[tool_id])
        session_id = initialize_session(client, server_id=server_id, token=token)

        call_response = client.post(
            f"/servers/{server_id}/mcp/",
            headers=mcp_headers(token, session_id=session_id),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": arguments}},
        )
        assert call_response.status_code == 200, call_response.text
        payload = call_response.json()
        assert "result" in payload, payload
        yield payload["result"]
    finally:
        try:
            if server_id:
                client.delete(f"/servers/{server_id}")
            if tool_id:
                client.delete(f"/tools/{tool_id}")
        finally:
            upstream.shutdown()
            upstream.server_close()
            worker.join(timeout=5)


def test_array_argument_is_the_whole_body(isolated_gateway):  # noqa: F811
    """The body argument arrives as the whole JSON body, and the path argument fills the URL."""
    client, token = isolated_gateway.client, isolated_gateway.token
    items = [{"ip": "10.0.0.1"}, {"ip": "10.0.0.2"}]
    with _call_body_tool(client, token, {"list_id": "L1", "items": items}, tool_name="rest_body_array_probe") as result:
        assert result.get("isError") is not True, result
        assert _BodyHandler.requests == [("POST", "/v1/lists/L1/items", items)]


def test_argument_without_location_is_rejected_without_upstream_call(isolated_gateway):  # noqa: F811
    """An argument that is neither a path, header nor body argument returns an error and sends no request."""
    client, token = isolated_gateway.client, isolated_gateway.token
    with _call_body_tool(client, token, {"list_id": "L1", "items": [1], "note": "x"}, tool_name="rest_body_extra_probe") as result:
        assert result["isError"] is True
        assert not _BodyHandler.requests


def test_put_sets_body_argument_on_a_registered_tool(isolated_gateway):  # noqa: F811
    """A body_argument set by PUT on a tool registered without one is stored, and the next call sends it as the whole body."""
    client, token = isolated_gateway.client, isolated_gateway.token
    _BodyHandler.requests.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _BodyHandler)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    tool_id = None
    server_id = None
    try:
        response = client.post(
            "/tools",
            json={
                "tool": {
                    "name": "rest_body_put_probe",
                    "description": "Whole-body probe set by PUT",
                    "integration_type": "REST",
                    "url": f"http://127.0.0.1:{upstream.server_port}/v1/lists/{{list_id}}/items",
                    "request_type": "POST",
                    "visibility": "public",
                    "input_schema": {"type": "object", "properties": {"list_id": {"type": "string"}, "items": {"type": "array"}}},
                },
                "team_id": None,
            },
        )
        assert response.status_code == 200, response.text
        tool = response.json()
        tool_id = tool["id"]
        assert tool["bodyArgument"] is None

        response = client.put(f"/tools/{tool_id}", json={"body_argument": "items"})
        assert response.status_code == 200, response.text
        assert client.get(f"/tools/{tool_id}").json()["bodyArgument"] == "items"

        server_id = create_virtual_server(client, name="rest_body_put_probe_server", tool_ids=[tool_id])
        session_id = initialize_session(client, server_id=server_id, token=token)
        items = [{"ip": "10.0.0.3"}]
        call_response = client.post(
            f"/servers/{server_id}/mcp/",
            headers=mcp_headers(token, session_id=session_id),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": {"list_id": "L2", "items": items}}},
        )
        assert call_response.status_code == 200, call_response.text
        result = call_response.json()["result"]
        assert result.get("isError") is not True, result
        assert _BodyHandler.requests == [("POST", "/v1/lists/L2/items", items)]
    finally:
        try:
            if server_id:
                client.delete(f"/servers/{server_id}")
            if tool_id:
                client.delete(f"/tools/{tool_id}")
        finally:
            upstream.shutdown()
            upstream.server_close()
            worker.join(timeout=5)
