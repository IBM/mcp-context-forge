# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_admin_module.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for mcpgateway.admin helpers and auth flows.
"""

# Standard
import base64
from datetime import datetime, timezone
import inspect
import json
import os
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

# Local
from tests.helpers.auth import make_test_scope_request

# Third-Party
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# First-Party
from mcpgateway import admin
from mcpgateway.services.permission_service import PermissionService
from mcpgateway.services.server_service import ServerNotFoundError
from mcpgateway.utils.error_formatter import PublicValidationError
from mcpgateway.utils.passthrough_headers import PassthroughHeadersError


def _make_id_token(exp_offset: int = 3600) -> str:
    """Create a minimal unsigned JWT with the given expiry offset from now."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + exp_offset}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def _make_request(root_path: str = "/admin") -> MagicMock:
    request = MagicMock(spec=Request)
    request.scope = {"root_path": root_path}
    request.headers = {}
    request.client = SimpleNamespace(host="127.0.0.1")
    templates = MagicMock()
    templates.TemplateResponse.return_value = HTMLResponse("<html>ok</html>")
    request.app = SimpleNamespace(state=SimpleNamespace(templates=templates))
    request.cookies = {}
    return request


def _response_text(response: HTMLResponse) -> str:
    return response.body.decode()


def _allow_permissions(monkeypatch):
    async def _ok(self, **kwargs):  # type: ignore[no-self-use]
        return True

    monkeypatch.setattr(PermissionService, "check_permission", _ok)


def _gateway_payload_request() -> MagicMock:
    request = _make_request()
    request.headers = {"content-type": "application/json"}
    return request


def _configure_admin_ui_test_dependencies(monkeypatch):
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin.settings, "mcpgateway_a2a_enabled", False)
    monkeypatch.setattr(admin.settings, "mcpgateway_grpc_enabled", False)
    monkeypatch.setattr(admin.settings, "app_root_path", "/root")
    monkeypatch.setattr(admin.settings, "token_expiry", 60)
    monkeypatch.setattr(admin.settings, "secure_cookies", False)
    monkeypatch.setattr(admin.settings, "cookie_samesite", "lax")

    class FakeTeamService:
        def __init__(self, db):
            self.db = db

        async def get_user_teams(self, email):
            return []

        async def get_member_counts_batch_cached(self, team_ids):
            return {}

        def get_user_roles_batch(self, email, team_ids):
            return {}

    async def list_tools(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return []

    async def list_servers(db, include_inactive=False, user_email=None, limit=0):
        return ([], None)

    async def list_resources(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return []

    async def list_prompts(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return []

    async def list_gateways(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return []

    async def list_roots():
        return []

    monkeypatch.setattr(admin, "TeamManagementService", FakeTeamService)
    monkeypatch.setattr(admin.tool_service, "list_tools", list_tools)
    monkeypatch.setattr(admin.server_service, "list_servers", list_servers)
    monkeypatch.setattr(admin.resource_service, "list_resources", list_resources)
    monkeypatch.setattr(admin.prompt_service, "list_prompts", list_prompts)
    monkeypatch.setattr(admin.gateway_service, "list_gateways", list_gateways)
    monkeypatch.setattr(admin.root_service, "list_roots", list_roots)


class _GatewayPayloadTeamService:
    def __init__(self, db):
        self.db = db

    async def verify_team_for_user(self, _user_email, team_id, _token_teams=None):
        return team_id


def _unwrap(func):
    target = func
    seen = set()
    while True:
        if hasattr(target, "__wrapped__"):
            target = target.__wrapped__
            continue
        closure = getattr(target, "__closure__", None)
        if not closure:
            return target
        inner = None
        for cell in closure:
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            if inspect.isfunction(value) and value not in seen:
                inner = value
                break
        if inner is None:
            return target
        seen.add(target)
        target = inner


@pytest.mark.asyncio
async def test_admin_ui_hides_roots_for_scoped_admin(monkeypatch):
    request = _make_request()
    db = MagicMock()
    _configure_admin_ui_test_dependencies(monkeypatch)
    list_roots = AsyncMock()
    monkeypatch.setattr(admin.root_service, "list_roots", list_roots)
    monkeypatch.setattr(admin, "is_unrestricted_platform_admin", AsyncMock(return_value=False))
    list_tools = AsyncMock(return_value=([], None))
    monkeypatch.setattr(admin.tool_service, "list_tools", list_tools)
    monkeypatch.setattr(admin, "get_hidden_sections_for_user", AsyncMock(return_value=set()))

    await admin.admin_ui(request, None, False, db, user={"email": "admin@example.com", "is_admin": True, "token_teams": ["team-1"], "token_use": "api", "db": db})

    context = request.app.state.templates.TemplateResponse.call_args[0][2]
    assert "roots" in context["ui_hidden_sections"]
    assert context["roots"] == []
    list_roots.assert_not_awaited()
    assert list_tools.await_args.kwargs["token_teams"] == ["team-1"]


@pytest.mark.asyncio
async def test_admin_ui_loads_roots_for_unrestricted_admin(monkeypatch):
    request = _make_request()
    db = MagicMock()
    _configure_admin_ui_test_dependencies(monkeypatch)
    root = MagicMock()
    root.model_dump.return_value = {"uri": "https://example.com/root"}
    list_roots = AsyncMock(return_value=[root])
    monkeypatch.setattr(admin.root_service, "list_roots", list_roots)
    monkeypatch.setattr(admin, "is_unrestricted_platform_admin", AsyncMock(return_value=True))

    await admin.admin_ui(request, None, False, db, user={"email": "admin@example.com", "is_admin": True, "db": db})

    context = request.app.state.templates.TemplateResponse.call_args[0][2]
    assert "roots" not in context["ui_hidden_sections"]
    assert context["roots"] == [{"uri": "https://example.com/root"}]
    list_roots.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_add_gateway_includes_gateway_payload(monkeypatch):
    request = _gateway_payload_request()
    db = MagicMock()
    user = {"email": "admin@example.com"}
    result = {"id": "gw-1", "status": "pending", "name": "gw"}
    monkeypatch.setattr(admin, "_parse_gateway_data_from_request", AsyncMock(return_value={"name": "gw", "url": "http://example.com", "transport": "SSE"}))
    monkeypatch.setattr(admin, "TeamManagementService", _GatewayPayloadTeamService)
    monkeypatch.setattr(admin.MetadataCapture, "extract_creation_metadata", MagicMock(return_value={"created_by": "admin@example.com", "created_from_ip": "127.0.0.1", "created_via": "test", "created_user_agent": "pytest"}))
    monkeypatch.setattr(admin.gateway_service, "register_gateway", AsyncMock(return_value=result))

    response = await _unwrap(admin.admin_add_gateway)(request, db, user)
    payload = json.loads(response.body)

    assert response.status_code == 202
    assert payload["gateway"] == result


@pytest.mark.asyncio
async def test_admin_update_gateway_rest_includes_gateway_payload(monkeypatch):
    request = _gateway_payload_request()
    db = MagicMock()
    db.get.return_value = SimpleNamespace(owner_email="admin@example.com", team_id="team-1")
    user = {"email": "admin@example.com"}
    result = {"id": "gw-1", "status": "pending", "name": "gw"}
    monkeypatch.setattr(admin, "_parse_gateway_data_from_request", AsyncMock(return_value={"name": "gw", "url": "http://example.com", "transport": "SSE"}))
    monkeypatch.setattr(admin, "TeamManagementService", _GatewayPayloadTeamService)
    monkeypatch.setattr(admin.MetadataCapture, "extract_modification_metadata", MagicMock(return_value={"modified_by": "admin@example.com", "modified_from_ip": "127.0.0.1", "modified_via": "test", "modified_user_agent": "pytest"}))
    monkeypatch.setattr(admin.gateway_service, "update_gateway", AsyncMock(return_value=result))

    response = await _unwrap(admin.admin_update_gateway_rest)("gw-1", request, db, user)
    payload = json.loads(response.body)

    assert response.status_code == 202
    assert payload["gateway"] == result


@pytest.mark.asyncio
async def test_admin_edit_gateway_includes_gateway_payload(monkeypatch):
    request = _make_request()
    request.form = AsyncMock(return_value={"name": "gw", "url": "http://example.com", "transport": "SSE", "visibility": "public"})
    db = MagicMock()
    db.get.return_value = SimpleNamespace(owner_email="admin@example.com", team_id="team-1")
    user = {"email": "admin@example.com"}
    result = {"id": "gw-1", "status": "pending", "name": "gw"}
    monkeypatch.setattr(admin, "TeamManagementService", _GatewayPayloadTeamService)
    monkeypatch.setattr(admin.MetadataCapture, "extract_modification_metadata", MagicMock(return_value={"modified_by": "admin@example.com", "modified_from_ip": "127.0.0.1", "modified_via": "test", "modified_user_agent": "pytest"}))
    monkeypatch.setattr(admin.gateway_service, "update_gateway", AsyncMock(return_value=result))

    response = await _unwrap(admin.admin_edit_gateway)("gw-1", request, db, user)
    payload = json.loads(response.body)

    assert response.status_code == 202
    assert payload["gateway"] == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception, expected_status",
    [
        (PermissionError("User membership in team not sufficient for this update."), 403),
        (PublicValidationError("Team team-1 not found"), 400),
    ],
)
@pytest.mark.parametrize("handler", ["add", "update_rest", "edit"])
async def test_admin_gateway_team_scope_errors_map_to_status(monkeypatch, handler, exception, expected_status):
    """A team-scope verification failure maps to 403 or 400 before any gateway write."""
    verify = AsyncMock(side_effect=exception)
    stub = SimpleNamespace(verify_team_for_user=verify, verify_team_for_user_strict=verify)
    db = MagicMock()
    db.get.return_value = SimpleNamespace(owner_email="admin@example.com", team_id="team-1")
    user = {"email": "admin@example.com"}
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: stub)
    monkeypatch.setattr(admin, "_parse_gateway_data_from_request", AsyncMock(return_value={"name": "gw", "url": "http://example.com", "transport": "SSE", "visibility": "private"}))
    monkeypatch.setattr(admin.MetadataCapture, "extract_creation_metadata", MagicMock(return_value={"created_by": "admin@example.com", "created_from_ip": "127.0.0.1", "created_via": "test", "created_user_agent": "pytest"}))
    monkeypatch.setattr(admin.MetadataCapture, "extract_modification_metadata", MagicMock(return_value={"modified_by": "admin@example.com", "modified_from_ip": "127.0.0.1", "modified_via": "test", "modified_user_agent": "pytest"}))

    if handler == "add":
        response = await _unwrap(admin.admin_add_gateway)(_gateway_payload_request(), db, user)
    elif handler == "update_rest":
        response = await _unwrap(admin.admin_update_gateway_rest)("gw-1", _gateway_payload_request(), db, user)
    else:
        request = _make_request()
        request.form = AsyncMock(return_value={"name": "gw", "url": "http://example.com", "transport": "SSE", "visibility": "private"})
        response = await _unwrap(admin.admin_edit_gateway)("gw-1", request, db, user)

    assert response.status_code == expected_status
    verify.assert_awaited_once()


class _StubTeamService:
    def __init__(
        self,
        db: object,
        *,
        team: object | None = None,
        user_role: str | None = None,
        existing_requests: list | None = None,
        create_request: object | None = None,
        cancel_ok: bool = True,
        remove_member_ok: bool = True,
        owner_count: int | None = None,
        join_requests: list | None = None,
        approve_member: object | None = None,
        reject_ok: bool = True,
    ) -> None:
        self.db = db
        self.team = team
        self.user_role = user_role
        self.existing_requests = existing_requests or []
        self.create_request = create_request
        self.cancel_ok = cancel_ok
        self.remove_member_ok = remove_member_ok
        self.owner_count = owner_count
        self.join_requests = join_requests or []
        self.approve_member = approve_member
        self.reject_ok = reject_ok
        self.create_args = None
        self.cancel_args = None
        self.approve_args = None
        self.reject_args = None
        self.remove_member_args = None

    async def get_team_by_id(self, team_id: str):
        return self.team

    async def get_user_role_in_team(self, user_email: str, team_id: str):
        return self.user_role

    async def get_user_join_requests(self, user_email: str, team_id: str):
        return self.existing_requests

    async def create_join_request(self, *, team_id: str, user_email: str, message: str):
        self.create_args = (team_id, user_email, message)
        return self.create_request

    async def cancel_join_request(self, request_id: str, user_email: str, team_id: str):
        self.cancel_args = (request_id, user_email)
        return self.cancel_ok

    async def list_join_requests(self, team_id: str):
        return self.join_requests

    async def approve_join_request(self, team_id: str, request_id: str, approved_by: str):
        self.approve_args = (team_id, request_id, approved_by)
        return self.approve_member

    async def reject_join_request(self, team_id: str, request_id: str, rejected_by: str):
        self.reject_args = (team_id, request_id, rejected_by)
        return self.reject_ok

    def count_team_owners(self, team_id: str) -> int:
        return self.owner_count if self.owner_count is not None else 0

    async def remove_member_from_team(self, *, team_id: str, user_email: str, removed_by: str):
        self.remove_member_args = (team_id, user_email, removed_by)
        return self.remove_member_ok


def test_team_id_helpers():
    team_id = uuid4()
    assert admin._normalize_team_id(team_id) == UUID(str(team_id)).hex
    assert admin._normalize_team_id(None) is None

    with pytest.raises(ValueError):
        admin._normalize_team_id("not-a-uuid")

    with pytest.raises(HTTPException):
        admin._validated_team_id_param("not-a-uuid")


def test_client_ip_and_user_agent():
    request = MagicMock()
    request.headers = {"X-Forwarded-For": "192.168.1.1, 10.0.0.1", "User-Agent": "TestAgent"}
    request.client = SimpleNamespace(host="10.0.0.2")
    assert admin.get_client_ip(request) == "10.0.0.2"
    assert admin.get_user_agent(request) == "TestAgent"

    request.headers = {"X-Real-IP": "10.0.0.5"}
    assert admin.get_client_ip(request) == "10.0.0.2"

    request.headers = {}
    request.client = None
    assert admin.get_client_ip(request) == "unknown"
    assert admin.get_user_agent(request) == "unknown"


@pytest.mark.asyncio
async def test_rate_limit_enforcement(monkeypatch):
    monkeypatch.setattr(admin.settings, "validation_max_requests_per_minute", 1)
    admin.rate_limit_storage.clear()

    decorator = admin.rate_limit(1)

    @decorator
    async def handler(request: Request | None = None):
        return "ok"

    request = MagicMock(spec=Request)
    request.client = SimpleNamespace(host="1.2.3.4")

    assert await handler(request=request) == "ok"
    with pytest.raises(HTTPException):
        await handler(request=request)


def test_user_identity_helpers():
    # Test email-over-sub precedence (canonical order)
    assert admin.get_user_email({"email": "primary@example.com", "sub": "secondary@example.com"}) == "primary@example.com"
    assert admin.get_user_email({"sub": "a@example.com"}) == "a@example.com"
    assert admin.get_user_email({"email": "b@example.com"}) == "b@example.com"
    assert admin.get_user_email("c@example.com") == "c@example.com"
    assert admin.get_user_email(None) == "unknown"

    user_obj = SimpleNamespace(email="d@example.com", id="user-1")
    assert admin.get_user_email(user_obj) == "d@example.com"
    assert admin.get_user_id(user_obj) == "user-1"
    assert admin.get_user_id({"id": "user-2"}) == "user-2"
    assert admin.get_user_id("user-3") == "user-3"


def test_serialize_datetime_and_password_strength(monkeypatch):
    dt = datetime(2025, 1, 15, 10, 30, 45, tzinfo=timezone.utc)
    assert admin.serialize_datetime(dt) == "2025-01-15T10:30:45+00:00"
    assert admin.serialize_datetime("2025-01-15T10:30:45") == "2025-01-15T10:30:45"

    monkeypatch.setattr(admin.settings, "password_policy_enabled", False)
    assert admin.validate_password_strength("short") == (True, "")

    monkeypatch.setattr(admin.settings, "password_policy_enabled", True)
    # PasswordPolicyService uses password_min_length_user=12 and 3-of-4 complexity

    ok, msg = admin.validate_password_strength("AzxWq1!MnbvC2@")
    assert ok is True and msg == ""

    ok, msg = admin.validate_password_strength("abcdef1!")
    assert ok is False and "at least 12" in msg


@pytest.mark.parametrize(
    ("password", "expected_fragment"),
    [
        ("ABCDEFGH", "at least 12"),  # Too short, no lowercase/numbers/special
        ("Abcdefgh", "at least 12"),  # Too short, no numbers/special
        ("Abcdefg1", "at least 12"),  # Too short, no special
    ],
)
def test_validate_password_strength_requirement_failures(monkeypatch, password, expected_fragment):
    monkeypatch.setattr(admin.settings, "password_policy_enabled", True)

    ok, msg = admin.validate_password_strength(password)
    assert ok is False
    assert expected_fragment in msg.lower()


def test_admin_module_grpc_import_error_fallback(monkeypatch):
    import builtins
    import importlib.util
    from pathlib import Path

    real_import = builtins.__import__

    def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-redef]
        if name == "mcpgateway.services.grpc_service":
            raise ImportError("grpc not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _guarded_import)

    admin_path = Path(admin.__file__)
    spec = importlib.util.spec_from_file_location("mcpgateway_admin_no_grpc", admin_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    assert module.GRPC_AVAILABLE is False
    assert module.GrpcServiceCreate is None
    assert issubclass(module.GrpcServiceNotFoundError, module.GrpcServiceError)


@pytest.mark.asyncio
async def test_global_passthrough_headers_endpoints(monkeypatch):
    _allow_permissions(monkeypatch)
    db = MagicMock()

    monkeypatch.setattr(admin.settings, "default_passthrough_headers", ["X-Default"])
    monkeypatch.setattr(admin.global_config_cache, "get_passthrough_headers", lambda *_args: ["X-Test"])

    get_func = _unwrap(admin.get_global_passthrough_headers)
    result = await get_func(db, _user={"email": "user@example.com"})
    assert result.passthrough_headers == ["X-Test"]

    invalidate_called = []
    monkeypatch.setattr(admin.global_config_cache, "invalidate", lambda: invalidate_called.append(True))

    config_update = admin.GlobalConfigUpdate(passthrough_headers=["X-New"])
    update_func = _unwrap(admin.update_global_passthrough_headers)
    db.query.return_value.first.return_value = None
    update_result = await update_func(MagicMock(), config_update, db, _user={"email": "user@example.com"})
    assert update_result.passthrough_headers == ["X-New"]
    assert invalidate_called

    stats = {"hits": 1}
    monkeypatch.setattr(admin.global_config_cache, "stats", lambda: stats)
    invalidate_func = _unwrap(admin.invalidate_passthrough_headers_cache)
    cache_result = await invalidate_func(_user={"email": "user@example.com"})
    assert cache_result["status"] == "invalidated"
    assert cache_result["cache_stats"] == stats


@pytest.mark.asyncio
async def test_update_global_passthrough_headers_errors(monkeypatch):
    _allow_permissions(monkeypatch)
    db = MagicMock()
    db.query.return_value.first.return_value = MagicMock()

    config_update = admin.GlobalConfigUpdate(passthrough_headers=["X-New"])
    update_func = _unwrap(admin.update_global_passthrough_headers)

    from sqlalchemy.exc import IntegrityError

    db.commit.side_effect = IntegrityError("stmt", {}, None)
    with pytest.raises(admin.HTTPException) as excinfo:
        await update_func(MagicMock(), config_update, db, _user={"email": "user@example.com"})
    assert excinfo.value.status_code == 409
    db.rollback.assert_called()

    # Pydantic ValidationError is a subclass of ValueError; ensure it's handled distinctly (422).
    from pydantic import ValidationError
    from pydantic_core import InitErrorDetails

    db.commit.side_effect = ValidationError.from_exception_data("test", [InitErrorDetails(type="missing", loc=("passthrough_headers",), input={})])
    with pytest.raises(admin.HTTPException) as excinfo:
        await update_func(MagicMock(), config_update, db, _user={"email": "user@example.com"})
    assert excinfo.value.status_code == 422
    db.rollback.assert_called()

    db.commit.side_effect = PassthroughHeadersError("boom")
    with pytest.raises(admin.HTTPException) as excinfo:
        await update_func(MagicMock(), config_update, db, _user={"email": "user@example.com"})
    assert excinfo.value.status_code == 500


@pytest.mark.asyncio
async def test_admin_login_page(monkeypatch):
    request = _make_request()
    monkeypatch.setattr(admin.settings, "email_auth_enabled", False)
    response = await admin.admin_login_page(request)
    assert isinstance(response, RedirectResponse)

    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    response = await admin.admin_login_page(request)
    assert isinstance(response, HTMLResponse)


@pytest.mark.asyncio
async def test_admin_login_handler_paths(monkeypatch):
    request = _make_request(root_path="/root")
    mock_db = MagicMock()

    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_enabled", False)
    monkeypatch.setattr(admin.settings, "password_change_enforcement_enabled", False)
    monkeypatch.setattr(admin.settings, "detect_default_password_on_login", False)

    request.form = AsyncMock(return_value={"email": "admin@example.com"})
    response = await admin.admin_login_handler(request, mock_db)
    assert isinstance(response, RedirectResponse)
    assert "missing_fields" in response.headers["location"]

    request.form = AsyncMock(return_value={"email": "admin@example.com", "password": "pw"})  # pragma: allowlist secret
    auth_service = MagicMock()
    auth_service.authenticate_user = AsyncMock(return_value=None)
    monkeypatch.setattr(admin, "EmailAuthService", lambda db: auth_service)
    response = await admin.admin_login_handler(request, mock_db)
    assert "invalid_credentials" in response.headers["location"]

    user = SimpleNamespace(email="admin@example.com", password_change_required=True, password_changed_at=None, password_hash="hash", password_hash_type="argon2id")
    auth_service.authenticate_user = AsyncMock(return_value=user)
    monkeypatch.setattr(admin.settings, "password_change_enforcement_enabled", True)
    monkeypatch.setattr(admin, "create_access_token", AsyncMock(return_value=("token", None)))
    set_cookie = MagicMock()
    monkeypatch.setattr(admin, "set_auth_cookie", set_cookie)
    response = await admin.admin_login_handler(request, mock_db)
    assert "change-password-required" in response.headers["location"]
    assert set_cookie.called

    user.password_change_required = False
    monkeypatch.setattr(admin.settings, "password_change_enforcement_enabled", False)
    response = await admin.admin_login_handler(request, mock_db)
    assert response.headers["location"].endswith("/root/admin")


@pytest.mark.asyncio
async def test_admin_login_handler_default_password(monkeypatch):
    request = _make_request(root_path="/root")
    mock_db = MagicMock()
    mock_db.commit = MagicMock(side_effect=Exception("commit failed"))

    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_enabled", False)
    monkeypatch.setattr(admin.settings, "password_change_enforcement_enabled", True)
    monkeypatch.setattr(admin.settings, "detect_default_password_on_login", True)
    monkeypatch.setattr(admin.settings, "require_password_change_for_default_password", True)

    request.form = AsyncMock(return_value={"email": "admin@example.com", "password": "pw"})  # pragma: allowlist secret

    user = SimpleNamespace(email="admin@example.com", password_change_required=False, password_changed_at=None, password_hash="hash", password_hash_type="argon2id")
    auth_service = MagicMock()
    auth_service.authenticate_user = AsyncMock(return_value=user)
    monkeypatch.setattr(admin, "EmailAuthService", lambda db: auth_service)

    password_service = MagicMock()
    password_service.verify_password_async = AsyncMock(return_value=True)
    monkeypatch.setattr(admin, "Argon2PasswordService", lambda: password_service)

    monkeypatch.setattr(admin, "create_access_token", AsyncMock(return_value=("token", None)))
    set_cookie = MagicMock()
    monkeypatch.setattr(admin, "set_auth_cookie", set_cookie)

    response = await admin.admin_login_handler(request, mock_db)
    assert "change-password-required" in response.headers["location"]
    assert set_cookie.called


@pytest.mark.asyncio
async def test_admin_logout_paths():
    # POST request should always redirect to login
    post_request = _make_request(root_path="/root")
    post_request.method = "POST"
    response = await admin._admin_logout(post_request)
    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"

    # GET request with Accept: text/html (browser) should redirect to login
    get_browser_request = _make_request(root_path="/root")
    get_browser_request.method = "GET"
    get_browser_request.headers = {"accept": "text/html,application/xhtml+xml"}
    response = await admin._admin_logout(get_browser_request)
    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"

    # GET request without Accept: text/html (OIDC front-channel) should return 200 OK
    get_oidc_request = _make_request(root_path="/root")
    get_oidc_request.method = "GET"
    get_oidc_request.headers = {"accept": "application/json"}
    response = await admin._admin_logout(get_oidc_request)
    assert response.status_code == 200
    assert response.body == b"Logged out"

    # GET request with HX-Request header (HTMX) should redirect to login
    get_htmx_request = _make_request(root_path="/root")
    get_htmx_request.method = "GET"
    get_htmx_request.headers = {"accept": "application/json", "hx-request": "true"}
    response = await admin._admin_logout(get_htmx_request)
    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"

    # GET request with admin referer should redirect to login
    get_referer_request = _make_request(root_path="/root")
    get_referer_request.method = "GET"
    get_referer_request.headers = {"accept": "application/json", "referer": "http://localhost:4444/admin/users", "host": "localhost:4444"}
    response = await admin._admin_logout(get_referer_request)
    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"

    # GET request with */* Accept header (no text/html) should return 200 OK (OIDC)
    get_wildcard_request = _make_request(root_path="/root")
    get_wildcard_request.method = "GET"
    get_wildcard_request.headers = {"accept": "*/*"}
    response = await admin._admin_logout(get_wildcard_request)
    assert response.status_code == 200
    assert response.body == b"Logged out"


@pytest.mark.asyncio
async def test_admin_logout_keycloak_redirect(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")
    monkeypatch.setattr(admin.settings, "sso_keycloak_client_id", "mcp-gateway-admin")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    location = response.headers["location"]
    parsed = urlparse(location)
    params = parse_qs(parsed.query)
    assert parsed.path.endswith("/realms/mcp-gateway/protocol/openid-connect/logout")
    assert params["client_id"] == ["mcp-gateway-admin"]
    assert params["post_logout_redirect_uri"] == ["http://localhost:4444/root/admin/login"]
    assert "jwt_token=" in response.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_admin_logout_keycloak_provider_from_nested_user_payload(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {"auth_provider": "keycloak"}}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")
    monkeypatch.setattr(admin.settings, "sso_keycloak_client_id", "mcp-gateway-admin")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert "/protocol/openid-connect/logout" in response.headers["location"]


@pytest.mark.asyncio
async def test_admin_logout_keycloak_redirect_includes_id_token_hint(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    valid_id_token = _make_id_token(exp_offset=3600)
    request.cookies = {"jwt_token": "jwt-token", "sso_id_token_hint": valid_id_token}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")
    monkeypatch.setattr(admin.settings, "sso_keycloak_client_id", "mcp-gateway-admin")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    location = response.headers["location"]
    params = parse_qs(urlparse(location).query)
    assert params["id_token_hint"] == [valid_id_token]
    set_cookie_headers = [value.decode() for key, value in response.raw_headers if key.lower() == b"set-cookie"]
    assert any("sso_id_token_hint=" in header for header in set_cookie_headers)


@pytest.mark.asyncio
async def test_admin_logout_keycloak_omits_expired_id_token_hint(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    expired_id_token = _make_id_token(exp_offset=-60)  # expired 60s ago
    request.cookies = {"jwt_token": "jwt-token", "sso_id_token_hint": expired_id_token}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")
    monkeypatch.setattr(admin.settings, "sso_keycloak_client_id", "mcp-gateway-admin")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    location = response.headers["location"]
    params = parse_qs(urlparse(location).query)
    assert "id_token_hint" not in params


@pytest.mark.asyncio
async def test_admin_logout_keycloak_without_absolute_login_url_falls_back(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="", netloc="")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", None)
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")
    monkeypatch.setattr(admin.settings, "sso_keycloak_client_id", "mcp-gateway-admin")
    monkeypatch.setattr(admin.settings, "app_domain", None)

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"


@pytest.mark.asyncio
async def test_admin_logout_verify_jwt_failure_defaults_to_keycloak_when_enabled(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(side_effect=RuntimeError("token decode error")))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    # With Keycloak SSO enabled, JWT failure defaults to keycloak logout redirect
    assert "realms/mcp-gateway/protocol/openid-connect/logout" in response.headers["location"]


@pytest.mark.asyncio
async def test_admin_logout_verify_jwt_failure_falls_back_to_local_when_keycloak_disabled(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(side_effect=RuntimeError("token decode error")))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", False)

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"


@pytest.mark.asyncio
async def test_admin_logout_without_auth_provider_falls_back_to_local_redirect(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {}}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"


@pytest.mark.asyncio
async def test_admin_logout_keycloak_uses_app_domain_fallback_for_login_url(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="", netloc="")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "mcp-gateway")
    monkeypatch.setattr(admin.settings, "sso_keycloak_client_id", "mcp-gateway-admin")
    monkeypatch.setattr(admin.settings, "app_domain", "http://localhost:4444/")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    location = response.headers["location"]
    params = parse_qs(urlparse(location).query)
    assert params["post_logout_redirect_uri"] == ["http://localhost:4444/root/admin/login"]


@pytest.mark.asyncio
async def test_admin_logout_keycloak_disabled_falls_back_to_local_redirect(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", False)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"


@pytest.mark.asyncio
async def test_admin_logout_keycloak_missing_realm_falls_back_to_local_redirect(monkeypatch):
    request = _make_request(root_path="/root")
    request.method = "POST"
    request.cookies = {"jwt_token": "jwt-token"}
    request.url = SimpleNamespace(scheme="http", netloc="localhost:4444")

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": "keycloak"}))
    monkeypatch.setattr(admin.settings, "sso_keycloak_enabled", True)
    monkeypatch.setattr(admin.settings, "sso_keycloak_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_public_base_url", "http://localhost:8080")
    monkeypatch.setattr(admin.settings, "sso_keycloak_realm", "")

    response = await admin._admin_logout(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/root/admin/login"


@pytest.mark.asyncio
async def test_admin_ui_with_team_filter_and_cookie(monkeypatch):
    request = _make_request(root_path="/root")
    request.cookies = {"jwt_token": "existing-jwt"}
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": True, "db": mock_db}

    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin.settings, "mcpgateway_a2a_enabled", False)
    monkeypatch.setattr(admin.settings, "mcpgateway_grpc_enabled", False)
    monkeypatch.setattr(admin.settings, "app_root_path", "/root")
    monkeypatch.setattr(admin.settings, "token_expiry", 60)
    monkeypatch.setattr(admin.settings, "secure_cookies", False)
    monkeypatch.setattr(admin.settings, "cookie_samesite", "lax")

    class FakeTeamService:
        def __init__(self, db):
            self.db = db

        async def get_user_teams(self, email):
            return [SimpleNamespace(id="team-1", name="Team One", type="organization", is_personal=False)]

        async def get_member_counts_batch_cached(self, team_ids):
            return {"team-1": 3}

        def get_user_roles_batch(self, email, team_ids):
            return {"team-1": "owner"}

    monkeypatch.setattr(admin, "TeamManagementService", FakeTeamService)

    class DummyModel:
        def __init__(self, **data):
            self._data = data

        def model_dump(self, by_alias: bool = False):
            return self._data

    async def list_tools(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return [DummyModel(team_id="team-1", url="http://tool", original_name="tool")]

    async def list_servers(db, include_inactive=False, user_email=None, limit=0):
        return ([DummyModel(team_id="team-1")], None)

    async def list_resources(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return [DummyModel(team_ids=["team-1"])]

    async def list_prompts(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return [DummyModel(team_id="team-1")]

    async def list_gateways(db, include_inactive=False, user_email=None, limit=0, team_id=None):
        return [DummyModel(team_id="team-1")]

    async def list_roots():
        return [DummyModel(id="root-1")]

    monkeypatch.setattr(admin.tool_service, "list_tools", list_tools)
    monkeypatch.setattr(admin.server_service, "list_servers", list_servers)
    monkeypatch.setattr(admin.resource_service, "list_resources", list_resources)
    monkeypatch.setattr(admin.prompt_service, "list_prompts", list_prompts)
    monkeypatch.setattr(admin.gateway_service, "list_gateways", list_gateways)
    monkeypatch.setattr(admin.root_service, "list_roots", list_roots)
    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {"auth_provider": "keycloak"}}))
    create_jwt = AsyncMock(return_value="jwt")
    monkeypatch.setattr(admin, "create_jwt_token", create_jwt)
    mock_db.query.return_value.filter.return_value.first.return_value = None  # no EmailUser row → sub falls back to email

    response = await admin.admin_ui(request, "team-1", True, mock_db, user=user)
    assert isinstance(response, HTMLResponse)
    # Check that JWT token cookie is set (may be alongside other cookies like csrf_token)
    set_cookie_header = response.headers.get("set-cookie", "")
    assert "jwt_token=" in set_cookie_header or any("jwt_token=" in cookie for cookie in response.headers.getlist("set-cookie"))
    context = request.app.state.templates.TemplateResponse.call_args[0][2]
    assert context["selected_team_id"] == "team-1"
    assert len(context["tools"]) == 1
    refreshed_payload = create_jwt.await_args.args[0]
    assert refreshed_payload["sub"] == "user@example.com"
    assert refreshed_payload["auth_provider"] == "keycloak"
    assert refreshed_payload["token_use"] == "session"


@pytest.mark.asyncio
async def test_admin_ui_rejects_invalid_team_id(monkeypatch):
    """When team_id is provided but the user is not a member, return 403."""
    request = _make_request(root_path="/root")
    request.cookies = {"jwt_token": "existing-jwt"}
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": False, "db": mock_db}

    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin.settings, "mcpgateway_a2a_enabled", False)
    monkeypatch.setattr(admin.settings, "mcpgateway_grpc_enabled", False)
    monkeypatch.setattr(admin.settings, "app_root_path", "/root")
    monkeypatch.setattr(admin.settings, "token_expiry", 60)
    monkeypatch.setattr(admin.settings, "secure_cookies", False)
    monkeypatch.setattr(admin.settings, "cookie_samesite", "lax")

    class FakeTeamService:
        def __init__(self, db):
            self.db = db

        async def get_user_teams(self, email):
            return [SimpleNamespace(id="team-1", name="Team One", type="organization", is_personal=False)]

        async def get_member_counts_batch_cached(self, team_ids):
            return {"team-1": 3}

        def get_user_roles_batch(self, email, team_ids):
            return {"team-1": "member"}

    monkeypatch.setattr(admin, "TeamManagementService", FakeTeamService)
    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {"auth_provider": "local"}}))
    monkeypatch.setattr(admin, "create_jwt_token", AsyncMock(return_value="jwt"))

    # Non-admin requesting non-member team: selected_team_id silently reset to None
    response = await admin.admin_ui(request, "not-a-member-team", True, mock_db, user=user)
    assert isinstance(response, HTMLResponse)
    template_call = request.app.state.templates.TemplateResponse.call_args
    context = template_call[0][2]
    assert context["selected_team_id"] is None


@pytest.mark.asyncio
async def test_admin_ui_rejects_team_id_when_teams_unavailable(monkeypatch):
    """When team_id is provided but user_teams failed to load, return 403."""
    request = _make_request(root_path="/root")
    request.cookies = {"jwt_token": "existing-jwt"}
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": False, "db": mock_db}

    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin.settings, "mcpgateway_a2a_enabled", False)
    monkeypatch.setattr(admin.settings, "mcpgateway_grpc_enabled", False)
    monkeypatch.setattr(admin.settings, "app_root_path", "/root")
    monkeypatch.setattr(admin.settings, "token_expiry", 60)
    monkeypatch.setattr(admin.settings, "secure_cookies", False)
    monkeypatch.setattr(admin.settings, "cookie_samesite", "lax")

    class FailingTeamService:
        def __init__(self, db):
            self.db = db

        async def get_user_teams(self, email):
            raise RuntimeError("DB unavailable")

        async def get_member_counts_batch_cached(self, team_ids):
            return {}

        def get_user_roles_batch(self, email, team_ids):
            return {}

    monkeypatch.setattr(admin, "TeamManagementService", FailingTeamService)
    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {"auth_provider": "local"}}))
    monkeypatch.setattr(admin, "create_jwt_token", AsyncMock(return_value="jwt"))

    with pytest.raises(HTTPException) as exc_info:
        await admin.admin_ui(request, "some-team-id", True, mock_db, user=user)
    assert exc_info.value.status_code == 403
    assert "verify team membership" in exc_info.value.detail


@pytest.mark.asyncio
async def test_admin_ui_no_team_id_returns_public_items(monkeypatch):
    """When no team_id is sent, the page renders with public items (200)."""
    request = _make_request(root_path="/root")
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": False, "db": mock_db}

    _configure_admin_ui_test_dependencies(monkeypatch)

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {"auth_provider": "local"}}))
    monkeypatch.setattr(admin, "create_jwt_token", AsyncMock(return_value="jwt"))

    response = await admin.admin_ui(request, None, False, mock_db, user=user)
    assert isinstance(response, HTMLResponse)
    context = request.app.state.templates.TemplateResponse.call_args[0][2]
    assert context["selected_team_id"] is None


@pytest.mark.asyncio
async def test_admin_ui_admin_bypasses_team_membership_check(monkeypatch):
    """Platform admins with unrestricted tokens can select any team_id."""
    request = _make_request(root_path="/root")
    request.cookies = {"jwt_token": "existing-jwt"}
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "admin@example.com", "is_admin": True, "token_teams": None, "db": mock_db}

    _configure_admin_ui_test_dependencies(monkeypatch)

    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"user": {"auth_provider": "local"}}))
    monkeypatch.setattr(admin, "create_jwt_token", AsyncMock(return_value="jwt"))

    # Admin with token_teams=None (unrestricted) is NOT a member of "other-team",
    # but should still be allowed through the gate.
    response = await admin.admin_ui(request, "other-team", False, mock_db, user=user)
    assert isinstance(response, HTMLResponse)
    context = request.app.state.templates.TemplateResponse.call_args[0][2]
    assert context["selected_team_id"] == "other-team"


@pytest.mark.asyncio
@pytest.mark.parametrize("token_use", [None, "api"])
async def test_admin_ui_team_scoped_admin_rejected_for_other_team(token_use):
    """Deny a foreign team before loading dashboard data."""
    request = _make_request(root_path="/root")
    mock_db = MagicMock()
    user = {"email": "admin@example.com", "is_admin": True, "token_teams": ["team-1"], "token_use": token_use, "db": mock_db}

    with pytest.raises(HTTPException) as exc:
        await admin.admin_ui(request, "other-team", False, mock_db, user=user)
    assert exc.value.status_code == 403
    request.app.state.templates.TemplateResponse.assert_not_called()


@pytest.mark.asyncio
async def test_admin_ui_preserves_session_banner_and_refresh(monkeypatch):
    """Keep the session dashboard fallback and refresh for authenticated sessions."""
    request = _make_request()
    request.cookies = {"jwt_token": "session-cookie"}
    request.state._jwt_verified_payload = ("session-cookie", {"sub": "admin@example.com", "token_use": "session"})
    db = MagicMock()
    _configure_admin_ui_test_dependencies(monkeypatch)
    teams = AsyncMock()
    teams.get_user_teams.return_value = [SimpleNamespace(id="team-1", name="Team One", type="organization", is_personal=False)]
    teams.get_member_counts_batch_cached.return_value = {"team-1": 1}
    teams.get_user_roles_batch = MagicMock(return_value={"team-1": "owner"})
    monkeypatch.setattr(admin, "TeamManagementService", lambda _db: teams)
    create_jwt = AsyncMock(return_value="jwt")
    monkeypatch.setattr(admin, "create_jwt_token", create_jwt)

    user = {"email": "admin@example.com", "is_admin": True, "token_teams": ["team-1"], "token_use": "session", "db": db}
    response = await admin.admin_ui(request, "other-team", False, db, user=user)
    assert response.status_code == 200
    context = request.app.state.templates.TemplateResponse.call_args.args[2]
    assert context["admin_viewing_non_member_team"] is True
    assert context["selected_team_id"] is None
    assert create_jwt.await_args.args[0]["token_use"] == "session"


@pytest.mark.asyncio
async def test_admin_login_does_not_redirect_scoped_admin_without_dashboard_grant(monkeypatch):
    """Require the scoped dashboard grant before redirecting an admin login."""
    request = _make_request()
    request.cookies = {"jwt_token": "scoped-token"}
    request.query_params = {}
    request.state = SimpleNamespace(token_teams=["team-1"], token_use="api")
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    authenticate = AsyncMock(return_value=SimpleNamespace(email="admin@example.com", is_admin=True))
    monkeypatch.setattr("mcpgateway.auth.validate_token_user", authenticate)
    monkeypatch.setattr(admin, "SessionLocal", MagicMock())
    permission = AsyncMock(return_value=False)
    monkeypatch.setattr(admin, "PermissionService", lambda _db: SimpleNamespace(has_admin_permission=permission))
    response = await admin.admin_login_page(request)
    assert response.status_code == 200
    authenticate.assert_awaited_once_with(request, "scoped-token")
    permission.assert_awaited_once_with("admin@example.com", team_id=None, token_teams=["team-1"], token_use="api")


@pytest.mark.asyncio
async def test_admin_ui_refresh_uses_dict_user_auth_provider(monkeypatch):
    request = _make_request(root_path="/root")
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": True, "auth_provider": "  keycloak  ", "db": mock_db}

    _configure_admin_ui_test_dependencies(monkeypatch)

    create_jwt = AsyncMock(return_value="jwt")
    monkeypatch.setattr(admin, "create_jwt_token", create_jwt)
    mock_db.query.return_value.filter.return_value.first.return_value = None  # no EmailUser row → sub falls back to email

    response = await admin.admin_ui(request, None, False, mock_db, user=user)

    assert isinstance(response, HTMLResponse)
    refreshed_payload = create_jwt.await_args.args[0]
    assert refreshed_payload["sub"] == "user@example.com"
    assert refreshed_payload["auth_provider"] == "keycloak"
    assert refreshed_payload["token_use"] == "session"


@pytest.mark.asyncio
async def test_admin_ui_refresh_uses_object_user_full_name_and_provider(monkeypatch):
    request = _make_request(root_path="/root")
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = SimpleNamespace(email="user@example.com", full_name="Object User", auth_provider=" keycloak ", is_admin=True, db=mock_db)

    _configure_admin_ui_test_dependencies(monkeypatch)

    create_jwt = AsyncMock(return_value="jwt")
    monkeypatch.setattr(admin, "create_jwt_token", create_jwt)
    mock_db.query.return_value.filter.return_value.first.return_value = None  # no EmailUser row → sub falls back to email

    admin_ui_func = _unwrap(admin.admin_ui)
    response = await admin_ui_func(request, None, False, mock_db, user=user)

    assert isinstance(response, HTMLResponse)
    refreshed_payload = create_jwt.await_args.args[0]
    assert refreshed_payload["sub"] == "user@example.com"
    assert refreshed_payload["auth_provider"] == "keycloak"
    assert refreshed_payload["token_use"] == "session"


@pytest.mark.asyncio
async def test_admin_ui_refresh_falls_back_to_top_level_provider_from_existing_cookie(monkeypatch):
    request = _make_request(root_path="/root")
    request.cookies = {"jwt_token": "existing-jwt"}
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": True, "db": mock_db}

    _configure_admin_ui_test_dependencies(monkeypatch)
    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(return_value={"auth_provider": " keycloak "}))
    create_jwt = AsyncMock(return_value="jwt")
    monkeypatch.setattr(admin, "create_jwt_token", create_jwt)

    response = await admin.admin_ui(request, None, False, mock_db, user=user)

    assert isinstance(response, HTMLResponse)
    refreshed_payload = create_jwt.await_args.args[0]
    assert refreshed_payload["auth_provider"] == "keycloak"


@pytest.mark.asyncio
async def test_admin_ui_refresh_provider_lookup_failure_keeps_local_provider(monkeypatch):
    request = _make_request(root_path="/root")
    request.cookies = {"jwt_token": "existing-jwt"}
    mock_db = MagicMock()
    mock_db.commit = MagicMock()
    user = {"email": "user@example.com", "is_admin": True, "db": mock_db}

    _configure_admin_ui_test_dependencies(monkeypatch)
    monkeypatch.setattr(admin, "verify_jwt_token_cached", AsyncMock(side_effect=RuntimeError("boom")))
    create_jwt = AsyncMock(return_value="jwt")
    monkeypatch.setattr(admin, "create_jwt_token", create_jwt)
    mock_db.query.return_value.filter.return_value.first.return_value = None  # no EmailUser row → sub falls back to email

    response = await admin.admin_ui(request, None, False, mock_db, user=user)

    assert isinstance(response, HTMLResponse)
    refreshed_payload = create_jwt.await_args.args[0]
    assert refreshed_payload["sub"] == "user@example.com"
    assert refreshed_payload["auth_provider"] == "local"
    assert refreshed_payload["token_use"] == "session"


@pytest.mark.asyncio
async def test_change_password_required_handler(monkeypatch):
    request = _make_request(root_path="/root")
    mock_db = MagicMock()
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    request.form = AsyncMock(return_value={"current_password": "old"})  # pragma: allowlist secret
    response = await admin.change_password_required_handler(request, mock_db)
    assert "missing_fields" in response.headers["location"]

    request.form = AsyncMock(return_value={"current_password": "old", "new_password": "new1", "confirm_password": "new2"})  # pragma: allowlist secret
    response = await admin.change_password_required_handler(request, mock_db)
    assert "mismatch" in response.headers["location"]

    request.form = AsyncMock(return_value={"current_password": "old", "new_password": "Newpass1!", "confirm_password": "Newpass1!"})  # pragma: allowlist secret
    request.cookies = {"jwt_token": "token"}
    request.headers = {"User-Agent": "TestAgent"}

    user = SimpleNamespace(email="user@example.com")
    monkeypatch.setattr(admin, "get_current_user", AsyncMock(return_value=user))

    auth_service = MagicMock()
    auth_service.change_password = AsyncMock(return_value=True)
    monkeypatch.setattr(admin, "EmailAuthService", lambda db: auth_service)
    monkeypatch.setattr(admin, "create_access_token", AsyncMock(return_value=("newtoken", None)))
    set_cookie = MagicMock()
    monkeypatch.setattr(admin, "set_auth_cookie", set_cookie)

    with patch("sqlalchemy.inspect", return_value=SimpleNamespace(transient=False, detached=False)):
        response = await admin.change_password_required_handler(request, mock_db)

    assert response.headers["location"].endswith("/root/admin")
    assert set_cookie.called


@pytest.mark.asyncio
async def test_admin_create_join_request_team_not_found(monkeypatch):
    request = _make_request()
    mock_db = MagicMock()
    user = {"email": "user@example.com", "db": mock_db}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: _StubTeamService(db, team=None))

    response = await admin.admin_create_join_request("team-1", request, mock_db, user=user)
    assert response.status_code == 404
    assert "Team not found" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_create_join_request_pending(monkeypatch):
    request = _make_request()
    request.form = AsyncMock(return_value={"message": "hello"})
    mock_db = MagicMock()
    user = {"email": "user@example.com", "db": mock_db}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", visibility="public")
    pending = SimpleNamespace(id="req-1", status="pending")
    team_service = _StubTeamService(db=mock_db, team=team, existing_requests=[pending])
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    response = await admin.admin_create_join_request("team-1", request, mock_db, user=user)
    assert response.status_code == 200
    body = _response_text(response)
    assert "pending request" in body
    assert "Cancel Request" in body


@pytest.mark.asyncio
async def test_admin_create_join_request_success(monkeypatch):
    request = _make_request()
    request.form = AsyncMock(return_value={"message": "please add me"})
    mock_db = MagicMock()
    user = {"email": "user@example.com", "db": mock_db}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", visibility="public")
    created = SimpleNamespace(id="req-2")
    team_service = _StubTeamService(db=mock_db, team=team, existing_requests=[], create_request=created)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    response = await admin.admin_create_join_request("team-1", request, mock_db, user=user)
    assert response.status_code == 201
    assert team_service.create_args == ("team-1", "user@example.com", "please add me")
    assert "Join request submitted successfully" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_cancel_join_request_failure(monkeypatch):
    mock_db = MagicMock()
    user = {"email": "user@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    team_service = _StubTeamService(db=mock_db, cancel_ok=False)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    response = await admin.admin_cancel_join_request("team-1", "req-1", db=mock_db, user=user)
    assert response.status_code == 404
    assert "Join request not found or unavailable" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_cancel_join_request_success(monkeypatch):
    mock_db = MagicMock()
    user = {"email": "user@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)
    team_service = _StubTeamService(db=mock_db, cancel_ok=True)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    response = await admin.admin_cancel_join_request("team-1", "req-2", db=mock_db, user=user)
    assert response.status_code == 200
    assert "Request to Join" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_list_join_requests_owner_no_pending(monkeypatch):
    request = _make_request()
    mock_db = MagicMock()
    user = {"email": "owner@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", name="Alpha")
    team_service = _StubTeamService(db=mock_db, team=team, user_role="owner", join_requests=[])
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    request.state.token_teams = ['team-1']
    response = await admin.admin_list_join_requests("team-1", request, db=mock_db, user=user)
    assert response.status_code == 200
    assert "No pending join requests" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_list_join_requests_with_entries(monkeypatch):
    request = _make_request()
    mock_db = MagicMock()
    user = {"email": "owner@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", name="Alpha")
    join_request = SimpleNamespace(
        id="req-9",
        user_email="member@example.com",
        message="hello",
        status="pending",
        requested_at=datetime(2025, 1, 10, 12, 0, 0),
    )
    team_service = _StubTeamService(db=mock_db, team=team, user_role="owner", join_requests=[join_request])
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    request.state.token_teams = ['team-1']
    response = await admin.admin_list_join_requests("team-1", request, db=mock_db, user=user)
    assert response.status_code == 200
    body = _response_text(response)
    assert "member@example.com" in body
    assert "Message: hello" in body
    assert "PENDING" in body


@pytest.mark.asyncio
async def test_admin_approve_join_request_success(monkeypatch):
    mock_db = MagicMock()
    user = {"email": "owner@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    member = SimpleNamespace(user_email="new@example.com")
    team_service = _StubTeamService(db=mock_db, user_role="owner", approve_member=member)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    response = await admin.admin_approve_join_request("team-1", "req-1", db=mock_db, user=user, request=make_test_scope_request(['team-1']))
    assert response.status_code == 200
    assert "Join request approved" in _response_text(response)
    assert "HX-Trigger" in response.headers
    assert team_service.approve_args == ("team-1", "req-1", "owner@example.com")


@pytest.mark.asyncio
async def test_admin_reject_join_request_forwards_team_id(monkeypatch):
    mock_db = MagicMock()
    user = {"email": "owner@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team_service = _StubTeamService(db=mock_db, user_role="owner", reject_ok=True)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    response = await admin.admin_reject_join_request("team-1", "req-1", db=mock_db, user=user, request=make_test_scope_request(['team-1']))
    assert response.status_code == 200
    assert "Join request rejected" in _response_text(response)
    assert team_service.reject_args == ("team-1", "req-1", "owner@example.com")


@pytest.mark.asyncio
async def test_admin_reject_join_request_not_owner(monkeypatch):
    mock_db = MagicMock()
    user = {"email": "viewer@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team_service = _StubTeamService(db=mock_db, user_role="member")
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    response = await admin.admin_reject_join_request("team-1", "req-1", db=mock_db, user=user, request=make_test_scope_request(['team-1']))
    assert response.status_code == 403
    assert "Only team owners can reject join requests" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_leave_team_personal(monkeypatch):
    request = _make_request()
    mock_db = MagicMock()
    user = {"email": "user@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", is_personal=True)
    team_service = _StubTeamService(db=mock_db, team=team, user_role="member")
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    request.state.token_teams = ['team-1']
    response = await admin.admin_leave_team("team-1", request, db=mock_db, user=user)
    assert response.status_code == 400
    assert "Cannot leave your personal team" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_leave_team_last_owner(monkeypatch):
    request = _make_request()
    mock_db = MagicMock()
    user = {"email": "owner@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", is_personal=False)
    team_service = _StubTeamService(db=mock_db, team=team, user_role="owner", owner_count=1)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    request.state.token_teams = ['team-1']
    response = await admin.admin_leave_team("team-1", request, db=mock_db, user=user)
    assert response.status_code == 400
    assert "Cannot leave team as the last owner" in _response_text(response)


@pytest.mark.asyncio
async def test_admin_leave_team_success(monkeypatch):
    request = _make_request()
    mock_db = MagicMock()
    user = {"email": "member@example.com"}
    monkeypatch.setattr(admin.settings, "email_auth_enabled", True)

    team = SimpleNamespace(id="team-1", is_personal=False)
    team_service = _StubTeamService(db=mock_db, team=team, user_role="member", remove_member_ok=True)
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)

    _allow_permissions(monkeypatch)
    request.state.token_teams = ['team-1']
    response = await admin.admin_leave_team("team-1", request, db=mock_db, user=user)
    assert response.status_code == 200
    assert "Successfully left the team" in _response_text(response)


@pytest.mark.asyncio
async def test_generate_unified_teams_view_renders_relationships():
    current_user = SimpleNamespace(email="owner@example.com")

    personal_team = SimpleNamespace(
        id="t-personal",
        name="Personal",
        description="private workspace",
        is_personal=True,
        visibility="private",
        created_by="owner@example.com",
    )
    owner_team = SimpleNamespace(
        id="t-owner",
        name="Owner Team",
        description="desc",
        is_personal=False,
        visibility="public",
        created_by="owner@example.com",
    )
    member_team = SimpleNamespace(
        id="t-member",
        name="Member Team",
        description="member",
        is_personal=False,
        visibility="private",
        created_by="owner@example.com",
    )
    public_pending = SimpleNamespace(
        id="t-public-pending",
        name="Public Pending",
        description="x" * 120,
        is_personal=False,
        visibility="public",
        created_by="owner@example.com",
    )
    public_open = SimpleNamespace(
        id="t-public-open",
        name="Public Open",
        description="Open team",
        is_personal=False,
        visibility="public",
        created_by="owner@example.com",
    )

    class _StubUnifiedTeamService:
        async def get_user_teams(self, _email):
            return [personal_team, owner_team, member_team]

        async def discover_public_teams(self, _email):
            return [public_pending, public_open]

        async def get_member_counts_batch_cached(self, team_ids):
            return {team_id: 3 for team_id in team_ids}

        def get_user_roles_batch(self, _email, team_ids):
            return {team_ids[0]: "owner", team_ids[1]: "owner", team_ids[2]: "member"}

        def get_pending_join_requests_batch(self, _email, team_ids):
            return {public_pending.id: SimpleNamespace(id="req-1")} if public_pending.id in team_ids else {}

    response = await admin._generate_unified_teams_view(_StubUnifiedTeamService(), current_user, "")
    html = response.body.decode()
    assert "PERSONAL" in html
    assert "OWNER" in html
    assert "MEMBER" in html
    assert "CAN JOIN" in html
    assert "Requested to Join" in html
    assert "Request to Join" in html
    assert "Cancel Request" in html
    assert "Personal workspace" in html
    assert "..." in html


@pytest.mark.asyncio
async def test_admin_get_all_team_ids_admin_and_user(monkeypatch):
    mock_db = MagicMock()

    class _StubTeamService:
        async def get_all_team_ids(self, **_kwargs):
            return ["team-1", "team-2"]

        async def get_user_teams(self, _email, include_personal=True):
            return [
                SimpleNamespace(id="team-3", name="Alpha", slug="alpha", is_active=True, visibility="public"),
                SimpleNamespace(id="team-4", name="Beta", slug="beta", is_active=False, visibility="private"),
            ]

    class _StubAuthService:
        def __init__(self, _db):
            self._user = None

        async def get_user_by_email(self, _email):
            return self._user

    auth_service = _StubAuthService(mock_db)
    team_service = _StubTeamService()

    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)
    monkeypatch.setattr(admin, "EmailAuthService", lambda db: auth_service)
    _allow_permissions(monkeypatch)

    auth_service._user = SimpleNamespace(is_admin=True)
    result = await admin.admin_get_all_team_ids(include_inactive=True, visibility=None, q=None, db=mock_db, user={"email": "admin@example.com"}, request=make_test_scope_request(None))
    assert result["team_ids"] == ["team-1", "team-2"]
    assert result["count"] == 2

    auth_service._user = SimpleNamespace(is_admin=False)
    result = await admin.admin_get_all_team_ids(include_inactive=False, visibility="public", q="alp", db=mock_db, user={"email": "user@example.com"}, request=make_test_scope_request(None))
    assert result["team_ids"] == ["team-3"]
    assert result["count"] == 1


@pytest.mark.asyncio
async def test_admin_get_all_team_ids_user_not_found(monkeypatch):
    mock_db = MagicMock()

    class _StubAuthService:
        async def get_user_by_email(self, _email):
            return None

    monkeypatch.setattr(admin, "EmailAuthService", lambda db: _StubAuthService())
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: MagicMock())
    _allow_permissions(monkeypatch)

    result = await admin.admin_get_all_team_ids(db=mock_db, user={"email": "missing@example.com"}, request=make_test_scope_request(None))
    assert result == {"team_ids": [], "count": 0}


@pytest.mark.asyncio
async def test_admin_search_teams_admin_and_user(monkeypatch):
    mock_db = MagicMock()

    class _StubTeamService:
        async def list_teams(self, **_kwargs):
            return {
                "data": [
                    SimpleNamespace(id="t-1", name="Alpha", slug="alpha", description="desc", visibility="public", is_active=True),
                ]
            }

        async def get_user_teams(self, _email, include_personal=True):
            return [
                SimpleNamespace(id="t-2", name="Beta", slug="beta", description="desc", visibility="public", is_active=True),
                SimpleNamespace(id="t-3", name="Gamma", slug="gamma", description="desc", visibility="private", is_active=False),
            ]

    class _StubAuthService:
        def __init__(self, _db):
            self._user = None

        async def get_user_by_email(self, _email):
            return self._user

    auth_service = _StubAuthService(mock_db)
    team_service = _StubTeamService()

    monkeypatch.setattr(admin, "TeamManagementService", lambda db: team_service)
    monkeypatch.setattr(admin, "EmailAuthService", lambda db: auth_service)
    _allow_permissions(monkeypatch)

    auth_service._user = SimpleNamespace(is_admin=True)
    result = await admin.admin_search_teams(q="alp", include_inactive=False, limit=10, visibility=None, db=mock_db, user={"email": "admin@example.com"})
    assert result == [{"id": "t-1", "name": "Alpha", "slug": "alpha", "description": "desc", "visibility": "public", "is_active": True}]

    auth_service._user = SimpleNamespace(is_admin=False)
    result = await admin.admin_search_teams(q="be", include_inactive=False, limit=10, visibility="public", db=mock_db, user={"email": "user@example.com"})
    assert result == [{"id": "t-2", "name": "Beta", "slug": "beta", "description": "desc", "visibility": "public", "is_active": True}]


@pytest.mark.asyncio
async def test_admin_search_teams_user_not_found(monkeypatch):
    mock_db = MagicMock()

    class _StubAuthService:
        async def get_user_by_email(self, _email):
            return None

    monkeypatch.setattr(admin, "EmailAuthService", lambda db: _StubAuthService())
    monkeypatch.setattr(admin, "TeamManagementService", lambda db: MagicMock())
    _allow_permissions(monkeypatch)

    result = await admin.admin_search_teams(db=mock_db, user={"email": "missing@example.com"})
    assert result == []


@pytest.mark.asyncio
async def test_get_user_team_ids_returns_cached_ids_without_service_lookup(monkeypatch):
    class _NoCallTeamService:
        def __init__(self, _db):
            raise AssertionError("TeamManagementService should not be constructed when cache is present")

    monkeypatch.setattr(admin, "TeamManagementService", _NoCallTeamService)
    cached_team_ids = ["team-1", "team-2"]

    result = await admin._get_user_team_ids(user={"email": "user@example.com", "_cached_team_ids": cached_team_ids}, db=MagicMock())

    assert result == cached_team_ids


@pytest.mark.asyncio
async def test_admin_list_servers_returns_paginated(monkeypatch):
    mock_db = MagicMock()
    mock_request = _make_request()
    mock_request.state = SimpleNamespace(token_teams=None)

    mock_server = MagicMock()
    mock_server.model_dump.return_value = {"id": "server-1"}

    pagination = MagicMock()
    pagination.model_dump.return_value = {"page": 1, "per_page": 10}

    links = MagicMock()
    links.model_dump.return_value = {"self": "/admin/servers?page=1&per_page=10"}

    async def _fake_list_servers(**_kwargs):
        return {"data": [mock_server], "pagination": pagination, "links": links}

    monkeypatch.setattr(admin.server_service, "list_servers", _fake_list_servers)

    result = await admin.admin_list_servers(request=mock_request, page=1, per_page=10, include_inactive=False, db=mock_db, user={"email": "user@example.com"})
    assert result["data"] == [{"id": "server-1"}]
    assert result["pagination"] == {"page": 1, "per_page": 10}
    assert result["links"] == {"self": "/admin/servers?page=1&per_page=10"}
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_admin_get_server_success(monkeypatch):
    mock_db = MagicMock()
    mock_server = MagicMock()
    mock_masked = MagicMock()
    mock_masked.model_dump.return_value = {"id": "server-1"}
    mock_server.masked.return_value = mock_masked

    async def _fake_get_server(_db, _server_id, **_kwargs):
        return mock_server

    monkeypatch.setattr(admin.server_service, "get_server", _fake_get_server)

    result = await admin.admin_get_server("server-1", _make_request(), db=mock_db, user={"email": "user@example.com"})
    assert result == {"id": "server-1"}
    mock_server.masked.assert_called_once()
    mock_masked.model_dump.assert_called_once_with(by_alias=True)


@pytest.mark.asyncio
async def test_admin_get_server_not_found(monkeypatch):
    mock_db = MagicMock()

    async def _fake_get_server(_db, _server_id, **_kwargs):
        raise ServerNotFoundError("missing")

    monkeypatch.setattr(admin.server_service, "get_server", _fake_get_server)

    with pytest.raises(HTTPException) as exc:
        await admin.admin_get_server("missing", _make_request(), db=mock_db, user={"email": "user@example.com"})

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_admin_servers_partial_html_render_variants(monkeypatch):
    mock_db = MagicMock()
    request = _make_request()

    class _StubTeamService:
        def __init__(self, _db):
            self._db = _db

        async def get_user_teams(self, _email):
            return [SimpleNamespace(id="team-1")]

    async def _fake_paginate_query(**_kwargs):
        pagination = MagicMock()
        pagination.model_dump.return_value = {"page": 1}
        links = MagicMock()
        links.model_dump.return_value = {"self": "/admin/servers/partial?page=1"}
        return {"data": [MagicMock()], "pagination": pagination, "links": links}

    monkeypatch.setattr(admin, "TeamManagementService", lambda db: _StubTeamService(db))
    monkeypatch.setattr(admin, "paginate_query", _fake_paginate_query)
    monkeypatch.setattr(admin.server_service, "convert_server_to_read", lambda _server, **_kwargs: {"id": "server-1"})

    response = await admin.admin_servers_partial_html(
        request,
        page=1,
        per_page=10,
        include_inactive=False,
        render="controls",
        team_id="team-1",
        db=mock_db,
        user={"email": "user@example.com"},
    )
    assert isinstance(response, HTMLResponse)
    assert request.app.state.templates.TemplateResponse.call_args[0][1] == "pagination_controls.html"

    response = await admin.admin_servers_partial_html(
        request,
        page=1,
        per_page=10,
        include_inactive=False,
        render="selector",
        team_id="team-1",
        db=mock_db,
        user={"email": "user@example.com"},
    )
    assert isinstance(response, HTMLResponse)
    assert request.app.state.templates.TemplateResponse.call_args[0][1] == "servers_selector_items.html"

    response = await admin.admin_servers_partial_html(
        request,
        page=1,
        per_page=10,
        include_inactive=False,
        render=None,
        team_id="team-1",
        db=mock_db,
        user={"email": "user@example.com"},
    )
    assert isinstance(response, HTMLResponse)
    assert request.app.state.templates.TemplateResponse.call_args[0][1] == "servers_partial.html"


# ---------------------------------------------------------------------------
# get_bundle_js_filename
# ---------------------------------------------------------------------------


def _setup_static_dir(tmp_path):
    """Create the static directory under tmp_path and return its path."""
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    return static_dir


def _write_manifest(static_dir, entry):
    """Write a Vite manifest.json with the given entry dict."""
    vite_dir = static_dir / ".vite"
    vite_dir.mkdir(exist_ok=True)
    manifest = {"mcpgateway/admin_ui/index.js": entry}
    (vite_dir / "manifest.json").write_text(json.dumps(manifest))


def test_get_bundle_js_filename_cache_hit(monkeypatch, tmp_path):
    """Cache is warm and the file still exists on disk — returns cached value without any I/O."""
    static_dir = _setup_static_dir(tmp_path)
    (static_dir / "bundle-cached.js").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": "bundle-cached.js"})

    assert admin.get_bundle_js_filename() == "bundle-cached.js"


def test_get_bundle_js_filename_stale_cache_reads_manifest(monkeypatch, tmp_path):
    """Cached filename no longer exists on disk — falls through and reads the manifest."""
    static_dir = _setup_static_dir(tmp_path)
    _write_manifest(static_dir, {"file": "bundle-new.js"})

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": "bundle-stale.js"})  # stale; file absent

    assert admin.get_bundle_js_filename() == "bundle-new.js"
    assert admin._bundle_js_cache["filename"] == "bundle-new.js"


def test_get_bundle_js_filename_reads_manifest(monkeypatch, tmp_path):
    """No cache — reads bundle filename from the Vite manifest and populates the cache."""
    static_dir = _setup_static_dir(tmp_path)
    _write_manifest(static_dir, {"file": "bundle-abc123.js"})

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    result = admin.get_bundle_js_filename()
    assert result == "bundle-abc123.js"
    assert admin._bundle_js_cache["filename"] == "bundle-abc123.js"


def test_get_bundle_js_filename_manifest_missing_entry_key_falls_back_to_glob(monkeypatch, tmp_path):
    """Manifest exists but lacks the expected entry key — falls back to disk scan."""
    static_dir = _setup_static_dir(tmp_path)
    vite_dir = static_dir / ".vite"
    vite_dir.mkdir()
    (vite_dir / "manifest.json").write_text(json.dumps({"other/entry.js": {"file": "other.js"}}))
    (static_dir / "bundle-fallback.js").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    assert admin.get_bundle_js_filename() == "bundle-fallback.js"


def test_get_bundle_js_filename_manifest_missing_file_field_falls_back_to_glob(monkeypatch, tmp_path):
    """Manifest entry exists but has no 'file' field — falls back to disk scan."""
    static_dir = _setup_static_dir(tmp_path)
    _write_manifest(static_dir, {"isEntry": True})  # no 'file' key
    (static_dir / "bundle-fallback.js").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    assert admin.get_bundle_js_filename() == "bundle-fallback.js"


def test_get_bundle_js_filename_no_manifest_falls_back_to_glob(monkeypatch, tmp_path):
    """No manifest file on disk at all — falls back to disk scan."""
    static_dir = _setup_static_dir(tmp_path)
    (static_dir / "bundle-disk.js").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    assert admin.get_bundle_js_filename() == "bundle-disk.js"


def test_get_bundle_js_filename_malformed_manifest_falls_back_to_glob(monkeypatch, tmp_path):
    """Malformed manifest JSON — logs a warning and falls back to disk scan."""
    static_dir = _setup_static_dir(tmp_path)
    vite_dir = static_dir / ".vite"
    vite_dir.mkdir()
    (vite_dir / "manifest.json").write_text("not { valid json <<<")
    (static_dir / "bundle-fallback.js").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    assert admin.get_bundle_js_filename() == "bundle-fallback.js"


def test_get_bundle_js_filename_glob_returns_newest_bundle(monkeypatch, tmp_path):
    """When multiple bundle files exist on disk, the newest by mtime is returned."""
    static_dir = _setup_static_dir(tmp_path)
    old_bundle = static_dir / "bundle-old.js"
    new_bundle = static_dir / "bundle-new.js"
    old_bundle.touch()
    new_bundle.touch()
    # Force a deterministic mtime ordering
    old_time = time.time() - 60
    os.utime(old_bundle, (old_time, old_time))

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    assert admin.get_bundle_js_filename() == "bundle-new.js"


def test_get_bundle_js_filename_no_bundles_returns_empty_string(monkeypatch, tmp_path):
    """No bundle files anywhere — returns empty string."""
    _setup_static_dir(tmp_path)

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_js_cache", {"filename": None})

    assert admin.get_bundle_js_filename() == ""


# ---------------------------------------------------------------------------
# get_bundle_css_files
# ---------------------------------------------------------------------------


def test_get_bundle_css_files_entry_level_css(monkeypatch, tmp_path):
    """Entry has its own 'css' array — returned as-is."""
    static_dir = _setup_static_dir(tmp_path)
    _write_manifest(static_dir, {"file": "bundle-abc123.js", "css": ["assets/index-abc123.css"]})

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == ["assets/index-abc123.css"]
    assert admin._bundle_css_cache["files"] == ["assets/index-abc123.css"]


def test_get_bundle_css_files_walks_chunk_imports(monkeypatch, tmp_path):
    """CSS attached to a statically-imported chunk (e.g. the CodeMirror/Font Awesome vendor
    chunk) must be collected too, not just the top-level entry's own 'css' key."""
    static_dir = _setup_static_dir(tmp_path)
    vite_dir = static_dir / ".vite"
    vite_dir.mkdir()
    manifest = {
        "mcpgateway/admin_ui/index.js": {
            "file": "bundle-abc123.js",
            "css": ["assets/index-abc123.css"],
            "imports": ["_chunk-vendor-editor-xyz.js"],
        },
        "_chunk-vendor-editor-xyz.js": {
            "file": "chunk-vendor-editor-xyz.js",
            "css": ["assets/vendor-editor-xyz.css"],
        },
    }
    (vite_dir / "manifest.json").write_text(json.dumps(manifest))

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    result = admin.get_bundle_css_files()
    assert "assets/index-abc123.css" in result
    assert "assets/vendor-editor-xyz.css" in result


def test_get_bundle_css_files_dedupes(monkeypatch, tmp_path):
    """The same CSS path referenced from multiple chunks is only returned once."""
    static_dir = _setup_static_dir(tmp_path)
    vite_dir = static_dir / ".vite"
    vite_dir.mkdir()
    manifest = {
        "mcpgateway/admin_ui/index.js": {
            "file": "bundle-abc123.js",
            "css": ["assets/shared.css"],
            "imports": ["_chunk-a.js"],
        },
        "_chunk-a.js": {
            "file": "chunk-a.js",
            "css": ["assets/shared.css"],
        },
    }
    (vite_dir / "manifest.json").write_text(json.dumps(manifest))

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == ["assets/shared.css"]


def test_get_bundle_css_files_no_css_returns_empty_list(monkeypatch, tmp_path):
    """Entry has no 'css' key at all — returns an empty list."""
    static_dir = _setup_static_dir(tmp_path)
    _write_manifest(static_dir, {"file": "bundle-abc123.js"})

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == []


def test_get_bundle_css_files_no_manifest_returns_empty_list(monkeypatch, tmp_path):
    """No manifest on disk — returns an empty list rather than raising."""
    _setup_static_dir(tmp_path)

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == []


def test_get_bundle_css_files_malformed_manifest_returns_empty_list(monkeypatch, tmp_path):
    """Malformed manifest JSON — logs a warning and returns an empty list."""
    static_dir = _setup_static_dir(tmp_path)
    vite_dir = static_dir / ".vite"
    vite_dir.mkdir()
    (vite_dir / "manifest.json").write_text("not { valid json <<<")

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == []


def test_get_bundle_css_files_cache_hit(monkeypatch, tmp_path):
    """Cache is warm and every cached file still exists on disk — returns cached value without I/O."""
    static_dir = _setup_static_dir(tmp_path)
    (static_dir / "cached.css").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": ["cached.css"]})

    assert admin.get_bundle_css_files() == ["cached.css"]


def test_get_bundle_css_files_stale_cache_rereads_manifest(monkeypatch, tmp_path):
    """Cached CSS file no longer exists on disk — falls through and rereads the manifest."""
    static_dir = _setup_static_dir(tmp_path)
    _write_manifest(static_dir, {"file": "bundle-new.js", "css": ["assets/new.css"]})

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": ["assets/stale.css"]})  # stale; file absent

    assert admin.get_bundle_css_files() == ["assets/new.css"]


def test_get_bundle_css_files_falls_back_to_disk_scan_when_manifest_missing(monkeypatch, tmp_path):
    """No manifest on disk but assets/*.css exist — falls back to scanning them, like
    get_bundle_js_filename's bundle-*.js disk fallback."""
    static_dir = _setup_static_dir(tmp_path)
    assets_dir = static_dir / "assets"
    assets_dir.mkdir()
    (assets_dir / "index-abc123.css").touch()
    (assets_dir / "vendor-editor-xyz.css").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    result = admin.get_bundle_css_files()
    assert sorted(result) == ["assets/index-abc123.css", "assets/vendor-editor-xyz.css"]


def test_get_bundle_css_files_disk_fallback_excludes_stale_build(monkeypatch, tmp_path):
    """Disk fallback only picks files from the newest build, not leftover CSS from an
    older build that Vite's emptyOutDir:false left behind."""
    static_dir = _setup_static_dir(tmp_path)
    assets_dir = static_dir / "assets"
    assets_dir.mkdir()

    old_css = assets_dir / "index-old111.css"
    old_css.touch()
    old_time = time.time() - 3600
    os.utime(old_css, (old_time, old_time))

    (assets_dir / "index-new222.css").touch()

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == ["assets/index-new222.css"]


def test_get_bundle_css_files_no_manifest_no_assets_returns_empty_list(monkeypatch, tmp_path):
    """Neither manifest nor assets directory exists — returns an empty list rather than raising."""
    _setup_static_dir(tmp_path)

    monkeypatch.setattr(admin, "__file__", str(tmp_path / "admin.py"))
    monkeypatch.setattr(admin, "_bundle_css_cache", {"files": None})

    assert admin.get_bundle_css_files() == []
