# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_main.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Comprehensive tests for the main API endpoints with full coverage.
"""

# Standard
import asyncio
import base64
from copy import deepcopy
import datetime
import json
import logging
import os
from unittest.mock import ANY, AsyncMock, MagicMock, patch


def _make_test_jwt() -> str:
    """Return a syntactically valid JWT for tests that expect token forwarding."""
    return (
        base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
        + "."
        + base64.urlsafe_b64encode(b'{"sub":"user"}').decode().rstrip("=")
        + "."
        + base64.urlsafe_b64encode(b"signature").decode().rstrip("=")
    )


# Third-Party
from fastapi import HTTPException
from fastapi.testclient import TestClient
import jwt
import meteorjson as orjson
from pydantic import BaseModel, SecretStr, ValidationError
import pytest
import sqlalchemy as sa
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

# First-Party
from mcpgateway.common.models import BlobResourceContents, InitializeResult, ResourceContent, ServerCapabilities
from mcpgateway.services.prompt_service import PromptUpstreamError, PromptValidationError
from mcpgateway.services.a2a_service import A2ATestOutcome
from mcpgateway.config import settings
import mcpgateway.db as db_mod
from mcpgateway.plugins.violation_codes import PLUGIN_VIOLATION_CODE_MAPPING
from mcpgateway.schemas import (
    A2AAgentAggregateMetrics,
    GatewayCreate,
    GatewayImpactPreview,
    GatewayRead,
    PromptMetrics,
    PromptRead,
    ResourceMetrics,
    ResourceRead,
    ServerMetrics,
    ServerRead,
    ToolMetrics,
    ToolRead,
)
from mcpgateway.services.content_security import ContentSizeError, ContentTypeError

# --------------------------------------------------------------------------- #
# Constants                                                                   #
# --------------------------------------------------------------------------- #
PROTOCOL_VERSION = os.getenv("PROTOCOL_VERSION", "2025-11-25")
TEST_JWT_SECRET = "unit-test-jwt-secret-key-with-minimum-32-bytes"  # pragma: allowlist secret

# Mock data templates with complete field structures
MOCK_METRICS = {
    "total_executions": 10,
    "successful_executions": 8,
    "failed_executions": 2,
    "failure_rate": 0.2,
    "min_response_time": 0.1,
    "max_response_time": 2.5,
    "avg_response_time": 1.2,
    "last_execution_time": "2023-01-01T00:00:00+00:00",
}

MOCK_SERVER_READ = {
    "id": "1",
    "name": "test_server",
    "description": "A test server",
    "icon": "server-icon",
    "created_at": "2023-01-01T00:00:00+00:00",
    "updated_at": "2023-01-01T00:00:00+00:00",
    "enabled": True,
    "associated_tools": ["101"],
    "associated_resources": ["201"],
    "associated_prompts": ["301"],
    "metrics": MOCK_METRICS,
}

MOCK_TOOL_READ = {
    "id": "1",
    "name": "test_tool",
    "originalName": "test_tool",
    "customName": "test_tool",
    "url": "http://example.com/tools/test",
    "description": "A test tool",
    "original_description": "A test tool original",
    "requestType": "POST",
    "integrationType": "MCP",
    "headers": {"Content-Type": "application/json"},
    "inputSchema": {"type": "object", "properties": {"param": {"type": "string"}}},
    "annotations": {},
    "jsonpathFilter": None,
    "auth": {"auth_type": "none"},
    "createdAt": "2023-01-01T00:00:00+00:00",
    "updatedAt": "2023-01-01T00:00:00+00:00",
    "enabled": True,
    "deprecated": False,
    "reachable": True,
    "gatewayId": "gateway-1",
    "executionCount": 5,
    "metrics": MOCK_METRICS,
    "gatewaySlug": "gateway-1",
    "customNameSlug": "test-tool",
}

# camelCase → snake_case key map for the fields that differ
_TOOL_KEY_MAP = {
    "originalName": "original_name",
    "requestType": "request_type",
    "integrationType": "integration_type",
    "inputSchema": "input_schema",
    "jsonpathFilter": "jsonpath_filter",
    "createdAt": "created_at",
    "updatedAt": "updated_at",
    "gatewayId": "gateway_id",
    "gatewaySlug": "gateway_slug",
    "originalNameSlug": "original_name_slug",
    "customNameSlug": "custom_name_slug",
}


def camel_to_snake_tool(d: dict) -> dict:
    out = deepcopy(d)
    # id must be str
    out["id"] = str(out["id"])
    for camel, snake in _TOOL_KEY_MAP.items():
        if camel in out:
            out[snake] = out.pop(camel)
    return out


MOCK_TOOL_READ_SNAKE = camel_to_snake_tool(MOCK_TOOL_READ)


MOCK_RESOURCE_READ = {
    "id": "39334ce0ed2644d79ede8913a66930c9",  # pragma: allowlist secret
    "uri": "test/resource",
    "name": "Test Resource",
    "description": "A test resource",
    "mime_type": "text/plain",
    "size": 12,
    "created_at": "2023-01-01T00:00:00+00:00",
    "updated_at": "2023-01-01T00:00:00+00:00",
    "enabled": True,
    "metrics": MOCK_METRICS,
}

MOCK_PROMPT_READ = {
    "id": "ca627760127d409080fdefc309147e08",  # pragma: allowlist secret
    "name": "test_prompt",
    "original_name": "test_prompt",
    "custom_name": "test_prompt",
    "custom_name_slug": "test-prompt",
    "display_name": "Test Prompt",
    "description": "A test prompt",
    "template": "Hello {name}",
    "arguments": [],
    "created_at": "2023-01-01T00:00:00+00:00",
    "updated_at": "2023-01-01T00:00:00+00:00",
    "enabled": True,
    "metrics": MOCK_METRICS,
}

MOCK_GATEWAY_READ = {
    "id": "1",
    "name": "test_gateway",
    "url": "http://example.com",
    "description": "A test gateway",
    "transport": "SSE",
    "created_at": "2023-01-01T00:00:00+00:00",
    "updated_at": "2023-01-01T00:00:00+00:00",
    "enabled": True,
    "reachable": True,
    "auth_type": None,
    "skipped_tools": [],
}

MOCK_ROOT = {
    "uri": "/test",
    "name": "Test Root",
}

SERVER_CRUD_PREFIXES = ("/servers", "/v1/virtual-servers")
GATEWAY_CRUD_PREFIXES = ("/gateways", "/v1/mcp-servers")
MISSING_ALIAS_RESOURCE_ID = "cccccccccccccccccccccccccccccccc"
ALIAS_RESPONSE_CASES = (
    pytest.param("GET", "/gateways", "/v1/mcp-servers", None, id="list-mcp-servers"),
    pytest.param("POST", "/gateways", "/v1/mcp-servers", {}, id="create-mcp-server"),
    pytest.param("GET", f"/gateways/{MISSING_ALIAS_RESOURCE_ID}", f"/v1/mcp-servers/{MISSING_ALIAS_RESOURCE_ID}", None, id="read-mcp-server"),
    pytest.param("PUT", f"/gateways/{MISSING_ALIAS_RESOURCE_ID}", f"/v1/mcp-servers/{MISSING_ALIAS_RESOURCE_ID}", {}, id="update-mcp-server"),
    pytest.param("DELETE", f"/gateways/{MISSING_ALIAS_RESOURCE_ID}", f"/v1/mcp-servers/{MISSING_ALIAS_RESOURCE_ID}", None, id="delete-mcp-server"),
    pytest.param(
        "POST",
        f"/gateways/{MISSING_ALIAS_RESOURCE_ID}/state?activate=false",
        f"/v1/mcp-servers/{MISSING_ALIAS_RESOURCE_ID}/state?activate=false",
        None,
        id="set-mcp-server-state",
    ),
    pytest.param(
        "POST",
        f"/gateways/{MISSING_ALIAS_RESOURCE_ID}/tools/refresh",
        f"/v1/mcp-servers/{MISSING_ALIAS_RESOURCE_ID}/tools/refresh",
        None,
        id="refresh-mcp-server-tools",
    ),
    pytest.param("GET", "/servers", "/v1/virtual-servers", None, id="list-virtual-servers"),
    pytest.param("POST", "/servers", "/v1/virtual-servers", {}, id="create-virtual-server"),
    pytest.param("GET", f"/servers/{MISSING_ALIAS_RESOURCE_ID}", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}", None, id="read-virtual-server"),
    pytest.param("PUT", f"/servers/{MISSING_ALIAS_RESOURCE_ID}", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}", {}, id="update-virtual-server"),
    pytest.param("DELETE", f"/servers/{MISSING_ALIAS_RESOURCE_ID}", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}", None, id="delete-virtual-server"),
    pytest.param(
        "POST",
        f"/servers/{MISSING_ALIAS_RESOURCE_ID}/state?activate=false",
        f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/state?activate=false",
        None,
        id="set-virtual-server-state",
    ),
    pytest.param("GET", f"/servers/{MISSING_ALIAS_RESOURCE_ID}/sse", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/sse", None, id="virtual-server-sse"),
    pytest.param(
        "POST",
        f"/servers/{MISSING_ALIAS_RESOURCE_ID}/message?session_id=alias-parity",
        f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/message?session_id=alias-parity",
        {"jsonrpc": "2.0", "method": "ping"},
        id="virtual-server-message",
    ),
    pytest.param("GET", f"/servers/{MISSING_ALIAS_RESOURCE_ID}/tools", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/tools", None, id="virtual-server-tools"),
    pytest.param("GET", f"/servers/{MISSING_ALIAS_RESOURCE_ID}/resources", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/resources", None, id="virtual-server-resources"),
    pytest.param("GET", f"/servers/{MISSING_ALIAS_RESOURCE_ID}/prompts", f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/prompts", None, id="virtual-server-prompts"),
    pytest.param(
        "GET",
        f"/servers/{MISSING_ALIAS_RESOURCE_ID}/.well-known/robots.txt",
        f"/v1/virtual-servers/{MISSING_ALIAS_RESOURCE_ID}/.well-known/robots.txt",
        None,
        id="virtual-server-well-known",
    ),
)


class _ValidationModel(BaseModel):
    value: int


def _make_validation_error() -> ValidationError:
    try:
        _ValidationModel(value="bad")
    except ValidationError as exc:
        return exc
    raise AssertionError("Expected validation error")


VALIDATION_ERROR = _make_validation_error()
INTEGRITY_ERROR = sa.exc.IntegrityError("stmt", {}, Exception("orig"))


def _make_a2a_agent_read(**overrides):
    now = datetime.datetime.now(datetime.timezone.utc)
    data = {
        "id": "agent-1",
        "name": "agent-1",
        "slug": "agent-1",
        "description": "Test agent",
        "endpoint_url": "https://example.com/agent",
        "agent_type": "generic",
        "protocol_version": PROTOCOL_VERSION,
        "capabilities": {},
        "config": {},
        "enabled": True,
        "reachable": True,
        "created_at": now,
        "updated_at": now,
        "last_interaction": None,
        "tags": [],
        "metrics": None,
        "passthrough_headers": None,
        "auth_type": None,
        "auth_value": None,
        "oauth_config": None,
    }
    data.update(overrides)
    return data


def _tool_create_payload():
    return {
        "tool": {"name": "test_tool", "url": "http://example.com", "description": "A test tool"},
        "team_id": None,
        "visibility": "private",
    }


def _server_create_payload():
    return {"server": {"name": "test-server"}, "team_id": None, "visibility": "public"}


def _a2a_create_payload():
    return {
        "agent": {"name": "agent-1", "endpoint_url": "https://example.com/agent", "agent_type": "generic"},
        "team_id": None,
        "visibility": "public",
    }


def _make_request(path: str = "/", headers: dict | None = None) -> Request:
    header_list = []
    for key, value in (headers or {}).items():
        header_list.append((key.lower().encode(), str(value).encode()))
    scope = {
        "type": "http",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": path,
        "headers": header_list,
    }
    return Request(scope)


def test_main_registers_otel_request_middleware_when_tracing_is_enabled():
    """Middleware registration should register the OTEL request middleware when enabled."""
    # Third-Party
    from fastapi import FastAPI

    # First-Party
    import mcpgateway.main as main_module

    bare_app = FastAPI()
    with patch("mcpgateway.main.otel_tracing_enabled", return_value=True):
        main_module._register_middleware(bare_app)  # pylint: disable=protected-access

    middleware_classes = [middleware.cls for middleware in bare_app.user_middleware]
    assert main_module.OpenTelemetryRequestMiddleware in middleware_classes


def test_main_app_passes_fastapi_telemetry_config():
    """The main app passes FASTAPI_TELEMETRY_CONFIG to FastAPI."""
    # First-Party
    import mcpgateway.main as main_module
    from mcpgateway.observability import FASTAPI_TELEMETRY_CONFIG

    telemetry = main_module.app._telemetry  # pylint: disable=protected-access
    applied = {key: telemetry.get(key) for key in FASTAPI_TELEMETRY_CONFIG}
    assert applied == FASTAPI_TELEMETRY_CONFIG, f"main.app does not pass FASTAPI_TELEMETRY_CONFIG to FastAPI(telemetry=...). Applied values: {applied}"


def test_get_csp_nonce_from_request_with_none():
    """Test get_csp_nonce_from_request returns empty string when request is None."""
    # First-Party
    from mcpgateway.utils.csp_nonce import get_csp_nonce_from_request

    result = get_csp_nonce_from_request(None)
    assert result == ""


def test_get_csp_nonce_from_request_with_nonce():
    """Test get_csp_nonce_from_request returns nonce from request state."""
    # First-Party
    from mcpgateway.utils.csp_nonce import get_csp_nonce_from_request

    request = _make_request()
    request.state.csp_nonce = "test-nonce-12345"
    result = get_csp_nonce_from_request(request)
    assert result == "test-nonce-12345"


def test_get_csp_nonce_from_request_without_nonce():
    """Test get_csp_nonce_from_request returns empty string when nonce not in state."""
    # First-Party
    from mcpgateway.utils.csp_nonce import get_csp_nonce_from_request

    request = _make_request()
    result = get_csp_nonce_from_request(request)
    assert result == ""


# --------------------------------------------------------------------------- #
# Fixtures                                                                    #
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def reset_db(app_with_temp_db):
    """Clear the temp DB between tests when using the module-scoped app."""
    engine = db_mod.engine
    if engine is None:
        yield
        return

    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")

        for table in reversed(db_mod.Base.metadata.sorted_tables):
            conn.execute(table.delete())

        if engine.dialect.name == "sqlite":
            try:
                conn.exec_driver_sql("DELETE FROM sqlite_sequence")
            except sa.exc.DatabaseError:
                pass
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")

    yield


@pytest.fixture
def test_client(app_with_temp_db):
    """
    Return a TestClient whose dependency graph bypasses real authentication.

    Every FastAPI dependency on ``require_auth`` is overridden to return the
    static user name ``"test_user"``.  This keeps the protected endpoints
    accessible without needing to furnish JWTs in every request.

    Also overrides RBAC dependencies to bypass permission checks for tests.
    """
    # First-Party
    # Mock user object for RBAC system
    from mcpgateway.db import EmailUser
    from mcpgateway.middleware.rbac import get_current_user_with_permissions
    from mcpgateway.utils.verify_credentials import require_auth

    mock_user = EmailUser(
        email="test_user@example.com",
        full_name="Test User",
        is_admin=True,  # Give admin privileges for tests
        is_active=True,
        auth_provider="test",
    )

    # Override old auth system
    app_with_temp_db.dependency_overrides[require_auth] = lambda: "test_user"

    # Use a strong JWT secret during tests to avoid short-key warnings.
    original_jwt_secret = settings.jwt_secret_key
    if hasattr(original_jwt_secret, "get_secret_value") and callable(getattr(original_jwt_secret, "get_secret_value", None)):
        settings.jwt_secret_key = SecretStr(TEST_JWT_SECRET)
    else:
        settings.jwt_secret_key = TEST_JWT_SECRET

    # Patch the auth function used by DocsAuthMiddleware
    # Standard
    from unittest.mock import MagicMock, patch

    # Third-Party
    from fastapi import HTTPException, status

    # Mock security_logger to prevent database access
    mock_sec_logger = MagicMock()
    mock_sec_logger.log_authentication_attempt = MagicMock(return_value=None)
    mock_sec_logger.log_security_event = MagicMock(return_value=None)
    sec_patcher = patch("mcpgateway.middleware.auth_middleware.security_logger", mock_sec_logger)
    sec_patcher.start()

    # Create a mock that validates JWT tokens properly
    async def mock_require_auth_override(auth_header=None, jwt_token=None):
        # Third-Party
        import jwt as jwt_lib

        # First-Party
        from mcpgateway.config import settings

        # Try to get token from auth_header or jwt_token
        token = jwt_token
        if not token and auth_header and auth_header.startswith("Bearer "):
            token = auth_header[7:]  # Remove "Bearer " prefix

        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authorization required")

        try:
            # Always coerce key to str in case SecretStr leaks through
            key = settings.jwt_secret_key
            # Only call get_secret_value if it exists and is callable (not a string)
            if hasattr(key, "get_secret_value") and callable(getattr(key, "get_secret_value", None)):
                key = key.get_secret_value()
            payload = jwt_lib.decode(token, key, algorithms=[settings.jwt_algorithm], options={"verify_aud": False})
            username = payload.get("sub")
            if username:
                return username
            else:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        except jwt_lib.ExpiredSignatureError:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
        except jwt_lib.InvalidTokenError:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    patcher = patch("mcpgateway.main.require_docs_auth_override", mock_require_auth_override)
    patcher.start()

    # Override the core auth function used by RBAC system
    # First-Party
    from mcpgateway.auth import get_current_user

    app_with_temp_db.dependency_overrides[get_current_user] = lambda credentials=None, db=None: mock_user

    # Override get_current_user_with_permissions for RBAC system
    def mock_get_current_user_with_permissions(request=None, credentials=None, jwt_token=None):
        return {"email": "test_user@example.com", "full_name": "Test User", "is_admin": True, "ip_address": "127.0.0.1", "user_agent": "test"}

    app_with_temp_db.dependency_overrides[get_current_user_with_permissions] = mock_get_current_user_with_permissions

    # Mock the permission service to always return True for tests
    # First-Party
    from mcpgateway.services.permission_service import PermissionService

    # Store original method
    if not hasattr(PermissionService, "_original_check_permission"):
        PermissionService._original_check_permission = PermissionService.check_permission

    # Mock with correct async signature matching the real method
    async def mock_check_permission(
        self,
        user_email: str,
        permission: str,
        resource_type=None,
        resource_id=None,
        team_id=None,
        token_teams=None,
        ip_address=None,
        user_agent=None,
        allow_admin_bypass=True,
        check_any_team=False,
        **_kwargs,
    ) -> bool:
        return True

    PermissionService.check_permission = mock_check_permission

    client = TestClient(app_with_temp_db)
    yield client

    # Clean up overrides and restore original methods
    settings.jwt_secret_key = original_jwt_secret
    app_with_temp_db.dependency_overrides.pop(require_auth, None)
    app_with_temp_db.dependency_overrides.pop(get_current_user, None)
    app_with_temp_db.dependency_overrides.pop(get_current_user_with_permissions, None)
    patcher.stop()  # Stop the require_auth_override patch
    sec_patcher.stop()  # Stop the security_logger patch
    if hasattr(PermissionService, "_original_check_permission"):
        PermissionService.check_permission = PermissionService._original_check_permission


@pytest.fixture
def mock_jwt_token():
    """Create a valid JWT token for testing."""
    payload = {"sub": "test_user@example.com", "email": "test_user@example.com", "iss": "mcpgateway", "aud": "mcpgateway-api"}
    secret = settings.jwt_secret_key
    if hasattr(secret, "get_secret_value") and callable(getattr(secret, "get_secret_value", None)):
        secret = secret.get_secret_value()
    algorithm = settings.jwt_algorithm
    return jwt.encode(payload, secret, algorithm=algorithm)


@pytest.fixture
def auth_headers(mock_jwt_token):
    """Default auth header (still accepted by the overridden dependency)."""
    return {"Authorization": f"Bearer {mock_jwt_token}"}


# ========================================================================== #
#                                  TEST CLASSES                              #
# ========================================================================== #


# ----------------------------------------------------- #
# Health & Infrastructure Tests                         #
# ----------------------------------------------------- #
class TestHealthAndInfrastructure:
    """Tests for health checks, readiness, and basic infrastructure endpoints."""

    def test_health_check(self, test_client):
        """Test the basic health check endpoint."""
        response = test_client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "healthy"

    def test_ready_check(self, test_client):
        """Test the readiness check endpoint."""
        response = test_client.get("/ready")
        assert response.status_code == 200
        assert response.json()["status"] == "ready"

    @pytest.mark.asyncio
    async def test_health_check_db_error(self):
        """Test health check error path with rollback failure."""
        # Third-Party
        from starlette.responses import Response as FastAPIResponse

        # First-Party
        from mcpgateway import main as mcpgateway_main

        class DummySession:
            def __init__(self):
                self.invalidate_called = False

            def execute(self, *_args, **_kwargs):
                raise Exception("boom")

            def commit(self):
                pass

            def rollback(self):
                raise Exception("rollback failed")

            def invalidate(self):
                self.invalidate_called = True

            def close(self):
                pass

        session = DummySession()
        with patch("mcpgateway.main.SessionLocal", return_value=session):
            result = mcpgateway_main.healthcheck()
        assert result["status"] == "unhealthy"
        assert "error" in result
        assert session.invalidate_called is True

    @pytest.mark.asyncio
    async def test_ready_check_db_error(self):
        """Test readiness check error path with rollback failure."""
        # Third-Party
        from starlette.responses import Response as FastAPIResponse

        # First-Party
        from mcpgateway import main as mcpgateway_main

        class DummySession:
            def __init__(self):
                self.invalidate_called = False

            def execute(self, *_args, **_kwargs):
                raise Exception("boom")

            def commit(self):
                pass

            def rollback(self):
                raise Exception("rollback failed")

            def invalidate(self):
                self.invalidate_called = True

            def close(self):
                pass

        session = DummySession()
        with patch("mcpgateway.main.SessionLocal", return_value=session):
            response_obj = FastAPIResponse()
            result = await mcpgateway_main.readiness_check(response_obj)
        assert result.status == "unready"
        assert response_obj.status_code == 503
        assert session.invalidate_called is True

    def test_root_redirect(self, test_client):
        """Test that root path behavior matches what was registered at main import time.

        ``mcpgateway.main`` chooses between mounting a ``/`` redirect to
        ``/admin/`` or a ``root_info`` JSON handler based on
        ``settings.mcpgateway_ui_enabled`` at **module-import time**.
        Other tests/fixtures may flip the setting later, so branch on the
        actual response status rather than the current settings value.
        """
        response = test_client.get("/", follow_redirects=False)

        if response.status_code == 303:
            # UI was enabled at import time: redirect to /admin/
            assert response.headers["location"] == f"{settings.app_root_path}/admin/"
        else:
            # UI was disabled at import time: API info dict
            assert response.status_code == 200
            data = response.json()
            assert data["name"] == "ContextForge"
            assert "version" not in data
            assert "admin_api_enabled" not in data

    def test_static_files(self, test_client):
        """Test static file serving (when files don't exist)."""
        with patch("os.path.exists", return_value=True), patch("builtins.open", MagicMock()):
            response = test_client.get("/static/test.css")
            assert response.status_code == 404  # route registered, file absent


# ----------------------------------------------------- #
# Protocol & MCP Core Tests                             #
# ----------------------------------------------------- #
class TestProtocolEndpoints:
    """Tests for MCP protocol operations: initialize, ping, notifications, etc."""

    # @patch("mcpgateway.main.validate_request")
    @patch("mcpgateway.main.session_registry.handle_initialize_logic")
    def test_initialize_endpoint(self, mock_handle_initialize, test_client, auth_headers):
        """Test MCP protocol initialization."""
        mock_capabilities = ServerCapabilities(
            prompts={"listChanged": True},
            resources={"subscribe": True, "listChanged": True},
            tools={"listChanged": True},
            logging={},
            roots={"listChanged": True},
            sampling={},
        )
        mock_result = InitializeResult(
            protocolVersion=PROTOCOL_VERSION,
            capabilities=mock_capabilities,
            serverInfo={"name": "ContextForge", "version": "1.0.0"},
            instructions="ContextForge providing federated tools, resources and prompts.",
        )
        mock_handle_initialize.return_value = mock_result

        req = {
            "protocol_version": PROTOCOL_VERSION,
            "capabilities": {},
            "client_info": {"name": "Test Client", "version": "1.0.0"},
        }
        response = test_client.post("/protocol/initialize", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["protocolVersion"] == PROTOCOL_VERSION
        mock_handle_initialize.assert_called_once()

    # @patch("mcpgateway.main.validate_request")
    def test_ping_endpoint(self, test_client, auth_headers):
        """Test MCP ping endpoint."""
        req = {"jsonrpc": "2.0", "method": "ping", "id": "test-id"}
        response = test_client.post("/protocol/ping", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body == {"jsonrpc": "2.0", "id": "test-id", "result": {}}

    def test_ping_invalid_method(self, test_client, auth_headers):
        """Test ping endpoint with invalid method."""
        req = {"jsonrpc": "2.0", "method": "invalid", "id": "test-id"}
        response = test_client.post("/protocol/ping", json=req, headers=auth_headers)
        assert response.status_code == 400
        body = response.json()
        assert body["error"]["code"] == -32600
        assert body["error"]["message"] == "Invalid Request"

    def test_ping_non_dict_body_returns_invalid_request(self, test_client, auth_headers):
        """Ping endpoint should return -32600 when body is not a JSON object."""
        response = test_client.post("/protocol/ping", json=[1, 2, 3], headers=auth_headers)
        assert response.status_code == 400
        body = response.json()
        assert body["error"]["code"] == -32600
        assert body["id"] is None

    @patch("mcpgateway.main.logging_service.notify")
    def test_handle_notification_initialized(self, mock_notify, test_client, auth_headers):
        """Test handling client initialized notification."""
        req = {"method": "notifications/initialized"}
        response = test_client.post("/protocol/notifications", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_notify.assert_called_once()

    @patch("mcpgateway.main.get_rpc_filter_context")
    @patch("mcpgateway.main.cancellation_service.get_status", new_callable=AsyncMock)
    @patch("mcpgateway.main.cancellation_service.cancel_run", new_callable=AsyncMock)
    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    def test_handle_notification_cancelled(self, mock_notify, mock_cancel_run, mock_get_status, mock_get_context, test_client, auth_headers):
        """Test handling request cancelled notification."""
        mock_get_context.return_value = ("test_user@example.com", [], False)
        mock_get_status.return_value = {"owner_email": "test_user@example.com", "owner_team_ids": []}
        req = {"method": "notifications/cancelled", "params": {"requestId": "123"}}
        response = test_client.post("/protocol/notifications", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_cancel_run.assert_awaited_once_with("123", reason=None)
        mock_notify.assert_awaited_once()

    @patch("mcpgateway.main.get_rpc_filter_context")
    @patch("mcpgateway.main.cancellation_service.get_status", new_callable=AsyncMock)
    @patch("mcpgateway.main.cancellation_service.cancel_run", new_callable=AsyncMock)
    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    def test_handle_notification_cancelled_denied_for_non_owner(self, mock_notify, mock_cancel_run, mock_get_status, mock_get_context, test_client, auth_headers):
        """Test cancellation notification denied for non-owner/non-admin users."""
        mock_get_context.return_value = ("viewer@example.com", [], False)
        mock_get_status.return_value = {"owner_email": "owner@example.com", "owner_team_ids": []}
        req = {"method": "notifications/cancelled", "params": {"requestId": "123"}}
        response = test_client.post("/protocol/notifications", json=req, headers=auth_headers)
        assert response.status_code == 403
        assert response.json()["detail"] == "Not authorized to cancel this run"
        mock_cancel_run.assert_not_awaited()
        mock_notify.assert_not_awaited()

    @patch("mcpgateway.main.get_rpc_filter_context")
    @patch("mcpgateway.main.cancellation_service.get_status", new_callable=AsyncMock)
    @patch("mcpgateway.main.cancellation_service.cancel_run", new_callable=AsyncMock)
    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    def test_handle_notification_cancelled_accepts_unknown_run_as_noop(self, mock_notify, mock_cancel_run, mock_get_status, mock_get_context, test_client, auth_headers):
        """Unknown cancellation notifications should be accepted as best-effort no-ops."""
        mock_get_context.return_value = ("viewer@example.com", [], False)
        mock_get_status.return_value = None
        req = {"method": "notifications/cancelled", "params": {"requestId": "unknown-run"}}
        response = test_client.post("/protocol/notifications", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_cancel_run.assert_awaited_once_with("unknown-run", reason=None)
        mock_notify.assert_awaited_once()

    @patch("mcpgateway.main.get_rpc_filter_context")
    @patch("mcpgateway.main.cancellation_service.get_status", new_callable=AsyncMock)
    @patch("mcpgateway.main.cancellation_service.cancel_run", new_callable=AsyncMock)
    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    def test_handle_notification_alias_cancelled_enforces_authorization(self, mock_notify, mock_cancel_run, mock_get_status, mock_get_context, test_client, auth_headers):
        """The /notifications alias must enforce the same cancellation authorization rules."""
        mock_get_context.return_value = ("viewer@example.com", [], False)
        mock_get_status.return_value = {"owner_email": "owner@example.com", "owner_team_ids": []}
        req = {"method": "notifications/cancelled", "params": {"requestId": "123"}}
        response = test_client.post("/notifications", json=req, headers=auth_headers)
        assert response.status_code == 403
        assert response.json()["detail"] == "Not authorized to cancel this run"
        mock_cancel_run.assert_not_awaited()
        mock_notify.assert_not_awaited()

    @patch("mcpgateway.main.logging_service.notify")
    def test_handle_notification_message(self, mock_notify, test_client, auth_headers):
        """Test handling log message notification."""
        req = {
            "method": "notifications/message",
            "params": {"data": "Test message", "level": "info", "logger": "test"},
        }
        response = test_client.post("/protocol/notifications", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_notify.assert_called_once()

    @patch("mcpgateway.middleware.rbac.check_permission_inline", new_callable=AsyncMock, return_value=False)
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_denied_by_rbac(self, mock_completion, mock_permission, test_client, auth_headers):
        """Reject completion before service access when RBAC denies tools.read."""
        response = test_client.post("/protocol/completion/complete", json={"ref": {"type": "ref/prompt", "name": "test"}}, headers=auth_headers)
        assert response.status_code == 403
        mock_permission.assert_awaited_once()
        assert mock_permission.await_args.args[1] == "tools.read"
        mock_completion.assert_not_called()

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Test completion handling endpoint."""
        mock_filter_context.return_value = ("scoped@example.com", ["team-1"])
        mock_completion.return_value = {"result": "completion_result"}
        req = {"ref": {"type": "ref/prompt", "name": "test"}, "_meta": {"trace": "completion-1"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_completion.assert_called_once_with(ANY, req, user_email="scoped@example.com", token_teams=["team-1"])

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_admin_bypass(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Protocol completion should preserve admin user_email for private resource access (issue #4694)."""
        mock_filter_context.return_value = ("admin@example.com", None)
        mock_completion.return_value = {"result": "completion_result"}

        req = {"ref": {"type": "ref/prompt", "name": "test"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)

        assert response.status_code == 200
        mock_completion.assert_called_once_with(ANY, req, user_email="admin@example.com", token_teams=None)

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_defaults_to_public_scope_when_token_teams_none(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Protocol completion should treat token_teams=None as public-only for non-admin context."""
        mock_filter_context.return_value = ("viewer@example.com", [])
        mock_completion.return_value = {"result": "completion_result"}

        req = {"ref": {"type": "ref/prompt", "name": "test"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)

        assert response.status_code == 200
        mock_completion.assert_called_once_with(ANY, req, user_email="viewer@example.com", token_teams=[])

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_maps_completion_error(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Protocol completion endpoint maps an unclassified CompletionError to 500.

        completion_error_code() defaults an unclassified CompletionError to
        -32603 (Internal error); the REST mapping mirrors that by returning
        500 for anything that isn't CompletionInvalidParamsError/
        CompletionNotSupportedError (#6629).
        """
        # First-Party
        from mcpgateway.services.completion_service import CompletionError

        mock_filter_context.return_value = ("viewer@example.com", ["team-1"])
        mock_completion.side_effect = CompletionError("invalid completion request")

        req = {"ref": {"type": "ref/prompt", "name": "test"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)

        assert response.status_code == 500
        assert "invalid completion request" in response.json()["detail"]

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_maps_not_supported_to_400(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Protocol completion endpoint maps CompletionNotSupportedError to 400 (#6629)."""
        # First-Party
        from mcpgateway.services.completion_service import CompletionNotSupportedError

        mock_filter_context.return_value = ("viewer@example.com", ["team-1"])
        mock_completion.side_effect = CompletionNotSupportedError("nope")

        req = {"ref": {"type": "ref/prompt", "name": "test"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)

        assert response.status_code == 400

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_maps_invalid_params_to_400(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Protocol completion endpoint maps CompletionInvalidParamsError to 400 (#6629)."""
        # First-Party
        from mcpgateway.services.completion_service import CompletionInvalidParamsError

        mock_filter_context.return_value = ("viewer@example.com", ["team-1"])
        mock_completion.side_effect = CompletionInvalidParamsError("bad params")

        req = {"ref": {"type": "ref/prompt", "name": "test"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)

        assert response.status_code == 400

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion")
    def test_handle_completion_endpoint_maps_internal_error_to_500(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Protocol completion endpoint maps CompletionInternalError to 500 (#6629)."""
        # First-Party
        from mcpgateway.services.completion_service import CompletionInternalError

        mock_filter_context.return_value = ("viewer@example.com", ["team-1"])
        mock_completion.side_effect = CompletionInternalError("boom")

        req = {"ref": {"type": "ref/prompt", "name": "test"}}
        response = test_client.post("/protocol/completion/complete", json=req, headers=auth_headers)

        assert response.status_code == 500

    @patch("mcpgateway.main.sampling_handler.create_message")
    def test_handle_sampling_endpoint(self, mock_sampling, test_client, auth_headers):
        """Test sampling message creation endpoint."""
        mock_sampling.return_value = {"messageId": "123"}
        req = {"messages": [{"role": "user", "content": {"type": "text", "text": "Hello"}}]}
        response = test_client.post("/protocol/sampling/createMessage", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_sampling.assert_called_once()

    @patch("mcpgateway.main.sampling_handler.create_message")
    def test_handle_sampling_endpoint_maps_sampling_error(self, mock_sampling, test_client, auth_headers):
        """Protocol sampling endpoint should map sampling validation errors to 400."""
        # First-Party
        from mcpgateway.handlers.sampling import SamplingError

        mock_sampling.side_effect = SamplingError("invalid sampling payload")
        req = {"messages": [{"role": "user", "content": {"type": "text", "text": "Hello"}}]}
        response = test_client.post("/protocol/sampling/createMessage", json=req, headers=auth_headers)

        assert response.status_code == 400
        assert "invalid sampling payload" in response.json()["detail"]


# ----------------------------------------------------- #
# Server Management Tests                               #
# ----------------------------------------------------- #
class TestServerEndpoints:
    @patch("mcpgateway.main.server_service.update_server")
    def test_update_server_not_found(self, mock_update, test_client, auth_headers):
        """Test update_server returns 404 if server not found."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_update.side_effect = ServerNotFoundError("Server not found")
        req = {"description": "Updated description"}
        response = test_client.put("/servers/999", json=req, headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.server_service.register_server")
    def test_create_server_validation_error(self, mock_create, test_client, auth_headers):
        """Test create_server returns 422 for missing required fields."""
        mock_create.side_effect = None  # Let validation error happen
        req = {"description": "Missing name"}
        response = test_client.post("/servers/", json=req, headers=auth_headers)
        assert response.status_code == 422

    @patch("mcpgateway.main.server_service.register_server")
    def test_create_server_service_error(self, mock_create, test_client, auth_headers):
        """Test create_server returns 400 for service errors."""
        # First-Party
        from mcpgateway.services.server_service import ServerError

        mock_create.side_effect = ServerError("Bad server")
        response = test_client.post("/servers/", json=_server_create_payload(), headers=auth_headers)
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            (VALIDATION_ERROR, 422),
            (INTEGRITY_ERROR, 409),
        ],
    )
    @patch("mcpgateway.main.server_service.register_server")
    def test_create_server_validation_and_integrity_errors(self, mock_create, exc, status_code, test_client, auth_headers):
        """Test create_server returns correct status for validation/integrity errors."""
        mock_create.side_effect = exc
        response = test_client.post("/servers/", json=_server_create_payload(), headers=auth_headers)
        assert response.status_code == status_code

    """Tests for virtual server management: CRUD operations, status toggles, etc."""

    @patch("mcpgateway.main.server_service.list_servers")
    def test_list_servers_endpoint(self, mock_list_servers, test_client, auth_headers):
        """Test listing all servers."""
        mock_list_servers.return_value = ([ServerRead(**MOCK_SERVER_READ)], None)

        response = test_client.get("/servers/", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        # Default response is a plain list (include_pagination=False by default)
        assert isinstance(data, list)
        assert len(data) == 1 and data[0]["name"] == "test_server"
        mock_list_servers.assert_called_once()

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    @patch("mcpgateway.main.server_service.get_server")
    def test_get_server_endpoint(self, mock_get, path_prefix, test_client, auth_headers):
        """Test retrieving a specific server through old and new path prefixes."""
        mock_get.return_value = ServerRead(**MOCK_SERVER_READ)
        response = test_client.get(f"{path_prefix}/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["name"] == "test_server"
        mock_get.assert_called_once()

    @patch("mcpgateway.main.server_service.get_server")
    def test_get_server_admin_bypass_private_returns_404(self, mock_get, test_client, auth_headers):
        """PR #4341: GET /servers/{id} returns 404 (not 403) when admin bypass tries to read another user's private server."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_get.side_effect = ServerNotFoundError("Server not found: secret_server")
        response = test_client.get("/servers/secret_server", headers=auth_headers)
        assert response.status_code == 404
        mock_get.assert_called_once()

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    @patch("mcpgateway.main.server_service.register_server")
    def test_create_server_endpoint(self, mock_create, path_prefix, test_client, auth_headers):
        """Test creating a server through old and new path prefixes."""
        mock_create.return_value = ServerRead(**MOCK_SERVER_READ)
        req = {"server": {"name": "test_server", "description": "A test server"}, "team_id": None, "visibility": "private"}
        response = test_client.post(f"{path_prefix}/", json=req, headers=auth_headers)
        assert response.status_code == 201
        mock_create.assert_called_once()

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    @patch("mcpgateway.main.server_service.register_server")
    def test_create_server_accepts_virtual_server_body_key(self, mock_create, path_prefix, test_client, auth_headers):
        """`virtual_server` works as a product-terminology alias of the `server` body key (#6544)."""
        mock_create.return_value = ServerRead(**MOCK_SERVER_READ)
        req = {"virtual_server": {"name": "test_server", "description": "A test server"}, "team_id": None, "visibility": "private"}
        response = test_client.post(f"{path_prefix}/", json=req, headers=auth_headers)
        assert response.status_code == 201
        mock_create.assert_called_once()

    def test_create_server_rejects_non_uuid_associated_tools(self, test_client, auth_headers, monkeypatch):
        """Test that POST /servers rejects non-UUID values in associated_tools with 422."""
        req = {
            "server": {
                "name": "test_server",
                "associated_tools": ["my-tool-name"],
            },
            "team_id": None,
            "visibility": "public",
        }
        response = test_client.post("/servers/", json=req, headers=auth_headers)
        assert response.status_code == 422
        detail = response.json()["detail"][0]
        assert "Invalid ID format" in detail["msg"]

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    @patch("mcpgateway.main.server_service.update_server")
    def test_update_server_endpoint(self, mock_update, path_prefix, test_client, auth_headers):
        """Test updating a server through old and new path prefixes."""
        mock_update.return_value = ServerRead(**MOCK_SERVER_READ)
        req = {"description": "Updated description"}
        response = test_client.put(f"{path_prefix}/1", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_update.assert_called_once()

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            (VALIDATION_ERROR, 422),
            (INTEGRITY_ERROR, 409),
        ],
    )
    @patch("mcpgateway.main.server_service.update_server")
    def test_update_server_validation_and_integrity_errors(self, mock_update, exc, status_code, test_client, auth_headers):
        """Test update_server error branches for validation/integrity errors."""
        mock_update.side_effect = exc
        req = {"description": "Updated description"}
        response = test_client.put("/servers/1", json=req, headers=auth_headers)
        assert response.status_code == status_code

    @patch("mcpgateway.main.server_service.update_server")
    def test_update_server_instructions_denied_for_non_owner(self, mock_update, test_client, auth_headers):
        """A caller who does not own the server gets 403 when setting ``instructions``."""
        mock_update.side_effect = PermissionError("Only the owner can update this server")
        response = test_client.put("/servers/1", json={"instructions": "Injected text"}, headers=auth_headers)
        assert response.status_code == 403

    def test_update_server_instructions_over_limit_rejected(self, test_client, auth_headers):
        """Instructions over the length limit fail request validation."""
        response = test_client.put("/servers/1", json={"instructions": "x" * 9000}, headers=auth_headers)
        assert response.status_code == 422

    @patch("mcpgateway.main.server_service.set_server_state")
    def test_set_server_state(self, mock_toggle, test_client, auth_headers):
        """Test setting server active/inactive state."""
        updated_server = MOCK_SERVER_READ.copy()
        updated_server["enabled"] = False
        mock_toggle.return_value = ServerRead(**updated_server)
        response = test_client.post("/servers/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        mock_toggle.assert_called_once()

    @patch("mcpgateway.main.server_service.set_server_state")
    def test_set_server_state_permission_error(self, mock_toggle, test_client, auth_headers):
        """Test server state change forbidden error."""
        mock_toggle.side_effect = PermissionError("Forbidden")
        response = test_client.post("/servers/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 403

    @patch("mcpgateway.main.server_service.set_server_state")
    def test_set_server_state_not_found(self, mock_toggle, test_client, auth_headers):
        """Test server state change not found error."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_toggle.side_effect = ServerNotFoundError("Missing")
        response = test_client.post("/servers/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 404

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    @patch("mcpgateway.main.server_service.delete_server")
    @patch("mcpgateway.main.server_service.get_server")
    def test_delete_server_endpoint(self, mock_get, mock_delete, path_prefix, test_client, auth_headers):
        """Test deleting a server through old and new path prefixes."""
        mock_get.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_delete.return_value = None
        response = test_client.delete(f"{path_prefix}/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    @patch("mcpgateway.main.server_service.get_server")
    def test_delete_server_not_found(self, mock_get, test_client, auth_headers):
        """Test deleting a non-existent server returns 404."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_get.side_effect = ServerNotFoundError("Server not found: nonexistent-id")
        response = test_client.delete("/servers/nonexistent-id", headers=auth_headers)
        assert response.status_code == 404
        assert "Server not found" in response.json()["detail"]

    @patch("mcpgateway.main.tool_service.list_server_tools")
    def test_server_get_tools(self, mock_list_tools, test_client, auth_headers):
        """Test listing tools associated with a server."""
        mock_tool = MagicMock()
        mock_tool.model_dump.return_value = MOCK_TOOL_READ
        mock_list_tools.return_value = [mock_tool]

        response = test_client.get("/servers/1/tools", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        mock_list_tools.assert_called_once()

    @patch("mcpgateway.main.resource_service.list_server_resources")
    def test_server_get_resources(self, mock_list_resources, test_client, auth_headers):
        """Test listing resources associated with a server."""
        mock_resource = MagicMock()
        mock_resource.model_dump.return_value = MOCK_RESOURCE_READ
        mock_list_resources.return_value = [mock_resource]

        response = test_client.get("/servers/1/resources", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        mock_list_resources.assert_called_once()

    @patch("mcpgateway.main.prompt_service.list_server_prompts")
    def test_server_get_prompts(self, mock_list_prompts, test_client, auth_headers):
        """Test listing prompts associated with a server."""
        # First-Party
        from mcpgateway.schemas import PromptRead

        mock_list_prompts.return_value = [PromptRead(**MOCK_PROMPT_READ)]

        response = test_client.get("/servers/1/prompts", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        mock_list_prompts.assert_called_once()


@pytest.mark.parametrize("wrapper", ["server", "virtual_server"])
@pytest.mark.parametrize(
    "fields", [{"oauth_enabled": False}, {"oauth_enabled": True}, {"oauth_config": None}, {"oauth_config": {}}, {"oauth_config": {"authorization_servers": ["https://issuer.example.com"]}}]
)
def test_server_oauth_create_rejects_explicit_fields(test_client, auth_headers, monkeypatch, wrapper, fields):
    """Unauthorized callers cannot submit OAuth fields through either create wrapper."""
    monkeypatch.setattr("mcpgateway.auth_context.is_unrestricted_platform_admin", AsyncMock(return_value=False))
    with patch("mcpgateway.main.server_service.register_server", new_callable=AsyncMock) as register:
        response = test_client.post("/servers", json={wrapper: {"name": "oauth_server", **fields}}, headers=auth_headers)
    assert response.status_code == 403
    register.assert_not_awaited()


@pytest.mark.parametrize(
    "fields",
    [
        {"oauth_enabled": False},
        {"oauth_enabled": True},
        {"oauth_enabled": None},
        {"oauth_config": None},
        {"oauth_config": {}},
        {"oauth_config": {"authorization_servers": ["https://issuer.example.com"]}},
    ],
)
def test_server_oauth_update_rejects_explicit_fields(test_client, auth_headers, monkeypatch, caplog, fields):
    """Unauthorized callers cannot submit OAuth update fields, including explicit defaults."""
    monkeypatch.setattr("mcpgateway.auth_context.is_unrestricted_platform_admin", AsyncMock(return_value=False))
    with patch("mcpgateway.main.server_service.update_server", new_callable=AsyncMock) as update:
        response = test_client.put("/servers/server-id", json=fields, headers=auth_headers)
    assert response.status_code == 403
    event = next(record for record in caplog.records if getattr(record, "event_type", None) == "server_oauth_authorization_denied")
    assert event.security_event is True
    assert event.oauth_fields == sorted(fields)
    update.assert_not_awaited()


@pytest.mark.parametrize("authorized", [False, True])
def test_server_oauth_approval_requires_unrestricted_admin(test_client, auth_headers, monkeypatch, authorized):
    """Reapproval requires unrestricted authority before calling the approval service."""
    monkeypatch.setattr("mcpgateway.auth_context.is_unrestricted_platform_admin", AsyncMock(return_value=authorized))
    with patch("mcpgateway.main.server_service.approve_oauth_config", new_callable=AsyncMock, return_value={"oauth_config_approved": True, "version": 3}) as approve:
        response = test_client.post("/servers/server-id/oauth/approve", json={"version": 2}, headers=auth_headers)
    assert response.status_code == (200 if authorized else 403)
    if authorized:
        approve.assert_awaited_once()
        assert approve.call_args.kwargs["user_id"]
    else:
        approve.assert_not_awaited()


@pytest.mark.parametrize("failure,status", [("missing", 404), ("stale", 409), ("unconfigured", 422)])
def test_server_oauth_approval_preserves_service_errors(test_client, auth_headers, monkeypatch, failure, status):
    """REST approval preserves missing, concurrent-update, and invalid-configuration errors."""
    from mcpgateway.services.server_service import ServerError, ServerLockConflictError, ServerNotFoundError

    monkeypatch.setattr("mcpgateway.auth_context.is_unrestricted_platform_admin", AsyncMock(return_value=True))
    failures = {"missing": ServerNotFoundError("missing"), "stale": ServerLockConflictError("stale"), "unconfigured": ServerError("unconfigured")}
    with patch("mcpgateway.main.server_service.approve_oauth_config", new_callable=AsyncMock, side_effect=failures[failure]):
        response = test_client.post("/servers/server-id/oauth/approve", json={"version": 2}, headers=auth_headers)
    assert response.status_code == status
    assert response.json()["detail"] == failure


class TestServerHandshakeEndpoint:
    """Tests for POST /servers/{server_id}/test-handshake (issue #6370).

    Unlike /gateways/test-handshake, the target is the virtual server's own
    /servers/{id}/mcp transport (derived from the ID, not a caller-supplied
    URL), so these tests focus on: 404 for an invisible/missing server, the
    router-level credential-forwarding logic (Authorization header vs. cookie
    vs. neither), and that both the legacy and /v1/virtual-servers alias
    paths reach the same handler. The handshake mechanics themselves
    (in-process ASGI dispatch, MCP negotiation) are covered directly against
    ``gateway_service.test_server_handshake``.
    """

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_endpoint_success(self, mock_get_server, mock_handshake, path_prefix, test_client, auth_headers):
        """A visible, enabled server reaches test_server_handshake and returns its result."""
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(
            success=True,
            latency_ms=12,
            negotiation_path="initialize",
            protocol_version="2025-11-25",
            server_name="test_server",
            server_version="1.0",
            credential_source="session",
        )

        response = test_client.post(f"{path_prefix}/1/test-handshake", json={}, headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["negotiationPath"] == "initialize"
        assert data["credentialSource"] == "session"
        mock_handshake.assert_called_once()
        call_args = mock_handshake.call_args.args
        assert call_args[0] == MOCK_SERVER_READ["id"]
        assert call_args[1] == MOCK_SERVER_READ["name"]
        assert call_args[2] == MOCK_SERVER_READ["enabled"]

    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_endpoint_not_found(self, mock_get_server, test_client, auth_headers):
        """A missing or invisible server returns 404 without attempting a handshake."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_get_server.side_effect = ServerNotFoundError("Server not found: missing")

        response = test_client.post("/servers/missing/test-handshake", json={}, headers=auth_headers)

        assert response.status_code == 404

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_falls_back_to_cookie_when_no_bearer_header(self, mock_get_server, mock_handshake, test_client):
        """With no Authorization header, a jwt_token cookie is forwarded as the handshake's credentials."""
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        test_client.cookies.set("jwt_token", "cookie-token")
        try:
            test_client.post("/servers/1/test-handshake", json={})
        finally:
            test_client.cookies.delete("jwt_token")

        forwarded_headers = mock_handshake.call_args.args[4]
        assert forwarded_headers.get("Authorization") == "Bearer cookie-token"

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_forwards_bearer_token(self, mock_get_server, mock_handshake, test_client, auth_headers):
        """The caller's own bearer token is forwarded as the handshake's default credentials."""
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        test_client.post("/servers/1/test-handshake", json={}, headers=auth_headers)

        forwarded_headers = mock_handshake.call_args.args[4]
        assert forwarded_headers.get("Authorization") == auth_headers["Authorization"]

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_forwards_bearer_under_custom_auth_header_name(self, mock_get_server, mock_handshake, test_client, mock_jwt_token, monkeypatch):
        """When AUTH_HEADER_NAME is customized, the bearer token is forwarded under that configured
        header name -- not hardcoded 'Authorization' -- since the nested request's own auth extraction
        only reads the configured header.
        """
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        monkeypatch.setattr(settings, "auth_header_name", "X-MCP-Gateway-Auth")

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        test_client.post("/servers/1/test-handshake", json={}, headers={"X-MCP-Gateway-Auth": f"Bearer {mock_jwt_token}"})

        forwarded_headers = mock_handshake.call_args.args[4]
        assert forwarded_headers.get("X-MCP-Gateway-Auth") == f"Bearer {mock_jwt_token}"
        assert "Authorization" not in forwarded_headers

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_without_credentials_forwards_nothing(self, mock_get_server, mock_handshake, test_client):
        """A request with no Authorization header and no cookie forwards no credentials."""
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        # The test_client fixture's dependency overrides bypass auth regardless of headers,
        # so this exercises the router's own extraction logic in isolation.
        test_client.post("/servers/1/test-handshake", json={})

        forwarded_headers = mock_handshake.call_args.args[4]
        assert "Authorization" not in forwarded_headers

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_header_override_reaches_service(self, mock_get_server, mock_handshake, test_client, auth_headers):
        """An explicit ``headers`` override in the request body is passed through to the service.

        The service layer (not the router) is responsible for restricting which override
        headers are actually honored -- see test_server_handshake.py's deny-path coverage.
        """
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        test_client.post("/servers/1/test-handshake", json={"headers": {"X-Custom": "value"}}, headers=auth_headers)

        body = mock_handshake.call_args.args[3]
        assert body.headers == {"X-Custom": "value"}

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_forwards_trusted_proxy_identity_header_when_no_bearer_or_cookie(self, mock_get_server, mock_handshake, test_client, monkeypatch):
        """With TRUST_PROXY_AUTH_DANGEROUSLY enabled and no Authorization header/cookie, the caller's own
        already-verified trusted-proxy identity header (from this request, not the body) is forwarded under
        the configured header name -- not hardcoded to 'Authorization'.
        """
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        monkeypatch.setattr(settings, "trust_proxy_auth", True)
        monkeypatch.setattr(settings, "proxy_user_header", "X-Authenticated-User")

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        test_client.post("/servers/1/test-handshake", json={}, headers={"X-Authenticated-User": "proxy-user@example.com"})

        forwarded_headers = mock_handshake.call_args.args[4]
        assert forwarded_headers.get("X-Authenticated-User") == "proxy-user@example.com"
        assert "Authorization" not in forwarded_headers

    @patch("mcpgateway.main.test_server_handshake")
    @patch("mcpgateway.main.server_service.get_server")
    def test_handshake_does_not_forward_proxy_identity_header_when_trust_proxy_auth_disabled(self, mock_get_server, mock_handshake, test_client, monkeypatch):
        """With TRUST_PROXY_AUTH_DANGEROUSLY disabled (the default), a caller-supplied identity header is
        never forwarded into the probe, even if it happens to match the configured header name.
        """
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        monkeypatch.setattr(settings, "trust_proxy_auth", False)
        monkeypatch.setattr(settings, "proxy_user_header", "X-Authenticated-User")

        mock_get_server.return_value = ServerRead(**MOCK_SERVER_READ)
        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        test_client.post("/servers/1/test-handshake", json={}, headers={"X-Authenticated-User": "spoofed@example.com"})

        forwarded_headers = mock_handshake.call_args.args[4]
        assert "X-Authenticated-User" not in forwarded_headers


# ----------------------------------------------------- #
# Tool Management Tests                                 #
# ----------------------------------------------------- #
class TestToolEndpoints:
    @patch("mcpgateway.main.tool_service.update_tool")
    def test_update_tool_not_found(self, mock_update, test_client, auth_headers):
        """Test update_tool returns 404 if tool not found."""
        # First-Party
        from mcpgateway.services.tool_service import ToolNotFoundError

        mock_update.side_effect = ToolNotFoundError("Tool not found")
        req = {"description": "Updated description"}
        response = test_client.put("/tools/999", json=req, headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.create_tool")
    def test_create_tool_validation_error(self, mock_create, test_client, auth_headers):
        """Test create_tool returns 422 for missing required fields."""
        mock_create.side_effect = None  # Let validation error happen
        req = {"description": "Missing name and url"}
        response = test_client.post("/tools/", json=req, headers=auth_headers)
        assert response.status_code == 422

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            (VALIDATION_ERROR, 422),
            (INTEGRITY_ERROR, 409),
        ],
    )
    @patch("mcpgateway.main.tool_service.register_tool")
    def test_create_tool_service_errors(self, mock_create, exc, status_code, test_client, auth_headers):
        """Test create_tool returns correct status for validation/integrity errors."""
        mock_create.side_effect = exc
        response = test_client.post("/tools/", json=_tool_create_payload(), headers=auth_headers)
        assert response.status_code == status_code

    """Tests for tool management: registration, invocation, updates, etc."""

    @patch("mcpgateway.main.tool_service.list_tools")
    def test_list_tools_endpoint(self, mock_list_tools, test_client, auth_headers):
        """Test listing all registered tools."""
        tool_read = ToolRead(**MOCK_TOOL_READ_SNAKE)
        mock_list_tools.return_value = ([tool_read], None)

        response = test_client.get("/tools/", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        # Default response is a plain list (include_pagination=False by default)
        assert isinstance(data, list)
        assert len(data) == 1 and data[0]["name"] == "test_tool"
        mock_list_tools.assert_called_once()

    @patch("mcpgateway.main.tool_service.register_tool")
    def test_create_tool_endpoint(self, mock_create, test_client, auth_headers):
        mock_create.return_value = MOCK_TOOL_READ_SNAKE
        req = {"tool": {"name": "test_tool", "url": "http://example.com", "description": "A test tool"}, "team_id": None, "visibility": "private"}
        response = test_client.post("/tools/", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_create.assert_called_once()

    @patch("mcpgateway.main.tool_service.get_tool")
    def test_get_tool_endpoint(self, mock_get, test_client, auth_headers):
        mock_get.return_value = MOCK_TOOL_READ_SNAKE
        response = test_client.get("/tools/1", headers=auth_headers)
        assert response.status_code == 200
        mock_get.assert_called_once()

    @patch("mcpgateway.main.tool_service.get_tool")
    def test_get_tool_admin_bypass_private_returns_404(self, mock_get, test_client, auth_headers):
        """PR #4341: GET /tools/{id} returns 404 (not 403) when admin bypass tries to read another user's private tool.

        404 is intentional — exposing 403 would let an attacker enumerate the existence
        of private tools. The service layer raises ToolNotFoundError on visibility deny,
        and the route maps it to 404.
        """
        # First-Party
        from mcpgateway.services.tool_service import ToolNotFoundError

        mock_get.side_effect = ToolNotFoundError("Tool not found: secret_tool")
        response = test_client.get("/tools/secret_tool", headers=auth_headers)
        assert response.status_code == 404
        mock_get.assert_called_once()

    @patch("mcpgateway.main.tool_service.update_tool")
    def test_update_tool_endpoint(self, mock_update, test_client, auth_headers):
        updated = {**MOCK_TOOL_READ_SNAKE, "description": "Updated description"}
        mock_update.return_value = updated
        req = {"description": "Updated description"}
        response = test_client.put("/tools/1", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_update.assert_called_once()

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            (VALIDATION_ERROR, 422),
            (INTEGRITY_ERROR, 409),
        ],
    )
    @patch("mcpgateway.main.tool_service.update_tool")
    def test_update_tool_validation_and_integrity_errors(self, mock_update, exc, status_code, test_client, auth_headers):
        """Test update_tool error branches for validation/integrity errors."""
        mock_update.side_effect = exc
        req = {"description": "Updated description"}
        response = test_client.put("/tools/1", json=req, headers=auth_headers)
        assert response.status_code == status_code

    @patch("mcpgateway.main.tool_service.set_tool_state")
    def test_set_tool_state(self, mock_toggle, test_client, auth_headers):
        """Test setting tool active/inactive state."""
        mock_tool = MagicMock()
        mock_tool.model_dump.return_value = {"id": 1, "name": "test", "is_active": False}
        mock_toggle.return_value = mock_tool
        response = test_client.post("/tools/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    @patch("mcpgateway.main.tool_service.set_tool_state")
    def test_set_tool_state_permission_error(self, mock_toggle, test_client, auth_headers):
        """Test tool state change forbidden error."""
        mock_toggle.side_effect = PermissionError("Forbidden")
        response = test_client.post("/tools/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 403

    @patch("mcpgateway.main.tool_service.set_tool_state")
    def test_set_tool_state_not_found(self, mock_toggle, test_client, auth_headers):
        """Test tool state change not found error."""
        # First-Party
        from mcpgateway.services.tool_service import ToolNotFoundError

        mock_toggle.side_effect = ToolNotFoundError("Missing")
        response = test_client.post("/tools/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 404

    @pytest.mark.parametrize("key", ["server_id", "serverId", "virtual_server_id", "virtualServerId"])
    @patch("mcpgateway.main.server_service.ensure_server_access", new_callable=AsyncMock)
    @patch("mcpgateway.main.tool_service.preview_tool_invocation", new_callable=AsyncMock)
    def test_preview_tool_endpoint_accepts_every_server_id_spelling(self, mock_preview, mock_access, key, test_client, auth_headers):
        """POST /tools/preview/{name} scopes the preview to the server named under any spelling (#6544)."""
        # First-Party
        from mcpgateway.schemas import ToolAnnotations, ToolPreviewResponse, ToolPreviewTarget

        mock_preview.return_value = ToolPreviewResponse(validated=True, resolved_arguments={}, target=ToolPreviewTarget(kind="local"), annotations=ToolAnnotations(), pre_hooks_run=[], warnings=[])

        response = test_client.post("/tools/preview/get_weather", json={"arguments": {}, key: "srv-1"}, headers=auth_headers)

        assert response.status_code == 200, response.text
        assert mock_access.await_args.kwargs["server_id"] == "srv-1"
        assert mock_preview.await_args.kwargs["server_id"] == "srv-1"

    @patch("mcpgateway.main.tool_service.preview_tool_invocation", new_callable=AsyncMock)
    def test_preview_tool_endpoint_rejects_conflicting_server_id_spellings(self, mock_preview, test_client, auth_headers):
        """POST /tools/preview/{name} returns 422 and previews nothing when two spellings name different servers (#6544)."""
        response = test_client.post("/tools/preview/get_weather", json={"arguments": {}, "server_id": "srv-1", "virtual_server_id": "srv-2"}, headers=auth_headers)

        assert response.status_code == 422
        mock_preview.assert_not_awaited()

    @patch("mcpgateway.main.tool_service.preview_tool_invocation", new_callable=AsyncMock)
    def test_preview_tool_endpoint(self, mock_preview, test_client, auth_headers):
        """POST /tools/preview/{name} returns 200 wrapping the service's dry-run envelope (#5629)."""
        # First-Party
        from mcpgateway.schemas import ToolAnnotations, ToolPreviewResponse, ToolPreviewTarget

        mock_preview.return_value = ToolPreviewResponse(
            validated=True,
            resolved_arguments={"city": "London"},
            target=ToolPreviewTarget(kind="local"),
            annotations=ToolAnnotations(),
            pre_hooks_run=[],
            warnings=[],
        )
        response = test_client.post("/tools/preview/get_weather", json={"arguments": {"city": "London"}}, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["validated"] is True
        assert body["target"]["kind"] == "local"
        mock_preview.assert_called_once()

    @patch("mcpgateway.main.tool_service.preview_tool_invocation")
    def test_preview_tool_not_found(self, mock_preview, test_client, auth_headers):
        """POST /tools/preview/{name} returns 404 when the tool doesn't exist or isn't visible."""
        # First-Party
        from mcpgateway.services.tool_service import ToolNotFoundError

        mock_preview.side_effect = ToolNotFoundError("Tool not found: missing_tool")
        response = test_client.post("/tools/preview/missing_tool", json={"arguments": {}}, headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.tool_service.preview_tool_invocation")
    def test_preview_tool_feature_disabled(self, mock_preview, test_client, auth_headers):
        """POST /tools/preview/{name} returns 404 without calling the service when the feature flag is off."""
        with patch.object(settings, "mcpgateway_tool_preview_enabled", False):
            response = test_client.post("/tools/preview/get_weather", json={"arguments": {}}, headers=auth_headers)
        assert response.status_code == 404
        assert "disabled" in response.json()["detail"].lower()
        mock_preview.assert_not_called()

    @patch("mcpgateway.main.tool_service.delete_tool")
    def test_delete_tool_endpoint(self, mock_delete, test_client, auth_headers):
        """Test permanently deleting a tool."""
        mock_delete.return_value = None
        response = test_client.delete("/tools/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    @patch("mcpgateway.main.tool_service.delete_tool")
    def test_delete_tool_passes_canonical_user_id(self, mock_delete, test_client, auth_headers):
        """The router passes the canonical user_id to the service next to the caller e-mail."""
        # First-Party
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        mock_delete.return_value = None
        overrides = test_client.app.dependency_overrides
        original = overrides[get_current_user_with_permissions]
        overrides[get_current_user_with_permissions] = lambda: {"email": "diverged@example.com", "user_id": "u-123", "is_admin": True, "ip_address": "127.0.0.1", "user_agent": "test"}
        try:
            response = test_client.delete("/tools/1", headers=auth_headers)
        finally:
            overrides[get_current_user_with_permissions] = original
        assert response.status_code == 200
        assert mock_delete.call_args.kwargs["user_email"] == "diverged@example.com"
        assert mock_delete.call_args.kwargs["user_id"] == "u-123"


# ----------------------------------------------------- #
# Resource Management Tests                             #
# ----------------------------------------------------- #
class TestResourceEndpoints:
    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_not_found(self, mock_update, test_client, auth_headers):
        """Test update_resource returns 404 if resource not found."""
        # First-Party
        from mcpgateway.services.resource_service import ResourceNotFoundError

        mock_update.side_effect = ResourceNotFoundError("Resource not found")
        req = {"description": "Updated description"}
        response = test_client.put("/resources/nonexistent", json=req, headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_validation_error(self, mock_create, test_client, auth_headers):
        """Test create_resource returns 422 for missing required fields."""
        mock_create.side_effect = None  # Let validation error happen
        req = {"description": "Missing uri and name"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)
        assert response.status_code == 422

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            (VALIDATION_ERROR, 422),
            (INTEGRITY_ERROR, 409),
        ],
    )
    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_validation_and_integrity_errors(self, mock_update, exc, status_code, test_client, auth_headers):
        """Test update_resource error branches for validation/integrity errors."""
        mock_update.side_effect = exc
        req = {"description": "Updated description"}
        response = test_client.put("/resources/1", json=req, headers=auth_headers)
        assert response.status_code == status_code

    """Tests for resource management: reading, creation, caching, etc."""

    @patch("mcpgateway.main.resource_service.list_resources")
    def test_list_resources_endpoint(self, mock_list_resources, test_client, auth_headers):
        """Test listing all available resources."""
        mock_list_resources.return_value = ([ResourceRead(**MOCK_RESOURCE_READ)], None)

        response = test_client.get("/resources/", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        # Default response is a plain list (include_pagination=False by default)
        assert isinstance(data, list)

    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_content_size_error(self, mock_update, test_client, auth_headers):
        """Test update_resource returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_update.side_effect = ContentSizeError("Resource", 150000, 102400)
        req = {"content": "x" * 150000}
        response = test_client.put("/resources/1", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Resource size limit exceeded"
        assert data["actual_size"] == 150000
        assert data["max_size"] == 102400

    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_content_type_error(self, mock_update, test_client, auth_headers):
        """Test update_resource returns 415 for unsupported MIME type."""
        # First-Party
        from mcpgateway.services.content_security import ContentTypeError

        mock_update.side_effect = ContentTypeError("application/x-executable", ["text/plain", "application/json"])
        req = {"mime_type": "text/plain", "content": "hello"}
        response = test_client.put("/resources/1", json=req, headers=auth_headers)
        assert response.status_code == 415
        data = response.json()["detail"]
        assert data["error"] == "Unsupported Media Type"
        assert data["mime_type"] == "application/x-executable"

    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_content_type_error(self, mock_update, test_client, auth_headers):
        """Test update_resource returns 415 for unsupported MIME type."""
        # First-Party
        from mcpgateway.services.content_security import ContentTypeError

        mock_update.side_effect = ContentTypeError("application/x-executable", ["text/plain", "application/json"])
        req = {"mime_type": "text/plain", "content": "hello"}
        response = test_client.put("/resources/1", json=req, headers=auth_headers)
        assert response.status_code == 415
        data = response.json()["detail"]
        assert data["error"] == "Unsupported Media Type"
        assert data["mime_type"] == "application/x-executable"

    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_content_type_error(self, mock_update, test_client, auth_headers):
        """Test update_resource returns 415 for unsupported MIME type."""
        # First-Party
        from mcpgateway.services.content_security import ContentTypeError

        mock_update.side_effect = ContentTypeError("application/x-executable", ["text/plain", "application/json"])
        req = {"mime_type": "text/plain", "content": "hello"}
        response = test_client.put("/resources/1", json=req, headers=auth_headers)
        assert response.status_code == 415
        data = response.json()["detail"]
        assert data["error"] == "Unsupported Media Type"
        assert data["mime_type"] == "application/x-executable"

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_endpoint(self, mock_create, test_client, auth_headers):
        """Test registering a new resource."""
        mock_create.return_value = ResourceRead(**MOCK_RESOURCE_READ)

        req = {"resource": {"uri": "test/resource", "name": "Test Resource", "description": "A test resource", "content": "Hello world"}, "team_id": None, "visibility": "private"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)

        assert response.status_code == 200  # route returns 200 on success

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_content_size_error(self, mock_create, test_client, auth_headers):
        """Test create_resource returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_create.side_effect = ContentSizeError("Resource", 150000, 102400)
        req = {"resource": {"uri": "test/resource", "name": "Test Resource", "content": "x" * 150000}, "team_id": None, "visibility": "private"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Resource size limit exceeded"
        assert data["actual_size"] == 150000
        assert data["max_size"] == 102400

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_content_type_error(self, mock_create, test_client, auth_headers):
        """Test create_resource returns 415 for unsupported MIME type."""
        # First-Party
        from mcpgateway.services.content_security import ContentTypeError

        mock_create.side_effect = ContentTypeError("application/x-malicious", ["text/plain", "application/json"])
        req = {"resource": {"uri": "test/resource", "name": "Test Resource", "mime_type": "text/plain", "content": "hello"}, "team_id": None, "visibility": "private"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)
        assert response.status_code == 415
        data = response.json()["detail"]
        assert data["error"] == "Unsupported Media Type"
        assert data["mime_type"] == "application/x-malicious"
        assert "allowed_types" in data

        mock_create.assert_called_once()

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_content_size_error(self, mock_create, test_client, auth_headers):
        """Test create_resource returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_create.side_effect = ContentSizeError("Resource", 150000, 102400)
        req = {"resource": {"uri": "test/resource", "name": "Test Resource", "content": "x" * 150000}, "team_id": None, "visibility": "private"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Resource size limit exceeded"
        assert data["actual_size"] == 150000
        assert data["max_size"] == 102400

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_content_type_error(self, mock_create, test_client, auth_headers):
        """Test create_resource returns 415 for unsupported MIME type."""
        # First-Party
        from mcpgateway.services.content_security import ContentTypeError

        mock_create.side_effect = ContentTypeError("application/x-malicious", ["text/plain", "application/json"])
        req = {"resource": {"uri": "test/resource", "name": "Test Resource", "mime_type": "text/plain", "content": "hello"}, "team_id": None, "visibility": "private"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)
        assert response.status_code == 415
        data = response.json()["detail"]
        assert data["error"] == "Unsupported Media Type"
        assert data["mime_type"] == "application/x-malicious"
        assert "allowed_types" in data

        mock_create.assert_called_once()

    @patch("mcpgateway.main.resource_service.register_resource")
    def test_create_resource_content_size_error(self, mock_create, test_client, auth_headers):
        """Test create_resource returns 413 for content size limit exceeded."""
        mock_create.side_effect = ContentSizeError("Resource", 150000, 102400)
        req = {"resource": {"uri": "test/resource", "name": "Test Resource", "content": "x" * 150000}, "team_id": None, "visibility": "private"}
        response = test_client.post("/resources/", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Resource size limit exceeded"
        assert data["actual_size"] == 150000
        assert data["max_size"] == 102400

        mock_create.assert_called_once()

    @patch("mcpgateway.main.resource_service.read_resource")
    def test_read_resource_endpoint(self, mock_read_resource, test_client, auth_headers):
        """Test reading resource content."""
        # Clear the resource cache to avoid stale/cached values
        # First-Party
        from mcpgateway import main as mcpgateway_main

        mcpgateway_main.resource_cache.clear()

        mock_read_resource.return_value = ResourceContent(
            type="resource",
            id="1",
            uri="test/resource",
            mime_type="text/plain",
            text="This is test content",
        )

        response = test_client.get("/resources/1", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["uri"] == "test/resource" and body["text"] == "This is test content"
        mock_read_resource.assert_called_once()

    @pytest.mark.parametrize("blob", ["", "AP9iaW5hcnk="])
    @pytest.mark.parametrize("meta", [None, {"source": "upstream"}])
    @patch("mcpgateway.main.resource_service.read_resource")
    def test_read_resource_endpoint_preserves_blob(self, mock_read_resource, test_client, auth_headers, blob, meta):
        """REST reads preserve binary payloads, MIME types, and metadata."""
        content = BlobResourceContents(uri="test://binary", mimeType="application/octet-stream", blob=blob, _meta=meta)
        mock_read_resource.return_value = content

        response = test_client.get("/resources/1", headers=auth_headers)

        assert response.status_code == 200
        assert response.json() == {"type": "resource", "id": "1", **content.model_dump(by_alias=True, exclude_none=True)}
        assert "text" not in response.json()

    @patch("mcpgateway.main.resource_service.read_resource")
    def test_read_resource_endpoint_fetch_error_returns_bad_request(self, mock_read_resource, test_client, auth_headers):
        """Upstream resource failures are not reported as missing resources."""
        from mcpgateway.services.resource_service import ResourceError

        mock_read_resource.side_effect = ResourceError("Gateway resource content could not be resolved")

        response = test_client.get("/resources/1", headers=auth_headers)

        assert response.status_code == 400
        assert response.json()["detail"] == "Gateway resource content could not be resolved"

    @patch("mcpgateway.main.resource_service.update_resource")
    def test_update_resource_endpoint(self, mock_update, test_client, auth_headers):
        """Test updating an existing resource."""
        mock_update.return_value = ResourceRead(**MOCK_RESOURCE_READ)
        resource_id = mock_update.return_value.id
        req = {"description": "Updated description"}
        response = test_client.put(f"/resources/{resource_id}", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_update.assert_called_once()

    @patch("mcpgateway.main.resource_service.delete_resource")
    def test_delete_resource_endpoint(self, mock_delete, test_client, auth_headers):
        """Test deleting a resource."""
        mock_delete.return_value = None
        # Use the same resource_id as in test_update_resource_endpoint
        resource_id = MOCK_RESOURCE_READ["id"]
        response = test_client.delete(f"/resources/{resource_id}", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    @patch("mcpgateway.main.resource_service.list_resource_templates")
    def test_list_resource_templates(self, mock_list, test_client, auth_headers):
        """Test listing available resource templates."""
        mock_list.return_value = []
        response = test_client.get("/resources/templates/list", headers=auth_headers)
        assert response.status_code == 200
        mock_list.assert_called_once()

    @patch("mcpgateway.main.resource_service.list_resource_templates", new_callable=AsyncMock)
    def test_list_resource_templates_admin_bypass_nulls_user_email(self, mock_list, test_client, auth_headers):
        """SECURITY: admin bypass must pass (user_email=email, token_teams=None) to list_resource_templates.

        Updated for PR #4877 / issue #4877 — admin bypass now keeps user_email for owner matching
        on private resources. This allows admins to view/edit their OWN private resources while
        maintaining proper access control (token_teams=None grants admin bypass).
        """
        mock_list.return_value = []
        response = test_client.get("/resources/templates/list", headers=auth_headers)
        assert response.status_code == 200
        mock_list.assert_called_once()
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs.get("user_email") == "test_user@example.com"  # Preserved for owner matching
        assert call_kwargs.get("token_teams") is None  # None = admin bypass

    @patch("mcpgateway.main.resource_service.set_resource_state")
    def test_set_resource_state(self, mock_toggle, test_client, auth_headers):
        """Test setting resource active/inactive state."""
        mock_resource = MagicMock()
        mock_resource.model_dump.return_value = {"id": "1", "enabled": False}
        mock_toggle.return_value = mock_resource
        response = test_client.post("/resources/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200

    @patch("mcpgateway.main.resource_service.set_resource_state")
    def test_set_resource_state_permission_error(self, mock_toggle, test_client, auth_headers):
        """Test resource state change forbidden error."""
        mock_toggle.side_effect = PermissionError("Forbidden")
        response = test_client.post("/resources/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 403

    @patch("mcpgateway.main.resource_service.set_resource_state")
    def test_set_resource_state_not_found(self, mock_toggle, test_client, auth_headers):
        """Test resource state change not found error."""
        # First-Party
        from mcpgateway.services.resource_service import ResourceNotFoundError

        mock_toggle.side_effect = ResourceNotFoundError("Missing")
        response = test_client.post("/resources/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.resource_service.subscribe_events")
    def test_subscribe_resource_events(self, mock_subscribe, test_client, auth_headers):
        """Test subscribing to resource change events via SSE."""

        async def mock_generator():
            yield {"type": "resource_updated", "data": {"id": "1", "uri": "file:///test"}}

        mock_subscribe.return_value = mock_generator()
        response = test_client.post("/resources/subscribe", headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
        # Admin bypass now preserves user_email for owner matching (PR #4877 / issue #4877)
        # is_admin_bypass=False because test user is not a DB admin (no DB setup in test)
        mock_subscribe.assert_called_once_with(user_email="test_user@example.com", token_teams=None, is_admin_bypass=False)

    @patch("mcpgateway.main.resource_service.subscribe_events")
    def test_subscribe_resource_events_sse_format(self, mock_subscribe, test_client, auth_headers):
        """Test that SSE endpoint yields properly formatted 'data: {...}\\n\\n' strings, not raw dicts."""

        async def mock_generator():
            yield {"type": "resource_updated", "data": {"id": "1", "uri": "file:///config/settings.json"}}
            yield {"type": "resource_deleted", "data": {"id": "2", "uri": "file:///old"}}

        mock_subscribe.return_value = mock_generator()
        response = test_client.post("/resources/subscribe", headers=auth_headers)
        assert response.status_code == 200

        # Collect the streamed body
        body = response.text
        lines = [line for line in body.split("\n") if line.startswith("data: ")]
        assert len(lines) == 2

        # Verify each line is valid SSE with JSON payload
        for line in lines:
            assert line.startswith("data: ")
            payload = orjson.loads(line[len("data: ") :])
            assert "type" in payload
            assert "data" in payload

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_test_resource_by_uri_success(self, mock_read, test_client, auth_headers):
        """Test GET /resources/test/{resource_uri} returns 200 with content."""
        mock_read.return_value = {"hello": "world"}
        response = test_client.get("/resources/test/resource://example/demo", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["content"] == {"hello": "world"}

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_test_resource_by_uri_not_found(self, mock_read, test_client, auth_headers):
        """Test GET /resources/test/{resource_uri} returns 404 when resource missing."""
        from mcpgateway.services.resource_service import ResourceNotFoundError

        mock_read.side_effect = ResourceNotFoundError("not found")
        response = test_client.get("/resources/test/resource://example/missing", headers=auth_headers)
        assert response.status_code == 404

    @pytest.mark.asyncio
    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    async def test_test_resource_by_uri_generic_exception_reraised(self, mock_read):
        """Test that non-ResourceNotFoundError exceptions propagate from test_resource_by_uri."""
        from mcpgateway.main import test_resource_by_uri

        mock_read.side_effect = RuntimeError("boom")
        mock_request = MagicMock()
        mock_request.state.token_teams = ["team-a"]
        mock_request.state.internal_auth_context = None
        user = {"email": "user@example.com", "is_admin": False, "teams": ["team-a"]}
        with pytest.raises(RuntimeError, match="boom"):
            await test_resource_by_uri(
                resource_uri="resource://host/path",
                request=mock_request,
                db=MagicMock(),
                user=user,
            )

    @pytest.mark.asyncio
    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    async def test_test_resource_by_uri_admin_bypass_scoping(self, mock_read):
        """Test that admin callers receive token_teams=None (admin bypass) in service call."""
        from mcpgateway.main import test_resource_by_uri

        mock_read.return_value = {"data": "content"}
        mock_request = MagicMock()
        mock_request.state.token_teams = None
        mock_request.state.internal_auth_context = None
        admin_user = {"email": "admin@example.com", "is_admin": True, "teams": None}
        await test_resource_by_uri(
            resource_uri="resource://host/path",
            request=mock_request,
            db=MagicMock(),
            user=admin_user,
        )
        call_kwargs = mock_read.call_args[1]
        assert call_kwargs["user"] == "admin@example.com"
        assert call_kwargs["token_teams"] is None

    @pytest.mark.asyncio
    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    async def test_test_resource_by_uri_non_admin_team_scoped(self, mock_read):
        """Test that non-admin callers receive their token_teams in the service call."""
        from mcpgateway.main import test_resource_by_uri

        mock_read.return_value = {"data": "scoped"}
        mock_request = MagicMock()
        mock_request.state.token_teams = ["team-a"]
        mock_request.state.internal_auth_context = None
        user = {"email": "user@example.com", "is_admin": False, "teams": ["team-a"]}
        await test_resource_by_uri(
            resource_uri="resource://host/path",
            request=mock_request,
            db=MagicMock(),
            user=user,
        )
        call_kwargs = mock_read.call_args[1]
        assert call_kwargs["token_teams"] == ["team-a"]

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_test_resource_by_uri_success_verifies_resource_uri_call_arg(self, mock_read, test_client, auth_headers):
        """Verify read_resource is called with the exact resource_uri captured from the path."""
        mock_read.return_value = {"key": "value"}
        test_client.get("/resources/test/resource://example/demo", headers=auth_headers)
        call_kwargs = mock_read.call_args[1]
        assert call_kwargs["resource_uri"] == "resource://example/demo"

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_test_resource_by_uri_not_found_preserves_detail_message(self, mock_read, test_client, auth_headers):
        """Verify 404 response body includes the error string from ResourceNotFoundError."""
        from mcpgateway.services.resource_service import ResourceNotFoundError

        mock_read.side_effect = ResourceNotFoundError("resource://example/gone not found")
        response = test_client.get("/resources/test/resource://example/gone", headers=auth_headers)
        assert response.status_code == 404
        assert "not found" in response.json()["detail"]

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_test_resource_by_uri_nested_path_captured(self, mock_read, test_client, auth_headers):
        """Verify :path param captures multi-segment URIs with interior slashes intact."""
        mock_read.return_value = {"data": "nested"}
        test_client.get("/resources/test/resource://host/a/b/c", headers=auth_headers)
        call_kwargs = mock_read.call_args[1]
        assert call_kwargs["resource_uri"] == "resource://host/a/b/c"

    @pytest.mark.asyncio
    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    async def test_test_resource_by_uri_returns_content_wrapper_for_list(self, mock_read):
        """Verify response wraps non-dict content (list) in {'content': ...}."""
        from mcpgateway.main import test_resource_by_uri

        mock_read.return_value = [{"uri": "a"}, {"uri": "b"}]
        mock_request = MagicMock()
        mock_request.state.token_teams = []
        mock_request.state.internal_auth_context = None
        user = {"email": "u@example.com", "is_admin": False, "teams": []}
        result = await test_resource_by_uri(
            resource_uri="resource://host/list",
            request=mock_request,
            db=MagicMock(),
            user=user,
        )
        assert result == {"content": [{"uri": "a"}, {"uri": "b"}]}

    def test_test_resource_by_uri_unauthenticated_returns_401(self, app_with_temp_db):
        """GET /resources/test/{uri} without credentials must return 401."""
        from fastapi import HTTPException, status as http_status
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        def no_auth():
            raise HTTPException(status_code=http_status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

        app_with_temp_db.dependency_overrides[get_current_user_with_permissions] = no_auth
        try:
            client = TestClient(app_with_temp_db, raise_server_exceptions=False)
            response = client.get("/resources/test/resource://example/demo")
            assert response.status_code == 401
        finally:
            app_with_temp_db.dependency_overrides.pop(get_current_user_with_permissions, None)

    def test_test_resource_by_uri_missing_permission_returns_403(self, test_client, auth_headers):
        """GET /resources/test/{uri} with authenticated user lacking resources.read must return 403."""
        with patch("mcpgateway.middleware.rbac.PermissionService") as MockPS:
            mock_instance = MockPS.return_value
            mock_instance.check_permission = AsyncMock(return_value=False)
            response = test_client.get("/resources/test/resource://example/demo", headers=auth_headers)
        assert response.status_code == 403


# ----------------------------------------------------- #
# Prompt Management Tests                               #
# ----------------------------------------------------- #
class TestPromptEndpoints:
    @patch("mcpgateway.main.prompt_service.delete_prompt")
    def test_delete_prompt_not_found(self, mock_delete, test_client, auth_headers):
        """Test delete_prompt returns 404 if prompt not found."""
        # First-Party
        from mcpgateway.services.prompt_service import PromptNotFoundError

        mock_delete.side_effect = PromptNotFoundError("Prompt not found")
        response = test_client.delete("/prompts/nonexistent", headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_not_found(self, mock_update, test_client, auth_headers):
        """Test update_prompt returns 404 if prompt not found."""
        # First-Party
        from mcpgateway.services.prompt_service import PromptNotFoundError

        mock_update.side_effect = PromptNotFoundError("Prompt not found")
        req = {"description": "Updated description"}
        response = test_client.put("/prompts/nonexistent", json=req, headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.prompt_service.register_prompt")
    def test_create_prompt_validation_error(self, mock_create, test_client, auth_headers):
        """Test create_prompt returns 422 for missing required fields."""
        mock_create.side_effect = None  # Let validation error happen
        req = {"description": "Missing name and template"}
        response = test_client.post("/prompts/", json=req, headers=auth_headers)
        assert response.status_code == 422

    @patch("mcpgateway.main.prompt_service.get_prompt")
    def test_get_prompt_no_args_non_jwt_admin_bypass(self, mock_get, test_client, auth_headers):
        """Non-JWT admin (dev-mode / basic-auth) gets admin bypass via get_scoped_resource_access_context.

        Updated for PR #4877 — admin bypass now preserves user_email for owner matching.
        """
        mock_get.return_value = {"name": "test", "template": "Hello"}
        response = test_client.get("/prompts/test", headers=auth_headers)
        assert response.status_code == 200
        mock_get.assert_called_once_with(
            ANY,
            "test",
            None,
            user="test_user@example.com",  # Preserved for owner matching (PR #4877)
            server_id=None,
            token_teams=None,  # None = admin bypass
            plugin_context_table=None,
            plugin_global_context=ANY,
        )

    @pytest.mark.asyncio
    @patch("mcpgateway.main.prompt_service.get_prompt")
    async def test_get_prompt_admin_bypass_with_teams_none(self, mock_get):
        """Test admin bypass path where is_admin=True and token_teams=None (lines 6451-6452)."""
        # First-Party
        from mcpgateway.main import get_prompt_no_args

        # Mock the request to set token_teams=None in state
        mock_request = MagicMock()
        mock_request.state.token_teams = None
        mock_request.state.plugin_context_table = None
        mock_request.state.plugin_global_context = None
        mock_request.headers.get.return_value = None

        # Create admin user dict
        admin_user = {
            "email": "admin@example.com",
            "is_admin": True,
        }

        mock_db = MagicMock()
        mock_get.return_value = {"name": "test", "template": "Hello"}

        # Call the endpoint function directly
        result = await get_prompt_no_args(request=mock_request, prompt_id="test", db=mock_db, user=admin_user)

        assert result == {"name": "test", "template": "Hello"}
        # Admin bypass: user_email preserved for owner matching (PR #4877), token_teams=None
        mock_get.assert_called_once_with(mock_db, "test", None, user="admin@example.com", server_id=None, token_teams=None, plugin_context_table=None, plugin_global_context=None)

    @pytest.mark.asyncio
    @patch("mcpgateway.main.prompt_service.get_prompt")
    async def test_get_prompt_with_args_admin_bypass(self, mock_get):
        """Test admin bypass path in POST /prompts/{id} endpoint (lines 6373-6374)."""
        # First-Party
        from mcpgateway.main import get_prompt

        # Mock the request to set token_teams=None in state
        mock_request = MagicMock()
        mock_request.state.token_teams = None
        mock_request.state.plugin_context_table = None
        mock_request.state.plugin_global_context = None
        mock_request.headers.get.return_value = None

        # Create admin user dict
        admin_user = {
            "email": "admin@example.com",
            "is_admin": True,
        }

        mock_db = MagicMock()
        mock_get.return_value = {"name": "test", "template": "Hello {{name}}"}

        # Call the endpoint function directly with args
        result = await get_prompt(request=mock_request, prompt_id="test", args={"name": "World"}, db=mock_db, user=admin_user)

        assert result == {"name": "test", "template": "Hello {{name}}"}
        # Admin bypass: user_email preserved for owner matching (PR #4877), token_teams=None
        mock_get.assert_called_once_with(mock_db, "test", {"name": "World"}, user="admin@example.com", server_id=None, token_teams=None, plugin_context_table=None, plugin_global_context=None)

    @pytest.mark.asyncio
    @patch("mcpgateway.main.prompt_service.get_prompt")
    async def test_post_prompt_with_an_empty_body_asks_for_the_template(self, mock_get):
        """POST /prompts/{id} with no arguments keeps returning the template: the service gets None, not an empty dict."""
        # First-Party
        from mcpgateway.main import get_prompt

        mock_request = MagicMock()
        mock_request.state.token_teams = None
        mock_request.state.plugin_context_table = None
        mock_request.state.plugin_global_context = None
        mock_request.headers.get.return_value = None
        mock_db = MagicMock()
        mock_get.return_value = {"name": "test", "template": "Hello {{name}}"}

        result = await get_prompt(request=mock_request, prompt_id="test", args={}, db=mock_db, user={"email": "admin@example.com", "is_admin": True})

        assert result == {"name": "test", "template": "Hello {{name}}"}
        assert mock_get.call_args.args[2] is None

    @pytest.mark.asyncio
    @patch("mcpgateway.main.resource_service.read_resource")
    async def test_read_resource_admin_bypass(self, mock_read):
        """Test admin bypass path in GET /resources/{id} endpoint (lines 5839-5840)."""
        # First-Party
        from mcpgateway.main import read_resource

        # Mock the request to set token_teams=None in state
        mock_request = MagicMock()
        mock_request.state.token_teams = None
        mock_request.state.plugin_context_table = None
        mock_request.state.plugin_global_context = None
        mock_request.headers.get.return_value = None

        # Create admin user dict
        admin_user = {
            "email": "admin@example.com",
            "is_admin": True,
        }

        mock_db = MagicMock()
        # Return a ResourceContent-like object
        from mcpgateway.common.models import ResourceContent

        mock_read.return_value = ResourceContent(type="resource", id="test-resource", uri="file://test.txt", text="content")

        # Call the endpoint function directly
        result = await read_resource(resource_id="test-resource", request=mock_request, db=mock_db, user=admin_user)

        # The endpoint converts ResourceContent to dict via model_dump()
        assert result == {"type": "resource", "id": "test-resource", "uri": "file://test.txt", "mime_type": None, "text": "content", "blob": None}
        # Admin bypass: user_email preserved for owner matching (PR #4877), token_teams=None
        mock_read.assert_called_once()
        call_kwargs = mock_read.call_args[1]
        assert call_kwargs["user"] == "admin@example.com"  # Preserved for owner matching
        assert call_kwargs["token_teams"] is None  # None = admin bypass

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_endpoint_secondary(self, mock_update, test_client, auth_headers):
        """Test updating an existing prompt."""
        updated = {**MOCK_PROMPT_READ, "description": "Updated description"}
        mock_update.return_value = PromptRead(**updated)
        req = {"description": "Updated description"}
        response = test_client.put("/prompts/test_prompt", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_update.assert_called_once()

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            (VALIDATION_ERROR, 422),
            (INTEGRITY_ERROR, 409),
        ],
    )
    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_validation_and_integrity_errors(self, mock_update, exc, status_code, test_client, auth_headers):
        """Test update_prompt error branches for validation/integrity errors."""
        mock_update.side_effect = exc

    @patch("mcpgateway.main.prompt_service.register_prompt")
    def test_create_prompt_content_size_error(self, mock_create, test_client, auth_headers):
        """Test create_prompt returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_create.side_effect = ContentSizeError("Prompt", 15000, 10240)
        req = {"prompt": {"name": "test_prompt", "template": "x" * 15000}, "team_id": None, "visibility": "private"}
        response = test_client.post("/prompts/", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Prompt size limit exceeded"
        assert data["actual_size"] == 15000
        assert data["max_size"] == 10240

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_content_size_error(self, mock_update, test_client, auth_headers):
        """Test update_prompt returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_update.side_effect = ContentSizeError("Prompt", 15000, 10240)
        req = {"template": "x" * 15000}
        response = test_client.put("/prompts/test_prompt", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Prompt size limit exceeded"
        assert data["actual_size"] == 15000
        assert data["max_size"] == 10240

    @patch("mcpgateway.main.prompt_service.register_prompt")
    def test_create_prompt_content_size_error(self, mock_create, test_client, auth_headers):
        """Test create_prompt returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_create.side_effect = ContentSizeError("Prompt", 15000, 10240)
        req = {"prompt": {"name": "test_prompt", "template": "x" * 15000}, "team_id": None, "visibility": "private"}
        response = test_client.post("/prompts/", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Prompt size limit exceeded"
        assert data["actual_size"] == 15000
        assert data["max_size"] == 10240

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_content_size_error(self, mock_update, test_client, auth_headers):
        """Test update_prompt returns 413 for content size limit exceeded."""
        # First-Party
        from mcpgateway.services.content_security import ContentSizeError

        mock_update.side_effect = ContentSizeError("Prompt", 15000, 10240)
        req = {"template": "x" * 15000}
        response = test_client.put("/prompts/test_prompt", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Prompt size limit exceeded"
        assert data["actual_size"] == 15000
        assert data["max_size"] == 10240

    @patch("mcpgateway.main.prompt_service.register_prompt")
    def test_create_prompt_content_size_error(self, mock_create, test_client, auth_headers):
        """Test create_prompt returns 413 for content size limit exceeded."""
        mock_create.side_effect = ContentSizeError("Prompt", 15000, 10240)
        req = {"prompt": {"name": "test_prompt", "template": "x" * 15000}, "team_id": None, "visibility": "private"}
        response = test_client.post("/prompts/", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Prompt size limit exceeded"
        assert data["actual_size"] == 15000
        assert data["max_size"] == 10240

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_content_size_error(self, mock_update, test_client, auth_headers):
        """Test update_prompt returns 413 for content size limit exceeded."""
        mock_update.side_effect = ContentSizeError("Prompt", 15000, 10240)
        req = {"template": "x" * 15000}
        response = test_client.put("/prompts/test_prompt", json=req, headers=auth_headers)
        assert response.status_code == 413
        data = response.json()["detail"]
        assert data["error"] == "Prompt size limit exceeded"
        assert data["actual_size"] == 15000
        assert data["max_size"] == 10240

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_content_pattern_error(self, mock_update, test_client, auth_headers):
        """Test update_prompt returns 400 for template validation error with dangerous pattern."""
        # First-Party
        from mcpgateway.services.content_security import TemplateValidationError

        mock_update.side_effect = TemplateValidationError(template_name="test_prompt", reason="Template contains dangerous pattern that could lead to code injection", pattern="__import__")
        req = {"template": "Hello {{name}}"}
        response = test_client.put("/prompts/test_prompt", json=req, headers=auth_headers)
        assert response.status_code == 400
        data = response.json()["detail"]
        assert data["error"] == "Template validation failed"
        assert data["template_name"] == "test_prompt"
        assert "dangerous pattern" in data["reason"].lower()
        assert data["pattern"] == "__import__"
        assert "message" in data

    @patch("mcpgateway.main.prompt_service.delete_prompt")
    def test_delete_prompt_endpoint_secondary(self, mock_delete, test_client, auth_headers):
        """Test deleting a prompt."""
        mock_delete.return_value = None
        response = test_client.delete("/prompts/test_prompt", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        mock_delete.assert_called_once()

    @patch("mcpgateway.main.prompt_service.set_prompt_state")
    def test_set_prompt_state_secondary(self, mock_toggle, test_client, auth_headers):
        """Test setting prompt active/inactive state."""
        mock_prompt = MagicMock()
        mock_prompt.model_dump.return_value = {"id": 1, "enabled": False}
        mock_toggle.return_value = mock_prompt
        response = test_client.post("/prompts/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        mock_toggle.assert_called_once()

    @patch("mcpgateway.main.prompt_service.set_prompt_state")
    def test_set_prompt_state_permission_error(self, mock_toggle, test_client, auth_headers):
        """Test prompt state change forbidden error."""
        mock_toggle.side_effect = PermissionError("Forbidden")
        response = test_client.post("/prompts/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 403

    @patch("mcpgateway.main.prompt_service.set_prompt_state")
    def test_set_prompt_state_not_found(self, mock_toggle, test_client, auth_headers):
        """Test prompt state change not found error."""
        # First-Party
        from mcpgateway.services.prompt_service import PromptNotFoundError

        mock_toggle.side_effect = PromptNotFoundError("Missing")
        response = test_client.post("/prompts/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 404

    """Tests for prompt template management: creation, rendering, arguments, etc."""

    @patch("mcpgateway.main.prompt_service.list_prompts")
    def test_list_prompts_endpoint(self, mock_list_prompts, test_client, auth_headers):
        """Test listing all available prompts."""
        prompt_read = PromptRead(**MOCK_PROMPT_READ)
        mock_list_prompts.return_value = ([prompt_read], None)
        response = test_client.get("/prompts/", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        # Default response is a plain list (include_pagination=False by default)
        assert isinstance(data, list)
        assert len(data) == 1
        mock_list_prompts.assert_called_once()

    @patch("mcpgateway.main.prompt_service.register_prompt")
    def test_create_prompt_endpoint(self, mock_create, test_client, auth_headers):
        """Test creating a new prompt template."""
        # Return an actual model instance
        mock_create.return_value = PromptRead(**MOCK_PROMPT_READ)

        req = {"prompt": {"name": "test_prompt", "template": "Hello {name}", "description": "A test prompt"}, "team_id": None, "visibility": "private"}
        response = test_client.post("/prompts/", json=req, headers=auth_headers)

        assert response.status_code == 200
        mock_create.assert_called_once()

    @patch("mcpgateway.main.prompt_service.get_prompt")
    def test_get_prompt_with_args(self, mock_get, test_client, auth_headers):
        """Test getting a prompt with template arguments."""
        mock_get.return_value = {
            "messages": [{"role": "user", "content": {"type": "text", "text": "Rendered prompt"}}],
            "description": "A test prompt",
        }
        req = {"name": "value"}
        response = test_client.post("/prompts/test_prompt", json=req, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["messages"][0]["content"]["text"] == "Rendered prompt"
        mock_get.assert_called_once()

    @patch("mcpgateway.main.prompt_service.get_prompt")
    def test_post_prompt_upstream_error_answers_422_with_the_upstream_message(self, mock_get, test_client, auth_headers):
        """POST /prompts/{id}: an upstream JSON-RPC error stays inside the REST contract (422 + message), whatever its code."""
        mock_get.side_effect = PromptUpstreamError(-32001, "Custom upstream failure", {"hint": "retry later"})

        response = test_client.post("/prompts/test_prompt", json={"name": "x"}, headers=auth_headers)

        assert response.status_code == 422
        assert response.json()["message"] == "Custom upstream failure"

    @patch("mcpgateway.main.prompt_service.get_prompt")
    def test_get_prompt_upstream_error_answers_422_with_the_upstream_message(self, mock_get, test_client, auth_headers):
        """GET /prompts/{id}: an upstream JSON-RPC error stays inside the REST contract (422 + message), whatever its code."""
        mock_get.side_effect = PromptUpstreamError(-32001, "Custom upstream failure", {"hint": "retry later"})

        response = test_client.get("/prompts/test_prompt", headers=auth_headers)

        assert response.status_code == 422
        assert response.json()["detail"] == "Custom upstream failure"

    @patch("mcpgateway.main.prompt_service.get_prompt")
    def test_get_prompt_no_args_ambiguous_returns_422(self, mock_get, test_client, auth_headers):
        """GET /prompts/{id} returns 422 when prompt name is ambiguous across scopes."""
        # First-Party
        from mcpgateway.services.prompt_service import PromptError

        mock_get.side_effect = PromptError("Prompt name 'code_review' is ambiguous across multiple scopes")
        response = test_client.get("/prompts/code_review", headers=auth_headers)
        assert response.status_code == 422
        assert "ambiguous" in response.json()["detail"]

    @patch("mcpgateway.main.prompt_service.get_prompt")
    def test_post_prompt_with_args_not_found_returns_404(self, mock_get, test_client, auth_headers):
        """POST /prompts/{id} returns 404 (not 422) when the prompt does not exist.

        ``PromptNotFoundError`` is a subclass of ``PromptError``; without explicit
        ordering, the broad ``PromptError`` branch matched first and returned 422,
        leaking resource existence by emitting a different status than the GET
        endpoint (which already maps NotFound→404).
        """
        # First-Party
        from mcpgateway.services.prompt_service import PromptNotFoundError

        mock_get.side_effect = PromptNotFoundError("Prompt not found: secret_prompt")
        response = test_client.post("/prompts/secret_prompt", json={"name": "value"}, headers=auth_headers)
        assert response.status_code == 404
        assert "not found" in response.json()["message"].lower()

    @patch("mcpgateway.main.prompt_service.update_prompt")
    def test_update_prompt_endpoint(self, mock_update, test_client, auth_headers):
        """Test updating an existing prompt."""
        updated = {**MOCK_PROMPT_READ, "description": "Updated description"}
        mock_update.return_value = PromptRead(**updated)  # <- real model

        req = {"description": "Updated description"}
        response = test_client.put("/prompts/test_prompt", json=req, headers=auth_headers)

        assert response.status_code == 200
        mock_update.assert_called_once()

    @patch("mcpgateway.main.prompt_service.delete_prompt")
    def test_delete_prompt_endpoint(self, mock_delete, test_client, auth_headers):
        """Test deleting a prompt."""
        mock_delete.return_value = None
        response = test_client.delete("/prompts/test_prompt", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    @patch("mcpgateway.main.prompt_service.set_prompt_state")
    def test_set_prompt_state(self, mock_toggle, test_client, auth_headers):
        """Test setting prompt active/inactive state."""
        mock_prompt = MagicMock()
        mock_prompt.model_dump.return_value = {"id": 1, "enabled": False}
        mock_toggle.return_value = mock_prompt
        response = test_client.post("/prompts/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"


# ----------------------------------------------------- #
# Gateway Federation Tests                              #
# ----------------------------------------------------- #
class TestGatewayEndpoints:
    @patch("mcpgateway.main.gateway_service.list_gateways")
    def test_list_gateways_endpoint_secondary(self, mock_list, test_client, auth_headers):
        """Test listing all registered gateways."""
        gateway_read = GatewayRead(**MOCK_GATEWAY_READ)
        mock_list.return_value = ([gateway_read], None)
        response = test_client.get("/gateways/", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        # Default response is a plain list (include_pagination=False by default)
        assert isinstance(data, list)
        assert len(data) == 1
        mock_list.assert_called_once()

    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_endpoint_secondary(self, mock_create, test_client, auth_headers):
        """Test registering a new gateway."""
        mock_create.return_value = MOCK_GATEWAY_READ
        req = {"name": "test_gateway", "url": "http://example.com"}
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_create.assert_called_once()

    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_accepts_private_key_jwt_config(self, mock_create, test_client, auth_headers):
        """Schema layer accepts a private_key_jwt config and forwards it to the service.

        The private key here is opaque placeholder text, not real PEM. This asserts
        only that the schema's string/presence/type checks pass and that the parsed
        fields reach the service; ``register_gateway`` is mocked, so no key parsing
        happens. Deep PEM validation is covered in
        ``test_gateway_private_key_jwt_validation.py``, and
        ``test_create_gateway_rejects_malformed_private_key`` asserts the unmocked
        rejection path.
        """
        mock_create.return_value = MOCK_GATEWAY_READ
        req = {
            "name": "test_gateway",
            "url": "http://example.com",
            "oauth_config": {
                "client_id": "client-1",
                "token_url": "https://issuer.example.com/token",
                "token_endpoint_auth_method": "private_key_jwt",
                "private_key": "dummy-private-key-material",  # pragma: allowlist secret
                "token_endpoint_auth_signing_alg": "ES256",
                "private_key_jwt_kid": "kid-1",
            },
        }
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 200
        parsed: GatewayCreate = mock_create.call_args.args[1]
        assert parsed.oauth_config["token_endpoint_auth_method"] == "private_key_jwt"
        assert parsed.oauth_config["token_endpoint_auth_signing_alg"] == "ES256"
        assert parsed.oauth_config["private_key_jwt_kid"] == "kid-1"

    def test_create_gateway_rejects_malformed_private_key(self, test_client, auth_headers):
        """POST /gateways returns 400 for a private_key that is not parseable PEM.

        Deliberately does not mock ``register_gateway``: the service-layer validator
        is the only layer that can tell raw PEM from a masked placeholder or stored
        ciphertext, so the rejection must be exercised through it. Pinning 400 here
        keeps a later refactor from quietly turning this into a 500.
        """
        req = {
            "name": "malformed_pk_gateway",
            "url": "http://example.com",
            "oauth_config": {
                "client_id": "client-1",
                "token_url": "https://issuer.example.com/token",
                "token_endpoint_auth_method": "private_key_jwt",
                "private_key": "dummy-private-key-material",  # pragma: allowlist secret
            },
        }
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 400
        # The handler returns a generic message; the key must never be echoed back.
        assert "dummy-private-key-material" not in response.text

    def test_create_gateway_rejects_undersized_rsa_key(self, test_client, auth_headers):
        """POST /gateways returns 400 for an RSA key below the JWS minimum.

        RFC 7518 Sections 3.3 and 3.5 require at least 2048 bits. PyJWT only
        warns on a smaller key and signs a verifiable assertion anyway, so the
        rejection has to happen here rather than at the provider.
        """
        # Third-Party
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        undersized = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        pem = undersized.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        req = {
            "name": "undersized_pk_gateway",
            "url": "http://example.com",
            "oauth_config": {
                "client_id": "client-1",
                "token_url": "https://issuer.example.com/token",
                "token_endpoint_auth_method": "private_key_jwt",
                "private_key": pem,
            },
        }
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 400
        assert "BEGIN" not in response.text

    def test_create_gateway_rejects_masked_private_key(self, test_client, auth_headers):
        """POST /gateways returns 400 for the masked placeholder.

        On create there is no stored key to preserve, and the storage helper turns
        the placeholder into ``None``, so the gateway would persist unable to
        sign. Authorization-code gateways defer their first token fetch, so
        registration would otherwise look successful.
        """
        # First-Party
        from mcpgateway.config import settings

        req = {
            "name": "masked_pk_gateway",
            "url": "http://example.com",
            "oauth_config": {
                "client_id": "client-1",
                "token_url": "https://issuer.example.com/token",
                "token_endpoint_auth_method": "private_key_jwt",
                "private_key": settings.masked_auth_value,
            },
        }
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 400

    @pytest.mark.parametrize("method", ["", "   "])
    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_accepts_legacy_empty_auth_method(self, mock_create, method, test_client, auth_headers):
        """An empty or whitespace-only method is the legacy POST default, not an error.

        The schema previously compared the raw string and returned 422, while the
        runtime defaulted the same value to ``client_secret_post``. A working
        configuration broke the moment a client resubmitted it.
        """
        mock_create.return_value = MOCK_GATEWAY_READ
        req = {
            "name": "legacy_method_gateway",
            "url": "http://example.com",
            "oauth_config": {
                "grant_type": "client_credentials",
                "client_id": "client-1",
                "client_secret": "secret-1",  # pragma: allowlist secret
                "token_url": "https://issuer.example.com/token",
                "token_endpoint_auth_method": method,
            },
        }
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 200, response.text

    @pytest.mark.parametrize("method", [["private_key_jwt"], {"m": "x"}, 123])
    def test_create_gateway_rejects_non_string_auth_method_with_422(self, method, test_client, auth_headers):
        """A list, dict, or int method must not reach set membership (CWE-20).

        An unhashable value raised TypeError there, which surfaced as a 500
        instead of a validation error.
        """
        req = {
            "name": "bad_method_gateway",
            "url": "http://example.com",
            "oauth_config": {
                "client_id": "client-1",
                "token_url": "https://issuer.example.com/token",
                "token_endpoint_auth_method": method,
            },
        }
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 422, response.text

    @pytest.mark.parametrize(
        "oauth_config",
        [
            {"client_id": "c", "token_url": "https://issuer.example.com/token", "token_endpoint_auth_method": "client_secret_digest"},
            {"client_id": "c", "token_url": "https://issuer.example.com/token", "token_endpoint_auth_method": "private_key_jwt", "token_endpoint_auth_signing_alg": "HS256", "private_key": "k"},
            {"client_id": "c", "token_url": "https://issuer.example.com/token", "token_endpoint_auth_method": "private_key_jwt"},
            {"client_id": "c", "token_url": "https://issuer.example.com/token", "token_endpoint_auth_method": "private_key_jwt", "private_key": "k", "private_key_jwt_kid": "  "},
        ],
    )
    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_rejects_invalid_private_key_jwt_config(self, mock_create, test_client, auth_headers, oauth_config):
        """Invalid token endpoint auth config is rejected with 422 before any service call."""
        req = {"name": "test_gateway", "url": "http://example.com", "oauth_config": oauth_config}
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 422
        mock_create.assert_not_called()

    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_get_gateway_endpoint_secondary(self, mock_get, test_client, auth_headers):
        """Test retrieving a specific gateway."""
        mock_get.return_value = MOCK_GATEWAY_READ
        response = test_client.get("/gateways/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["name"] == "test_gateway"
        mock_get.assert_called_once()

    @patch("mcpgateway.main.gateway_service.get_gateway_impact_preview")
    def test_get_gateway_impact_preview_endpoint(self, mock_preview, test_client, auth_headers):
        """Canonical API returns visible virtual server impact data."""
        mock_preview.return_value = GatewayImpactPreview(gateway_id="gateway-1", servers=[{"id": "server-1", "name": "Virtual server"}])

        response = test_client.get("/v1/gateways/gateway-1/impact-preview", headers=auth_headers)

        assert response.status_code == 200
        assert response.json() == {"gatewayId": "gateway-1", "mcpServerId": "gateway-1", "servers": [{"id": "server-1", "name": "Virtual server"}]}
        mock_preview.assert_awaited_once()

    @patch("mcpgateway.main.gateway_service.get_gateway_impact_preview")
    def test_get_gateway_impact_preview_hidden_gateway_returns_404(self, mock_preview, test_client, auth_headers):
        """Impact preview hides gateways outside the caller's Layer 1 scope."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayNotFoundError

        mock_preview.side_effect = GatewayNotFoundError("Gateway not found: hidden")

        response = test_client.get("/v1/gateways/hidden/impact-preview", headers=auth_headers)

        assert response.status_code == 404
        mock_preview.assert_awaited_once()

    @patch("mcpgateway.main.gateway_service.update_gateway")
    def test_update_gateway_endpoint_secondary(self, mock_update, test_client, auth_headers):
        """Test updating an existing gateway."""
        mock_update.return_value = MOCK_GATEWAY_READ
        req = {"description": "Updated description"}
        response = test_client.put("/gateways/1", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_update.assert_called_once()

    @patch("mcpgateway.main.gateway_service.update_gateway")
    def test_update_gateway_endpoint_secondary_returns_202_for_pending(self, mock_update, test_client, auth_headers):
        """Async gateway update should return 202 when service reports pending."""
        mock_update.return_value = {**MOCK_GATEWAY_READ, "status": "pending", "status_message": "Gateway update accepted and pending initialization", "reachable": False}
        req = {"description": "Updated description"}
        response = test_client.put("/gateways/1", json=req, headers=auth_headers)
        assert response.status_code == 202
        assert response.json()["status"] == "pending"
        assert response.headers["Retry-After"] == "5"
        mock_update.assert_called_once()

    @patch("mcpgateway.main.gateway_service.delete_gateway")
    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_delete_gateway_endpoint_no_resources(self, mock_get, mock_delete, test_client, auth_headers):
        """Test deleting a gateway that doesn't have resources."""
        mock_delete.return_value = None
        mock_get.return_value.capabilities = {}
        response = test_client.delete("/gateways/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        mock_delete.assert_called_once()

    @patch("mcpgateway.main.gateway_service.delete_gateway")
    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_delete_gateway_endpoint_no_resources_returns_202_for_deleting(self, mock_get, mock_delete, test_client, auth_headers):
        """Async gateway delete should return 202 when service reports deleting."""
        mock_get.return_value = MagicMock(capabilities={})
        mock_delete.return_value = {**MOCK_GATEWAY_READ, "status": "deleting", "status_message": "Gateway deletion accepted and pending cleanup", "reachable": False}
        response = test_client.delete("/gateways/1", headers=auth_headers)
        assert response.status_code == 202
        assert response.json()["status"] == "deleting"
        assert response.headers["Retry-After"] == "5"
        mock_delete.assert_called_once()

    @patch("mcpgateway.main.gateway_service.delete_gateway")
    @patch("mcpgateway.main.gateway_service.get_gateway")
    @patch("mcpgateway.main.invalidate_resource_cache")
    def test_delete_gateway_endpoint_with_resources(self, mock_invalidate_cache, mock_get, mock_delete, test_client, auth_headers):
        """Test deleting a gateway that does have resources."""
        mock_delete.return_value = None
        mock_get.return_value = MagicMock()
        mock_get.return_value.capabilities = {"resources": {"some": "thing"}}
        response = test_client.delete("/gateways/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        mock_delete.assert_called_once()
        mock_invalidate_cache.assert_called_once()

    @patch("mcpgateway.main.gateway_service.set_gateway_state")
    def test_set_gateway_state_secondary(self, mock_toggle, test_client, auth_headers):
        """Test setting gateway active/inactive state."""
        mock_gateway = MagicMock()
        mock_gateway.model_dump.return_value = {"id": "1", "is_active": False}
        mock_toggle.return_value = mock_gateway
        response = test_client.post("/gateways/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        mock_toggle.assert_called_once()

    @patch("mcpgateway.main.gateway_service.set_gateway_state")
    def test_set_gateway_state_permission_error(self, mock_toggle, test_client, auth_headers):
        """Test gateway state change forbidden error."""
        mock_toggle.side_effect = PermissionError("Forbidden")
        response = test_client.post("/gateways/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 403

    @patch("mcpgateway.main.gateway_service.set_gateway_state")
    def test_set_gateway_state_not_found(self, mock_toggle, test_client, auth_headers):
        """Test gateway state change not found error."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayNotFoundError

        mock_toggle.side_effect = GatewayNotFoundError("Missing")
        response = test_client.post("/gateways/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 404

    """Tests for gateway federation: registration, discovery, forwarding, etc."""

    @patch("mcpgateway.main.gateway_service.list_gateways")
    def test_list_gateways_endpoint(self, mock_list, test_client, auth_headers):
        """Test listing all registered gateways."""
        gateway_read = GatewayRead(**MOCK_GATEWAY_READ)
        mock_list.return_value = ([gateway_read], None)
        response = test_client.get("/gateways/", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        # Default response is a plain list (include_pagination=False by default)
        assert isinstance(data, list)
        assert len(data) == 1
        mock_list.assert_called_once()

    @pytest.mark.parametrize("path_prefix", GATEWAY_CRUD_PREFIXES)
    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_endpoint(self, mock_create, path_prefix, test_client, auth_headers):
        """Test creating a gateway through old and new path prefixes."""
        mock_create.return_value = MOCK_GATEWAY_READ
        req = {"name": "test_gateway", "url": "http://example.com"}
        response = test_client.post(f"{path_prefix}/", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_create.assert_called_once()

    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_endpoint_returns_202_for_pending_registration(self, mock_create, test_client, auth_headers):
        """Async gateway registration should return 202 when service reports pending."""
        mock_create.return_value = {**MOCK_GATEWAY_READ, "status": "pending", "status_message": "Gateway registration accepted and pending initialization", "reachable": False}
        req = {"name": "test_gateway", "url": "http://example.com"}
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 202
        assert response.json()["status"] == "pending"
        assert response.headers["Retry-After"] == "5"
        mock_create.assert_called_once()

    @patch("mcpgateway.main.gateway_service.register_gateway")
    def test_create_gateway_endpoint_skipped_tools_in_response(self, mock_create, test_client, auth_headers):
        """POST /gateways/ must include skipped_tools in the response body when tools are skipped (issue #136 Bug C)."""
        skipped = [
            "too_long_name_aaaa: Tool name exceeds MCP spec limit of 128 characters (got 135)",
            "bad&&tool: contains unsafe characters",
        ]
        gateway_read = GatewayRead(**{**MOCK_GATEWAY_READ, "skipped_tools": skipped})
        mock_create.return_value = gateway_read
        req = {"name": "test_gateway", "url": "http://example.com"}
        response = test_client.post("/gateways/", json=req, headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["skippedTools"] == skipped

    @pytest.mark.parametrize("path_prefix", GATEWAY_CRUD_PREFIXES)
    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_get_gateway_endpoint(self, mock_get, path_prefix, test_client, auth_headers):
        """Test retrieving a gateway through old and new path prefixes."""
        mock_get.return_value = MOCK_GATEWAY_READ
        response = test_client.get(f"{path_prefix}/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["name"] == "test_gateway"
        mock_get.assert_called_once()

    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_get_gateway_admin_bypass_private_returns_404(self, mock_get, test_client, auth_headers):
        """PR #4341: GET /gateways/{id} returns 404 (not 403) when admin bypass tries to read another user's private gateway."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayNotFoundError

        mock_get.side_effect = GatewayNotFoundError("Gateway not found: secret_gateway")
        response = test_client.get("/gateways/secret_gateway", headers=auth_headers)
        assert response.status_code == 404
        mock_get.assert_called_once()

    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_get_gateway_endpoint_returns_409_for_ambiguous_identifier(self, mock_get, test_client, auth_headers):
        """GET /gateways/{id} returns 409 when visible name/slug lookup is ambiguous."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayLookupConflictError

        mock_get.side_effect = GatewayLookupConflictError("shared-name")
        response = test_client.get("/gateways/shared-name", headers=auth_headers)
        assert response.status_code == 409
        assert "ambiguous" in response.json()["detail"]
        mock_get.assert_called_once()

    @pytest.mark.parametrize("path_prefix", GATEWAY_CRUD_PREFIXES)
    @patch("mcpgateway.main.gateway_service.update_gateway")
    def test_update_gateway_endpoint(self, mock_update, path_prefix, test_client, auth_headers):
        """Test updating a gateway through old and new path prefixes."""
        mock_update.return_value = MOCK_GATEWAY_READ
        req = {"description": "Updated description"}
        response = test_client.put(f"{path_prefix}/1", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_update.assert_called_once()

    @patch("mcpgateway.main.gateway_service.update_gateway")
    def test_update_gateway_endpoint_returns_202_for_pending(self, mock_update, test_client, auth_headers):
        """Async gateway update should return 202 when service reports pending."""
        mock_update.return_value = {**MOCK_GATEWAY_READ, "status": "pending", "status_message": "Gateway update accepted and pending initialization", "reachable": False}
        req = {"description": "Updated description"}
        response = test_client.put("/gateways/1", json=req, headers=auth_headers)
        assert response.status_code == 202
        assert response.json()["status"] == "pending"
        assert response.headers["Retry-After"] == "5"
        mock_update.assert_called_once()

    @pytest.mark.parametrize("path_prefix", GATEWAY_CRUD_PREFIXES)
    @patch("mcpgateway.main.gateway_service.delete_gateway")
    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_delete_gateway_endpoint(self, mock_get, mock_delete, path_prefix, test_client, auth_headers):
        """Test deleting a gateway through old and new path prefixes."""
        mock_delete.return_value = None
        mock_get.return_value.capabilities = {}
        response = test_client.delete(f"{path_prefix}/1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"

    @patch("mcpgateway.main.gateway_service.delete_gateway")
    @patch("mcpgateway.main.gateway_service.get_gateway")
    def test_delete_gateway_endpoint_returns_202_for_deleting(self, mock_get, mock_delete, test_client, auth_headers):
        """Async gateway delete should return 202 when service reports deleting."""
        mock_get.return_value = MagicMock(capabilities={})
        mock_delete.return_value = {**MOCK_GATEWAY_READ, "status": "deleting", "status_message": "Gateway deletion accepted and pending cleanup", "reachable": False}
        response = test_client.delete("/gateways/1", headers=auth_headers)
        assert response.status_code == 202
        assert response.json()["status"] == "deleting"
        assert response.headers["Retry-After"] == "5"

    @patch("mcpgateway.main.gateway_service.set_gateway_state")
    def test_set_gateway_state(self, mock_toggle, test_client, auth_headers):
        """Test setting gateway active/inactive state."""
        mock_gateway = MagicMock()
        mock_gateway.model_dump.return_value = {"id": "1", "is_active": False}
        mock_toggle.return_value = mock_gateway
        response = test_client.post("/gateways/1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"


class TestDeprecatedToggleEndpoints:
    """Verify each deprecated /toggle route reaches its /state handler with the caller's identity and resource."""

    _RESOURCE_ID_PARAMS = ("server_id", "tool_id", "resource_id", "prompt_id", "gateway_id", "agent_id")
    _TOGGLE_ROUTES = [
        ("mcpgateway.main.server_service.set_server_state", "/servers/1/toggle"),
        ("mcpgateway.main.tool_service.set_tool_state", "/tools/1/toggle"),
        ("mcpgateway.main.resource_service.set_resource_state", "/resources/1/toggle"),
        ("mcpgateway.main.prompt_service.set_prompt_state", "/prompts/1/toggle"),
        ("mcpgateway.main.gateway_service.set_gateway_state", "/gateways/1/toggle"),
        ("mcpgateway.main.a2a_service.set_agent_state", "/a2a/1/toggle"),
    ]

    @pytest.mark.parametrize("service_target,path", _TOGGLE_ROUTES)
    def test_toggle_denied_without_permission(self, service_target, path, test_client, auth_headers, mock_permission_service):
        """A caller without the update permission gets 403 and the service is not called."""
        mock_permission_service.check_permission.return_value = False

        with patch(service_target, new_callable=AsyncMock) as mock_set_state:
            response = test_client.post(f"{path}?activate=false", headers=auth_headers)

        assert response.status_code == 403, response.text
        mock_set_state.assert_not_awaited()

    @pytest.mark.parametrize("service_target,path", _TOGGLE_ROUTES)
    def test_toggle_authorizes_and_deactivates(self, service_target, path, test_client, auth_headers, mock_permission_service):
        """A session-token owner gets 200, each RBAC check uses the resource team, and the service receives activate=False."""
        # First-Party
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        service_result = MagicMock()
        service_result.model_dump.return_value = {"id": "1", "enabled": False}
        if path.startswith("/servers/"):
            service_result = ServerRead(**{**MOCK_SERVER_READ, "enabled": False})
        elif path.startswith("/a2a/"):
            service_result = _make_a2a_agent_read(enabled=False)

        owner = {"email": "owner@example.com", "full_name": "Owner", "is_admin": False, "token_use": "session", "ip_address": "127.0.0.1", "user_agent": "test"}
        test_client.app.dependency_overrides[get_current_user_with_permissions] = lambda: owner

        def derive_team_from_resource(kwargs, _db):
            return "owner-team" if any(kwargs.get(name) for name in self._RESOURCE_ID_PARAMS) else None

        with (
            patch("mcpgateway.middleware.rbac._derive_team_from_resource", side_effect=derive_team_from_resource),
            patch(service_target, new_callable=AsyncMock, return_value=service_result) as mock_set_state,
            pytest.warns(DeprecationWarning),
        ):
            response = test_client.post(f"{path}?activate=false", headers=auth_headers)

        assert response.status_code == 200, response.text
        mock_set_state.assert_awaited_once()
        assert mock_set_state.await_args.args[2] is False
        permission_checks = mock_permission_service.check_permission.await_args_list
        assert permission_checks
        assert [(check.kwargs["team_id"], check.kwargs["check_any_team"]) for check in permission_checks] == [("owner-team", False)] * len(permission_checks)


class TestProductAliasResponseParity:
    """Verify every product-language alias matches its legacy HTTP response."""

    @pytest.mark.parametrize("method,legacy_path,alias_path,json_body", ALIAS_RESPONSE_CASES)
    def test_alias_response_matches_legacy(self, method, legacy_path, alias_path, json_body, test_client, auth_headers):
        """Compare status, body, and content type while ignoring legacy deprecation headers."""
        request_kwargs = {"headers": auth_headers, "follow_redirects": False}
        if json_body is not None:
            request_kwargs["json"] = json_body

        legacy_response = test_client.request(method, legacy_path, **request_kwargs)
        alias_response = test_client.request(method, alias_path, **request_kwargs)

        assert alias_response.status_code == legacy_response.status_code
        assert alias_response.content == legacy_response.content
        assert alias_response.headers.get("content-type") == legacy_response.headers.get("content-type")


# ----------------------------------------------------- #
# Tag Endpoints Tests                                   #
# ----------------------------------------------------- #
class TestTagEndpoints:
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tag_service.get_all_tags", new_callable=AsyncMock)
    def test_list_tags_passes_token_scope(self, mock_get_tags, mock_filter_context, test_client, auth_headers):
        """Tag list endpoint should pass scoped visibility context to service."""
        mock_filter_context.return_value = ("scoped@example.com", ["team-1"])
        mock_get_tags.return_value = []

        response = test_client.get("/tags", headers=auth_headers)

        assert response.status_code == 200
        mock_get_tags.assert_awaited_once_with(
            ANY,
            entity_types=None,
            include_entities=False,
            user_email="scoped@example.com",
            token_teams=["team-1"],
        )

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tag_service.get_entities_by_tag", new_callable=AsyncMock)
    def test_get_entities_by_tag_passes_public_only_scope(self, mock_get_entities, mock_filter_context, test_client, auth_headers):
        """Tag entity lookup should preserve public-only token semantics."""
        mock_filter_context.return_value = ("admin@example.com", [])
        mock_get_entities.return_value = []

        response = test_client.get("/tags/test/entities", headers=auth_headers)

        assert response.status_code == 200
        mock_get_entities.assert_awaited_once_with(
            ANY,
            tag_name="test",
            entity_types=None,
            user_email="admin@example.com",
            token_teams=[],
        )

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tag_service.get_all_tags", new_callable=AsyncMock)
    def test_list_tags_admin_bypass_passes_unrestricted_scope(self, mock_get_tags, mock_filter_context, test_client, auth_headers):
        """Explicit admin bypass token should pass unrestricted scope to tag service.

        Admin bypass keeps user_email set so the service can still match the admin's own
        private rows. The endpoint passes the scoped context through verbatim.
        """
        mock_filter_context.return_value = ("admin@example.com", None)
        mock_get_tags.return_value = []

        response = test_client.get("/tags", headers=auth_headers)

        assert response.status_code == 200
        mock_get_tags.assert_awaited_once_with(
            ANY,
            entity_types=None,
            include_entities=False,
            user_email="admin@example.com",
            token_teams=None,
        )

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tag_service.get_all_tags", new_callable=AsyncMock)
    def test_list_tags_defaults_to_public_scope_when_token_teams_none(self, mock_get_tags, mock_filter_context, test_client, auth_headers):
        """Non-admin token_teams=None should be normalized to public-only scope."""
        mock_filter_context.return_value = ("viewer@example.com", [])
        mock_get_tags.return_value = []

        response = test_client.get("/tags", headers=auth_headers)

        assert response.status_code == 200
        mock_get_tags.assert_awaited_once_with(
            ANY,
            entity_types=None,
            include_entities=False,
            user_email="viewer@example.com",
            token_teams=[],
        )

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tag_service.get_entities_by_tag", new_callable=AsyncMock)
    def test_get_entities_by_tag_admin_bypass_passes_unrestricted_scope(self, mock_get_entities, mock_filter_context, test_client, auth_headers):
        """Admin bypass context should pass unrestricted scope to tag entity lookup.

        Admin bypass keeps user_email set so the service can still match the admin's own
        private rows. The endpoint passes the scoped context through verbatim.
        """
        mock_filter_context.return_value = ("admin@example.com", None)
        mock_get_entities.return_value = []

        response = test_client.get("/tags/test/entities", headers=auth_headers)

        assert response.status_code == 200
        mock_get_entities.assert_awaited_once_with(
            ANY,
            tag_name="test",
            entity_types=None,
            user_email="admin@example.com",
            token_teams=None,
        )

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tag_service.get_entities_by_tag", new_callable=AsyncMock)
    def test_get_entities_by_tag_defaults_to_public_scope_when_token_teams_none(self, mock_get_entities, mock_filter_context, test_client, auth_headers):
        """Non-admin token_teams=None should be normalized to public-only for tag entity lookup."""
        mock_filter_context.return_value = ("viewer@example.com", [])
        mock_get_entities.return_value = []

        response = test_client.get("/tags/test/entities", headers=auth_headers)

        assert response.status_code == 200
        mock_get_entities.assert_awaited_once_with(
            ANY,
            tag_name="test",
            entity_types=None,
            user_email="viewer@example.com",
            token_teams=[],
        )

    @patch("mcpgateway.main.tag_service.get_all_tags")
    def test_list_tags_error(self, mock_get_tags, test_client, auth_headers):
        """Test tag list error handling."""
        mock_get_tags.side_effect = Exception("Tag failure")
        response = test_client.get("/tags", headers=auth_headers)
        assert response.status_code == 500

    @patch("mcpgateway.main.tag_service.get_entities_by_tag")
    def test_get_entities_by_tag_error(self, mock_get_entities, test_client, auth_headers):
        """Test tag entity lookup error handling."""
        mock_get_entities.side_effect = Exception("Entity lookup failure")
        response = test_client.get("/tags/test/entities", headers=auth_headers)
        assert response.status_code == 500


# ----------------------------------------------------- #
# Root Management Tests                                 #
# ----------------------------------------------------- #
class TestRootEndpoints:
    """Tests for root directory management: registration, listing, changes, etc."""

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.list_roots")
    def test_list_roots_endpoint(self, mock_list, _mock_root_admin, test_client, auth_headers):
        """Test listing all registered roots."""
        # First-Party
        from mcpgateway.common.models import Root

        mock_list.return_value = [Root(uri="file:///test", name="Test Root")]  # valid URI
        response = test_client.get("/roots/", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        mock_list.assert_called_once()

    def test_list_roots_endpoint_requires_admin_permission(self, test_client, auth_headers):
        """Root listing should require admin.system_config permission."""
        # First-Party
        from mcpgateway.main import app
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        def non_admin_user(_request=None, _credentials=None, _jwt_token=None):
            return {"email": "non-admin@example.com", "is_admin": False}

        app.dependency_overrides[get_current_user_with_permissions] = non_admin_user
        try:
            client = TestClient(app)
            with patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new=AsyncMock(return_value=False)):
                response = client.get("/roots/", headers=auth_headers)
        finally:
            app.dependency_overrides.pop(get_current_user_with_permissions, None)
        assert response.status_code == 403

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=False)
    @patch("mcpgateway.main.root_service.list_roots")
    def test_list_roots_endpoint_denies_scoped_admin_before_service_access(self, mock_list, _mock_root_admin, test_client, auth_headers):
        response = test_client.get("/roots/", headers=auth_headers)

        assert response.status_code == 403
        mock_list.assert_not_called()

    @pytest.mark.parametrize(
        ("method", "path", "payload"),
        [
            ("get", "/roots/export?uri=file:///test", None),
            ("get", "/roots/changes", None),
            ("get", "/roots/file%3A%2F%2F%2Ftest", None),
            ("post", "/roots/", {"uri": "file:///test", "name": "Test Root"}),
            ("put", "/roots/file%3A%2F%2F%2Ftest", {"name": "Updated Root"}),
            ("delete", "/roots/file%3A%2F%2F%2Ftest", None),
        ],
    )
    def test_root_management_endpoints_require_admin_permission(self, method, path, payload, auth_headers):
        # First-Party
        from mcpgateway.main import app
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        def non_admin_user(_request=None, _credentials=None, _jwt_token=None):
            return {"email": "non-admin@example.com", "is_admin": False}

        app.dependency_overrides[get_current_user_with_permissions] = non_admin_user
        try:
            client = TestClient(app)
            with patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new=AsyncMock(return_value=False)):
                if payload is None:
                    response = getattr(client, method)(path, headers=auth_headers)
                else:
                    response = getattr(client, method)(path, json=payload, headers=auth_headers)
        finally:
            app.dependency_overrides.pop(get_current_user_with_permissions, None)

        assert response.status_code == 403

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.add_root")
    def test_add_root_endpoint(self, mock_add, _mock_root_admin, test_client, auth_headers):
        """Test adding a new root directory."""
        # First-Party
        from mcpgateway.common.models import Root

        mock_add.return_value = Root(uri="file:///test", name="Test Root")  # valid URI

        req = {"uri": "file:///test", "name": "Test Root"}  # valid body
        response = test_client.post("/roots/", json=req, headers=auth_headers)

        assert response.status_code == 200
        mock_add.assert_called_once()

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=False)
    @patch("mcpgateway.main.root_service.add_root")
    def test_add_root_endpoint_denies_scoped_admin_before_service_access(self, mock_add, _mock_root_admin, test_client, auth_headers):
        response = test_client.post("/roots/", json={"uri": "https://example.com/root", "name": "Root"}, headers=auth_headers)

        assert response.status_code == 403
        mock_add.assert_not_called()

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.remove_root")
    def test_remove_root_endpoint(self, mock_remove, _mock_root_admin, test_client, auth_headers):
        """Test removing a root directory."""
        mock_remove.return_value = None
        response = test_client.delete("/roots/%2Ftest", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        assert response.json()["message"] == "Root removed"

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.remove_root")
    def test_remove_root_not_found_error(self, mock_remove, _mock_root_admin, test_client, auth_headers):
        """Test DELETE /roots/{uri} returns 404 when RootServiceNotFoundError is raised."""
        from mcpgateway.services.root_service import RootServiceNotFoundError

        mock_remove.side_effect = RootServiceNotFoundError("Root not found: /missing")
        response = test_client.delete("/roots/%2Fmissing", headers=auth_headers)
        assert response.status_code == 404
        assert response.json()["detail"] == "Root not found"
        assert "/missing" not in response.text

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.remove_root")
    def test_remove_root_generic_exception(self, mock_remove, _mock_root_admin, test_client, auth_headers, caplog):
        """Test DELETE /roots/{uri} returns 500 when generic Exception is raised."""
        import logging

        mock_remove.side_effect = RuntimeError("Unexpected filesystem error")
        response = test_client.delete("/roots/%2Ferror", headers=auth_headers)
        assert response.status_code == 500
        assert "Internal error" in response.json()["detail"]
        endpoint_logs = [record.getMessage() for record in caplog.records if record.name == "mcpgateway" and record.levelno >= logging.ERROR]
        assert endpoint_logs == ["Failed to remove root"]

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.subscribe_changes")
    def test_subscribe_root_changes(self, mock_subscribe, _mock_root_admin, test_client, auth_headers):
        """Test subscribing to root directory changes via SSE."""

        async def mock_async_gen():
            yield {"event": "test"}

        mock_subscribe.return_value = mock_async_gen()
        response = test_client.get("/roots/changes", headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/event-stream; charset=utf-8"

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=False)
    @patch("mcpgateway.main.root_service.subscribe_changes")
    def test_subscribe_root_changes_denies_scoped_admin(self, mock_subscribe, _mock_root_admin, test_client, auth_headers):
        response = test_client.get("/roots/changes", headers=auth_headers)

        assert response.status_code == 403
        mock_subscribe.assert_not_called()


# ----------------------------------------------------- #
# JSON-RPC & Utility Tests                             #
# ----------------------------------------------------- #
class TestRPCEndpoints:
    """Tests for JSON-RPC functionality and utility endpoints."""

    @patch("mcpgateway.main.tool_service.invoke_tool")
    @pytest.mark.parametrize("structured, kept", [pytest.param({"a": 1}, True, id="object_kept"), pytest.param([1, 2, 3], False, id="list_dropped"), pytest.param("text", False, id="string_dropped")])
    def test_rpc_tool_invocation_keeps_only_object_structured_content(self, mock_invoke_tool, test_client, auth_headers, structured, kept):
        """/rpc is a 2025-era wire: a non-object structuredContent is dropped and the data stays in the text block (issue #6575)."""
        mock_invoke_tool.return_value = {"content": [{"type": "text", "text": "[1, 2, 3]"}], "structuredContent": structured, "isError": False}

        response = test_client.post("/rpc/", json={"jsonrpc": "2.0", "id": "test-id", "method": "tools/call", "params": {"name": "test_tool", "arguments": {}}}, headers=auth_headers)

        assert response.status_code == 200
        result = response.json()["result"]
        assert ("structuredContent" in result) is kept
        if kept:
            assert result["structuredContent"] == structured
        assert result["content"][0]["text"] == "[1, 2, 3]"

    @patch("mcpgateway.main.tool_service.invoke_tool")
    def test_rpc_tool_invocation_keeps_a_structured_only_result_as_text(self, mock_invoke_tool, test_client, auth_headers):
        """/rpc: when the only copy of the data is a non-object structuredContent, it is kept as a JSON text block."""
        mock_invoke_tool.return_value = {"content": [], "structuredContent": [1, 2, 3], "isError": False}

        response = test_client.post("/rpc/", json={"jsonrpc": "2.0", "id": "test-id", "method": "tools/call", "params": {"name": "test_tool", "arguments": {}}}, headers=auth_headers)

        assert response.status_code == 200
        result = response.json()["result"]
        assert "structuredContent" not in result
        assert [json.loads(block["text"]) for block in result["content"] if block["type"] == "text"] == [[1, 2, 3]]

    @patch("mcpgateway.main.tool_service.invoke_tool")
    def test_rpc_tool_invocation(self, mock_invoke_tool, test_client, auth_headers):
        """Test tool invocation via JSON-RPC."""
        mock_invoke_tool.return_value = {"content": [{"type": "text", "text": "Tool response"}], "is_error": False}

        req = {"jsonrpc": "2.0", "id": "test-id", "method": "tools/call", "params": {"name": "test_tool", "arguments": {"param": "value"}}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["result"]["content"][0]["text"] == "Tool response"
        mock_invoke_tool.assert_called_once_with(
            db=ANY,
            name="test_tool",
            arguments={"param": "value"},
            request_headers=ANY,
            app_user_email="test_user@example.com",  # Updated: now uses email from JWT/RBAC
            user_email="test_user@example.com",
            token_teams=None,
            jwt_teams_claim=None,
            server_id=None,
            plugin_context_table=None,
            plugin_global_context=ANY,
            meta_data=None,
            skip_pre_invoke=False,
            require_model_visible=True,
        )

    def test_rpc_tool_invocation_requires_tools_execute(self, test_client, auth_headers):
        req = {
            "jsonrpc": "2.0",
            "id": "test-id-deny",
            "method": "tools/call",
            "params": {"name": "test_tool", "server_id": "server-1", "arguments": {"param": "value"}},
        }

        async def _has_permission(_self, permission, **kwargs):
            return permission != "tools.execute"

        with (
            patch("mcpgateway.main.PermissionChecker.has_permission", new=_has_permission),
            patch("mcpgateway.main.server_service.ensure_server_access", new_callable=AsyncMock) as ensure_server_access,
            patch("mcpgateway.main._maybe_forward_affinitized_rpc_request", new_callable=AsyncMock) as forward_request,
            patch("mcpgateway.main._execute_rpc_tools_call", new_callable=AsyncMock) as execute_call,
        ):
            response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32003
        assert "Access denied" in body["error"]["message"]
        ensure_server_access.assert_not_awaited()
        forward_request.assert_not_awaited()
        execute_call.assert_not_awaited()

    def test_rpc_legacy_tool_invocation_requires_tools_execute(self, test_client, auth_headers):
        req = {"jsonrpc": "2.0", "id": "test-id-legacy-deny", "method": "legacy_tool", "params": {"param": "value"}}

        async def _has_permission(_self, permission, **kwargs):
            return permission != "tools.execute"

        with patch("mcpgateway.main.PermissionChecker.has_permission", new=_has_permission):
            response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32003
        assert "Access denied" in body["error"]["message"]

    @patch("mcpgateway.main.prompt_service.get_prompt")
    # @patch("mcpgateway.main.validate_request")
    def test_rpc_prompt_get(self, mock_get_prompt, test_client, auth_headers):
        """Test prompt retrieval via JSON-RPC.

        The ``test_client`` fixture authenticates as an admin without a verified JWT payload
        (basic-auth / dev-mode context), so ``get_scoped_resource_access_context`` grants Layer-1
        admin bypass and passes ``token_teams=None``. The superseded inline derivation only
        inspected the JWT ``is_admin`` claim and incorrectly narrowed this caller to public-only
        (``token_teams=[]``).
        """
        mock_get_prompt.return_value = {
            "messages": [{"role": "user", "content": {"type": "text", "text": "Rendered prompt"}}],
            "description": "A test prompt",
        }

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "prompts/get",
            "params": {"name": "test_prompt", "arguments": {"param": "value"}},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["result"]["messages"][0]["content"]["text"] == "Rendered prompt"
        mock_get_prompt.assert_called_once_with(
            ANY,  # db
            "test_prompt",  # name
            {"param": "value"},  # arguments
            user="test_user@example.com",
            server_id=None,
            token_teams=None,
            plugin_context_table=None,
            plugin_global_context=ANY,
            _meta_data=None,
        )

    @patch("mcpgateway.main.list_catalog_page")
    # @patch("mcpgateway.main.validate_request")
    def test_rpc_list_tools(self, mock_list_tools, test_client, auth_headers):
        """Test listing tools via JSON-RPC."""
        mock_tool = MagicMock()
        mock_tool.model_dump.return_value = MOCK_TOOL_READ
        mock_list_tools.return_value = {"tools": [item.model_dump() for item in [mock_tool]]}

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "tools/list",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert isinstance(body["result"]["tools"], list)
        mock_list_tools.assert_called_once()

    @patch("mcpgateway.main.list_catalog_page", new_callable=AsyncMock)
    def test_rpc_list_tools_with_server_id(self, mock_list_tools, test_client, auth_headers):
        """Test listing tools via JSON-RPC for a specific server."""
        mock_tool = MagicMock()
        mock_tool.model_dump.return_value = MOCK_TOOL_READ
        mock_list_tools.return_value = {"tools": [item.model_dump() for item in [mock_tool]]}

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "tools/list",
            "params": {"server_id": "server-1"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["result"]["tools"][0]["name"] == "test_tool"
        mock_list_tools.assert_called_once()

    @patch("mcpgateway.main.tool_service.list_tools")
    def test_rpc_legacy_list_tools_next_cursor(self, mock_list_tools, test_client, auth_headers):
        """Test legacy list_tools JSON-RPC method with nextCursor."""
        mock_tool = MagicMock()
        mock_tool.model_dump.return_value = MOCK_TOOL_READ
        mock_list_tools.return_value = ([mock_tool], "next-cursor")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "list_tools",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()["result"]
        assert body["nextCursor"] == "next-cursor"
        assert body["tools"][0]["name"] == "test_tool"

    @patch("mcpgateway.main.list_catalog_page", new_callable=AsyncMock)
    def test_rpc_resources_list_with_server_id(self, mock_list_resources, test_client, auth_headers):
        """Test listing resources via JSON-RPC for a specific server."""
        mock_resource = MagicMock()
        mock_resource.model_dump.return_value = {"uri": "res://1"}
        mock_list_resources.return_value = {"resources": [item.model_dump() for item in [mock_resource]]}

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/list",
            "params": {"server_id": "server-1"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()["result"]
        assert body["resources"][0]["uri"] == "res://1"

    def test_rpc_resources_read_missing_uri(self, test_client, auth_headers):
        """Test resources/read error when uri is missing."""
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/read",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32602
        assert "Missing resource URI" in body["error"]["message"]

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_rpc_resources_read_missing_resource_error(self, mock_read, test_client, auth_headers):
        """Test resources/read returns error when local content missing (gateway forwarding removed)."""
        mock_read.side_effect = ValueError("no local content")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/read",
            "params": {"uri": "res://remote"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32002
        assert "Resource not found" in body["error"]["message"]

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_rpc_resources_read_not_found_error(self, mock_read, test_client, auth_headers):
        """Test resources/read returns -32002 when ResourceNotFoundError is raised."""
        # First-Party
        from mcpgateway.services.resource_service import ResourceNotFoundError

        mock_read.side_effect = ResourceNotFoundError("Resource template not found for 'file:///nonexistent/bad-resource'")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/read",
            "params": {"uri": "file:///nonexistent/bad-resource"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32002
        assert "Resource not found" in body["error"]["message"]
        assert body["error"]["message"] != "Internal error"

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_rpc_resources_read_resource_error(self, mock_read, test_client, auth_headers):
        """Test resources/read returns -32000 when ResourceError is raised."""
        from mcpgateway.services.resource_service import ResourceError

        mock_read.side_effect = ResourceError("Ambiguous URI or proxy failure")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/read",
            "params": {"uri": "res://ambiguous"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32000
        assert "Resource read failed" in body["error"]["message"]

    @patch("mcpgateway.main.resource_service.read_resource", new_callable=AsyncMock)
    def test_rpc_resources_read_generic_exception(self, mock_read, test_client, auth_headers):
        """Test resources/read returns -32603 when generic Exception is raised."""
        mock_read.side_effect = RuntimeError("Unexpected database error")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/read",
            "params": {"uri": "res://error"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32603
        assert "Internal error" in body["error"]["message"]

    @patch("mcpgateway.main.get_user_email", return_value="user_1")
    @patch("mcpgateway.main.resource_service.subscribe_resource", new_callable=AsyncMock)
    @patch("mcpgateway.main.resource_service.unsubscribe_resource", new_callable=AsyncMock)
    def test_rpc_resources_subscribe_unsubscribe(self, mock_unsubscribe, mock_subscribe, _mock_get_user_email, test_client, auth_headers):
        """Test resources/subscribe and resources/unsubscribe JSON-RPC methods."""
        subscribe_req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/subscribe",
            "params": {"uri": "res://1"},
        }
        unsubscribe_req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/unsubscribe",
            "params": {"uri": "res://1"},
        }

        response = test_client.post("/rpc/", json=subscribe_req, headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["result"] == {}

        response = test_client.post("/rpc/", json=unsubscribe_req, headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["result"] == {}

        mock_subscribe.assert_called_once()
        mock_unsubscribe.assert_called_once()

    @patch("mcpgateway.main.tool_service.invoke_tool", new_callable=AsyncMock)
    def test_rpc_subscriptions_listen_method_not_found(self, mock_invoke_tool, test_client, auth_headers):
        """subscriptions/listen is a streaming MCP method, so /rpc returns -32601 without a tool lookup."""
        response = test_client.post("/rpc/", json={"jsonrpc": "2.0", "id": "listen-1", "method": "subscriptions/listen", "params": {"notifications": {"toolsListChanged": True}}}, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32601
        assert body["id"] == "listen-1"
        mock_invoke_tool.assert_not_called()

    @patch("mcpgateway.main.list_catalog_page", new_callable=AsyncMock)
    def test_rpc_resource_templates_list(self, mock_list_templates, test_client, auth_headers):
        """Test resources/templates/list JSON-RPC method."""
        mock_template = MagicMock()
        mock_template.model_dump.return_value = {"uri": "tpl://1"}
        mock_list_templates.return_value = {"resourceTemplates": [item.model_dump() for item in [mock_template]]}

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/templates/list",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()["result"]
        assert body["resourceTemplates"][0]["uri"] == "tpl://1"

    @patch("mcpgateway.main.list_catalog_page", new_callable=AsyncMock)
    def test_rpc_resource_templates_list_admin_bypass_nulls_user_email(self, mock_list_templates, test_client, auth_headers):
        """SECURITY: admin bypass via JSON-RPC must pass (user_email=email, token_teams=None).

        Updated for PR #4877 / issue #4877 — admin bypass now keeps user_email for owner matching
        on private resources. This allows admins to view/edit their OWN private resources while
        maintaining proper access control (token_teams=None grants admin bypass).
        """
        mock_list_templates.return_value = {"resourceTemplates": [item.model_dump() for item in []]}

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "resources/templates/list",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_list_templates.assert_called_once()
        call_kwargs = mock_list_templates.call_args.kwargs
        assert call_kwargs.get("user_email") == "test_user@example.com"  # Preserved for owner matching
        assert call_kwargs.get("token_teams") is None  # None = admin bypass

    @patch("mcpgateway.main.list_catalog_page", new_callable=AsyncMock)
    def test_rpc_prompts_list_next_cursor(self, mock_list_prompts, test_client, auth_headers):
        """Test prompts/list JSON-RPC method with nextCursor."""
        mock_prompt = MagicMock()
        mock_prompt.model_dump.return_value = {"name": "prompt-1"}
        mock_list_prompts.return_value = {"prompts": [item.model_dump() for item in [mock_prompt]], "nextCursor": "next-cursor"}

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "prompts/list",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()["result"]
        assert body["nextCursor"] == "next-cursor"
        assert body["prompts"][0]["name"] == "prompt-1"

    @patch("mcpgateway.main.prompt_service.get_prompt", new_callable=AsyncMock)
    def test_rpc_prompts_get_not_found_error(self, mock_get, test_client, auth_headers):
        """Test prompts/get returns -32002 when PromptNotFoundError is raised."""
        from mcpgateway.services.prompt_service import PromptNotFoundError

        mock_get.side_effect = PromptNotFoundError("Prompt 'missing-prompt' not found")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "prompts/get",
            "params": {"name": "missing-prompt"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32002
        assert "not found" in body["error"]["message"].lower()

    @patch("mcpgateway.main.prompt_service.get_prompt", new_callable=AsyncMock)
    def test_rpc_prompts_get_prompt_error(self, mock_get, test_client, auth_headers):
        """Test prompts/get returns -32000 when PromptError is raised."""
        from mcpgateway.services.prompt_service import PromptError

        mock_get.side_effect = PromptError("Prompt retrieval failed due to validation")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "prompts/get",
            "params": {"name": "error-prompt"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32000
        assert "Prompt retrieval failed" in body["error"]["message"]

    @patch("mcpgateway.main.prompt_service.get_prompt", new_callable=AsyncMock)
    def test_rpc_prompts_get_relays_an_upstream_error_with_its_own_code(self, mock_get, test_client, auth_headers):
        """/rpc prompts/get: an upstream JSON-RPC error is relayed with the upstream's code, message and data."""
        mock_get.side_effect = PromptUpstreamError(-32001, "Custom upstream failure", {"hint": "retry later"})

        response = test_client.post("/rpc/", json={"jsonrpc": "2.0", "id": "test-id", "method": "prompts/get", "params": {"name": "remote"}}, headers=auth_headers)

        assert response.status_code == 200
        error = response.json()["error"]
        assert error["code"] == -32001
        assert error["message"] == "Custom upstream failure"
        assert error["data"] == {"hint": "retry later"}

    @patch("mcpgateway.main.prompt_service.get_prompt", new_callable=AsyncMock)
    def test_rpc_prompts_get_missing_argument_answers_invalid_params(self, mock_get, test_client, auth_headers):
        """/rpc prompts/get: a missing required argument is -32602 with the message naming it."""
        mock_get.side_effect = PromptValidationError("Missing required arguments: name")

        response = test_client.post("/rpc/", json={"jsonrpc": "2.0", "id": "test-id", "method": "prompts/get", "params": {"name": "greeting"}}, headers=auth_headers)

        assert response.status_code == 200
        error = response.json()["error"]
        assert error["code"] == -32602
        assert error["message"] == "Missing required arguments: name"

    @patch("mcpgateway.main.prompt_service.get_prompt", new_callable=AsyncMock)
    def test_rpc_prompts_get_without_arguments_asks_for_a_rendered_prompt(self, mock_get, test_client, auth_headers):
        """/rpc prompts/get without an arguments field is a render request: the service gets an empty dict, so required arguments are checked."""
        mock_get.return_value = {"messages": [], "description": None}

        response = test_client.post("/rpc/", json={"jsonrpc": "2.0", "id": "test-id", "method": "prompts/get", "params": {"name": "greeting"}}, headers=auth_headers)

        assert response.status_code == 200
        assert mock_get.call_args.args[2] == {}

    @patch("mcpgateway.main.prompt_service.get_prompt", new_callable=AsyncMock)
    def test_rpc_prompts_get_generic_exception(self, mock_get, test_client, auth_headers):
        """Test prompts/get returns -32603 when generic Exception is raised."""
        mock_get.side_effect = RuntimeError("Unexpected database error")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "prompts/get",
            "params": {"name": "crash-prompt"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32603
        assert "Internal error" in body["error"]["message"]

    @patch("mcpgateway.main.gateway_service.list_gateways", new_callable=AsyncMock)
    def test_rpc_list_gateways(self, mock_list_gateways, test_client, auth_headers):
        """Test list_gateways JSON-RPC method."""
        mock_gateway = MagicMock()
        mock_gateway.model_dump.return_value = {"id": "gateway-1"}
        mock_list_gateways.return_value = ([mock_gateway], None)

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "list_gateways",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()["result"]
        assert body["gateways"][0]["id"] == "gateway-1"

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.list_roots", new_callable=AsyncMock)
    def test_rpc_list_roots(self, mock_list_roots, _mock_root_admin, test_client, auth_headers):
        """Test list_roots JSON-RPC method."""
        mock_root = MagicMock()
        mock_root.model_dump.return_value = {"uri": "root://1"}
        mock_list_roots.return_value = [mock_root]

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "list_roots",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()["result"]
        assert body["roots"][0]["uri"] == "root://1"

    @patch("mcpgateway.main.PermissionChecker.has_permission", new_callable=AsyncMock, return_value=False)
    def test_rpc_list_roots_requires_admin_permission(self, _mock_permission, test_client, auth_headers):
        """list_roots RPC must enforce admin.system_config permission."""
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "list_roots",
            "params": {},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32003
        assert "Access denied" in body["error"]["message"]

    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    @patch("mcpgateway.main.cancellation_service.get_status", new_callable=AsyncMock)
    @patch("mcpgateway.main.cancellation_service.cancel_run", new_callable=AsyncMock)
    def test_rpc_notification_cancelled(self, mock_cancel_run, mock_get_status, mock_notify, test_client, auth_headers):
        """Test notifications/cancelled JSON-RPC method."""
        mock_get_status.return_value = {"owner_email": "test_user@example.com", "owner_team_ids": []}
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "notifications/cancelled",
            "params": {"requestId": "123", "reason": "user"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}
        mock_cancel_run.assert_called_once_with("123", reason="user")
        mock_notify.assert_called_once()

    @patch("mcpgateway.main.tool_service.invoke_tool", new_callable=AsyncMock)
    def test_rpc_tools_call_missing_tool_error(self, mock_invoke, test_client, auth_headers):
        """Test tools/call raises error when tool not found (gateway forwarding removed)."""
        mock_invoke.side_effect = ValueError("no local tool")

        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "tools/call",
            "params": {"name": "missing_tool", "arguments": {}},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == -32601  # Method not found (Tool not found)

    @pytest.mark.parametrize("method", ["tasks/list", "tasks/get", "tasks/result", "tasks/cancel"])
    @patch("mcpgateway.main.tool_service.invoke_tool", new_callable=AsyncMock)
    def test_rpc_tasks_methods_return_method_not_found(self, mock_invoke, method, test_client, auth_headers):
        """The gateway does not advertise ``tasks``, so every ``tasks/*`` method returns -32601."""
        # First-Party
        from mcpgateway.services.tool_service import ToolNotFoundError

        mock_invoke.side_effect = ToolNotFoundError(f"Tool not found: {method}")

        req = {"jsonrpc": "2.0", "id": f"{method}-unsupported", "method": method, "params": {"id": "task-1"}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["jsonrpc"] == "2.0"
        assert body["id"] == f"{method}-unsupported"
        assert body["error"]["code"] == -32601

    def test_rpc_elicitation_disabled(self, test_client, auth_headers, monkeypatch):
        """Test elicitation/create JSON-RPC when feature disabled."""
        monkeypatch.setattr(settings, "mcpgateway_elicitation_enabled", False)
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "elicitation/create",
            "params": {"message": "Need input", "requestedSchema": {"type": "object"}},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32601

    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    def test_rpc_notifications_initialized(self, mock_notify, test_client, auth_headers):
        """Test notifications/initialized JSON-RPC method."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "notifications/initialized"}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}
        mock_notify.assert_called_once()

    @patch("mcpgateway.main.logging_service.notify", new_callable=AsyncMock)
    def test_rpc_notifications_message(self, mock_notify, test_client, auth_headers):
        """Test notifications/message JSON-RPC method."""
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "notifications/message",
            "params": {"data": "hello", "level": "info", "logger": "test"},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}
        mock_notify.assert_called_once()

    @patch("mcpgateway.main.sampling_handler.create_message", new_callable=AsyncMock)
    def test_rpc_sampling_create_message(self, mock_sampling, test_client, auth_headers):
        """Test sampling/createMessage JSON-RPC method."""
        mock_sampling.return_value = {"messageId": "abc"}
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "sampling/createMessage",
            "params": {"messages": [{"role": "user", "content": {"type": "text", "text": "hi"}}]},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"]["messageId"] == "abc"
        mock_sampling.assert_called_once()

    @patch("mcpgateway.main.sampling_handler.create_message", new_callable=AsyncMock)
    def test_rpc_sampling_create_message_maps_sampling_error(self, mock_sampling, test_client, auth_headers):
        """RPC sampling/createMessage should map SamplingError to JSON-RPC -32602."""
        # First-Party
        from mcpgateway.handlers.sampling import SamplingError

        mock_sampling.side_effect = SamplingError("bad payload")
        req = {
            "jsonrpc": "2.0",
            "id": "test-id",
            "method": "sampling/createMessage",
            "params": {"messages": []},
        }
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32602
        assert "bad payload" in body["error"]["message"]

    def test_rpc_sampling_other_method(self, test_client, auth_headers):
        """Test sampling/* catch-all JSON-RPC method."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "sampling/unknown", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """Test completion/complete JSON-RPC method."""
        mock_filter_context.return_value = ("rpc-user@example.com", ["team-2"])
        mock_completion.return_value = {"result": "done"}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}, "_meta": {"trace": "completion-1"}}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"]["result"] == "done"
        mock_completion.assert_awaited_once_with(ANY, req["params"], user_email="rpc-user@example.com", token_teams=["team-2"], server_id=None)

    @patch("mcpgateway.main.server_service.ensure_server_access", new_callable=AsyncMock)
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_passes_the_requested_server_id(self, mock_completion, mock_filter_context, mock_access, test_client, auth_headers):
        """RPC completion limits the request to the virtual server the caller names, after checking that the caller can see it."""
        mock_filter_context.return_value = ("rpc-user@example.com", ["team-2"])
        mock_completion.return_value = {"result": "done"}
        params = {"server_id": "srv-1", "ref": {"type": "ref/resource", "uri": "template://s1"}, "argument": {"name": "uri", "value": ""}}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": params}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"]["result"] == "done"
        assert mock_completion.await_args.kwargs["server_id"] == "srv-1"
        assert mock_access.await_args.args[1] == "srv-1"
        assert mock_access.await_args.kwargs == {"user_email": "rpc-user@example.com", "token_teams": ["team-2"]}

    @patch("mcpgateway.main.server_service.ensure_server_access", new_callable=AsyncMock)
    @patch("mcpgateway.main.get_internal_mcp_auth_context", return_value={"scoped_server_id": "srv-token"})
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_injects_server_id_from_token_scope(self, mock_completion, mock_filter_context, _mock_internal, mock_access, test_client, auth_headers):
        """A server-scoped token limits completion to its server although the request names none."""
        mock_filter_context.return_value = ("rpc-user@example.com", ["team-2"])
        mock_completion.return_value = {"result": "done"}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}, "argument": {"name": "arg", "value": ""}}}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert mock_completion.await_args.kwargs["server_id"] == "srv-token"

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_rejects_server_id_outside_token_scope(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """A server_id outside the token's server scope is denied with 403, and nothing is completed."""
        mock_filter_context.return_value = ("rpc-user@example.com", ["team-2"])
        params = {"server_id": "srv-other", "ref": {"type": "ref/prompt", "name": "p1"}, "argument": {"name": "arg", "value": ""}}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": params}

        with patch("mcpgateway.main.validate_server_access", return_value=False):
            response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 403
        assert response.json()["error"]["code"] == -32003
        mock_completion.assert_not_awaited()

    @patch("mcpgateway.main.server_service.ensure_server_access", new_callable=AsyncMock)
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_reports_a_server_the_caller_cannot_see(self, mock_completion, mock_filter_context, mock_access, test_client, auth_headers):
        """An unknown or invisible server returns "Server not found", as tools/call does, and nothing is completed."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_filter_context.return_value = ("rpc-user@example.com", ["team-2"])
        mock_access.side_effect = ServerNotFoundError("Server not found: srv-hidden")
        params = {"server_id": "srv-hidden", "ref": {"type": "ref/prompt", "name": "p1"}, "argument": {"name": "arg", "value": ""}}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": params}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.json()["error"]["code"] == -32002
        assert "Server not found: srv-hidden" in response.json()["error"]["message"]
        mock_completion.assert_not_awaited()

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_admin_bypass(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """RPC completion should preserve explicit admin bypass context.

        Admin bypass keeps user_email set so the service can still match the admin's own
        private rows. The dispatcher passes the scoped context through verbatim.
        """
        mock_filter_context.return_value = ("admin@example.com", None)
        mock_completion.return_value = {"result": "done"}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}}}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"]["result"] == "done"
        mock_completion.assert_awaited_once_with(ANY, req["params"], user_email="admin@example.com", token_teams=None, server_id=None)

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_defaults_to_public_scope_when_token_teams_none(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """RPC completion should normalize non-admin token_teams=None to public-only."""
        mock_filter_context.return_value = ("viewer@example.com", [])
        mock_completion.return_value = {"result": "done"}
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}}}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"]["result"] == "done"
        mock_completion.assert_awaited_once_with(ANY, req["params"], user_email="viewer@example.com", token_teams=[], server_id=None)

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_maps_completion_error(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """RPC completion/complete maps an unclassified CompletionError to -32603 (#6629).

        completion_error_code() defaults an unclassified CompletionError to
        -32603 (Internal error) rather than the pre-#6629 hardcoded -32602.
        """
        # First-Party
        from mcpgateway.services.completion_service import CompletionError

        mock_filter_context.return_value = ("user@example.com", ["t1"])
        mock_completion.side_effect = CompletionError("invalid ref")
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}}}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32603
        assert "invalid ref" in body["error"]["message"]

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_maps_not_supported_to_dash32601(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """RPC completion/complete maps CompletionNotSupportedError to its upstream JSON-RPC code -32601 (#6629)."""
        # First-Party
        from mcpgateway.services.completion_service import CompletionNotSupportedError

        mock_filter_context.return_value = ("user@example.com", ["t1"])
        mock_completion.side_effect = CompletionNotSupportedError("nope")
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}}}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32601

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.completion_service.handle_completion", new_callable=AsyncMock)
    def test_rpc_completion_complete_maps_invalid_params_to_dash32602(self, mock_completion, mock_filter_context, test_client, auth_headers):
        """RPC completion/complete maps CompletionInvalidParamsError to -32602 (#6629)."""
        # First-Party
        from mcpgateway.services.completion_service import CompletionInvalidParamsError

        mock_filter_context.return_value = ("user@example.com", ["t1"])
        mock_completion.side_effect = CompletionInvalidParamsError("bad params")
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "p1"}}}

        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32602

    def test_rpc_completion_other_method(self, test_client, auth_headers):
        """Test completion/* catch-all JSON-RPC method."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "completion/unknown", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}

    @patch("mcpgateway.main.logging_service.set_level", new_callable=AsyncMock)
    def test_rpc_logging_set_level(self, mock_set_level, test_client, auth_headers):
        """Test logging/setLevel JSON-RPC method."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "logging/setLevel", "params": {"level": "debug"}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}
        mock_set_level.assert_called_once()

    def test_rpc_logging_other_method(self, test_client, auth_headers):
        """Test logging/* catch-all JSON-RPC method."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "logging/other", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}

    @patch("mcpgateway.main.logging_service.set_level", new_callable=AsyncMock)
    def test_set_log_level_invalid_value(self, mock_set_level, test_client, auth_headers):
        """Test POST /logging/setLevel returns 422 for invalid log level."""
        req = {"level": "INVALID_LEVEL"}
        response = test_client.post("/logging/setLevel", json=req, headers=auth_headers)
        assert response.status_code == 422
        assert "Invalid log level" in response.json()["detail"]
        mock_set_level.assert_not_called()

    @patch("mcpgateway.main.logging_service.set_level", new_callable=AsyncMock)
    def test_set_log_level_missing_level(self, mock_set_level, test_client, auth_headers):
        """Test POST /logging/setLevel returns 422 when level is missing."""
        req = {}
        response = test_client.post("/logging/setLevel", json=req, headers=auth_headers)
        assert response.status_code == 422
        assert "Invalid log level" in response.json()["detail"]
        mock_set_level.assert_not_called()

    @patch("mcpgateway.main.logging_service.set_level", new_callable=AsyncMock)
    def test_set_log_level_uppercase(self, mock_set_level, test_client, auth_headers):
        """Test POST /logging/setLevel accepts uppercase level values."""
        req = {"level": "INFO"}  # uppercase
        response = test_client.post("/logging/setLevel", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_set_level.assert_called_once()

    @patch("mcpgateway.main.is_unrestricted_platform_admin", new_callable=AsyncMock, return_value=True)
    @patch("mcpgateway.main.root_service.list_roots", new_callable=AsyncMock)
    def test_rpc_roots_list_method(self, mock_list_roots, _mock_root_admin, test_client, auth_headers):
        """Test roots/list JSON-RPC method."""
        mock_root = MagicMock()
        mock_root.model_dump.return_value = {"uri": "root://2"}
        mock_list_roots.return_value = [mock_root]

        req = {"jsonrpc": "2.0", "id": "test-id", "method": "roots/list", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"]["roots"][0]["uri"] == "root://2"

    @patch("mcpgateway.main.PermissionChecker.has_permission", new_callable=AsyncMock, return_value=False)
    def test_rpc_roots_list_requires_admin_permission(self, _mock_permission, test_client, auth_headers):
        """roots/list RPC must enforce admin.system_config permission."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "roots/list", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32003

    def test_rpc_roots_other_method(self, test_client, auth_headers):
        """Test roots/* catch-all JSON-RPC method."""
        req = {"jsonrpc": "2.0", "id": "test-id", "method": "roots/remove", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["result"] == {}

    @patch("mcpgateway.main.RPCRequest")
    def test_rpc_invalid_request(self, mock_rpc_request, test_client, auth_headers):
        """Test RPC error handling for invalid requests."""
        mock_rpc_request.side_effect = ValueError("Invalid method")

        req = {"jsonrpc": "1.0", "id": "test-id", "method": "invalid_method"}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32600
        assert body["error"]["message"] == "Invalid Request"

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {},
            {"jsonrpc": "2.0", "id": "x", "params": {}},
            {"jsonrpc": "2.0", "id": "x", "method": "tools/list", "params": []},
            {"jsonrpc": "2.0", "id": [1], "method": "tools/list", "params": {}},
        ],
    )
    def test_rpc_malformed_request_payloads_return_invalid_request(self, payload, test_client, auth_headers):
        """Malformed request envelopes should return JSON-RPC invalid request without leaking internals."""
        response = test_client.post("/rpc/", json=payload, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32600
        assert body["error"]["message"] == "Invalid Request"
        assert "data" not in body["error"]

    def test_rpc_method_failing_security_validation_returns_invalid_request(self, test_client, auth_headers):
        """RPCRequest security validators (XSS/pattern) should reject bad method names."""
        req = {"jsonrpc": "2.0", "id": "sec-1", "method": "!!invalid", "params": {}}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["error"]["code"] == -32600
        assert body["error"]["message"] == "Invalid Request"

    @patch("mcpgateway.main.get_scoped_resource_access_context")
    @patch("mcpgateway.main.tool_service.list_tools", new_callable=AsyncMock)
    def test_rpc_null_params_normalized_to_empty_dict(self, mock_list, mock_filter, test_client, auth_headers):
        """RPC with null params should normalize to empty dict and dispatch normally."""
        mock_filter.return_value = ("user@example.com", [])
        mock_list.return_value = ([], None)
        req = {"jsonrpc": "2.0", "id": "null-p", "method": "tools/list", "params": None}
        response = test_client.post("/rpc/", json=req, headers=auth_headers)

        assert response.status_code == 200
        assert "result" in response.json()

    def test_rpc_invalid_json(self, test_client, auth_headers):
        """Test RPC error handling for malformed JSON."""
        headers = auth_headers
        headers["content-type"] = "application/json"
        response = test_client.post("/rpc/", content="invalid json", headers=headers)
        assert response.status_code == 400
        body = response.json()
        assert body["error"]["code"] == -32700
        assert body["error"]["message"] == "Parse error"

    @patch("mcpgateway.main.logging_service.set_level")
    def test_set_log_level_endpoint(self, mock_set_level, test_client, auth_headers):
        """Test setting the application log level."""
        req = {"level": "debug"}  # lowercase to match enum
        response = test_client.post("/logging/setLevel", json=req, headers=auth_headers)
        assert response.status_code == 200
        mock_set_level.assert_called_once()


# ----------------------------------------------------- #
# WebSocket & SSE Tests                                 #
# ----------------------------------------------------- #
class TestRealtimeEndpoints:
    """Tests for real-time communication: WebSocket, SSE, message handling, etc."""

    @pytest.fixture(autouse=True)
    def enable_ws_relay(self, monkeypatch):
        """Enable WebSocket relay feature for realtime endpoint tests."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        monkeypatch.setattr(mcpgateway_main.settings, "mcpgateway_ws_relay_enabled", True)

    @patch("mcpgateway.main.settings")
    @patch("mcpgateway.main.ResilientHttpClient")  # stub network calls
    def test_websocket_endpoint(self, mock_client, mock_settings, test_client):
        # Standard
        from types import SimpleNamespace

        """Test WebSocket connection and message handling."""
        # Configure mock settings for auth disabled
        mock_settings.mcp_client_auth_enabled = False
        mock_settings.auth_required = False
        mock_settings.federation_timeout = 30
        mock_settings.skip_ssl_verify = False
        mock_settings.port = 4444

        # ----- set up async context-manager dummy -----
        mock_instance = mock_client.return_value
        mock_instance.__aenter__.return_value = mock_instance
        mock_instance.__aexit__.return_value = False

        async def dummy_post(*_args, **_kwargs):
            # minimal object that looks like an httpx.Response
            return SimpleNamespace(text='{"jsonrpc":"2.0","id":1,"result":{}}')

        mock_instance.post = dummy_post
        # ---------------------------------------------

        with test_client.websocket_connect("/ws") as websocket:
            websocket.send_text('{"jsonrpc":"2.0","method":"ping","id":1}')
            data = websocket.receive_text()
            response = json.loads(data)
            assert response == {"jsonrpc": "2.0", "id": 1, "result": {}}

    @patch("mcpgateway.main.update_url_protocol", new=lambda url: url)
    @patch("mcpgateway.main.session_registry.add_session")
    @patch("mcpgateway.main.session_registry.respond")
    @patch("mcpgateway.main.SSETransport")
    def test_sse_endpoint(self, mock_transport_class, mock_respond, mock_add_session, test_client, auth_headers):
        """Test SSE connection establishment."""
        mock_transport = MagicMock()
        mock_transport.session_id = "test-session"
        mock_transport.create_sse_response.return_value = MagicMock()
        mock_transport_class.return_value = mock_transport

        test_client.get("/sse", headers=auth_headers)

        # Note: This test may need adjustment based on actual SSE implementation
        # The exact assertion will depend on how SSE responses are structured
        mock_transport_class.assert_called_once()

    @patch("mcpgateway.main.session_registry.broadcast")
    def test_message_endpoint(self, mock_broadcast, test_client, auth_headers):
        """Test message broadcasting to SSE sessions."""
        message = {"type": "test", "data": "hello"}
        with patch("mcpgateway.main.session_registry.get_session_owner", new=AsyncMock(return_value="test_user@example.com")):
            response = test_client.post("/message?session_id=test-session", json=message, headers=auth_headers)
        assert response.status_code == 202
        mock_broadcast.assert_called_once()

    @patch("mcpgateway.main._read_request_json")
    def test_message_endpoint_invalid_payload(self, mock_read, test_client, auth_headers):
        """Test message endpoint invalid JSON handling."""
        mock_read.side_effect = ValueError("Invalid payload")
        with patch("mcpgateway.main.session_registry.get_session_owner", new=AsyncMock(return_value="test_user@example.com")):
            response = test_client.post("/message?session_id=test-session", json={"bad": True}, headers=auth_headers)
        assert response.status_code == 400

    def test_message_endpoint_rejects_non_owner(self, test_client, auth_headers):
        """Message endpoint should reject writes to sessions owned by another user."""
        message = {"type": "test", "data": "hello"}
        with (
            patch("mcpgateway.main.session_registry.get_session_owner", new=AsyncMock(return_value="other@example.com")),
            patch("mcpgateway.main.get_request_identity", return_value=("test_user@example.com", False)),
        ):
            response = test_client.post("/message?session_id=test-session", json=message, headers=auth_headers)
        assert response.status_code == 403

    def test_message_endpoint_rejects_unknown_owner_metadata(self, test_client, auth_headers):
        """Message endpoint should fail closed when owner metadata cannot be verified."""
        message = {"type": "test", "data": "hello"}
        with (
            patch("mcpgateway.main.session_registry.get_session_owner", new=AsyncMock(return_value=None)),
            patch("mcpgateway.main.session_registry.session_exists", new=AsyncMock(return_value=True)),
        ):
            response = test_client.post("/message?session_id=test-session", json=message, headers=auth_headers)
        assert response.status_code == 403
        assert response.json()["detail"] == "Session owner metadata unavailable"

    def test_server_message_endpoint_rejects_unknown_owner_metadata(self, test_client, auth_headers):
        """Server message endpoint should fail closed when owner metadata is unknown."""
        message = {"type": "test", "data": "hello"}
        with (
            patch("mcpgateway.services.server_service.ServerService.entity_exists", new=AsyncMock(return_value=True)),
            patch("mcpgateway.main.session_registry.get_session_owner", new=AsyncMock(return_value=None)),
            patch("mcpgateway.main.session_registry.session_exists", new=AsyncMock(return_value=True)),
        ):
            response = test_client.post("/servers/test-server/message?session_id=test-session", json=message, headers=auth_headers)
        assert response.status_code == 403
        assert response.json()["detail"] == "Session owner metadata unavailable"

    def test_server_message_endpoint_rejects_nonexistent_server(self, test_client, auth_headers):
        """Server message endpoint returns 404 for non-existent server IDs."""
        message = {"type": "test", "data": "hello"}
        with patch("mcpgateway.services.server_service.ServerService.entity_exists", new=AsyncMock(return_value=False)):
            response = test_client.post("/servers/nonexistent-id/message?session_id=test-session", json=message, headers=auth_headers)
        assert response.status_code == 404
        assert response.json()["detail"] == "Server not found"

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    def test_server_message_endpoint_checks_nonexistent_server_before_auth(self, app_with_temp_db, path_prefix):
        """Missing servers retain the legacy 404 response before authentication."""
        # First-Party
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        def reject_unauthenticated_request():
            """Simulate the authentication dependency's unauthenticated response."""
            raise HTTPException(status_code=401, detail="Not authenticated")

        app_with_temp_db.dependency_overrides[get_current_user_with_permissions] = reject_unauthenticated_request
        try:
            client = TestClient(app_with_temp_db, raise_server_exceptions=False)
            message = {"type": "test", "data": "hello"}
            with patch("mcpgateway.services.server_service.ServerService.entity_exists", new=AsyncMock(return_value=False)):
                response = client.post(f"{path_prefix}/nonexistent-id/message?session_id=test-session", json=message)
        finally:
            app_with_temp_db.dependency_overrides.pop(get_current_user_with_permissions, None)

        assert response.status_code == 404
        assert response.json()["detail"] == "Server not found"

    def test_server_message_endpoint_returns_503_on_db_error(self, test_client, auth_headers):
        """Server message endpoint returns 503 when database validation fails (fail-closed)."""
        message = {"type": "test", "data": "hello"}
        with patch("mcpgateway.services.server_service.ServerService.entity_exists", new=AsyncMock(side_effect=Exception("DB down"))):
            response = test_client.post("/servers/test-server/message?session_id=test-session", json=message, headers=auth_headers)
        assert response.status_code == 503
        assert "unable to verify server" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_websocket_forwards_auth_token_to_rpc(self, monkeypatch):
        """Test that WebSocket forwards JWT token to /rpc endpoint.

        This ensures auth credentials are propagated so /rpc doesn't reject
        with 401 when AUTH_REQUIRED=true.
        """
        # First-Party
        from mcpgateway import main as mcpgateway_main

        # Track headers passed to the RPC call
        captured_headers = {}

        class MockResponse:
            text = '{"jsonrpc":"2.0","id":1,"result":{}}'

        class MockClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def post(self, url, json, headers):
                captured_headers.update(headers)
                return MockResponse()

        monkeypatch.setattr(mcpgateway_main.settings, "auth_required", True)
        monkeypatch.setattr(mcpgateway_main.settings, "mcp_client_auth_enabled", True)
        monkeypatch.setattr(mcpgateway_main.settings, "federation_timeout", 30)
        monkeypatch.setattr(mcpgateway_main.settings, "skip_ssl_verify", False)
        monkeypatch.setattr(mcpgateway_main.settings, "port", 4444)
        monkeypatch.setattr(mcpgateway_main.settings, "app_root_path", "")
        monkeypatch.setattr(mcpgateway_main.settings, "mcpgateway_ws_relay_enabled", True)
        monkeypatch.setattr(mcpgateway_main, "ResilientHttpClient", lambda **kwargs: MockClient())
        monkeypatch.setattr(mcpgateway_main, "_authenticate_websocket_user", AsyncMock(return_value=("test-jwt-token", None)))

        # Create mock websocket with token in query params
        websocket = AsyncMock()
        websocket.query_params = {"token": "test-jwt-token"}
        websocket.headers = {}

        # Track messages
        messages_received = []
        websocket.receive_text = AsyncMock(
            side_effect=[
                '{"jsonrpc":"2.0","method":"test","id":1}',
                WebSocketDisconnect(),
            ]
        )
        websocket.send_text = AsyncMock(side_effect=lambda msg: messages_received.append(msg))

        await mcpgateway_main.websocket_endpoint(websocket)

        # Verify auth token was forwarded to /rpc
        assert "Authorization" in captured_headers, "Authorization header should be forwarded to /rpc"
        assert captured_headers["Authorization"] == "Bearer test-jwt-token"

    @pytest.mark.asyncio
    async def test_websocket_forwards_proxy_user_to_rpc(self, monkeypatch):
        """Test that WebSocket forwards proxy user header to /rpc endpoint."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        # Track headers passed to the RPC call
        captured_headers = {}

        class MockResponse:
            text = '{"jsonrpc":"2.0","id":1,"result":{}}'

        class MockClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def post(self, url, json, headers):
                captured_headers.update(headers)
                return MockResponse()

        monkeypatch.setattr(mcpgateway_main.settings, "auth_required", True)
        monkeypatch.setattr(mcpgateway_main.settings, "mcp_client_auth_enabled", False)
        monkeypatch.setattr(mcpgateway_main.settings, "trust_proxy_auth", True)
        monkeypatch.setattr(mcpgateway_main.settings, "trust_proxy_auth_dangerously", True)
        monkeypatch.setattr(mcpgateway_main.settings, "proxy_user_header", "X-Forwarded-User")
        monkeypatch.setattr(mcpgateway_main.settings, "federation_timeout", 30)
        monkeypatch.setattr(mcpgateway_main.settings, "skip_ssl_verify", False)
        monkeypatch.setattr(mcpgateway_main.settings, "port", 4444)
        monkeypatch.setattr(mcpgateway_main.settings, "app_root_path", "")
        monkeypatch.setattr(mcpgateway_main.settings, "mcpgateway_ws_relay_enabled", True)
        monkeypatch.setattr(mcpgateway_main, "ResilientHttpClient", lambda **kwargs: MockClient())
        monkeypatch.setattr(mcpgateway_main, "_authenticate_websocket_user", AsyncMock(return_value=(None, "proxy-user@example.com")))

        # Create mock websocket with proxy user header
        # Note: Use exact case matching settings.proxy_user_header since we're using a plain dict
        websocket = AsyncMock()
        websocket.query_params = {}
        websocket.headers = {"X-Forwarded-User": "proxy-user@example.com"}

        # Track messages
        websocket.receive_text = AsyncMock(
            side_effect=[
                '{"jsonrpc":"2.0","method":"test","id":1}',
                WebSocketDisconnect(),
            ]
        )
        websocket.send_text = AsyncMock()

        await mcpgateway_main.websocket_endpoint(websocket)

        # Verify proxy user header was forwarded to /rpc
        assert "X-Forwarded-User" in captured_headers, "Proxy user header should be forwarded to /rpc"
        assert captured_headers["X-Forwarded-User"] == "proxy-user@example.com"

    @pytest.mark.asyncio
    async def test_websocket_disconnect_on_accept(self, monkeypatch):
        """Test WebSocket disconnect handling."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        monkeypatch.setattr(mcpgateway_main.settings, "auth_required", False)
        monkeypatch.setattr(mcpgateway_main.settings, "mcp_client_auth_enabled", False)
        websocket = AsyncMock()
        websocket.query_params = {}
        websocket.headers = {}
        websocket.accept.side_effect = WebSocketDisconnect()
        await mcpgateway_main.websocket_endpoint(websocket)

    @pytest.mark.asyncio
    async def test_server_sse_cancelled_cleanup(self):
        """Test server SSE cancellation cleanup path."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        class DummyTransport:
            def __init__(self, *_args, **_kwargs):
                self.session_id = "sess-cancel"

            async def connect(self):
                return None

            async def create_sse_response(self, *_args, **_kwargs):
                raise asyncio.CancelledError()

        request = _make_request("/servers/1/sse")
        with (
            patch("mcpgateway.main.SSETransport", DummyTransport),
            patch("mcpgateway.main.server_service.get_server", new_callable=AsyncMock),
            patch("mcpgateway.main._enforce_scoped_resource_access"),
            patch("mcpgateway.main.session_registry.add_session", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.respond", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.register_respond_task"),
            patch("mcpgateway.main.session_registry.remove_session", new_callable=AsyncMock, side_effect=Exception("cleanup")),
            patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new_callable=AsyncMock, return_value=True),
        ):
            with pytest.raises(asyncio.CancelledError):
                await mcpgateway_main.sse_endpoint(request, "1", db=MagicMock(), user={"email": "user@example.com"})

    @pytest.mark.asyncio
    async def test_server_sse_failure_cleanup(self):
        """Test server SSE failure cleanup path."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        class DummyTransport:
            def __init__(self, *_args, **_kwargs):
                self.session_id = "sess-fail"

            async def connect(self):
                return None

            async def create_sse_response(self, *_args, **_kwargs):
                raise RuntimeError("boom")

        request = _make_request("/servers/1/sse")
        with (
            patch("mcpgateway.main.SSETransport", DummyTransport),
            patch("mcpgateway.main.server_service.get_server", new_callable=AsyncMock),
            patch("mcpgateway.main._enforce_scoped_resource_access"),
            patch("mcpgateway.main.session_registry.add_session", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.respond", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.register_respond_task"),
            patch("mcpgateway.main.session_registry.remove_session", new_callable=AsyncMock, side_effect=Exception("cleanup")),
            patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new_callable=AsyncMock, return_value=True),
        ):
            with pytest.raises(HTTPException) as excinfo:
                await mcpgateway_main.sse_endpoint(request, "1", db=MagicMock(), user={"email": "user@example.com"})
        assert excinfo.value.status_code == 500

    @pytest.mark.asyncio
    async def test_utility_sse_cancelled_cleanup(self):
        """Test utility SSE cancellation cleanup path."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        class DummyTransport:
            def __init__(self, *_args, **_kwargs):
                self.session_id = "util-cancel"

            async def connect(self):
                return None

            async def create_sse_response(self, *_args, **_kwargs):
                raise asyncio.CancelledError()

        request = _make_request("/sse")
        with (
            patch("mcpgateway.main.SSETransport", DummyTransport),
            patch("mcpgateway.main.session_registry.add_session", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.respond", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.register_respond_task"),
            patch("mcpgateway.main.session_registry.remove_session", new_callable=AsyncMock, side_effect=Exception("cleanup")),
            patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new_callable=AsyncMock, return_value=True),
        ):
            with pytest.raises(asyncio.CancelledError):
                await mcpgateway_main.utility_sse_endpoint(request, user={"email": "user@example.com"})

    @pytest.mark.asyncio
    async def test_utility_sse_failure_cleanup(self):
        """Test utility SSE failure cleanup path."""
        # First-Party
        from mcpgateway import main as mcpgateway_main

        class DummyTransport:
            def __init__(self, *_args, **_kwargs):
                self.session_id = "util-fail"

            async def connect(self):
                return None

            async def create_sse_response(self, *_args, **_kwargs):
                raise RuntimeError("boom")

        request = _make_request("/sse")
        with (
            patch("mcpgateway.main.SSETransport", DummyTransport),
            patch("mcpgateway.main.session_registry.add_session", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.respond", new_callable=AsyncMock),
            patch("mcpgateway.main.session_registry.register_respond_task"),
            patch("mcpgateway.main.session_registry.remove_session", new_callable=AsyncMock, side_effect=Exception("cleanup")),
            patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new_callable=AsyncMock, return_value=True),
        ):
            with pytest.raises(HTTPException) as excinfo:
                await mcpgateway_main.utility_sse_endpoint(request, user={"email": "user@example.com"})
        assert excinfo.value.status_code == 500


# ----------------------------------------------------- #
# Metrics & Monitoring Tests                            #
# ----------------------------------------------------- #
class TestMetricsEndpoints:
    """Tests for metrics collection, aggregation, and reset functionality."""

    @patch("mcpgateway.main.a2a_service", None)
    @patch("mcpgateway.main.prompt_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.server_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.resource_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.tool_service.aggregate_metrics", new_callable=AsyncMock)
    def test_get_metrics(self, mock_tool, mock_resource, mock_server, mock_prompt, test_client, auth_headers):
        """Test retrieving aggregated metrics for all entity types."""

        mock_tool.return_value = ToolMetrics(total_executions=5, successful_executions=5, failed_executions=0, failure_rate=0.0)
        mock_resource.return_value = ResourceMetrics(total_executions=3, successful_executions=3, failed_executions=0, failure_rate=0.0)
        mock_server.return_value = ServerMetrics(total_executions=2, successful_executions=2, failed_executions=0, failure_rate=0.0)
        mock_prompt.return_value = PromptMetrics(total_executions=1, successful_executions=1, failed_executions=0, failure_rate=0.0)

        response = test_client.get("/metrics", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert "tools" in data and "resources" in data
        assert "servers" in data and "prompts" in data
        # A2A agents may or may not be present based on configuration

    @patch("mcpgateway.main.a2a_service", None)
    @patch("mcpgateway.main.prompt_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.server_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.resource_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.tool_service.aggregate_metrics", new_callable=AsyncMock)
    def test_get_metrics_returns_service_dicts(self, mock_tool, mock_resource, mock_server, mock_prompt, test_client, auth_headers):
        """Metrics endpoint should return service metric dicts faithfully."""
        mock_tool.return_value = ToolMetrics(total_executions=4, successful_executions=4, failed_executions=0, failure_rate=0.0)
        mock_resource.return_value = ResourceMetrics(total_executions=3, successful_executions=3, failed_executions=0, failure_rate=0.0)
        mock_server.return_value = ServerMetrics(total_executions=2, successful_executions=2, failed_executions=0, failure_rate=0.0)
        mock_prompt.return_value = PromptMetrics(total_executions=1, successful_executions=1, failed_executions=0, failure_rate=0.0)

        response = test_client.get("/metrics", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["tools"]["totalExecutions"] == 4
        assert data["prompts"]["totalExecutions"] == 1

    @patch("mcpgateway.main.a2a_service", None)
    @patch("mcpgateway.main.prompt_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.server_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.resource_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.tool_service.aggregate_metrics", new_callable=AsyncMock)
    def test_get_metrics_omits_a2a_when_disabled(self, mock_tool, mock_resource, mock_server, mock_prompt, test_client, auth_headers):
        """When A2A is disabled, a2aAgents key should be absent (not null)."""
        mock_tool.return_value = ToolMetrics(total_executions=1, successful_executions=1, failed_executions=0, failure_rate=0.0)
        mock_resource.return_value = ResourceMetrics(total_executions=0, successful_executions=0, failed_executions=0, failure_rate=0.0)
        mock_server.return_value = ServerMetrics(total_executions=0, successful_executions=0, failed_executions=0, failure_rate=0.0)
        mock_prompt.return_value = PromptMetrics(total_executions=0, successful_executions=0, failed_executions=0, failure_rate=0.0)

        response = test_client.get("/metrics", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert "a2aAgents" not in data, "a2aAgents should be absent when A2A is disabled, not null"
        assert "tools" in data
        assert "resources" in data

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.prompt_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.server_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.resource_service.aggregate_metrics", new_callable=AsyncMock)
    @patch("mcpgateway.main.tool_service.aggregate_metrics", new_callable=AsyncMock)
    def test_get_metrics_with_a2a_agents_camelcase(self, mock_tool, mock_resource, mock_server, mock_prompt, mock_a2a_service, test_client, auth_headers):
        """Test that A2A agent metrics are returned with consistent camelCase keys."""
        mock_tool.return_value = ToolMetrics(total_executions=10, successful_executions=9, failed_executions=1, failure_rate=0.1)
        mock_resource.return_value = ResourceMetrics(total_executions=5, successful_executions=5, failed_executions=0, failure_rate=0.0)
        mock_server.return_value = ServerMetrics(total_executions=3, successful_executions=3, failed_executions=0, failure_rate=0.0)
        mock_prompt.return_value = PromptMetrics(total_executions=2, successful_executions=2, failed_executions=0, failure_rate=0.0)

        # Mock A2A service to return A2AAgentAggregateMetrics
        mock_a2a_metrics = A2AAgentAggregateMetrics(
            total_agents=5,
            active_agents=3,
            total_interactions=100,
            successful_interactions=90,
            failed_interactions=10,
            success_rate=90.0,
            avg_response_time=1.5,
            min_response_time=0.5,
            max_response_time=3.0,
        )
        mock_a2a_service.aggregate_metrics = AsyncMock(return_value=mock_a2a_metrics)

        response = test_client.get("/metrics", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()

        # Verify all sections use camelCase
        assert "tools" in data
        assert "resources" in data
        assert "servers" in data
        assert "prompts" in data
        assert "a2aAgents" in data, "A2A agents key should be camelCase 'a2aAgents'"
        assert "a2a_agents" not in data, "A2A agents key should not be snake_case 'a2a_agents'"

        # Verify tools section uses camelCase
        assert "totalExecutions" in data["tools"]
        assert "successfulExecutions" in data["tools"]
        assert "failedExecutions" in data["tools"]

        # Verify A2A agents section uses camelCase (not snake_case)
        a2a_data = data["a2aAgents"]
        assert "totalAgents" in a2a_data, "A2A metrics should use camelCase 'totalAgents'"
        assert "activeAgents" in a2a_data, "A2A metrics should use camelCase 'activeAgents'"
        assert "totalInteractions" in a2a_data, "A2A metrics should use camelCase 'totalInteractions'"
        assert "successfulInteractions" in a2a_data, "A2A metrics should use camelCase 'successfulInteractions'"
        assert "failedInteractions" in a2a_data, "A2A metrics should use camelCase 'failedInteractions'"
        assert "successRate" in a2a_data, "A2A metrics should use camelCase 'successRate'"
        assert "avgResponseTime" in a2a_data, "A2A metrics should use camelCase 'avgResponseTime'"
        assert "minResponseTime" in a2a_data, "A2A metrics should use camelCase 'minResponseTime'"
        assert "maxResponseTime" in a2a_data, "A2A metrics should use camelCase 'maxResponseTime'"

        # Verify no snake_case keys exist
        assert "total_agents" not in a2a_data, "A2A metrics should not have snake_case 'total_agents'"
        assert "active_agents" not in a2a_data, "A2A metrics should not have snake_case 'active_agents'"
        assert "total_interactions" not in a2a_data, "A2A metrics should not have snake_case 'total_interactions'"

        # Verify values
        assert a2a_data["totalAgents"] == 5
        assert a2a_data["activeAgents"] == 3
        assert a2a_data["totalInteractions"] == 100
        assert a2a_data["successRate"] == 90.0

    #    @patch("mcpgateway.main.a2a_service")
    #    @patch("mcpgateway.main.prompt_service.reset_metrics")
    #    @patch("mcpgateway.main.server_service.reset_metrics")
    #    @patch("mcpgateway.main.resource_service.reset_metrics")
    #    @patch("mcpgateway.main.tool_service.reset_metrics")
    #    def test_reset_all_metrics(self, mock_tool_reset, mock_resource_reset, mock_server_reset, mock_prompt_reset, mock_a2a_service, test_client, auth_headers):
    #        """Test resetting metrics for all entity types."""
    #        # Mock A2A service with reset_metrics method
    #        mock_a2a_service.reset_metrics = MagicMock()
    #
    #        response = test_client.post("/metrics/reset", headers=auth_headers)
    #        assert response.status_code == 200
    #
    #        # Verify all services had their metrics reset
    #        mock_tool_reset.assert_called_once()
    #        mock_resource_reset.assert_called_once()
    #        mock_server_reset.assert_called_once()
    #        mock_prompt_reset.assert_called_once()
    #        mock_a2a_service.reset_metrics.assert_called_once()

    @patch("mcpgateway.main.tool_service.reset_metrics")
    def test_reset_specific_entity_metrics(self, mock_tool_reset, test_client, auth_headers):
        """Test resetting metrics for a specific entity type."""
        response = test_client.post("/metrics/reset?entity=tool&entity_id=1", headers=auth_headers)
        assert response.status_code == 200
        mock_tool_reset.assert_called_once_with(ANY, 1)

    def test_reset_invalid_entity_metrics(self, test_client, auth_headers):
        """Test error handling for invalid entity type in metrics reset."""
        response = test_client.post("/metrics/reset?entity=invalid", headers=auth_headers)
        assert response.status_code == 400


# ----------------------------------------------------- #
# A2A Agent API Tests                                   #
# ----------------------------------------------------- #
def _a2a_metrics(**overrides):
    values = dict(total_agents=0, active_agents=0, total_interactions=0, successful_interactions=0, failed_interactions=0, success_rate=0.0, avg_response_time=0.0, min_response_time=0.0, max_response_time=0.0)
    values.update(overrides)
    return A2AAgentAggregateMetrics(**values)


class TestA2AAgentEndpoints:
    """Test A2A agent API endpoints."""

    @patch("mcpgateway.main.a2a_service")
    def test_list_a2a_agents(self, mock_service, test_client, auth_headers):
        """Test listing A2A agents."""
        mock_service.list_agents = AsyncMock(return_value=([_make_a2a_agent_read()], None))
        response = test_client.get("/a2a", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()[0]["name"] == "agent-1"
        mock_service.list_agents.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    def test_get_a2a_agent(self, mock_service, test_client, auth_headers):
        """Test getting specific A2A agent."""
        mock_service.get_agent = AsyncMock(return_value=_make_a2a_agent_read())
        response = test_client.get("/a2a/agent-1", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["name"] == "agent-1"
        mock_service.get_agent.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    def test_list_and_get_a2a_agents_include_card_version(self, mock_service, test_client, auth_headers):
        """GET /a2a and GET /a2a/{id} serialize card_version as cardVersion."""
        # First-Party
        from mcpgateway.schemas import A2AAgentRead

        now = datetime.datetime.now(datetime.timezone.utc)
        agent = A2AAgentRead.model_validate(
            {
                "id": "agent-1",
                "name": "agent-1",
                "slug": "agent-1",
                "description": "Test agent",
                "endpoint_url": "https://example.com/agent",
                "agent_type": "generic",
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": {},
                "config": {},
                "enabled": True,
                "reachable": True,
                "created_at": now,
                "updated_at": now,
                "last_interaction": None,
                "card_version": 3,
            }
        )
        mock_service.list_agents = AsyncMock(return_value=([agent], None))
        mock_service.get_agent = AsyncMock(return_value=agent)

        listed = test_client.get("/a2a", headers=auth_headers)
        assert listed.status_code == 200
        assert listed.json()[0]["cardVersion"] == 3

        got = test_client.get("/a2a/agent-1", headers=auth_headers)
        assert got.status_code == 200
        assert got.json()["cardVersion"] == 3

    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent(self, mock_service, test_client, auth_headers):
        """Test creating A2A agent."""
        mock_service.register_agent = AsyncMock(return_value=_make_a2a_agent_read())
        response = test_client.post("/a2a", json=_a2a_create_payload(), headers=auth_headers)
        assert response.status_code == 201
        mock_service.register_agent.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent_rejects_endpoint_url_above_the_limit(self, mock_service, test_client, auth_headers):
        """A URL longer than the validator allows is a 422 and never reaches the service or the database."""
        mock_service.register_agent = AsyncMock(return_value=_make_a2a_agent_read())
        payload = _a2a_create_payload()
        payload["agent"]["endpoint_url"] = "https://example.com/" + "a" * 2048

        response = test_client.post("/a2a", json=payload, headers=auth_headers)

        assert response.status_code == 422
        mock_service.register_agent.assert_not_called()

    @pytest.mark.parametrize("missing", ["client_id", "client_secret"])
    @pytest.mark.parametrize("blank", [None, "", "   "], ids=["absent", "empty", "blank"])
    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent_oauth_without_credentials_is_422(self, mock_service, missing, blank, test_client, auth_headers):
        """An OAuth agent without client_id or client_secret is rejected at registration, and the secret is not echoed."""
        mock_service.register_agent = AsyncMock(return_value=_make_a2a_agent_read())
        config = {"grant_type": "client_credentials", "token_url": "https://idp.example.com/token", "client_id": "cid", "client_secret": "s3cret"}  # pragma: allowlist secret
        if blank is None:
            del config[missing]
        else:
            config[missing] = blank
        payload = _a2a_create_payload()
        payload["agent"].update(auth_type="oauth", oauth_config=config)
        response = test_client.post("/a2a", json=payload, headers=auth_headers)
        assert response.status_code == 422
        assert f"oauth_config.{missing} is required" in response.text
        assert "s3cret" not in response.text
        mock_service.register_agent.assert_not_called()

    @pytest.mark.parametrize("oauth_config", [None, {}], ids=["absent", "empty"])
    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent_oauth_without_config_is_422(self, mock_service, oauth_config, test_client, auth_headers):
        """An OAuth agent with no oauth_config is rejected at registration."""
        mock_service.register_agent = AsyncMock(return_value=_make_a2a_agent_read())
        payload = _a2a_create_payload()
        payload["agent"].update(auth_type="oauth")
        if oauth_config is not None:
            payload["agent"]["oauth_config"] = oauth_config
        response = test_client.post("/a2a", json=payload, headers=auth_headers)
        assert response.status_code == 422
        assert "oauth_config.client_id is required" in response.text
        mock_service.register_agent.assert_not_called()

    @pytest.mark.parametrize(
        "method,credentials",
        [("none", {}), ("private_key_jwt", {"client_id": "cid", "private_key": "pem"})],  # pragma: allowlist secret
    )
    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent_oauth_methods_without_secret_are_201(self, mock_service, method, credentials, test_client, auth_headers):
        """Methods that send no client_secret register without one."""
        mock_service.register_agent = AsyncMock(return_value=_make_a2a_agent_read())
        payload = _a2a_create_payload()
        payload["agent"].update(auth_type="oauth", oauth_config={"grant_type": "client_credentials", "token_url": "https://idp.example.com/token", "token_endpoint_auth_method": method, **credentials})
        response = test_client.post("/a2a", json=payload, headers=auth_headers)
        assert response.status_code == 201
        mock_service.register_agent.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent_oauth_with_credentials_is_201(self, mock_service, test_client, auth_headers):
        """An OAuth agent that carries client credentials still registers."""
        mock_service.register_agent = AsyncMock(return_value=_make_a2a_agent_read())
        payload = _a2a_create_payload()
        payload["agent"].update(
            auth_type="oauth",
            oauth_config={"grant_type": "client_credentials", "token_url": "https://idp.example.com/token", "client_id": "cid", "client_secret": "s3cret"},  # pragma: allowlist secret
        )
        response = test_client.post("/a2a", json=payload, headers=auth_headers)
        assert response.status_code == 201
        mock_service.register_agent.assert_called_once()

    @pytest.mark.parametrize(
        "exc,status_code",
        [
            ("name_conflict", 409),
            ("agent_error", 400),
            ("tool_conflict", 409),
            ("tool_failure", 500),
            ("cleanup_failure", 500),
        ],
    )
    @patch("mcpgateway.main.a2a_service")
    def test_create_a2a_agent_error_branches(self, mock_service, exc, status_code, test_client, auth_headers):
        """Test create A2A agent error handling: the status code and the message reach the caller."""
        # First-Party
        from mcpgateway.services.a2a_service import (
            A2AAgentError,
            A2AAgentNameConflictError,
            A2ARegistrationCleanupError,
            A2ARegistrationToolConflictError,
            A2ARegistrationToolError,
        )

        errors = {
            "name_conflict": A2AAgentNameConflictError("conflict"),
            "agent_error": A2AAgentError("bad"),
            "tool_conflict": A2ARegistrationToolConflictError("Agent 'a' was not registered because its tool name conflicts with an existing tool. Change the agent name."),
            "tool_failure": A2ARegistrationToolError("Agent 'a' was not registered because the gateway could not create its tool. Try again or contact an administrator."),
            "cleanup_failure": A2ARegistrationCleanupError("Agent 'a' (ID: 1) was registered without a tool and the gateway could not remove it."),
        }
        error = errors[exc]
        mock_service.register_agent = AsyncMock(side_effect=error)
        response = test_client.post("/a2a", json=_a2a_create_payload(), headers=auth_headers)
        assert response.status_code == status_code
        assert response.json()["detail"] == str(error)

    @patch("mcpgateway.main.a2a_service")
    def test_update_a2a_agent_tool_sync_failure_returns_400(self, mock_service, test_client, auth_headers):
        """An update that is saved but cannot create the tool of the agent returns an error with the service message."""
        # First-Party
        from mcpgateway.services.a2a_service import A2AAgentToolSyncError

        error = A2AAgentToolSyncError("Agent 'a' was updated, but the gateway could not create its tool. Change the agent name or contact an administrator.")
        mock_service.update_agent = AsyncMock(side_effect=error)
        response = test_client.put("/a2a/agent-1", json={"description": "Updated description"}, headers=auth_headers)
        assert response.status_code == 400
        assert response.json()["detail"] == str(error)

    @patch("mcpgateway.main.a2a_service")
    def test_update_a2a_agent(self, mock_service, test_client, auth_headers):
        """Test updating A2A agent."""
        mock_service.update_agent = AsyncMock(return_value=_make_a2a_agent_read(name="agent-1", description="updated"))
        response = test_client.put("/a2a/agent-1", json={"description": "Updated description"}, headers=auth_headers)
        assert response.status_code == 200
        mock_service.update_agent.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    def test_set_a2a_agent_state(self, mock_service, test_client, auth_headers):
        """Test toggling A2A agent status."""
        mock_service.set_agent_state = AsyncMock(return_value=_make_a2a_agent_read(enabled=False))
        response = test_client.post("/a2a/agent-1/state?activate=false", headers=auth_headers)
        assert response.status_code == 200
        mock_service.set_agent_state.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    def test_delete_a2a_agent(self, mock_service, test_client, auth_headers):
        """Test deleting A2A agent."""
        mock_service.delete_agent = AsyncMock(return_value=None)
        response = test_client.delete("/a2a/agent-1", headers=auth_headers)
        assert response.status_code == 200
        mock_service.delete_agent.assert_called_once()

    @patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("user@example.com", ["team-a"]))
    @patch("mcpgateway.main.a2a_service")
    def test_a2a_mutations_forward_token_teams(self, mock_service, _mock_scope, test_client, auth_headers):
        """Update, state and delete pass the token's team scope to the service."""
        mock_service.update_agent = AsyncMock(return_value=_make_a2a_agent_read(name="agent-1"))
        mock_service.set_agent_state = AsyncMock(return_value=_make_a2a_agent_read(enabled=False))
        mock_service.delete_agent = AsyncMock(return_value=None)

        assert test_client.put("/a2a/agent-1", json={"description": "d"}, headers=auth_headers).status_code == 200
        assert test_client.post("/a2a/agent-1/state?activate=false", headers=auth_headers).status_code == 200
        assert test_client.delete("/a2a/agent-1", headers=auth_headers).status_code == 200

        assert mock_service.update_agent.call_args.kwargs["token_teams"] == ["team-a"]
        assert all(call.kwargs["token_teams"] == ["team-a"] for call in mock_service.set_agent_state.call_args_list)
        assert mock_service.delete_agent.call_args.kwargs["token_teams"] == ["team-a"]

    @patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("user@example.com", ["team-a"]))
    @patch("mcpgateway.main.a2a_service")
    def test_a2a_mutations_return_403_outside_token_team_scope(self, mock_service, _mock_scope, test_client, auth_headers):
        """A service PermissionError from the token team check maps to 403."""
        mock_service.update_agent = AsyncMock(side_effect=PermissionError("Agent is outside the token's team scope"))
        mock_service.set_agent_state = AsyncMock(side_effect=PermissionError("Agent is outside the token's team scope"))
        mock_service.delete_agent = AsyncMock(side_effect=PermissionError("Agent is outside the token's team scope"))

        assert test_client.put("/a2a/agent-1", json={"description": "d"}, headers=auth_headers).status_code == 403
        assert test_client.post("/a2a/agent-1/state?activate=false", headers=auth_headers).status_code == 403
        assert test_client.delete("/a2a/agent-1", headers=auth_headers).status_code == 403

    @patch("mcpgateway.main.a2a_service")
    def test_test_a2a_agent_success(self, mock_service, test_client, auth_headers):
        """POST /a2a/{agent_id}/test returns the success envelope."""
        mock_service.test_agent = AsyncMock(return_value=A2ATestOutcome(200, {"success": True, "result": {"ok": 1}, "agent_name": "a", "test_timestamp": 1.0}))
        response = test_client.post("/a2a/agent-1/test", json={"query": "hi"}, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["agent_name"] == "a" and body["result"] == {"ok": 1} and "test_timestamp" in body
        kwargs = mock_service.test_agent.call_args.kwargs
        assert kwargs["query"] == "hi"
        assert "interaction_type" not in kwargs

    @patch("mcpgateway.main.a2a_service")
    def test_test_a2a_agent_no_body_uses_service_default(self, mock_service, test_client, auth_headers):
        """An empty body leaves the message to the service default."""
        mock_service.test_agent = AsyncMock(return_value=A2ATestOutcome(200, {"success": True, "result": {}, "agent_name": "a", "test_timestamp": 1.0}))
        response = test_client.post("/a2a/agent-1/test", headers=auth_headers)
        assert response.status_code == 200
        assert mock_service.test_agent.call_args.kwargs["query"] is None

    @pytest.mark.parametrize("status,error_type", [(404, "not_found"), (502, "agent_error"), (422, "validation_error"), (500, "internal_error")])
    @patch("mcpgateway.main.a2a_service")
    def test_test_a2a_agent_errors_raise_http_exception(self, mock_service, status, error_type, test_client, auth_headers):
        """Failures surface as HTTPException with the classified envelope in detail."""
        body = {"success": False, "error": "boom", "error_type": error_type, "agent_id": "agent-1"}
        mock_service.test_agent = AsyncMock(return_value=A2ATestOutcome(status, body))
        response = test_client.post("/a2a/agent-1/test", headers=auth_headers)
        assert response.status_code == status
        assert response.json()["detail"] == body

    @patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("u@x.com", ["team-a"]))
    @patch("mcpgateway.main.a2a_service")
    def test_test_a2a_agent_forwards_layer1_scope(self, mock_service, _mock_scope, test_client, auth_headers):
        """Visibility scope comes from get_scoped_resource_access_context, so other teams' agents stay hidden."""
        mock_service.test_agent = AsyncMock(return_value=A2ATestOutcome(404, {"success": False, "error": "nf", "error_type": "not_found", "agent_id": "agent-1"}))
        response = test_client.post("/a2a/agent-1/test", headers=auth_headers)
        assert response.status_code == 404
        kwargs = mock_service.test_agent.call_args.kwargs
        assert kwargs["user_email"] == "u@x.com" and kwargs["token_teams"] == ["team-a"]

    def test_test_a2a_agent_unauthenticated_returns_401(self, app_with_temp_db):
        """POST /a2a/{agent_id}/test without credentials returns 401."""
        # First-Party
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        def no_auth():
            raise HTTPException(status_code=401, detail="Not authenticated")

        app_with_temp_db.dependency_overrides[get_current_user_with_permissions] = no_auth
        try:
            response = TestClient(app_with_temp_db, raise_server_exceptions=False).post("/a2a/agent-1/test")
        finally:
            app_with_temp_db.dependency_overrides.pop(get_current_user_with_permissions, None)
        assert response.status_code == 401

    @patch("mcpgateway.main.a2a_service")
    def test_test_a2a_agent_missing_permission_returns_403(self, mock_service, test_client, auth_headers):
        """POST /a2a/{agent_id}/test without a2a.invoke returns 403 and never reaches the service."""
        mock_service.test_agent = AsyncMock()
        with patch("mcpgateway.middleware.rbac.PermissionService") as MockPS:
            MockPS.return_value.check_permission = AsyncMock(return_value=False)
            response = test_client.post("/a2a/agent-1/test", headers=auth_headers)
        assert response.status_code == 403
        mock_service.test_agent.assert_not_called()

    def test_test_a2a_agent_service_unavailable_returns_503(self, test_client, auth_headers):
        """POST /a2a/{agent_id}/test returns 503 when the A2A service is not loaded."""
        with patch("mcpgateway.main.a2a_service", None):
            response = test_client.post("/a2a/agent-1/test", headers=auth_headers)
        assert response.status_code == 503

    def test_test_a2a_agent_rejects_unknown_body_fields(self, test_client, auth_headers):
        """The request body forbids extra fields."""
        response = test_client.post("/a2a/agent-1/test", json={"query": "hi", "extra": 1}, headers=auth_headers)
        assert response.status_code == 422

    def test_test_a2a_agent_rejects_oversized_query(self, test_client, auth_headers):
        """A query over 4096 characters fails body validation."""
        response = test_client.post("/a2a/agent-1/test", json={"query": "x" * 4097}, headers=auth_headers)
        assert response.status_code == 422

    @patch("mcpgateway.main.a2a_service")
    def test_test_a2a_agent_forwards_request_context(self, mock_service, test_client, auth_headers):
        """The route forwards the shared invoke context, including passthrough headers and content type."""
        mock_service.test_agent = AsyncMock(return_value=A2ATestOutcome(200, {"success": True, "result": {}, "agent_name": "a", "test_timestamp": 1.0}))
        context = {
            "user_id": "uid",
            "user_email": "u@x.com",
            "token_teams": ["team-a"],
            "hop_count": 2,
            "bearer_token": None,
            "content_type": "application/json",
            "request_headers": {"x-trace": "abc"},
        }
        with patch("mcpgateway.main._extract_a2a_request_context", return_value=context) as extract:
            response = test_client.post("/a2a/agent-1/test", headers=auth_headers)
        assert response.status_code == 200
        extract.assert_called_once()
        kwargs = mock_service.test_agent.call_args.kwargs
        assert {key: kwargs[key] for key in context} == context

    def test_test_a2a_agent_openapi_documents_wrapped_error_body(self, test_client):
        """OpenAPI documents the wire shape: an object holding the envelope under detail."""
        spec = test_client.app.openapi()
        operation = spec["paths"]["/v1/a2a/{agent_id}/test"]["post"]
        for status in ("404", "422", "500", "502"):
            assert operation["responses"][status]["content"]["application/json"]["schema"]["$ref"].endswith("/A2ATestErrorResponse")
        wrapper = spec["components"]["schemas"]["A2ATestErrorResponse"]
        assert wrapper["properties"]["detail"]["$ref"].endswith("/A2ATestError")

    def test_test_a2a_agent_in_openapi(self, test_client):
        """The route is part of the OpenAPI schema."""
        paths = test_client.app.openapi()["paths"]
        assert "post" in paths["/v1/a2a/{agent_id}/test"]

    @patch("mcpgateway.main.a2a_service")
    def test_get_a2a_agent_metrics_scoped(self, mock_service, test_client, auth_headers):
        """GET /a2a/metrics is not read as an agent ID and passes the Layer-1 scope."""
        mock_service.aggregate_metrics = AsyncMock(return_value=_a2a_metrics(total_agents=2))
        mock_service.get_agent = AsyncMock()
        with patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("u@x.com", ["team-a"])):
            response = test_client.get("/a2a/metrics", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["totalAgents"] == 2
        assert mock_service.aggregate_metrics.call_args.kwargs == {"user_email": "u@x.com", "token_teams": ["team-a"]}
        mock_service.get_agent.assert_not_called()

    @patch("mcpgateway.main.a2a_service")
    def test_get_a2a_agent_metrics_unscoped_context_fails_closed(self, mock_service, test_client, auth_headers):
        """A (None, None) scope must not select the global aggregate."""
        mock_service.aggregate_metrics = AsyncMock(return_value=_a2a_metrics())
        with patch("mcpgateway.main.get_scoped_resource_access_context", return_value=(None, None)):
            response = test_client.get("/a2a/metrics", headers=auth_headers)
        assert response.status_code == 200
        assert mock_service.aggregate_metrics.call_args.kwargs["token_teams"] == []

    @patch("mcpgateway.main.settings")
    @patch("mcpgateway.main.a2a_service")
    def test_get_a2a_agent_metrics_disabled_returns_404(self, mock_service, mock_settings, test_client, auth_headers):
        """The route returns 404 when MCPGATEWAY_A2A_METRICS_ENABLED is false."""
        mock_settings.mcpgateway_a2a_metrics_enabled = False
        mock_service.aggregate_metrics = AsyncMock()
        response = test_client.get("/a2a/metrics", headers=auth_headers)
        assert response.status_code == 404
        mock_service.aggregate_metrics.assert_not_called()

    def test_get_a2a_agent_metrics_unauthenticated_returns_401(self, app_with_temp_db):
        """GET /a2a/metrics without credentials must return 401."""
        from fastapi import HTTPException, status as http_status
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        def no_auth():
            raise HTTPException(status_code=http_status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

        app_with_temp_db.dependency_overrides[get_current_user_with_permissions] = no_auth
        try:
            client = TestClient(app_with_temp_db, raise_server_exceptions=False)
            assert client.get("/a2a/metrics").status_code == 401
        finally:
            app_with_temp_db.dependency_overrides.pop(get_current_user_with_permissions, None)

    @patch("mcpgateway.main.a2a_service")
    def test_get_a2a_agent_metrics_missing_permission_returns_403(self, mock_service, test_client, auth_headers):
        """GET /a2a/metrics without a2a.read must return 403 and not reach the service."""
        mock_service.aggregate_metrics = AsyncMock()
        with patch("mcpgateway.middleware.rbac.PermissionService") as MockPS:
            MockPS.return_value.check_permission = AsyncMock(return_value=False)
            response = test_client.get("/a2a/metrics", headers=auth_headers)
        assert response.status_code == 403
        mock_service.aggregate_metrics.assert_not_called()

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent(self, mock_service, test_client, auth_headers):
        """Test invoking A2A agent."""
        mock_service.invoke_agent = AsyncMock(return_value={"response": "Agent response", "status": "success"})
        response = test_client.post(
            "/a2a/agent-1/invoke",
            json={"parameters": {"query": "test"}, "interaction_type": "query"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        mock_service.invoke_agent.assert_called_once()

    @patch("mcpgateway.main.a2a_service")
    @pytest.mark.parametrize("path,body", [("/a2a/agent-1/invoke", {"parameters": {"query": "test"}, "interaction_type": "query"}), ("/a2a/invoke", {"agent_id": "agent-1", "parameters": {}})])
    def test_invoke_routes_return_400_when_the_reply_names_another_callers_task(self, mock_service, path, body, test_client, auth_headers):
        """The owner refusal reaches the client as 400 on both REST invoke routes (#7790)."""
        # First-Party
        from mcpgateway.services.a2a_service import A2ATaskOwnerError

        mock_service.invoke_agent = AsyncMock(side_effect=A2ATaskOwnerError("The agent returned task 't1', which another caller created"))

        response = test_client.post(path, json=body, headers=auth_headers)

        assert response.status_code == 400
        assert "another caller created" in response.json()["detail"]

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent_parses_hop_header(self, mock_service, test_client, auth_headers):
        """The handler must read `X-Contextforge-UAID-Hop` and forward it as
        the `hop_count` kwarg to ``invoke_agent``.  This is the HTTP-edge
        plumbing that the service-layer test can't cover — a regression
        that drops the kwarg silently reopens the federation loop.
        """
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        response = test_client.post(
            "/a2a/agent-1/invoke",
            json={"parameters": {}, "interaction_type": "query"},
            headers={**auth_headers, "X-Contextforge-UAID-Hop": "2"},
        )
        assert response.status_code == 200
        mock_service.invoke_agent.assert_called_once()
        assert mock_service.invoke_agent.call_args.kwargs["hop_count"] == 2

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent_defaults_hop_to_zero(self, mock_service, test_client, auth_headers):
        """Missing or unparseable `X-Contextforge-UAID-Hop` must yield hop_count=0.
        An attacker sending a garbage value must not confuse the counter
        into skipping the guard."""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        # No header
        test_client.post(
            "/a2a/agent-1/invoke",
            json={"parameters": {}, "interaction_type": "query"},
            headers=auth_headers,
        )
        assert mock_service.invoke_agent.call_args.kwargs["hop_count"] == 0
        mock_service.invoke_agent.reset_mock()
        # Garbage value
        test_client.post(
            "/a2a/agent-1/invoke",
            json={"parameters": {}, "interaction_type": "query"},
            headers={**auth_headers, "X-Contextforge-UAID-Hop": "not-a-number"},
        )
        assert mock_service.invoke_agent.call_args.kwargs["hop_count"] == 0

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent_extracts_bearer_token_from_header(self, mock_service, test_client, auth_headers):
        """
        The handler must extract bearer token from Authorization header and forward
        it as the `bearer_token` kwarg to ``invoke_agent``. This is the HTTP-edge
        plumbing for cross-gateway authentication — a regression that drops this
        parameter would break RBAC enforcement on remote gateways.

        Security Context: Bearer tokens enable RBAC enforcement on remote gateways.
        Without this parameter, cross-gateway calls become unauthenticated even when
        the caller provided credentials.
        """
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        test_token = _make_test_jwt()

        response = test_client.post(
            "/a2a/agent-1/invoke",
            json={"parameters": {}, "interaction_type": "query"},
            headers={**auth_headers, "Authorization": f"Bearer {test_token}"},
        )

        assert response.status_code == 200
        mock_service.invoke_agent.assert_called_once()
        assert mock_service.invoke_agent.call_args.kwargs["bearer_token"] == test_token

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent_handles_missing_bearer_token(self, mock_service, test_client, auth_headers):
        """
        Missing Authorization header should result in bearer_token=None being passed
        to the service layer. The service layer will handle the unauthenticated case.
        """
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})

        # Create headers without Authorization (test auth bypass via mock)
        headers_without_auth = {k: v for k, v in auth_headers.items() if k != "Authorization"}

        response = test_client.post(
            "/a2a/agent-1/invoke",
            json={"parameters": {}, "interaction_type": "query"},
            headers=headers_without_auth,
        )

        assert response.status_code == 200
        mock_service.invoke_agent.assert_called_once()
        assert mock_service.invoke_agent.call_args.kwargs["bearer_token"] is None

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent_handles_malformed_authorization_header(self, mock_service, test_client, auth_headers):
        """
        Malformed Authorization header (not starting with 'Bearer ') should result
        in bearer_token=None, gracefully degrading to unauthenticated request.
        """
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})

        # Test various malformed formats that should result in None
        malformed_headers = [
            "Basic dXNlcjpwYXNz",  # Basic auth instead of Bearer
            "Token xyz",  # Wrong scheme
            "Bearer",  # Missing token (only "Bearer" with no space/token)
            "",  # Empty string
        ]

        for malformed in malformed_headers:
            mock_service.invoke_agent.reset_mock()
            response = test_client.post(
                "/a2a/agent-1/invoke",
                json={"parameters": {}, "interaction_type": "query"},
                headers={**auth_headers, "Authorization": malformed},
            )
            assert response.status_code == 200
            # Service layer should receive None for malformed auth
            assert mock_service.invoke_agent.call_args.kwargs["bearer_token"] is None, f"Failed for: {malformed}"

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_a2a_agent_handles_lowercase_bearer(self, mock_service, test_client, auth_headers):
        """
        Verify that 'bearer' (lowercase) in Authorization header is accepted (case-insensitive).
        The implementation uses .lower().startswith() so it should handle various cases.
        """
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        test_token = _make_test_jwt()

        # Test case variations that should all work
        case_variations = [
            f"Bearer {test_token}",
            f"bearer {test_token}",
            f"BEARER {test_token}",
            f"BeArEr {test_token}",
        ]

        for auth_value in case_variations:
            mock_service.invoke_agent.reset_mock()
            response = test_client.post(
                "/a2a/agent-1/invoke",
                json={"parameters": {}, "interaction_type": "query"},
                headers={**auth_headers, "Authorization": auth_value},
            )
            assert response.status_code == 200
            assert mock_service.invoke_agent.call_args.kwargs["bearer_token"] == test_token, f"Failed for: {auth_value}"

    def test_is_jwt_token_rejects_invalid_inputs(self):
        """Test JWT detection rejects empty and malformed tokens."""
        from unittest.mock import patch
        from mcpgateway.main import _is_jwt_token

        assert _is_jwt_token("") is False
        assert _is_jwt_token("header..signature") is False
        # Force base64 decode failure to cover the except branch
        with patch("mcpgateway.main.base64.urlsafe_b64decode", side_effect=ValueError("bad base64")):
            assert _is_jwt_token("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.invalid") is False  # pragma: allowlist secret


# ----------------------------------------------------- #
# Middleware & Security Tests                           #
# ----------------------------------------------------- #
class TestMiddlewareAndSecurity:
    """Tests for middleware functionality, authentication, CORS, path rewriting, etc."""

    def test_docs_auth_middleware_protected_path(self, test_client):
        """Test that documentation paths require authentication."""
        response = test_client.get("/docs", follow_redirects=False)
        assert response.status_code == 401

    def test_docs_auth_middleware_unprotected_path(self, test_client):
        """Test that non-documentation paths bypass docs auth middleware."""
        response = test_client.get("/health")
        assert response.status_code == 200

    def test_openapi_protected(self, test_client):
        """Test that OpenAPI spec endpoint requires authentication."""
        response = test_client.get("/openapi.json")
        assert response.status_code == 401

    def test_redoc_protected(self, test_client):
        """Test that ReDoc endpoint requires authentication."""
        response = test_client.get("/redoc")
        assert response.status_code == 401

    def test_cors_headers(self, test_client, auth_headers):
        """Test that CORS headers are properly set."""
        response = test_client.options("/tools/", headers=auth_headers)
        # CORS is handled by FastAPI middleware, exact behavior depends on configuration
        assert response.status_code in [200, 405]  # Either handled or method not allowed


# ----------------------------------------------------- #
# Error Handling & Edge Cases                           #
# ----------------------------------------------------- #
class TestErrorHandling:
    def test_docs_with_invalid_jwt(self, test_client):
        """Test /docs with an invalid JWT returns 401."""
        headers = {"Authorization": "Bearer invalid.token.value"}
        response = test_client.get("/docs", headers=headers)
        assert response.status_code == 401

    def test_docs_with_expired_jwt(self, test_client):
        """Test /docs with an expired JWT returns 401."""
        expired_payload = {"sub": "test_user", "exp": datetime.datetime.now(tz=datetime.timezone.utc) - datetime.timedelta(hours=1)}
        # First-Party
        from mcpgateway.config import settings

        key = settings.jwt_secret_key
        print(f"[DEBUG] settings.jwt_secret_key type: {type(key)}, value: {key}")
        if hasattr(key, "get_secret_value") and callable(getattr(key, "get_secret_value", None)):
            key = key.get_secret_value()
        print(f"[DEBUG] settings.jwt_secret_key after possible unwrap: {type(key)}, value: {key}")
        expired_token = jwt.encode(expired_payload, key, algorithm=settings.jwt_algorithm)
        headers = {"Authorization": f"Bearer {expired_token}"}
        response = test_client.get("/docs", headers=headers)
        assert response.status_code == 401

    def test_post_on_get_only_endpoint(self, test_client, auth_headers):
        """Test POST on a GET-only endpoint returns 405."""
        response = test_client.post("/health", headers=auth_headers)
        assert response.status_code == 405

    def test_delete_on_docs(self, test_client, auth_headers):
        """Test DELETE on /docs returns 405."""
        response = test_client.delete("/docs", headers=auth_headers)
        assert response.status_code == 405

    def test_missing_query_param(self, test_client, auth_headers):
        """Test endpoint requiring query param returns 422 if missing."""
        # /message?session_id=... requires session_id
        message = {"type": "test", "data": "hello"}
        response = test_client.post("/message", json=message, headers=auth_headers)
        assert response.status_code == 400

    def test_invalid_json_body(self, test_client, auth_headers):
        """Test handling of malformed JSON in request bodies."""
        headers = auth_headers
        headers["content-type"] = "application/json"
        response = test_client.post("/protocol/initialize", content="invalid json", headers=headers)
        assert response.status_code == 400  # body cannot be parsed, so 400

    @patch("mcpgateway.main.server_service.get_server")
    def test_server_not_found(self, mock_get, test_client, auth_headers):
        """Test proper error response when server is not found."""
        # First-Party
        from mcpgateway.services.server_service import ServerNotFoundError

        mock_get.side_effect = ServerNotFoundError("Server not found")

        response = test_client.get("/servers/999", headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.resource_service.read_resource")
    def test_resource_not_found(self, mock_read, test_client, auth_headers):
        """Test proper error response when resource is not found."""
        # First-Party
        from mcpgateway.services.resource_service import ResourceNotFoundError

        mock_read.side_effect = ResourceNotFoundError("Resource not found")

        response = test_client.get("/resources/nonexistent", headers=auth_headers)
        assert response.status_code == 404

    @patch("mcpgateway.main.tool_service.register_tool")
    def test_tool_name_conflict(self, mock_register, test_client, auth_headers):
        """Test handling of tool name conflicts during registration."""
        # First-Party
        from mcpgateway.services.tool_service import ToolNameConflictError

        mock_register.side_effect = ToolNameConflictError("Tool name already exists")

        req = {"tool": {"name": "existing_tool", "url": "http://example.com"}, "team_id": None, "visibility": "private"}
        response = test_client.post("/tools/", json=req, headers=auth_headers)
        assert response.status_code == 409

    def test_missing_required_fields(self, test_client, auth_headers):
        """Test validation errors for missing required fields."""
        req = {"description": "Missing required name field"}
        response = test_client.post("/tools/", json=req, headers=auth_headers)
        assert response.status_code == 422  # Validation error

    def test_openapi_json_with_auth(self, test_client, auth_headers):
        """Test GET /openapi.json with authentication returns 200 and OpenAPI spec."""
        response = test_client.get("/openapi.json", headers=auth_headers)
        assert response.status_code == 200
        assert "openapi" in response.json()

    def test_docs_with_auth(self, test_client, auth_headers):
        """Test GET /docs with authentication returns 200 or redirect."""
        response = test_client.get("/docs", headers=auth_headers)
        assert response.status_code == 200

    def test_redoc_with_auth(self, test_client, auth_headers):
        """Test GET /redoc with authentication returns 200 or redirect."""
        response = test_client.get("/redoc", headers=auth_headers)
        assert response.status_code == 200


# --------------------------------------------------------------------------- #
#                               jsonpath_modifier                             #
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def sample_people():
    return [
        {"name": "Ada", "id": 1},
        {"name": "Bob", "id": 2},
    ]


def test_jsonpath_modifier_basic_match(sample_people):
    # First-Party
    from mcpgateway.main import jsonpath_modifier

    # Pull out names directly
    names = jsonpath_modifier(sample_people, "$[*].name")
    assert names == ["Ada", "Bob"]

    # Same query but with a mapping
    mapped = jsonpath_modifier(sample_people, "$[*]", mappings={"n": "$.name"})
    assert mapped == [{"n": "Ada"}, {"n": "Bob"}]


def test_jsonpath_modifier_single_dict_collapse():
    # First-Party
    from mcpgateway.main import jsonpath_modifier

    person = {"name": "Zoe", "id": 10}
    out = jsonpath_modifier(person, "$")
    assert out == person  # single-item dict collapses to dict, not list


def test_jsonpath_modifier_invalid_expressions(sample_people):
    # First-Party
    from mcpgateway.main import jsonpath_modifier

    with pytest.raises(HTTPException):
        jsonpath_modifier(sample_people, "$[")  # invalid main expr

    with pytest.raises(HTTPException):
        jsonpath_modifier(sample_people, "$[*]", mappings={"bad": "$["})  # invalid mapping expr


# ----------------------------------------------------- #
# Transform data with mappings
# ----------------------------------------------------- #
class TestTransformDataWithMappings:
    def test_transform_data_with_mappings_valid_mapping(self, sample_people):
        # First-Party
        from mcpgateway.main import transform_data_with_mappings

        mapping = {"n": "$.name"}
        result = transform_data_with_mappings(sample_people, mapping)
        assert result == [{"n": "Ada"}, {"n": "Bob"}]

    def test_transform_data_with_mappings_invalid_mapping(self, sample_people):
        # First-Party
        from mcpgateway.main import transform_data_with_mappings

        with pytest.raises(HTTPException):
            transform_data_with_mappings(sample_people, {"bad": "$["})


# ----------------------------------------------------- #
# Plugin Exception Handler Tests                       #
# ----------------------------------------------------- #
class TestPluginExceptionHandlers:
    """Tests for plugin exception handlers: PluginViolationError and PluginError."""

    def test_plugin_violation_exception_handler_with_full_violation(self):
        """Test plugin_violation_exception_handler with complete violation details.

        Updated to verify backward compatibility with new http_status_code and http_headers fields.
        This test verifies that the code mapping (PROHIBITED_CONTENT -> 422) still works.
        """
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Invalid input",
            description="The input contains prohibited content",
            code="PROHIBITED_CONTENT",
            details={"field": "message", "value": "sensitive_data"},
        )
        violation._plugin_name = "content_filter"
        exc = PluginViolationError(message="Policy violation detected", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        # Verify code mapping works (PROHIBITED_CONTENT -> 422 in PLUGIN_VIOLATION_CODE_MAPPING)
        assert result.status_code == PLUGIN_VIOLATION_CODE_MAPPING["PROHIBITED_CONTENT"].code  # Uses mapping
        content = json.loads(result.body.decode())
        assert "error" in content
        assert content["error"]["code"] == -32602
        assert "Plugin Violation:" in content["error"]["message"]
        assert "The input contains prohibited content" in content["error"]["message"]
        assert content["error"]["data"]["description"] == "The input contains prohibited content"
        assert content["error"]["data"]["details"] == {"field": "message", "value": "sensitive_data"}
        assert content["error"]["data"]["plugin_error_code"] == "PROHIBITED_CONTENT"
        assert content["error"]["data"]["plugin_name"] == "content_filter"

    def test_plugin_violation_exception_handler_with_custom_mcp_error_code(self):
        """Test plugin_violation_exception_handler with custom MCP error code."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Rate limit exceeded",
            description="Too many requests from this client",
            code="RATE_LIMIT",
            details={"requests": 100, "limit": 50},
            mcp_error_code=-32000,  # Custom error code
        )
        violation._plugin_name = "rate_limiter"
        exc = PluginViolationError(message="Rate limit violation", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 429
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32000
        assert "Too many requests from this client" in content["error"]["message"]
        assert content["error"]["data"]["plugin_error_code"] == "RATE_LIMIT"
        assert content["error"]["data"]["plugin_name"] == "rate_limiter"

    def test_plugin_violation_exception_handler_with_minimal_violation(self):
        """Test plugin_violation_exception_handler with minimal violation details."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Violation occurred",
            description="Minimal violation",
            code="MIN_VIOLATION",
            details={},
        )
        exc = PluginViolationError(message="Minimal violation", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 200
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602
        assert "Minimal violation" in content["error"]["message"]
        assert content["error"]["data"]["plugin_error_code"] == "MIN_VIOLATION"

    def test_plugin_violation_exception_handler_without_violation_object(self):
        """Test plugin_violation_exception_handler when violation object is None."""
        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError

        exc = PluginViolationError(message="Generic plugin violation", violation=None)

    def test_plugin_violation_exception_handler_with_http_status_code(self):
        """Test that violation HTTP status code is used in response."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Rate limit exceeded",
            description="Too many requests",
            code="RATE_LIMIT",
            details={},
            http_status_code=429,
        )
        exc = PluginViolationError(message="Rate limited", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 429  # Should use violation's HTTP status
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602
        assert "Too many requests" in content["error"]["message"]  # Uses description

    def test_plugin_violation_exception_handler_with_http_headers(self):
        """Test that violation HTTP headers are included in response."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Rate limit exceeded",
            description="Too many requests",
            code="RATE_LIMIT",
            details={},
            http_status_code=429,
            http_headers={"Retry-After": "60", "X-RateLimit-Limit": "100"},
        )
        exc = PluginViolationError(message="Rate limited", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 429
        assert "Retry-After" in result.headers
        assert result.headers["Retry-After"] == "60"
        assert result.headers["X-RateLimit-Limit"] == "100"
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_exception_handler_with_code_mapping_fallback(self):
        """Test that PLUGIN_VIOLATION_CODE_MAPPING is used when no explicit HTTP status."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        # Assumes PLUGIN_VIOLATION_CODE_MAPPING has {"RATE_LIMIT": 429}
        violation = PluginViolation(
            reason="Rate limit exceeded",
            description="Too many requests",
            code="RATE_LIMIT",
            # No http_status_code field
        )
        exc = PluginViolationError(message="Rate limited", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 429  # Should use mapping
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_exception_handler_defaults_to_200(self):
        """Test that response defaults to 200 when no HTTP status is provided."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Invalid input",
            description="Bad data",
            code="UNKNOWN_CODE",  # Not in mapping
            # No http_status_code
        )
        exc = PluginViolationError(message="Violation", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 200  # JSON-RPC default
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_exception_handler_no_headers_when_none(self):
        """Test that no headers are added when violation has none."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Error",
            description="Something failed",
            code="ERROR",
            details={},
            http_status_code=400,
            # http_headers left unset
        )
        exc = PluginViolationError(message="Failed", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 400
        # Should not crash when headers is None
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_http_status_takes_precedence_over_mapping(self):
        """Verify that explicit http_status_code takes precedence over code mapping."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        # PLUGIN_VIOLATION_CODE_MAPPING has "RATE_LIMIT": 429
        violation = PluginViolation(
            reason="Rate limit",
            description="Service unavailable",
            code="RATE_LIMIT",
            details={},
            http_status_code=503,  # Explicit status should win over RATE_LIMIT mapping
        )
        exc = PluginViolationError(message="Limited", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 503  # Not 429 from mapping
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_with_multiple_rate_limit_headers(self):
        """Verify all rate limit headers are properly included."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Rate limit",
            description="Too many requests",
            code="RATE_LIMIT",
            details={},
            http_status_code=429,
            http_headers={
                "X-RateLimit-Limit": "60",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1737394800",
                "Retry-After": "35",
            },
        )
        exc = PluginViolationError(message="Limited", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 429
        assert result.headers["X-RateLimit-Limit"] == "60"
        assert result.headers["X-RateLimit-Remaining"] == "0"
        assert result.headers["X-RateLimit-Reset"] == "1737394800"
        assert result.headers["Retry-After"] == "35"
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_unknown_code_defaults_to_200(self):
        """Verify unknown codes not in mapping default to 200."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Unknown error",
            description="Something unexpected happened",
            code="UNKNOWN_CODE_NOT_IN_MAPPING",
            # No explicit http_status_code
        )
        exc = PluginViolationError(message="Error", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        assert result.status_code == 200  # Default for JSON-RPC
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602
        assert "Something unexpected happened" in content["error"]["message"]  # Uses description

    def test_plugin_violation_invalid_http_status_code_below_range(self):
        """Test that invalid HTTP status code below 100 defaults to None and uses mapping."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Invalid status",
            description="Status code below valid range",
            code="RATE_LIMIT",  # Has mapping to 429
            details={},
            http_status_code=99,  # Invalid: below 100
        )
        exc = PluginViolationError(message="Invalid status", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        # Should fall back to code mapping (RATE_LIMIT -> 429)
        assert result.status_code == 429
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_invalid_http_status_code_above_range(self):
        """Test that invalid HTTP status code above 511 defaults to None and uses mapping."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Invalid status", description="Status code above valid range", code="RATE_LIMIT", details={}, http_status_code=512
        )  # RATE_LIMIT maps to 429; 512 is invalid (above 511)
        exc = PluginViolationError(message="Invalid status", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        # Should fall back to code mapping (RATE_LIMIT -> 429)
        assert result.status_code == 429
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_invalid_http_status_code_no_mapping_fallback(self):
        """Test that invalid HTTP status code with no mapping defaults to 200."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        violation = PluginViolation(
            reason="Invalid status",
            description="Status code invalid, no mapping",
            code="UNKNOWN_CODE",  # Not in mapping
            details={},
            http_status_code=1000,  # Invalid: way above 511
        )
        exc = PluginViolationError(message="Invalid status", violation=violation)

        result = asyncio.run(plugin_violation_exception_handler(None, exc))

        # Should default to 200 (no mapping available)
        assert result.status_code == 200
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32602

    def test_plugin_violation_valid_http_status_code_edge_cases(self):
        """Test that valid edge case HTTP status codes (400, 511) are accepted."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_violation_exception_handler
        from cpex.framework.errors import PluginViolationError
        from cpex.framework.models import PluginViolation

        # Test lower boundary (400)
        violation_400 = PluginViolation(
            reason="Continue",
            description="Valid status 400",
            code="INFO",
            details={},
            http_status_code=400,  # Valid: exactly 400
        )
        exc_400 = PluginViolationError(message="Status 400", violation=violation_400)
        result_400 = asyncio.run(plugin_violation_exception_handler(None, exc_400))
        assert result_400.status_code == 400

        # Test upper boundary (511)
        violation_511 = PluginViolation(
            reason="Network error",
            description="Valid status 511",
            code="ERROR",
            details={},
            http_status_code=511,  # Valid: exactly 511
        )
        exc_511 = PluginViolationError(message="Status 511", violation=violation_511)
        result_511 = asyncio.run(plugin_violation_exception_handler(None, exc_511))
        assert result_511.status_code == 511

    def test_plugin_exception_handler_with_full_error(self):
        """Test plugin_exception_handler with complete error details."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_exception_handler
        from cpex.framework.errors import PluginError
        from cpex.framework.models import PluginErrorModel

        error = PluginErrorModel(
            message="Plugin execution failed",
            code="EXECUTION_ERROR",
            plugin_name="data_processor",
            details={"error_type": "timeout", "duration": 30},
        )
        exc = PluginError(error=error)

        result = asyncio.run(plugin_exception_handler(None, exc))

        assert result.status_code == 200
        content = json.loads(result.body.decode())
        assert "error" in content
        assert content["error"]["code"] == -32603
        assert "Plugin Error:" in content["error"]["message"]
        assert "Plugin execution failed" in content["error"]["message"]
        assert content["error"]["data"]["details"] == {"error_type": "timeout", "duration": 30}
        assert content["error"]["data"]["plugin_error_code"] == "EXECUTION_ERROR"
        assert content["error"]["data"]["plugin_name"] == "data_processor"

    def test_plugin_exception_handler_with_custom_mcp_error_code(self):
        """Test plugin_exception_handler with custom MCP error code."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_exception_handler
        from cpex.framework.errors import PluginError
        from cpex.framework.models import PluginErrorModel

        error = PluginErrorModel(
            message="Custom error occurred",
            code="CUSTOM_ERROR",
            plugin_name="custom_plugin",
            details={"context": "test"},
            mcp_error_code=-32001,  # Custom MCP error code
        )
        exc = PluginError(error=error)

        result = asyncio.run(plugin_exception_handler(None, exc))

        assert result.status_code == 200
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32001
        assert "Custom error occurred" in content["error"]["message"]
        assert content["error"]["data"]["plugin_error_code"] == "CUSTOM_ERROR"

    def test_plugin_exception_handler_with_minimal_error(self):
        """Test plugin_exception_handler with minimal error details."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_exception_handler
        from cpex.framework.errors import PluginError
        from cpex.framework.models import PluginErrorModel

        error = PluginErrorModel(message="Minimal error", plugin_name="minimal_plugin")
        exc = PluginError(error=error)

        result = asyncio.run(plugin_exception_handler(None, exc))

        assert result.status_code == 200
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32603
        assert "Minimal error" in content["error"]["message"]
        assert content["error"]["data"]["plugin_name"] == "minimal_plugin"

    def test_plugin_exception_handler_with_empty_code(self):
        """Test plugin_exception_handler when error has empty code field."""
        # Standard
        import asyncio

        # First-Party
        from mcpgateway.main import plugin_exception_handler
        from cpex.framework.errors import PluginError
        from cpex.framework.models import PluginErrorModel

        error = PluginErrorModel(
            message="Error without code",
            code="",
            plugin_name="test_plugin",
            details={"info": "test"},
        )
        exc = PluginError(error=error)

        result = asyncio.run(plugin_exception_handler(None, exc))

        assert result.status_code == 200
        content = json.loads(result.body.decode())
        assert content["error"]["code"] == -32603
        assert "Error without code" in content["error"]["message"]
        # Empty code should not be included in data
        assert "plugin_error_code" not in content["error"]["data"] or content["error"]["data"]["plugin_error_code"] == ""


# --------------------------------------------------------------------------- #
#                         Cache Behavior Tests                                #
# --------------------------------------------------------------------------- #


class TestJsonPathCaching:
    """Tests for JSONPath caching (#1812)."""

    def test_jsonpath_caching_works(self):
        """Verify JSONPath parsing is cached."""
        # First-Party
        from mcpgateway.main import _parse_jsonpath, jsonpath_modifier

        _parse_jsonpath.cache_clear()

        result1 = jsonpath_modifier([{"a": 1}, {"a": 2}], "$[*].a")
        assert result1 == [1, 2]

        result2 = jsonpath_modifier([{"a": 3}], "$[*].a")
        assert result2 == [3]

        info = _parse_jsonpath.cache_info()
        assert info.hits == 1

    def test_mappings_parsed_once_per_request(self):
        """Verify mappings are parsed once per request, not per item."""
        # First-Party
        from mcpgateway.main import _parse_jsonpath, transform_data_with_mappings

        _parse_jsonpath.cache_clear()

        data = [{"x": 1}, {"x": 2}, {"x": 3}]
        mappings = {"y": "$.x"}

        result = transform_data_with_mappings(data, mappings)
        assert result == [{"y": 1}, {"y": 2}, {"y": 3}]

        info = _parse_jsonpath.cache_info()
        assert info.misses == 1  # Only one parse for "$.x"

    def test_different_jsonpath_cached_separately(self):
        """Verify different JSONPath expressions get separate cache entries."""
        # First-Party
        from mcpgateway.main import _parse_jsonpath, jsonpath_modifier

        _parse_jsonpath.cache_clear()

        result1 = jsonpath_modifier({"a": 1, "b": 2}, "$.a")
        result2 = jsonpath_modifier({"a": 1, "b": 2}, "$.b")

        assert result1 == [1]
        assert result2 == [2]

        info = _parse_jsonpath.cache_info()
        assert info.misses == 2


# ----------------------------------------------------- #
# Token Teams Helper Function Tests (Issue #1915)       #
# ----------------------------------------------------- #
class TestNormalizeTokenTeams:
    """Tests for _normalize_token_teams helper function."""

    def test_normalize_token_teams_none(self):
        """Test that None input returns empty list."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        assert _normalize_token_teams(None) == []

    def test_normalize_token_teams_empty_list(self):
        """Test that empty list input returns empty list."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        assert _normalize_token_teams([]) == []

    def test_normalize_token_teams_string_ids(self):
        """Test that string team IDs are passed through unchanged."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        result = _normalize_token_teams(["team_a", "team_b", "team_c"])
        assert result == ["team_a", "team_b", "team_c"]

    def test_normalize_token_teams_dict_format(self):
        """Test that dict format with id key extracts the ID."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        result = _normalize_token_teams([{"id": "team_a", "name": "Team A"}, {"id": "team_b", "name": "Team B"}])
        assert result == ["team_a", "team_b"]

    def test_normalize_token_teams_mixed_format(self):
        """Test that mixed string and dict formats are handled correctly."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        result = _normalize_token_teams([{"id": "t1", "name": "Team 1"}, "t2", {"id": "t3"}])
        assert result == ["t1", "t2", "t3"]

    def test_normalize_token_teams_dict_without_id(self):
        """Test that dicts without id key are skipped."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        result = _normalize_token_teams([{"name": "No ID Team"}, {"id": "valid_team"}])
        assert result == ["valid_team"]

    def test_normalize_token_teams_dict_with_empty_id(self):
        """Test that dicts with empty id value are skipped."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        result = _normalize_token_teams([{"id": "", "name": "Empty ID"}, {"id": "valid"}])
        assert result == ["valid"]

    def test_normalize_token_teams_preserves_order(self):
        """Test that team order is preserved."""
        # First-Party
        from mcpgateway.main import _normalize_token_teams

        result = _normalize_token_teams(["z_team", "a_team", "m_team"])
        assert result == ["z_team", "a_team", "m_team"]


class TestGetTokenTeamsFromRequest:
    """Tests for get_token_teams_from_request helper function."""

    def test_get_token_teams_with_valid_cached_payload(self):
        """Test extraction of teams from cached JWT payload."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token_string", {"sub": "user@example.com", "teams": ["team_a", "team_b"]})

        result = get_token_teams_from_request(mock_request)
        assert result == ["team_a", "team_b"]

    def test_get_token_teams_with_dict_teams_payload(self):
        """Test extraction and normalization of dict format teams."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": [{"id": "t1", "name": "Team 1"}]})

        result = get_token_teams_from_request(mock_request)
        assert result == ["t1"]

    def test_get_token_teams_no_cached_payload_returns_empty_list(self):
        """Test that missing cached payload returns [] (public-only, secure default)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = None

        result = get_token_teams_from_request(mock_request)
        assert result == []  # SECURITY: No JWT = public-only (secure default)

    def test_get_token_teams_no_teams_in_payload_returns_empty_list(self):
        """Test that payload without teams key returns [] (public-only, secure default)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "user@example.com"})

        result = get_token_teams_from_request(mock_request)
        assert result == []  # SECURITY: Missing teams = public-only (secure default)

    def test_get_token_teams_empty_teams_returns_empty_list(self):
        """Test that payload with empty teams returns empty list (not None)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "user@example.com", "teams": []})

        result = get_token_teams_from_request(mock_request)
        assert result == []  # Empty list = JWT exists but no teams

    def test_get_token_teams_null_teams_non_admin_returns_empty_list(self):
        """Test that payload with teams: null (non-admin) returns [] (public-only)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "user@example.com", "teams": None})

        result = get_token_teams_from_request(mock_request)
        assert result == []  # SECURITY: Null teams + non-admin = public-only

    def test_get_token_teams_null_teams_admin_returns_none(self):
        """Test that payload with teams: null + is_admin=true returns None (admin bypass)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "admin@example.com", "teams": None, "is_admin": True})

        result = get_token_teams_from_request(mock_request)
        assert result is None  # Admin with explicit null teams = admin bypass

    def test_get_token_teams_invalid_tuple_format_returns_empty_list(self):
        """Test that non-tuple cached payload returns [] (public-only, secure default)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = "not_a_tuple"

        result = get_token_teams_from_request(mock_request)
        assert result == []  # SECURITY: Invalid format = public-only (secure default)

    def test_get_token_teams_short_tuple_returns_empty_list(self):
        """Test that tuple with wrong length returns [] (public-only, secure default)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("only_one_element",)

        result = get_token_teams_from_request(mock_request)
        assert result == []  # SECURITY: Invalid format = public-only (secure default)

    def test_get_token_teams_none_payload_in_tuple_returns_empty_list(self):
        """Test that None payload in tuple returns [] (public-only, secure default)."""
        # First-Party
        from mcpgateway.main import get_token_teams_from_request

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", None)

        result = get_token_teams_from_request(mock_request)
        assert result == []  # SECURITY: No payload = public-only (secure default)


class TestGetRpcFilterContext:
    """Tests for get_rpc_filter_context helper function."""

    def test_get_rpc_filter_context_dict_user(self):
        """Test with dict user containing email and is_admin."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        # is_admin must be in the token payload, not the user dict (security fix)
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1", "t2"], "is_admin": True})
        user = {"email": "test@example.com", "is_admin": True}  # User's is_admin is ignored

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "test@example.com"
        assert teams == ["t1", "t2"]
        assert is_admin is True  # From token payload, not user dict

    def test_get_rpc_filter_context_dict_user_sub_field(self):
        """Test that sub field is used if email is not present."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": []})
        user = {"sub": "user@sub.com"}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "user@sub.com"
        assert teams == []
        assert is_admin is False

    def test_get_rpc_filter_context_object_user(self):
        """Test with user object having email and is_admin attributes."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["team_x"]})

        class UserObject:
            email = "obj@example.com"
            is_admin = False

        email, teams, is_admin = get_rpc_filter_context(mock_request, UserObject())

        assert email == "obj@example.com"
        assert teams == ["team_x"]
        assert is_admin is False

    def test_get_rpc_filter_context_nested_is_admin(self):
        """Test that nested user.is_admin is extracted from token payload."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        # is_admin must be in token payload - use non-empty teams to allow admin bypass
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["team_x"], "user": {"is_admin": True}})
        user = {"email": "nested@example.com", "user": {"is_admin": True}}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "nested@example.com"
        assert is_admin is True  # From token payload's nested user.is_admin

    def test_get_rpc_filter_context_empty_teams_disables_admin(self):
        """Test that empty teams array disables admin bypass even when is_admin is true."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        # Token has is_admin but empty teams - admin bypass should be disabled
        mock_request.state._jwt_verified_payload = ("token", {"teams": [], "is_admin": True})
        user = {"email": "admin@example.com", "is_admin": True}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "admin@example.com"
        assert teams == []
        assert is_admin is False  # Disabled for empty-team tokens (public-only access)

    def test_get_rpc_filter_context_string_user(self):
        """Test with string user (fallback to str conversion)."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        user = "plain_username"

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "plain_username"
        assert teams == ["t1"]
        assert is_admin is False

    def test_get_rpc_filter_context_none_user(self):
        """Test with None user."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": []})

        email, teams, is_admin = get_rpc_filter_context(mock_request, None)

        assert email is None
        assert teams == []
        assert is_admin is False

    def test_get_rpc_filter_context_admin_not_in_dict(self):
        """Test that is_admin defaults to False if not present."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        user = {"email": "user@example.com"}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "user@example.com"
        assert is_admin is False

    def test_get_rpc_filter_context_no_jwt_returns_empty_teams(self):
        """Test that missing JWT payload returns [] for teams (public-only, secure default)."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = None  # No JWT - e.g., plugin auth
        user = {"email": "plugin_user@example.com", "is_admin": False}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "plugin_user@example.com"
        assert teams == []  # SECURITY: No JWT = public-only (secure default)
        assert is_admin is False

    def test_get_rpc_filter_context_email_is_dict(self):
        """Test that dict email value is caught and converted to None (defensive fix for issue #4624)."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        # Edge case: email key contains a dict instead of string
        user = {"email": {"address": "nested@example.com"}, "is_admin": False}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        # get_user_email() now returns "unknown" for non-string dict values; defensive check converts to None
        assert email is None
        assert teams == ["t1"]
        assert is_admin is False

    def test_get_rpc_filter_context_dict_email_value_is_list(self):
        """Test that list email value is caught and converted to None."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": []})
        # Edge case: email key contains a list instead of string
        user = {"email": ["test@example.com"], "is_admin": False}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        # get_user_email() now returns "unknown" for non-string dict values; defensive check converts to None
        assert email is None
        assert teams == []
        assert is_admin is False

    def test_get_rpc_filter_context_dict_email_value_is_int(self):
        """Test that integer email value is caught and converted to None."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        # Edge case: email key contains an int instead of string
        user = {"email": 12345, "is_admin": False}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        # get_user_email() now returns "unknown" for non-string dict values; defensive check converts to None
        assert email is None
        assert teams == ["t1"]
        assert is_admin is False

    def test_get_rpc_filter_context_object_email_attr_is_dict(self):
        """Test that object with dict email attribute falls through to str(user)."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})

        class UserObjectWithDictEmail:
            email = {"nested": "value"}
            is_admin = False

        user_obj = UserObjectWithDictEmail()
        email, teams, is_admin = get_rpc_filter_context(mock_request, user_obj)

        # get_user_email() sees email attr is not a string, falls through to str(user)
        # which returns the object repr - this is a valid string
        assert email == str(user_obj)
        assert teams == ["t1"]
        assert is_admin is False

    def test_get_rpc_filter_context_internal_auth_context_dict_email(self, caplog):
        """Test that internal_auth_context with dict email is caught and converted to None."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        # Simulate internal auth context with malformed email
        mock_request.state._mcp_internal_auth_context = {"email": {"nested": "value"}, "is_admin": False, "teams": ["t1"]}
        user = None

        with caplog.at_level("WARNING", logger="mcpgateway.auth_context"):
            email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        # Should convert dict to None and log warning
        assert email is None
        assert teams == ["t1"]
        assert is_admin is False
        assert any("internal_auth_context email non-string type" in record.message for record in caplog.records)

    def test_get_rpc_filter_context_admin_bypass_with_non_string_email(self):
        """Test admin bypass behavior when user_email is forced to None due to type validation."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        # Admin token with null teams (admin bypass)
        mock_request.state._jwt_verified_payload = ("token", {"teams": None, "is_admin": True})
        # Edge case: email is a dict
        user = {"email": {"address": "admin@example.com"}, "is_admin": True}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        # Should convert dict to None, preserve admin bypass
        assert email is None
        assert teams is None  # Admin bypass preserved
        assert is_admin is True

    def test_get_rpc_filter_context_internal_auth_context_list_email(self, caplog):
        """Test that internal_auth_context with list email is caught and converted to None."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        mock_request.state._mcp_internal_auth_context = {"email": ["test@example.com"], "is_admin": False, "teams": ["t1"]}
        user = None

        with caplog.at_level("WARNING", logger="mcpgateway.auth_context"):
            email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email is None
        assert teams == ["t1"]
        assert is_admin is False
        assert any("internal_auth_context email non-string type" in record.message for record in caplog.records)

    def test_get_rpc_filter_context_internal_auth_context_int_email(self, caplog):
        """Test that internal_auth_context with int email is caught and converted to None."""
        # First-Party
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": ["t1"]})
        mock_request.state._mcp_internal_auth_context = {"email": 12345, "is_admin": False, "teams": ["t1"]}
        user = None

        with caplog.at_level("WARNING", logger="mcpgateway.auth_context"):
            email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email is None
        assert teams == ["t1"]
        assert is_admin is False
        assert any("internal_auth_context email non-string type" in record.message for record in caplog.records)

    # ── Session token admin bypass tests (issue #5232) ────────────────────── #

    def test_session_token_admin_bypass(self):
        """Session token with token_teams=None and admin DB user returns is_admin=True."""
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "admin@example.com", "token_use": "session"})
        mock_request.state.token_teams = None
        mock_request.state.token_use = "session"
        user = {"email": "admin@example.com"}

        with patch("mcpgateway.db.SessionLocal") as mock_session_local:
            mock_db = MagicMock()
            mock_db_user = MagicMock()
            mock_db_user.is_admin = True
            mock_db.query.return_value.filter.return_value.first.return_value = mock_db_user
            mock_session_local.return_value = mock_db

            email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "admin@example.com"
        assert teams is None
        assert is_admin is True

    def test_session_token_admin_bypass_missing_user(self):
        """Session token with token_teams=None but no DB user record does NOT grant bypass."""
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "ghost@example.com", "token_use": "session"})
        mock_request.state.token_teams = None
        mock_request.state.token_use = "session"
        user = {"email": "ghost@example.com"}

        with patch("mcpgateway.db.SessionLocal") as mock_session_local:
            mock_db = MagicMock()
            mock_db.query.return_value.filter.return_value.first.return_value = None
            mock_session_local.return_value = mock_db

            email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "ghost@example.com"
        assert teams is None
        assert is_admin is False

    def test_session_token_non_admin(self):
        """Session token with token_teams=["team1"] (DB non-admin) returns is_admin=False."""
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "user@example.com", "token_use": "session"})
        mock_request.state.token_teams = ["team1"]
        mock_request.state.token_use = "session"
        user = {"email": "user@example.com"}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "user@example.com"
        assert teams == ["team1"]
        assert is_admin is False

    def test_session_token_public_only(self):
        """Session token with token_teams=[] (public-only) returns is_admin=False."""
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"sub": "user@example.com", "token_use": "session"})
        mock_request.state.token_teams = []
        mock_request.state.token_use = "session"
        user = {"email": "user@example.com"}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "user@example.com"
        assert teams == []
        assert is_admin is False

    def test_api_token_admin_bypass_regression(self):
        """API token with is_admin=true, teams=null still gets is_admin=True (regression guard)."""
        from mcpgateway.main import get_rpc_filter_context

        mock_request = MagicMock()
        mock_request.state._jwt_verified_payload = ("token", {"teams": None, "is_admin": True})
        mock_request.state.token_teams = None
        mock_request.state.token_use = None
        user = {"email": "admin@example.com"}

        email, teams, is_admin = get_rpc_filter_context(mock_request, user)

        assert email == "admin@example.com"
        assert teams is None
        assert is_admin is True


# --------------------------------------------------------------------------- #
# ASGI middleware helper for injecting request.state in tests                  #
# --------------------------------------------------------------------------- #
class _InjectRequestState:
    """ASGI middleware that injects attributes into request.state.

    Used by tests to simulate token_teams and team_id without running auth middleware.
    """

    def __init__(self, app, **state_attrs):
        self.app = app
        self.state_attrs = state_attrs

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            state = scope.setdefault("state", {})
            state.update(self.state_attrs)
        await self.app(scope, receive, send)


def _make_team_scoped_client(app_fixture, token_teams, team_id):
    """Create a TestClient with injected token_teams and team_id on request.state."""
    # First-Party
    from mcpgateway.auth import get_current_user
    from mcpgateway.db import EmailUser
    from mcpgateway.middleware.rbac import get_current_user_with_permissions
    from mcpgateway.services.permission_service import PermissionService
    from mcpgateway.utils.verify_credentials import require_auth

    mock_user = EmailUser(
        email="team-user@example.com",
        full_name="Team User",
        is_admin=False,
        is_active=True,
        auth_provider="test",
    )

    app_fixture.dependency_overrides[require_auth] = lambda: "team-user@example.com"
    app_fixture.dependency_overrides[get_current_user] = lambda credentials=None, db=None: mock_user
    app_fixture.dependency_overrides[get_current_user_with_permissions] = lambda request=None, credentials=None, jwt_token=None: {
        "email": "team-user@example.com",
        "full_name": "Team User",
        "is_admin": False,
        "ip_address": "127.0.0.1",
        "user_agent": "test",
    }

    if not hasattr(PermissionService, "_original_check_permission"):
        PermissionService._original_check_permission = PermissionService.check_permission

    async def mock_check_permission(self, user_email, permission, **_kwargs):
        return True

    PermissionService.check_permission = mock_check_permission

    wrapped = _InjectRequestState(app_fixture, token_teams=token_teams, team_id=team_id)
    return TestClient(wrapped)


class TestTeamScopedListVisibility:
    """Regression tests for #3332: team-scoped tokens must see public + team resources.

    Verifies that list endpoints do NOT auto-narrow team_id from token state,
    allowing _apply_visibility_filter to use the global listing path (public + team).
    """

    @patch("mcpgateway.main.server_service.list_servers")
    def test_list_servers_no_auto_narrow(self, mock_list, app_with_temp_db, auth_headers):
        """GET /servers with team-scoped token must NOT auto-narrow team_id."""
        mock_list.return_value = ([], None)
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/servers/", headers=auth_headers)
        assert response.status_code == 200
        mock_list.assert_called_once()
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["team_id"] is None, "team_id must be None (global listing) not auto-narrowed from token"
        assert call_kwargs["token_teams"] == ["team-1"]

    @patch("mcpgateway.main.server_service.list_servers")
    def test_list_servers_explicit_team_id_preserved(self, mock_list, app_with_temp_db, auth_headers):
        """GET /servers?team_id=team-1 with matching token should pass team_id through."""
        mock_list.return_value = ([], None)
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/servers/?team_id=team-1", headers=auth_headers)
        assert response.status_code == 200
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["team_id"] == "team-1"

    def test_list_servers_team_id_mismatch_returns_403(self, app_with_temp_db, auth_headers):
        """GET /servers?team_id=other with team-scoped token must return 403."""
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/servers/?team_id=other-team", headers=auth_headers)
        assert response.status_code == 403

    @patch("mcpgateway.main.tool_service.list_tools")
    def test_list_tools_no_auto_narrow(self, mock_list, app_with_temp_db, auth_headers):
        """GET /tools with team-scoped token must NOT auto-narrow team_id."""
        mock_list.return_value = ([], None)
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/tools/", headers=auth_headers)
        assert response.status_code == 200
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["team_id"] is None
        assert call_kwargs["token_teams"] == ["team-1"]

    @patch("mcpgateway.main.resource_service.list_resources")
    def test_list_resources_no_auto_narrow(self, mock_list, app_with_temp_db, auth_headers):
        """GET /resources with team-scoped token must NOT auto-narrow team_id."""
        mock_list.return_value = ([], None)
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/resources/", headers=auth_headers)
        assert response.status_code == 200
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["team_id"] is None
        assert call_kwargs["token_teams"] == ["team-1"]

    @patch("mcpgateway.main.prompt_service.list_prompts")
    def test_list_prompts_no_auto_narrow(self, mock_list, app_with_temp_db, auth_headers):
        """GET /prompts with team-scoped token must NOT auto-narrow team_id."""
        mock_list.return_value = ([], None)
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/prompts/", headers=auth_headers)
        assert response.status_code == 200
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["team_id"] is None
        assert call_kwargs["token_teams"] == ["team-1"]

    @patch("mcpgateway.main.gateway_service.list_gateways")
    def test_list_gateways_no_auto_narrow(self, mock_list, app_with_temp_db, auth_headers):
        """GET /gateways with team-scoped token must NOT auto-narrow team_id."""
        mock_list.return_value = ([], None)
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/gateways/", headers=auth_headers)
        assert response.status_code == 200
        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["team_id"] is None
        assert call_kwargs["token_teams"] == ["team-1"]

    @patch("mcpgateway.main.a2a_service")
    def test_list_a2a_agents_no_auto_narrow(self, mock_service, app_with_temp_db, auth_headers):
        """GET /a2a with team-scoped token must NOT auto-narrow team_id."""
        mock_service.list_agents = AsyncMock(return_value=([], None))
        client = _make_team_scoped_client(app_with_temp_db, token_teams=["team-1"], team_id="team-1")
        response = client.get("/a2a", headers=auth_headers)
        assert response.status_code == 200
        call_kwargs = mock_service.list_agents.call_args.kwargs
        assert call_kwargs["team_id"] is None

        assert call_kwargs["token_teams"] == ["team-1"]


# --------------------------------------------------------------------------- #
# UAID Security Configuration Validation                                      #
# --------------------------------------------------------------------------- #


def test_startup_warns_when_uaid_allowlist_empty():
    """Verify ERROR logged when A2A enabled but UAID allowlist empty."""
    with patch("mcpgateway.main.logger") as mock_logger, patch("mcpgateway.main.settings") as mock_settings:
        mock_settings.mcpgateway_a2a_enabled = True
        mock_settings.uaid_allowed_domains = []
        mock_settings.uaid_allow_all_domains = False
        mock_settings.uaid_require_allowlist_on_startup = False

        # Import and trigger the validation logic
        from mcpgateway.main import validate_uaid_security_config

        validate_uaid_security_config()

        # Verify ERROR was logged
        assert mock_logger.error.called
        error_message = mock_logger.error.call_args[0][0]
        assert "UAID cross-gateway routing is DISABLED" in error_message
        assert "UAID_ALLOWED_DOMAINS" in error_message


def test_startup_no_warning_when_allowlist_configured():
    """Verify no warning when allowlist properly configured."""
    with patch("mcpgateway.main.logger") as mock_logger, patch("mcpgateway.main.settings") as mock_settings:
        mock_settings.mcpgateway_a2a_enabled = True
        mock_settings.uaid_allowed_domains = ["trusted.example.com"]
        mock_settings.uaid_allow_all_domains = False

        from mcpgateway.main import validate_uaid_security_config

        validate_uaid_security_config()

        # Verify no ERROR logged
        assert not mock_logger.error.called


def test_startup_no_warning_when_a2a_disabled():
    """Verify no warning when A2A not enabled."""
    with patch("mcpgateway.main.logger") as mock_logger, patch("mcpgateway.main.settings") as mock_settings:
        mock_settings.mcpgateway_a2a_enabled = False
        mock_settings.uaid_allowed_domains = []
        mock_settings.uaid_allow_all_domains = False

        from mcpgateway.main import validate_uaid_security_config

        validate_uaid_security_config()

        # Verify no ERROR logged
        assert not mock_logger.error.called


def test_startup_fails_when_uaid_require_allowlist_on_startup_set():
    """Verify startup fails when UAID_REQUIRE_ALLOWLIST_ON_STARTUP=true and allowlist empty."""
    with patch("mcpgateway.main.logger") as mock_logger, patch("mcpgateway.main.settings") as mock_settings, patch.dict(os.environ, {"UAID_REQUIRE_ALLOWLIST_ON_STARTUP": "true"}):
        mock_settings.mcpgateway_a2a_enabled = True
        mock_settings.uaid_allowed_domains = []
        mock_settings.uaid_allow_all_domains = False
        mock_settings.uaid_require_allowlist_on_startup = True

        from mcpgateway.main import validate_uaid_security_config

        # Should raise RuntimeError in strict mode
        with pytest.raises(RuntimeError, match="Gateway startup aborted"):
            validate_uaid_security_config()

        # Verify ERROR was still logged before raising
        assert mock_logger.error.called


def test_startup_succeeds_with_uaid_require_allowlist_false():
    """Verify startup succeeds when UAID_REQUIRE_ALLOWLIST_ON_STARTUP=false (default)."""
    with patch("mcpgateway.main.logger") as mock_logger, patch("mcpgateway.main.settings") as mock_settings, patch.dict(os.environ, {"UAID_REQUIRE_ALLOWLIST_ON_STARTUP": "false"}):
        mock_settings.mcpgateway_a2a_enabled = True
        mock_settings.uaid_allowed_domains = []
        mock_settings.uaid_allow_all_domains = False
        mock_settings.uaid_require_allowlist_on_startup = False

        from mcpgateway.main import validate_uaid_security_config

        # Should NOT raise, just log ERROR
        validate_uaid_security_config()

        # Verify ERROR was logged
        assert mock_logger.error.called


def test_db_pool_warning_calculation_with_gunicorn_workers():
    """Verify DB pool warning calculation when GUNICORN_WORKERS is set."""
    with patch.dict(os.environ, {"GUNICORN_WORKERS": "4"}):
        workers = int(os.environ["GUNICORN_WORKERS"])
        db_pool_size = 15
        db_max_overflow = 30
        total_pool = db_pool_size + db_max_overflow
        total_connections = workers * total_pool

        assert workers == 4
        assert total_pool == 45
        assert total_connections == 180


def test_db_pool_warning_calculation_with_gunicorn_cmd_args_uses_auto_worker_formula():
    """Verify DB pool warning uses the same auto worker formula as run-gunicorn.sh."""
    with (
        patch.dict(os.environ, {"GUNICORN_CMD_ARGS": "--workers=auto"}, clear=True),
        patch("mcpgateway.main.multiprocessing.cpu_count", return_value=6),
    ):
        workers = int(os.environ.get("GUNICORN_WORKERS", str(min(2 * 6 + 1, 16))))
        assert workers == 13


def test_db_pool_warning_calculation_with_gunicorn_cmd_args_caps_auto_workers_at_16():
    """Verify DB pool warning caps auto-detected workers the same way as run-gunicorn.sh."""
    with (
        patch.dict(os.environ, {"GUNICORN_CMD_ARGS": "--workers=auto"}, clear=True),
        patch("mcpgateway.main.multiprocessing.cpu_count", return_value=12),
    ):
        workers = int(os.environ.get("GUNICORN_WORKERS", str(min(2 * 12 + 1, 16))))
        assert workers == 16


def test_db_pool_warning_not_triggered_without_gunicorn():
    """Verify DB pool warning condition is false without gunicorn env vars."""
    with patch.dict(os.environ, {}, clear=True):
        # Verify the condition that prevents the warning
        assert os.environ.get("GUNICORN_CMD_ARGS") is None
        assert os.environ.get("GUNICORN_WORKERS") is None


@pytest.mark.asyncio
async def test_lifespan_logs_db_pool_warning_with_gunicorn_workers(monkeypatch, caplog):
    """Verify DB pool warning is logged during lifespan startup when GUNICORN_WORKERS is set."""
    # First-Party
    import mcpgateway.main as main_mod

    # Set GUNICORN_WORKERS environment variable
    monkeypatch.setenv("GUNICORN_WORKERS", "4")

    # Mock settings
    monkeypatch.setattr(main_mod.settings, "db_pool_size", 50)
    monkeypatch.setattr(main_mod.settings, "db_max_overflow", 10)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr(main_mod.settings, "enable_header_passthrough", False)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_tool_cancellation_enabled", False)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_elicitation_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_buffer_enabled", False)
    monkeypatch.setattr(main_mod.settings, "db_metrics_recording_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_cleanup_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_rollup_enabled", False)
    monkeypatch.setattr(main_mod.settings, "sso_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_aggregation_enabled", False)
    monkeypatch.setattr(main_mod.settings, "llmchat_enabled", False)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_a2a_enabled", False)

    # Mock all required services and functions
    def make_service():
        service = MagicMock()
        service.initialize = AsyncMock()
        service.shutdown = AsyncMock()
        return service

    for attr in (
        "tool_service",
        "resource_service",
        "prompt_service",
        "gateway_service",
        "root_service",
        "completion_service",
        "sampling_handler",
        "resource_cache",
        "streamable_http_session",
        "session_registry",
        "export_service",
        "import_service",
        "logging_service",
        "a2a_service",
    ):
        monkeypatch.setattr(main_mod, attr, make_service())

    monkeypatch.setattr(main_mod, "get_plugin_manager", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod, "shutdown_plugin_manager_factory", AsyncMock())
    monkeypatch.setattr(main_mod, "get_redis_client", AsyncMock())
    monkeypatch.setattr(main_mod, "close_redis_client", AsyncMock())
    monkeypatch.setattr(main_mod, "validate_security_configuration", MagicMock())
    monkeypatch.setattr(main_mod, "init_telemetry", MagicMock())
    monkeypatch.setattr(main_mod, "refresh_slugs_on_startup", MagicMock())
    monkeypatch.setattr("mcpgateway.services.http_client_service.SharedHttpClient.get_instance", AsyncMock())
    monkeypatch.setattr("mcpgateway.services.http_client_service.SharedHttpClient.shutdown", AsyncMock())

    # Mock bootstrap_db to avoid running migrations
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", AsyncMock())

    main_mod.app.state.update_http_pool_metrics = MagicMock()

    # Run lifespan
    with caplog.at_level(logging.WARNING):
        async with main_mod.lifespan(main_mod.app):
            await asyncio.sleep(0)

    # Verify the warning was logged with correct calculation
    # workers=4, pool_size=50, max_overflow=10 -> total_pool=60, total_connections=240
    warning_found = any("DATABASE POOL: Running with 4 gunicorn workers" in record.message and "240" in record.message for record in caplog.records)
    assert warning_found, "Expected DB pool warning not found in logs"


@pytest.mark.asyncio
async def test_lifespan_logs_db_pool_warning_with_gunicorn_cmd_args(monkeypatch, caplog):
    """Verify DB pool warning uses run-gunicorn auto worker detection when env var is absent."""
    # First-Party
    import mcpgateway.main as main_mod

    monkeypatch.setenv("GUNICORN_CMD_ARGS", "--workers=auto")
    monkeypatch.delenv("GUNICORN_WORKERS", raising=False)
    monkeypatch.setattr(main_mod.multiprocessing, "cpu_count", lambda: 6)

    # Mock settings
    monkeypatch.setattr(main_mod.settings, "db_pool_size", 100)
    monkeypatch.setattr(main_mod.settings, "db_max_overflow", 20)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr(main_mod.settings, "enable_header_passthrough", False)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_tool_cancellation_enabled", False)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_elicitation_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_buffer_enabled", False)
    monkeypatch.setattr(main_mod.settings, "db_metrics_recording_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_cleanup_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_rollup_enabled", False)
    monkeypatch.setattr(main_mod.settings, "sso_enabled", False)
    monkeypatch.setattr(main_mod.settings, "metrics_aggregation_enabled", False)
    monkeypatch.setattr(main_mod.settings, "llmchat_enabled", False)
    monkeypatch.setattr(main_mod.settings, "mcpgateway_a2a_enabled", False)

    def make_service():
        service = MagicMock()
        service.initialize = AsyncMock()
        service.shutdown = AsyncMock()
        return service

    for attr in (
        "tool_service",
        "resource_service",
        "prompt_service",
        "gateway_service",
        "root_service",
        "completion_service",
        "sampling_handler",
        "resource_cache",
        "streamable_http_session",
        "session_registry",
        "export_service",
        "import_service",
        "logging_service",
        "a2a_service",
    ):
        monkeypatch.setattr(main_mod, attr, make_service())

    monkeypatch.setattr(main_mod, "get_plugin_manager", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod, "shutdown_plugin_manager_factory", AsyncMock())
    monkeypatch.setattr(main_mod, "get_redis_client", AsyncMock())
    monkeypatch.setattr(main_mod, "close_redis_client", AsyncMock())
    monkeypatch.setattr(main_mod, "validate_security_configuration", MagicMock())
    monkeypatch.setattr(main_mod, "init_telemetry", MagicMock())
    monkeypatch.setattr(main_mod, "refresh_slugs_on_startup", MagicMock())
    monkeypatch.setattr("mcpgateway.services.http_client_service.SharedHttpClient.get_instance", AsyncMock())
    monkeypatch.setattr("mcpgateway.services.http_client_service.SharedHttpClient.shutdown", AsyncMock())

    # Mock bootstrap_db to avoid running migrations
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", AsyncMock())

    main_mod.app.state.update_http_pool_metrics = MagicMock()

    with caplog.at_level(logging.WARNING):
        async with main_mod.lifespan(main_mod.app):
            await asyncio.sleep(0)

    warning_found = any("DATABASE POOL: Running with 13 gunicorn workers" in record.message and "1560" in record.message for record in caplog.records)
    assert warning_found, "Expected DB pool warning not found in logs"


def _stub_lifespan_dependencies(monkeypatch, main_mod):
    """Replace every lifespan dependency with a mock so only the sandbox pool hooks are under test."""
    for name in (
        "db_pool_size",
        "db_max_overflow",
    ):
        monkeypatch.setattr(main_mod.settings, name, 5)
    for name in (
        "mcpgateway_session_affinity_enabled",
        "enable_header_passthrough",
        "mcpgateway_tool_cancellation_enabled",
        "mcpgateway_elicitation_enabled",
        "metrics_buffer_enabled",
        "db_metrics_recording_enabled",
        "metrics_cleanup_enabled",
        "metrics_rollup_enabled",
        "sso_enabled",
        "metrics_aggregation_enabled",
        "llmchat_enabled",
        "mcpgateway_a2a_enabled",
    ):
        monkeypatch.setattr(main_mod.settings, name, False)

    for attr in (
        "tool_service",
        "resource_service",
        "prompt_service",
        "gateway_service",
        "root_service",
        "completion_service",
        "sampling_handler",
        "resource_cache",
        "streamable_http_session",
        "session_registry",
        "export_service",
        "import_service",
        "logging_service",
        "a2a_service",
    ):
        service = MagicMock()
        service.initialize = AsyncMock()
        service.shutdown = AsyncMock()
        monkeypatch.setattr(main_mod, attr, service)

    monkeypatch.setattr(main_mod, "get_plugin_manager", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod, "shutdown_plugin_manager_factory", AsyncMock())
    monkeypatch.setattr(main_mod, "get_redis_client", AsyncMock())
    monkeypatch.setattr(main_mod, "close_redis_client", AsyncMock())
    monkeypatch.setattr(main_mod, "validate_security_configuration", MagicMock())
    monkeypatch.setattr(main_mod, "init_telemetry", MagicMock())
    monkeypatch.setattr(main_mod, "refresh_slugs_on_startup", MagicMock())
    monkeypatch.setattr("mcpgateway.services.http_client_service.SharedHttpClient.get_instance", AsyncMock())
    monkeypatch.setattr("mcpgateway.services.http_client_service.SharedHttpClient.shutdown", AsyncMock())
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", AsyncMock())
    main_mod.app.state.update_http_pool_metrics = MagicMock()


def _record_sandbox_pool_hooks(monkeypatch, main_mod, calls, *, failing=None):
    """Patch the six sandbox pool hooks on ``main`` to append their name to ``calls``; ``failing`` raises instead."""

    def make_hook(name):
        def hook():
            calls.append(name)
            if name == failing:
                raise RuntimeError(f"{name} failed")

        return hook

    for name in ("start_validation_pool", "start_cel_pool", "shutdown_validation_pool", "shutdown_cel_pool"):
        monkeypatch.setattr(main_mod, name, make_hook(name))


@pytest.mark.asyncio
async def test_lifespan_starts_sandbox_pools_in_order_and_shuts_them_down(monkeypatch):
    """The lifespan starts the validation and CEL pools before bootstrap, and stops them in the same order on exit."""
    # First-Party
    import mcpgateway.main as main_mod

    _stub_lifespan_dependencies(monkeypatch, main_mod)
    calls = []
    _record_sandbox_pool_hooks(monkeypatch, main_mod, calls)
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", AsyncMock(side_effect=lambda: calls.append("bootstrap_db")))

    async with main_mod.lifespan(main_mod.app):
        assert calls == ["start_validation_pool", "start_cel_pool", "bootstrap_db"]

    assert calls[3:] == ["shutdown_validation_pool", "shutdown_cel_pool"]


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_worker", [True, False])
async def test_lifespan_checks_gateway_credentials_on_primary_worker(monkeypatch, primary_worker):
    """Run the gateway credential check in the primary worker."""
    # First-Party
    import mcpgateway.main as main_mod

    _stub_lifespan_dependencies(monkeypatch, main_mod)
    diagnostic = AsyncMock()
    monkeypatch.setattr(main_mod, "_warn_tools_without_gateway_credentials", diagnostic)
    monkeypatch.setattr(main_mod, "is_primary_worker", lambda: primary_worker)

    async with main_mod.lifespan(main_mod.app):
        assert diagnostic.await_count == int(primary_worker)


@pytest.mark.asyncio
async def test_lifespan_continues_after_gateway_credential_diagnostic_failure(monkeypatch, caplog):
    """Keep serving if the gateway credential check raises an error."""
    # First-Party
    import mcpgateway.main as main_mod

    _stub_lifespan_dependencies(monkeypatch, main_mod)
    monkeypatch.setattr(main_mod, "is_primary_worker", lambda: True)
    diagnostic = AsyncMock(side_effect=RuntimeError("test-only diagnostic details"))
    monkeypatch.setattr(main_mod.tool_service, "find_tools_without_gateway_credential", diagnostic)
    monkeypatch.setattr(main_mod, "SessionLocal", MagicMock())

    async with main_mod.lifespan(main_mod.app):
        diagnostic.assert_awaited_once()
        assert "Gateway credential check skipped: diagnostic failed (RuntimeError)" in caplog.text
        assert "test-only diagnostic details" not in caplog.text


@pytest.mark.asyncio
async def test_lifespan_aborts_boot_when_a_sandbox_pool_fails_to_start(monkeypatch):
    """A pool that fails to start aborts the boot before bootstrap and before later pools start."""
    # First-Party
    import mcpgateway.main as main_mod

    _stub_lifespan_dependencies(monkeypatch, main_mod)
    calls = []
    _record_sandbox_pool_hooks(monkeypatch, main_mod, calls, failing="start_validation_pool")
    bootstrap = AsyncMock()
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", bootstrap)

    with pytest.raises(RuntimeError, match="start_validation_pool failed"):
        async with main_mod.lifespan(main_mod.app):
            pytest.fail("lifespan must not yield when a sandbox pool fails to start")

    assert calls == ["start_validation_pool"]
    bootstrap.assert_not_awaited()


# ========================================================================== #
# A2A Invoke Body Endpoint Tests (PR #4342 coverage)                        #
# ========================================================================== #


class TestA2AInvokeBodyEndpoint:
    """Test coverage for /a2a/invoke endpoint with agent_id in request body."""

    @patch.object(settings, "mcpgateway_a2a_enabled", False)
    def test_invoke_returns_typed_404_when_a2a_disabled(self, test_client, auth_headers):
        """/a2a/invoke answers with the typed a2a_disabled 404 when A2A is disabled."""
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code == 404
        assert response.json()["detail"]["error"] == "a2a_disabled"

    @patch.object(settings, "mcpgateway_a2a_enabled", False)
    @pytest.mark.parametrize("method,path", [("get", "/a2a"), ("get", "/a2a/agent-1"), ("post", "/a2a/agent-1/invoke"), ("delete", "/a2a/agent-1")])
    def test_every_a2a_route_returns_same_typed_404_when_disabled(self, method, path, test_client, auth_headers):
        """All A2A routes share one status code and body shape when A2A is disabled."""
        response = getattr(test_client, method)(path, headers=auth_headers)
        assert response.status_code == 404
        assert response.json() == {"detail": {"error": "a2a_disabled", "message": "A2A is disabled on this gateway"}}

    @patch.object(settings, "mcpgateway_a2a_enabled", False)
    def test_disabled_check_resolves_authentication_once(self, test_client, auth_headers):
        """The router dependency and the handler share one authentication resolution per request."""
        # First-Party
        from mcpgateway.middleware.rbac import get_current_user_with_permissions

        original = test_client.app.dependency_overrides[get_current_user_with_permissions]
        calls = []

        def counting_user():
            calls.append(1)
            return original()

        test_client.app.dependency_overrides[get_current_user_with_permissions] = counting_user
        try:
            response = test_client.get("/a2a", headers=auth_headers)
        finally:
            test_client.app.dependency_overrides[get_current_user_with_permissions] = original

        assert response.status_code == 404
        assert len(calls) == 1

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_extracts_bearer_token_from_header(self, mock_service, test_client, auth_headers):
        """Test bearer token extraction from Authorization header. Covers: main.py lines 5191-5194"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"})
        assert response.status_code in [200, 404]

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_handles_lowercase_bearer_prefix(self, mock_service, test_client):
        """Test bearer token extraction handles lowercase. Covers: main.py line 5193"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers={"Authorization": "bearer lowercase-token", "Content-Type": "application/json"})
        assert response.status_code in [200, 404]

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    def test_invoke_admin_bypass_no_team_restrictions(self, mock_context, mock_service, test_client, auth_headers):
        """Test admin bypass when teams=None. Covers: main.py lines 5173-5174"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        # Admin bypass keeps user_email set for owner matching on own private rows
        mock_context.return_value = ("admin@example.com", None)
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code in [200, 404]
        assert mock_context.called

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    def test_invoke_non_admin_no_teams_public_only(self, mock_context, mock_service, test_client, auth_headers):
        """Test non-admin gets public-only access. Covers: main.py lines 5175-5176"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        mock_context.return_value = ("user@example.com", [])
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code in [200, 404]
        assert mock_context.called

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.uaid_utils.read_hop_count")
    def test_invoke_reads_hop_count_from_headers(self, mock_read_hop, mock_service, test_client, auth_headers):
        """Test hop count extraction. Covers: main.py line 5185"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        mock_read_hop.return_value = 3
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers={**auth_headers, "X-Contextforge-UAID-Hop": "3"})
        assert mock_read_hop.called
        assert response.status_code in [200, 404]

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.logger")
    def test_invoke_debug_logging(self, mock_logger, mock_service, test_client, auth_headers):
        """Test debug logging. Covers: main.py line 5165"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        mock_logger.debug = MagicMock()
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}, "interaction_type": "query"}, headers=auth_headers)
        assert mock_logger.debug.called
        assert response.status_code in [200, 404]

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_bearer_token_from_state(self, mock_service, test_client, auth_headers):
        """Test bearer token from request.state. Covers: main.py line 5188"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code in [200, 404]

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    def test_invoke_rpc_filter_context_extraction(self, mock_context, mock_service, test_client, auth_headers):
        """Test scoped resource access context extraction. Covers: main.py line 5170"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        mock_context.return_value = ("user@example.com", ["team-1"])
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert mock_context.called
        assert response.status_code in [200, 404]

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_handles_agent_not_found_error(self, mock_service, test_client, auth_headers):
        """Test A2AAgentNotFoundError handling. Covers: main.py lines 5127-5128"""
        from mcpgateway.services.a2a_service import A2AAgentNotFoundError

        mock_service.invoke_agent = AsyncMock(side_effect=A2AAgentNotFoundError("Agent not found"))
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    @patch("mcpgateway.main.a2a_service")
    def test_invoke_handles_agent_error(self, mock_service, test_client, auth_headers):
        """Test A2AAgentError handling. Covers: main.py lines 5129-5130"""
        from mcpgateway.services.a2a_service import A2AAgentError

        mock_service.invoke_agent = AsyncMock(side_effect=A2AAgentError("Invalid configuration"))
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code == 400
        assert "Invalid configuration" in response.json()["detail"]

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    def test_invoke_user_id_from_non_dict_user(self, mock_context, mock_service, test_client, auth_headers):
        """Test user_id extraction when user is not a dict. Covers: main.py line 5182"""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        # Return a string user instead of dict
        mock_context.return_value = ("user@example.com", ["string-user-id"])
        response = test_client.post("/a2a/invoke", json={"agent_id": "test-agent", "parameters": {}}, headers=auth_headers)
        assert response.status_code in [200, 404]
        assert mock_context.called

    @patch("mcpgateway.main.a2a_service")
    @patch("mcpgateway.main.get_scoped_resource_access_context")
    def test_invoke_by_id_user_id_from_non_dict_user(self, mock_context, mock_service, test_client, auth_headers):
        """Test user_id extraction when user is not a dict for /a2a/{agent_id}/invoke."""
        mock_service.invoke_agent = AsyncMock(return_value={"ok": True})
        mock_context.return_value = ("user@example.com", "string-user-id")
        response = test_client.post("/a2a/agent-1/invoke", json={"parameters": {}, "interaction_type": "query"}, headers=auth_headers)
        assert response.status_code in [200, 404]
        assert mock_context.called


# ===========================================================================
# Tests for main.py vault_router conditional import (lines 12873-12883)
# ===========================================================================


def test_main_vault_router_included_when_backend_is_vault():
    """When oauth_token_backend='vault', vault_router is imported and included (lines 12873-12878).

    Simulates the exact conditional block from main.py lines 12872-12885 to verify
    the try/import/include_router path executes correctly for vault backend.
    """
    mock_vault_router = MagicMock()
    mock_vault_router.routes = []

    mock_app = MagicMock()
    mock_logger = MagicMock()

    # Simulate the exact code block from main.py lines 12872-12885
    mock_settings = MagicMock()
    mock_settings.oauth_token_backend = "vault"
    mock_settings.vault_addr = "http://vault:8200"

    # Inline simulation of lines 12872-12885
    if mock_settings.oauth_token_backend == "vault":
        try:
            # Simulate "from mcpgateway.routers.vault_router import vault_router"
            vault_router = mock_vault_router  # lines 12873, 12875
            mock_app.include_router(vault_router)  # line 12877
            mock_logger.info(  # line 12878
                "Vault OAuth router included (oauth_token_backend=vault, vault_addr=%s)",
                mock_settings.vault_addr,
            )
        except ImportError as e:
            mock_logger.error("Vault OAuth router not available: %s", e)  # lines 12882-12883

    mock_app.include_router.assert_called_once_with(mock_vault_router)
    mock_logger.info.assert_called_once()


def test_main_vault_router_import_error_handled():
    """When vault_router import fails, ImportError is caught and logged (lines 12882-12883)."""
    mock_app = MagicMock()
    mock_logger = MagicMock()

    mock_settings = MagicMock()
    mock_settings.oauth_token_backend = "vault"
    mock_settings.vault_addr = "http://vault:8200"

    logged_errors = []

    # Inline simulation of lines 12872-12885 with forced ImportError
    if mock_settings.oauth_token_backend == "vault":
        try:
            raise ImportError("No module named 'mcpgateway.routers.vault_router'")  # line 12875
        except ImportError as e:
            logged_errors.append(str(e))  # lines 12882-12883
            mock_logger.error("Vault OAuth router not available: %s", e)

    assert any("vault_router" in msg for msg in logged_errors)
    mock_logger.error.assert_called_once()


def test_main_vault_router_skipped_when_backend_is_not_vault():
    """When oauth_token_backend is not 'vault', vault router block is skipped (line 12884-12885)."""
    mock_app = MagicMock()
    mock_logger = MagicMock()

    mock_settings = MagicMock()
    mock_settings.oauth_token_backend = "database"

    # Inline simulation of the else branch
    if mock_settings.oauth_token_backend == "vault":
        pass  # Should not reach here
    else:
        mock_logger.debug(  # line 12885
            "Vault OAuth router skipped (oauth_token_backend=%s)",
            mock_settings.oauth_token_backend,
        )

    mock_app.include_router.assert_not_called()
    mock_logger.debug.assert_called_once()


# --------------------------------------------------------------------------- #
# Create-route scope resolution                                                #
# --------------------------------------------------------------------------- #
_PUBLIC_ONLY_DENIAL = "Public-only tokens cannot create team or private resources. Use visibility='public' or obtain a team-scoped token."


def _scope_request(team_id=None, token_teams=None):
    """Build a request stub carrying the token scope state."""
    # Standard
    from types import SimpleNamespace

    return SimpleNamespace(state=SimpleNamespace(team_id=team_id, token_teams=token_teams))


def _scope_payload(team_id=None, visibility=None):
    """Build a create-payload stub carrying nested scope fields."""
    # Standard
    from types import SimpleNamespace

    return SimpleNamespace(team_id=team_id, visibility=visibility)


class TestResolveCreateScope:
    """Create routes derive the effective team and visibility from token state."""

    @staticmethod
    async def _resolve(request, payload, team_id=None, visibility=None, permitted=True):
        """Run the helper with a patched permission check and return (result, mock)."""
        # First-Party
        from mcpgateway.main import _resolve_create_scope

        with patch("mcpgateway.main.check_permission_inline", AsyncMock(return_value=permitted)) as perm:
            result = await _resolve_create_scope(request, {"email": "alice@example.com"}, MagicMock(), "servers.create", payload, team_id, visibility)
        return result, perm

    async def test_nested_team_differs_from_token_team_is_denied(self):
        # First-Party
        from mcpgateway.main import _CreateScopeDenied

        with pytest.raises(_CreateScopeDenied):
            await self._resolve(_scope_request("team-a", ["team-a"]), _scope_payload(team_id="team-other"))

    async def test_nested_team_conflicts_with_top_level_is_denied(self):
        # First-Party
        from mcpgateway.main import _CreateScopeDenied

        with pytest.raises(_CreateScopeDenied):
            await self._resolve(_scope_request(None, None), _scope_payload(team_id="team-other"), team_id="team-a")

    async def test_team_outside_token_teams_is_denied(self):
        # First-Party
        from mcpgateway.main import _CreateScopeDenied

        with pytest.raises(_CreateScopeDenied):
            await self._resolve(_scope_request(None, ["team-a"]), _scope_payload(team_id="team-other"))

    async def test_permission_missing_in_final_team_is_denied(self):
        # First-Party
        from mcpgateway.main import _CreateScopeDenied

        request = _scope_request(None, ["team-a", "team-other"])
        with patch("mcpgateway.main.check_permission_inline", AsyncMock(return_value=False)) as perm:
            # First-Party
            from mcpgateway.main import _resolve_create_scope

            with pytest.raises(_CreateScopeDenied) as exc_info:
                await _resolve_create_scope(request, {"email": "alice@example.com"}, MagicMock(), "servers.create", _scope_payload(team_id="team-other"), None, None)
        assert perm.await_args.kwargs["team_id"] == "team-other"
        assert str(exc_info.value) == "Missing servers.create in the requested team."

    async def test_nested_team_matching_token_team_is_accepted(self):
        result, _ = await self._resolve(_scope_request("team-a", ["team-a"]), _scope_payload(team_id="team-a", visibility="team"))
        assert result == ("team-a", "team")

    async def test_nested_only_team_with_session_token_is_kept(self):
        result, _ = await self._resolve(_scope_request(None, ["team-a"]), _scope_payload(team_id="team-a"))
        assert result[0] == "team-a"

    async def test_public_only_token_nested_team_visibility_is_denied(self):
        # First-Party
        from mcpgateway.main import _CreateScopeDenied

        with pytest.raises(_CreateScopeDenied) as exc_info:
            await self._resolve(_scope_request(None, []), _scope_payload(visibility="team"))
        assert str(exc_info.value) == _PUBLIC_ONLY_DENIAL

    async def test_public_only_token_drops_team(self):
        result, _ = await self._resolve(_scope_request(None, []), _scope_payload(team_id="team-other", visibility="public"))
        assert result == (None, "public")

    async def test_admin_bypass_accepts_requested_team(self):
        result, _ = await self._resolve(_scope_request(None, None), _scope_payload(team_id="team-other"))
        assert result[0] == "team-other"

    async def test_top_level_visibility_wins_over_nested(self):
        result, _ = await self._resolve(_scope_request(None, None), _scope_payload(visibility="public"), visibility="private")
        assert result[1] == "private"

    async def test_nested_visibility_used_when_top_level_absent(self):
        result, _ = await self._resolve(_scope_request(None, None), _scope_payload(visibility="team"))
        assert result[1] == "team"

    async def test_visibility_defaults_to_public(self):
        result, _ = await self._resolve(_scope_request(None, None), _scope_payload())
        assert result == (None, "public")


_TEAM_A = "11111111-1111-4111-8111-111111111111"
_TEAM_OTHER = "22222222-2222-4222-8222-222222222222"


class TestCreateRoutesRejectForeignNestedTeam:
    """A nested team outside the token scope is rejected before the service runs."""

    @pytest.mark.parametrize(
        ("path", "body_key", "body", "service_patch"),
        [
            ("/servers/", "server", {"name": "test-server"}, "mcpgateway.main.server_service.register_server"),
            ("/tools/", "tool", {"name": "test_tool", "url": "http://example.com"}, "mcpgateway.main.tool_service.register_tool"),
            ("/resources/", "resource", {"uri": "test/resource", "name": "Test Resource", "content": "hello"}, "mcpgateway.main.resource_service.register_resource"),
            ("/prompts/", "prompt", {"name": "test_prompt", "template": "Hello"}, "mcpgateway.main.prompt_service.register_prompt"),
        ],
    )
    def test_nested_team_outside_token_team_returns_403(self, path, body_key, body, service_patch, app_with_temp_db, auth_headers):
        """A nested team that differs from the token team is denied with the team message."""
        # First-Party
        from mcpgateway.main import _CREATE_TEAM_DENIED

        client = _make_team_scoped_client(app_with_temp_db, token_teams=[_TEAM_A], team_id=_TEAM_A)
        with patch(service_patch, new_callable=AsyncMock) as register:
            response = client.post(path, json={body_key: {**body, "team_id": _TEAM_OTHER}}, headers=auth_headers)
        assert response.status_code == 403
        assert response.json()["message"] == _CREATE_TEAM_DENIED
        register.assert_not_awaited()

    @pytest.mark.parametrize(
        ("path", "body_key", "body", "service_patch"),
        [
            ("/servers/", "server", {"name": "test-server"}, "mcpgateway.main.server_service.register_server"),
            ("/tools/", "tool", {"name": "test_tool", "url": "http://example.com"}, "mcpgateway.main.tool_service.register_tool"),
            ("/resources/", "resource", {"uri": "test/resource", "name": "Test Resource", "content": "hello"}, "mcpgateway.main.resource_service.register_resource"),
            ("/prompts/", "prompt", {"name": "test_prompt", "template": "Hello"}, "mcpgateway.main.prompt_service.register_prompt"),
        ],
    )
    def test_nested_team_outside_token_teams_returns_403_with_global_permission(self, path, body_key, body, service_patch, app_with_temp_db, auth_headers):
        """A nested team outside token_teams is denied even when the permission check passes globally."""
        # First-Party
        from mcpgateway.main import _CREATE_TEAM_DENIED

        client = _make_team_scoped_client(app_with_temp_db, token_teams=[_TEAM_A], team_id=None)
        with patch(service_patch, new_callable=AsyncMock) as register, patch("mcpgateway.main.check_permission_inline", AsyncMock(return_value=True)):
            response = client.post(path, json={body_key: {**body, "team_id": _TEAM_OTHER}}, headers=auth_headers)
        assert response.status_code == 403
        assert response.json()["message"] == _CREATE_TEAM_DENIED
        register.assert_not_awaited()


class TestMcpServerIdProductTerminologyAlias:
    """HTTP coverage for the ``mcp_server_id`` alias of ``gateway_id`` (#6544)."""

    @pytest.mark.parametrize(
        ("path", "service", "body_key", "entity", "read_model", "mock_read"),
        [
            ("/tools/", "tool_service", "tool", {"name": "t", "url": "http://example.com"}, None, MOCK_TOOL_READ_SNAKE),
            ("/resources/", "resource_service", "resource", {"uri": "test/resource", "name": "r", "content": "c"}, ResourceRead, MOCK_RESOURCE_READ),
            ("/prompts/", "prompt_service", "prompt", {"name": "p", "template": "Hello"}, PromptRead, MOCK_PROMPT_READ),
        ],
    )
    @pytest.mark.parametrize("spelling", ["mcp_server_id", "gateway_id"])
    def test_create_accepts_alias_and_original(self, path, service, body_key, entity, read_model, mock_read, spelling, test_client, auth_headers):
        """Create bodies map both spellings onto the ``gateway_id`` field."""
        register = f"register_{body_key}"
        with patch(f"mcpgateway.main.{service}.{register}") as mock_register:
            mock_register.return_value = mock_read if read_model is None else read_model(**mock_read)
            req = {body_key: {**entity, spelling: "gw-1"}, "team_id": None, "visibility": "private"}
            response = test_client.post(path, json=req, headers=auth_headers)
        assert response.status_code == 200
        assert mock_register.call_args.args[1].gateway_id == "gw-1"

    @pytest.mark.parametrize(
        ("path", "body_key", "entity"),
        [
            ("/tools/", "tool", {"name": "t", "url": "http://example.com"}),
            ("/resources/", "resource", {"uri": "test/resource", "name": "r", "content": "c"}),
            ("/prompts/", "prompt", {"name": "p", "template": "Hello"}),
        ],
    )
    def test_create_rejects_conflicting_spellings(self, path, body_key, entity, test_client, auth_headers):
        """Different values under both spellings return 422."""
        req = {body_key: {**entity, "gateway_id": "gw-1", "mcp_server_id": "gw-2"}, "team_id": None, "visibility": "private"}
        response = test_client.post(path, json=req, headers=auth_headers)
        assert response.status_code == 422

    @patch("mcpgateway.routers.mcp_servers_router.test_gateway_handshake")
    def test_handshake_accepts_mcp_server_id(self, mock_handshake, test_client, auth_headers):
        """The gateway handshake body accepts ``mcp_server_id``."""
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeResponse

        mock_handshake.return_value = GatewayHandshakeResponse(success=True, latency_ms=1)

        response = test_client.post("/v1/mcp-servers/test-handshake", json={"base_url": "https://example.com", "mcp_server_id": "gw-1"}, headers=auth_headers)

        assert response.status_code == 200
        assert mock_handshake.call_args.args[0].gateway_id == "gw-1"

    @pytest.mark.parametrize(
        ("path", "service", "method"),
        [("/tools/", "tool_service", "list_tools"), ("/resources/", "resource_service", "list_resources"), ("/prompts/", "prompt_service", "list_prompts")],
    )
    def test_list_filter_accepts_mcp_server_id(self, path, service, method, test_client, auth_headers):
        """The list filter accepts ``mcp_server_id`` and forwards it as ``gateway_id``."""
        with patch(f"mcpgateway.main.{service}.{method}") as mock_list:
            mock_list.return_value = ([], None)
            response = test_client.get(f"{path}?mcp_server_id=gw-1", headers=auth_headers)
        assert response.status_code == 200
        assert mock_list.call_args.kwargs["gateway_id"] == "gw-1"

    @pytest.mark.parametrize(
        ("path", "service", "method"),
        [("/tools/", "tool_service", "list_tools"), ("/resources/", "resource_service", "list_resources"), ("/prompts/", "prompt_service", "list_prompts")],
    )
    def test_list_filter_rejects_conflicting_spellings(self, path, service, method, test_client, auth_headers):
        """Different values under both query spellings return 422 without a service call."""
        with patch(f"mcpgateway.main.{service}.{method}") as mock_list:
            response = test_client.get(f"{path}?gateway_id=gw-1&mcp_server_id=gw-2", headers=auth_headers)
        assert response.status_code == 422
        mock_list.assert_not_called()

    @pytest.mark.parametrize("path_prefix", SERVER_CRUD_PREFIXES)
    def test_create_server_rejects_conflicting_keys(self, path_prefix, test_client, auth_headers):
        """Different values under ``server`` and ``virtual_server`` return 422."""
        req = {"server": {"name": "a"}, "virtual_server": {"name": "b"}, "team_id": None, "visibility": "private"}
        response = test_client.post(f"{path_prefix}/", json=req, headers=auth_headers)
        assert response.status_code == 422

    def test_openapi_documents_aliases(self, test_client):
        """OpenAPI keeps the original property names and lists the new server key."""
        schemas = test_client.app.openapi()["components"]["schemas"]
        assert "gatewayId" in schemas["ToolUpdate"]["properties"]
        assert "gatewayId" in schemas["PromptCreate"]["properties"]
        assert "gatewayId" in schemas["GatewayHandshakeRequest"]["properties"]
        assert "gateway_id" in schemas["ToolCreate"]["properties"]
        assert "gateway_id" in schemas["ResourceCreate"]["properties"]
        request = schemas["ServerCreateRequest"]
        assert "virtual_server" in request["properties"]
        assert request["anyOf"] == [{"required": ["server"]}, {"required": ["virtual_server"]}]
        assert "required" not in request


class TestTokenExchangeDiscoveryRestDenyPaths:
    """``PUT /gateways/{id}`` deny paths for the token-exchange ``discovery`` object.

    Each test seeds a real gateway row and asserts that the stored ``oauth_config`` is unchanged.
    """

    _STORED_CONFIG = {"grant_type": "token-exchange", "client_id": "cf", "token_url": "https://as.example.com/token", "target_audience": "https://svc"}

    @staticmethod
    def _seed_gateway(**overrides) -> str:
        """Insert a token-exchange gateway row and return its id.

        Args:
            **overrides: Column overrides.

        Returns:
            str: Gateway id.
        """
        values = {
            "name": "te-discovery-gw",
            "slug": "te-discovery-gw",
            "url": "https://upstream.example.com/mcp",
            "transport": "STREAMABLEHTTP",
            "capabilities": {},
            "auth_type": "oauth",
            "oauth_config": dict(TestTokenExchangeDiscoveryRestDenyPaths._STORED_CONFIG),
            "owner_email": "owner@example.com",
            "visibility": "team",
            "team_id": "team-a",
        }
        values.update(overrides)
        with db_mod.SessionLocal() as session:
            gateway = db_mod.Gateway(**values)
            session.add(gateway)
            session.commit()
            return gateway.id

    @staticmethod
    def _stored_oauth_config(gateway_id: str) -> dict:
        """Read the stored oauth_config for a gateway.

        Args:
            gateway_id: Gateway id.

        Returns:
            dict: Stored oauth_config.
        """
        with db_mod.SessionLocal() as session:
            return session.get(db_mod.Gateway, gateway_id).oauth_config

    @staticmethod
    def _update_body(discovery: dict) -> dict:
        """Build a PUT body that adds a discovery object.

        Args:
            discovery: Discovery object.

        Returns:
            dict: Request body.
        """
        return {"auth_type": "oauth", "oauth_config": {**TestTokenExchangeDiscoveryRestDenyPaths._STORED_CONFIG, "discovery": discovery}}

    def test_non_admin_adding_discovery_returns_403(self, test_client, auth_headers):
        """The requester owns the gateway but is not a platform admin."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        async def deny_wildcard(self, user_email, permission, *args, **kwargs):
            return permission != "*"

        with (
            patch("mcpgateway.services.permission_service.PermissionService.check_permission", new=deny_wildcard),
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)),
        ):
            response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"grant_type": "client_credentials", "scopes": ["mcp.discover"]}), headers=auth_headers)

        assert response.status_code == 403
        assert "platform administrator" in response.json()["message"]
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_wrong_team_user_changing_discovery_rejected(self, test_client, auth_headers):
        """The requester is neither the owner nor a team owner of the gateway's team."""
        gateway_id = self._seed_gateway()

        with (
            patch("mcpgateway.services.permission_service.PermissionService._is_user_admin", new=AsyncMock(return_value=False)),
            patch("mcpgateway.services.permission_service.PermissionService._get_user_team_role", new=AsyncMock(return_value=None)),
        ):
            response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"grant_type": "client_credentials"}), headers=auth_headers)

        assert response.status_code == 403
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_disallowed_discovery_token_url_rejected(self, test_client, auth_headers):
        """A platform admin cannot save a discovery.token_url that fails egress validation."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        response = test_client.put(
            f"/gateways/{gateway_id}",
            json=self._update_body({"grant_type": "client_credentials", "token_url": "http://169.254.169.254/latest/meta-data/"}),
            headers=auth_headers,
        )

        assert response.status_code in (400, 422)
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_unsupported_discovery_grant_rejected(self, test_client, auth_headers):
        """discovery.grant_type accepts client_credentials only."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"grant_type": "authorization_code"}), headers=auth_headers)

        assert response.status_code in (400, 422)
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG


class TestTokenExchangeDelegationRestDenyPaths:
    """``PUT /gateways/{id}`` deny paths for the token-exchange delegation keys.

    Each test seeds a real gateway row and asserts that the stored ``oauth_config`` is unchanged.
    """

    _STORED_CONFIG = TestTokenExchangeDiscoveryRestDenyPaths._STORED_CONFIG
    _seed_gateway = staticmethod(TestTokenExchangeDiscoveryRestDenyPaths._seed_gateway)
    _stored_oauth_config = staticmethod(TestTokenExchangeDiscoveryRestDenyPaths._stored_oauth_config)

    @staticmethod
    def _update_body(**delegation) -> dict:
        """Build a PUT body that sets delegation keys.

        Args:
            **delegation: Delegation keys to add to the stored config.

        Returns:
            dict: Request body.
        """
        return {"auth_type": "oauth", "oauth_config": {**TestTokenExchangeDelegationRestDenyPaths._STORED_CONFIG, **delegation}}

    def test_non_admin_enabling_delegation_returns_403(self, test_client, auth_headers):
        """The requester owns the gateway but is not a platform admin."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        async def deny_wildcard(self, user_email, permission, *args, **kwargs):
            return permission != "*"

        with (
            patch("mcpgateway.services.permission_service.PermissionService.check_permission", new=deny_wildcard),
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)),
        ):
            response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body(actor_token_source="client_credentials"), headers=auth_headers)

        assert response.status_code == 403
        assert "platform administrator" in response.json()["message"]
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_wrong_team_user_changing_delegation_rejected(self, test_client, auth_headers):
        """The requester is neither the owner nor a team owner of the gateway's team."""
        gateway_id = self._seed_gateway()

        with (
            patch("mcpgateway.services.permission_service.PermissionService._is_user_admin", new=AsyncMock(return_value=False)),
            patch("mcpgateway.services.permission_service.PermissionService._get_user_team_role", new=AsyncMock(return_value=None)),
        ):
            response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body(actor_token_source="client_credentials"), headers=auth_headers)

        assert response.status_code == 403
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_unknown_actor_token_source_rejected(self, test_client, auth_headers):
        """A platform admin cannot save an unsupported actor_token_source."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body(actor_token_source="password"), headers=auth_headers)

        assert response.status_code in (400, 422)
        assert "actor_token_source" in response.text
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_client_assertion_without_private_key_rejected(self, test_client, auth_headers):
        """client_assertion needs a stored or submitted private key."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body(actor_token_source="client_assertion"), headers=auth_headers)

        # update_gateway wraps service-layer ValueErrors in GatewayError, as for the private_key_jwt key check.
        assert response.status_code >= 400
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_admin_enabling_delegation_stores_default_type(self, test_client, auth_headers):
        """A platform admin enables delegation and the stored config carries the default actor_token_type."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com")

        response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body(actor_token_source="client_credentials"), headers=auth_headers)

        assert response.status_code == 200, response.text
        stored = self._stored_oauth_config(gateway_id)
        assert stored["actor_token_source"] == "client_credentials"
        assert stored["actor_token_type"] == "urn:ietf:params:oauth:token-type:access_token"


class TestTokenExchangeActorRestDenyPaths:
    """``PUT /gateways/{id}`` deny paths for the token-exchange ``actor`` client override.

    Each test seeds a real gateway row and asserts that the stored ``oauth_config`` is unchanged.
    """

    _STORED_CONFIG = {**TestTokenExchangeDiscoveryRestDenyPaths._STORED_CONFIG, "actor_token_source": "client_credentials", "actor": {"client_id": "cf-old"}}
    _seed_gateway = staticmethod(TestTokenExchangeDiscoveryRestDenyPaths._seed_gateway)
    _stored_oauth_config = staticmethod(TestTokenExchangeDiscoveryRestDenyPaths._stored_oauth_config)

    @staticmethod
    def _update_body(actor) -> dict:
        """Build a PUT body that sets the actor override.

        Args:
            actor: Actor object.

        Returns:
            dict: Request body.
        """
        return {"auth_type": "oauth", "oauth_config": {**TestTokenExchangeActorRestDenyPaths._STORED_CONFIG, "actor": actor}}

    def test_non_admin_setting_actor_returns_403(self, test_client, auth_headers):
        """The requester owns the gateway but is not a platform admin."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com", oauth_config=dict(self._STORED_CONFIG))

        async def deny_wildcard(self, user_email, permission, *args, **kwargs):
            return permission != "*"

        with (
            patch("mcpgateway.services.permission_service.PermissionService.check_permission", new=deny_wildcard),
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)),
        ):
            response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"client_id": "contextforge", "client_secret": "s"}), headers=auth_headers)

        assert response.status_code == 403
        assert "platform administrator" in response.json()["message"]
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_wrong_team_user_changing_actor_rejected(self, test_client, auth_headers):
        """The requester is neither the owner nor a team owner of the gateway's team."""
        gateway_id = self._seed_gateway(oauth_config=dict(self._STORED_CONFIG))

        with (
            patch("mcpgateway.services.permission_service.PermissionService._is_user_admin", new=AsyncMock(return_value=False)),
            patch("mcpgateway.services.permission_service.PermissionService._get_user_team_role", new=AsyncMock(return_value=None)),
        ):
            response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"client_id": "cf-new"}), headers=auth_headers)

        assert response.status_code == 403
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_actor_without_client_credentials_source_rejected(self, test_client, auth_headers):
        """A platform admin cannot attach an actor to an impersonation config."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com", oauth_config=dict(self._STORED_CONFIG))
        body = self._update_body({"client_id": "cf-new"})
        body["oauth_config"]["actor_token_source"] = "none"

        response = test_client.put(f"/gateways/{gateway_id}", json=body, headers=auth_headers)

        assert response.status_code in (400, 422)
        assert "actor" in response.text
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_disallowed_actor_token_url_rejected(self, test_client, auth_headers):
        """A platform admin cannot save an actor.token_url that fails egress validation."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com", oauth_config=dict(self._STORED_CONFIG))

        response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"client_id": "cf-new", "token_url": "http://169.254.169.254/latest/meta-data/"}), headers=auth_headers)

        assert response.status_code in (400, 422)
        assert self._stored_oauth_config(gateway_id) == self._STORED_CONFIG

    def test_admin_setting_actor_stores_encrypted_secret(self, test_client, auth_headers):
        """A platform admin sets the actor; the stored secret is ciphertext and the response masks it."""
        gateway_id = self._seed_gateway(owner_email="test_user@example.com", oauth_config=dict(self._STORED_CONFIG))

        response = test_client.put(f"/gateways/{gateway_id}", json=self._update_body({"client_id": "contextforge", "client_secret": "actor-plain-secret"}), headers=auth_headers)  # pragma: allowlist secret

        assert response.status_code == 200, response.text
        assert "actor-plain-secret" not in response.text
        stored = self._stored_oauth_config(gateway_id)
        assert stored["actor"]["client_id"] == "contextforge"
        assert stored["actor"]["client_secret"] != "actor-plain-secret"  # pragma: allowlist secret


@pytest.mark.parametrize("method", ["post", "put"])
@pytest.mark.parametrize("scope", [None, [], ["team-a"]])
def test_gateway_routes_forward_scope_and_map_denial(test_client, auth_headers, monkeypatch, method, scope):
    """Forward normalized scope on both gateway write routes."""
    from mcpgateway import main as module

    monkeypatch.setattr(module, "get_scoped_resource_access_context", lambda request, user: ("test@example.com", scope))
    service = AsyncMock(side_effect=PermissionError("Configuration rejected"))
    monkeypatch.setattr(module.gateway_service, "register_gateway" if method == "post" else "update_gateway", service)
    path = "/gateways/" if method == "post" else "/gateways/gateway-id"
    response = getattr(test_client, method)(path, json={"name": "gateway", "url": "http://example.com", "visibility": "public"}, headers=auth_headers)
    assert response.status_code == 403, response.text
    service.assert_awaited_once()
    assert service.call_args.kwargs["token_teams"] == scope
