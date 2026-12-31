# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/middleware/test_password_change_enforcement.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for PasswordChangeEnforcementMiddleware.
"""

# Standard
from unittest.mock import MagicMock, patch
from uuid import uuid4

# Third-Party
import pytest
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

# First-Party
from mcpgateway import db
from mcpgateway.config import settings
from mcpgateway.db import EmailUser, Server
from mcpgateway.middleware.password_change_enforcement import PasswordChangeEnforcementMiddleware
from tests.helpers.auth import make_test_jwt


@pytest.fixture
def app():
    """Create a test FastAPI application."""
    app = FastAPI()

    @app.get("/admin/overview")
    async def admin_overview():
        return {"message": "Admin overview"}

    @app.get("/admin/change-password-required")
    async def change_password_page():
        return {"message": "Change password page"}

    @app.get("/v1/admin/login")
    @app.get("/v1/admin/overview")
    async def v1_admin_overview():
        return {"message": "Versioned admin overview"}

    @app.post("/v1/admin/servers")
    async def v1_admin_create_server():
        return {"success": True}

    @app.get("/v1/admin/change-password-required")
    async def v1_change_password_page():
        return {"message": "Versioned change password page"}

    @app.get("/app/v1/admin/overview")
    async def prefixed_v1_admin_overview():
        return {"message": "Prefixed versioned admin overview"}

    @app.get("/v1admin")
    @app.get("/v1x/admin")
    @app.get("/administrator")
    async def administrator():
        return {"message": "Not an admin route"}

    @app.post("/auth/email/change-password")
    async def change_password():
        return {"message": "Password changed"}

    @app.get("/auth/email/logout")
    async def logout():
        return {"message": "Logged out"}

    @app.get("/mcp/tools")
    async def mcp_tools():
        return {"message": "MCP tools"}

    return app


@pytest.fixture
def middleware(app):
    """Add middleware to the test app."""
    app.add_middleware(PasswordChangeEnforcementMiddleware)
    return app


@pytest.fixture
def mock_user():
    """Create a mock EmailUser."""
    user = MagicMock(spec=EmailUser)
    user.email = "test@example.com"
    user.password_change_required = False
    return user


@pytest.mark.asyncio
async def test_middleware_allows_access_when_no_password_change_required(middleware, mock_user):
    """Test that middleware allows access when password change is not required."""

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get("/admin/overview")
            assert response.status_code == 200
            assert response.json() == {"message": "Admin overview"}


@pytest.mark.asyncio
async def test_middleware_redirects_when_password_change_required(middleware, mock_user):
    """Test that middleware redirects when password change is required."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get("/admin/overview", follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"] == "/admin/change-password-required"


@pytest.mark.asyncio
async def test_middleware_allows_exempt_paths(middleware, mock_user):
    """Test that middleware allows access to exempt paths even when password change is required."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            # Test exempt paths
            exempt_paths = [
                "/admin/change-password-required",
                "/auth/email/change-password",
                "/auth/email/logout",
            ]

            for path in exempt_paths:
                response = client.get(path) if path.startswith("/admin") else client.post(path) if "change-password" in path else client.get(path)
                assert response.status_code != 303, f"Path {path} should be exempt but got redirect"


@pytest.mark.asyncio
async def test_middleware_skips_non_admin_routes(middleware, mock_user):
    """Test that middleware does not enforce on non-admin routes."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get("/mcp/tools")
            assert response.status_code == 200
            assert response.json() == {"message": "MCP tools"}


@pytest.mark.parametrize("prefix", ["", "/v1"])
@pytest.mark.asyncio
async def test_middleware_skips_api_tokens(middleware, mock_user, prefix):
    """Test that middleware does not enforce for API tokens."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state with API token auth
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "api_token"

            response = client.get(f"{prefix}/admin/overview", follow_redirects=False)
            assert response.status_code == 200
            assert response.json() == {"message": "Versioned admin overview" if prefix else "Admin overview"}


@pytest.mark.parametrize("prefix", ["", "/v1"])
@pytest.mark.asyncio
async def test_middleware_disabled_when_feature_flag_off(middleware, mock_user, prefix):
    """Test that middleware is disabled when password_change_enforcement_enabled is False."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", False):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get(f"{prefix}/admin/overview", follow_redirects=False)
            assert response.status_code == 200
            assert response.json() == {"message": "Versioned admin overview" if prefix else "Admin overview"}


@pytest.mark.parametrize("prefix", ["", "/v1"])
@pytest.mark.asyncio
async def test_middleware_allows_unauthenticated_requests(middleware, prefix):
    """Test that middleware allows unauthenticated requests to proceed."""

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state with no user
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = None

            response = client.get(f"{prefix}/admin/overview", follow_redirects=False)
            # Should proceed to route handler (which will handle auth)
            assert response.status_code == 200


@pytest.mark.asyncio
async def test_middleware_handles_missing_auth_method(middleware, mock_user):
    """Test that middleware handles missing auth_method gracefully."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state without auth_method
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            # No auth_method set - should default to "jwt"

            response = client.get("/admin/overview", follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"] == "/admin/change-password-required"


@pytest.mark.asyncio
async def test_middleware_handles_missing_password_change_required_flag(middleware, mock_user):
    """Test that middleware handles missing password_change_required flag gracefully."""

    # Remove the password_change_required attribute
    delattr(mock_user, "password_change_required")

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get("/admin/overview")
            # Should allow access when flag is missing (defaults to False)
            assert response.status_code == 200
            assert response.json() == {"message": "Admin overview"}


@pytest.mark.asyncio
async def test_exempt_paths_constant():
    """Test that EXEMPT_PATHS constant contains expected paths."""
    expected_paths = {
        "/admin/change-password-required",
        "/admin/login",
        "/auth/email/change-password",
        "/auth/email/logout",
    }

    assert PasswordChangeEnforcementMiddleware.EXEMPT_PATHS == expected_paths


@pytest.mark.asyncio
async def test_middleware_logs_blocked_access(middleware, mock_user, caplog):
    """Test that middleware logs when blocking access."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            with caplog.at_level("INFO"):
                response = client.get("/admin/overview", follow_redirects=False)
                assert response.status_code == 303

                # Check that log message was created
                assert any("password change required" in record.message.lower() for record in caplog.records)


@pytest.mark.asyncio
async def test_middleware_logs_api_token_skip(middleware, mock_user, caplog):
    """Test that middleware logs when skipping API token enforcement."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        # Mock request state with API token
        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "api_token"

            with caplog.at_level("DEBUG"):
                response = client.get("/admin/overview")
                assert response.status_code == 200

                # Check that log message was created
                assert any("skipping password change enforcement for api token" in record.message.lower() for record in caplog.records)


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/v1/admin/overview"),
        ("post", "/v1/admin/servers"),
    ],
)
def test_middleware_redirects_versioned_admin_routes(middleware, mock_user, method, path):
    """Versioned admin routes get the same enforcement as /admin routes."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = getattr(client, method)(path, follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"] == "/v1/admin/change-password-required"


@pytest.mark.parametrize("path", ["/v1/admin/login", "/v1/admin/change-password-required"])
def test_middleware_allows_versioned_exempt_path(middleware, mock_user, path):
    """Versioned login and password pages stay reachable for flagged users."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get(path, follow_redirects=False)
            assert response.status_code == 200


@pytest.mark.parametrize("prefix", ["", "/v1"])
@pytest.mark.parametrize(
    "root_path,path,expected_root",
    [
        ("", "/admin", ""),
        ("/app", "/admin/overview", "/app"),
        ("/a?b", "/admin/overview", ""),
        ("http://evil.com", "/admin/overview", ""),
        ("//evil.com", "/admin/overview", "/evil.com"),
    ],
)
def test_admin_redirect_preserves_safe_prefixes(middleware, mock_user, monkeypatch, prefix, root_path, path, expected_root):
    """The redirect keeps the version and excludes unsafe root paths."""
    monkeypatch.setattr(settings, "password_change_enforcement_enabled", True)
    monkeypatch.setattr(settings, "app_root_path", root_path)
    mock_user.password_change_required = True
    with patch.object(Request, "state", create=True) as mock_state:
        mock_state.user = mock_user
        mock_state.auth_method = "jwt"
        response = TestClient(middleware).get(f"{expected_root}{prefix}{path}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"{expected_root}{prefix}/admin/change-password-required"
    assert not response.headers["location"].startswith("//")


@pytest.mark.parametrize("prefix", ["", "/v1"])
def test_mounted_admin_redirect_preserves_root_and_version(middleware, mock_user, prefix):
    """The ASGI mount takes precedence over the configured root for both admin routes."""

    parent = FastAPI()
    parent.mount("/app", middleware)
    mock_user.password_change_required = True

    @parent.middleware("http")
    async def authenticate(request, call_next):
        request.state.user = mock_user
        request.state.auth_method = "jwt"
        return await call_next(request)

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True), patch("mcpgateway.config.settings.app_root_path", "/other"):
        client = TestClient(parent)
        response = client.get(f"/app{prefix}/admin/overview", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == f"/app{prefix}/admin/change-password-required"
        assert client.get(response.headers["location"], follow_redirects=False).status_code == 200


@pytest.mark.parametrize("path", ["/administrator", "/v1admin", "/v1x/admin"])
def test_middleware_matches_admin_on_segment_boundary(middleware, mock_user, path):
    """A path that only shares the /admin text prefix is not an admin route."""

    mock_user.password_change_required = True

    with patch("mcpgateway.config.settings.password_change_enforcement_enabled", True):
        client = TestClient(middleware)

        with patch.object(Request, "state", create=True) as mock_state:
            mock_state.user = mock_user
            mock_state.auth_method = "jwt"

            response = client.get(path, follow_redirects=False)
            assert response.status_code == 200


@pytest.mark.usefixtures("app_with_temp_db")
@pytest.mark.parametrize("admin_path", ["/admin", "/v1/admin"])
@pytest.mark.parametrize("transport", ["cookie", "bearer"])
def test_flagged_session_blocks_server_access(main_app_with_admin_api, monkeypatch, admin_path, transport):
    """The application redirects flagged sessions before a server write and serves the password form."""
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "email_auth_enabled", True)
    monkeypatch.setattr(settings, "password_change_enforcement_enabled", True)
    monkeypatch.setattr(settings, "app_root_path", "")
    monkeypatch.setattr("mcpgateway.auth.SessionLocal", db.SessionLocal)

    with db.SessionLocal() as session:
        user = EmailUser(email=f"flagged-{uuid4().hex}@example.com", password_hash="unused", is_admin=True, is_active=True, password_change_required=True)
        session.add(user)
        session.commit()
        token = make_test_jwt(user.email, user_id=user.id, is_admin=True, token_use="session")
        assert session.query(Server).count() == 0

    client = TestClient(main_app_with_admin_api, follow_redirects=False)
    if transport == "cookie":
        client.cookies.set("jwt_token", token)
    else:
        client.headers["Authorization"] = f"Bearer {token}"

    servers = f"{admin_path}/servers"
    password_page = f"{admin_path}/change-password-required"
    for method in ("GET", "POST"):
        data = {"name": "blocked-server"} if method == "POST" else None
        response = client.request(method, servers, data=data)
        assert response.status_code == 303
        assert response.headers["location"] == password_page

    with db.SessionLocal() as session:
        assert session.query(Server).count() == 0

    page = client.get(password_page)
    assert page.status_code == 200
    assert 'id="password-change-form"' in page.text
