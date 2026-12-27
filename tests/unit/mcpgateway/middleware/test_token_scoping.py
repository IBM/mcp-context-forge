# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/middleware/test_token_scoping.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for token scoping middleware security fixes.

This module tests the token scoping middleware, particularly the security fixes for:
- Issue 4: Admin endpoint whitelist removal
- Issue 5: Canonical permission mapping alignment
"""

# Standard
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
from fastapi import Request, status
from starlette.responses import Response
import pytest

# First-Party
from mcpgateway.config import settings
from mcpgateway.db import Permissions
from mcpgateway.middleware.token_scoping import ResourceOwnershipResult, _get_llm_permission_patterns, TokenScopingMiddleware
from mcpgateway.utils.paths import replace_api_path_alias


def _trusted_internal_runtime_headers() -> dict[str, str]:
    secret = settings.auth_encryption_secret.get_secret_value()
    expected = hashlib.sha256(f"{secret}:contextforge-internal-mcp-runtime-v1".encode("utf-8")).hexdigest()
    return {
        "x-contextforge-mcp-runtime": "affinity",
        "x-contextforge-mcp-runtime-auth": expected,
        "x-contextforge-auth-context": "trusted-payload",
    }


@pytest.fixture(autouse=True)
def clear_llm_permission_pattern_cache():
    """Clear cached LLM permission regex patterns between tests."""
    _get_llm_permission_patterns.cache_clear()
    yield
    _get_llm_permission_patterns.cache_clear()


class TestTokenScopingMiddleware:
    """Test token scoping middleware functionality."""

    @pytest.fixture
    def middleware(self):
        """Create middleware instance."""
        return TokenScopingMiddleware()

    @pytest.fixture
    def mock_request(self):
        """Create mock request object."""
        request = MagicMock(spec=Request)
        request.url.path = "/test"
        request.method = "GET"
        request.headers = {}
        request.cookies = {}
        request.scope = {"path": "/test", "root_path": ""}
        request.client = MagicMock()
        request.client.host = "127.0.0.1"
        # Set up state as a simple object that can hold attributes
        # This is needed for the idempotency guard in __call__
        request.state = MagicMock()
        request.state._token_scoping_done = False
        return request

    @pytest.mark.asyncio
    async def test_extract_token_scopes_returns_payload(self, middleware):
        """_extract_token_scopes should return decoded payload on success."""
        request = MagicMock(spec=Request)
        request.headers = {"Authorization": "Bearer test-token"}
        request.cookies = {}

        payload = {"sub": "user@example.com", "scopes": {"permissions": ["*"]}}
        with patch("mcpgateway.middleware.token_scoping.verify_jwt_token_cached", new=AsyncMock(return_value=payload)):
            assert await middleware._extract_token_scopes(request) == payload

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scheme", ["bearer", "BEARER", "BeArEr"])
    async def test_extract_token_scopes_accepts_case_insensitive_bearer(self, middleware, scheme):
        """Bearer scheme should be parsed case-insensitively."""
        request = MagicMock(spec=Request)
        request.headers = {"Authorization": f"{scheme} test-token"}
        request.cookies = {}

        payload = {"sub": "user@example.com", "scopes": {"permissions": ["*"]}}
        with patch("mcpgateway.middleware.token_scoping.verify_jwt_token_cached", new=AsyncMock(return_value=payload)):
            assert await middleware._extract_token_scopes(request) == payload

    @pytest.mark.asyncio
    async def test_extract_token_scopes_rejects_empty_bearer_token(self, middleware):
        """Bearer authorization with an empty token should be rejected."""
        request = MagicMock(spec=Request)
        request.headers = {"Authorization": "Bearer "}
        request.cookies = {}

        assert await middleware._extract_token_scopes(request) is None

    @pytest.mark.asyncio
    async def test_extract_token_scopes_rejects_non_bearer_scheme(self, middleware):
        """Non-bearer auth schemes must not be treated as JWT bearer tokens."""
        request = MagicMock(spec=Request)
        request.headers = {"Authorization": "Basic abc123"}
        request.cookies = {}

        assert await middleware._extract_token_scopes(request) is None

    @pytest.mark.asyncio
    async def test_extract_token_scopes_reads_supported_cookie_tokens(self, middleware):
        """Cookie-authenticated requests should be scoped the same as bearer headers."""
        request = MagicMock(spec=Request)
        request.headers = {}
        request.cookies = {"jwt_token": "cookie-token"}

        payload = {"sub": "user@example.com", "scopes": {"permissions": ["*"]}}
        with patch("mcpgateway.middleware.token_scoping.verify_jwt_token_cached", new=AsyncMock(return_value=payload)):
            assert await middleware._extract_token_scopes(request) == payload

        request.cookies = {"access_token": "access-cookie-token"}
        with patch("mcpgateway.middleware.token_scoping.verify_jwt_token_cached", new=AsyncMock(return_value=payload)):
            assert await middleware._extract_token_scopes(request) == payload

    @pytest.mark.asyncio
    async def test_admin_endpoint_not_in_general_whitelist(self, middleware, mock_request):
        """Test that /admin is no longer whitelisted for server-scoped tokens (Issue 4 fix)."""
        mock_request.url.path = "/admin/users"

        # Test server restriction check - /admin should NOT be in general endpoints
        result = middleware._check_server_restriction("/admin/users", "server-123")
        assert result == False, "Admin endpoints should not bypass server scoping restrictions"

    @pytest.mark.asyncio
    async def test_health_endpoints_still_whitelisted(self, middleware, mock_request):
        """Test that health/metrics endpoints remain whitelisted."""
        whitelist_paths = ["/health", "/metrics", "/openapi.json", "/docs", "/redoc", "/"]

        for path in whitelist_paths:
            result = middleware._check_server_restriction(path, "server-123")
            assert result == True, f"Path {path} should remain whitelisted"

    def test_transport_endpoints_whitelisted_for_server_scoped_tokens(self, middleware):
        """Transport endpoints (/rpc, /mcp, /sse) must be whitelisted for server-scoped tokens.

        These endpoints don't contain a server ID in the URL path, so they must
        appear in general_endpoints to avoid being denied by _check_server_restriction.
        """
        for path in ["/rpc", "/mcp", "/sse"]:
            result = middleware._check_server_restriction(path, "server-123")
            assert result is True, f"{path} should be whitelisted for server-scoped tokens"

    @pytest.mark.asyncio
    async def test_trusted_internal_mcp_runtime_request_bypasses_token_scoping(self, middleware, mock_request):
        """Trusted loopback Python affinity hops should bypass token-scoping path checks."""
        mock_request.url.path = "/_internal/mcp/rpc"
        mock_request.scope["path"] = "/_internal/mcp/rpc"
        mock_request.method = "POST"
        mock_request.headers = {"Authorization": "Bearer scoped-token", **_trusted_internal_runtime_headers()}

        call_next = AsyncMock(return_value="ok")
        with patch.object(middleware, "_extract_token_scopes", new=AsyncMock(side_effect=AssertionError("token scoping should be bypassed"))):
            result = await middleware(mock_request, call_next)

        assert result == "ok"
        call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_untrusted_internal_mcp_runtime_request_still_enforces_token_scoping(self, middleware, mock_request):
        """Only loopback Rust sidecar hops should bypass token scoping."""
        mock_request.url.path = "/_internal/mcp/rpc"
        mock_request.scope["path"] = "/_internal/mcp/rpc"
        mock_request.method = "POST"
        mock_request.client.host = "10.0.0.8"
        mock_request.headers = {"Authorization": "Bearer scoped-token", **_trusted_internal_runtime_headers()}

        payload = {"sub": "user@example.com", "scopes": {"permissions": ["tools.read"]}}
        with (
            patch.object(middleware, "_extract_token_scopes", new=AsyncMock(return_value=payload)),
            patch.object(middleware, "_check_team_membership", return_value=True),
            patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED),
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=False),
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_internal_mcp_request_without_runtime_header_does_not_bypass(self, middleware, mock_request):
        """Missing the Rust runtime marker must not bypass token scoping."""
        mock_request.url.path = "/_internal/mcp/rpc"
        mock_request.scope["path"] = "/_internal/mcp/rpc"
        mock_request.method = "POST"
        mock_request.headers = {
            "Authorization": "Bearer scoped-token",
            "x-contextforge-auth-context": "trusted-payload",
        }

        with (
            patch.object(middleware, "_extract_token_scopes", new=AsyncMock(return_value={"sub": "user@example.com", "scopes": {"permissions": ["tools.read"]}})),
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=False),
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_internal_mcp_request_without_auth_context_does_not_bypass(self, middleware, mock_request):
        """Missing the trusted auth-context header must not bypass token scoping."""
        mock_request.url.path = "/_internal/mcp/rpc"
        mock_request.scope["path"] = "/_internal/mcp/rpc"
        mock_request.method = "POST"
        mock_request.headers = {
            "Authorization": "Bearer scoped-token",
            "x-contextforge-mcp-runtime": "affinity",
            "x-contextforge-mcp-runtime-auth": _trusted_internal_runtime_headers()["x-contextforge-mcp-runtime-auth"],
        }

        with (
            patch.object(middleware, "_extract_token_scopes", new=AsyncMock(return_value={"sub": "user@example.com", "scopes": {"permissions": ["tools.read"]}})),
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=False),
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_canonical_permissions_used_in_map(self, middleware):
        """Test that permission map uses canonical Permissions constants (Issue 5 fix)."""
        # Test tools permissions use canonical constants
        result = middleware._check_permission_restrictions("/tools", "GET", [Permissions.TOOLS_READ])
        assert result == True, "Should accept canonical TOOLS_READ permission"

        result = middleware._check_permission_restrictions("/tools", "POST", [Permissions.TOOLS_CREATE])
        assert result == True, "Should accept canonical TOOLS_CREATE permission"

        # Test that old non-canonical permissions would not work
        result = middleware._check_permission_restrictions("/tools", "POST", ["tools.write"])
        assert result == False, "Should reject non-canonical 'tools.write' permission"

    @pytest.mark.parametrize(
        ("method", "path", "allowed"),
        [
            ("GET", "/export", Permissions.ADMIN_EXPORT),
            ("POST", "/export/selective", Permissions.ADMIN_EXPORT),
            ("POST", "/import", Permissions.ADMIN_IMPORT),
            ("GET", "/import/status", Permissions.ADMIN_IMPORT),
            ("GET", "/import/status/abc", Permissions.ADMIN_IMPORT),
            ("POST", "/import/cleanup", Permissions.ADMIN_IMPORT),
        ],
    )
    def test_export_import_routes_map_to_handler_permissions(self, middleware, method, path, allowed):
        """Scoped tokens must reach the export/import routes their handlers allow (#7436)."""
        denied = Permissions.ADMIN_IMPORT if allowed == Permissions.ADMIN_EXPORT else Permissions.ADMIN_EXPORT

        assert middleware._check_permission_restrictions(path, method, [allowed]) is True
        assert middleware._check_permission_restrictions(path, method, [denied]) is False

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("DELETE", "/export"),
            ("PUT", "/import"),
            ("GET", "/import/cleanup"),
        ],
    )
    def test_export_import_routes_stay_default_deny_without_a_mapping(self, middleware, method, path):
        assert middleware._check_permission_restrictions(path, method, [Permissions.ADMIN_EXPORT, Permissions.ADMIN_IMPORT]) is False

    def test_extended_card_route_denied_for_read_only_token(self, middleware):
        """A token with only a2a.read cannot reach the stored extended card. a2a.update can."""
        path = "/a2a/agent-1/stored-card/extended"
        assert middleware._check_permission_restrictions(path, "GET", [Permissions.A2A_READ]) is False
        assert middleware._check_permission_restrictions(path, "GET", [Permissions.A2A_UPDATE]) is True
        assert middleware._check_permission_restrictions(path + "/", "GET", [Permissions.A2A_UPDATE]) is True

    def test_stored_card_route_still_requires_read(self, middleware):
        """The public stored card keeps the a2a.read mapping."""
        path = "/a2a/agent-1/stored-card"
        assert middleware._check_permission_restrictions(path, "GET", [Permissions.A2A_READ]) is True
        assert middleware._check_permission_restrictions(path, "GET", [Permissions.A2A_UPDATE]) is False

    def test_extended_route_pattern_rejects_a_suffix(self, middleware):
        """A path that only starts like the extended route needs no a2a.update, so it is not the extended mapping."""
        assert middleware._check_permission_restrictions("/a2a/agent-1/stored-card/extendedfoo", "GET", [Permissions.A2A_UPDATE]) is False
        assert middleware._check_permission_restrictions("/a2a/agent-1/stored-card/extendedfoo", "GET", [Permissions.A2A_READ]) is True

    def test_tools_preview_precedes_tools_update_catchall(self, middleware):
        """POST /tools/preview/{name} must map to tools.preview, not the /tools/[^/]+/
        catch-all mapped to tools.update -- the preview pattern must be listed first (#5629)."""
        assert middleware._check_permission_restrictions("/tools/preview/foo", "POST", [Permissions.TOOLS_PREVIEW]) is True
        assert middleware._check_permission_restrictions("/tools/preview/foo", "POST", [Permissions.TOOLS_UPDATE]) is False
        # A multi-segment tool name must still match (re.match is a prefix match).
        assert middleware._check_permission_restrictions("/tools/preview/gateway-slug/tool-name", "POST", [Permissions.TOOLS_PREVIEW]) is True

    def test_versioned_virtual_server_restriction_checks_alias_id(self, middleware):
        """Server-scoped tokens must enforce the ID in versioned virtual-server paths."""
        path = "/v1/virtual-servers/server-123/tools"

        assert middleware._check_server_restriction(path, "server-123") is True
        assert middleware._check_server_restriction(path, "server-456") is False

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/virtual-servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            "/v1/mcp-servers/a1b2c3d4-e5f6-0000-1111-222233334444",
        ],
    )
    def test_versioned_server_aliases_enforce_resource_ownership(self, middleware, path):
        """Versioned aliases must resolve to an owned server or gateway resource."""
        db = MagicMock()
        resource = MagicMock()
        resource.visibility = "team"
        resource.team_id = "team-1"
        db.execute.return_value.scalar_one_or_none.return_value = resource

        allowed = middleware._check_resource_team_ownership(path, ["team-1"], db=db, _user_email="user@example.com")
        denied = middleware._check_resource_team_ownership(path, ["team-2"], db=db, _user_email="user@example.com")

        assert allowed is ResourceOwnershipResult.ALLOWED
        assert denied is ResourceOwnershipResult.DENIED
        assert db.execute.call_count == 2

    @pytest.mark.parametrize(
        "method,path,permission",
        [
            ("GET", "/v1/virtual-servers", Permissions.SERVERS_READ),
            ("POST", "/v1/virtual-servers", Permissions.SERVERS_CREATE),
            ("GET", "/v1/virtual-servers/server-1", Permissions.SERVERS_READ),
            ("PUT", "/v1/virtual-servers/server-1", Permissions.SERVERS_UPDATE),
            ("DELETE", "/v1/virtual-servers/server-1", Permissions.SERVERS_DELETE),
            ("GET", "/v1/virtual-servers/server-1/tools", Permissions.TOOLS_READ),
            ("POST", "/v1/virtual-servers/server-1/tools/tool-1/call", Permissions.TOOLS_EXECUTE),
            ("GET", "/v1/virtual-servers/server-1/resources", Permissions.RESOURCES_READ),
            ("GET", "/v1/virtual-servers/server-1/prompts", Permissions.SERVERS_READ),
            ("GET", "/v1/virtual-servers/server-1/sse", Permissions.SERVERS_USE),
            ("POST", "/v1/virtual-servers/server-1/message", Permissions.SERVERS_USE),
            ("POST", "/v1/virtual-servers/server-1/mcp", Permissions.SERVERS_USE),
            ("POST", "/v1/virtual-servers/server-1/state", Permissions.SERVERS_UPDATE),
            ("POST", "/v1/virtual-servers/server-1/toggle", Permissions.SERVERS_UPDATE),
            ("GET", "/v1/mcp-servers", Permissions.GATEWAYS_READ),
            ("POST", "/v1/mcp-servers", Permissions.GATEWAYS_CREATE),
            ("GET", "/v1/mcp-servers/gateway-1", Permissions.GATEWAYS_READ),
            ("PUT", "/v1/mcp-servers/gateway-1", Permissions.GATEWAYS_UPDATE),
            ("DELETE", "/v1/mcp-servers/gateway-1", Permissions.GATEWAYS_DELETE),
            ("POST", "/v1/mcp-servers/gateway-1/state", Permissions.GATEWAYS_UPDATE),
            ("POST", "/v1/mcp-servers/gateway-1/toggle", Permissions.GATEWAYS_UPDATE),
            ("POST", "/v1/mcp-servers/gateway-1/tools/refresh", Permissions.GATEWAYS_UPDATE),
        ],
    )
    def test_versioned_server_aliases_require_matching_permission(self, middleware, method, path, permission):
        """Versioned server aliases must mirror the legacy route permission mapping."""
        assert middleware._check_permission_restrictions(path, method, [permission]) is True
        assert middleware._check_permission_restrictions(path, method, [Permissions.TOKENS_READ]) is False

    @pytest.mark.parametrize("path", ["/v1/mcp-servers/test", "/v1/mcp-servers/test/"])
    def test_versioned_mcp_server_test_route_keeps_read_permission(self, middleware, path):
        """The connectivity test route must not be classified as an update sub-resource."""
        assert middleware._check_permission_restrictions(path, "POST", [Permissions.GATEWAYS_READ]) is True
        assert middleware._check_permission_restrictions(path, "POST", [Permissions.GATEWAYS_UPDATE]) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "/v1/virtual-servers/a1b2c3d4-e5f6-0000-1111-222233334444/mcp",
            "/v1/mcp-servers/a1b2c3d4-e5f6-0000-1111-222233334444",
        ],
    )
    async def test_versioned_server_aliases_deny_wrong_team(self, middleware, mock_request, monkeypatch, path):
        """A team-scoped token must not access either v1 alias for another team."""
        mock_request.url.path = path
        mock_request.scope["path"] = path
        mock_request.method = "POST" if path.endswith("/mcp") else "GET"
        mock_request.headers = {"Authorization": "Bearer token"}
        payload = {"sub": "user@example.com", "teams": ["team-1"], "scopes": {"permissions": ["*"]}}
        db = MagicMock()
        resource = MagicMock(visibility="team", team_id="team-2", owner_email="owner@example.com")
        db.execute.return_value.scalar_one_or_none.return_value = resource
        monkeypatch.setattr("mcpgateway.db.get_db", lambda: iter([db]))

        with (
            patch.object(middleware, "_extract_token_scopes", new=AsyncMock(return_value=payload)),
            patch.object(middleware, "_check_team_membership", return_value=True),
            patch.object(middleware, "_check_resource_team_ownership", wraps=middleware._check_resource_team_ownership) as ownership_check,
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        ownership_check.assert_called_once_with(replace_api_path_alias(path), ["team-1"], db=db, _user_email="user@example.com", method=mock_request.method)
        call_next.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/virtual-servers"),
            ("POST", "/v1/virtual-servers/server-123/mcp"),
            ("POST", "/v1/mcp-servers"),
        ],
    )
    async def test_versioned_server_aliases_deny_insufficient_permissions(self, middleware, mock_request, method, path):
        """An unrelated token permission must not reach a v1 alias handler."""
        mock_request.url.path = path
        mock_request.scope["path"] = path
        mock_request.method = method
        mock_request.headers = {"Authorization": "Bearer token"}
        payload = {
            "sub": "admin@example.com",
            "teams": None,
            "is_admin": True,
            "scopes": {"permissions": [Permissions.TOKENS_READ]},
        }

        with patch.object(middleware, "_extract_token_scopes", new=AsyncMock(return_value=payload)):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()

    def test_plugin_discovery_requires_plugins_read(self, middleware):
        """Versioned plugin discovery uses explicit least-privilege permission."""
        assert middleware._check_permission_restrictions("/v1/plugins", "GET", [Permissions.PLUGINS_READ]) is True
        assert middleware._check_permission_restrictions("/plugins", "GET", [Permissions.PLUGINS_READ]) is True
        assert middleware._check_permission_restrictions("/v1/plugins", "GET", [Permissions.TOOLS_READ]) is False

    @pytest.mark.asyncio
    async def test_registered_client_paths_require_oauth_client_permissions(self, middleware):
        """Layer 1 maps the DCR registered-client routes to admin.oauth_clients permissions."""
        # Read permission covers both GET routes (collection and per-gateway lookup)
        assert middleware._check_permission_restrictions("/oauth/registered-clients", "GET", [Permissions.ADMIN_OAUTH_CLIENTS_READ]) is True
        assert middleware._check_permission_restrictions("/oauth/registered-clients/gw1", "GET", [Permissions.ADMIN_OAUTH_CLIENTS_READ]) is True

        # Delete permission covers the DELETE route
        assert middleware._check_permission_restrictions("/oauth/registered-clients/c1", "DELETE", [Permissions.ADMIN_OAUTH_CLIENTS_DELETE]) is True

        # Read does not grant delete
        assert middleware._check_permission_restrictions("/oauth/registered-clients/c1", "DELETE", [Permissions.ADMIN_OAUTH_CLIENTS_READ]) is False

        # Unrelated permissions do not grant access
        assert middleware._check_permission_restrictions("/oauth/registered-clients", "GET", [Permissions.GATEWAYS_READ]) is False

        # Category wildcard and full wildcard still work
        assert middleware._check_permission_restrictions("/oauth/registered-clients", "GET", ["admin.*"]) is True
        assert middleware._check_permission_restrictions("/oauth/registered-clients/c1", "DELETE", ["*"]) is True

    @pytest.mark.asyncio
    async def test_oauth_status_paths_require_gateways_read(self, middleware):
        """GET /oauth/status/{gateway_id} and the batch GET /oauth/status are mapped to
        gateways.read, matching the /vault/authorize/{id} pattern (#6620 review).

        Without this entry, a scoped API token (as opposed to a session token) would be
        default-denied here before ever reaching _enforce_gateway_access's per-gateway check.
        """
        assert middleware._check_permission_restrictions("/oauth/status/gw1", "GET", [Permissions.GATEWAYS_READ]) is True
        assert middleware._check_permission_restrictions("/oauth/status", "GET", [Permissions.GATEWAYS_READ]) is True

        assert middleware._check_permission_restrictions("/oauth/status/gw1", "GET", ["*"]) is True
        assert middleware._check_permission_restrictions("/oauth/status", "GET", ["*"]) is True

        assert middleware._check_permission_restrictions("/oauth/status/gw1", "GET", [Permissions.TOOLS_READ]) is False
        assert middleware._check_permission_restrictions("/oauth/status", "GET", [Permissions.TOOLS_READ]) is False

    @pytest.mark.asyncio
    async def test_oauth_token_path_requires_gateway_token_read(self, middleware):
        """Scoped API tokens require gateways.token_read to retrieve an OAuth access token."""
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", ["gateways.token_read"]) is True
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", ["*"]) is True
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", ["gateways.*"]) is True
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", [Permissions.TOKENS_CREATE]) is False
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", [Permissions.GATEWAYS_READ]) is False
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", [Permissions.GATEWAYS_UPDATE]) is False
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "GET", [Permissions.TOOLS_READ]) is False
        assert middleware._check_permission_restrictions("/oauth/token/gw1", "POST", [Permissions.TOKENS_CREATE]) is False

    @pytest.mark.asyncio
    async def test_oauth_authorize_path_requires_gateways_read(self, middleware):
        """GET /oauth/authorize/{gateway_id} maps to gateways.read at Layer 1.

        Fine-grained gateway access and (when implicit client registration is needed)
        gateways.update + admin.oauth_clients:create are enforced by the handler.
        """
        assert middleware._check_permission_restrictions("/oauth/authorize/gw1", "GET", [Permissions.GATEWAYS_READ]) is True
        assert middleware._check_permission_restrictions("/oauth/authorize/gw1", "GET", ["*"]) is True
        assert middleware._check_permission_restrictions("/oauth/authorize/gw1", "GET", ["gateways.*"]) is True
        assert middleware._check_permission_restrictions("/oauth/authorize/gw1", "GET", [Permissions.TOOLS_READ]) is False
        assert middleware._check_permission_restrictions("/oauth/authorize/gw1", "GET", [Permissions.ADMIN_OAUTH_CLIENTS_READ]) is False

    @pytest.mark.asyncio
    async def test_other_oauth_paths_still_default_deny(self, middleware):
        """Adding registered-client mappings must not open other /oauth routes to scoped tokens."""
        assert middleware._check_permission_restrictions("/oauth/authorize/gw1", "GET", [Permissions.ADMIN_OAUTH_CLIENTS_READ]) is False
        assert middleware._check_permission_restrictions("/oauth/fetch-tools/gw1", "POST", [Permissions.ADMIN_OAUTH_CLIENTS_READ]) is False

    @pytest.mark.asyncio
    async def test_rpc_endpoint_allowed_with_servers_use_permission(self, middleware):
        """POST /rpc must be reachable for tokens that carry servers.use.

        The /rpc endpoint multiplexes multiple MCP methods (tools/call, resources/list,
        initialize, etc.), each requiring different permissions. The middleware gates
        transport-level access with servers.use; fine-grained per-method RBAC is
        enforced downstream by _ensure_rpc_permission().

        Regression: tokens with explicit scopes.permissions were denied with
        "Insufficient permissions" on POST /rpc because it had no _PERMISSION_PATTERNS entry.
        """
        # Token has servers.use - must be allowed through
        result = middleware._check_permission_restrictions("/rpc", "POST", [Permissions.SERVERS_USE])
        assert result is True, "POST /rpc should be allowed when token has servers.use"

        # Token with MCP method permissions gets implicit transport access (runtime compensation)
        result = middleware._check_permission_restrictions("/rpc", "POST", [Permissions.TOOLS_READ])
        assert result is True, "POST /rpc should be allowed when token has MCP method permissions (tools.read)"

        result = middleware._check_permission_restrictions("/rpc", "POST", ["resources.read"])
        assert result is True, "POST /rpc should be allowed when token has MCP method permissions (resources.read)"

        result = middleware._check_permission_restrictions("/rpc", "POST", ["prompts.read"])
        assert result is True, "POST /rpc should be allowed when token has MCP method permissions (prompts.read)"

        # Token with only non-MCP permissions should still be denied
        result = middleware._check_permission_restrictions("/rpc", "POST", ["gateways.read"])
        assert result is False, "POST /rpc should be denied when token has only non-MCP permissions"

        # Wildcard permission bypasses pattern matching entirely
        result = middleware._check_permission_restrictions("/rpc", "POST", ["*"])
        assert result is True, "POST /rpc should be allowed with wildcard permission"

    @pytest.mark.asyncio
    async def test_mcp_streamable_http_endpoint_allowed_with_servers_use_permission(self, middleware):
        """POST/GET/DELETE /mcp must be reachable for tokens that carry servers.use in their scopes.

        Regression: same root cause as /rpc — /mcp was missing from _PERMISSION_PATTERNS so
        scoped tokens with explicit permissions were denied at the middleware layer before
        reaching the transport's own servers.use RBAC check.
        """
        for method in ("POST", "GET", "DELETE"):
            result = middleware._check_permission_restrictions("/mcp", method, [Permissions.SERVERS_USE])
            assert result is True, f"{method} /mcp should be allowed when token has servers.use"

        # Token with MCP method permissions gets implicit transport access (runtime compensation)
        result = middleware._check_permission_restrictions("/mcp", "POST", [Permissions.TOOLS_READ])
        assert result is True, "POST /mcp should be allowed when token has MCP method permissions"

        # Token with only non-MCP permissions should still be denied
        result = middleware._check_permission_restrictions("/mcp", "POST", ["gateways.read"])
        assert result is False, "POST /mcp should be denied when token has only non-MCP permissions"

    @pytest.mark.asyncio
    async def test_catalog_endpoint_allowed_with_servers_read_permission(self, middleware):
        """GET /catalog must be reachable for tokens that carry servers.read.

        Regression: same root cause as /rpc and /mcp — the endpoint's RBAC is
        servers.read, but without a _PERMISSION_PATTERNS entry scoped tokens were
        default-denied at the middleware layer.
        """
        result = middleware._check_permission_restrictions("/catalog", "GET", [Permissions.SERVERS_READ])
        assert result is True, "GET /catalog should be allowed when token has servers.read"

        result = middleware._check_permission_restrictions("/catalog", "GET", ["*"])
        assert result is True, "GET /catalog should be allowed with wildcard permission"

        result = middleware._check_permission_restrictions("/catalog", "GET", [Permissions.TOOLS_READ])
        assert result is False, "GET /catalog should be denied when token lacks servers.read"

    @pytest.mark.asyncio
    async def test_gateway_impact_preview_requires_gateways_read(self, middleware):
        """Gateway impact preview follows the gateway read scope for both API mounts."""
        for path in ("/gateways/gateway-1/impact-preview", "/v1/gateways/gateway-1/impact-preview"):
            assert middleware._check_permission_restrictions(path, "GET", [Permissions.GATEWAYS_READ]) is True
            assert middleware._check_permission_restrictions(path, "GET", [Permissions.GATEWAYS_UPDATE]) is False

    @pytest.mark.asyncio
    async def test_catalog_register_endpoint_requires_servers_create(self, middleware):
        """POST /catalog/{id}/register is gated on servers.create, with /v1 normalization.

        Layer 1 here gates on servers.create only: the pattern list maps one permission
        per route. The route's stacked decorators additionally enforce gateways.create.
        """
        result = middleware._check_permission_restrictions("/catalog/asana/register", "POST", [Permissions.SERVERS_CREATE])
        assert result is True, "POST /catalog/{id}/register should be allowed when token has servers.create"

        result = middleware._check_permission_restrictions("/catalog/asana/register", "POST", ["*"])
        assert result is True, "POST /catalog/{id}/register should be allowed with wildcard permission"

        result = middleware._check_permission_restrictions("/catalog/asana/register", "POST", [Permissions.SERVERS_READ])
        assert result is False, "POST /catalog/{id}/register should be denied for a read-only scoped token"

        result = middleware._check_permission_restrictions("/v1/catalog/asana/register", "POST", [Permissions.SERVERS_CREATE])
        assert result is True, "Versioned path should normalize to /catalog before pattern matching"

        result = middleware._check_permission_restrictions("/catalog/foo", "POST", [Permissions.SERVERS_CREATE])
        assert result is False, "POST /catalog/{id} without the /register suffix must stay default-denied"

    @pytest.mark.asyncio
    async def test_observability_metrics_endpoints_require_metrics_read(self, middleware):
        """GET /observability/metrics/* is mapped to metrics:read, not default-denied.

        Only the two summary endpoints are mapped; the rest of /observability/*
        stays default-denied for scoped tokens (admin.system_config surface).
        """
        for path in ("/observability/metrics/timeseries", "/observability/metrics/percentiles"):
            result = middleware._check_permission_restrictions(path, "GET", [Permissions.METRICS_READ])
            assert result is True, f"GET {path} should be allowed when token has metrics:read"

            result = middleware._check_permission_restrictions(path, "GET", ["*"])
            assert result is True, f"GET {path} should be allowed with wildcard permission"

            result = middleware._check_permission_restrictions(path, "GET", [Permissions.LOGS_READ])
            assert result is False, f"GET {path} should be denied when token lacks metrics:read"

        result = middleware._check_permission_restrictions("/v1/observability/metrics/timeseries", "GET", [Permissions.METRICS_READ])
        assert result is True, "Versioned path should normalize to /observability before pattern matching"

        result = middleware._check_permission_restrictions("/observability/traces", "GET", [Permissions.METRICS_READ])
        assert result is False, "The rest of /observability/* must stay default-denied for scoped tokens"
    async def test_activity_feed_endpoint_requires_audit_read(self, middleware):
        """GET /api/logs/activity must be mapped to audit:read, not default-denied.

        _check_permission_restrictions default-denies unmapped paths, so a scoped token
        holding audit:read would be rejected before reaching the handler without an
        explicit _PERMISSION_PATTERNS entry. security:read alone must not open the route:
        security events are an additive section of the feed, not its entry gate.
        """
        result = middleware._check_permission_restrictions("/api/logs/activity", "GET", [Permissions.AUDIT_READ])
        assert result is True, "GET /api/logs/activity should be allowed when token has audit:read"

        result = middleware._check_permission_restrictions("/api/logs/activity", "GET", ["*"])
        assert result is True, "GET /api/logs/activity should be allowed with wildcard permission"

        result = middleware._check_permission_restrictions("/api/logs/activity", "GET", [Permissions.SECURITY_READ])
        assert result is False, "GET /api/logs/activity should be denied when token has only security:read"

    @pytest.mark.asyncio
    async def test_sse_endpoint_allowed_with_servers_use_permission(self, middleware):
        """GET /sse must be reachable for tokens that carry servers.use.

        Same pattern as /rpc and /mcp — the middleware gates transport-level access
        with servers.use; the handler's own @require_permission enforces fine-grained RBAC.
        """
        result = middleware._check_permission_restrictions("/sse", "GET", [Permissions.SERVERS_USE])
        assert result is True, "GET /sse should be allowed when token has servers.use"

        # Token with MCP method permissions gets implicit transport access (runtime compensation)
        result = middleware._check_permission_restrictions("/sse", "GET", [Permissions.TOOLS_READ])
        assert result is True, "GET /sse should be allowed when token has MCP method permissions"

        # Token with only non-MCP permissions should still be denied
        result = middleware._check_permission_restrictions("/sse", "GET", ["gateways.read"])
        assert result is False, "GET /sse should be denied when token has only non-MCP permissions"

        result = middleware._check_permission_restrictions("/sse", "GET", ["*"])
        assert result is True, "GET /sse should be allowed with wildcard permission"

    @pytest.mark.parametrize(
        "method,path,permission",
        [
            # Every route registered on a2a_router (main.py) with the permission its
            # @require_permission decorator demands. An unmapped route is default-denied,
            # so a gap here silently 403s validly-scoped tokens.
            ("GET", "/a2a", Permissions.A2A_READ),
            ("GET", "/a2a/", Permissions.A2A_READ),
            ("GET", "/a2a/agent-1", Permissions.A2A_READ),
            ("GET", "/a2a/agent-1/card", Permissions.A2A_READ),
            ("POST", "/a2a/agent-1/card", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/card/", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/card/apply", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/card/reject", Permissions.A2A_UPDATE),
            ("GET", "/a2a/agent-1/stored-card/pending", Permissions.A2A_UPDATE),
            ("GET", "/a2a/agent-1/stored-card/versions", Permissions.A2A_READ),
            ("POST", "/a2a", Permissions.A2A_CREATE),
            ("POST", "/a2a/", Permissions.A2A_CREATE),
            ("POST", "/a2a/fetch-card", Permissions.A2A_CREATE),
            ("POST", "/a2a/fetch-card/", Permissions.A2A_CREATE),
            ("PUT", "/a2a/agent-1", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/state", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/toggle", Permissions.A2A_UPDATE),
            ("DELETE", "/a2a/agent-1", Permissions.A2A_DELETE),
            ("POST", "/a2a/invoke", Permissions.A2A_INVOKE),
            ("POST", "/a2a/my-agent/invoke", Permissions.A2A_INVOKE),
            ("POST", "/a2a/my-agent/jsonrpc", Permissions.A2A_INVOKE),
            ("POST", "/a2a/agent-1/test", Permissions.A2A_INVOKE),
            ("POST", "/v1/a2a/agent-1/test", Permissions.A2A_INVOKE),
            ("POST", "/a2a/agent-1/test/", Permissions.A2A_INVOKE),
            ("GET", "/a2a/metrics", Permissions.A2A_READ),
        ],
    )
    def test_a2a_routes_map_to_declared_permission(self, middleware, method, path, permission):
        """Each A2A route resolves to the permission its endpoint decorator requires."""
        assert middleware._check_permission_restrictions(path, method, [permission]) is True

    @pytest.mark.parametrize(
        "method,path,permission",
        [
            ("GET", "/a2a", Permissions.A2A_CREATE),
            ("GET", "/a2a/agent-1/card", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/card", Permissions.A2A_READ),
            ("POST", "/a2a/agent-1/card", Permissions.A2A_CREATE),
            ("POST", "/a2a/agent-1/card/apply", Permissions.A2A_READ),
            ("POST", "/a2a/agent-1/card/reject", Permissions.A2A_CREATE),
            ("GET", "/a2a/agent-1/stored-card/pending", Permissions.A2A_READ),
            ("POST", "/a2a", Permissions.A2A_READ),
            ("POST", "/a2a/fetch-card", Permissions.A2A_READ),
            ("POST", "/a2a/fetch-card", Permissions.A2A_INVOKE),
            ("DELETE", "/a2a/agent-1", Permissions.A2A_UPDATE),
            ("POST", "/a2a/my-agent/invoke", Permissions.A2A_READ),
            ("POST", "/a2a/my-agent/jsonrpc", Permissions.A2A_UPDATE),
            ("POST", "/a2a/agent-1/test", Permissions.A2A_READ),
            ("POST", "/a2a/agent-1/test", Permissions.A2A_UPDATE),
            ("POST", "/v1/a2a/agent-1/test", Permissions.A2A_READ),
            ("GET", "/a2a/metrics", Permissions.A2A_INVOKE),
        ],
    )
    def test_a2a_routes_reject_wrong_permission(self, middleware, method, path, permission):
        """A token scoped to a different A2A action is denied."""
        assert middleware._check_permission_restrictions(path, method, [permission]) is False

    @pytest.mark.parametrize(
        "method,path,permission",
        [
            ("GET", "/a2a-agents/plugin-bindings", Permissions.TOOLS_READ),
            ("GET", "/a2a-agents/plugin-bindings/", Permissions.TOOLS_READ),
            ("GET", "/a2a-agents/plugin-bindings/team-1", Permissions.TOOLS_READ),
            ("GET", "/v1/a2a-agents/plugin-bindings", Permissions.TOOLS_READ),
            ("POST", "/a2a-agents/plugin-bindings", Permissions.TOOLS_MANAGE_PLUGINS),
            ("POST", "/a2a-agents/plugin-bindings/", Permissions.TOOLS_MANAGE_PLUGINS),
            ("DELETE", "/a2a-agents/plugin-bindings", Permissions.TOOLS_MANAGE_PLUGINS),
            ("DELETE", "/a2a-agents/plugin-bindings/abc", Permissions.TOOLS_MANAGE_PLUGINS),
            ("GET", "/tools/plugin_bindings", Permissions.TOOLS_READ),
            ("GET", "/v1/tools/plugin_bindings/team-1", Permissions.TOOLS_READ),
            ("POST", "/tools/plugin_bindings", Permissions.TOOLS_MANAGE_PLUGINS),
            ("POST", "/tools/plugin_bindings/", Permissions.TOOLS_MANAGE_PLUGINS),
            ("DELETE", "/tools/plugin_bindings", Permissions.TOOLS_MANAGE_PLUGINS),
            ("DELETE", "/tools/plugin_bindings/abc", Permissions.TOOLS_MANAGE_PLUGINS),
        ],
    )
    def test_plugin_binding_routes_map_to_decorator_permissions(self, middleware, method, path, permission):
        """Plugin-binding routers require tools.read / tools.manage_plugins (#6701)."""
        assert middleware._check_permission_restrictions(path, method, [permission]) is True

    @pytest.mark.parametrize(
        "method,path,permission",
        [
            ("GET", "/a2a-agents/plugin-bindings", Permissions.A2A_READ),
            ("POST", "/a2a-agents/plugin-bindings", Permissions.A2A_UPDATE),
            ("DELETE", "/a2a-agents/plugin-bindings", Permissions.TOOLS_UPDATE),
            ("POST", "/tools/plugin_bindings", Permissions.TOOLS_UPDATE),
            ("DELETE", "/tools/plugin_bindings", Permissions.TOOLS_DELETE),
            ("GET", "/a2a-agents/plugin-bindings", Permissions.TOOLS_MANAGE_PLUGINS),
        ],
    )
    def test_plugin_binding_routes_reject_wrong_permission(self, middleware, method, path, permission):
        """Wrong scopes are denied, including a2a.* guesses and tools update/delete catch-alls."""
        assert middleware._check_permission_restrictions(path, method, [permission]) is False

    @pytest.mark.parametrize("path", ["/protocol/completion/complete", "/protocol/completion/complete/", "/v1/protocol/completion/complete"])
    def test_completion_route_allows_tools_read_scope(self, middleware, path):
        """A token scoped to tools.read reaches the completion endpoint (#6760)."""
        assert middleware._check_permission_restrictions(path, "POST", [Permissions.TOOLS_READ]) is True

    @pytest.mark.parametrize("permission", [Permissions.TOOLS_EXECUTE, Permissions.RESOURCES_READ, Permissions.PROMPTS_READ, Permissions.TOOLS_CREATE])
    def test_completion_route_rejects_scope_without_tools_read(self, middleware, permission):
        """A token without tools.read is denied on the completion endpoint (#6760)."""
        assert middleware._check_permission_restrictions("/protocol/completion/complete", "POST", [permission]) is False

    @pytest.mark.parametrize(
        "token_scopes",
        [
            ["tools.execute"],
            ["tools.read"],
            ["resources.read"],
            ["prompts.read"],
            ["tools.read", "resources.read"],
        ],
    )
    @pytest.mark.parametrize("path", ["/sse", "/servers/s1/sse", "/servers/s1/message", "/rpc", "/mcp"])
    def test_mcp_method_tokens_keep_transport_access(self, middleware, token_scopes, path):
        """MCP method permissions imply transport access at this layer.

        These paths map to servers.use. The RBAC decorators guard the same endpoints with
        @require_permission("servers.use"), so both layers must agree — see
        TestTokenScopeGrants in test_rbac.py for the decorator side of this contract.
        """
        method = "GET" if path in ("/sse", "/servers/s1/sse") else "POST"
        assert middleware._check_permission_restrictions(path, method, token_scopes) is True

    @pytest.mark.parametrize("token_scopes", [["a2a.read"], ["admin.user_management"], ["gateways.read"]])
    def test_non_mcp_tokens_denied_transport_access(self, middleware, token_scopes):
        """Tokens without MCP method permissions get no transport compensation."""
        assert middleware._check_permission_restrictions("/sse", "GET", token_scopes) is False

    def test_a2a_category_wildcard_covers_all_a2a_routes(self, middleware):
        """An `a2a.*` scope grants every A2A route but nothing outside the category."""
        assert middleware._check_permission_restrictions("/a2a", "GET", ["a2a.*"]) is True
        assert middleware._check_permission_restrictions("/a2a/my-agent/invoke", "POST", ["a2a.*"]) is True
        assert middleware._check_permission_restrictions("/tools", "GET", ["a2a.*"]) is False

    @pytest.mark.asyncio
    async def test_admin_permissions_use_canonical_constants(self, middleware):
        """Test that admin endpoint groups use canonical granular permissions."""
        result = middleware._check_permission_restrictions("/admin/users", "GET", [Permissions.ADMIN_USER_MANAGEMENT])
        assert result == True, "Should accept canonical ADMIN_USER_MANAGEMENT on /admin/users"

        result = middleware._check_permission_restrictions("/admin/config/settings", "GET", [Permissions.ADMIN_SYSTEM_CONFIG])
        assert result == True, "Should accept canonical ADMIN_SYSTEM_CONFIG on /admin/config/*"

        result = middleware._check_permission_restrictions("/admin/config/settings", "GET", [Permissions.ADMIN_USER_MANAGEMENT])
        assert result == False, "Should reject ADMIN_USER_MANAGEMENT for system-config admin routes"

        # Test that old non-canonical admin permissions would not work
        result = middleware._check_permission_restrictions("/admin/users", "GET", ["admin.read"])
        assert result == False, "Should reject non-canonical 'admin.read' permission"

    @pytest.mark.asyncio
    async def test_server_scoped_token_blocked_from_admin(self, middleware, mock_request):
        """Test that server-scoped tokens are blocked from admin endpoints (security fix)."""
        mock_request.url.path = "/admin/users"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        # Mock token extraction to return server-scoped token
        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"server_id": "specific-server"}}

            # Mock call_next (the next middleware or request handler)
            call_next = AsyncMock()

            # Perform the request, which should return a JSONResponse instead of raising HTTPException
            response = await middleware(mock_request, call_next)

            # Ensure response is a JSONResponse and parse its content
            content = json.loads(response.body)  # Parse response content to dictionary

            # Check that the response is a JSONResponse with status 403 and the correct detail
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in content.get("detail")
            call_next.assert_not_called()  # Ensure the next handler is not called

    @pytest.mark.asyncio
    async def test_permission_restricted_token_blocked_from_admin(self, middleware, mock_request):
        """Test that permission-restricted tokens are blocked from admin endpoints."""
        mock_request.url.path = "/admin/users"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        # Mock token extraction to return permission-scoped token without admin permissions
        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": [Permissions.TOOLS_READ]}}

            # Mock call_next (the next middleware or request handler)
            call_next = AsyncMock()

            # Perform the request, which should return a JSONResponse instead of raising HTTPException
            response = await middleware(mock_request, call_next)

            # Ensure response is a JSONResponse and parse its content
            content = json.loads(response.body)  # Parse response content to dictionary

            # Check that the response is a JSONResponse with status 403 and the correct detail
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in content.get("detail")
            call_next.assert_not_called()  # Ensure the next handler is not called

    @pytest.mark.asyncio
    async def test_admin_token_allowed_to_admin_endpoints(self, middleware, mock_request):
        """Test that tokens with admin permissions can access admin endpoints."""
        mock_request.url.path = "/admin/users"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        # Mock token extraction to return admin-scoped token
        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": [Permissions.ADMIN_USER_MANAGEMENT]}}

            call_next = AsyncMock()
            call_next.return_value = "success"

            # Should allow access
            result = await middleware(mock_request, call_next)
            assert result == "success"
            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_wildcard_permissions_allow_all_access(self, middleware, mock_request):
        """Test that wildcard permissions allow access to any endpoint."""
        mock_request.url.path = "/admin/users"
        mock_request.method = "POST"
        mock_request.headers = {"Authorization": "Bearer token"}

        # Mock token extraction to return wildcard permissions
        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": ["*"]}}

            call_next = AsyncMock()
            call_next.return_value = "success"

            # Should allow access
            result = await middleware(mock_request, call_next)
            assert result == "success"
            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_token_scopes_bypasses_middleware(self, middleware, mock_request):
        """Test that requests without token scopes bypass the middleware."""
        mock_request.url.path = "/admin/users"
        mock_request.headers = {}  # No Authorization header

        call_next = AsyncMock()
        call_next.return_value = "success"

        # Should bypass middleware entirely
        result = await middleware(mock_request, call_next)
        assert result == "success"
        call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_usage_limits_block_request_with_429(self, middleware, mock_request):
        """Requests above configured token usage limits should be denied."""
        mock_request.url.path = "/tools"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        with (
            patch.object(middleware, "_extract_token_scopes") as mock_extract,
            patch.object(middleware, "_check_usage_limits", return_value=(False, "Hourly request limit exceeded")),
        ):
            mock_extract.return_value = {
                "jti": "token-jti-1",
                "scopes": {
                    "permissions": ["*"],
                    "usage_limits": {"requests_per_hour": 1},
                },
            }

            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            content = json.loads(response.body)

            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            assert "Hourly request limit exceeded" in content.get("detail")
            call_next.assert_not_called()

    @pytest.mark.parametrize("permissions", [["tools.read"], ["resources.*"]])
    @pytest.mark.parametrize("path", ["/auth/email/me", "/v1/auth/email/me"])
    def test_me_is_readable_with_any_scoped_permissions(self, middleware, path, permissions):
        """A token scoped to unrelated permissions can still read its own profile and feature flags."""
        assert middleware._check_permission_restrictions(path, "GET", permissions) is True

    @pytest.mark.parametrize(
        "method,path",
        [("POST", "/auth/email/me"), ("PUT", "/auth/email/me"), ("DELETE", "/auth/email/me"), ("GET", "/auth/email/events"), ("GET", "/auth/email/me/extra")],
    )
    def test_me_exemption_does_not_widen_other_auth_paths(self, middleware, method, path):
        """The /me exemption is GET-only and does not cover sibling auth paths."""
        assert middleware._check_permission_restrictions(path, method, ["tools.read"]) is False

    @pytest.mark.asyncio
    async def test_whitelisted_paths_bypass_middleware(self, middleware):
        """Test that whitelisted paths bypass all scoping checks."""
        whitelisted_paths = ["/health", "/metrics", "/docs", "/auth/email/login"]

        for path in whitelisted_paths:
            mock_request = MagicMock(spec=Request)
            mock_request.url.path = path
            mock_request.headers = {}
            mock_request.cookies = {}
            mock_request.scope = {"path": path, "root_path": ""}
            mock_request.state = MagicMock()
            mock_request.state._token_scoping_done = False

            call_next = AsyncMock()
            call_next.return_value = "success"

            result = await middleware(mock_request, call_next)
            assert result == "success", f"Whitelisted path {path} should bypass middleware"
            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_regex_pattern_precision_tools(self, middleware):
        """Test that regex patterns match path segments precisely."""
        # Test exact /tools path matches for GET (should require TOOLS_READ)
        assert middleware._check_permission_restrictions("/tools", "GET", [Permissions.TOOLS_READ]) == True
        assert middleware._check_permission_restrictions("/tools/", "GET", [Permissions.TOOLS_READ]) == True
        assert middleware._check_permission_restrictions("/tools/abc", "GET", [Permissions.TOOLS_READ]) == True

    def test_permission_restrictions_default_deny_for_unmatched_path(self, middleware):
        """Unmatched paths should default-deny when permissions list is non-empty."""
        assert middleware._check_permission_restrictions("/unmatched/path", "GET", [Permissions.TOOLS_READ]) is False

    def test_permission_restrictions_unmatched_path_public_token(self, middleware):
        """Unmatched paths should still allow empty permissions (public token behavior)."""
        assert middleware._check_permission_restrictions("/unmatched/path", "GET", []) is True

    @pytest.mark.asyncio
    async def test_permission_restricted_token_allowed_rpc_with_mcp_permissions(self, middleware, mock_request):
        """Scoped token with MCP method permissions should pass through /rpc middleware.

        Runtime compensation: tokens with tools.*/resources.*/prompts.* permissions
        implicitly get servers.use transport access.
        """
        mock_request.url.path = "/rpc"
        mock_request.method = "POST"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": [Permissions.TOOLS_READ]}}

            expected_response = Response(status_code=200, content="ok")
            call_next = AsyncMock(return_value=expected_response)
            await middleware(mock_request, call_next)

            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_permission_restricted_token_blocked_from_rpc_non_mcp(self, middleware, mock_request):
        """Scoped token with only non-MCP permissions must be denied on POST /rpc with HTTP 403.

        Deny-path regression: tokens without servers.use AND without MCP method permissions
        should still be blocked at the middleware layer.
        """
        mock_request.url.path = "/rpc"
        mock_request.method = "POST"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": ["gateways.read"]}}

            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            content = json.loads(response.body)

            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in content.get("detail")
            call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_permission_restricted_token_allowed_mcp_with_mcp_permissions(self, middleware, mock_request):
        """Scoped token with MCP method permissions should pass through /mcp middleware.

        Runtime compensation: tokens with tools.*/resources.*/prompts.* permissions
        implicitly get servers.use transport access.
        """
        mock_request.url.path = "/mcp"
        mock_request.method = "POST"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": [Permissions.TOOLS_READ]}}

            expected_response = Response(status_code=200, content="ok")
            call_next = AsyncMock(return_value=expected_response)
            await middleware(mock_request, call_next)

            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_permission_restricted_token_blocked_from_mcp_non_mcp(self, middleware, mock_request):
        """Scoped token with only non-MCP permissions must be denied on POST /mcp with HTTP 403.

        Deny-path regression: tokens without servers.use AND without MCP method permissions
        should still be blocked at the middleware layer.
        """
        mock_request.url.path = "/mcp"
        mock_request.method = "POST"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": ["gateways.read"]}}

            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            content = json.loads(response.body)

            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in content.get("detail")
            call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_permission_restricted_token_allowed_sse_with_mcp_permissions(self, middleware, mock_request):
        """Scoped token with MCP method permissions should pass through /sse middleware.

        Runtime compensation: tokens with tools.*/resources.*/prompts.* permissions
        implicitly get servers.use transport access.
        """
        mock_request.url.path = "/sse"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": [Permissions.TOOLS_READ]}}

            expected_response = Response(status_code=200, content="ok")
            call_next = AsyncMock(return_value=expected_response)
            await middleware(mock_request, call_next)

            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_permission_restricted_token_blocked_from_sse_non_mcp(self, middleware, mock_request):
        """Scoped token with only non-MCP permissions must be denied on GET /sse with HTTP 403.

        Deny-path regression: tokens without servers.use AND without MCP method permissions
        should still be blocked at the middleware layer.
        """
        mock_request.url.path = "/sse"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes") as mock_extract:
            mock_extract.return_value = {"scopes": {"permissions": ["gateways.read"]}}

            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            content = json.loads(response.body)

            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in content.get("detail")
            call_next.assert_not_called()

    def test_permission_restrictions_rpc_allowed_with_mcp_permissions(self, middleware):
        """Tokens with MCP method permissions get implicit servers.use transport access on /rpc."""
        assert middleware._check_permission_restrictions("/rpc", "POST", [Permissions.RESOURCES_READ]) is True
        assert middleware._check_permission_restrictions("/rpc", "POST", ["gateways.read"]) is False

    def test_permission_restrictions_server_mcp_requires_servers_use(self, middleware):
        """Server MCP endpoint should require servers.use or MCP method permissions."""
        # MCP method permissions get implicit transport access
        assert middleware._check_permission_restrictions("/servers/server-1/mcp", "POST", [Permissions.RESOURCES_READ]) is True
        assert middleware._check_permission_restrictions("/servers/server-1/mcp", "POST", [Permissions.SERVERS_USE]) is True
        # Non-MCP permissions should still be denied
        assert middleware._check_permission_restrictions("/servers/server-1/mcp", "POST", ["gateways.read"]) is False

    def test_permission_restrictions_llm_proxy_default_prefix(self, middleware):
        """LLM proxy endpoints should enforce llm.read/llm.invoke with default /v1 prefix."""
        assert middleware._check_permission_restrictions("/v1/models", "GET", [Permissions.LLM_READ]) is True
        assert middleware._check_permission_restrictions("/v1/models", "GET", [Permissions.LLM_INVOKE]) is False

        assert middleware._check_permission_restrictions("/v1/chat/completions", "POST", [Permissions.LLM_INVOKE]) is True
        assert middleware._check_permission_restrictions("/v1/chat/completions", "POST", [Permissions.LLM_READ]) is False

    def test_transfer_ownership_requires_gateway_update_permission(self, middleware):
        """Ownership transfer must be covered by the gateway update token scope."""
        path = "/admin/gateways/gw-1/transfer-ownership"
        assert middleware._check_permission_restrictions(path, "POST", [Permissions.GATEWAYS_UPDATE]) is True
        assert middleware._check_permission_restrictions(path, "POST", [Permissions.GATEWAYS_READ]) is False

    def test_permission_restrictions_llm_proxy_custom_prefix(self, middleware, monkeypatch):
        """LLM proxy path mapping should follow settings.llm_api_prefix."""
        monkeypatch.setattr("mcpgateway.middleware.token_scoping.settings.llm_api_prefix", "/gateway-llm")

        assert middleware._check_permission_restrictions("/gateway-llm/models", "GET", [Permissions.LLM_READ]) is True
        assert middleware._check_permission_restrictions("/gateway-llm/chat/completions", "POST", [Permissions.LLM_INVOKE]) is True
        assert middleware._check_permission_restrictions("/v1/models", "GET", [Permissions.LLM_READ]) is False

    def test_permission_restrictions_llm_proxy_exact_paths_only(self, middleware):
        """LLM proxy permissions should not match sub-resource paths."""
        assert middleware._check_permission_restrictions("/v1/models/anything", "GET", [Permissions.LLM_READ]) is False
        assert middleware._check_permission_restrictions("/v1/chat/completions/anything", "POST", [Permissions.LLM_INVOKE]) is False

    def test_permission_restrictions_normalizes_app_root_prefix(self, middleware, monkeypatch):
        """APP_ROOT_PATH-prefixed requests should use canonical permission mappings."""
        monkeypatch.setattr("mcpgateway.middleware.token_scoping.settings.app_root_path", "/forge")
        assert middleware._check_permission_restrictions("/forge/tools", "GET", [Permissions.TOOLS_READ]) is True
        assert middleware._check_permission_restrictions("/forge/tools", "GET", [Permissions.TOOLS_CREATE]) is False

    def test_normalize_path_for_matching_adds_leading_slash(self, middleware, monkeypatch):
        """Relative normalized paths should be converted to absolute for matching."""
        monkeypatch.setattr("mcpgateway.middleware.token_scoping._normalize_scope_path", lambda *_args, **_kwargs: "tools")
        assert middleware._normalize_path_for_matching("/forge/tools") == "/tools"

    def test_get_normalized_request_path_handles_non_dict_scope_and_relative_path(self, middleware, mock_request, monkeypatch):
        """Non-dict scopes and relative normalized paths should be safely normalized."""
        mock_request.scope = ["not-a-dict"]  # truthy non-dict exercises defensive coercion branch
        mock_request.url.path = "/forge/tools"
        monkeypatch.setattr("mcpgateway.middleware.token_scoping._normalize_scope_path", lambda *_args, **_kwargs: "forge/tools")

        assert middleware._get_normalized_request_path(mock_request) == "/forge/tools"

    @pytest.mark.asyncio
    async def test_call_normalizes_scope_root_path_before_checks(self, middleware, mock_request):
        """Request scope root_path should be removed before scope enforcement."""
        mock_request.url.path = "/forge/tools"
        mock_request.scope = {"path": "/forge/tools", "root_path": "/forge"}
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        with patch.object(middleware, "_extract_token_scopes", return_value={"scopes": {"permissions": [Permissions.TOOLS_READ]}}):
            call_next = AsyncMock(return_value="success")
            result = await middleware(mock_request, call_next)

        assert result == "success"
        call_next.assert_called_once()

    def test_check_team_membership_cached_false(self, middleware, monkeypatch):
        """Cached team membership false should deny access."""
        payload = {"sub": "user@example.com", "teams": ["team-1"]}

        cache = MagicMock()
        cache.get_team_membership_valid_sync.return_value = False
        monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: cache)

        result = middleware._check_team_membership(payload, db=MagicMock())
        assert result is False

    def test_check_team_membership_uses_signed_user_email_for_uuid_subject(self, middleware, monkeypatch):
        """UUID-sub API tokens validate membership with the signed email metadata."""
        payload = {
            "sub": "11111111-1111-1111-1111-111111111111",
            "user": {"email": "user@example.com"},
            "teams": ["team-1"],
        }

        cache = MagicMock()
        cache.get_team_membership_valid_sync.return_value = None
        monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: cache)

        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = ["team-1"]

        result = middleware._check_team_membership(payload, db=db)

        assert result is True
        cache.get_team_membership_valid_sync.assert_called_once_with("user@example.com", ["team-1"])
        cache.set_team_membership_valid_sync.assert_called_once_with("user@example.com", ["team-1"], True)

    def test_check_team_membership_does_not_treat_uuid_sub_as_email(self, middleware):
        """A UUID subject without signed email metadata is not a user email."""
        payload = {
            "sub": "11111111-1111-1111-1111-111111111111",
            "teams": ["team-1"],
        }

        assert middleware._check_team_membership(payload) is False

    @pytest.mark.asyncio
    async def test_session_token_with_teams_claim_still_resolves_from_db(self, middleware, mock_request):
        """Session tokens always resolve teams from DB even when a teams claim is present."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer session_token"}

        # Session token with explicit single team claim — should still go to DB
        session_payload = {
            "sub": "user@example.com",
            "token_use": "session",
            "teams": ["team-123"],
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=session_payload):
            with patch("mcpgateway.auth._resolve_teams_from_db", return_value=["team-123"]) as mock_resolve_teams:
                # Mock _check_team_membership to avoid DB query
                with patch.object(middleware, "_check_team_membership", return_value=True):
                    # Mock _check_resource_team_ownership to avoid DB query
                    with patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED):
                        call_next = AsyncMock(return_value="success")

                        result = await middleware(mock_request, call_next)

                        assert result == "success"
                        call_next.assert_called_once()

                        # Session tokens always resolve from DB for current membership
                        mock_resolve_teams.assert_called_once()

    @pytest.mark.asyncio
    async def test_session_token_without_teams_claim_resolves_from_db(self, middleware, mock_request):
        """Test that session tokens without 'teams' claim resolve teams from DB."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer session_token"}

        # Session token WITHOUT teams claim
        session_payload = {
            "sub": "user@example.com",
            "token_use": "session",
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=session_payload):
            with patch("mcpgateway.auth._resolve_teams_from_db", return_value=["db-team-1"]) as mock_resolve_teams:
                with patch("mcpgateway.middleware.token_scoping.normalize_token_teams") as mock_normalize:
                    call_next = AsyncMock(return_value="success")

                    result = await middleware(mock_request, call_next)

                    # Verify request was allowed
                    assert result == "success"
                    call_next.assert_called_once()

                    # Verify _resolve_teams_from_db WAS called
                    mock_resolve_teams.assert_called_once()

                    # Verify normalize_token_teams was NOT called (teams came from DB)
                    mock_normalize.assert_not_called()

    @pytest.mark.asyncio
    async def test_session_token_with_null_teams_uses_db_resolve(self, middleware, mock_request):
        """Test that session tokens with teams=null use _resolve_teams_from_db (which returns None for admin)."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer session_token"}

        # Session token with explicit null teams (admin bypass)
        session_payload = {
            "sub": "admin@example.com",
            "token_use": "session",
            "teams": None,
            "is_admin": True,
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=session_payload):
            with patch("mcpgateway.auth._resolve_teams_from_db", return_value=None) as mock_resolve_teams:
                with patch("mcpgateway.middleware.token_scoping.normalize_token_teams") as mock_normalize:
                    call_next = AsyncMock(return_value="success")

                    result = await middleware(mock_request, call_next)

                    # Verify request was allowed
                    assert result == "success"
                    call_next.assert_called_once()

                    # Verify _resolve_teams_from_db was called (teams=null is not a list with len==1)
                    mock_resolve_teams.assert_called_once()

                    # Verify normalize_token_teams was NOT called
                    mock_normalize.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_token_always_uses_embedded_teams(self, middleware, mock_request):
        """Test that API tokens always use embedded teams regardless of teams claim."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer api_token"}

        # API token (not session)
        api_payload = {
            "sub": "api@example.com",
            "token_use": "api",
            "teams": ["api-team-1"],
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=api_payload):
            with patch("mcpgateway.auth._resolve_teams_from_db") as mock_resolve_teams:
                with patch("mcpgateway.middleware.token_scoping.normalize_token_teams", return_value=["api-team-1"]) as mock_normalize:
                    # Mock _check_team_membership to avoid DB query
                    with patch.object(middleware, "_check_team_membership", return_value=True):
                        # Mock _check_resource_team_ownership to avoid DB query
                        with patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED):
                            call_next = AsyncMock(return_value="success")

                            result = await middleware(mock_request, call_next)

                            # Verify request was allowed
                            assert result == "success"
                            call_next.assert_called_once()

                            # Verify normalize_token_teams was called (API tokens use embedded teams)
                            mock_normalize.assert_called_once()

                            # Verify _resolve_teams_from_db was NOT called
                            mock_resolve_teams.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_token_uuid_subject_uses_signed_user_email_for_ownership(self, middleware, mock_request, monkeypatch):
        """API tokens can use opaque subjects without breaking email-keyed ownership checks."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer api_token"}

        api_payload = {
            "sub": "11111111-1111-1111-1111-111111111111",
            "user": {"email": "user@example.com"},
            "token_use": "api",
            "teams": ["team-1"],
            "scopes": {"permissions": ["*"]},
        }
        db = MagicMock()

        def _get_db():
            yield db

        monkeypatch.setattr("mcpgateway.db.get_db", _get_db)

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=api_payload),
            patch("mcpgateway.middleware.token_scoping.normalize_token_teams", return_value=["team-1"]),
            patch.object(middleware, "_check_team_membership", return_value=True) as mock_membership,
            patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED) as mock_ownership,
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=True),
        ):
            call_next = AsyncMock(return_value="success")

            result = await middleware(mock_request, call_next)

            assert result == "success"
            mock_membership.assert_called_once_with(api_payload, db=db)
            mock_ownership.assert_called_once_with("/servers", ["team-1"], db=db, _user_email="user@example.com", method=mock_request.method)

    @pytest.mark.asyncio
    async def test_legacy_token_without_token_use_uses_embedded_teams(self, middleware, mock_request):
        """Test that legacy tokens without token_use claim use embedded teams."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer legacy_token"}

        # Legacy token without token_use claim
        legacy_payload = {
            "sub": "legacy@example.com",
            "teams": ["legacy-team-1"],
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=legacy_payload):
            with patch("mcpgateway.auth._resolve_teams_from_db") as mock_resolve_teams:
                with patch("mcpgateway.middleware.token_scoping.normalize_token_teams", return_value=["legacy-team-1"]) as mock_normalize:
                    # Mock _check_team_membership to avoid DB query
                    with patch.object(middleware, "_check_team_membership", return_value=True):
                        # Mock _check_resource_team_ownership to avoid DB query
                        with patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED):
                            call_next = AsyncMock(return_value="success")

                            result = await middleware(mock_request, call_next)

                            # Verify request was allowed
                            assert result == "success"
                            call_next.assert_called_once()

                            # Verify normalize_token_teams was called (legacy tokens use embedded teams)
                            mock_normalize.assert_called_once()

                            # Verify _resolve_teams_from_db was NOT called
                            mock_resolve_teams.assert_not_called()

    @pytest.mark.asyncio
    async def test_session_token_calls_resolve_session_teams(self, middleware, mock_request):
        """Verify middleware calls the public resolve_session_teams policy point, not _resolve_teams_from_db directly."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer session_token"}

        session_payload = {
            "sub": "user@example.com",
            "token_use": "session",
            "teams": ["team-1"],
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=session_payload):
            with patch("mcpgateway.middleware.token_scoping.resolve_session_teams", new=AsyncMock(return_value=["team-1"])) as mock_resolve:
                with patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED):
                    call_next = AsyncMock(return_value="success")

                    result = await middleware(mock_request, call_next)

                    assert result == "success"
                    mock_resolve.assert_awaited_once_with(session_payload, "user@example.com", {})

    @pytest.mark.asyncio
    async def test_uuid_only_session_token_resolves_email_before_session_scope(self, middleware, mock_request, monkeypatch):
        """Production session tokens use UUID sub without email metadata and must still get DB-backed scope."""
        mock_request.url.path = "/servers/a1b2c3d4-e5f6-0000-1111-222233334444"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer session_token"}

        user_id = "11111111-1111-1111-1111-111111111111"
        session_payload = {
            "sub": user_id,
            "token_use": "session",
            "teams": ["team-1"],
            "scopes": {"permissions": ["*"]},
        }
        db = MagicMock()

        def _get_db():
            yield db

        monkeypatch.setattr("mcpgateway.db.get_db", _get_db)
        monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", MagicMock(return_value="user@example.com"))

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=session_payload),
            patch("mcpgateway.middleware.token_scoping.resolve_session_teams", new=AsyncMock(return_value=["team-1"])) as mock_resolve,
            patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED) as mock_ownership,
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=True),
        ):
            call_next = AsyncMock(return_value="success")

            result = await middleware(mock_request, call_next)

            assert result == "success"
            mock_resolve.assert_awaited_once_with(session_payload, "user@example.com", {})
            mock_ownership.assert_called_once_with(
                "/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
                ["team-1"],
                db=db,
                _user_email="user@example.com",
                method=mock_request.method,
            )

    @pytest.mark.asyncio
    async def test_session_token_skips_membership_check_on_stale_jwt_teams(self, middleware, mock_request):
        """Session tokens skip _check_team_membership; stale JWT teams produce empty intersection (public-only)."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer session_token"}

        # JWT claims stale team "revoked-team"; DB only has "db-team"
        # Intersection is empty → resolve_session_teams returns []
        session_payload = {
            "sub": "user@example.com",
            "token_use": "session",
            "teams": ["revoked-team"],
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=session_payload):
            # resolve_session_teams returns [] (empty intersection)
            with patch("mcpgateway.auth._resolve_teams_from_db", return_value=["db-team"]) as mock_resolve:
                with patch.object(middleware, "_check_team_membership", return_value=False) as mock_membership:
                    with patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED):
                        call_next = AsyncMock(return_value="success")

                        result = await middleware(mock_request, call_next)

                        # Request proceeds with public-only scope (token_teams=[])
                        assert result == "success"
                        call_next.assert_called_once()
                        mock_resolve.assert_called_once()
                        # Session tokens must NOT call _check_team_membership
                        mock_membership.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_token_still_checks_membership(self, middleware, mock_request):
        """API tokens must still go through _check_team_membership validation."""
        mock_request.url.path = "/servers"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer api_token"}

        api_payload = {
            "sub": "user@example.com",
            "token_use": "api",
            "teams": ["stale-team"],
            "scopes": {"permissions": ["*"]},
        }

        with patch.object(middleware, "_extract_token_scopes", return_value=api_payload):
            with patch("mcpgateway.middleware.token_scoping.normalize_token_teams", return_value=["stale-team"]):
                with patch.object(middleware, "_check_team_membership", return_value=False) as mock_membership:
                    call_next = AsyncMock(return_value="success")

                    result = await middleware(mock_request, call_next)

                    # Should be a 403 response, not "success"
                    assert result != "success"
                    mock_membership.assert_called_once()

    def test_check_team_membership_missing_user_email_denies(self, middleware):
        """Team-scoped tokens without a user email should be rejected."""
        payload = {"teams": ["team-1"]}
        assert middleware._check_team_membership(payload) is False

    def test_check_team_membership_db_valid_and_missing(self, middleware, monkeypatch):
        """Validate membership via DB for both valid and missing teams."""
        payload = {"sub": "user@example.com", "teams": ["team-1", "team-2"]}

        cache = MagicMock()
        cache.get_team_membership_valid_sync.return_value = None
        monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: cache)

        # Valid membership case
        db = MagicMock()
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        result_proxy = MagicMock()
        result_proxy.scalars.return_value.all.return_value = ["team-1", "team-2"]
        db.execute.return_value = result_proxy

        # validate_token_team_membership uses SessionLocal() as a context manager
        monkeypatch.setattr("mcpgateway.auth.SessionLocal", lambda: db)
        assert middleware._check_team_membership(payload) is True
        cache.set_team_membership_valid_sync.assert_called_with("user@example.com", ["team-1", "team-2"], True)
        db.commit.assert_called_once()

        # Missing team case
        db = MagicMock()
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        result_proxy = MagicMock()
        result_proxy.scalars.return_value.all.return_value = ["team-1"]
        db.execute.return_value = result_proxy

        monkeypatch.setattr("mcpgateway.auth.SessionLocal", lambda: db)
        assert middleware._check_team_membership(payload) is False
        cache.set_team_membership_valid_sync.assert_called_with("user@example.com", ["team-1", "team-2"], False)

    def test_check_resource_team_ownership_tool_and_resource(self, middleware):
        """Check tool/resource visibility enforcement."""
        db = MagicMock()
        tool = MagicMock()
        tool.visibility = "team"
        tool.team_id = "team-1"
        db.execute.return_value.scalar_one_or_none.return_value = tool

        assert middleware._check_resource_team_ownership("/tools/abc", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED
        assert middleware._check_resource_team_ownership("/tools/abc", [], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED

        resource = MagicMock()
        resource.visibility = "private"
        resource.owner_email = "user@example.com"
        db.execute.return_value.scalar_one_or_none.return_value = resource

        assert middleware._check_resource_team_ownership("/resources/abc", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED

        # Test that GET /tools requires TOOLS_READ permission specifically
        assert middleware._check_permission_restrictions("/tools", "GET", [Permissions.TOOLS_CREATE]) == False
        # Note: Empty permissions list returns True due to "no restrictions" logic
        assert middleware._check_permission_restrictions("/tools", "GET", []) == True

        # Test POST /tools requires TOOLS_CREATE permission specifically
        assert middleware._check_permission_restrictions("/tools", "POST", [Permissions.TOOLS_CREATE]) == True
        assert middleware._check_permission_restrictions("/tools", "POST", [Permissions.TOOLS_READ]) == False

        # Test specific tool ID patterns for PUT/DELETE
        assert middleware._check_permission_restrictions("/tools/tool-123", "PUT", [Permissions.TOOLS_UPDATE]) == True
        assert middleware._check_permission_restrictions("/tools/tool-123", "DELETE", [Permissions.TOOLS_DELETE]) == True

        # Test wrong permissions for tool operations
        assert middleware._check_permission_restrictions("/tools/tool-123", "PUT", [Permissions.TOOLS_READ]) == False
        assert middleware._check_permission_restrictions("/tools/tool-123", "DELETE", [Permissions.TOOLS_UPDATE]) == False

    @pytest.mark.asyncio
    async def test_regex_pattern_precision_admin(self, middleware):
        """Test that admin regex patterns enforce route-group-specific permissions."""
        # Dashboard/overview groups
        assert middleware._check_permission_restrictions("/admin", "GET", [Permissions.ADMIN_DASHBOARD]) == True
        assert middleware._check_permission_restrictions("/admin/overview/partial", "GET", [Permissions.ADMIN_OVERVIEW]) == True

        # User management vs config domains must remain separated
        assert middleware._check_permission_restrictions("/admin/users", "GET", [Permissions.ADMIN_USER_MANAGEMENT]) == True
        assert middleware._check_permission_restrictions("/admin/config/settings", "GET", [Permissions.ADMIN_SYSTEM_CONFIG]) == True
        assert middleware._check_permission_restrictions("/admin/config/settings", "GET", [Permissions.ADMIN_USER_MANAGEMENT]) == False
        assert middleware._check_permission_restrictions("/admin/users", "GET", [Permissions.ADMIN_SYSTEM_CONFIG]) == False

        # Other admin route groups
        assert middleware._check_permission_restrictions("/admin/events", "GET", [Permissions.ADMIN_EVENTS]) == True
        assert middleware._check_permission_restrictions("/admin/grpc", "GET", [Permissions.ADMIN_GRPC]) == True
        assert middleware._check_permission_restrictions("/admin/plugins", "GET", [Permissions.ADMIN_PLUGINS]) == True

        # Unmapped admin paths default-deny when token has explicit restrictions
        assert middleware._check_permission_restrictions("/admin/not-mapped", "GET", [Permissions.ADMIN_SYSTEM_CONFIG]) == False

        # Explicitly multi-scoped token remains functional
        assert (
            middleware._check_permission_restrictions(
                "/admin/config/settings",
                "GET",
                [Permissions.ADMIN_USER_MANAGEMENT, Permissions.ADMIN_SYSTEM_CONFIG],
            )
            == True
        )

    @pytest.mark.asyncio
    async def test_regex_pattern_precision_servers(self, middleware):
        """Test that server path patterns require correct permissions."""
        # Test exact /servers path requires SERVERS_READ
        assert middleware._check_permission_restrictions("/servers", "GET", [Permissions.SERVERS_READ]) == True
        assert middleware._check_permission_restrictions("/servers/", "GET", [Permissions.SERVERS_READ]) == True

        # Test specific server operations require correct permissions
        assert middleware._check_permission_restrictions("/servers/server-123", "PUT", [Permissions.SERVERS_UPDATE]) == True
        assert middleware._check_permission_restrictions("/servers/server-123", "DELETE", [Permissions.SERVERS_DELETE]) == True

        # Test nested server paths for tools/resources
        assert middleware._check_permission_restrictions("/servers/srv-1/tools", "GET", [Permissions.TOOLS_READ]) == True
        assert middleware._check_permission_restrictions("/servers/srv-1/tools/tool-1/call", "POST", [Permissions.TOOLS_EXECUTE]) == True
        assert middleware._check_permission_restrictions("/servers/srv-1/resources", "GET", [Permissions.RESOURCES_READ]) == True

        # Test wrong permissions for server operations
        assert middleware._check_permission_restrictions("/servers", "GET", [Permissions.TOOLS_READ]) == False
        assert middleware._check_permission_restrictions("/servers/server-123", "PUT", [Permissions.SERVERS_READ]) == False

    @pytest.mark.asyncio
    async def test_virtual_mcp_server_permission_pattern(self, middleware):
        """Test that Virtual MCP Server access doesn't require servers.create permission.

        Bug fix: The regex pattern ^/servers(?:$|/) was too broad, matching all paths
        starting with /servers/ including /servers/{id}/mcp. This caused Virtual MCP
        Server access to incorrectly require servers.create permission.

        The fix changes the pattern to ^/servers/?$ to only match exact paths.
        """
        # servers.create should be required ONLY for creating servers (exact path match)
        assert middleware._check_permission_restrictions("/servers", "POST", [Permissions.SERVERS_READ, Permissions.TOOLS_READ]) == False, "POST /servers should require servers.create"

        assert middleware._check_permission_restrictions("/servers/", "POST", [Permissions.SERVERS_READ, Permissions.TOOLS_READ]) == False, "POST /servers/ should require servers.create"

        assert middleware._check_permission_restrictions("/servers", "POST", [Permissions.SERVERS_CREATE]) == True, "POST /servers should succeed with servers.create"

        # Virtual MCP Server access should NOT require servers.create (this is the fix!)
        # With MCP method permissions (tools.read), implicit servers.use is granted
        assert (
            middleware._check_permission_restrictions("/servers/3d7c7ab6a5264dadb8c7f4e04758295b/mcp", "POST", [Permissions.SERVERS_READ, Permissions.TOOLS_READ]) == True
        ), "POST /servers/{id}/mcp should be allowed with MCP method permissions"

        # Without MCP method permissions, servers.use is still required
        assert (
            middleware._check_permission_restrictions("/servers/3d7c7ab6a5264dadb8c7f4e04758295b/mcp", "POST", [Permissions.SERVERS_READ, "gateways.read"]) == False
        ), "POST /servers/{id}/mcp should require servers.use when no MCP method permissions"

        assert middleware._check_permission_restrictions("/servers/abc123/sse", "GET", [Permissions.SERVERS_USE]) == True, "GET /servers/{id}/sse should require servers.use"
        assert middleware._check_permission_restrictions("/servers/abc123/sse", "GET", [Permissions.SERVERS_READ]) == False, "GET /servers/{id}/sse should NOT accept servers.read"

        # Other Virtual MCP Server endpoints — MCP method permissions grant implicit transport access
        assert (
            middleware._check_permission_restrictions("/servers/test-server/mcp/", "POST", [Permissions.SERVERS_READ, Permissions.TOOLS_READ]) == True
        ), "POST /servers/{id}/mcp/ should be allowed with MCP method permissions"

        # Without MCP method permissions, servers.use is still required
        assert (
            middleware._check_permission_restrictions("/servers/test-server/mcp/", "POST", [Permissions.SERVERS_READ]) == False
        ), "POST /servers/{id}/mcp/ should require servers.use when no MCP method permissions"

        # Verify that servers.create works for Virtual MCP Server too (backward compatibility)
        assert (
            middleware._check_permission_restrictions(
                "/servers/3d7c7ab6a5264dadb8c7f4e04758295b/mcp", "POST", [Permissions.SERVERS_CREATE, Permissions.SERVERS_USE, Permissions.SERVERS_READ, Permissions.TOOLS_READ]
            )
            == True
        ), "POST /servers/{id}/mcp should succeed when servers.use is present"

    @pytest.mark.asyncio
    async def test_tools_create_pattern_exact_match(self, middleware):
        """Test that tools.create is only required for exact POST /tools, not sub-paths."""
        # POST /tools requires tools.create
        assert middleware._check_permission_restrictions("/tools", "POST", [Permissions.TOOLS_CREATE]) is True
        assert middleware._check_permission_restrictions("/tools/", "POST", [Permissions.TOOLS_CREATE]) is True
        assert middleware._check_permission_restrictions("/tools", "POST", [Permissions.TOOLS_READ]) is False

        # POST /tools/{id}/state requires tools.update, NOT tools.create
        assert middleware._check_permission_restrictions("/tools/tool-123/state", "POST", [Permissions.TOOLS_UPDATE]) is True, "POST /tools/{id}/state should require tools.update"
        assert middleware._check_permission_restrictions("/tools/tool-123/state", "POST", [Permissions.TOOLS_CREATE]) is False, "POST /tools/{id}/state should NOT accept tools.create"

        # POST /tools/{id}/toggle requires tools.update
        assert middleware._check_permission_restrictions("/tools/tool-123/toggle", "POST", [Permissions.TOOLS_UPDATE]) is True, "POST /tools/{id}/toggle should require tools.update"
        assert middleware._check_permission_restrictions("/tools/tool-123/toggle", "POST", [Permissions.TOOLS_CREATE]) is False, "POST /tools/{id}/toggle should NOT accept tools.create"

    @pytest.mark.asyncio
    async def test_tools_preview_pattern_precedes_update_catch_all(self, middleware):
        """POST /tools/preview/{name} must require tools.preview, not fall through to the
        /tools/[^/]+/ catch-all (tools.update) that would otherwise match it (#5629)."""
        assert middleware._check_permission_restrictions("/tools/preview/my-tool", "POST", [Permissions.TOOLS_PREVIEW]) is True
        assert middleware._check_permission_restrictions("/tools/preview/my-tool", "POST", [Permissions.TOOLS_UPDATE]) is False
        assert middleware._check_permission_restrictions("/v1/tools/preview/my-tool", "POST", [Permissions.TOOLS_PREVIEW]) is True

        # Exact /tools/preview (no trailing name segment) still matches too
        assert middleware._check_permission_restrictions("/tools/preview", "POST", [Permissions.TOOLS_PREVIEW]) is True
        assert middleware._check_permission_restrictions("/tools/preview/", "POST", [Permissions.TOOLS_PREVIEW]) is True

    @pytest.mark.asyncio
    async def test_resources_create_pattern_exact_match(self, middleware):
        """Test that resources.create is only required for exact POST /resources, not sub-paths."""
        # POST /resources requires resources.create
        assert middleware._check_permission_restrictions("/resources", "POST", [Permissions.RESOURCES_CREATE]) is True
        assert middleware._check_permission_restrictions("/resources/", "POST", [Permissions.RESOURCES_CREATE]) is True
        assert middleware._check_permission_restrictions("/resources", "POST", [Permissions.RESOURCES_READ]) is False

        # POST /resources/{id}/state requires resources.update, NOT resources.create
        assert middleware._check_permission_restrictions("/resources/res-123/state", "POST", [Permissions.RESOURCES_UPDATE]) is True, "POST /resources/{id}/state should require resources.update"
        assert middleware._check_permission_restrictions("/resources/res-123/state", "POST", [Permissions.RESOURCES_CREATE]) is False, "POST /resources/{id}/state should NOT accept resources.create"

        # POST /resources/{id}/toggle requires resources.update
        assert middleware._check_permission_restrictions("/resources/res-123/toggle", "POST", [Permissions.RESOURCES_UPDATE]) is True, "POST /resources/{id}/toggle should require resources.update"

        # POST /resources/subscribe requires resources.read (SSE subscription)
        assert middleware._check_permission_restrictions("/resources/subscribe", "POST", [Permissions.RESOURCES_READ]) is True, "POST /resources/subscribe should require resources.read"
        assert middleware._check_permission_restrictions("/resources/subscribe", "POST", [Permissions.RESOURCES_CREATE]) is False, "POST /resources/subscribe should NOT accept resources.create"

    @pytest.mark.asyncio
    async def test_prompts_create_pattern_exact_match(self, middleware):
        """Test that prompts.create is only required for exact POST /prompts, not sub-paths."""
        # POST /prompts requires prompts.create
        assert middleware._check_permission_restrictions("/prompts", "POST", [Permissions.PROMPTS_CREATE]) is True
        assert middleware._check_permission_restrictions("/prompts/", "POST", [Permissions.PROMPTS_CREATE]) is True
        assert middleware._check_permission_restrictions("/prompts", "POST", [Permissions.PROMPTS_READ]) is False

        # POST /prompts/{id}/state requires prompts.update, NOT prompts.create
        assert middleware._check_permission_restrictions("/prompts/prompt-123/state", "POST", [Permissions.PROMPTS_UPDATE]) is True, "POST /prompts/{id}/state should require prompts.update"
        assert middleware._check_permission_restrictions("/prompts/prompt-123/state", "POST", [Permissions.PROMPTS_CREATE]) is False, "POST /prompts/{id}/state should NOT accept prompts.create"

        # POST /prompts/{id}/toggle requires prompts.update
        assert middleware._check_permission_restrictions("/prompts/prompt-123/toggle", "POST", [Permissions.PROMPTS_UPDATE]) is True, "POST /prompts/{id}/toggle should require prompts.update"

        # POST /prompts/{id} (MCP spec retrieval) requires prompts.read
        assert middleware._check_permission_restrictions("/prompts/prompt-123", "POST", [Permissions.PROMPTS_READ]) is True, "POST /prompts/{id} (MCP spec) should require prompts.read"
        assert middleware._check_permission_restrictions("/prompts/prompt-123", "POST", [Permissions.PROMPTS_CREATE]) is False, "POST /prompts/{id} (MCP spec) should NOT accept prompts.create"

    @pytest.mark.asyncio
    async def test_servers_subresource_permission_patterns(self, middleware):
        """Test that server sub-paths distinguish management (update) from access (read) endpoints."""
        # POST /servers/{id}/state requires servers.update (management)
        assert middleware._check_permission_restrictions("/servers/srv-123/state", "POST", [Permissions.SERVERS_UPDATE]) is True, "POST /servers/{id}/state should require servers.update"
        assert middleware._check_permission_restrictions("/servers/srv-123/state", "POST", [Permissions.SERVERS_CREATE]) is False, "POST /servers/{id}/state should NOT accept servers.create"
        assert middleware._check_permission_restrictions("/servers/srv-123/state", "POST", [Permissions.SERVERS_READ]) is False, "POST /servers/{id}/state should NOT accept servers.read"

        # POST /servers/{id}/toggle requires servers.update (management)
        assert middleware._check_permission_restrictions("/servers/srv-123/toggle", "POST", [Permissions.SERVERS_UPDATE]) is True, "POST /servers/{id}/toggle should require servers.update"
        assert middleware._check_permission_restrictions("/servers/srv-123/toggle", "POST", [Permissions.SERVERS_CREATE]) is False, "POST /servers/{id}/toggle should NOT accept servers.create"

        # POST /servers/{id}/mcp requires servers.use (access endpoint)
        assert middleware._check_permission_restrictions("/servers/srv-123/mcp", "POST", [Permissions.SERVERS_USE]) is True, "POST /servers/{id}/mcp should require servers.use"
        assert middleware._check_permission_restrictions("/servers/srv-123/mcp", "POST", [Permissions.SERVERS_READ]) is False, "POST /servers/{id}/mcp should NOT accept servers.read"

        # GET /servers/{id}/sse requires servers.use (access endpoint)
        assert middleware._check_permission_restrictions("/servers/srv-123/sse", "GET", [Permissions.SERVERS_USE]) is True, "GET /servers/{id}/sse should require servers.use"
        assert middleware._check_permission_restrictions("/servers/srv-123/sse", "GET", [Permissions.SERVERS_READ]) is False, "GET /servers/{id}/sse should NOT accept servers.read"

        # POST /servers/{id}/message requires servers.use (access endpoint)
        assert middleware._check_permission_restrictions("/servers/srv-123/message", "POST", [Permissions.SERVERS_USE]) is True, "POST /servers/{id}/message should require servers.use"
        assert middleware._check_permission_restrictions("/servers/srv-123/message", "POST", [Permissions.SERVERS_READ]) is False, "POST /servers/{id}/message should NOT accept servers.read"

    @pytest.mark.asyncio
    async def test_permission_pattern_consistency(self, middleware):
        """Verify all resource types use consistent create-vs-subresource patterns (gateways convention)."""
        resource_types = [
            ("tools", Permissions.TOOLS_CREATE, Permissions.TOOLS_UPDATE),
            ("resources", Permissions.RESOURCES_CREATE, Permissions.RESOURCES_UPDATE),
            ("prompts", Permissions.PROMPTS_CREATE, Permissions.PROMPTS_UPDATE),
            ("servers", Permissions.SERVERS_CREATE, Permissions.SERVERS_UPDATE),
            ("gateways", Permissions.GATEWAYS_CREATE, Permissions.GATEWAYS_UPDATE),
        ]

        for resource, create_perm, update_perm in resource_types:
            # Exact POST requires create permission
            assert middleware._check_permission_restrictions(f"/{resource}", "POST", [create_perm]) is True, f"POST /{resource} should accept {create_perm}"

            # Exact POST rejects read-only
            assert middleware._check_permission_restrictions(f"/{resource}", "POST", ["read.only"]) is False, f"POST /{resource} should reject non-create permission"

            # Sub-path POST should NOT require create permission (except servers which uses default-allow)
            if update_perm:
                assert middleware._check_permission_restrictions(f"/{resource}/item-123/state", "POST", [update_perm]) is True, f"POST /{resource}/item-123/state should accept {update_perm}"
                assert middleware._check_permission_restrictions(f"/{resource}/item-123/state", "POST", [create_perm]) is False, f"POST /{resource}/item-123/state should reject {create_perm}"

    @pytest.mark.asyncio
    async def test_regex_pattern_segment_boundaries(self, middleware):
        """Test that regex patterns respect path segment boundaries."""
        # Test that similar-but-different paths use default allow (proving pattern precision)
        # These paths don't match any specific pattern, so they get default allow
        edge_case_paths = ["/toolshed", "/adminpanel", "/resourcesful", "/promptsystem", "/serversocket"]

        for path in edge_case_paths:
            # These should return True due to default allow (proving they don't falsely match patterns)
            result = middleware._check_permission_restrictions(path, "GET", [])
            assert result == True, f"Unmatched path {path} should get default allow"

        # Test that exact patterns still work correctly
        exact_matches = [
            ("/tools", "GET", [Permissions.TOOLS_READ], True),
            ("/admin", "GET", [Permissions.ADMIN_DASHBOARD], True),
            ("/resources", "GET", [Permissions.RESOURCES_READ], True),
            ("/prompts", "POST", [Permissions.PROMPTS_CREATE], True),
            ("/servers", "POST", [Permissions.SERVERS_CREATE], True),
        ]

        for path, method, permissions, expected in exact_matches:
            result = middleware._check_permission_restrictions(path, method, permissions)
            assert result == expected, f"Exact match {path} {method} should return {expected}"

    @pytest.mark.parametrize("prefix", ["", "/v1"])
    def test_admin_a2a_binding_permission_patterns(self, middleware, prefix):
        """Map only registered Admin UI binding method and path pairs."""
        base = f"{prefix}/admin/a2a/plugin-bindings"
        for path, method in ((f"{base}/partial", "GET"), (base, "POST"), (f"{base}/binding-id/delete", "POST")):
            assert middleware._check_permission_restrictions(path, method, [Permissions.ADMIN_PLUGINS])
            assert not middleware._check_permission_restrictions(path, method, [Permissions.A2A_READ, Permissions.A2A_DELETE])
        for path, method in ((base, "GET"), (f"{base}/other", "GET"), (f"{base}/binding-id/delete", "DELETE")):
            assert not middleware._check_permission_restrictions(path, method, [Permissions.ADMIN_PLUGINS, Permissions.A2A_READ])

    @pytest.mark.asyncio
    async def test_server_id_extraction_precision(self, middleware):
        """Test that server ID extraction is precise and doesn't overmatch."""
        # Test valid server ID extraction
        patterns_to_test = [
            ("/servers/srv-123", "srv-123", True),
            ("/servers/srv-123/", "srv-123", True),
            ("/servers/srv-123/tools", "srv-123", True),
            ("/sse/websocket-server", "websocket-server", True),
            ("/sse/websocket-server?param=value", "websocket-server", True),
            ("/ws/ws-server-1", "ws-server-1", True),
            ("/ws/ws-server-1?token=abc", "ws-server-1", True),
        ]

        for path, expected_server_id, should_match in patterns_to_test:
            result = middleware._check_server_restriction(path, expected_server_id)
            assert result == should_match, f"Path {path} with server_id {expected_server_id} should return {should_match}"

        # Test cases that should NOT match (different server IDs)
        negative_cases = [
            ("/servers/srv-123", "srv-456", False),
            ("/sse/websocket-server", "different-server", False),
            ("/ws/ws-server-1", "ws-server-2", False),
        ]

        for path, wrong_server_id, should_match in negative_cases:
            result = middleware._check_server_restriction(path, wrong_server_id)
            assert result == should_match, f"Path {path} with wrong server_id {wrong_server_id} should return {should_match}"

    @pytest.mark.asyncio
    async def test_gateway_permission_patterns(self, middleware):
        """Test that gateway permission patterns correctly distinguish create vs update."""
        # Test GET /gateways requires GATEWAYS_READ
        assert middleware._check_permission_restrictions("/gateways", "GET", [Permissions.GATEWAYS_READ]) is True
        assert middleware._check_permission_restrictions("/gateways/", "GET", [Permissions.GATEWAYS_READ]) is True
        assert middleware._check_permission_restrictions("/gateways/gw-123", "GET", [Permissions.GATEWAYS_READ]) is True

        # Test POST /gateways (exact) requires GATEWAYS_CREATE
        assert middleware._check_permission_restrictions("/gateways", "POST", [Permissions.GATEWAYS_CREATE]) is True
        assert middleware._check_permission_restrictions("/gateways/", "POST", [Permissions.GATEWAYS_CREATE]) is True

        # Test POST to sub-resources requires GATEWAYS_UPDATE (not CREATE)
        assert middleware._check_permission_restrictions("/gateways/gw-123/state", "POST", [Permissions.GATEWAYS_UPDATE]) is True
        assert middleware._check_permission_restrictions("/gateways/gw-123/toggle", "POST", [Permissions.GATEWAYS_UPDATE]) is True
        assert middleware._check_permission_restrictions("/gateways/gw-123/tools/refresh", "POST", [Permissions.GATEWAYS_UPDATE]) is True

        # Test that CREATE permission is NOT sufficient for sub-resource POSTs
        assert middleware._check_permission_restrictions("/gateways/gw-123/state", "POST", [Permissions.GATEWAYS_CREATE]) is False
        assert middleware._check_permission_restrictions("/gateways/gw-123/toggle", "POST", [Permissions.GATEWAYS_CREATE]) is False

        # Test PUT/DELETE require UPDATE/DELETE respectively
        assert middleware._check_permission_restrictions("/gateways/gw-123", "PUT", [Permissions.GATEWAYS_UPDATE]) is True
        assert middleware._check_permission_restrictions("/gateways/gw-123", "DELETE", [Permissions.GATEWAYS_DELETE]) is True

        # Test wrong permissions are rejected
        assert middleware._check_permission_restrictions("/gateways", "GET", [Permissions.TOOLS_READ]) is False
        assert middleware._check_permission_restrictions("/gateways", "POST", [Permissions.GATEWAYS_READ]) is False

    @pytest.mark.asyncio
    async def test_token_permission_patterns(self, middleware):
        """Test that token endpoints enforce the expected token permissions."""
        assert middleware._check_permission_restrictions("/tokens", "GET", [Permissions.TOKENS_READ]) is True
        assert middleware._check_permission_restrictions("/tokens", "GET", [Permissions.TOKENS_CREATE]) is False

        assert middleware._check_permission_restrictions("/tokens", "POST", [Permissions.TOKENS_CREATE]) is True
        assert middleware._check_permission_restrictions("/tokens", "POST", [Permissions.TOKENS_READ]) is False

        assert middleware._check_permission_restrictions("/tokens/teams/team-123", "POST", [Permissions.TOKENS_CREATE]) is True
        assert middleware._check_permission_restrictions("/tokens/teams/team-123", "POST", [Permissions.TOKENS_READ]) is False

        assert middleware._check_permission_restrictions("/tokens/token-123", "PUT", [Permissions.TOKENS_UPDATE]) is True
        assert middleware._check_permission_restrictions("/tokens/token-123", "PUT", [Permissions.TOKENS_READ]) is False

        assert middleware._check_permission_restrictions("/tokens/token-123", "DELETE", [Permissions.TOKENS_REVOKE]) is True
        assert middleware._check_permission_restrictions("/tokens/token-123", "DELETE", [Permissions.TOKENS_UPDATE]) is False

    @pytest.mark.asyncio
    async def test_invitation_permission_patterns(self, middleware):
        """Invitee routes require teams.join for scoped API tokens."""
        routes = [
            ("/users/me/invitations", "GET"),
            ("/teams/invitations/token-123/accept", "POST"),
            ("/teams/invitations/token-123/decline", "POST"),
        ]

        for path, method in routes:
            assert middleware._check_permission_restrictions(path, method, [Permissions.TEAMS_JOIN]) is True
            assert middleware._check_permission_restrictions(path, method, [Permissions.TEAMS_READ]) is False

    @pytest.mark.asyncio
    async def test_private_visibility_requires_owner(self, middleware):
        """Test that private visibility enforces owner-only access per RBAC doc."""
        # Create mock DB session directly (passed as db parameter)
        mock_db = MagicMock()

        # Create mock server with private visibility
        # Note: Resource IDs must be UUID hex format (a-f, 0-9) to match _RESOURCE_PATTERNS
        mock_server = MagicMock()
        mock_server.visibility = "private"
        mock_server.owner_email = "owner@example.com"
        mock_server.team_id = "aaaa-bbbb-cccc"
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        # Test: Owner can access their private resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=["aaaa-bbbb-cccc"],
            db=mock_db,
            _user_email="owner@example.com",
        )
        assert result is ResourceOwnershipResult.ALLOWED, "Owner should access their private resource"

        # Test: Non-owner in same team CANNOT access private resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=["aaaa-bbbb-cccc"],
            db=mock_db,
            _user_email="teammate@example.com",
        )
        assert result is ResourceOwnershipResult.DENIED, "Non-owner teammate should NOT access private resource"

        # Test: Non-owner in different team CANNOT access private resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=["dddd-eeee-ffff"],
            db=mock_db,
            _user_email="outsider@example.com",
        )
        assert result is ResourceOwnershipResult.DENIED, "Non-owner outsider should NOT access private resource"

    @pytest.mark.asyncio
    async def test_team_visibility_allows_team_members(self, middleware):
        """Test that team visibility allows any team member access."""
        mock_db = MagicMock()

        # Create mock server with team visibility
        mock_server = MagicMock()
        mock_server.visibility = "team"
        mock_server.owner_email = "owner@example.com"
        mock_server.team_id = "aaaa-bbbb-cccc"
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        # Test: Team member (non-owner) can access team resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=["aaaa-bbbb-cccc"],
            db=mock_db,
            _user_email="teammate@example.com",
        )
        assert result is ResourceOwnershipResult.ALLOWED, "Team member should access team resource"

        # Test: Non-team member cannot access team resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=["dddd-eeee-ffff"],
            db=mock_db,
            _user_email="outsider@example.com",
        )
        assert result is ResourceOwnershipResult.DENIED, "Non-team member should NOT access team resource"

    @pytest.mark.asyncio
    async def test_public_visibility_allows_all(self, middleware):
        """Test that public visibility allows all authenticated users."""
        mock_db = MagicMock()

        # Create mock server with public visibility
        mock_server = MagicMock()
        mock_server.visibility = "public"
        mock_server.owner_email = "owner@example.com"
        mock_server.team_id = "aaaa-bbbb-cccc"
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        # Test: Any authenticated user can access public resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=["dddd-eeee-ffff"],
            db=mock_db,
            _user_email="anyone@example.com",
        )
        assert result is ResourceOwnershipResult.ALLOWED, "Any user should access public resource"

        # Test: Public-only token (empty teams) can access public resource
        result = middleware._check_resource_team_ownership(
            request_path="/servers/a1b2c3d4-e5f6-0000-1111-222233334444",
            token_teams=[],
            db=mock_db,
            _user_email="public-user@example.com",
        )
        assert result is ResourceOwnershipResult.ALLOWED, "Public-only token should access public resource"

    @pytest.mark.asyncio
    async def test_admin_bypass_skips_team_validation(self, middleware, mock_request):
        """Admin tokens without teams should bypass team validation."""
        mock_request.url.path = "/servers/server-123"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "admin@example.com", "is_admin": True, "scopes": {"permissions": ["*"]}}

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=True),
        ):
            call_next = AsyncMock(return_value="ok")
            result = await middleware(mock_request, call_next)
            assert result == "ok"
            call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_admin_bypass_requires_explicit_null_teams(self, middleware, mock_request):
        """Admin bypass should only activate when teams is explicitly null and is_admin is true."""
        mock_request.url.path = "/tools"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "admin@example.com", "teams": None, "is_admin": True, "scopes": {"permissions": ["*"]}}

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_team_membership") as mock_membership,
            patch.object(middleware, "_check_resource_team_ownership") as mock_ownership,
        ):
            call_next = AsyncMock(return_value="ok")
            assert await middleware(mock_request, call_next) == "ok"
            call_next.assert_called_once()
            mock_membership.assert_not_called()
            mock_ownership.assert_not_called()

    @pytest.mark.asyncio
    async def test_session_token_resolves_teams_from_db(self, middleware, mock_request, monkeypatch):
        """Session tokens should resolve teams via _resolve_teams_from_db and use shared DB for validation."""
        mock_request.url.path = "/tools"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "user@example.com", "token_use": "session", "user": {"is_admin": True}, "scopes": {"permissions": ["*"]}}
        db = MagicMock()

        def _get_db():
            yield db

        monkeypatch.setattr("mcpgateway.db.get_db", _get_db)

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_team_membership", return_value=True),
            patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED),
            patch("mcpgateway.auth._resolve_teams_from_db", new=AsyncMock(return_value=["team-1"])),
        ):
            call_next = AsyncMock(return_value="ok")
            assert await middleware(mock_request, call_next) == "ok"
            call_next.assert_called_once()
            assert db.commit.called
            assert db.close.called

    @pytest.mark.asyncio
    async def test_team_scoped_token_uses_shared_db(self, middleware, mock_request, monkeypatch):
        """Team-scoped tokens should validate membership and resource ownership with shared DB session."""
        mock_request.url.path = "/servers/server-123"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "user@example.com", "teams": ["team-1"], "scopes": {"permissions": ["*"]}}
        db = MagicMock()

        def _get_db():
            yield db

        monkeypatch.setattr("mcpgateway.db.get_db", _get_db)

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_team_membership", return_value=True),
            patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.ALLOWED),
            patch.object(middleware, "_check_server_restriction", return_value=True),
            patch.object(middleware, "_check_permission_restrictions", return_value=True),
        ):
            call_next = AsyncMock(return_value="ok")
            result = await middleware(mock_request, call_next)
            assert result == "ok"
            assert db.commit.called
            assert db.close.called

    @pytest.mark.asyncio
    async def test_public_only_token_rejected_when_membership_invalid(self, middleware, mock_request):
        """Public-only tokens should be rejected when membership check fails."""
        mock_request.url.path = "/servers/server-123"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "user@example.com", "scopes": {"permissions": ["*"]}}

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_team_membership", return_value=False),
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            assert response.status_code == status.HTTP_403_FORBIDDEN
            call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_ip_restrictions_block(self, middleware, mock_request):
        """IP restrictions should block disallowed requests."""
        mock_request.url.path = "/tools"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "admin@example.com", "is_admin": True, "scopes": {"ip_restrictions": ["10.0.0.0/24"], "permissions": ["*"]}}

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_ip_restrictions", return_value=False),
            patch.object(middleware, "_check_permission_restrictions", return_value=True),
            patch.object(middleware, "_check_server_restriction", return_value=True),
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            assert response.status_code == status.HTTP_403_FORBIDDEN
            call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_time_restrictions_block(self, middleware, mock_request):
        """Time restrictions should block disallowed requests."""
        mock_request.url.path = "/tools"
        mock_request.method = "GET"
        mock_request.headers = {"Authorization": "Bearer token"}

        payload = {"sub": "admin@example.com", "is_admin": True, "scopes": {"time_restrictions": {"weekdays_only": True}, "permissions": ["*"]}}

        with (
            patch.object(middleware, "_extract_token_scopes", return_value=payload),
            patch.object(middleware, "_check_time_restrictions", return_value=False),
            patch.object(middleware, "_check_permission_restrictions", return_value=True),
            patch.object(middleware, "_check_server_restriction", return_value=True),
        ):
            call_next = AsyncMock()
            response = await middleware(mock_request, call_next)
            assert response.status_code == status.HTTP_403_FORBIDDEN
            call_next.assert_not_called()


def test_check_resource_team_ownership_prompt_and_gateway():
    """Cover prompt/gateway visibility branches and missing-resource cases."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    # Prompt: team visibility with matching team should allow
    prompt = MagicMock()
    prompt.visibility = "team"
    prompt.team_id = "team-1"
    db.execute.return_value.scalar_one_or_none.return_value = prompt
    assert middleware._check_resource_team_ownership("/prompts/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED

    # Gateway: private visibility with owner match should allow
    gateway = MagicMock()
    gateway.visibility = "private"
    gateway.owner_email = "owner@example.com"
    db.execute.return_value.scalar_one_or_none.return_value = gateway
    assert middleware._check_resource_team_ownership("/gateways/a1b2c3d4", ["team-1"], db=db, _user_email="owner@example.com") is ResourceOwnershipResult.ALLOWED

    # Missing resources must fail closed
    db.execute.return_value.scalar_one_or_none.return_value = None
    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_normalizes_team_dict_and_allows_team_resource():
    """Token team dict format should be normalized and allow matching team resources."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    resource = MagicMock()
    resource.visibility = "team"
    resource.team_id = "team-1"
    db.execute.return_value.scalar_one_or_none.return_value = resource

    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", [{"id": "team-1"}], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED


def test_check_resource_team_ownership_owns_session_commits_and_closes(monkeypatch):
    """When middleware owns the DB session, it should commit and close in the finally block."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    resource = MagicMock()
    resource.visibility = "public"
    db.execute.return_value.scalar_one_or_none.return_value = resource

    def _get_db():
        yield db

    monkeypatch.setattr("mcpgateway.db.get_db", _get_db)

    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", ["team-1"], _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED
    db.commit.assert_called_once()
    db.close.assert_called_once()


def test_check_resource_team_ownership_public_only_token_denied_for_team_prompt():
    """Public-only tokens should not be able to access team/private prompts."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    prompt = MagicMock()
    prompt.visibility = "team"
    prompt.team_id = "team-1"
    db.execute.return_value.scalar_one_or_none.return_value = prompt

    assert middleware._check_resource_team_ownership("/prompts/a1b2c3d4", [], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_prompt_unknown_visibility_denies():
    """Unknown prompt visibility should fail securely (deny)."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    prompt = MagicMock()
    prompt.visibility = "mystery"
    prompt.team_id = "team-1"
    db.execute.return_value.scalar_one_or_none.return_value = prompt

    assert middleware._check_resource_team_ownership("/prompts/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_gateway_team_allows_matching_team():
    """Team-scoped gateways should allow access for matching team tokens."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    gateway = MagicMock()
    gateway.visibility = "team"
    gateway.team_id = "team-1"
    db.execute.return_value.scalar_one_or_none.return_value = gateway

    assert middleware._check_resource_team_ownership("/gateways/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED


def test_check_resource_team_ownership_gateway_private_denies_non_owner():
    """Private gateways should deny access when requester is not the owner."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    gateway = MagicMock()
    gateway.visibility = "private"
    gateway.owner_email = "owner@example.com"
    gateway.team_id = "team-1"
    db.execute.return_value.scalar_one_or_none.return_value = gateway

    assert middleware._check_resource_team_ownership("/gateways/a1b2c3d4", ["team-1"], db=db, _user_email="other@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_gateway_reuses_preloaded_gateway():
    """A matching preloaded_gateway must be reused instead of re-SELECTing the row.

    Regression test for the oauth/status batch endpoint (#6620): a caller that already
    bulk-fetched N gateways shouldn't pay for a second per-id SELECT here just to redo
    the ownership check.
    """
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    gateway = MagicMock()
    gateway.id = "a1b2c3d4"
    gateway.visibility = "public"

    result = middleware._check_resource_team_ownership("/gateways/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com", preloaded_gateway=gateway)

    assert result is ResourceOwnershipResult.ALLOWED
    db.execute.assert_not_called()


def test_check_resource_team_ownership_gateway_ignores_mismatched_preloaded_gateway():
    """A preloaded_gateway whose id doesn't match the path's resource id must be ignored,
    falling back to the normal DB lookup rather than checking the wrong gateway's ACL."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    stale_preloaded = MagicMock()
    stale_preloaded.id = "different-id"
    stale_preloaded.visibility = "public"

    actual_gateway = MagicMock()
    actual_gateway.id = "a1b2c3d4"
    actual_gateway.visibility = "private"
    actual_gateway.owner_email = "owner@example.com"
    db.execute.return_value.scalar_one_or_none.return_value = actual_gateway

    result = middleware._check_resource_team_ownership(
        "/gateways/a1b2c3d4", ["team-1"], db=db, _user_email="other@example.com", preloaded_gateway=stale_preloaded
    )

    db.execute.assert_called_once()
    assert result is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_unknown_resource_type_denies(monkeypatch):
    """Unknown resource types should be denied by default."""
    # Standard
    import re

    # First-Party
    from mcpgateway.middleware import token_scoping as token_scoping_module

    middleware = TokenScopingMiddleware()
    db = MagicMock()

    monkeypatch.setattr(token_scoping_module, "_RESOURCE_PATTERNS", [(re.compile(r"/weird/?([a-f0-9\\-]+)"), "weird")])
    assert middleware._check_resource_team_ownership("/weird/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_tool_private_and_unknown():
    middleware = TokenScopingMiddleware()

    # Private tool: owner allowed, non-owner denied
    db = MagicMock()
    tool = MagicMock()
    tool.visibility = "private"
    tool.owner_email = "owner@example.com"
    db.execute.return_value.scalar_one_or_none.return_value = tool
    assert middleware._check_resource_team_ownership("/tools/a1b2c3d4", ["team-1"], db=db, _user_email="owner@example.com") is ResourceOwnershipResult.ALLOWED
    assert middleware._check_resource_team_ownership("/tools/a1b2c3d4", ["team-1"], db=db, _user_email="other@example.com") is ResourceOwnershipResult.DENIED

    # Unknown visibility denies
    tool.visibility = "mystery"
    assert middleware._check_resource_team_ownership("/tools/a1b2c3d4", ["team-1"], db=db, _user_email="owner@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_resource_branches():
    middleware = TokenScopingMiddleware()

    # Public resource allows
    db = MagicMock()
    resource = MagicMock()
    resource.visibility = "public"
    db.execute.return_value.scalar_one_or_none.return_value = resource
    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED

    # Public-only token denied for team resource
    resource.visibility = "team"
    resource.team_id = "team-1"
    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", [], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED

    # Team mismatch denied
    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", ["team-2"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED

    # Private resource denied for non-owner
    resource.visibility = "private"
    resource.owner_email = "owner@example.com"
    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", ["team-1"], db=db, _user_email="other@example.com") is ResourceOwnershipResult.DENIED

    # Unknown visibility denies
    resource.visibility = "mystery"
    assert middleware._check_resource_team_ownership("/resources/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_exception_returns_denied():
    middleware = TokenScopingMiddleware()
    db = MagicMock()
    db.execute.side_effect = RuntimeError("boom")
    assert middleware._check_resource_team_ownership("/tools/a1b2c3d4", ["team-1"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.DENIED


A2A_AGENT_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", f"/a2a/{A2A_AGENT_ID}"),
        ("DELETE", f"/a2a/{A2A_AGENT_ID}"),
        ("POST", f"/a2a/{A2A_AGENT_ID}/state"),
        ("POST", f"/a2a/{A2A_AGENT_ID}/toggle"),
        ("PUT", "/a2a/a1b2c3d4-e5f6-0718-293a-4b5c6d7e8f90"),
        ("POST", f"/admin/a2a/{A2A_AGENT_ID}/edit"),
        ("POST", f"/admin/a2a/{A2A_AGENT_ID}/state"),
        ("POST", f"/admin/a2a/{A2A_AGENT_ID}/delete"),
    ],
)
def test_check_resource_team_ownership_a2a_mutation_denies_other_team(method, path):
    """A token scoped to Team A must not mutate a Team B A2A agent."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()
    agent = MagicMock()
    agent.visibility = "team"
    agent.team_id = "team-b"
    db.execute.return_value.scalar_one_or_none.return_value = agent

    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="owner@example.com", method=method) is ResourceOwnershipResult.DENIED
    assert middleware._check_resource_team_ownership(path, ["team-b"], db=db, _user_email="owner@example.com", method=method) is ResourceOwnershipResult.ALLOWED


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/a2a/{A2A_AGENT_ID}"),
        ("GET", f"/a2a/{A2A_AGENT_ID}/card"),
        ("GET", f"/a2a/{A2A_AGENT_ID}/stored-card/extended"),
        ("POST", f"/a2a/{A2A_AGENT_ID}/test"),
        ("POST", f"/a2a/{A2A_AGENT_ID}/tasks/task-1/cancel"),
        ("POST", f"/a2a/{A2A_AGENT_ID}/tasks/task-1/messages"),
        ("POST", f"/admin/a2a/{A2A_AGENT_ID}/test"),
    ],
)
def test_check_resource_team_ownership_a2a_non_mutation_routes_skip_lookup(method, path):
    """Read, test and task routes enforce visibility in the service and keep their 404, so the middleware does not answer first."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="owner@example.com", method=method) is ResourceOwnershipResult.ALLOWED
    db.execute.assert_not_called()


def test_check_resource_team_ownership_a2a_without_method_checks_every_path():
    """Callers that pass no method keep the strict check on every A2A agent path."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()
    agent = MagicMock()
    agent.visibility = "team"
    agent.team_id = "team-b"
    db.execute.return_value.scalar_one_or_none.return_value = agent

    assert middleware._check_resource_team_ownership(f"/a2a/{A2A_AGENT_ID}/card", ["team-a"], db=db, _user_email="owner@example.com") is ResourceOwnershipResult.DENIED


def test_check_resource_team_ownership_a2a_agent_visibility_branches():
    """Cover public, public-only token, private, unknown visibility and missing A2A agents."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()
    path = f"/a2a/{A2A_AGENT_ID}"
    agent = MagicMock()
    agent.team_id = "team-b"
    agent.owner_email = "owner@example.com"
    db.execute.return_value.scalar_one_or_none.return_value = agent

    agent.visibility = "public"
    assert middleware._check_resource_team_ownership(path, [], db=db, _user_email="user@example.com", method="PUT") is ResourceOwnershipResult.ALLOWED

    agent.visibility = "team"
    assert middleware._check_resource_team_ownership(path, [], db=db, _user_email="owner@example.com", method="PUT") is ResourceOwnershipResult.DENIED

    agent.visibility = "private"
    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="owner@example.com", method="PUT") is ResourceOwnershipResult.ALLOWED
    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="other@example.com", method="PUT") is ResourceOwnershipResult.DENIED

    agent.visibility = "mystery"
    assert middleware._check_resource_team_ownership(path, ["team-b"], db=db, _user_email="owner@example.com", method="PUT") is ResourceOwnershipResult.DENIED

    db.execute.return_value.scalar_one_or_none.return_value = None
    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="owner@example.com", method="PUT") is ResourceOwnershipResult.NOT_FOUND


@pytest.mark.parametrize("action", ["edit", "state", "delete"])
def test_check_resource_team_ownership_admin_a2a_routes_deny_other_team(action):
    """Admin A2A mutation routes are confined to the token's teams."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()
    agent = MagicMock()
    agent.visibility = "team"
    agent.team_id = "team-b"
    db.execute.return_value.scalar_one_or_none.return_value = agent

    path = f"/admin/a2a/{A2A_AGENT_ID}/{action}"
    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="owner@example.com", method="POST") is ResourceOwnershipResult.DENIED


@pytest.mark.parametrize("path", ["/a2a/metrics", "/a2a/my-agent/invoke", "/a2a/invoke", "/a2a/fetch-card", "/a2a"])
def test_check_resource_team_ownership_a2a_non_id_paths_skip_lookup(path):
    """Name-addressed and fixed A2A routes carry no agent ID and skip the ID lookup."""
    middleware = TokenScopingMiddleware()
    db = MagicMock()

    assert middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email="user@example.com") is ResourceOwnershipResult.ALLOWED
    db.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_team", "expected_status", "reaches_route"),
    [
        ("team-a", status.HTTP_403_FORBIDDEN, False),
        ("team-b", status.HTTP_200_OK, True),
    ],
)
async def test_a2a_update_enforces_token_team_against_agent_row(token_team, expected_status, reaches_route):
    """PUT /a2a/{id} runs the real ownership path: only a token scoped to the agent's team reaches the route."""
    middleware = TokenScopingMiddleware()
    request = _make_request(f"/a2a/{A2A_AGENT_ID}")
    request.method = "PUT"
    payload = {"sub": "owner@example.com", "teams": [token_team], "scopes": {"permissions": ["a2a.update"]}}

    agent = MagicMock()
    agent.visibility = "team"
    agent.team_id = "team-b"
    agent.owner_email = "owner@example.com"
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = agent
    call_next = AsyncMock(return_value=MagicMock(status_code=status.HTTP_200_OK))

    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
        patch("mcpgateway.db.get_db", return_value=iter([db])),
    ):
        response = await middleware(request, call_next)

    assert response.status_code == expected_status
    assert call_next.called is reaches_route
    db.execute.assert_called_once()


def _make_request(path: str = "/servers/server-123") -> MagicMock:
    request = MagicMock(spec=Request)
    request.url.path = path
    request.method = "GET"
    request.headers = {"Authorization": "Bearer token"}
    request.client = MagicMock()
    request.client.host = "127.0.0.1"
    request.state = MagicMock()
    request.state._token_scoping_done = False
    return request


@pytest.mark.asyncio
async def test_team_scoped_membership_denied(monkeypatch):
    middleware = TokenScopingMiddleware()
    mock_request = _make_request()

    payload = {"sub": "user@example.com", "teams": ["team-1"], "scopes": {"permissions": ["*"]}}
    db = MagicMock()

    def _get_db():
        yield db

    monkeypatch.setattr("mcpgateway.db.get_db", _get_db)

    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=False),
    ):
        call_next = AsyncMock()
        response = await middleware(mock_request, call_next)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()


@pytest.mark.asyncio
async def test_team_scoped_resource_denied(monkeypatch):
    middleware = TokenScopingMiddleware()
    mock_request = _make_request()

    payload = {"sub": "user@example.com", "teams": ["team-1"], "scopes": {"permissions": ["*"]}}
    db = MagicMock()

    def _get_db():
        yield db

    monkeypatch.setattr("mcpgateway.db.get_db", _get_db)

    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
        patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.DENIED),
    ):
        call_next = AsyncMock()
        response = await middleware(mock_request, call_next)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "token_teams"),
    [
        ("/servers/aabbccddeeff00112233445566778899", ["team-1"]),
        ("/gateways/aabbccddeeff00112233445566778899", ["team-1"]),
        ("/servers/aabbccddeeff00112233445566778899", []),
        ("/gateways/aabbccddeeff00112233445566778899", []),
        ("/servers/aabbccdd-eeff-0011-2233-445566778899", ["team-1"]),
        ("/gateways/aabbccdd-eeff-0011-2233-445566778899", []),
        ("/v1/servers/aabbccddeeff00112233445566778899", ["team-1"]),
        ("/v1/gateways/aabbccddeeff00112233445566778899", []),
        ("/v1/virtual-servers/aabbccddeeff00112233445566778899", ["team-1"]),  # pragma: allowlist secret
        ("/v1/mcp-servers/aabbccddeeff00112233445566778899", []),
    ],
)
async def test_missing_targeted_delete_returns_404(monkeypatch, path, token_teams):
    middleware = TokenScopingMiddleware()
    request = _make_request(path)
    request.method = "DELETE"
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    payload = {"sub": "user@example.com", "teams": token_teams, "scopes": {"permissions": ["*"]}}

    monkeypatch.setattr("mcpgateway.db.get_db", lambda: iter([db]))
    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
    ):
        response = await middleware(request, AsyncMock())

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_missing_targeted_delete_under_app_root_path_returns_404(monkeypatch):
    middleware = TokenScopingMiddleware()
    request = _make_request("/forge/v1/servers/aabbccddeeff00112233445566778899")
    request.method = "DELETE"
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    payload = {"sub": "user@example.com", "teams": ["team-1"], "scopes": {"permissions": ["*"]}}

    monkeypatch.setattr("mcpgateway.middleware.token_scoping.settings.app_root_path", "/forge")
    monkeypatch.setattr("mcpgateway.db.get_db", lambda: iter([db]))
    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
    ):
        response = await middleware(request, AsyncMock())

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_targeted_delete_database_error_returns_403(monkeypatch):
    middleware = TokenScopingMiddleware()
    request = _make_request("/servers/aabbccddeeff00112233445566778899")
    request.method = "DELETE"
    db = MagicMock()
    db.execute.side_effect = RuntimeError("boom")
    payload = {"sub": "user@example.com", "teams": ["team-1"], "scopes": {"permissions": ["*"]}}

    monkeypatch.setattr("mcpgateway.db.get_db", lambda: iter([db]))
    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
    ):
        response = await middleware(request, AsyncMock())

    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "ownership_result"),
    [
        ("DELETE", "/servers/aabbccddeeff00112233445566778899", ResourceOwnershipResult.DENIED),
        ("DELETE", "/gateways/aabbccddeeff00112233445566778899", ResourceOwnershipResult.DENIED),
        ("GET", "/servers/aabbccddeeff00112233445566778899", ResourceOwnershipResult.NOT_FOUND),
        ("PUT", "/gateways/aabbccddeeff00112233445566778899", ResourceOwnershipResult.NOT_FOUND),
        ("DELETE", "/servers/aabbccddeeff00112233445566778899/sse", ResourceOwnershipResult.NOT_FOUND),
        ("DELETE", "/tools/aabbccddeeff00112233445566778899", ResourceOwnershipResult.DENIED),
    ],
)
async def test_non_targeted_or_denied_ownership_returns_403(method, path, ownership_result):
    middleware = TokenScopingMiddleware()
    request = _make_request(path)
    request.method = method
    payload = {"sub": "user@example.com", "teams": [], "scopes": {"permissions": ["*"]}}

    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
        patch.object(middleware, "_check_resource_team_ownership", return_value=ownership_result),
    ):
        response = await middleware(request, AsyncMock())

    assert response.status_code == status.HTTP_403_FORBIDDEN


class TestRuntimeMcpTransportCompensation:
    """Tests for runtime servers.use compensation for tokens with MCP method permissions.

    When the token_catalog_service generates a token with MCP method permissions
    (tools.*, resources.*, prompts.*), it auto-injects servers.use. However, tokens
    generated before this fix lack servers.use. The middleware compensates at runtime
    by implicitly granting servers.use transport access to tokens that carry MCP
    method permissions, ensuring pre-existing tokens continue to work.

    This test class verifies:
    1. Each MCP method prefix (tools., resources., prompts.) grants implicit transport access
    2. Non-MCP permissions do NOT grant implicit transport access
    3. All transport endpoints (rpc, sse, mcp, server-scoped) are covered
    4. Mixed permission lists are handled correctly
    5. Edge cases (empty, wildcard, exact servers.use) still work
    """

    @pytest.fixture
    def middleware(self):
        return TokenScopingMiddleware()

    # --- Per-prefix verification across all transport endpoints ---

    @pytest.mark.parametrize(
        "mcp_permission",
        [
            "tools.read",
            "tools.execute",
            "tools.create",
            "tools.update",
            "tools.delete",
            "resources.read",
            "resources.create",
            "resources.update",
            "resources.delete",
            "prompts.read",
            "prompts.create",
            "prompts.update",
            "prompts.delete",
        ],
    )
    @pytest.mark.parametrize(
        "method,path",
        [
            ("POST", "/rpc"),
            ("GET", "/sse"),
            ("POST", "/mcp"),
            ("GET", "/mcp"),
            ("DELETE", "/mcp"),
            ("GET", "/servers/abc123/sse"),
            ("POST", "/servers/abc123/message"),
            ("POST", "/servers/abc123/mcp"),
        ],
    )
    def test_mcp_permission_grants_implicit_transport_access(self, middleware, mcp_permission, method, path):
        """Any MCP method permission should grant implicit servers.use on all transport endpoints."""
        assert middleware._check_permission_restrictions(path, method, [mcp_permission]) is True, f"{method} {path} should be allowed with MCP permission '{mcp_permission}'"

    # --- Non-MCP permissions must NOT grant implicit transport access ---

    @pytest.mark.parametrize(
        "non_mcp_permission",
        [
            "gateways.read",
            "gateways.create",
            "servers.read",
            "servers.create",
            "servers.update",
            "servers.delete",
            "admin.user_management",
            "admin.system_config",
            "llm.read",
            "llm.invoke",
        ],
    )
    @pytest.mark.parametrize(
        "method,path",
        [
            ("POST", "/rpc"),
            ("GET", "/sse"),
            ("POST", "/mcp"),
            ("POST", "/servers/abc123/mcp"),
        ],
    )
    def test_non_mcp_permission_denied_on_transport(self, middleware, non_mcp_permission, method, path):
        """Non-MCP permissions alone must NOT grant transport access."""
        assert middleware._check_permission_restrictions(path, method, [non_mcp_permission]) is False, f"{method} {path} should be denied with only non-MCP permission '{non_mcp_permission}'"

    # --- Mixed permission lists ---

    def test_mixed_mcp_and_non_mcp_permissions_grants_access(self, middleware):
        """A permission list containing at least one MCP permission should grant transport access."""
        permissions = ["gateways.read", "servers.read", "tools.execute"]
        assert middleware._check_permission_restrictions("/rpc", "POST", permissions) is True

    def test_mixed_non_mcp_only_permissions_denied(self, middleware):
        """A permission list with multiple non-MCP permissions should still be denied."""
        permissions = ["gateways.read", "servers.read", "servers.create"]
        assert middleware._check_permission_restrictions("/rpc", "POST", permissions) is False

    # --- Explicit servers.use still works ---

    def test_explicit_servers_use_still_works(self, middleware):
        """Explicit servers.use (without MCP permissions) must still grant transport access."""
        assert middleware._check_permission_restrictions("/rpc", "POST", [Permissions.SERVERS_USE]) is True
        assert middleware._check_permission_restrictions("/mcp", "POST", [Permissions.SERVERS_USE]) is True
        assert middleware._check_permission_restrictions("/sse", "GET", [Permissions.SERVERS_USE]) is True

    # --- Wildcard and empty permissions (no compensation needed) ---

    def test_wildcard_bypasses_all_checks(self, middleware):
        """Wildcard permission should bypass all pattern checks including transport."""
        assert middleware._check_permission_restrictions("/rpc", "POST", ["*"]) is True

    def test_empty_permissions_bypasses_all_checks(self, middleware):
        """Empty permissions (defer to RBAC) should bypass pattern checks."""
        assert middleware._check_permission_restrictions("/rpc", "POST", []) is True

    # --- Compensation does NOT affect non-transport endpoints ---

    def test_mcp_permissions_do_not_affect_non_transport_endpoints(self, middleware):
        """MCP method permissions should not grant access to non-transport endpoints like POST /tools."""
        # tools.read should not grant tools.create access
        assert middleware._check_permission_restrictions("/tools", "POST", ["tools.read"]) is False
        # resources.read should not grant resources.create access
        assert middleware._check_permission_restrictions("/resources", "POST", ["resources.read"]) is False

    # --- Reproduces the original bug scenario ---

    def test_pre_fix_api_token_scenario(self, middleware):
        """Reproduce the exact scenario: API token with tools.read + tools.execute but no servers.use.

        This is the token shape generated before the auto-injection fix was deployed.
        The runtime compensation should allow it through on transport endpoints.
        """
        pre_fix_permissions = [
            "servers.create",
            "servers.read",
            "servers.update",
            "servers.delete",
            "gateways.read",
            "tools.read",
            "tools.execute",
        ]
        # Transport endpoints should now work (tools.read/execute trigger compensation)
        assert middleware._check_permission_restrictions("/rpc", "POST", pre_fix_permissions) is True
        assert middleware._check_permission_restrictions("/mcp", "POST", pre_fix_permissions) is True
        assert middleware._check_permission_restrictions("/sse", "GET", pre_fix_permissions) is True

    def test_post_fix_api_token_with_servers_use(self, middleware):
        """Tokens generated after the fix already have servers.use — should still work."""
        post_fix_permissions = [
            "servers.create",
            "servers.read",
            "servers.update",
            "servers.delete",
            "gateways.read",
            "tools.read",
            "tools.execute",
            "servers.use",
        ]
        assert middleware._check_permission_restrictions("/rpc", "POST", post_fix_permissions) is True
        assert middleware._check_permission_restrictions("/mcp", "POST", post_fix_permissions) is True
        assert middleware._check_permission_restrictions("/sse", "GET", post_fix_permissions) is True


@pytest.mark.asyncio
async def test_public_only_resource_denied():
    middleware = TokenScopingMiddleware()
    mock_request = _make_request()

    payload = {"sub": "user@example.com", "scopes": {"permissions": ["*"]}}

    with (
        patch.object(middleware, "_extract_token_scopes", return_value=payload),
        patch.object(middleware, "_check_team_membership", return_value=True),
        patch.object(middleware, "_check_resource_team_ownership", return_value=ResourceOwnershipResult.DENIED),
    ):
        call_next = AsyncMock()
        response = await middleware(mock_request, call_next)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        call_next.assert_not_called()


class TestUnifiedSearchPathScoping:
    """Regression tests: /v1/search must be reachable by validly-scoped tokens.

    /v1/search is authenticated-only at the middleware layer (it spans many entity
    types, each with its own @require_permission). Before the fix, the unmapped
    path hit the default-deny branch and any non-wildcard scoped token got 403
    before the handler ran.
    """

    def test_permission_check_allows_search_for_scoped_token(self):
        """A non-wildcard scoped token is allowed past the permission check for /search."""
        middleware = TokenScopingMiddleware()

        # /v1/search normalizes to /search; allowed regardless of the specific scope.
        assert middleware._check_permission_restrictions("/v1/search", "GET", ["tools.read"]) is True
        assert middleware._check_permission_restrictions("/search", "GET", ["tools.read"]) is True
        # Even a scope unrelated to any searchable entity is allowed here; the
        # handler's per-entity RBAC + _safe_entity_search filter results downstream.
        assert middleware._check_permission_restrictions("/search", "GET", ["admin.metrics"]) is True

    def test_admin_search_still_requires_admin_dashboard(self):
        """The allow is scoped to /search only; /admin/search keeps its admin gate."""
        middleware = TokenScopingMiddleware()

        # Unchanged: /admin/search still requires admin.dashboard, not tools.read.
        assert middleware._check_permission_restrictions("/admin/search", "GET", ["tools.read"]) is False
        assert middleware._check_permission_restrictions("/admin/search", "GET", ["admin.dashboard"]) is True

    def test_real_scoped_jwt_reaches_search_handler(self):
        """A real signed scoped JWT passes the live middleware for /v1/search (200), while an unmapped path still 403s."""
        # Third-Party
        from fastapi import FastAPI  # pylint: disable=import-outside-toplevel
        from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
        from starlette.middleware.base import BaseHTTPMiddleware  # pylint: disable=import-outside-toplevel

        # First-Party
        from tests.helpers.auth import make_test_jwt  # pylint: disable=import-outside-toplevel

        app = FastAPI()
        app.add_middleware(BaseHTTPMiddleware, dispatch=TokenScopingMiddleware())

        @app.get("/v1/search")
        def _search():  # pragma: no cover - trivial stub
            return {"ok": True}

        @app.get("/v1/other")
        def _other():  # pragma: no cover - trivial stub
            return {"ok": True}

        client = TestClient(app, raise_server_exceptions=False)
        token = make_test_jwt(email="scoped@example.com", scopes={"permissions": ["tools.read"]})
        headers = {"Authorization": f"Bearer {token}"}

        assert client.get("/v1/search", headers=headers).status_code == 200  # middleware lets it through
        assert client.get("/v1/other", headers=headers).status_code == 403  # control: default-deny still enforced


class TestUserIdKeyedTeamResolution:
    """Team resolution keys on the canonical user_id (#5890).

    Duplicates the session-token truth-table cases with user_id-keyed
    payloads: the identity passed to the DB layer comes from
    ``get_user_id(payload)``, with the e-mail argument as fallback.
    """

    @pytest.mark.asyncio
    async def test_resolve_session_teams_uses_canonical_user_id(self):
        """An explicit user_id claim wins over sub/e-mail for DB team resolution."""
        # First-Party
        from mcpgateway.auth import resolve_session_teams  # pylint: disable=import-outside-toplevel

        payload = {"user_id": "u-1", "sub": "e@x.test", "token_use": "session"}
        with patch("mcpgateway.auth._resolve_teams_from_db", new=AsyncMock(return_value=["t1"])) as spy:
            result = await resolve_session_teams(payload, "e@x.test", {"is_admin": False})

        spy.assert_awaited_once_with("u-1", {"is_admin": False})
        assert result == ["t1"]

    @pytest.mark.asyncio
    async def test_revoked_membership_fails_closed(self):
        """Revoked membership (empty DB teams) yields public-only, never admin bypass."""
        # First-Party
        from mcpgateway.auth import resolve_session_teams  # pylint: disable=import-outside-toplevel

        payload = {"user_id": "u-1", "sub": "e@x.test", "token_use": "session"}
        with patch("mcpgateway.auth._resolve_teams_from_db", new=AsyncMock(return_value=[])) as spy:
            result = await resolve_session_teams(payload, "e@x.test", {"is_admin": False})

        spy.assert_awaited_once_with("u-1", {"is_admin": False})
        assert result == []

    @pytest.mark.asyncio
    async def test_jwt_teams_intersect(self):
        """A JWT teams claim narrows the user_id-keyed DB teams to the intersection."""
        # First-Party
        from mcpgateway.auth import resolve_session_teams  # pylint: disable=import-outside-toplevel

        payload = {"user_id": "u-1", "sub": "e@x.test", "token_use": "session", "teams": ["t1"]}
        with patch("mcpgateway.auth._resolve_teams_from_db", new=AsyncMock(return_value=["t1", "t2"])) as spy:
            result = await resolve_session_teams(payload, "e@x.test", {"is_admin": False})

        spy.assert_awaited_once_with("u-1", {"is_admin": False})
        assert result == ["t1"]

    @pytest.mark.asyncio
    async def test_missing_identity_falls_back_to_email_param(self):
        """A payload without user_id/email/sub uses the e-mail argument (unchanged behavior)."""
        # First-Party
        from mcpgateway.auth import resolve_session_teams  # pylint: disable=import-outside-toplevel

        payload = {"token_use": "session"}
        with patch("mcpgateway.auth._resolve_teams_from_db", new=AsyncMock(return_value=["t1"])) as spy:
            result = await resolve_session_teams(payload, "e@x.test", {"is_admin": False})

        spy.assert_awaited_once_with("e@x.test", {"is_admin": False})
        assert result == ["t1"]
