# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_token_usage_logging.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box tests for API token usage logging on REST routes.

An in-process ASGI transport does not send ``http.disconnect`` after a response, so only a
real server shows whether the usage row survives ``ClientDisconnectMiddleware``.
Each test runs a private gateway subprocess (see ``isolated_gateway``). No Docker stack is required.
"""

# Future
from __future__ import annotations

# Standard
from collections.abc import Iterator
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import json
import threading
import time
from typing import Any, NamedTuple
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers
from tests.live_gateway.e2e.test_candidate_credential_handshake import _DualStackThreadingHTTPServer, _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = pytest.mark.e2e

_REQUEST_COUNT = 5


class _Upstream(NamedTuple):
    """Upstream that holds each request open until ``release`` is set."""

    url: str
    reached: threading.Event
    release: threading.Event


@pytest.fixture
def blocked_upstream() -> Iterator[_Upstream]:
    """Start an upstream that does not answer until the test ends."""
    reached, release = threading.Event(), threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        """Hold every POST request open."""

        def do_POST(self) -> None:  # noqa: N802
            """Signal the arrival of the request, then wait."""
            reached.set()
            release.wait(timeout=60)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  pylint: disable=redefined-builtin
            """Suppress per-request log lines."""

    server = _DualStackThreadingHTTPServer(("::", 0), _Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield _Upstream(f"http://localhost:{server.server_address[1]}", reached, release)
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def _mint_token(client: httpx.Client) -> tuple[str, str]:
    """Create an API token and return its id and bearer value."""
    response = client.post("/tokens", json={"name": f"usage-{uuid.uuid4().hex[:8]}", "expires_in_days": 1})
    assert response.status_code == 201, response.text[:300]
    body = response.json()
    return body["token"]["id"], body["access_token"]


def _wait_for_usage(client: httpx.Client, token_id: str, expected_total: int) -> dict[str, Any]:
    """Poll the usage statistics, because the gateway writes the row after it sends the response."""
    deadline = time.monotonic() + 10
    while True:
        response = client.get(f"/tokens/{token_id}/usage")
        assert response.status_code == 200, response.text[:300]
        stats = response.json()
        if stats["total_requests"] >= expected_total or time.monotonic() > deadline:
            return stats
        time.sleep(0.5)


@pytest.mark.parametrize("isolated_gateway", [{}, {"CLIENT_DISCONNECT_MIDDLEWARE_ENABLED": "false"}], ids=["disconnect-on", "disconnect-off"], indirect=True)
def test_each_rest_request_is_counted(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Each completed REST request writes one usage row."""
    client, _, base_url, _ = isolated_gateway
    token_id, bearer = _mint_token(client)

    for _ in range(_REQUEST_COUNT):
        assert httpx.get(f"{base_url}/tools", headers=make_auth_headers(bearer), timeout=20, trust_env=False).status_code == 200

    stats = _wait_for_usage(client, token_id, _REQUEST_COUNT)
    assert stats["total_requests"] == _REQUEST_COUNT
    assert stats["successful_requests"] == _REQUEST_COUNT


def test_request_abandoned_by_client_is_counted(isolated_gateway: _GatewayFixture, blocked_upstream: _Upstream) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """A request that the client abandons is counted, but not as a success.

    The upstream is still blocked when the row appears, so the gateway also cancelled the handler.
    """
    client, _, base_url, _ = isolated_gateway
    token_id, bearer = _mint_token(client)

    connection = HTTPConnection(base_url.removeprefix("http://"), timeout=20)
    try:
        connection.request("POST", "/v1/mcp-servers/test-handshake", json.dumps({"base_url": blocked_upstream.url}), {**make_auth_headers(bearer), "Content-Type": "application/json"})
        assert blocked_upstream.reached.wait(timeout=20), "The request did not reach the upstream"
    finally:
        connection.close()

    stats = _wait_for_usage(client, token_id, 1)
    assert not blocked_upstream.release.is_set()
    assert stats["total_requests"] == 1
    assert stats["successful_requests"] == 0
    assert stats["blocked_requests"] == 0
