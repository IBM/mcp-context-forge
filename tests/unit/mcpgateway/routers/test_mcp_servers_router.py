# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/routers/test_mcp_servers_router.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for the MCP Servers router.

Tests cover:
    - POST /v1/mcp-servers/test: success, SSRF blocked, no permission, bad UUID
    - _validated_team_id: valid UUID, None, and invalid UUID
"""

# Standard
import socket
import ssl
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import httpx
import httpx2
from mcp.shared.exceptions import MCPError
from mcp.types import ErrorData
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, or_, select
from sqlalchemy.orm import sessionmaker

# First-Party
from mcpgateway.config import settings
from mcpgateway.db import Base, Gateway as DbGateway
from mcpgateway.routers.mcp_servers_router import _validated_team_id, check_mcp_server_connectivity, check_mcp_server_handshake
from mcpgateway.schemas import GatewayHandshakeRequest, GatewayHandshakeResponse, GatewayTestRequest, GatewayTestResponse
from mcpgateway.services.encryption_service import get_encryption_service
from mcpgateway.services.gateway_service import (
    _classify_handshake_error,
    _gateway_test_visibility_filters,
    _HANDSHAKE_AUTH_COPY,
    _HANDSHAKE_INVALID_COPY,
    _HANDSHAKE_PROTOCOL_COPY,
    _HANDSHAKE_TRANSPORT_COPY,
    _SniPinningTransport,
)

# Local
from tests.utils.rbac_mocks import patch_rbac_decorators, restore_rbac_decorators


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def rbac_bypass():
    """Bypass RBAC decorators for unit tests."""
    originals = patch_rbac_decorators()
    yield originals
    restore_rbac_decorators(originals)


@pytest.fixture
def db_session() -> MagicMock:
    """Mock database session."""
    return MagicMock()


@pytest.fixture
def user_ctx(db_session: MagicMock) -> dict[str, Any]:
    """Authenticated admin user context."""
    return {
        "email": "admin@example.com",
        "full_name": "Admin User",
        "is_admin": True,
        "token_teams": None,
        "db": db_session,
        "permissions": ["gateways.read"],
    }


@pytest.fixture
def gateway_test_request() -> GatewayTestRequest:
    """A valid GatewayTestRequest pointing at a public test host."""
    return GatewayTestRequest(
        base_url="http://example.com",
        path="/api/test",
        method="GET",
        headers={},
        body=None,
    )


@pytest.fixture
def configure_allowlist(monkeypatch):
    """Configure gateway test allowlist to allow *.example.com and mock DNS."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", False)
    monkeypatch.setattr(config.settings, "gateway_test_allowed_hosts", ["example.com", "*.example.com"])

    def mock_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 80))]

    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", mock_getaddrinfo)


@pytest.fixture
def configure_handshake_env(configure_allowlist, monkeypatch):  # noqa: ARG001
    """Extend the allowlist+DNS fixture with auto connect mode for discover-path handshake tests."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "mcp_client_connect_mode", "auto")


def _outbound_header(mock_client: AsyncMock, header_name: str) -> str:
    """Return one case-insensitive outbound request header value."""
    sent_headers = mock_client.request.call_args.kwargs["headers"]
    matching_headers = [value for key, value in sent_headers.items() if key.lower() == header_name.lower()]
    assert len(matching_headers) == 1
    return matching_headers[0]


# ---------------------------------------------------------------------------
# Tests: POST /test — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_test_endpoint_success(gateway_test_request, user_ctx, db_session):
    """Valid URL with allowed host returns GatewayTestResponse."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=gateway_test_request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert isinstance(result, GatewayTestResponse)
    assert result.status_code == 200
    assert result.body == {"ok": True}
    assert result.latency_ms >= 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
@pytest.mark.parametrize(
    ("method", "headers", "expected_accept"),
    [
        ("GET", None, "text/event-stream"),
        ("POST", None, "application/json, text/event-stream"),
        ("GET", {"accept": "application/custom"}, "application/custom"),
    ],
    ids=["get-default", "post-default", "caller-override"],
)
async def test_test_endpoint_uses_mcp_safe_accept_header(method, headers, expected_accept, user_ctx, db_session):
    """Connectivity checks default Accept for MCP while preserving caller overrides."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None
    request = GatewayTestRequest(base_url="http://example.com", path="/mcp", method=method, headers=headers, body={"jsonrpc": "2.0"} if method == "POST" else None)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}
    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.status_code == 200
    assert _outbound_header(mock_client, "Accept") == expected_accept


# ---------------------------------------------------------------------------
# Tests: POST /test — SSRF blocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_endpoint_ssrf_blocked(user_ctx, db_session, monkeypatch):
    """URL pointing at a private IP or unlisted host returns 400."""
    from mcpgateway import config

    # No allowed hosts and SSRF protection enabled
    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", False)
    monkeypatch.setattr(config.settings, "gateway_test_allowed_hosts", [])

    db_session.execute.return_value.scalars.return_value.all.return_value = []

    request = GatewayTestRequest(
        base_url="http://internal.private.host",
        path="/secret",
        method="GET",
        headers={},
        body=None,
    )

    result = await check_mcp_server_connectivity(
        request=request,
        team_id=None,
        user=user_ctx,
        db=db_session,
    )

    assert result.status_code == 400
    assert "error" in result.body


# ---------------------------------------------------------------------------
# Tests: POST /test — HTTP error (502)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_test_endpoint_request_error_returns_502(gateway_test_request, user_ctx, db_session):
    """httpx.RequestError during connection is returned as 502."""
    import httpx

    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=gateway_test_request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert result.status_code == 502
    assert "error" in result.body


# ---------------------------------------------------------------------------
# Tests: _validated_team_id helper
# ---------------------------------------------------------------------------


def test_validated_team_id_none_returns_none():
    """None input returns None."""
    assert _validated_team_id(None) is None


def test_validated_team_id_valid_uuid_returns_hex():
    """Valid UUID is normalised to hex string."""
    import uuid

    raw = str(uuid.uuid4())
    result = _validated_team_id(raw)
    # hex form has no hyphens
    assert result is not None
    assert "-" not in result
    assert len(result) == 32


def test_validated_team_id_invalid_uuid_raises_400():
    """Non-UUID string raises HTTP 400."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        _validated_team_id("not-a-valid-uuid-at-all")

    assert exc_info.value.status_code == 400
    assert "Invalid team ID" in exc_info.value.detail


def test_validated_team_id_empty_string_returns_none():
    """Empty string means "no filter" — matches admin _normalize_team_id."""
    assert _validated_team_id("") is None


# ---------------------------------------------------------------------------
# Tests: POST /test — non-JSON response body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_test_endpoint_non_json_response_returns_string_body(gateway_test_request, user_ctx, db_session):
    """Gateway returning non-JSON text → body is plain string, not dict."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.side_effect = ValueError("not json")
    mock_response.text = "plain text response"

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=gateway_test_request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert result.status_code == 200
    assert result.body == {"details": "plain text response"}


# ---------------------------------------------------------------------------
# Tests: POST /test — non-200 status code pass-through
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_test_endpoint_non_200_status_passes_through(user_ctx, db_session):
    """Gateway 404 → response carries status_code 404, not raised as exception."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    request = GatewayTestRequest(
        base_url="http://example.com",
        path="/missing",
        method="GET",
        headers={},
        body=None,
    )

    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.json.return_value = {"error": "not found"}

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert result.status_code == 404
    assert result.body == {"error": "not found"}


# ---------------------------------------------------------------------------
# Tests: POST /test — gateway_test_allow_registered_only mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_endpoint_registered_only_allows_registered_host(user_ctx, db_session, monkeypatch):
    """registered_only=True: URL whose host is in registered DB gateways is allowed."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", True)

    # DB returns the registered gateway URL matching the request host
    db_session.execute.return_value.scalars.return_value.all.return_value = ["http://example.com"]
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    def mock_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 80))]

    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", mock_getaddrinfo)

    request = GatewayTestRequest(
        base_url="http://example.com",
        path="/test",
        method="GET",
        headers={},
        body=None,
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert result.status_code == 200


@pytest.mark.asyncio
async def test_test_endpoint_registered_only_blocks_unregistered_host(user_ctx, db_session, monkeypatch):
    """registered_only=True: URL not in registered gateways returns 400."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", True)
    # No registered gateways → empty allowlist
    db_session.execute.return_value.scalars.return_value.all.return_value = []

    request = GatewayTestRequest(
        base_url="http://internal.private.host",
        path="/secret",
        method="GET",
        headers={},
        body=None,
    )

    result = await check_mcp_server_connectivity(
        request=request,
        team_id=None,
        user=user_ctx,
        db=db_session,
    )

    assert result.status_code == 400
    assert "error" in result.body


# ---------------------------------------------------------------------------
# Tests: POST /test — POST method with body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_test_endpoint_post_method_with_body(user_ctx, db_session):
    """POST request with JSON body is forwarded and 201 response returned."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    request = GatewayTestRequest(
        base_url="http://example.com",
        path="/api/create",
        method="POST",
        headers={"X-Custom-Header": "value"},
        body={"key": "value"},
    )

    mock_response = MagicMock()
    mock_response.status_code = 201
    mock_response.json.return_value = {"id": "abc123"}

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert result.status_code == 201
    assert result.body == {"id": "abc123"}
    # verify the upstream HTTP call used POST
    call_kwargs = mock_client.request.call_args
    assert call_kwargs.kwargs.get("method", "").upper() == "POST" or (call_kwargs.args and call_kwargs.args[0].upper() == "POST")


# ---------------------------------------------------------------------------
# Tests: POST /test — timeout error → 502
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_test_endpoint_timeout_returns_502(gateway_test_request, user_ctx, db_session):
    """httpx.TimeoutException during connection → 502 with error body."""
    import httpx

    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(side_effect=httpx.TimeoutException("request timed out"))
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=gateway_test_request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert result.status_code == 502
    assert "error" in result.body


# ---------------------------------------------------------------------------
# Tests: Deny-path — 401 unauthenticated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unauthenticated_request_returns_401(gateway_test_request, db_session):
    """Request without authenticated user context raises 401."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await check_mcp_server_connectivity(
            request=gateway_test_request,
            team_id=None,
            user=None,
            db=db_session,
        )

    assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# Tests: Deny-path — 403 insufficient permission
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insufficient_permission_returns_403(gateway_test_request, user_ctx, db_session):
    """User without gateways.read permission is denied with 403."""
    from fastapi import HTTPException

    with patch("mcpgateway.middleware.rbac.PermissionService") as mock_ps_class:
        mock_ps = MagicMock()
        mock_ps.check_permission = AsyncMock(return_value=False)
        mock_ps_class.return_value = mock_ps

        with pytest.raises(HTTPException) as exc_info:
            await check_mcp_server_connectivity(
                request=gateway_test_request,
                team_id=None,
                user=user_ctx,
                db=db_session,
            )

    assert exc_info.value.status_code == 403


# ---------------------------------------------------------------------------
# Tests: Deny-path — 403 cross-team team_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cross_team_team_id_returns_403(gateway_test_request, db_session):
    """Non-admin user supplying a team_id outside their authorized teams raises 403."""
    import uuid
    from fastapi import HTTPException

    authorized_team = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa").hex
    foreign_team = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb").hex

    non_admin_user = {
        "email": "user@example.com",
        "full_name": "Regular User",
        "is_admin": False,
        "token_teams": [authorized_team],
        "db": db_session,
    }

    with pytest.raises(HTTPException) as exc_info:
        await check_mcp_server_connectivity(
            request=gateway_test_request,
            team_id=foreign_team,
            user=non_admin_user,
            db=db_session,
        )

    assert exc_info.value.status_code == 403
    assert "team" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_admin_bypass_cross_team_team_id_allowed(gateway_test_request, db_session, monkeypatch):
    """Admin user (token_teams=None) can supply any team_id without 403."""
    import uuid
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", False)
    monkeypatch.setattr(config.settings, "gateway_test_allowed_hosts", ["example.com", "*.example.com"])

    def mock_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 80))]

    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", mock_getaddrinfo)

    foreign_team = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb").hex

    admin_user = {
        "email": "admin@example.com",
        "full_name": "Admin User",
        "is_admin": True,
        "token_teams": None,  # None = admin bypass
        "db": db_session,
    }

    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(
                request=gateway_test_request,
                team_id=foreign_team,
                user=admin_user,
                db=db_session,
            )

    assert result.status_code == 200


# ---------------------------------------------------------------------------
# Tests: POST /test-handshake
# ---------------------------------------------------------------------------


@pytest.fixture
def handshake_request() -> GatewayHandshakeRequest:
    """A valid GatewayHandshakeRequest pointing at a public test host."""
    return GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={})


def _mock_resilient_client(*responses):
    """Build a mock ResilientHttpClient whose request() returns the given responses in order."""
    mock_client = AsyncMock()
    mock_client.request = AsyncMock(side_effect=list(responses))
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    return mock_client


def _json_response(status_code: int, payload):
    """Build a mock httpx.Response with a JSON body."""
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    return response


@pytest.mark.asyncio
async def test_handshake_allowlist_rejection(user_ctx, db_session, monkeypatch):
    """URL rejected by the test policy returns a generic transport failure with no outbound call."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", False)
    monkeypatch.setattr(config.settings, "gateway_test_allowed_hosts", [])

    request = GatewayHandshakeRequest(base_url="http://internal.private.host", path="/mcp")

    mock_client = _mock_resilient_client()
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert isinstance(result, GatewayHandshakeResponse)
    assert result.success is False
    assert result.failure_class == "transport"
    assert "not allowed" in result.error
    mock_client.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_success(handshake_request, user_ctx, db_session):
    """server/discover 200 with a JSON-RPC result yields the server_discover negotiation path."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    tools_list = _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{}, {}, {}]}})
    mock_client = _mock_resilient_client(_discover_success(capabilities={"tools": {}}), tools_list)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "server_discover"
    assert result.protocol_version == "2026-07-28"
    assert result.server_name == "srv"
    assert result.server_version == "1.0"
    assert result.component_counts == {"tools": 3}
    assert result.counts_partial is False
    assert result.credential_source == "none"


def _mock_sdk_session(init_side_effect=None):
    """Build mocked streamable_http_client / ClientSession context managers."""
    init_result = MagicMock()
    init_result.protocol_version = "2025-11-25"
    init_result.server_info.name = "legacy-srv"
    init_result.server_info.version = "2.0"
    init_result.capabilities.tools = MagicMock()
    init_result.capabilities.resources = None
    init_result.capabilities.prompts = None
    init_result.capabilities.model_dump.return_value = {"tools": {}}
    init_result.model_dump.return_value = {"protocolVersion": "2025-11-25"}

    tools_result = MagicMock()
    tools_result.tools = [MagicMock(), MagicMock()]
    tools_result.next_cursor = None

    session = MagicMock()
    session.initialize = AsyncMock(side_effect=init_side_effect, return_value=init_result) if init_side_effect else AsyncMock(return_value=init_result)
    session.list_tools = AsyncMock(return_value=tools_result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)

    transport_cm = MagicMock()
    transport_cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    transport_cm.__aexit__ = AsyncMock(return_value=None)

    return transport_cm, session


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_fallback_to_initialize(handshake_request, user_ctx, db_session):
    """A JSON-RPC -32601 from server/discover falls back to the SDK initialize path."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    discover = _json_response(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}})
    mock_client = _mock_resilient_client(discover)
    transport_cm, session = _mock_sdk_session()

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm) as mock_streamable:
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                with patch("mcpgateway.services.gateway_service._SniPinningTransport", wraps=_SniPinningTransport) as mock_transport:
                    result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "initialize"
    assert result.protocol_version == "2025-11-25"
    assert result.server_name == "legacy-srv"
    assert result.component_counts == {"tools": 2}
    # The SDK keeps the validated hostname; _SniPinningTransport dials the pinned address.
    assert mock_streamable.call_args.kwargs["url"] == "http://example.com/mcp"
    assert mock_transport.call_args.kwargs["sni_hostname"] == "example.com"
    assert mock_transport.call_args.kwargs["pinned_hosts"] == ["8.8.8.8"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_401_is_auth_failure(handshake_request, user_ctx, db_session):
    """HTTP 401 from server/discover short-circuits as an auth failure with no initialize attempt."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_json_response(401, {"error": "unauthorized"}))

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client") as mock_streamable:
            result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "auth"
    mock_streamable.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_connect_error_is_transport_failure(handshake_request, user_ctx, db_session):
    """httpx.ConnectError during server/discover is a transport failure."""
    import httpx

    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "transport"
    assert "Could not reach the MCP server" in result.error


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_initialize_garbage_is_invalid_response(handshake_request, user_ctx, db_session):
    """A decode error during initialize classifies as invalid_response."""
    import json as stdlib_json

    db_session.execute.return_value.scalars.return_value.first.return_value = None

    discover = _json_response(404, {"error": "not found"})
    mock_client = _mock_resilient_client(discover)
    transport_cm, session = _mock_sdk_session(init_side_effect=stdlib_json.JSONDecodeError("Expecting value", "doc", 0))

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "invalid_response"
    assert "not valid MCP" in result.error


@pytest.mark.asyncio
async def test_handshake_unauthenticated_request_returns_401(handshake_request, db_session):
    """Request without authenticated user context raises 401."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await check_mcp_server_handshake(request=handshake_request, team_id=None, user=None, db=db_session)

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_handshake_insufficient_permission_returns_403(handshake_request, user_ctx, db_session):
    """User without gateways.read permission is denied with 403."""
    from fastapi import HTTPException

    with patch("mcpgateway.middleware.rbac.PermissionService") as mock_ps_class:
        mock_ps = MagicMock()
        mock_ps.check_permission = AsyncMock(return_value=False)
        mock_ps_class.return_value = mock_ps

        with pytest.raises(HTTPException) as exc_info:
            await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_handshake_cross_team_team_id_returns_403(handshake_request, db_session):
    """Non-admin user supplying a team_id outside their authorized teams raises 403."""
    import uuid
    from fastapi import HTTPException

    authorized_team = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa").hex
    foreign_team = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb").hex

    non_admin_user = {
        "email": "user@example.com",
        "full_name": "Regular User",
        "is_admin": False,
        "token_teams": [authorized_team],
        "db": db_session,
    }

    with pytest.raises(HTTPException) as exc_info:
        await check_mcp_server_handshake(request=handshake_request, team_id=foreign_team, user=non_admin_user, db=db_session)

    assert exc_info.value.status_code == 403
    assert "team" in exc_info.value.detail.lower()


# ---------------------------------------------------------------------------
# Tests: handshake failure classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("root_cause", "expected"),
    [
        (httpx.HTTPStatusError("unauthorized", request=MagicMock(), response=MagicMock(status_code=401)), ("auth", _HANDSHAKE_AUTH_COPY)),
        (httpx.HTTPStatusError("forbidden", request=MagicMock(), response=MagicMock(status_code=403)), ("auth", _HANDSHAKE_AUTH_COPY)),
        (httpx.HTTPStatusError("teapot", request=MagicMock(), response=MagicMock(status_code=418)), ("invalid_response", _HANDSHAKE_INVALID_COPY)),
        (httpx.ConnectError("connection refused"), ("transport", _HANDSHAKE_TRANSPORT_COPY)),
        (httpx.ReadError("stream closed"), ("transport", _HANDSHAKE_TRANSPORT_COPY)),
        (httpx.PoolTimeout("no free connection"), ("transport", _HANDSHAKE_TRANSPORT_COPY)),
        (httpx.RemoteProtocolError("peer closed connection"), ("transport", _HANDSHAKE_TRANSPORT_COPY)),
        (OSError("network unreachable"), ("transport", _HANDSHAKE_TRANSPORT_COPY)),
        (MCPError.from_error_data(ErrorData(code=-32000, message="server error")), ("protocol", _HANDSHAKE_PROTOCOL_COPY)),
        (RuntimeError("protocol version mismatch"), ("protocol", _HANDSHAKE_PROTOCOL_COPY)),
        (RuntimeError("something else"), ("invalid_response", _HANDSHAKE_INVALID_COPY)),
        (ValueError("junk"), ("invalid_response", _HANDSHAKE_INVALID_COPY)),
    ],
)
def test_classify_handshake_error_classification(root_cause, expected):
    """Each handshake root cause maps to its failure class and actionable copy."""
    assert _classify_handshake_error(root_cause) == expected


# ---------------------------------------------------------------------------
# Tests: handshake credential resolution
# ---------------------------------------------------------------------------


def _mock_gateway(**attributes):
    """Build a registered-gateway row stand-in for credential-resolution tests."""
    gateway = MagicMock()
    gateway.id = "gateway-1"
    gateway.name = "Test Server"
    gateway.auth_type = None
    gateway.auth_value = None
    gateway.oauth_config = None
    gateway.ca_certificate = None
    gateway.ca_certificate_sig = None
    gateway.client_cert = None
    gateway.client_key = None
    gateway.transport = "STREAMABLEHTTP"
    gateway.url = "http://example.com"
    for key, value in attributes.items():
        setattr(gateway, key, value)
    return gateway


def _discover_success(capabilities=None):
    """Build a spec-shaped server/discover response, optionally advertising capabilities."""
    result = {
        "resultType": "complete",
        "supportedVersions": ["2026-07-28"],
        "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "srv", "version": "1.0"}},
    }
    if capabilities is not None:
        result["capabilities"] = capabilities
    return _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": result})


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_gateway_lookup_error_degrades_to_no_credentials(handshake_request, user_ctx, db_session):
    """A failing registered-gateway lookup probes unauthenticated instead of failing the handshake."""
    db_session.execute.side_effect = Exception("db down")

    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "none"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_team_scoped_lookup_filters_by_team(handshake_request, db_session):
    """A supplied team_id narrows the registered-gateway credential lookup to that team."""
    import uuid

    team_id = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb").hex
    admin_user = {"email": "admin@example.com", "full_name": "Admin User", "is_admin": True, "token_teams": None, "db": db_session}
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=team_id, user=admin_user, db=db_session)

    assert result.success is True
    assert "team_id" in str(db_session.execute.call_args[0][0])


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_stored_authcode_without_token_is_auth_failure(handshake_request, user_ctx, db_session):
    """An authorization_code gateway with no stored user token asks the caller to authorize first."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "authorization_code"})

    mock_client = _mock_resilient_client()
    token_storage = MagicMock()
    token_storage.get_user_token = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.token_storage_service.TokenStorageService", return_value=token_storage):
            result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "auth"
    assert "Please authorize Test Server" in result.error
    mock_client.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_stored_authcode_token_sets_bearer_header(handshake_request, user_ctx, db_session):
    """A stored authorization_code token is sent as a bearer header and reported as a stored credential."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "authorization_code"})

    mock_client = _mock_resilient_client(_discover_success())
    token_storage = MagicMock()
    token_storage.get_user_token = AsyncMock(return_value="stored-token")

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.token_storage_service.TokenStorageService", return_value=token_storage):
            result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer stored-token"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_stored_client_credentials_token_used(handshake_request, user_ctx, db_session):
    """A client_credentials gateway mints a token through OAuthManager and sends it."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "client_credentials"})

    mock_client = _mock_resilient_client(_discover_success())
    oauth_manager = MagicMock()
    oauth_manager.get_access_token = AsyncMock(return_value="minted-token")

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.OAuthManager", return_value=oauth_manager):
            result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer minted-token"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_stored_token_retrieval_failure_is_auth(handshake_request, user_ctx, db_session):
    """A token-minting failure surfaces as an auth failure naming the server, with no outbound probe."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "client_credentials"})

    mock_client = _mock_resilient_client()
    oauth_manager = MagicMock()
    oauth_manager.get_access_token = AsyncMock(side_effect=Exception("token endpoint down"))

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.OAuthManager", return_value=oauth_manager):
            result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "auth"
    assert result.error.startswith("Token retrieval failed for MCP server 'Test Server'")
    mock_client.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_stored_basic_auth_dict_is_sent(handshake_request, user_ctx, db_session):
    """A stored basic-auth header dict is forwarded verbatim on the probe."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="basic", auth_value={"Authorization": "Basic abc"})

    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Basic abc"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_stored_basic_auth_string_is_decoded(handshake_request, user_ctx, db_session):
    """An encoded stored auth value is decoded into headers before the probe."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="bearer", auth_value="encoded-value")

    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.decode_auth", return_value={"Authorization": "Bearer decoded"}) as mock_decode:
            result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    mock_decode.assert_called_once_with("encoded-value")
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer decoded"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_form_headers_win_over_stored(user_ctx, db_session):
    """Headers supplied on the request override stored credentials and are reported as form-sourced."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="basic", auth_value={"Authorization": "Basic stored"})

    request = GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={"Authorization": "Bearer typed"})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.credential_source == "form"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer typed"


# ---------------------------------------------------------------------------
# Tests: handshake negotiation fallbacks and transports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_non_json_falls_back_to_initialize(handshake_request, user_ctx, db_session):
    """A 200 server/discover response that is not JSON falls back to the SDK initialize path."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    discover = MagicMock()
    discover.status_code = 200
    discover.json.side_effect = ValueError("not json")
    mock_client = _mock_resilient_client(discover)
    transport_cm, session = _mock_sdk_session()

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "initialize"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_list_failure_keeps_success(handshake_request, user_ctx, db_session):
    """A failing component listing on the discover path still reports a successful handshake."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_discover_success(capabilities={"tools": {}}), httpx.ReadError("stream closed"))

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "server_discover"
    assert result.component_counts is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_initialize_list_failure_keeps_success(handshake_request, user_ctx, db_session):
    """A failing component listing on the initialize path still reports a successful handshake."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    transport_cm, session = _mock_sdk_session()
    session.list_tools = AsyncMock(side_effect=Exception("list failed"))

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "initialize"
    assert result.component_counts is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_sse_gateway_uses_sse_client(handshake_request, user_ctx, db_session):
    """A registered SSE gateway negotiates over the SSE transport with a TLS-verifying client factory."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(transport="sse")

    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    _unused_cm, session = _mock_sdk_session()
    sse_cm = MagicMock()
    sse_cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    sse_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.sse_client", return_value=sse_cm) as mock_sse:
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "initialize"
    mock_sse.assert_called_once()
    # The SDK must see the validated hostname: it rejects an endpoint event whose origin
    # differs from the URL it connected to. Pinning happens in the transport instead.
    assert mock_sse.call_args.kwargs["url"] == "http://example.com/mcp"

    factory = mock_sse.call_args.kwargs["httpx_client_factory"]
    with patch("mcpgateway.services.gateway_service._SniPinningTransport", wraps=_SniPinningTransport) as mock_transport:
        factory_client = factory()
        try:
            assert isinstance(factory_client, httpx2.AsyncClient)
            assert factory_client.follow_redirects is False
        finally:
            await factory_client.aclose()

    assert mock_transport.call_args.kwargs["sni_hostname"] == "example.com"
    assert mock_transport.call_args.kwargs["pinned_hosts"] == ["8.8.8.8"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_initialize_timeout_is_transport(handshake_request, user_ctx, db_session):
    """An initialize timeout reports the generic transport copy without exception detail."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    transport_cm, session = _mock_sdk_session(init_side_effect=TimeoutError())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "transport"
    assert result.error == _HANDSHAKE_TRANSPORT_COPY


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_exception_group_unwraps_root_cause(handshake_request, user_ctx, db_session):
    """A grouped initialize failure is classified from its root cause and keeps the detail suffix."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    transport_cm, session = _mock_sdk_session(init_side_effect=ExceptionGroup("handshake failed", [httpx.ConnectError("connection refused")]))

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is False
    assert result.failure_class == "transport"
    assert result.error == f"{_HANDSHAKE_TRANSPORT_COPY}: connection refused"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_paginated_counts_are_partial(handshake_request, user_ctx, db_session):
    """A paginated component listing on the discover path flags the counts as partial."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    tools_page = _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{}, {}], "nextCursor": "page-2"}})
    mock_client = _mock_resilient_client(_discover_success(capabilities={"tools": {}}), tools_page)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.component_counts == {"tools": 2}
    assert result.counts_partial is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_initialize_paginated_counts_are_partial(handshake_request, user_ctx, db_session):
    """A paginated component listing on the initialize path flags the counts as partial."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    transport_cm, session = _mock_sdk_session()
    tools_result = MagicMock()
    tools_result.tools = [MagicMock()]
    tools_result.next_cursor = "page-2"
    session.list_tools = AsyncMock(return_value=tools_result)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.component_counts == {"tools": 1}
    assert result.counts_partial is True


# ---------------------------------------------------------------------------
# Tests: handshake credential-source accuracy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_non_credential_form_header_keeps_stored_source(user_ctx, db_session):
    """A form header carrying no credential leaves the stored credential and its reported source intact."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="basic", auth_value={"Authorization": "Basic stored"})

    request = GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={"X-Trace-Id": "abc"})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.credential_source == "stored"
    sent_headers = mock_client.request.call_args.kwargs["headers"]
    assert sent_headers["Authorization"] == "Basic stored"
    assert sent_headers["X-Trace-Id"] == "abc"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_non_credential_form_header_without_gateway_stays_none(user_ctx, db_session):
    """A form header carrying no credential does not claim a credential when nothing is stored."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    request = GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={"X-Trace-Id": "abc"})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.credential_source == "none"
    assert mock_client.request.call_args.kwargs["headers"]["X-Trace-Id"] == "abc"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_form_header_replaces_stored_header_of_different_case(user_ctx, db_session):
    """A form header overriding a stored credential header replaces it outright and is reported as form-sourced."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="authheaders", auth_value={"X-API-Key": "stored-key"})  # pragma: allowlist secret

    request = GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={"x-api-key": "typed-key"})  # pragma: allowlist secret
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.credential_source == "form"
    sent_headers = mock_client.request.call_args.kwargs["headers"]
    assert sent_headers["x-api-key"] == "typed-key"
    assert "X-API-Key" not in sent_headers


def test_handshake_candidate_only_requires_gateway_id():
    """Candidate-only validation rejects URL-only gateway selection."""
    with pytest.raises(ValueError, match="gateway_id is required"):
        GatewayHandshakeRequest(
            base_url="http://example.com",
            headers={"X-Api-Key": "candidate"},  # pragma: allowlist secret
            credential_mode="candidate_only",
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_candidate_only_uses_exact_gateway_without_stored_headers(user_ctx, team_b_gateway_db, monkeypatch):
    """Candidate-only validation selects the requested gateway and excludes its stored credentials."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    db = team_b_gateway_db(visibility="public")
    request = GatewayHandshakeRequest(
        gateway_id="gw-team-b",
        base_url="http://example.com",
        path="/mcp",
        headers={"Api-Key": "candidate"},  # pragma: allowlist secret
        credential_mode="candidate_only",
    )
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db)

    assert result.success is True
    assert result.credential_source == "form"
    sent_headers = mock_client.request.call_args.kwargs["headers"]
    assert sent_headers["Api-Key"] == "candidate"
    assert "Authorization" not in sent_headers


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_candidate_only_uses_exact_gateway_when_visible_gateways_share_url(user_ctx, team_b_gateway_db, monkeypatch):
    """Candidate-only validation selects the exact gateway without its stored credentials."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    db = team_b_gateway_db()
    db.add(
        DbGateway(
            id="gw-public",
            name="Public Server",
            slug="public-server",
            url="http://example.com",
            transport="SSE",
            capabilities={},
            enabled=True,
            auth_type="authheaders",
            auth_value={"X-Public-Key": "stored-public"},
            visibility="public",
        )
    )
    db.commit()
    request = GatewayHandshakeRequest(
        gateway_id="gw-public",
        base_url="http://example.com",
        path="/mcp",
        headers={"X-Candidate-Key": "candidate"},
        credential_mode="candidate_only",
    )
    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    _unused_cm, session = _mock_sdk_session()
    sse_cm = MagicMock()
    sse_cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    sse_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.sse_client", return_value=sse_cm) as mock_sse:
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db)

    assert result.success is True
    assert result.credential_source == "form"
    mock_sse.assert_called_once()
    sent_headers = mock_sse.call_args.kwargs["headers"]
    assert sent_headers == {"X-Candidate-Key": "candidate"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_exact_gateway_uses_stored_credentials_by_default(user_ctx, team_b_gateway_db, monkeypatch):
    """Exact gateway selection retains stored credentials when credential mode is omitted."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    db = team_b_gateway_db(visibility="public")
    request = GatewayHandshakeRequest(gateway_id="gw-team-b", base_url="http://example.com", path="/mcp")
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db)

    assert result.success is True
    assert result.credential_source == "stored"
    assert "Authorization" in mock_client.request.call_args.kwargs["headers"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_exact_gateway_url_mismatch_does_not_probe(user_ctx, team_b_gateway_db, monkeypatch):
    """An exact gateway whose URL differs from the request cannot supply connection settings."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    db = team_b_gateway_db(visibility="public", url="http://other.example.com")
    request = GatewayHandshakeRequest(
        gateway_id="gw-team-b",
        base_url="http://example.com",
        headers={"X-Api-Key": "candidate"},  # pragma: allowlist secret
        credential_mode="candidate_only",
    )
    mock_client = _mock_resilient_client()

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db)

    assert result.success is False
    assert result.failure_class == "transport"
    mock_client.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_exact_gateway_respects_visibility(narrowed_user, team_b_gateway_db):
    """Exact selection does not let a team-A token access a team-B gateway."""
    db = team_b_gateway_db()
    request = GatewayHandshakeRequest(
        gateway_id="gw-team-b",
        base_url="http://example.com",
        headers={"X-Api-Key": "candidate"},  # pragma: allowlist secret
        credential_mode="candidate_only",
    )
    mock_client = _mock_resilient_client()

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=narrowed_user, db=db)

    assert result.success is False
    assert result.failure_class == "transport"
    mock_client.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_candidate_only_skips_stored_oauth_token(user_ctx, db_session):
    """Candidate-only validation does not resolve a registered gateway's stored OAuth token."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(id="gateway-1", auth_type="oauth", oauth_config={"grant_type": "authorization_code"})
    request = GatewayHandshakeRequest(
        gateway_id="gateway-1",
        base_url="http://example.com",
        headers={"Authorization": "Bearer candidate"},
        credential_mode="candidate_only",
    )
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as token_storage:
            result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "form"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer candidate"
    token_storage.assert_not_called()


# ---------------------------------------------------------------------------
# Tests: handshake Layer-1 team scoping
# ---------------------------------------------------------------------------


def _mock_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Resolve every hostname to a public address so URL validation stays deterministic."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 80))]


@pytest.fixture
def team_b_gateway_db():
    """Build in-memory sessions holding one enabled team-B gateway with stored basic auth."""
    engines = []
    sessions = []

    def _build(visibility="team", owner_email="owner@example.com", url="http://example.com"):
        engine = create_engine("sqlite:///:memory:")
        session_factory = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)
        Base.metadata.create_all(bind=engine)
        engines.append(engine)
        with session_factory() as setup_session:
            setup_session.add(
                DbGateway(
                    id="gw-team-b",
                    name="Team B Server",
                    slug="team-b-server",
                    url=url,
                    transport="STREAMABLEHTTP",
                    capabilities={},
                    enabled=True,
                    auth_type="basic",
                    auth_value={"Authorization": "Basic teamb"},
                    visibility=visibility,
                    team_id="team-b",
                    owner_email=owner_email,
                )
            )
            setup_session.commit()
        session = session_factory()
        sessions.append(session)
        return session

    yield _build

    for session in sessions:
        session.close()
    for engine in engines:
        engine.dispose()


@pytest.fixture
def grant_stored_credential_authority(monkeypatch):
    """Grant the caller ``gateways.update`` and gateway ownership for stored-credential handshake tests."""
    monkeypatch.setattr("mcpgateway.middleware.rbac.check_permission_inline", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", AsyncMock(return_value=True))


@pytest.fixture
def narrowed_user() -> dict[str, Any]:
    """Non-admin user context narrowed to team-a only."""
    return {
        "email": "user@example.com",
        "full_name": "Narrowed User",
        "is_admin": False,
        "token_teams": ["team-a"],
        "permissions": ["gateways.read"],
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_narrowed_token_cannot_borrow_other_teams_credentials(handshake_request, narrowed_user, team_b_gateway_db):
    """A token scoped to team-a probes without team-b's stored credentials even when no team_id is supplied."""
    db = team_b_gateway_db()
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=narrowed_user, db=db)

    assert result.success is True
    assert result.credential_source == "none"
    assert "Authorization" not in mock_client.request.call_args.kwargs["headers"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env", "grant_stored_credential_authority")
async def test_handshake_token_scoped_to_owning_team_uses_stored_credentials(handshake_request, team_b_gateway_db):
    """A token scoped to the owning team still resolves that team's stored credentials."""
    db = team_b_gateway_db()
    team_b_user = {"email": "user@example.com", "is_admin": False, "token_teams": ["team-b"], "permissions": ["gateways.read"]}
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=team_b_user, db=db)

    assert result.success is True
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Basic teamb"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_admin_token_uses_stored_credentials_across_teams(handshake_request, user_ctx, team_b_gateway_db, monkeypatch):
    """An admin recognised by the platform keeps visibility over team-scoped gateways."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    db = team_b_gateway_db()
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db)

    assert result.success is True
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Basic teamb"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_admin_bypass_excludes_other_users_private_gateways(handshake_request, user_ctx, team_b_gateway_db, monkeypatch):
    """Admin bypass covers public and team rows but never another user's private gateway."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    db = team_b_gateway_db(visibility="private", owner_email="someone-else@example.com")
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db)

    assert result.success is True
    assert result.credential_source == "none"
    assert "Authorization" not in mock_client.request.call_args.kwargs["headers"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_context_without_token_scope_is_not_treated_as_admin(handshake_request, team_b_gateway_db):
    """A non-admin context carrying no token_teams key gets public-only scope, not an admin bypass."""
    db = team_b_gateway_db()
    unscoped_user = {"email": "anonymous", "is_admin": False, "permissions": ["gateways.read"]}
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=unscoped_user, db=db)

    assert result.success is True
    assert result.credential_source == "none"
    assert "Authorization" not in mock_client.request.call_args.kwargs["headers"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_public_only_token_sees_no_private_gateway(handshake_request, team_b_gateway_db):
    """A public-only token (token_teams == []) gets no private row, not even its own."""
    db = team_b_gateway_db(visibility="private", owner_email="user@example.com")
    public_only_user = {"email": "user@example.com", "is_admin": False, "token_teams": [], "permissions": ["gateways.read"]}
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=public_only_user, db=db)

    assert result.success is True
    assert result.credential_source == "none"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_owner_reaches_own_private_gateway(handshake_request, narrowed_user, team_b_gateway_db):
    """A team-scoped token still resolves credentials for a private gateway it owns."""
    db = team_b_gateway_db(visibility="private", owner_email="user@example.com")
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=narrowed_user, db=db)

    assert result.success is True
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Basic teamb"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_connectivity_narrowed_token_does_not_forward_other_teams_credentials(narrowed_user, team_b_gateway_db):
    """POST /test applies the same Layer-1 scope, so team-b's stored header is not forwarded."""
    db = team_b_gateway_db()
    request = GatewayTestRequest(base_url="http://example.com", path="/mcp", method="GET", headers={}, body=None)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}
    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(request=request, team_id=None, user=narrowed_user, db=db)

    assert result.status_code == 200
    assert "Authorization" not in mock_client.request.call_args.kwargs["headers"]


@pytest.mark.asyncio
async def test_handshake_registered_only_allowlist_excludes_other_teams_gateways(handshake_request, narrowed_user, team_b_gateway_db, monkeypatch):
    """registered_only=True: a team-b gateway is invisible to a team-a token, so its host is not probeable."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", True)
    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _mock_getaddrinfo)

    db = team_b_gateway_db()
    # A response is queued so a regression reports the explicit assertions below, not a drained-mock error.
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=narrowed_user, db=db)

    assert result.success is False
    assert result.failure_class == "transport"
    assert "not allowed" in result.error
    mock_client.request.assert_not_called()


@pytest.mark.usefixtures("configure_handshake_env", "grant_stored_credential_authority")
@pytest.mark.asyncio
async def test_handshake_registered_only_allowlist_keeps_public_gateways_probeable(handshake_request, narrowed_user, team_b_gateway_db, monkeypatch):
    """registered_only=True: a public gateway stays probeable by a narrowed token, since public is platform-wide scope."""
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", True)
    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _mock_getaddrinfo)

    db = team_b_gateway_db(visibility="public")
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=narrowed_user, db=db)

    assert result.success is True
    assert result.credential_source == "stored"


# ---------------------------------------------------------------------------
# Tests: handshake SDK fallback address pinning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sni_pinning_transport_dials_pinned_host_with_hostname_identity():
    """The transport rewrites the request onto the pinned address while keeping Host and TLS identity."""
    transport = _SniPinningTransport(sni_hostname="example.com", pinned_hosts=["8.8.8.8"])
    request = httpx2.Request("GET", "http://example.com/mcp")
    dialled = []

    async def _capture(req):
        dialled.append(str(req.url))
        return httpx2.Response(200)

    with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", AsyncMock(side_effect=_capture)):
        await transport.handle_async_request(request)

    assert dialled == ["http://8.8.8.8/mcp"]
    assert str(request.url) == "http://example.com/mcp"
    assert request.headers["Host"] == "example.com"
    assert request.extensions["sni_hostname"] == "example.com"
    await transport.aclose()


@pytest.mark.asyncio
async def test_sni_pinning_transport_refuses_unvalidated_host():
    """The transport refuses to send anywhere but the validated hostname."""
    transport = _SniPinningTransport(sni_hostname="example.com", pinned_hosts=["8.8.8.8"])
    request = httpx2.Request("GET", "http://attacker.example.net/mcp")

    with pytest.raises(httpx2.UnsupportedProtocol):
        await transport.handle_async_request(request)

    await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_form_authorization_skips_unobtainable_stored_oauth_token(user_ctx, db_session):
    """A form Authorization header is used instead of failing on a stored OAuth token the caller overrode."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "authorization_code"})

    request = GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={"Authorization": "Bearer typed"})
    mock_client = _mock_resilient_client(_discover_success())
    token_storage = MagicMock()
    token_storage.get_user_token = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.token_storage_service.TokenStorageService", return_value=token_storage):
            result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "form"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer typed"
    token_storage.get_user_token.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env", "grant_stored_credential_authority")
@pytest.mark.parametrize(("ca_certificate", "signing"), [("ca-pem", True), ("ca-pem", False), (None, True)])
@pytest.mark.parametrize("encrypted", [False, True])
async def test_handshake_uses_gateway_tls_credentials(user_ctx, db_session, monkeypatch, ca_certificate, signing, encrypted):
    """Present stored client credentials with custom or system CA verification."""
    monkeypatch.setattr(settings, "enable_ed25519_signing", signing)
    monkeypatch.setattr(settings, "ed25519_public_key", "test-public-key")
    gateway = _mock_gateway(transport="STREAMABLEHTTP", ca_certificate=ca_certificate, ca_certificate_sig="test-signature", client_cert="client-pem", client_key="key-pem")
    if encrypted:
        gateway.client_key = get_encryption_service(settings.auth_encryption_secret).encrypt_secret("key-pem")
        gateway.auth_type = "oauth"
        gateway.oauth_config = {"grant_type": "client_credentials"}
    db_session.execute.return_value.scalars.return_value.first.return_value = gateway

    request = GatewayHandshakeRequest(base_url="https://example.com", path="/mcp", headers={})
    mock_client = _mock_resilient_client(_json_response(404, {"error": "not found"}))
    transport_cm, session = _mock_sdk_session()
    ssl_context = ssl.create_default_context()

    with (
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client) as mock_resilient,
        patch("mcpgateway.services.gateway_service.validate_signature", return_value=True) as verify_signature,
        patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context", return_value=ssl_context) as mock_ssl,
        patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm),
        patch("mcpgateway.services.gateway_service.ClientSession", return_value=session),
        patch("mcpgateway.services.gateway_service._SniPinningTransport", wraps=_SniPinningTransport) as mock_transport,
        patch("mcpgateway.services.gateway_service.OAuthManager.get_access_token", new_callable=AsyncMock, return_value="test-token") as get_token,
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "stored"
    if ca_certificate and signing:
        verify_signature.assert_called_once_with(ca_certificate.encode(), gateway.ca_certificate_sig, settings.ed25519_public_key)
    else:
        verify_signature.assert_not_called()
    if encrypted:
        get_token.assert_awaited_once_with(gateway.oauth_config, ca_certificate=ca_certificate, client_cert="client-pem", client_key="key-pem")
    mock_ssl.assert_called_once_with(ca_certificate, client_cert="client-pem", client_key="key-pem")
    assert mock_transport.call_args.kwargs["verify"] is ssl_context
    # The stateless discover probe runs first, so it needs the same TLS settings or it fails
    # the handshake before the SDK client is ever built.
    assert mock_resilient.call_args.kwargs["client_args"]["verify"] is ssl_context


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
@pytest.mark.parametrize(
    ("scheme", "oauth", "signature", "public_key"),
    [
        ("https", False, None, "test-public-key"),
        ("https", False, "00", None),
        ("http", True, "invalid-signature", "test-public-key"),
    ],
)
async def test_handshake_rejects_unverified_ca_with_mtls(user_ctx, db_session, monkeypatch, scheme, oauth, signature, public_key):
    """Reject mTLS before the MCP client or the OAuth client sends a request."""
    monkeypatch.setattr(settings, "enable_ed25519_signing", True)
    monkeypatch.setattr(settings, "ed25519_public_key", public_key)
    gateway = _mock_gateway(ca_certificate="ca-pem", ca_certificate_sig=signature, client_cert="client-pem", client_key="key-pem")
    if oauth:
        gateway.auth_type = "oauth"
        gateway.oauth_config = {"grant_type": "client_credentials", "token_url": "https://example.com/token"}
    db_session.execute.return_value.scalars.return_value.first.return_value = gateway
    request = GatewayHandshakeRequest(base_url=f"{scheme}://example.com")
    with (
        patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context") as load_context,
        patch("mcpgateway.services.gateway_service.OAuthManager.get_access_token") as get_token,
        patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client,
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert not result.success
    assert result.failure_class == "transport"
    assert result.error == "The gateway TLS configuration could not be loaded. Check the CA certificate, client certificate, and key."
    load_context.assert_not_called()
    get_token.assert_not_awaited()
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_ignores_tls_material_for_plain_http(user_ctx, db_session, monkeypatch):
    """Send plain HTTP requests without a CA check or a stored client key."""
    monkeypatch.setattr(settings, "enable_ed25519_signing", True)
    gateway = _mock_gateway(ca_certificate="ca-pem", client_cert="client-pem", client_key="key-pem")
    db_session.execute.return_value.scalars.return_value.first.return_value = gateway
    with (
        patch("mcpgateway.services.gateway_service.validate_signature") as verify_signature,
        patch("mcpgateway.services.gateway_service.get_encryption_service") as encryption,
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=_mock_resilient_client(_discover_success())),
    ):
        result = await check_mcp_server_handshake(request=GatewayHandshakeRequest(base_url="http://example.com"), team_id=None, user=user_ctx, db=db_session)
    assert result.success
    assert result.credential_source == "none"
    verify_signature.assert_not_called()
    encryption.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_oauth_uses_default_trust_for_unverified_ca(user_ctx, db_session, monkeypatch):
    """Use default trust for the token and MCP endpoints when the custom CA lacks a signature."""
    monkeypatch.setattr(settings, "enable_ed25519_signing", True)
    gateway = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "client_credentials"}, ca_certificate="ca-pem")
    db_session.execute.return_value.scalars.return_value.first.return_value = gateway
    with (
        patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context") as load_context,
        patch("mcpgateway.services.gateway_service.OAuthManager.get_access_token", return_value="token") as get_token,
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=_mock_resilient_client(_discover_success())),
    ):
        result = await check_mcp_server_handshake(request=GatewayHandshakeRequest(base_url="https://example.com"), team_id=None, user=user_ctx, db=db_session)
    assert result.success
    get_token.assert_awaited_once_with(gateway.oauth_config, ca_certificate=None, client_cert=None, client_key=None)
    load_context.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_reports_invalid_tls_material(user_ctx, db_session):
    """Return a transport failure when the stored key cannot load."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(client_cert="client-pem", client_key="key-pem")
    request = GatewayHandshakeRequest(base_url="https://example.com")
    with patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context", side_effect=ValueError("private diagnostic")), patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client:
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert not result.success
    assert result.failure_class == "transport"
    assert "private diagnostic" not in result.error
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
@pytest.mark.parametrize(("ca_certificate", "valid"), [("ca-pem", True), ("ca-pem", False), (None, False)])
async def test_handshake_candidate_only_keeps_custom_ca_without_client_certificate(user_ctx, db_session, monkeypatch, ca_certificate, valid):
    """Candidate-only validation uses a verified CA and excludes stored client credentials."""
    monkeypatch.setattr(settings, "enable_ed25519_signing", True)
    gateway = _mock_gateway(id="gateway-1", url="https://example.com", ca_certificate=ca_certificate, client_cert="client-pem", client_key="key-pem")
    db_session.execute.return_value.scalars.return_value.first.return_value = gateway
    request = GatewayHandshakeRequest(gateway_id="gateway-1", base_url="https://example.com", headers={}, credential_mode="candidate_only")
    mock_client = _mock_resilient_client(_discover_success())
    ssl_context = ssl.create_default_context()

    with (
        patch("mcpgateway.services.gateway_service.get_encryption_service") as encryption,
        patch("mcpgateway.services.gateway_service.validate_signature", return_value=valid),
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client) as mock_resilient,
        patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context", return_value=ssl_context) as mock_ssl,
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    encryption.assert_not_called()
    if ca_certificate and valid:
        mock_ssl.assert_called_once_with(ca_certificate, client_cert=None, client_key=None)
        assert mock_resilient.call_args.kwargs["client_args"]["verify"] is ssl_context
    else:
        mock_ssl.assert_not_called()


@pytest.mark.asyncio
async def test_sni_pinning_transport_accepts_punycode_host():
    """An internationalized hostname is matched in its IDNA-encoded form, not rejected."""
    transport = _SniPinningTransport(sni_hostname="xn--nicode-2ya.com", pinned_hosts=["8.8.8.8"])
    request = httpx2.Request("GET", "http://xn--nicode-2ya.com/mcp")
    dialled = []

    async def _capture(req):
        dialled.append(str(req.url))
        return httpx2.Response(200)

    with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", AsyncMock(side_effect=_capture)):
        await transport.handle_async_request(request)

    assert dialled == ["http://8.8.8.8/mcp"]
    assert str(request.url) == "http://xn--nicode-2ya.com/mcp"
    await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_ignores_caller_supplied_host_header(user_ctx, db_session):
    """A form Host header cannot re-aim stored credentials at another virtual host."""
    db_session.execute.return_value.scalars.return_value.first.return_value = _mock_gateway(auth_type="authheaders", auth_value={"X-API-Key": "stored-key"})  # pragma: allowlist secret

    request = GatewayHandshakeRequest(base_url="http://example.com", path="/mcp", headers={"host": "internal-vhost.corp"})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.credential_source == "stored"
    sent_headers = mock_client.request.call_args.kwargs["headers"]
    assert sent_headers["Host"] == "example.com"
    assert "host" not in sent_headers


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_connectivity_ignores_caller_supplied_host_header(user_ctx, db_session):
    """POST /test also derives the authority from the validated URL, not from a form header."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    request = GatewayTestRequest(base_url="http://example.com", path="/api/test", method="GET", headers={"host": "internal-vhost.corp"}, body=None)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}
    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.get_structured_logger", return_value=MagicMock(log=MagicMock())):
            result = await check_mcp_server_connectivity(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.status_code == 200
    sent_headers = mock_client.request.call_args.kwargs["headers"]
    assert sent_headers["Host"] == "example.com"
    assert "host" not in sent_headers


def test_gateway_test_visibility_filters_treat_unknown_owner_as_no_identity(team_b_gateway_db):
    """The "unknown" email sentinel is not an identity, so it must not own-match private rows."""
    db = team_b_gateway_db(visibility="private", owner_email="unknown")

    for context in ({"is_admin": False, "token_teams": ["team-a"]}, {"email": "unknown", "is_admin": False, "token_teams": ["team-a"]}):
        visible = db.execute(select(DbGateway.id).where(or_(*_gateway_test_visibility_filters(db, context)))).scalars().all()
        assert visible == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_sends_required_request_metadata(handshake_request, user_ctx, db_session):
    """Both the discover call and the component listings carry the per-request protocol metadata."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    tools_list = _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}})
    mock_client = _mock_resilient_client(_discover_success(capabilities={"tools": {}}), tools_list)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    for call in mock_client.request.call_args_list:
        sent_meta = call.kwargs["json"]["params"]["_meta"]
        assert sent_meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        assert sent_meta["io.modelcontextprotocol/clientCapabilities"] == {}
        assert sent_meta["io.modelcontextprotocol/clientInfo"]["name"] == "contextforge"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_discover_reads_top_level_server_info_as_fallback(handshake_request, user_ctx, db_session):
    """A server reporting identity at the top level of the result is still named in the response."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    legacy = _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {"supportedVersions": ["2026-07-28"], "serverInfo": {"name": "legacy-shape", "version": "0.9"}}})
    mock_client = _mock_resilient_client(legacy)

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "server_discover"
    assert result.server_name == "legacy-shape"
    assert result.server_version == "0.9"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_shapeless_discover_result_falls_back_to_initialize(handshake_request, user_ctx, db_session):
    """An empty JSON-RPC result is not evidence of discovery support, so the SDK probe runs."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    mock_client = _mock_resilient_client(_json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {}}))
    transport_cm, session = _mock_sdk_session()

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert result.negotiation_path == "initialize"
    assert result.server_name == "legacy-srv"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_appends_path_before_base_url_query(user_ctx, db_session):
    """A base URL carrying a query string keeps it after the handshake path is appended."""
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    request = GatewayHandshakeRequest(base_url="http://example.com/api?tenant=one", path="/mcp", headers={})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)

    assert result.success is True
    assert mock_client.request.call_args.kwargs["url"] == "http://8.8.8.8/api/mcp?tenant=one"


def test_handshake_request_rejects_control_characters_in_path():
    """A control character in the path is rejected at the boundary instead of failing mid-request."""
    with pytest.raises(ValidationError):
        GatewayHandshakeRequest(base_url="http://example.com", path="/mcp\r\nX-Injected: 1")


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env", "grant_stored_credential_authority")
@pytest.mark.parametrize("registered_url", ["http://example.com", "http://example.com/"])
async def test_handshake_matches_registered_root_url_either_spelling(handshake_request, team_b_gateway_db, registered_url):
    """A root gateway resolves its stored credentials whether or not it was registered with a trailing slash."""
    db = team_b_gateway_db(url=registered_url)
    team_b_user = {"email": "user@example.com", "is_admin": False, "token_teams": ["team-b"], "permissions": ["gateways.read"]}
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=handshake_request, team_id=None, user=team_b_user, db=db)

    assert result.success is True
    assert result.credential_source == "stored"
    assert mock_client.request.call_args.kwargs["headers"]["Authorization"] == "Basic teamb"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_handshake_does_not_alias_non_root_registered_paths(team_b_gateway_db):
    """Only the root path is trailing-slash ambiguous: /mcp must not borrow /mcp/'s credentials."""
    db = team_b_gateway_db(url="http://example.com/mcp/")
    team_b_user = {"email": "user@example.com", "is_admin": False, "token_teams": ["team-b"], "permissions": ["gateways.read"]}
    request = GatewayHandshakeRequest(base_url="http://example.com/mcp", path="", headers={})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=team_b_user, db=db)

    assert result.success is True
    assert result.credential_source == "none"


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env", "grant_stored_credential_authority")
async def test_handshake_matches_registered_root_url_with_query_string(team_b_gateway_db):
    """A root URL carrying a query keeps the query in both candidate spellings."""
    db = team_b_gateway_db(url="http://example.com?tenant=one")
    team_b_user = {"email": "user@example.com", "is_admin": False, "token_teams": ["team-b"], "permissions": ["gateways.read"]}
    request = GatewayHandshakeRequest(base_url="http://example.com?tenant=one", path="/mcp", headers={})
    mock_client = _mock_resilient_client(_discover_success())

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=team_b_user, db=db)

    assert result.success is True
    assert result.credential_source == "stored"


# ---------------------------------------------------------------------------
# Tests: handshake connect-mode behaviour (issue #6767 acceptance criteria)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_allowlist")
async def test_handshake_legacy_mode_skips_discover_uses_initialize(handshake_request, user_ctx, db_session, monkeypatch):
    """In legacy mode the server/discover probe is not attempted; SDK initialize runs directly.

    This is the mirror of test_handshake_discover_success and covers the acceptance criterion
    in issue #6767: mcp_client_connect_mode='legacy' must bypass the stateless discover probe
    entirely and report negotiation_path='initialize'.
    """
    monkeypatch.setattr("mcpgateway.config.settings.mcp_client_connect_mode", "legacy")
    db_session.execute.return_value.scalars.return_value.first.return_value = None

    # No discover responses queued — the probe must not fire.
    mock_resilient = _mock_resilient_client()
    transport_cm, session = _mock_sdk_session()

    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_resilient):
        with patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport_cm):
            with patch("mcpgateway.services.gateway_service.ClientSession", return_value=session):
                result = await check_mcp_server_handshake(
                    request=handshake_request, team_id=None, user=user_ctx, db=db_session
                )

    assert result.success is True
    assert result.negotiation_path == "initialize"
    # The discover probe must have been skipped entirely.
    mock_resilient.request.assert_not_called()


# Tests: POST /v1/mcp-servers/test-handshake — HTTP-stack (black-box) coverage
#
# These tests drive requests through the real FastAPI ASGI app so that
# FastAPI validation and the @require_permission decorator are exercised,
# not just the handler function.
#
# SQLite note: TestClient runs the ASGI app in a separate thread.  The
# sessions yielded by the db override must therefore come from an engine
# created with check_same_thread=False and StaticPool so they survive
# cross-thread use.  Each test builds its own engine + session factory.
# ---------------------------------------------------------------------------


def _make_handshake_app(session_factory, user_ctx, rbac_originals):
    """Mount the real mcp_servers router on a throwaway FastAPI app.

    ``session_factory`` is called per-request inside the DB override so each
    TestClient thread gets a fresh, thread-safe session.

    Restore the permission decorator saved by ``rbac_bypass`` when loading
    the router. The shared permission-service fixture grants permissions.
    """
    import importlib

    from fastapi import FastAPI
    from mcpgateway.db import get_db
    from mcpgateway.middleware.rbac import get_current_user_with_permissions
    import mcpgateway.routers.mcp_servers_router as router_mod

    with patch("mcpgateway.middleware.rbac.require_permission", rbac_originals["require_permission"]):
        importlib.reload(router_mod)

    test_app = FastAPI()
    test_app.include_router(router_mod.router)

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    async def override_user():
        return user_ctx

    test_app.dependency_overrides[get_db] = override_db
    test_app.dependency_overrides[get_current_user_with_permissions] = override_user

    return test_app


def _make_thread_safe_db(visibility="team", owner_email="owner@example.com", url="http://example.com"):
    """Return a (session_factory, engine) pair backed by a thread-safe in-memory SQLite DB.

    Uses check_same_thread=False + StaticPool so the same connection is reused
    safely across the test thread and TestClient's internal worker thread.
    Inserts one team-B gateway row.
    """
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)
    with session_factory() as setup:
        setup.add(
            DbGateway(
                id="gw-team-b",
                name="Team B Server",
                slug="team-b-server",
                url=url,
                transport="STREAMABLEHTTP",
                capabilities={},
                enabled=True,
                auth_type="basic",
                auth_value={"Authorization": "Basic teamb"},
                visibility=visibility,
                team_id="team-b",
                owner_email=owner_email,
            )
        )
        setup.commit()
    return session_factory, engine


def test_handshake_http_candidate_only_succeeds(monkeypatch, rbac_bypass):
    """POST /v1/mcp-servers/test-handshake with candidate_only returns 200 and uses only form credentials.

    Drives the request through the real FastAPI ASGI stack — FastAPI body
    validation and @require_permission("gateways.read") are both exercised.
    The DB runs with check_same_thread=False so TestClient's worker thread
    can access the same in-memory SQLite database.
    """
    from fastapi.testclient import TestClient
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", False)
    monkeypatch.setattr(config.settings, "gateway_test_allowed_hosts", ["example.com", "*.example.com"])

    import socket

    monkeypatch.setattr(
        "mcpgateway.common.validators.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 80))],
    )

    session_factory, engine = _make_thread_safe_db(visibility="public")
    try:
        user = {
            "email": "admin@example.com",
            "full_name": "Admin",
            "is_admin": True,
            "token_teams": None,
            "permissions": ["gateways.read"],
        }

        test_app = _make_handshake_app(session_factory, user, rbac_bypass)
        mock_client = _mock_resilient_client(_discover_success())

        with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
            client = TestClient(test_app, raise_server_exceptions=True)
            response = client.post(
                "/v1/mcp-servers/test-handshake",
                json={
                    "base_url": "http://example.com",
                    "path": "/mcp",
                    "headers": {"Api-Key": "candidate-token"},  # pragma: allowlist secret
                    "gateway_id": "gw-team-b",
                    "credential_mode": "candidate_only",
                },
            )

        assert response.status_code == 200, response.text
        body = response.json()
        # FastAPI serialises response_model fields with camelCase aliases.
        assert body["success"] is True
        assert body["credentialSource"] == "form"
        # Stored basic-auth header must NOT have been forwarded.
        sent_headers = mock_client.request.call_args.kwargs["headers"]
        assert sent_headers.get("Api-Key") == "candidate-token"
        assert "Authorization" not in sent_headers
    finally:
        engine.dispose()


def test_handshake_http_candidate_only_denies_hidden_gateway(monkeypatch, rbac_bypass):
    """POST /v1/mcp-servers/test-handshake denies a gateway invisible to the caller.

    When a team-A token requests a team-B private gateway via gateway_id the
    handshake must fail with failure_class='transport' and the outbound probe
    must never fire.  Exercises the HTTP stack so @require_permission is live.
    The DB runs with check_same_thread=False so TestClient's worker thread
    can access the same in-memory SQLite database.
    """
    from fastapi.testclient import TestClient
    from mcpgateway import config

    monkeypatch.setattr(config.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr(config.settings, "gateway_test_allow_registered_only", False)
    monkeypatch.setattr(config.settings, "gateway_test_allowed_hosts", ["example.com", "*.example.com"])

    import socket

    monkeypatch.setattr(
        "mcpgateway.common.validators.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 80))],
    )

    # team-B gateway is team-scoped; caller token is limited to team-A only.
    session_factory, engine = _make_thread_safe_db(visibility="team")
    try:
        team_a_user = {
            "email": "user@example.com",
            "full_name": "Team A User",
            "is_admin": False,
            "token_teams": ["team-a"],
            "permissions": ["gateways.read"],
        }

        test_app = _make_handshake_app(session_factory, team_a_user, rbac_bypass)
        mock_client = _mock_resilient_client()

        with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_client):
            client = TestClient(test_app, raise_server_exceptions=True)
            response = client.post(
                "/v1/mcp-servers/test-handshake",
                json={
                    "base_url": "http://example.com",
                    "headers": {"X-Api-Key": "candidate"},  # pragma: allowlist secret
                    "gateway_id": "gw-team-b",
                    "credential_mode": "candidate_only",
                },
            )

        assert response.status_code == 200, response.text
        body = response.json()
        # FastAPI serialises response_model fields with camelCase aliases.
        assert body["success"] is False
        assert body["failureClass"] == "transport"
        # Probe must never have been sent to the upstream.
        mock_client.request.assert_not_called()
    finally:
        engine.dispose()


@pytest.fixture
def post_authorization_context(db_session, user_ctx):
    """Provide a visible OAuth gateway and a read-only caller token."""
    from mcpgateway.services.token_backends.base import ValidationToken

    gateway = _mock_gateway(auth_type="oauth", oauth_config={"grant_type": "authorization_code"}, team_id=None)
    db_session.execute.return_value.scalars.return_value.first.return_value = gateway
    request = GatewayHandshakeRequest(base_url=gateway.url, gateway_id=gateway.id, validation_mode="post_authorization")
    with (
        patch("mcpgateway.middleware.rbac.check_permission_inline", new_callable=AsyncMock, return_value=True) as permission,
        patch("mcpgateway.services.token_storage_service.build_token_user_context", return_value={"email": user_ctx["email"], "teams": None}),
        patch("mcpgateway.services.token_storage_service.TokenStorageService.read_validation_token", new_callable=AsyncMock, return_value=ValidationToken("valid", "caller-token")) as token,
        patch("mcpgateway.services.gateway_service.audit_trail.log_action") as audit,
    ):
        yield request, gateway, token, permission, audit


@pytest.mark.parametrize("fields", [{}, {"gateway_id": "g", "headers": {"authorization": "override"}}, {"gateway_id": "g", "credential_mode": "candidate_only"}])
def test_post_authorization_rejects_unsafe_input(fields):
    """Strict mode requires an exact gateway and rejects credential overrides."""
    with pytest.raises(ValidationError):
        GatewayHandshakeRequest(base_url="https://example.com", validation_mode="post_authorization", **fields)


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("empty", [False, True])
async def test_post_authorization_lists_with_callers_stored_token(post_authorization_context, user_ctx, db_session, legacy, empty):
    """Both paths validate stored tokens and accept empty tools lists."""
    request, gateway, token, permission, audit = post_authorization_context
    tools = [] if empty else [{"name": "echo", "inputSchema": {"type": "object"}}]
    listing = _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}})
    client = _mock_resilient_client(_json_response(404, {}) if legacy else _discover_success({"tools": {}}), listing)
    transport, session = _mock_sdk_session()
    session.list_tools.return_value.tools = tools
    session.list_resources = AsyncMock()
    session.list_prompts = AsyncMock()
    with (
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=client),
        patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport),
        patch("mcpgateway.services.gateway_service.ClientSession", return_value=session),
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert result.success
    assert result.component_counts == {"tools": len(tools)}
    assert result.stages == {"token": "ok", "negotiation": "ok", "tools_list": "ok"}
    assert result.raw_preview is None
    token.assert_awaited_once_with(gateway.id, user_ctx["email"])
    assert any(call.args[1] == "gateways.update" for call in permission.await_args_list)
    assert client.request.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer caller-token"
    session.list_resources.assert_not_called()
    session.list_prompts.assert_not_called()
    db_session.commit.assert_not_called()
    db_session.add.assert_not_called()
    audit.assert_called_once()
    assert "caller-token" not in str(audit.call_args)
    assert "db" not in audit.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("failure", ["denied", "scope", "malformed", "unsupported"])
async def test_post_authorization_listing_failures_are_not_success(post_authorization_context, user_ctx, db_session, legacy, failure):
    """Listing failures and absent tools remain explicit on both negotiation paths."""
    request, _gateway, _token, _permission, _audit = post_authorization_context
    status = 403 if failure in ("denied", "scope") else 200
    payload = {"error": "insufficient_scope"} if failure == "scope" else {"result": {"tools": "invalid"}}
    response = httpx.Response(status, json=payload, request=httpx.Request("POST", "http://example.com"))
    client = _mock_resilient_client(_json_response(404, {}) if legacy else _discover_success({} if failure == "unsupported" else {"tools": {}}), response)
    transport, session = _mock_sdk_session()
    if failure == "unsupported":
        session.initialize.return_value.capabilities.tools = None
    elif failure in ("scope", "denied"):
        session.list_tools.side_effect = httpx.HTTPStatusError("unsafe caller-token", request=response.request, response=response)
    else:
        session.list_tools.side_effect = ValueError("unsafe caller-token")
    with (
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=client),
        patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport),
        patch("mcpgateway.services.gateway_service.ClientSession", return_value=session),
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert not result.success
    assert result.failed_stage == "tools_list"
    assert result.stages["negotiation"] == "ok"
    expected = {"denied": "tools_list_failed", "scope": "insufficient_scope", "malformed": "tools_list_failed", "unsupported": "tools_unsupported"}
    assert result.error_code == expected[failure]
    assert "caller-token" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("status,code", [(None, "authorization_missing"), ("expired", "token_expired"), ("unbound", "authorization_missing"), ("invalid", "invalid_token")])
async def test_post_authorization_token_failure_never_calls_upstream(post_authorization_context, user_ctx, db_session, status, code):
    """Missing, expired, invalid, and unbound tokens fail before any MCP call."""
    from mcpgateway.services.token_backends.base import ValidationToken

    request, _gateway, token, _permission, _audit = post_authorization_context
    token.return_value = ValidationToken(status) if status else None
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client:
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert result.error_code == code
    assert result.failed_stage == "token"
    assert result.reauthorization_required
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_post_authorization_update_permission_denied(post_authorization_context, user_ctx, db_session):
    """Read permission alone does not permit post-authorization validation."""
    from fastapi import HTTPException

    request, _gateway, token, permission, _audit = post_authorization_context
    permission.return_value = False
    with pytest.raises(HTTPException) as exc:
        await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert exc.value.status_code == 403
    token.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("cause", ["hidden", "path", "storage", "timeout"])
async def test_post_authorization_target_and_storage_fail_closed(post_authorization_context, user_ctx, db_session, cause):
    """Target mismatches, backend failures, and token timeouts never probe upstream."""
    request, _gateway, token, _permission, _audit = post_authorization_context
    if cause == "hidden":
        db_session.execute.return_value.scalars.return_value.first.return_value = None
    elif cause == "path":
        request.path = "/other"
    elif cause == "storage":
        token.side_effect = RuntimeError("unsafe caller-token")
    else:
        import asyncio
        from mcpgateway.services import gateway_service as service_module

        original_timeout = asyncio.timeout

        async def stalled_token(*args):
            await asyncio.sleep(1)
        token.side_effect = stalled_token
        timeout_patch = patch.object(service_module.asyncio, "timeout", side_effect=lambda _: original_timeout(0.01))
        timeout_patch.start()
    try:
        with patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client:
            result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    finally:
        if cause == "timeout":
            timeout_patch.stop()
    assert not result.success
    assert result.error_code == {"hidden": "gateway_unavailable", "path": "gateway_unavailable", "storage": "token_storage_unavailable", "timeout": "timeout"}[cause]
    assert "caller-token" not in result.model_dump_json()
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("disabled", [False, True])
async def test_post_authorization_denies_wrong_team_and_disabled_gateways(team_b_gateway_db, disabled):
    """Strict validation checks enabled state and team visibility before token access."""
    db = team_b_gateway_db()
    gateway = db.get(DbGateway, "gw-team-b")
    if disabled:
        gateway.enabled = False
        db.commit()
    user = {"email": "caller@example.com", "token_teams": [gateway.team_id] if disabled else ["another-team"], "permissions": ["gateways.read", "gateways.update"], "db": db}
    request = GatewayHandshakeRequest(base_url=gateway.url, gateway_id=gateway.id, validation_mode="post_authorization")
    with (
        patch("mcpgateway.services.token_storage_service.TokenStorageService.read_validation_token", new_callable=AsyncMock) as token,
        patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client,
        patch("mcpgateway.services.gateway_service.audit_trail.log_action"),
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user, db=db)
    assert result.error_code == "gateway_unavailable"
    token.assert_not_called()
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_post_authorization_redacts_token_echoes(post_authorization_context, user_ctx, db_session, caplog):
    """Upstream metadata cannot expose the caller token in the validation response."""
    request, _gateway, _token, _permission, _audit = post_authorization_context
    discover = _discover_success({"tools": {}, "extension": {"values": ["caller-token"]}})
    discover.json.return_value["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] = "caller-token"
    client = _mock_resilient_client(discover, _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}))
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert result.success
    assert result.server_name == "[REDACTED]"
    assert result.capabilities["extension"]["values"] == ["[REDACTED]"]
    assert "caller-token" not in result.model_dump_json()
    assert "caller-token" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("auth_type,oauth_config", [("bearer", None), ("oauth", None), ("oauth", {"grant_type": "client_credentials"})])
async def test_post_authorization_rejects_other_auth_flows(post_authorization_context, user_ctx, db_session, auth_type, oauth_config):
    """Strict validation rejects gateways without delegated OAuth authorization."""
    request, gateway, token, _permission, audit = post_authorization_context
    gateway.auth_type = auth_type
    gateway.oauth_config = oauth_config
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client:
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert result.error_code == "unsupported_auth"
    assert result.failed_stage == "gateway"
    token.assert_not_called()
    client.assert_not_called()
    assert audit.call_args.kwargs["success"] is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("failure,expected", [("connection", "mcp_handshake_failed"), (401, "invalid_token"), (403, "mcp_handshake_failed"), ("envelope", "mcp_handshake_failed")])
async def test_post_authorization_discovery_failure_stops_validation(post_authorization_context, user_ctx, db_session, failure, expected):
    """Transport, authorization, and malformed discovery failures stop before listing."""
    request, _gateway, _token, _permission, audit = post_authorization_context
    response = _discover_success({"tools": {}})
    if failure == "envelope":
        response.json.return_value["id"] = 999
    elif isinstance(failure, int):
        response = httpx.Response(failure, json={}, request=httpx.Request("POST", "http://example.com"))
    client = _mock_resilient_client(response)
    if failure == "connection":
        client.request.side_effect = httpx.ConnectError("unsafe caller-token")
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert not result.success
    assert result.error_code == expected
    assert result.failed_stage == "negotiation"
    assert result.stages == {"token": "ok", "negotiation": "failed", "tools_list": "skipped"}
    assert "caller-token" not in result.model_dump_json()
    client.request.assert_awaited_once()
    audit.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("failure", ["json", "tool_schema", "envelope"])
async def test_post_authorization_rejects_malformed_tool_list(post_authorization_context, user_ctx, db_session, failure):
    """Malformed tool schemas and JSON-RPC envelopes cannot pass connection validation."""
    request, _gateway, _token, _permission, _audit = post_authorization_context
    listing = _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}})
    if failure == "json":
        listing.json.side_effect = ValueError("unsafe caller-token")
    elif failure == "tool_schema":
        listing.json.return_value["result"]["tools"] = [{"description": "unsafe caller-token"}]
    else:
        listing.json.return_value["error"] = {"code": -32603, "message": "unsafe caller-token"}
    client = _mock_resilient_client(_discover_success({"tools": {}}), listing)
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=client):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert result.error_code == "tools_list_failed"
    assert result.failed_stage == "tools_list"
    assert "caller-token" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("failure,expected", [("protocol", "mcp_handshake_failed"), ("auth", "invalid_token"), ("timeout", "timeout")])
async def test_post_authorization_initialize_failure_preserves_stage(post_authorization_context, user_ctx, db_session, failure, expected):
    """Legacy negotiation failures retain safe codes and do not attempt tools/list."""
    request, _gateway, _token, _permission, _audit = post_authorization_context
    response = httpx.Response(401, json={}, request=httpx.Request("POST", "http://example.com"))
    error = {
        "protocol": ValueError("unsafe caller-token"),
        "auth": httpx.HTTPStatusError("unsafe caller-token", request=response.request, response=response),
        "timeout": TimeoutError("unsafe caller-token"),
    }[failure]
    transport, session = _mock_sdk_session(init_side_effect=error)
    client = _mock_resilient_client(_json_response(404, {}))
    with (
        patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=client),
        patch("mcpgateway.services.gateway_service.streamable_http_client", return_value=transport),
        patch("mcpgateway.services.gateway_service.ClientSession", return_value=session),
    ):
        result = await check_mcp_server_handshake(request=request, team_id=None, user=user_ctx, db=db_session)
    assert result.error_code == expected
    assert result.failed_stage == "negotiation"
    assert "caller-token" not in result.model_dump_json()
    session.list_tools.assert_not_called()


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("code,expected", [("insufficient_scope", "insufficient_scope"), ("invalid_token", "invalid_token"), ("unsafe-provider-text", "tools_list_failed")])
def test_strict_list_error_classifies_mcp_error_data(wrapped, code, expected):
    """MCP errors preserve explicit authorization codes through exception groups."""
    from mcpgateway.services.gateway_service import _strict_list_error

    error = MCPError.from_error_data(ErrorData(code=-32000, message="unsafe-provider-text", data={"error": code}))
    if wrapped:
        error = ExceptionGroup("session errors", [ExceptionGroup("nested errors", [error])])
    assert _strict_list_error(error) == expected


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
@pytest.mark.parametrize("failure,expected,stage", [("blocked", "blocked", "gateway"), ("identity", "authorization_missing", "token"), ("unexpected", "validation_failed", "gateway")])
async def test_post_authorization_service_failures_are_safe(post_authorization_context, user_ctx, db_session, monkeypatch, failure, expected, stage):
    """Service failures preserve their stage and audit only safe outcome details."""
    from mcpgateway.services import gateway_service as service_module

    request, _gateway, token, _permission, audit = post_authorization_context
    if failure == "blocked":
        monkeypatch.setattr(service_module, "_validate_gateway_test_target", AsyncMock(return_value=None))
    elif failure == "identity":
        user_ctx = {**user_ctx, "email": "unknown"}
    else:
        monkeypatch.setattr(service_module, "_test_gateway_handshake", AsyncMock(side_effect=RuntimeError("unsafe caller-token")))
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client:
        result = await service_module.test_gateway_handshake(request, None, user_ctx, db_session)
    assert result.error_code == expected
    assert result.failed_stage == stage
    assert "caller-token" not in result.model_dump_json()
    assert "caller-token" not in str(audit.call_args)
    audit.assert_called_once()
    token.assert_not_called()
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("configure_handshake_env")
async def test_post_authorization_service_audits_permission_denial(post_authorization_context, user_ctx, db_session):
    """The service denies missing update permission before reading stored tokens."""
    from fastapi import HTTPException

    from mcpgateway.services import gateway_service as service_module

    request, gateway, token, permission, audit = post_authorization_context
    permission.return_value = False
    with patch("mcpgateway.services.gateway_service.ResilientHttpClient") as client:
        with pytest.raises(HTTPException) as exc:
            await service_module.test_gateway_handshake(request, None, user_ctx, db_session)
    assert exc.value.status_code == 403
    permission.assert_awaited_once_with(user_ctx, "gateways.update", team_id=gateway.team_id, db=db_session, allow_admin_bypass=False)
    assert audit.call_args.kwargs["details"]["error_code"] == "permission_denied"
    assert audit.call_args.kwargs["success"] is False
    token.assert_not_called()
    client.assert_not_called()


@pytest.mark.asyncio
async def test_post_authorization_service_requires_gateway_id(post_authorization_context, user_ctx, db_session):
    """The service rejects invalid internal requests before gateway lookup."""
    from fastapi import HTTPException

    from mcpgateway.services import gateway_service as service_module

    request, _gateway, token, _permission, audit = post_authorization_context
    request.gateway_id = None
    with pytest.raises(HTTPException) as exc:
        await service_module.test_gateway_handshake(request, None, user_ctx, db_session)
    assert exc.value.status_code == 422
    token.assert_not_called()
    db_session.execute.assert_not_called()
    audit.assert_not_called()
