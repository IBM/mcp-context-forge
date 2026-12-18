# -*- coding: utf-8 -*-
# pylint: disable=redefined-outer-name
"""Location: ./tests/live_gateway/e2e/test_rest_update_tool_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check that ``PUT /tools/{id}`` stores the REST passthrough fields of a
REST tool, and that the next call uses them.

Starts a private gateway subprocess, registers a GET REST tool that points at a
local recording HTTP server, then:

- Sets ``query_mapping`` and ``header_mapping`` with ``PUT /tools/{id}``, reads
  the tool back, and calls it over the virtual server's MCP transport. The
  upstream receives the mapped query parameter and header.
- Sends a ``PUT`` without REST fields. The stored mappings stay.
- Sends a ``PUT`` with an empty ``query_mapping``. It clears that mapping and
  keeps ``header_mapping``.
"""

from __future__ import annotations

# Standard
from http.server import ThreadingHTTPServer
import threading
from urllib.parse import parse_qs, urlparse

# Third-Party
import pytest

# First-Party
from tests.live_gateway.e2e.test_rest_non_json_output_schema_e2e import _RecordingHandler, isolated_gateway  # noqa: F401  pylint: disable=unused-import
from tests.live_gateway.plugins._helpers import create_virtual_server, initialize_session, mcp_headers

pytestmark = pytest.mark.e2e


class _HeaderRecordingHandler(_RecordingHandler):
    """Record the path and the ``X-Trace`` header of each GET request."""

    requests: list = []
    body = b"{}"

    def do_GET(self):  # noqa: N802  pylint: disable=invalid-name
        """Record the request, then return 200 with the configured body."""
        self.requests.append((self.path, self.headers.get("X-Trace")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)


def test_put_stores_rest_mappings_and_the_call_uses_them(isolated_gateway):  # noqa: F811
    """Mappings set by PUT are stored, survive a PUT without REST fields, place the arguments on the next call, and clear on an empty value."""
    client, token = isolated_gateway.client, isolated_gateway.token
    _HeaderRecordingHandler.requests.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _HeaderRecordingHandler)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    tool_id = None
    server_id = None
    try:
        response = client.post(
            "/tools",
            json={
                "tool": {
                    "name": "rest_update_mapping_probe",
                    "description": "Mapping probe",
                    "integration_type": "REST",
                    "url": f"http://127.0.0.1:{upstream.server_port}/v1/search",
                    "request_type": "GET",
                    "visibility": "public",
                    "input_schema": {"type": "object", "properties": {"q": {"type": "string"}, "trace": {"type": "string"}}},
                },
                "team_id": None,
            },
        )
        assert response.status_code == 200, response.text
        tool = response.json()
        tool_id = tool["id"]

        response = client.put(f"/tools/{tool_id}", json={"query_mapping": {"q": "query"}, "header_mapping": {"trace": "X-Trace"}})
        assert response.status_code == 200, response.text

        response = client.put(f"/tools/{tool_id}", json={"description": "Mapping probe, second edit"})
        assert response.status_code == 200, response.text

        stored = client.get(f"/tools/{tool_id}").json()
        assert stored["queryMapping"] == {"q": "query"}
        assert stored["headerMapping"] == {"trace": "X-Trace"}

        server_id = create_virtual_server(client, name="rest_update_mapping_probe_server", tool_ids=[tool_id])
        session_id = initialize_session(client, server_id=server_id, token=token)
        call_response = client.post(
            f"/servers/{server_id}/mcp/",
            headers=mcp_headers(token, session_id=session_id),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": {"q": "beds", "trace": "t-1"}}},
        )
        assert call_response.status_code == 200, call_response.text
        result = call_response.json()["result"]
        assert result.get("isError") is not True, result

        assert len(_HeaderRecordingHandler.requests) == 1
        path, trace_header = _HeaderRecordingHandler.requests[0]
        assert urlparse(path).path == "/v1/search"
        assert parse_qs(urlparse(path).query).get("query") == ["beds"]
        assert trace_header == "t-1"

        response = client.put(f"/tools/{tool_id}", json={"query_mapping": {}})
        assert response.status_code == 200, response.text
        cleared = client.get(f"/tools/{tool_id}").json()
        assert cleared["queryMapping"] == {}
        assert cleared["headerMapping"] == {"trace": "X-Trace"}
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
