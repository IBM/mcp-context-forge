# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_legacy_instana_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box regression for legacy Instana AutoTrace (``instana < 3.12``, issue #7208).

Legacy ``InstanaTracer`` rejects the OpenTelemetry ``context=`` keyword used by
FastAPI native telemetry (``start_span``), the MCP SDK 2.x (``start_as_current_span``),
and ContextForge. This test boots an isolated gateway subprocess under the real
Instana AutoTrace bootstrap (``AUTOWRAPT_BOOTSTRAP=instana``), registers a real
streamable-HTTP MCP upstream, and verifies ``/health`` plus an authenticated MCP
``tools/call`` succeed with no escaping context-keyword ``TypeError``.

Run (opt-in; fails rather than skips when ``LEGACY_INSTANA_E2E=1``)::

    LEGACY_INSTANA_E2E=1 uv run --extra observability \\
        --with "instana==3.11.1" \\
        pytest tests/live_gateway/mcp/test_legacy_instana_e2e.py -v

No Instana backend is needed; the agent host points at an unused loopback port.
The gateway uses a private SQLite DB and per-run ephemeral signing keys.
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
_OPT_IN = opt_in_enabled("LEGACY_INSTANA_E2E")
_CONTEXT_TYPE_ERROR = re.compile(r"TypeError:.*unexpected keyword argument '?context'?")


@pytest.fixture(scope="module")
def upstream_mcp_server():
    """Serve a real streamable-HTTP MCP upstream exposing an ``echo`` tool."""
    yield from serve_upstream_mcp()


@pytest.fixture(scope="module")
def legacy_instana_gateway(tmp_path_factory, upstream_mcp_server):  # pylint: disable=redefined-outer-name
    """Boot a gateway under legacy Instana AutoTrace and register the upstream."""
    if installed_instana_version(_OPT_IN) >= (3, 12):
        unavailable("instana supports `context=`; a legacy (< 3.12) sensor is required", _OPT_IN)
    yield from boot_instana_gateway(tmp_path_factory, upstream_mcp_server)


def test_gateway_runs_under_legacy_instana(legacy_instana_gateway):
    """The gateway process is actually instrumented by the legacy Instana sensor and adapter."""
    log = legacy_instana_gateway["log_path"].read_text()
    assert "Adapted legacy InstanaTracer.start_span" in log, log[-3000:]
    assert "Adapted legacy InstanaTracer.start_as_current_span" in log, log[-3000:]


def test_health_ok_under_legacy_instana(legacy_instana_gateway):
    """FastAPI native telemetry calls ``start_span(context=...)`` on every request."""
    response = legacy_instana_gateway["client"].get("/health")
    assert response.status_code == 200, response.text


def test_mcp_tools_call_under_legacy_instana(legacy_instana_gateway):
    """Authenticated streamable-HTTP MCP ``tools/call`` completes with no context TypeError."""
    # Third-Party
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async def _call():
        http_client = create_mcp_http_client(headers=make_auth_headers(legacy_instana_gateway["token"]), timeout=httpx2.Timeout(15.0))
        async with streamable_http_client(f"{legacy_instana_gateway['base_url']}/mcp/", http_client=http_client) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream, read_timeout_seconds=15.0) as session:
                await session.initialize()
                return await session.call_tool(legacy_instana_gateway["tool_name"], {"text": "instana"})

    result = asyncio.run(_call())
    assert not result.is_error, result
    assert any("echo:instana" in getattr(item, "text", "") for item in result.content), result

    log = legacy_instana_gateway["log_path"].read_text()
    assert not _CONTEXT_TYPE_ERROR.search(log), log[-5000:]


def test_unauthenticated_mcp_rejected_under_legacy_instana(legacy_instana_gateway):
    """Deny path: unauthenticated MCP requests are still rejected."""
    with httpx.Client(base_url=legacy_instana_gateway["base_url"], timeout=15, trust_env=False) as anonymous:
        response = anonymous.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Accept": "application/json, text/event-stream"})
    assert response.status_code == 401, response.text
