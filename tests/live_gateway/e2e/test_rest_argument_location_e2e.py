# -*- coding: utf-8 -*-
# pylint: disable=redefined-outer-name
"""Location: ./tests/live_gateway/e2e/test_rest_argument_location_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check that a non-GET REST tool sends each argument to its mapped
location.

Starts a private gateway subprocess, registers a POST REST tool that points at
a local recording HTTP server, then calls the tool over the virtual server's
MCP transport:

- A ``query_mapping`` argument goes to the query string. The other arguments
  form the JSON body.
- A ``header_mapping`` argument goes only to its header.
- A tool without mappings keeps the query string of its URL, and all
  arguments form the JSON body.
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

_PROBE_HEADER = "X-Location-Probe"


class _LocationHandler(_RecordingHandler):
    """Record the path, JSON body and probe header of each POST request."""

    requests: list = []
    body = b"{}"

    def do_POST(self):  # noqa: N802  pylint: disable=invalid-name
        """Record the request, then return 200 with the configured body."""
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self.requests.append((self.command, self.path, json.loads(raw) if raw else None, self.headers.get(_PROBE_HEADER)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)


@contextlib.contextmanager
def _call_post_tool(client, token, arguments, *, tool_name, url_suffix="", query_mapping=None, header_mapping=None):
    """Register a POST REST tool, then call it via MCP.

    Cleanup (deleting the server/tool, stopping the upstream) always runs on
    exit, including when the caller's assertions raise.

    Args:
        client: Authenticated client for the isolated gateway.
        token: Bearer token for the gateway's MCP transport.
        arguments: Arguments of the ``tools/call`` request.
        tool_name: Unique tool name for this scenario.
        url_suffix: Query string appended to the tool URL.
        query_mapping: ``query_mapping`` of the tool, or None.
        header_mapping: ``header_mapping`` of the tool, or None.

    Yields:
        The decoded MCP ``result`` of the ``tools/call`` request.
    """
    _LocationHandler.requests.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _LocationHandler)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    tool_id = None
    server_id = None
    try:
        tool_spec = {
            "name": tool_name,
            "description": "Argument location probe",
            "integration_type": "REST",
            "url": f"http://127.0.0.1:{upstream.server_port}/v1/items{url_suffix}",
            "request_type": "POST",
            "visibility": "public",
            "input_schema": {"type": "object", "properties": {key: {} for key in arguments}},
        }
        if query_mapping is not None:
            tool_spec["query_mapping"] = query_mapping
        if header_mapping is not None:
            tool_spec["header_mapping"] = header_mapping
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


def test_query_mapping_sends_query_string_and_body(isolated_gateway):  # noqa: F811
    """A mapped argument goes to the query string and the other arguments form the body."""
    client, token = isolated_gateway.client, isolated_gateway.token
    arguments = {"dryRun": True, "name": "box"}
    with _call_post_tool(client, token, arguments, tool_name="rest_location_query_probe", url_suffix="?static=1", query_mapping={"dryRun": "dry_run"}) as result:
        assert result.get("isError") is not True, result
        assert _LocationHandler.requests == [("POST", "/v1/items?static=1&dry_run=true", {"name": "box"}, None)]


def test_header_mapping_sends_header_only(isolated_gateway):  # noqa: F811
    """A header-mapped argument goes only to its header."""
    client, token = isolated_gateway.client, isolated_gateway.token
    arguments = {"probe": "p-1", "name": "box"}
    with _call_post_tool(client, token, arguments, tool_name="rest_location_header_probe", header_mapping={"probe": _PROBE_HEADER}) as result:
        assert result.get("isError") is not True, result
        assert _LocationHandler.requests == [("POST", "/v1/items", {"name": "box"}, "p-1")]


def test_tool_without_mappings_keeps_url_query_string(isolated_gateway):  # noqa: F811
    """A tool without mappings keeps its URL query string and sends all arguments in the body."""
    client, token = isolated_gateway.client, isolated_gateway.token
    with _call_post_tool(client, token, {"name": "box"}, tool_name="rest_location_plain_probe", url_suffix="?sig=abc") as result:
        assert result.get("isError") is not True, result
        assert _LocationHandler.requests == [("POST", "/v1/items?sig=abc", {"name": "box"}, None)]
