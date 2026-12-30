# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/admin/test_admin_a2a_plugin_bindings.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for the A2A agent plugin binding admin UI endpoints.

Tests exercise the admin handlers directly (no TestClient), mocking only
`get_plugin_service()` and template rendering. Database operations use a
real in-memory SQLite session so the full service+DB stack is exercised.

Tests cover:
    - GET /a2a/plugin-bindings/partial: renders HTML, error state
    - POST /a2a/plugin-bindings: create binding from form data, validation
    - POST /a2a/plugin-bindings/{binding_id}/delete: delete, not found, forbidden
"""

# Standard
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.admin import (
    _can_show_a2a_bindings,
    admin_create_a2a_plugin_binding,
    admin_delete_a2a_plugin_binding,
    admin_ui,
    enforce_admin_csrf,
    get_db,
    get_jwt_token,
    get_a2a_plugin_bindings_partial,
)
from mcpgateway.config import settings
from mcpgateway.db import A2AAgent, Base, EmailTeam, Role, UserRole
from mcpgateway.middleware.csrf_middleware import CSRFMiddleware
from mcpgateway.services.a2a_agent_plugin_binding_service import (
    A2AAgentPluginBindingService,
)
from mcpgateway.services.permission_service import PermissionService
from mcpgateway.utils.verify_credentials import get_request_cookie_token

# Local
from tests.utils.rbac_mocks import patch_rbac_decorators, restore_rbac_decorators


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def user_ctx(db_session):
    return {
        "email": "admin@example.com",
        "full_name": "Admin User",
        "is_admin": True,
        "token_teams": None,
        "db": db_session,
        "permissions": ["admin.plugins"],
    }


@pytest.fixture
def mock_request():
    """Mock FastAPI Request with a TemplateResponse spy."""

    def _template_response(request, name, context):
        return MagicMock(
            status_code=200,
            template_name=name,
            context=context,
            headers={},
            body=b"",
        )

    req = MagicMock()
    req.headers = {}
    req.app.state.templates.TemplateResponse = _template_response
    req.app.state.plugin_service = MagicMock()
    req.app.state.plugin_service.get_all_plugins.return_value = []
    return req


@pytest.fixture(autouse=True)
def _patch_get_plugin_service():
    """Patch get_plugin_service() to return a predictable mock."""
    mock_svc = MagicMock()
    mock_svc.get_all_plugins.return_value = [{"name": "OutputLengthGuardPlugin"}, {"name": None}, {"name": "x" * 65}]
    with patch("mcpgateway.admin.get_plugin_service", return_value=mock_svc):
        yield


@pytest.fixture
def scoped_bindings(db_session, monkeypatch):
    """Provide one binding role across a multi-team token scope."""
    email = "binding-user@example.com"
    monkeypatch.setattr("mcpgateway.middleware.rbac.PermissionService", PermissionService)
    role = Role(name="binding-role", scope="team", permissions=["admin.plugins", "admin.dashboard"], created_by=email)
    db_session.add(role)
    db_session.flush()
    db_session.add(UserRole(user_email=email, role_id=role.id, scope="team", scope_id="team-a", granted_by=email))
    for team_id in ("team-a", "team-b", "team-c"):
        db_session.add(EmailTeam(id=team_id, name=team_id, slug=team_id, created_by=email))
    for team_id, name, visibility, owner in (
        ("team-a", "visible-agent", "team", email),
        ("team-a", "private-agent", "private", "other@example.com"),
        ("team-a", "duplicate-agent", "public", email),
        ("team-a", "duplicate-agent", "private", "other@example.com"),
        ("team-b", "ungranted-agent", "public", email),
        ("team-c", "foreign-agent", "public", email),
    ):
        db_session.add(A2AAgent(name=name, team_id=team_id, endpoint_url="http://localhost:9999", visibility=visibility, owner_email=owner))
    db_session.flush()

    service = A2AAgentPluginBindingService()
    bindings = {
        name: service.upsert_binding(db_session, team_id, name, "OutputLengthGuardPlugin", "enforce", 50, {"internal": "fixture"}, None, email).id
        for team_id, name in (
            ("team-a", "visible-agent"),
            ("team-a", "private-agent"),
            ("team-a", "stale-agent"),
            ("team-a", "duplicate-agent"),
            ("team-a", "*"),
            ("team-b", "ungranted-agent"),
            ("team-c", "foreign-agent"),
        )
    }
    db_session.commit()
    return {"email": email, "is_admin": False, "token_teams": ["team-a", "team-b"], "token_use": "api"}, bindings


def _assert_scoped_binding_view(response, names):
    """Check that the template receives only authorized display data."""
    assert response.status_code == 200
    assert {row["agent_name"] for row in response.context["bindings"]} == names
    assert all("config" not in row for row in response.context["bindings"])
    assert [team.id for team in response.context["teams"]] == ["team-a"]
    assert response.context["agent_choices"] == [("team-a", "visible-agent")]
    assert response.context["plugin_ids"] == ["OutputLengthGuardPlugin"]


@pytest.mark.parametrize("cookie_header", ["jwt_token=selected", "access_token=selected", 'jwt_token=" "; access_token=selected', "jwt_token=; access_token=selected"])
@pytest.mark.parametrize("csrf_exempt_paths", [[], ["/admin"]])
def test_scoped_browser_binding_form_uses_bound_csrf(db_session, scoped_bindings, monkeypatch, cookie_header, csrf_exempt_paths):
    """Use the verified cookie JWT for dashboard and binding form requests."""
    user, _ = scoped_bindings
    email = user["email"]
    subject = "3f9c9b8e-8a3a-4a4a-9d3c-1b2c3d4e5f60"
    payloads = {
        "selected": {"sub": subject, "jti": "selected-jti", "teams": ["team-a"], "token_use": "api"},
        "other": {"sub": subject, "jti": "other-jti", "teams": ["team-a"], "token_use": "api"},
        "unbound": {"sub": subject, "teams": ["team-a"], "token_use": "api"},
        "mismatched-cache": {"sub": subject, "jti": "mismatch-jti", "teams": ["team-a"], "token_use": "api"},
    }

    async def authenticate(request: Request, token: str):
        request.state._jwt_verified_payload = ("other" if token == "mismatched-cache" else token, payloads[token])
        request.state.token_teams = ["team-a"]
        request.state.token_use = "api"
        request.state.auth_method = "api_token"
        return SimpleNamespace(email=email, user_id=email, full_name="Binding User", is_admin=False)

    auth = AsyncMock(side_effect=authenticate)
    resolver = MagicMock(return_value=email)
    monkeypatch.setattr("mcpgateway.auth.validate_token_user", auth)
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", resolver)
    monkeypatch.setattr("mcpgateway.middleware.csrf_middleware.verify_jwt_token_cached", AsyncMock(side_effect=lambda token, _request: payloads[token]))
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "csrf_enabled", True)
    monkeypatch.setattr(settings, "csrf_check_referer", True)
    monkeypatch.setattr(settings, "csrf_exempt_paths", csrf_exempt_paths)
    monkeypatch.setattr(settings, "csrf_cookie_name", "configured_api_csrf")
    monkeypatch.setattr(settings, "app_domain", "https://testserver")
    monkeypatch.setattr(settings, "mcp_client_auth_enabled", True)
    monkeypatch.setattr(settings, "mcpgateway_a2a_enabled", True)

    app = FastAPI()
    app.add_middleware(CSRFMiddleware)

    @app.middleware("http")
    async def verify_admin_form_credentials(request, call_next):
        cookie_token = get_request_cookie_token(request)
        if request.method == "POST" and cookie_token in payloads:
            await authenticate(request, cookie_token)
        return await call_next(request)

    admin_path = "/admin" if csrf_exempt_paths else "/v1/admin"
    path = f"{admin_path}/a2a/plugin-bindings"
    app.add_api_route(f"{admin_path}/", admin_ui, methods=["GET"])
    app.add_api_route(path, admin_create_a2a_plugin_binding, methods=["POST"], dependencies=[Depends(enforce_admin_csrf)])
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_jwt_token] = lambda: ""
    app.state.templates = SimpleNamespace(TemplateResponse=lambda *_args: HTMLResponse("Admin UI"))

    headers = {"Accept": "text/html", "Origin": "https://testserver", "Cookie": cookie_header}
    form = {"team_id": "team-a", "agent_name": "visible-agent", "plugin_id": "OutputLengthGuardPlugin", "priority": "71"}
    with TestClient(app, base_url="https://testserver") as client:
        dashboard = client.get(f"{admin_path}/", headers=headers)
        assert dashboard.status_code == 200
        assert "jwt_token" not in dashboard.cookies and "access_token" not in dashboard.cookies
        csrf = dashboard.cookies["mcpgateway_csrf_token"]
        assert auth.await_args.args[1] == "selected"

        assert client.post(path, headers=headers, data=form).status_code == 403
        csrf_cookie = f"mcpgateway_csrf_token={csrf}"
        csrf_headers = dict(headers, Cookie=f"{cookie_header}; {csrf_cookie}", **{"X-CSRF-Token": csrf})
        assert client.post(path, headers=dict(csrf_headers, **{"X-CSRF-Token": "mismatch"}), data=form).status_code == 403
        assert client.post(path, headers=dict(csrf_headers, Cookie=f"jwt_token=other; {csrf_cookie}"), data=form).status_code == 403
        assert client.post(path, headers=dict(csrf_headers, Cookie=f"jwt_token=unbound; {csrf_cookie}"), data=form).status_code == 403
        assert client.post(path, headers=csrf_headers, data=form).status_code == 200

        assert "mcpgateway_csrf_token" not in client.get(f"{admin_path}/", headers=dict(headers, Cookie="jwt_token=unbound")).cookies
        assert "mcpgateway_csrf_token" not in client.get(f"{admin_path}/", headers=dict(headers, Cookie="jwt_token=mismatched-cache")).cookies
        bearer = client.get(f"{admin_path}/", headers=dict(headers, Authorization="Bearer other"))
        assert bearer.status_code == 200
        assert auth.await_args.args[1] == "other"
        assert "mcpgateway_csrf_token" not in bearer.cookies
    resolver.assert_called_with(subject)


class TestA2APluginBindingsAdmin:
    @pytest.fixture(autouse=True)
    def setup_rbac_mocks(self):
        originals = patch_rbac_decorators()
        yield
        restore_rbac_decorators(originals)

    # ------------------------------------------------------------------
    # GET /a2a/plugin-bindings/partial
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_partial_renders(self, mock_request, user_ctx, db_session):
        response = await get_a2a_plugin_bindings_partial(
            request=mock_request,
            team_id=None,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 200
        assert response.template_name == "a2a_agent_plugin_bindings_partial.html"
        assert "bindings" in response.context
        assert response.context["bindings"] == []

    @pytest.mark.asyncio
    async def test_partial_with_team_filter(self, mock_request, user_ctx, db_session):
        svc = A2AAgentPluginBindingService()
        svc.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={"enabled": True},
            on_error=None,
            caller_email="admin@example.com",
        )
        svc.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_y",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )

        response = await get_a2a_plugin_bindings_partial(
            request=mock_request,
            team_id="team-a",
            db=db_session,
            user=user_ctx,
        )
        bindings = response.context["bindings"]
        assert len(bindings) == 1
        assert bindings[0]["team_id"] == "team-a"
        assert bindings[0]["agent_name"] == "agent_x"
        assert "config" not in bindings[0]

    @pytest.mark.asyncio
    async def test_partial_agent_names(self, mock_request, user_ctx, db_session):
        # First-Party
        from mcpgateway.db import A2AAgent

        # Seed some A2A agents
        for name in ("alpha-agent", "beta-agent"):
            agent = A2AAgent(
                name=name,
                team_id="team-a",
                agent_type="sdk",
                endpoint_url="http://localhost:9999",
                enabled=True,
                visibility="public",
            )
            db_session.add(agent)
        db_session.commit()

        response = await get_a2a_plugin_bindings_partial(
            request=mock_request,
            team_id=None,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 200
        assert "agent_names" in response.context
        agent_names = list(response.context["agent_names"])
        assert "alpha-agent" in agent_names
        assert "beta-agent" in agent_names

    # ------------------------------------------------------------------
    # POST /a2a/plugin-bindings — create
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_create_success(self, mock_request, user_ctx, db_session):
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": "50",
                "on_error": "",
                "config": '{"enabled": true}',
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 200
        assert response.template_name == "a2a_agent_plugin_bindings_partial.html"

        # Verify it was persisted
        svc = A2AAgentPluginBindingService()
        bindings, total = svc.list_bindings(db_session)
        assert total == 1
        assert len(bindings) == 1
        assert bindings[0].agent_name == "agent_x"

    @pytest.mark.asyncio
    async def test_create_validation_missing_fields(self, mock_request, user_ctx, db_session):
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "",
                "agent_name": "agent_x",
                "plugin_id": "",
                "mode": "enforce",
                "priority": "50",
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "required" in body

    @pytest.mark.asyncio
    async def test_create_invalid_json_config(self, mock_request, user_ctx, db_session):
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": "50",
                "on_error": "",
                "config": "{invalid json}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400

        # Bad JSON should not create a binding
        svc = A2AAgentPluginBindingService()
        bindings, total = svc.list_bindings(db_session)
        assert total == 0

    @pytest.mark.asyncio
    async def test_create_invalid_priority(self, mock_request, user_ctx, db_session):
        """Non-integer priority returns 400."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": "not-a-number",
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Invalid priority" in body

    @pytest.mark.asyncio
    async def test_create_invalid_mode(self, mock_request, user_ctx, db_session):
        """Mode not in PluginBindingMode returns 400."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "invalid-mode",
                "priority": "50",
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Invalid mode" in body

    @pytest.mark.asyncio
    async def test_create_report_mode_rejected(self, mock_request, user_ctx, db_session):
        """Legacy report mode is rejected; it is not a PluginBindingMode value (#7590)."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "report",
                "priority": "50",
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Invalid mode" in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize("priority", ["0", "-1", "1001"])
    async def test_create_priority_out_of_range(self, mock_request, user_ctx, db_session, priority):
        """Priority outside 1-1000 returns 400."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": priority,
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Invalid priority" in body
        svc = A2AAgentPluginBindingService()
        assert svc.list_bindings(db_session)[1] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("priority", ["1", "1000"])
    async def test_create_priority_at_bounds_accepted(self, mock_request, user_ctx, db_session, priority):
        """Priority 1 and 1000 are accepted and stored."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": priority,
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 200
        svc = A2AAgentPluginBindingService()
        bindings, total = svc.list_bindings(db_session)
        assert total == 1
        assert bindings[0].priority == int(priority)

    @pytest.mark.asyncio
    async def test_create_enforce_ignore_error_mode(self, mock_request, user_ctx, db_session):
        """A mapped A2A mode such as enforce_ignore_error is stored."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce_ignore_error",
                "priority": "50",
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 200
        svc = A2AAgentPluginBindingService()
        bindings, total = svc.list_bindings(db_session)
        assert total == 1
        assert bindings[0].mode == "enforce_ignore_error"

    @pytest.mark.asyncio
    async def test_create_unknown_plugin_id(self, mock_request, user_ctx, db_session, monkeypatch):
        """Unknown plugin_id returns 400 HTML and stores no row."""
        monkeypatch.setattr(
            "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
            lambda: {"OutputLengthGuardPlugin"},
        )
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "NotALoadedPlugin",
                "mode": "enforce",
                "priority": "50",
                "on_error": "",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Unknown plugin_id" in body
        svc = A2AAgentPluginBindingService()
        assert svc.list_bindings(db_session)[1] == 0

    @pytest.mark.asyncio
    async def test_create_invalid_on_error(self, mock_request, user_ctx, db_session):
        """on_error not in {fail, ignore, disable, None} returns 400."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": "50",
                "on_error": "bad-value",
                "config": "{}",
            }
        )
        response = await admin_create_a2a_plugin_binding(
            request=mock_request,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Invalid on_error" in body

    # ------------------------------------------------------------------
    # POST /a2a/plugin-bindings/{binding_id}/delete
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_delete_success(self, mock_request, user_ctx, db_session):
        svc = A2AAgentPluginBindingService()
        svc.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        bindings, _ = svc.list_bindings(db_session)
        binding = bindings[0]

        response = await admin_delete_a2a_plugin_binding(
            request=mock_request,
            binding_id=binding.id,
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 200
        assert response.template_name == "a2a_agent_plugin_bindings_partial.html"

        # Verify deletion
        _, remaining_total = svc.list_bindings(db_session)
        assert remaining_total == 0

    @pytest.mark.asyncio
    async def test_create_invalidates_agent_cache_after_commit(self, mock_request, user_ctx, db_session):
        mock_request.form = AsyncMock(
            return_value={"team_id": "team-a", "agent_name": "agent_x", "plugin_id": "OutputLengthGuardPlugin", "mode": "enforce", "priority": "50", "on_error": "", "config": "{}"}
        )
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast", new_callable=AsyncMock) as invalidate:
            response = await admin_create_a2a_plugin_binding(request=mock_request, db=db_session, user=user_ctx)

        assert response.status_code == 200
        (bindings,) = invalidate.await_args.args
        assert [(b.team_id, b.agent_name) for b in bindings] == [("team-a", "agent_x")]

    @pytest.mark.asyncio
    async def test_create_succeeds_when_invalidation_fails(self, mock_request, user_ctx, db_session):
        mock_request.form = AsyncMock(
            return_value={"team_id": "team-a", "agent_name": "agent_x", "plugin_id": "OutputLengthGuardPlugin", "mode": "enforce", "priority": "50", "on_error": "", "config": "{}"}
        )
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast", new_callable=AsyncMock, side_effect=RuntimeError("redis down")):
            response = await admin_create_a2a_plugin_binding(request=mock_request, db=db_session, user=user_ctx)

        assert response.status_code == 200
        _, total = A2AAgentPluginBindingService().list_bindings(db_session)
        assert total == 1

    @pytest.mark.asyncio
    async def test_delete_invalidates_agent_cache_and_survives_failure(self, mock_request, user_ctx, db_session):
        svc = A2AAgentPluginBindingService()
        svc.upsert_binding(
            db=db_session, team_id="team-a", agent_name="*", plugin_id="OutputLengthGuardPlugin", mode="enforce", priority=50, config={}, on_error=None, caller_email="admin@example.com"
        )
        binding = svc.list_bindings(db_session)[0][0]

        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast", new_callable=AsyncMock, side_effect=RuntimeError("redis down")) as invalidate:
            response = await admin_delete_a2a_plugin_binding(request=mock_request, binding_id=binding.id, db=db_session, user=user_ctx)

        assert response.status_code == 200
        (deleted,) = invalidate.await_args.args
        assert [(b.team_id, b.agent_name) for b in deleted] == [("team-a", "*")]
        assert svc.list_bindings(db_session)[1] == 0

    @pytest.mark.asyncio
    async def test_delete_not_found(self, mock_request, user_ctx, db_session):
        response = await admin_delete_a2a_plugin_binding(
            request=mock_request,
            binding_id="00000000-0000-0000-0000-000000000000",
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 404
        body = response.body.decode()
        assert "Not found" in body

    @pytest.mark.asyncio
    async def test_delete_forbidden(self, mock_request, user_ctx, db_session):
        """Delete handler returns 403 when A2AAgentPluginBindingForbiddenError is raised."""
        # First-Party
        from mcpgateway.services.a2a_agent_plugin_binding_service import A2AAgentPluginBindingForbiddenError

        with patch.object(
            A2AAgentPluginBindingService,
            "delete_binding",
            side_effect=A2AAgentPluginBindingForbiddenError("cross-team access"),
        ):
            response = await admin_delete_a2a_plugin_binding(
                request=mock_request,
                binding_id="00000000-0000-0000-0000-000000000001",
                db=db_session,
                user=user_ctx,
            )
        assert response.status_code == 403
        body = response.body.decode()
        assert "Forbidden" in body

    @pytest.mark.asyncio
    async def test_delete_generic_error(self, mock_request, user_ctx, db_session):
        """Delete handler returns 500 on unexpected errors."""
        with patch.object(
            A2AAgentPluginBindingService,
            "delete_binding",
            side_effect=RuntimeError("unexpected failure"),
        ):
            response = await admin_delete_a2a_plugin_binding(
                request=mock_request,
                binding_id="00000000-0000-0000-0000-000000000002",
                db=db_session,
                user=user_ctx,
            )
        assert response.status_code == 500
        body = response.body.decode()
        assert "Error" in body

    @pytest.mark.asyncio
    async def test_delete_invalid_uuid(self, mock_request, user_ctx, db_session):
        """Malformed binding_id returns 400."""
        response = await admin_delete_a2a_plugin_binding(
            request=mock_request,
            binding_id="not-a-uuid",
            db=db_session,
            user=user_ctx,
        )
        assert response.status_code == 400
        body = response.body.decode()
        assert "Invalid binding ID format" in body

    @pytest.mark.asyncio
    async def test_team_scope_filters_all_binding_responses(self, mock_request, db_session, scoped_bindings):
        """Render authorized rows after listing and both mutation handlers."""
        user, bindings = scoped_bindings
        response = await get_a2a_plugin_bindings_partial(mock_request, db=db_session, user=user)
        _assert_scoped_binding_view(response, {"visible-agent", "*"})

        mock_request.form = AsyncMock(return_value={"team_id": "team-a", "agent_name": "visible-agent", "plugin_id": "OutputLengthGuardPlugin", "priority": "71"})
        response = await admin_create_a2a_plugin_binding(mock_request, db=db_session, user=user)
        _assert_scoped_binding_view(response, {"visible-agent", "*"})
        assert next(row for row in response.context["bindings"] if row["agent_name"] == "visible-agent")["priority"] == 71

        response = await admin_delete_a2a_plugin_binding(mock_request, bindings["visible-agent"], db=db_session, user=user)
        _assert_scoped_binding_view(response, {"*"})
        response = await admin_delete_a2a_plugin_binding(mock_request, bindings["*"], db=db_session, user=user)
        _assert_scoped_binding_view(response, set())

    @pytest.mark.asyncio
    async def test_delete_checks_permission_before_lock(self, mock_request, db_session, scoped_bindings, monkeypatch):
        """Complete permission checks before the scoped deletion acquires its lock."""
        user, bindings = scoped_bindings
        monkeypatch.setattr(settings, "permission_audit_enabled", True)
        order = []
        original_read = A2AAgentPluginBindingService.get_scoped_binding_target
        original_delete = A2AAgentPluginBindingService.delete_scoped_binding

        def record_read(*args):
            order.append("read")
            return original_read(*args)

        def record_lock(*args):
            order.append("lock")
            return original_delete(*args)

        with (
            patch.object(A2AAgentPluginBindingService, "get_scoped_binding_target", side_effect=record_read),
            patch("mcpgateway.middleware.rbac._permission_plugin_decision", new=AsyncMock(side_effect=lambda *args, **kwargs: order.append("plugin"))),
            patch.object(PermissionService, "_log_permission_check", new=AsyncMock(side_effect=lambda **_kwargs: order.append("audit"))),
            patch.object(A2AAgentPluginBindingService, "delete_scoped_binding", autospec=True, side_effect=record_lock),
        ):
            response = await admin_delete_a2a_plugin_binding(mock_request, bindings["visible-agent"], db=db_session, user=user)
        assert response.status_code == 200
        assert order == ["read", "plugin", "audit", "lock"]

    @pytest.mark.asyncio
    async def test_binding_tab_stops_after_first_allowed_team(self, mock_request, db_session, scoped_bindings):
        """Use a single positive grant to show the tab."""
        user, _ = scoped_bindings
        with patch("mcpgateway.admin.check_admin_a2a_binding_permission", new=AsyncMock(return_value=True)) as check:
            assert await _can_show_a2a_bindings(mock_request, db_session, user)
        check.assert_awaited_once_with(user, "team-a", db=db_session, request=mock_request)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("team_id,agent_name", [("team-a", "private-agent"), ("team-a", "stale-agent"), ("team-a", "duplicate-agent"), ("team-b", "ungranted-agent"), ("team-c", "foreign-agent")])
    async def test_scoped_binding_changes_require_authorized_target(self, mock_request, db_session, scoped_bindings, team_id, agent_name):
        """Keep stored binding rows unchanged for an ineligible target."""
        user, bindings = scoped_bindings
        service = A2AAgentPluginBindingService()
        before = service.list_bindings(db_session)
        mock_request.form = AsyncMock(return_value={"team_id": team_id, "agent_name": agent_name, "plugin_id": "OutputLengthGuardPlugin", "priority": "71"})
        for operation, args in (
            (admin_create_a2a_plugin_binding, (mock_request,)),
            (admin_delete_a2a_plugin_binding, (mock_request, bindings[agent_name])),
        ):
            with pytest.raises(HTTPException) as exc:
                await operation(*args, db=db_session, user=user)
            assert (exc.value.status_code, exc.value.detail) == (403, "Access denied")
        assert service.list_bindings(db_session) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("granted,can_override,expected", [(True, True, 200), (True, False, 403), (False, True, 403)])
    async def test_binding_plugin_decision_stays_in_target_team(self, mock_request, db_session, scoped_bindings, monkeypatch, granted, can_override, expected):
        """Apply plugin decisions only to eligible team and token scopes."""
        user, _ = scoped_bindings
        if granted:
            user = dict(user, email="no-role@example.com")
        monkeypatch.setattr(settings, "plugins_can_override_rbac", can_override)
        manager = MagicMock()
        manager.has_hooks_for.return_value = True
        manager.invoke_hook = AsyncMock(return_value=(SimpleNamespace(modified_payload=SimpleNamespace(granted=granted, reason=None), metadata={}), None))
        with patch("mcpgateway.plugins.get_plugin_manager", new=AsyncMock(return_value=manager)):
            for ctx, team_id in ((user, "team-c"), (dict(user, token_scopes=["tools.read"]), "team-a"), (dict(user, token_teams=[]), "team-a")):
                with pytest.raises(HTTPException) as exc:
                    await get_a2a_plugin_bindings_partial(mock_request, team_id=team_id, db=db_session, user=ctx)
                assert (exc.value.status_code, exc.value.detail) == (403, "Access denied")
            manager.invoke_hook.assert_not_awaited()

            if expected == 200:
                response = await get_a2a_plugin_bindings_partial(mock_request, team_id="team-a", db=db_session, user=user)
                assert response.status_code == expected
            else:
                with pytest.raises(HTTPException) as exc:
                    await get_a2a_plugin_bindings_partial(mock_request, team_id="team-a", db=db_session, user=user)
                assert exc.value.status_code == expected
            assert manager.invoke_hook.await_args.kwargs["payload"].team_id == "team-a"

    @pytest.mark.asyncio
    async def test_binding_feature_gate(self, mock_request, db_session, scoped_bindings, monkeypatch):
        """Preserve the A2A disabled response."""
        user, _ = scoped_bindings
        monkeypatch.setattr(settings, "mcpgateway_a2a_enabled", False)
        with pytest.raises(HTTPException) as exc:
            await get_a2a_plugin_bindings_partial(mock_request, db=db_session, user=user)
        assert exc.value.status_code == 404
        assert exc.value.detail["error"] == "a2a_disabled"

    # ------------------------------------------------------------------
    # Error paths — partial render, create
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_partial_render_error(self, mock_request, user_ctx, db_session):
        """Partial rendering returns 500 when list_bindings raises."""
        with patch.object(
            A2AAgentPluginBindingService,
            "list_bindings",
            side_effect=RuntimeError("db connection lost"),
        ):
            response = await get_a2a_plugin_bindings_partial(
                request=mock_request,
                team_id=None,
                db=db_session,
                user=user_ctx,
            )
        assert response.status_code == 500
        body = response.body.decode()
        assert "Error loading" in body

    @pytest.mark.asyncio
    async def test_create_service_error(self, mock_request, user_ctx, db_session):
        """Create handler returns 500 when upsert_binding raises."""
        mock_request.form = AsyncMock(
            return_value={
                "team_id": "team-a",
                "agent_name": "agent_x",
                "plugin_id": "OutputLengthGuardPlugin",
                "mode": "enforce",
                "priority": "50",
                "on_error": "",
                "config": "{}",
            }
        )
        with patch.object(
            A2AAgentPluginBindingService,
            "upsert_binding",
            side_effect=RuntimeError("persistence failure"),
        ):
            response = await admin_create_a2a_plugin_binding(
                request=mock_request,
                db=db_session,
                user=user_ctx,
            )
        assert response.status_code == 500
        body = response.body.decode()
        assert "Error" in body
