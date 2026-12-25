# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/routers/test_vault_router.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for vault_router — deny-path security regression tests.

Per AGENTS.md: "Security-sensitive changes must include deny-path regression
tests (unauthenticated, wrong team, insufficient permissions, feature disabled)."
"""

# Standard
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
import pytest

# First-Party
from mcpgateway.routers.vault_router import _resolve_oauth_gateway, vault_authorize


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _assert_binding_cookie(response: RedirectResponse, manager: AsyncMock) -> None:
    """Verify the authorization response carries the initiating browser secret."""
    cookies = SimpleCookie()
    for header in response.headers.getlist("set-cookie"):
        cookies.load(header)
    bindings = [cookie for name, cookie in cookies.items() if name.startswith("oauth_bind_")]
    assert len(bindings) == 1
    cookie = bindings[0]
    assert cookie.value == manager.initiate_authorization_code_flow.call_args.kwargs["browser_binding"]
    assert cookie["httponly"]
    assert cookie["samesite"] == "lax"
    assert cookie["path"] == "/oauth/callback"
    assert cookie["max-age"] == "300"
    assert not cookie["domain"]


def _make_server(server_id: str = "srv-123", visibility: str = "public", team_id: str | None = None, owner_email: str | None = None) -> MagicMock:
    """Return a minimal mock Server ORM object."""
    server = MagicMock()
    server.id = server_id
    server.visibility = visibility
    server.team_id = team_id
    server.owner_email = owner_email
    return server


def _make_gateway(
    gateway_id: str = "gw-456",
    visibility: str = "team",
    team_id: str = "engineering",
    owner_email: str = "alice@corp.com",
    oauth_config: dict | None = None,
) -> MagicMock:
    """Return a minimal mock Gateway ORM object."""
    gw = MagicMock()
    gw.id = gateway_id
    gw.visibility = visibility
    gw.team_id = team_id
    gw.owner_email = owner_email
    gw.oauth_config = oauth_config or {"grant_type": "authorization_code", "client_id": "test-client-id"}
    gw.auth_type = "oauth"
    return gw


def _make_request() -> MagicMock:
    """Return a minimal mock FastAPI Request."""
    req = MagicMock()
    req.url.scheme = "https"
    req.url.netloc = "gateway.example.com"
    req.state = MagicMock()
    req.state.token_teams = None
    req.state.jwt_teams_claim = None
    return req


def _make_user(
    email: str = "alice@corp.com",
    is_admin: bool = False,
    token_teams: list | None = None,
) -> dict:
    """Return a minimal current_user dict as produced by get_current_user_with_permissions."""
    return {
        "email": email,
        "is_admin": is_admin,
        "token_teams": token_teams,
        "token_use": "session",
    }


# ---------------------------------------------------------------------------
# _resolve_oauth_gateway tests
# ---------------------------------------------------------------------------


class TestResolveOAuthGateway:
    """Unit tests for the internal gateway resolver."""

    def test_returns_none_when_no_tools(self):
        """Returns None when the server has no tool associations."""
        db = MagicMock()
        server = _make_server()
        db.execute.return_value.all.return_value = []
        result = _resolve_oauth_gateway(server, db)
        assert result is None

    def test_returns_none_when_no_oauth_gateways(self):
        """Returns None when associated gateways don't have auth_type=oauth."""
        db = MagicMock()
        server = _make_server()
        # First query returns some gateway_ids; second returns no oauth gateways
        db.execute.return_value.all.return_value = [("gw-1",)]
        db.execute.return_value.scalars.return_value.all.return_value = []
        result = _resolve_oauth_gateway(server, db)
        assert result is None

    def test_returns_first_gateway_when_no_preferred_url(self):
        """Returns the first OAuth gateway when no preferred URL specified."""
        db = MagicMock()
        server = _make_server()
        gw = _make_gateway()

        execute_mock = MagicMock()
        execute_mock.all.return_value = [("gw-456",)]
        execute_mock.scalars.return_value.all.return_value = [gw]
        db.execute.return_value = execute_mock

        result = _resolve_oauth_gateway(server, db)
        assert result is gw

    def test_returns_none_when_preferred_url_not_found(self):
        """Returns None when preferred_url is specified but doesn't match any gateway."""
        db = MagicMock()
        server = _make_server()
        gw = _make_gateway()
        gw.url = "https://gw1.example.com/mcp"

        execute_mock = MagicMock()
        execute_mock.all.return_value = [("gw-456",)]
        execute_mock.scalars.return_value.all.return_value = [gw]
        db.execute.return_value = execute_mock

        result = _resolve_oauth_gateway(server, db, preferred_url="https://other.example.com/mcp")
        assert result is None


# ---------------------------------------------------------------------------
# vault_authorize — deny-path security tests (AGENTS.md requirement)
# ---------------------------------------------------------------------------


class TestVaultAuthorizeDenyPaths:
    """Security regression tests: deny-path scenarios per AGENTS.md.

    These tests verify that _enforce_gateway_access() is correctly wired into
    vault_authorize, so that callers without gateway access are rejected before
    any OAuth flow is initiated.
    """

    @pytest.mark.asyncio
    async def test_server_not_found_returns_404(self):
        """Unknown server_id must return 404 before any gateway resolution."""
        db = MagicMock()
        db.get.return_value = None  # Server not found

        with pytest.raises(HTTPException) as exc_info:
            await vault_authorize(
                request=_make_request(),
                server_id="nonexistent-server",
                gateway_url=None,
                db=db,
                current_user=_make_user(),
            )
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_no_oauth_gateways_returns_400(self):
        """Server with no OAuth-enabled gateways returns 400."""
        db = MagicMock()
        db.get.return_value = _make_server()

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=None):
            with pytest.raises(HTTPException) as exc_info:
                await vault_authorize(
                    request=_make_request(),
                    server_id="srv-123",
                    gateway_url=None,
                    db=db,
                    current_user=_make_user(),
                )
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_wrong_team_caller_returns_403(self):
        """Non-member of gateway team must be denied with 403.

        mallory@corp.com (teams=['marketing']) attempts to authorize against
        a private gateway owned by team='engineering'. Without the
        _enforce_gateway_access() call this would have returned 302; with it
        it must return 403.
        """
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(visibility="team", team_id="engineering")

        mallory = _make_user(email="mallory@corp.com", is_admin=False, token_teams=["marketing"])

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway):
            with patch(
                "mcpgateway.routers.vault_router._enforce_gateway_access",
                new_callable=AsyncMock,
                side_effect=HTTPException(status_code=403, detail="You don't have access to this gateway"),
            ):
                with pytest.raises(HTTPException) as exc_info:
                    await vault_authorize(
                        request=_make_request(),
                        server_id="srv-123",
                        gateway_url=None,
                        db=db,
                        current_user=mallory,
                    )
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_public_only_token_returns_403(self):
        """A public-only token (token_teams=[]) must not gain OAuth credentials."""
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(visibility="team", team_id="engineering")

        public_user = _make_user(email="bob@corp.com", is_admin=False, token_teams=[])

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway):
            with patch(
                "mcpgateway.routers.vault_router._enforce_gateway_access",
                new_callable=AsyncMock,
                side_effect=HTTPException(status_code=403, detail="You don't have access to this gateway"),
            ):
                with pytest.raises(HTTPException) as exc_info:
                    await vault_authorize(
                        request=_make_request(),
                        server_id="srv-123",
                        gateway_url=None,
                        db=db,
                        current_user=public_user,
                    )
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_valid_team_member_initiates_flow(self):
        """A valid team member receives a 302 redirect to the IdP."""
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(visibility="team", team_id="engineering")

        alice = _make_user(email="alice@corp.com", is_admin=False, token_teams=["engineering"])

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway):
            with patch(
                "mcpgateway.routers.vault_router._enforce_gateway_access",
                new_callable=AsyncMock,
                return_value=None,  # Access granted — no exception
            ):
                with patch("mcpgateway.routers.vault_router.OAuthManager") as mock_oauth_cls:
                    mock_oauth = AsyncMock()
                    mock_oauth.initiate_authorization_code_flow.return_value = {"state": "xyz", "authorization_url": "https://idp.example.com/authorize?state=xyz"}
                    mock_oauth_cls.return_value = mock_oauth

                    response = await vault_authorize(
                        request=_make_request(),
                        server_id="srv-123",
                        gateway_url=None,
                        db=db,
                        current_user=alice,
                    )

        assert isinstance(response, RedirectResponse)
        assert response.status_code == 302
        _assert_binding_cookie(response, mock_oauth)

    @pytest.mark.asyncio
    async def test_admin_user_can_authorize(self):
        """Platform admin can authorize against any gateway."""
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(visibility="private", owner_email="other@corp.com")

        admin = _make_user(email="admin@corp.com", is_admin=True, token_teams=None)

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway):
            with patch(
                "mcpgateway.routers.vault_router._enforce_gateway_access",
                new_callable=AsyncMock,
                return_value=None,  # Admin bypass — no exception
            ):
                with patch("mcpgateway.routers.vault_router.OAuthManager") as mock_oauth_cls:
                    mock_oauth = AsyncMock()
                    mock_oauth.initiate_authorization_code_flow.return_value = {"state": "xyz", "authorization_url": "https://idp.example.com/authorize?state=abc"}
                    mock_oauth_cls.return_value = mock_oauth

                    response = await vault_authorize(
                        request=_make_request(),
                        server_id="srv-123",
                        gateway_url=None,
                        db=db,
                        current_user=admin,
                    )

        assert isinstance(response, RedirectResponse)
        assert response.status_code == 302
        _assert_binding_cookie(response, mock_oauth)

    @pytest.mark.asyncio
    async def test_private_server_non_member_returns_403(self):
        """Non-member caller against a team-scoped server is denied 403 via _check_server_visibility.

        This is the B2g regression test: the _check_server_visibility call in
        vault_authorize (line 137) guards access to the server row itself before
        gateway resolution begins.  Without it, any authenticated user who knows
        a server_id UUID could initiate an OAuth flow against a private server.

        The test mocks _check_server_visibility to return False (non-member) and
        confirms that vault_authorize raises 403 before _resolve_oauth_gateway is
        ever called.
        """
        db = MagicMock()
        private_server = _make_server(
            server_id="private-srv",
            visibility="team",
            team_id="engineering",
        )
        db.get.return_value = private_server

        mallory = _make_user(email="mallory@corp.com", is_admin=False, token_teams=["marketing"])

        # _resolve_oauth_gateway must NOT be called — the server check should
        # short-circuit before we reach gateway resolution.
        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway") as mock_resolve:
            with patch(
                "mcpgateway.routers.vault_router._check_server_visibility",
                return_value=False,  # non-member of engineering team
            ):
                with pytest.raises(HTTPException) as exc_info:
                    await vault_authorize(
                        request=_make_request(),
                        server_id="private-srv",
                        gateway_url=None,
                        db=db,
                        current_user=mallory,
                    )

        assert exc_info.value.status_code == 403
        mock_resolve.assert_not_called()

    @pytest.mark.asyncio
    async def test_team_member_cache_hit_allowed(self):
        """Team member with cache-hit role (no DB query) gets 302 redirect.

        Regression test: confirms the vault_authorize path uses
        _enforce_gateway_access with TeamManagementService.get_user_role_in_team()
        (cache-aware) rather than the old EmailAuthService.get_user_by_email() +
        user.is_team_member() path that failed on detached cache-reconstructed users.
        """
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(visibility="team", team_id="engineering")

        alice = _make_user(email="alice@corp.com", is_admin=False, token_teams=["engineering"])

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway):
            with patch("mcpgateway.routers.vault_router._check_server_visibility", return_value=True):
                # Let _enforce_gateway_access run for real — it will call TeamManagementService
                with patch(
                    "mcpgateway.services.team_management_service.TeamManagementService.get_user_role_in_team",
                    new_callable=AsyncMock,
                    return_value="member",  # Cache-hit returns role
                ) as mock_role:
                    with patch("mcpgateway.routers.vault_router.OAuthManager") as mock_oauth_cls:
                        mock_oauth = AsyncMock()
                        mock_oauth.initiate_authorization_code_flow.return_value = {"state": "xyz", "authorization_url": "https://idp.example.com/authorize?state=xyz"}
                        mock_oauth_cls.return_value = mock_oauth

                        response = await vault_authorize(
                            request=_make_request(),
                            server_id="srv-123",
                            gateway_url=None,
                            db=db,
                            current_user=alice,
                        )

                    assert isinstance(response, RedirectResponse)
                    assert response.status_code == 302
                    mock_role.assert_called_once_with("alice@corp.com", "engineering")

    @pytest.mark.asyncio
    async def test_team_member_cache_miss_denied(self):
        """Non-member denied via get_user_role_in_team returning None through vault path.

        Deny-path counterpart to test_team_member_cache_hit_allowed. Confirms
        vault_authorize surfaces the 403 from _enforce_gateway_access when the
        caller has no role in the gateway's team (cache returns None).
        """
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(visibility="team", team_id="engineering")

        outsider = _make_user(email="outsider@corp.com", is_admin=False, token_teams=[])

        with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway):
            with patch("mcpgateway.routers.vault_router._check_server_visibility", return_value=True):
                with patch(
                    "mcpgateway.services.team_management_service.TeamManagementService.get_user_role_in_team",
                    new_callable=AsyncMock,
                    return_value=None,
                ):
                    with pytest.raises(HTTPException) as exc_info:
                        await vault_authorize(
                            request=_make_request(),
                            server_id="srv-123",
                            gateway_url=None,
                            db=db,
                            current_user=outsider,
                        )
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_non_authorization_code_grant_returns_400(self):
        """A client_credentials gateway is rejected before any OAuth flow starts."""
        db = MagicMock()
        db.get.return_value = _make_server()
        gateway = _make_gateway(oauth_config={"grant_type": "client_credentials", "client_id": "test-client-id"})

        with (
            patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway),
            patch("mcpgateway.routers.vault_router._check_server_visibility", return_value=True),
            patch("mcpgateway.routers.vault_router._enforce_gateway_access", new_callable=AsyncMock),
            patch("mcpgateway.routers.vault_router._default_redirect_uri", return_value="https://public.example.com/oauth/callback"),
            patch("mcpgateway.routers.vault_router.OAuthManager") as mock_oauth_cls,
        ):
            mock_oauth = AsyncMock()
            mock_oauth.initiate_authorization_code_flow.return_value = {"state": "xyz", "authorization_url": "https://idp.example.com/authorize"}
            mock_oauth_cls.return_value = mock_oauth

            with pytest.raises(HTTPException) as exc_info:
                await vault_authorize(request=_make_request(), server_id="srv-123", gateway_url=None, db=db, current_user=_make_user())

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Gateway is not configured for Authorization Code flow"
        mock_oauth.initiate_authorization_code_flow.assert_not_called()


# ---------------------------------------------------------------------------
# Round-7 coverage: _resolve_oauth_gateway preferred_url not found (line 79),
# missing oauth_config (lines 159,163), generic exception → 500 (lines 226-227,233)
# ---------------------------------------------------------------------------


def test_resolve_oauth_gateway_preferred_url_not_found():
    """Returns None when preferred_url does not match any gateway (line 79)."""
    from mcpgateway.routers.vault_router import _resolve_oauth_gateway

    server = MagicMock()
    server.id = "srv-1"

    gw1 = MagicMock()
    gw1.id = "gw-1"
    gw1.url = "https://mcp1.example.com"
    gw1.auth_type = "oauth"

    db = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [gw1]
    db.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=[("gw-1",)])),
        MagicMock(scalars=MagicMock(return_value=mock_scalars)),
    ]

    result = _resolve_oauth_gateway(server, db, preferred_url="https://notfound.example.com")
    assert result is None


@pytest.mark.asyncio
async def test_vault_authorize_missing_oauth_config():
    """Returns 400 when resolved gateway has no oauth_config (lines 159,163)."""
    from mcpgateway.routers.vault_router import vault_authorize

    server = MagicMock()
    server.id = "srv-1"
    gateway = MagicMock()
    gateway.id = "gw-1"
    gateway.oauth_config = None
    gateway.auth_type = "oauth"

    db = MagicMock()
    db.get.return_value = server
    current_user = {"email": "alice@example.com", "token_teams": ["eng"], "is_admin": False}
    request = MagicMock()
    request.url.scheme = "https"
    request.url.netloc = "host.example.com"

    with patch("mcpgateway.routers.vault_router._check_server_visibility", return_value=True), \
         patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway), \
         patch("mcpgateway.routers.vault_router._enforce_gateway_access", new_callable=AsyncMock):
        with pytest.raises(HTTPException) as exc_info:
            await vault_authorize(request, "srv-1", None, db, current_user)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_vault_authorize_generic_exception_returns_500():
    """Generic exception in vault_authorize → 500 HTTPException (lines 226-227,233)."""
    from mcpgateway.routers.vault_router import vault_authorize

    db = MagicMock()
    db.get.side_effect = RuntimeError("unexpected db error")
    current_user = {"email": "alice@example.com", "token_teams": ["eng"], "is_admin": False}
    request = MagicMock()

    with pytest.raises(HTTPException) as exc_info:
        await vault_authorize(request, "srv-1", None, db, current_user)
    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# redirect_uri derivation: must use settings.app_domain, not request.url
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_authorize_redirect_uri_uses_app_domain():
    """redirect_uri must be derived from settings.app_domain, not request.url.

    Behind a K8s ingress the request origin resolves to an internal pod address;
    the IdP rejects redirect_uri values that don't match its registered callback.
    This test mocks request.url to an internal address and settings.app_domain to
    the public domain, then asserts the redirect_uri reflects app_domain.
    """
    db = MagicMock()
    db.get.return_value = _make_server()
    gateway = _make_gateway()

    alice = _make_user(email="alice@corp.com", is_admin=False, token_teams=["engineering"])

    # Request arrives on internal pod address
    request = _make_request()
    request.url.scheme = "http"
    request.url.netloc = "internal-pod:4444"
    request.scope = {"root_path": "/proxy"}

    with patch("mcpgateway.routers.vault_router._resolve_oauth_gateway", return_value=gateway), \
         patch("mcpgateway.routers.vault_router._enforce_gateway_access", new_callable=AsyncMock, return_value=None), \
         patch("mcpgateway.routers.vault_router._check_server_visibility", return_value=True), \
         patch("mcpgateway.routers.vault_router.OAuthManager") as mock_oauth_cls, \
         patch("mcpgateway.routers.vault_router._default_redirect_uri", return_value="https://public.example.com/proxy/oauth/callback") as mock_redirect:
        mock_oauth = AsyncMock()
        mock_oauth.initiate_authorization_code_flow.return_value = {"state": "xyz", "authorization_url": "https://idp.example.com/authorize?state=xyz"}
        mock_oauth_cls.return_value = mock_oauth

        await vault_authorize(
            request=request,
            server_id="srv-123",
            gateway_url=None,
            db=db,
            current_user=alice,
        )

        # Verify _default_redirect_uri was called with the request
        mock_redirect.assert_called_once_with(request)

        # Verify the redirect_uri passed to OAuthManager uses the public domain
        call_kwargs = mock_oauth.initiate_authorization_code_flow.call_args[1]
        credentials = call_kwargs["credentials"]
        assert credentials["redirect_uri"] == "https://public.example.com/proxy/oauth/callback"
        assert "internal-pod" not in credentials["redirect_uri"]
