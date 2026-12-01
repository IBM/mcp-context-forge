# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_instana_traceparent_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box regression for Instana AutoTrace 3.12 to 3.19 with an inbound ``traceparent`` header.

Those Instana releases accept ``context=`` but raise
``TypeError: parent_context must be an Instana SpanContext or None.`` when the parent
is a plain OpenTelemetry ``SpanContext``. FastAPI native telemetry builds such a parent
from every ``traceparent`` header, so every request returned HTTP 500.

This test boots an isolated gateway subprocess under the real Instana bootstrap
(``AUTOWRAPT_BOOTSTRAP=instana``), sends the ``/health`` and ``/gateways`` routes and
a streamable-HTTP MCP ``initialize`` plus ``tools/call`` with a ``traceparent``
header, and asserts the exact expected status codes. Instana 3.20 and later convert
the parent themselves and act as the control.

Run (opt-in; fails rather than skips when ``INSTANA_TRACEPARENT_E2E=1``)::

    INSTANA_TRACEPARENT_E2E=1 uv run --extra observability \\
        --with "instana==3.15.0" \\
        pytest tests/live_gateway/mcp/test_instana_traceparent_e2e.py -v
"""

# Standard
import asyncio
import re

# Third-Party
import httpx
import pytest

# First-Party
from tests.helpers.auth import make_auth_headers
from tests.live_gateway.helpers.instana_gateway import boot_instana_gateway, installed_instana_version, opt_in_enabled, serve_upstream_mcp, unavailable

pytestmark = pytest.mark.e2e
_OPT_IN = opt_in_enabled("INSTANA_TRACEPARENT_E2E")
_PARENT_TYPE_ERROR = re.compile(r"TypeError:.*parent_context must be an Instana SpanContext")
TRACEPARENT = {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"}  # pragma: allowlist secret
UNREACHABLE_STATUS = 502


@pytest.fixture(scope="module")
def upstream_mcp_server():
    """Serve a real streamable-HTTP MCP upstream exposing an ``echo`` tool."""
    yield from serve_upstream_mcp()


@pytest.fixture(scope="module")
def instana_traceparent_gateway(tmp_path_factory, upstream_mcp_server):  # pylint: disable=redefined-outer-name
    """Boot a gateway under Instana AutoTrace with a registered upstream."""
    if installed_instana_version(_OPT_IN) < (3, 12):
        unavailable("instana < 3.12 does not reach the parent type check; use test_legacy_instana_e2e.py", _OPT_IN)
    yield from boot_instana_gateway(tmp_path_factory, upstream_mcp_server)


def _log(gateway):
    """Return the gateway log text."""
    return gateway["log_path"].read_text()


def test_shim_applies_only_below_instana_3_20(instana_traceparent_gateway):
    """The adapter wraps both tracer methods for 3.12 to 3.19 and leaves 3.20 and later alone."""
    log = _log(instana_traceparent_gateway)
    expected = installed_instana_version(_OPT_IN) < (3, 20)
    for method in ("start_span", "start_as_current_span"):
        adapted = f"Adapted InstanaTracer.{method} to convert OpenTelemetry parent contexts" in log
        assert adapted is expected, log[-3000:]


def test_health_with_traceparent(instana_traceparent_gateway):
    """The minimal reproduction: ``GET /health`` with ``traceparent`` no longer returns 500."""
    response = instana_traceparent_gateway["client"].get("/health", headers=TRACEPARENT)
    assert response.status_code == 200, response.text


def test_gateway_routes_with_traceparent(instana_traceparent_gateway):
    """Each ``/gateways`` route returns its exact expected status when the request carries ``traceparent``."""
    client = instana_traceparent_gateway["client"]
    upstream_alias_url = f'{instana_traceparent_gateway["upstream_url"]}?alias=traceparent'

    created = client.post(
        "/gateways",
        json={"name": "instana-traceparent-created", "url": upstream_alias_url, "transport": "STREAMABLEHTTP", "visibility": "public"},
        headers=TRACEPARENT,
    )
    assert created.status_code == 200, created.text
    gateway_id = created.json()["id"]

    expected = {
        "list": (client.get("/gateways", headers=TRACEPARENT), 200),
        "read": (client.get(f"/gateways/{gateway_id}", headers=TRACEPARENT), 200),
        "impact-preview": (client.get(f"/gateways/{gateway_id}/impact-preview", headers=TRACEPARENT), 200),
        "update": (client.put(f"/gateways/{gateway_id}", json={"description": "updated with traceparent"}, headers=TRACEPARENT), 200),
        "state-off": (client.post(f"/gateways/{gateway_id}/state", params={"activate": "false"}, headers=TRACEPARENT), 200),
        "state-on": (client.post(f"/gateways/{gateway_id}/state", params={"activate": "true"}, headers=TRACEPARENT), 200),
        "tools-refresh": (client.post(f"/gateways/{gateway_id}/tools/refresh", headers=TRACEPARENT), 200),
        "delete": (client.delete(f"/gateways/{gateway_id}", headers=TRACEPARENT), 200),
    }
    mismatches = {name: (response.status_code, wanted, response.text[:300]) for name, (response, wanted) in expected.items() if response.status_code != wanted}
    assert not mismatches, mismatches


def test_create_gateway_with_traceparent_when_upstream_is_unreachable(instana_traceparent_gateway):
    """The production symptom: "add MCP server" with ``traceparent`` reaches the route and fails there, not in telemetry."""
    response = instana_traceparent_gateway["client"].post(
        "/gateways",
        json={"name": "instana-traceparent-unreachable", "url": "http://127.0.0.1:9/mcp", "transport": "STREAMABLEHTTP", "visibility": "public"},
        headers=TRACEPARENT,
    )
    assert response.status_code == UNREACHABLE_STATUS, response.text
    assert not _PARENT_TYPE_ERROR.search(_log(instana_traceparent_gateway)), _log(instana_traceparent_gateway)[-5000:]


def test_mcp_initialize_and_tools_call_with_traceparent(instana_traceparent_gateway):
    """Streamable-HTTP MCP ``initialize`` and ``tools/call`` with ``traceparent`` complete without a parent-type error."""
    # Third-Party
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    gateway = instana_traceparent_gateway

    async def _call():
        http_client = create_mcp_http_client(headers={**make_auth_headers(gateway["token"]), **TRACEPARENT}, timeout=httpx2.Timeout(15.0))
        async with streamable_http_client(f"{gateway['base_url']}/mcp/", http_client=http_client) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream, read_timeout_seconds=15.0) as session:
                await session.initialize()
                return await session.call_tool(gateway["tool_name"], {"text": "traceparent"})

    result = asyncio.run(_call())
    assert not result.is_error, result
    assert any("echo:traceparent" in getattr(item, "text", "") for item in result.content), result
    assert not _PARENT_TYPE_ERROR.search(_log(gateway)), _log(gateway)[-5000:]


def test_requests_without_traceparent_still_pass(instana_traceparent_gateway):
    """Control: the same gateway serves requests without the header."""
    client = instana_traceparent_gateway["client"]
    assert client.get("/health").status_code == 200
    assert client.get("/gateways").status_code == 200


def test_unauthenticated_request_with_traceparent_is_rejected(instana_traceparent_gateway):
    """Deny path: ``traceparent`` does not bypass authentication."""
    with httpx.Client(base_url=instana_traceparent_gateway["base_url"], timeout=15, trust_env=False) as anonymous:
        response = anonymous.get("/gateways", headers=TRACEPARENT)
    assert response.status_code == 401, response.text
