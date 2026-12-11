# -*- coding: utf-8 -*-
# pylint: disable=redefined-outer-name
"""Location: ./tests/live_gateway/e2e/test_rest_delete_body_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check of the request body that a DELETE REST tool sends.

Starts a private gateway subprocess, registers a DELETE REST tool that points
at a local recording HTTP server, then calls the tool over the virtual
server's MCP transport:

- A DELETE whose arguments all go to the URL path sends no body.
- A DELETE with arguments left for the body sends them as the JSON body.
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


class _DeleteHandler(_RecordingHandler):
    """Record the path, raw body and Content-Type of each DELETE request."""

    requests: list = []
    body = b"{}"

    def do_DELETE(self):  # noqa: N802  pylint: disable=invalid-name
        """Record the request, then return 200 with the configured body."""
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self.requests.append((self.command, self.path, raw, self.headers.get("Content-Type")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)


@contextlib.contextmanager
def _call_delete_tool(client, token, arguments, *, tool_name, url_path):
    """Register a DELETE REST tool, then call it via MCP.

    Cleanup (deleting the server/tool, stopping the upstream) always runs on
    exit, including when the caller's assertions raise.

    Args:
        client: Authenticated client for the isolated gateway.
        token: Bearer token for the gateway's MCP transport.
        arguments: Arguments of the ``tools/call`` request.
        tool_name: Unique tool name for this scenario.
        url_path: Path template of the tool URL, for example ``/v1/items/{item_id}``.

    Yields:
        The decoded MCP ``result`` of the ``tools/call`` request.
    """
    _DeleteHandler.requests.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _DeleteHandler)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    tool_id = None
    server_id = None
    try:
        tool_spec = {
            "name": tool_name,
            "description": "Request body probe",
            "integration_type": "REST",
            "url": f"http://127.0.0.1:{upstream.server_port}{url_path}",
            "request_type": "DELETE",
            "headers": {"Content-Type": "application/json"},
            "visibility": "public",
            "input_schema": {"type": "object", "properties": {key: {} for key in arguments}},
        }
        response = client.post("/tools", json={"tool": tool_spec, "team_id": None})
        assert response.status_code == 200, response.text
        tool = response.json()
        tool_id = tool["id"]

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


def test_delete_with_path_arguments_only_sends_no_body(isolated_gateway):  # noqa: F811
    """A DELETE whose arguments all go to the URL path sends no body and no Content-Type."""
    client, token = isolated_gateway.client, isolated_gateway.token
    arguments = {"vmid": 200, "snapname": "s1"}
    with _call_delete_tool(client, token, arguments, tool_name="rest_delete_no_body_probe", url_path="/vms/{vmid}/snapshot/{snapname}") as result:
        assert result.get("isError") is not True, result
        assert _DeleteHandler.requests == [("DELETE", "/vms/200/snapshot/s1", b"", None)]


def test_delete_with_body_arguments_sends_json_body(isolated_gateway):  # noqa: F811
    """A DELETE with arguments left for the body sends them as the JSON body."""
    client, token = isolated_gateway.client, isolated_gateway.token
    arguments = {"item_id": "i1", "reason": "dup"}
    with _call_delete_tool(client, token, arguments, tool_name="rest_delete_body_probe", url_path="/v1/items/{item_id}") as result:
        assert result.get("isError") is not True, result
        assert len(_DeleteHandler.requests) == 1
        method, path, raw, content_type = _DeleteHandler.requests[0]
        assert (method, path, json.loads(raw)) == ("DELETE", "/v1/items/i1", {"reason": "dup"})
        assert content_type == "application/json"
