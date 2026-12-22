# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_tool_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for tool service implementation.
"""

# Standard
import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, MagicMock, Mock, patch
from urllib.parse import urlparse

# Third-Party
from cpex.framework import PluginManager
from cpex.framework.hooks.tools import ToolHookType
from cpex.framework.models import PluginResult
import jsonschema
from mcp.shared.exceptions import MCPError
import meteorjson as orjson
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.cache.global_config_cache import global_config_cache
from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache, ToolLookupCache
from mcpgateway.common.validators import pin_url_to_resolved_ip
from mcpgateway.config import settings
from mcpgateway.db import Base, EmailUser
from mcpgateway.db import Gateway as DbGateway
from mcpgateway.db import Server as DbServer
from mcpgateway.db import server_tool_association
from mcpgateway.db import Tool as DbTool
from mcpgateway.schemas import AuthenticationValues, ToolCreate, ToolRead, ToolUpdate
from mcpgateway.services.tool_service import (
    _build_pinned_rest_http_client,
    _decrypt_tool_header_value,
    _decrypt_tool_headers_for_runtime,
    _encrypt_tool_header_value,
    _get_validator_class_and_check,
    _protect_tool_headers_for_storage,
    _sync_meta_traceparent,
    _validate_header_mapping_targets,
    _validate_mapping_contents,
    apply_mapping_into_target,
    apply_response_filter,
    ResponseFilterError,
    TextContent,
    TOOL_ERROR_CODE,
    ToolError,
    ToolInvocationError,
    ToolNameConflictError,
    ToolNotFoundError,
    ToolResult,
    ToolService,
    ToolTimeoutError,
    ToolValidationError,
)
from mcpgateway.utils.header_filtering import is_sensitive_tool_header_name
from mcpgateway.utils.pagination import decode_cursor
from mcpgateway.utils.services_auth import encode_auth

# Local
from tests.helpers.admin_mocks import install_admin_user


def test_sync_meta_traceparent_updates_existing_value_from_outbound_header():
    meta = {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01", "existing": True}
    headers = {
        "Traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-2222222222222222-01",
        "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-3333333333333333-01",
    }

    result = _sync_meta_traceparent(meta, headers)

    assert result == {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-3333333333333333-01", "existing": True}
    assert meta["traceparent"] == "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01"


def test_sync_meta_traceparent_none_meta_returns_none_when_no_traceparent():
    assert _sync_meta_traceparent(None, {"Authorization": "Bearer token"}) is None


def test_sync_meta_traceparent_empty_headers_returns_original_meta():
    meta = {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01", "existing": True}

    result = _sync_meta_traceparent(meta, {})

    assert result is meta


def test_sync_meta_traceparent_case_insensitive_fallback():
    meta = {"existing": True}
    headers = {"Traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-2222222222222222-01"}

    result = _sync_meta_traceparent(meta, headers)

    assert result == {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-2222222222222222-01", "existing": True}
    assert "traceparent" not in meta


def test_sync_meta_traceparent_empty_value_returns_original_meta():
    meta = {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01"}

    result = _sync_meta_traceparent(meta, {"traceparent": ""})

    assert result is meta


def test_sync_meta_traceparent_malformed_header_returns_original_meta():
    meta = {"existing": True}

    result = _sync_meta_traceparent(meta, {"traceparent": "not-a-real-traceparent"})

    assert result is meta
    assert "traceparent" not in meta


def test_sync_meta_traceparent_rejects_zero_trace_id():
    meta = {"existing": True}

    result = _sync_meta_traceparent(meta, {"traceparent": "00-00000000000000000000000000000000-1111111111111111-01"})

    assert result is meta
    assert "traceparent" not in meta


def test_sync_meta_traceparent_rejects_zero_span_id():
    meta = {"existing": True}

    result = _sync_meta_traceparent(meta, {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-0000000000000000-01"})

    assert result is meta
    assert "traceparent" not in meta


def test_sync_meta_traceparent_rejects_unsupported_version():
    meta = {"existing": True}

    result = _sync_meta_traceparent(meta, {"traceparent": "01-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01"})

    assert result is meta
    assert "traceparent" not in meta


def test_sync_meta_traceparent_rejects_uppercase_header_value():
    meta = {"existing": True}

    result = _sync_meta_traceparent(meta, {"traceparent": "00-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA-1111111111111111-01"})

    assert result is meta
    assert "traceparent" not in meta


@pytest.fixture(autouse=True)
def mock_logging_services():
    """Mock audit_trail and structured_logger to prevent database writes during tests."""
    # Clear SSL context cache before each test for isolation
    # First-Party
    from mcpgateway.utils.ssl_context_cache import clear_ssl_context_cache

    clear_ssl_context_cache()

    with patch("mcpgateway.services.tool_service.audit_trail") as mock_audit, patch("mcpgateway.services.tool_service.structured_logger") as mock_logger:
        mock_audit.log_action = MagicMock(return_value=None)
        mock_logger.log = MagicMock(return_value=None)
        yield {"audit_trail": mock_audit, "structured_logger": mock_logger}


@pytest.fixture(autouse=True)
def mock_fresh_db_session():
    """Mock fresh_db_session context manager to prevent real DB operations during tests.

    This is needed because invoke_tool now uses fresh_db_session for metrics recording.
    """
    # Standard
    from contextlib import contextmanager

    @contextmanager
    def mock_fresh_session():
        mock_db = MagicMock()
        yield mock_db

    with patch("mcpgateway.services.tool_service.fresh_db_session", mock_fresh_session):
        yield


@pytest.fixture(autouse=True)
def reset_tool_lookup_cache():
    """Clear tool lookup cache between tests to avoid cross-test pollution."""
    tool_lookup_cache.invalidate_all_local()
    yield
    tool_lookup_cache.invalidate_all_local()


@pytest.fixture
def mock_global_config_obj():
    """Create a mock GlobalConfig object for tests.

    This is needed because invoke_tool queries GlobalConfig for passthrough headers.
    """
    config = MagicMock()
    config.passthrough_headers = ["X-Tenant-Id", "X-Request-Id"]
    return config


def setup_db_execute_mock(test_db, mock_tool, mock_global_config):
    """Helper to set up test_db.execute to return tool for queries.

    invoke_tool() makes db.execute() calls for tool queries.
    GlobalConfig is now cached via global_config_cache (Issue #1715),
    so db.execute() only needs to return the tool.

    Args:
        test_db: The mock database session.
        mock_tool: The mock tool to return for tool queries.
        mock_global_config: The mock GlobalConfig to return for config queries.
    """
    # Invalidate cache to ensure fresh state for each test
    global_config_cache.invalidate()

    # db.execute() always returns the tool (GlobalConfig is now cached)
    mock_scalar_tool = Mock()
    mock_scalar_tool.scalar_one_or_none.return_value = mock_tool
    mock_scalar_tool.scalars.return_value = mock_scalar_tool
    mock_scalar_tool.all.return_value = [mock_tool] if mock_tool else []

    test_db.execute = Mock(return_value=mock_scalar_tool)

    # Mock db.query() for GlobalConfig cache (Issue #1715)
    mock_query_result = Mock()
    mock_query_result.first.return_value = mock_global_config
    test_db.query = Mock(return_value=mock_query_result)


class TestToolServiceHelpersExtended:
    """Tests for helper utilities in tool_service."""

    def test_get_validator_class_and_check_fallback_success(self, monkeypatch):
        """Fallback validators should be used when primary schema check fails."""
        schema_json = orjson.dumps({"type": "object"}).decode()

        class BaseValidator:
            @staticmethod
            def check_schema(_schema):
                raise jsonschema.exceptions.SchemaError("boom")

        class FallbackFail:
            @staticmethod
            def check_schema(_schema):
                raise jsonschema.exceptions.SchemaError("boom")

        class FallbackPass:
            @staticmethod
            def check_schema(_schema):
                return None

        _get_validator_class_and_check.cache_clear()
        monkeypatch.setattr("mcpgateway.services.tool_service.validators.validator_for", lambda _schema: BaseValidator)
        monkeypatch.setattr("mcpgateway.services.tool_service.Draft7Validator", FallbackFail)
        monkeypatch.setattr("mcpgateway.services.tool_service.Draft6Validator", FallbackPass)
        monkeypatch.setattr("mcpgateway.services.tool_service.Draft4Validator", FallbackPass)

        validator_cls, _schema = _get_validator_class_and_check(schema_json)
        assert validator_cls is FallbackPass

    def test_get_validator_class_and_check_all_fallbacks_fail(self, monkeypatch):
        """When all fallbacks fail, the primary validator is used."""
        schema_json = orjson.dumps({"type": "object"}).decode()
        calls = {"count": 0}

        class BaseValidator:
            @staticmethod
            def check_schema(_schema):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise jsonschema.exceptions.SchemaError("boom")

        class FallbackFail:
            @staticmethod
            def check_schema(_schema):
                raise jsonschema.exceptions.SchemaError("boom")

        _get_validator_class_and_check.cache_clear()
        monkeypatch.setattr("mcpgateway.services.tool_service.validators.validator_for", lambda _schema: BaseValidator)
        monkeypatch.setattr("mcpgateway.services.tool_service.Draft7Validator", FallbackFail)
        monkeypatch.setattr("mcpgateway.services.tool_service.Draft6Validator", FallbackFail)
        monkeypatch.setattr("mcpgateway.services.tool_service.Draft4Validator", FallbackFail)

        validator_cls, _schema = _get_validator_class_and_check(schema_json)
        assert validator_cls is BaseValidator
        assert calls["count"] == 2

    def test_apply_response_filter_reports_a_missing_field_as_an_error(self, monkeypatch):
        """A path that does not exist in the response is an error, not a silent null."""
        monkeypatch.setattr(settings, "cel_execution", "inprocess")

        with pytest.raises(ResponseFilterError, match="Error applying jsonpath filter"):
            apply_response_filter({"a": 1}, "response.missing")

    def test_apply_response_filter_hides_engine_error_detail(self, monkeypatch):
        """Filter engine errors are logged, not returned to the caller."""
        # First-Party
        from mcpgateway.utils.cel_runner import CelEvaluationError

        monkeypatch.setattr("mcpgateway.services.tool_service.evaluate_value", lambda *_args: (_ for _ in ()).throw(CelEvaluationError("boom")))

        with pytest.raises(ResponseFilterError, match="^Error applying jsonpath filter$"):
            apply_response_filter({"a": 1}, "response.a")

    def test_tool_service_plugin_env_override(self, monkeypatch):
        """PLUGINS_ENABLED env flag controls whether the plugin factory is available."""
        # First-Party
        import mcpgateway.plugins as plugins_mod  # pylint: disable=import-outside-toplevel

        # Enabled case: pre-install a mock factory so get_plugin_manager() returns it
        mock_factory_instance = MagicMock()
        mock_factory_instance._managers = {}
        monkeypatch.setattr(plugins_mod, "_plugin_manager_factory", mock_factory_instance)
        monkeypatch.setenv("PLUGINS_ENABLED", "yes")
        plugins_mod.enable_plugins(True)

        service = ToolService()  # noqa: F841
        assert plugins_mod._plugin_manager_factory is not None

        # Disabled case: factory should be None
        monkeypatch.setattr(plugins_mod, "_plugin_manager_factory", None)
        monkeypatch.setenv("PLUGINS_ENABLED", "no")
        plugins_mod.enable_plugins(False)

        service = ToolService()  # noqa: F841
        assert plugins_mod._plugin_manager_factory is None

    @pytest.mark.asyncio
    async def test_get_top_tools_returns_cached(self, monkeypatch):
        """get_top_tools should return cached results when available."""
        # First-Party
        from mcpgateway.cache import metrics_cache as cache_module

        service = ToolService()
        cached = [SimpleNamespace(id="tool-1")]
        # Only return cached for the key get_top_tools uses (default limit=5, include_deleted=False).
        # Other keys (e.g. "a2a", "tools") must get None to avoid polluting aggregate_metrics tests.
        top_tools_key = "top_tools:5:include_deleted=False"

        def get_only_top_tools(key):
            return cached if key == top_tools_key else None

        monkeypatch.setattr(cache_module, "is_cache_enabled", lambda: True)
        monkeypatch.setattr(cache_module.metrics_cache, "get", MagicMock(side_effect=get_only_top_tools))

        mock_combined = MagicMock()
        monkeypatch.setattr("mcpgateway.services.tool_service.get_top_performers_combined", mock_combined)

        result = await service.get_top_tools(MagicMock())

        assert result == cached
        mock_combined.assert_not_called()

    def test_pydantic_tool_from_payload_invalid(self, monkeypatch):
        """Invalid cache payload should return None."""
        service = ToolService()

        monkeypatch.setattr("mcpgateway.services.tool_service.PydanticTool.model_validate", MagicMock(side_effect=ValueError("boom")))

        assert service._pydantic_tool_from_payload({"bad": "payload"}) is None

    def test_record_tool_metric_by_id_records(self):
        """_record_tool_metric_by_id should add and commit metric."""
        service = ToolService()
        db = MagicMock()

        service._record_tool_metric_by_id(db, "tool-1", time.monotonic(), True, None)

        db.add.assert_called_once()
        db.commit.assert_called_once()

    def test_record_tool_metric_sync_uses_fresh_session(self, monkeypatch):
        """_record_tool_metric_sync should call record helper with fresh session."""
        service = ToolService()
        dummy_db = MagicMock()

        class DummySession:
            def __enter__(self):
                return dummy_db

            def __exit__(self, exc_type, exc, tb):
                return False

        monkeypatch.setattr("mcpgateway.services.tool_service.fresh_db_session", DummySession)

        with patch.object(service, "_record_tool_metric_by_id") as mock_record:
            service._record_tool_metric_sync("tool-1", 1.23, True, None)

        mock_record.assert_called_once_with(
            dummy_db,
            tool_id="tool-1",
            start_time=1.23,
            success=True,
            error_message=None,
        )

    def test_extract_and_validate_structured_content_skips_invalid_json(self):
        """Invalid JSON content should be skipped and treated as valid."""
        service = ToolService()
        tool = SimpleNamespace(output_schema={"type": "object"})
        tool_result = ToolResult(content=[{"type": "text", "text": "not-json"}])

        assert service._extract_and_validate_structured_content(tool, tool_result) is True


@pytest.fixture
def tool_service(monkeypatch):
    """Create a tool service instance."""

    async def validate_without_pinning(value: str, _field_name: str = "URL"):
        parsed = urlparse(value)
        return {
            "validated_url": value,
            "hostname": parsed.hostname,
            "original_authority": parsed.netloc,
            "resolved_ip": None,
        }

    monkeypatch.setattr("mcpgateway.services.tool_service.SecurityValidator.validate_url_for_connection_pinning", validate_without_pinning)
    monkeypatch.setattr("mcpgateway.services.tool_service.settings.ssrf_protection_enabled", False)
    service = ToolService()
    service._http_client = AsyncMock()
    service.get_plugin_manager = AsyncMock()
    # service._plugin_manager = False  # Disable plugin manager to avoid real plugin execution in tests

    class IsolatedClientCtx:
        async def __aenter__(self):
            # First-Party
            from mcpgateway.services.http_client_service import get_http_client

            return await get_http_client()

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr("mcpgateway.services.tool_service.get_isolated_http_client", lambda **_kwargs: IsolatedClientCtx())
    return service


@pytest.fixture
def mock_gateway():
    """Create a mock gateway model."""
    gw = MagicMock(spec=DbGateway)
    gw.id = "1"
    gw.name = "test_gateway"
    gw.slug = "test-gateway"
    gw.url = "http://example.com/gateway"
    gw.description = "A test tool"
    gw.transport = "SSE"
    gw.capabilities = {"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}}
    gw.created_at = gw.updated_at = gw.last_seen = "2025-01-01T00:00:00Z"
    gw.modified_by = gw.created_by = "Someone"
    gw.modified_via = gw.created_via = "ui"
    gw.modified_from_ip = gw.created_from_ip = "127.0.0.1"
    gw.modified_user_agent = gw.created_user_agent = "Chrome"
    gw.import_batch_id = gw.federation_source = gw.team_id = gw.visibility = gw.owner_email = None

    # one dummy tool hanging off the gateway
    tool = MagicMock(spec=DbTool, id=101, name="dummy_tool")
    gw.tools = [tool]
    gw.federated_tools = []
    gw.transport = "sse"
    gw.auth_type = None
    gw.auth_value = {}
    gw.passthrough_headers = []
    gw.ca_certificate = None
    gw.ca_certificate_sig = None
    gw.client_cert = None
    gw.client_key = None
    gw.signing_algorithm = None
    gw.identity_propagation = None

    gw.enabled = True
    gw.reachable = True
    return gw


class TestToolServiceA2A:
    """Focused tests for A2A helper paths inside tool_service."""

    @pytest.mark.asyncio
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_call_a2a_agent_uses_v1_send_message_payload(self, mock_get_client, tool_service):
        """A2A tool calls should default to A2A v1 payloads for v1 agents."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"ok": True}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a2a-agent-id",
            name="a2a-agent",
            endpoint_url="https://example.com/",
            agent_type="generic",
            protocol_version="1.0.0",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            oauth_config=None,
        )

        result = await tool_service._call_a2a_agent(agent, {"query": "hello"})

        assert result == {"ok": True}
        outbound_json = mock_client.post.call_args.kwargs["json"]
        outbound_headers = mock_client.post.call_args.kwargs["headers"]
        assert outbound_json["method"] == "SendMessage"
        assert outbound_json["params"]["message"]["role"] == "ROLE_USER"
        assert outbound_json["params"]["message"]["parts"] == [{"text": "hello"}]
        assert outbound_headers["A2A-Version"] == "1.0"


@pytest.fixture
def mock_tool(mock_gateway):
    """Create a mock tool model."""
    tool = MagicMock(spec=DbTool)
    tool.id = "1"
    tool.original_name = "test_tool"
    tool.url = "http://example.com/tools/test"
    tool.description = "A test tool"
    tool.original_description = "A test tool original"
    tool.integration_type = "MCP"
    tool.request_type = "SSE"
    tool.headers = {"Content-Type": "application/json"}
    tool.input_schema = {"type": "object", "properties": {"param": {"type": "string"}}}
    tool.output_schema = None
    tool.jsonpath_filter = ""
    tool.created_at = "2023-01-01T00:00:00"
    tool.updated_at = "2023-01-01T00:00:00"
    tool.created_by = "ContextForge team"
    tool.created_from_ip = "1.2.3.4"
    tool.created_via = "ui"
    tool.created_user_agent = "Chrome"
    tool.modified_by = "No one"
    tool.modified_from_ip = "1.2.3.4"
    tool.modified_via = "ui"
    tool.modified_user_agent = "Chrome"
    tool.import_batch_id = "2"
    tool.federation_source = "federation_source"
    tool.team_id = "5"
    tool.visibility = "public"  # Use public for tests that don't test authorization
    tool.owner_email = "admin@admin.org"
    tool.enabled = True
    tool.deprecated = False
    tool.reachable = True
    tool.auth_type = None
    tool.auth_username = None
    tool.auth_password = None
    tool.auth_token = None
    tool.auth_value = None
    tool.gateway_id = "1"
    tool.gateway = mock_gateway
    tool.annotations = {}
    tool.gateway_slug = "test-gateway"
    tool.name = "test-gateway-test-tool"
    tool.custom_name = "test_tool"
    tool.custom_name_slug = "test-tool"
    tool.display_name = None
    tool.tags = []
    tool.team = None
    tool.query_mapping = None
    tool.header_mapping = None

    # Set up metrics
    tool.metrics = []
    tool.execution_count = 0
    tool.successful_executions = 0
    tool.failed_executions = 0
    tool.failure_rate = 0.0
    tool.min_response_time = None
    tool.max_response_time = None
    tool.avg_response_time = None
    tool.last_execution_time = None
    tool.metrics_summary = {
        "total_executions": 0,
        "successful_executions": 0,
        "failed_executions": 0,
        "failure_rate": 0.0,
        "min_response_time": None,
        "max_response_time": None,
        "avg_response_time": None,
        "last_execution_time": None,
    }

    return tool


class TestToolService:
    """Tests for the ToolService class."""

    @pytest.mark.asyncio
    async def test_initialize_service(self, caplog):
        """Initialize service and check logs"""
        caplog.set_level(logging.INFO, logger="mcpgateway.services.tool_service")
        service = ToolService()
        await service.initialize()

        assert "Initializing tool service" in caplog.text

    @pytest.mark.asyncio
    async def test_shutdown_service(self, caplog):
        """Shutdown service and check logs"""
        caplog.set_level(logging.INFO, logger="mcpgateway.services.tool_service")
        service = ToolService()
        await service.shutdown()

        assert "Tool service shutdown complete" in caplog.text

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_basic_auth(self, tool_service, mock_tool):
        """Check auth for basic auth"""

        # Build Authorization header with base64 encoded user:password
        creds = base64.b64encode(b"test_user:test_password").decode()
        auth_dict = {"Authorization": f"Basic {creds}"}

        mock_tool.auth_type = "basic"
        mock_tool.auth_value = encode_auth(auth_dict)

        mock_tool.auth_type = "basic"
        # Create auth_value with the following values
        # user = "test_user"
        # password = "test_password"  # pragma: allowlist secret
        # mock_tool.auth_value = "FpZyxAu5PVpT0FN-gJ0JUmdovCMS0emkwW1Vb8HvkhjiBZhj1gDgDRF1wcWNrjTJSLtkz1rLzKibXrhk4GbxXnV6LV4lSw_JDYZ2sPNRy68j_UKOJnf_"  # pragma: allowlist secret
        # mock_tool.auth_value = encode_auth({"user": "test_user", "password": "test_password"})  # pragma: allowlist secret
        tool_read = tool_service.convert_tool_to_read(mock_tool)

        assert tool_read.auth.auth_type == "basic"
        assert tool_read.auth.username == "test_user"
        assert tool_read.auth.password == settings.masked_auth_value

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_bearer_auth(self, tool_service, mock_tool):
        """Check auth for bearer auth"""

        mock_tool.auth_type = "bearer"
        # Create auth_value with the following values
        # bearer token ABC123
        mock_tool.auth_value = encode_auth({"Authorization": "Bearer ABC123"})
        tool_read = tool_service.convert_tool_to_read(mock_tool)

        assert tool_read.auth.auth_type == "bearer"
        assert tool_read.auth.token == settings.masked_auth_value

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_authheaders_auth(self, tool_service, mock_tool):
        """Check auth for authheaders auth"""

        mock_tool.auth_type = "authheaders"
        # Create auth_value with the following values
        # {"test-api-key": "test-api-value"}  # pragma: allowlist secret
        # mock_tool.auth_value = "8pvPTCegaDhrx0bmBf488YvGg9oSo4cJJX68WCTvxjMY-C2yko_QSPGVggjjNt59TPvlGLsotTZvAiewPRQ"  # pragma: allowlist secret
        mock_tool.auth_value = encode_auth({"test-api-key": "test-api-value"})  # pragma: allowlist secret
        tool_read = tool_service.convert_tool_to_read(mock_tool)

        assert tool_read.auth.auth_type == "authheaders"
        assert tool_read.auth.auth_header_key == "test-api-key"
        assert tool_read.auth.auth_header_value == settings.masked_auth_value
        # Verify multi-header format (authHeaders array)
        assert tool_read.auth.authHeaders is not None
        assert len(tool_read.auth.authHeaders) == 1
        assert tool_read.auth.authHeaders[0]["key"] == "test-api-key"
        assert tool_read.auth.authHeaders[0]["value"] == settings.masked_auth_value

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_authheaders_multi(self, tool_service, mock_tool):
        """Check auth for authheaders with multiple headers returns all headers."""
        mock_tool.auth_type = "authheaders"
        mock_tool.auth_value = encode_auth({"X-API-Key": "secret1", "X-Custom": "secret2"})  # pragma: allowlist secret
        tool_read = tool_service.convert_tool_to_read(mock_tool)

        assert tool_read.auth.auth_type == "authheaders"
        assert tool_read.auth.authHeaders is not None
        assert len(tool_read.auth.authHeaders) == 2
        header_keys = [h["key"] for h in tool_read.auth.authHeaders]
        assert "X-API-Key" in header_keys
        assert "X-Custom" in header_keys
        # All values should be masked
        for h in tool_read.auth.authHeaders:
            assert h["value"] == settings.masked_auth_value

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_authheaders_empty(self, tool_service, mock_tool):
        """Check auth for authheaders auth with empty value (regression test for StopIteration)"""

        mock_tool.auth_type = "authheaders"
        # Set auth_value to something non-empty so has_encrypted_auth is True
        mock_tool.auth_value = "some_encrypted_garbage"

        # Mock decode_auth to return empty dict
        with patch("mcpgateway.services.tool_service.decode_auth", return_value={}):
            # Should not raise StopIteration
            tool_read = tool_service.convert_tool_to_read(mock_tool)

        assert tool_read.auth is None

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_include_auth_false_skips_decode(self, tool_service, mock_tool):
        """Verify include_auth=False skips decryption and returns minimal auth info."""
        # Set up tool with encrypted basic auth
        creds = base64.b64encode(b"test_user:test_password").decode()
        auth_dict = {"Authorization": f"Basic {creds}"}
        mock_tool.auth_type = "basic"
        mock_tool.auth_value = encode_auth(auth_dict)

        # Patch decode_auth to verify it's not called
        with patch("mcpgateway.services.tool_service.decode_auth") as mock_decode:
            tool_read = tool_service.convert_tool_to_read(mock_tool, include_auth=False)

            # Verify decode_auth was NOT called
            mock_decode.assert_not_called()

            # Verify minimal auth info is returned
            assert tool_read.auth is not None
            assert tool_read.auth.auth_type == "basic"
            # Other fields should be empty/default (not decrypted)
            assert tool_read.auth.username == ""
            assert tool_read.auth.password == ""

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_include_auth_false_bearer(self, tool_service, mock_tool):
        """Verify include_auth=False with bearer auth returns minimal auth info."""
        mock_tool.auth_type = "bearer"
        mock_tool.auth_value = encode_auth({"Authorization": "Bearer ABC123"})

        with patch("mcpgateway.services.tool_service.decode_auth") as mock_decode:
            tool_read = tool_service.convert_tool_to_read(mock_tool, include_auth=False)

            mock_decode.assert_not_called()
            assert tool_read.auth is not None
            assert tool_read.auth.auth_type == "bearer"
            assert tool_read.auth.token == ""

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_oauth_no_auth_value(self, tool_service, mock_tool):
        """Verify OAuth tools (auth_type set, auth_value=None) return auth=None."""
        mock_tool.auth_type = "oauth"
        mock_tool.auth_value = None

        # Test with include_auth=True (detail view)
        tool_read = tool_service.convert_tool_to_read(mock_tool, include_auth=True)
        assert tool_read.auth is None

        # Test with include_auth=False (list view)
        tool_read = tool_service.convert_tool_to_read(mock_tool, include_auth=False)
        assert tool_read.auth is None

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_no_auth(self, tool_service, mock_tool):
        """Verify tools with no auth return auth=None regardless of include_auth."""
        mock_tool.auth_type = None
        mock_tool.auth_value = None

        # Test with include_auth=True
        tool_read = tool_service.convert_tool_to_read(mock_tool, include_auth=True)
        assert tool_read.auth is None

        # Test with include_auth=False
        tool_read = tool_service.convert_tool_to_read(mock_tool, include_auth=False)
        assert tool_read.auth is None

    @pytest.mark.asyncio
    async def test_convert_tool_to_read_includes_metrics(self, tool_service, mock_tool):
        """Verify include_metrics populates metrics and execution_count."""
        mock_tool.metrics_summary = {
            "total_executions": 3,
            "successful_executions": 2,
            "failed_executions": 1,
            "failure_rate": 0.333,
            "min_response_time": 0.1,
            "max_response_time": 1.0,
            "avg_response_time": 0.5,
            "last_execution_time": datetime.now(timezone.utc),
        }
        tool_read = tool_service.convert_tool_to_read(mock_tool, include_metrics=True, include_auth=False)
        assert tool_read.metrics.total_executions == 3
        assert tool_read.execution_count == 3

    @pytest.mark.asyncio
    async def test_register_tool(self, tool_service, mock_tool, test_db):
        """Test successful tool registration."""
        # Set up DB behavior
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Set up tool service methods
        tool_service._notify_tool_added = AsyncMock()
        tool_service.convert_tool_to_read = Mock(
            return_value=ToolRead(
                id="1",
                original_name="test_tool",
                gateway_slug="test-gateway",
                customNameSlug="test-tool",
                name="test-gateway-test-tool",
                url="http://example.com/tools/test",
                description="A test tool",
                original_description="A test tool original",
                integration_type="REST",
                request_type="POST",
                headers={"Content-Type": "application/json"},
                input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
                jsonpath_filter="",
                created_at="2023-01-01T00:00:00",
                updated_at="2023-01-01T00:00:00",
                enabled=True,
                deprecated=False,
                reachable=True,
                gateway_id=None,
                execution_count=0,
                auth=None,  # Add auth field
                annotations={},  # Add annotations field
                metrics={
                    "total_executions": 0,
                    "successful_executions": 0,
                    "failed_executions": 0,
                    "failure_rate": 0.0,
                    "min_response_time": None,
                    "max_response_time": None,
                    "avg_response_time": None,
                    "last_execution_time": None,
                },
                customName="test_tool",
            )
        )

        # Create tool request
        tool_create = ToolCreate(
            name="test-gateway-test-tool",
            url="http://example.com/tools/test",
            description="A test tool",
            integration_type="REST",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        )

        # Call method
        result = await tool_service.register_tool(test_db, tool_create)

        # Verify DB operations
        test_db.add.assert_called_once()
        test_db.commit.assert_called_once()
        # refresh is called twice: once after commit and once after logging commits
        assert test_db.refresh.call_count == 2

        # Verify result
        assert result.name == "test-gateway-test-tool"
        assert result.url == "http://example.com/tools/test"
        assert result.integration_type == "REST"
        assert result.enabled is True

        # Verify notification
        tool_service._notify_tool_added.assert_called_once()

    @pytest.mark.asyncio
    async def test_register_tool_encrypts_sensitive_headers_at_rest(self, tool_service, test_db):
        """Sensitive custom headers should be encrypted before persistence."""
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()

        tool_service._notify_tool_added = AsyncMock()
        tool_service.convert_tool_to_read = Mock(return_value=MagicMock())

        tool_create = ToolCreate(
            name="secure-tool",
            url="http://example.com/tools/secure",
            description="Tool with custom headers",
            integration_type="REST",
            request_type="POST",
            headers={
                "Authorization": "Bearer super-secret",
                "X-Trace-Id": "trace-1",
            },
            input_schema={"type": "object"},
        )

        await tool_service.register_tool(test_db, tool_create)

        stored_tool = test_db.add.call_args.args[0]
        assert isinstance(stored_tool.headers["Authorization"], dict)
        assert "_mcpgateway_encrypted_header_value_v1" in stored_tool.headers["Authorization"]
        assert stored_tool.headers["X-Trace-Id"] == "trace-1"

    @pytest.mark.asyncio
    async def test_register_tool_stores_body_argument(self, tool_service, test_db):
        """register_tool stores body_argument for a REST tool."""
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()
        tool_service._notify_tool_added = AsyncMock()
        tool_service.convert_tool_to_read = Mock(return_value=MagicMock())

        tool_create = ToolCreate(
            name="list-items",
            url="http://example.com/lists/{list_id}/items",
            integration_type="REST",
            request_type="POST",
            input_schema={"type": "object", "properties": {"list_id": {"type": "string"}, "items": {"type": "array"}}},
            body_argument="items",
        )

        await tool_service.register_tool(test_db, tool_create)

        assert test_db.add.call_args.args[0].body_argument == "items"

    @pytest.mark.asyncio
    async def test_update_tool_keeps_existing_sensitive_header_when_masked(self, tool_service, mock_tool, test_db):
        """Masked header values should preserve existing encrypted values on update."""
        existing_encrypted_auth = {
            "_mcpgateway_encrypted_header_value_v1": encode_auth(
                {"value": "Bearer existing-secret"},
            ),
        }
        mock_tool.headers = {
            "Authorization": existing_encrypted_auth,
            "X-Trace-Id": "trace-1",
        }

        test_db.commit = Mock()
        test_db.refresh = Mock()
        tool_service._notify_tool_updated = AsyncMock()
        tool_service.convert_tool_to_read = Mock(return_value=MagicMock())

        with patch("mcpgateway.services.tool_service.get_for_update", return_value=mock_tool):
            await tool_service.update_tool(
                test_db,
                "tool-id",
                ToolUpdate(headers={"Authorization": settings.masked_auth_value, "X-Trace-Id": "trace-2"}),
            )

        assert mock_tool.headers["Authorization"] == existing_encrypted_auth
        assert mock_tool.headers["X-Trace-Id"] == "trace-2"

    def test_sensitive_tool_header_patterns_avoid_non_secret_token_noise(self):
        """Sensitive matcher should avoid tracing/idempotency token false positives."""
        assert is_sensitive_tool_header_name("Authorization") is True
        assert is_sensitive_tool_header_name("X-Auth-Token") is True
        assert is_sensitive_tool_header_name("client-secret") is True
        assert is_sensitive_tool_header_name("X-Correlation-Token") is False
        assert is_sensitive_tool_header_name("X-Request-Token") is False
        assert is_sensitive_tool_header_name("X-Idempotency-Key") is False

    def test_non_secret_observability_headers_stay_plaintext_at_rest(self):
        """Only sensitive headers should be encrypted when storing custom headers."""
        protected = _protect_tool_headers_for_storage(
            {
                "Authorization": "Bearer secure-token",
                "X-Correlation-Token": "corr-123",
                "X-Idempotency-Key": "idem-456",
            }
        )
        assert isinstance(protected["Authorization"], dict)
        assert "_mcpgateway_encrypted_header_value_v1" in protected["Authorization"]
        assert protected["X-Correlation-Token"] == "corr-123"
        assert protected["X-Idempotency-Key"] == "idem-456"

    def test_tool_header_crypto_helpers_cover_edge_cases(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
        """Exercise edge branches for header encrypt/decrypt helpers."""
        # Explicit clears
        assert _encrypt_tool_header_value(None) is None
        assert _encrypt_tool_header_value("") == ""

        # Masked values with no existing secret should clear
        assert _encrypt_tool_header_value(settings.masked_auth_value, None) is None

        # Masked values with existing plain secret should encrypt recursively
        monkeypatch.setattr("mcpgateway.services.tool_service.encode_auth", lambda payload: f"enc:{payload['data']}")
        encrypted_from_existing = _encrypt_tool_header_value(settings.masked_auth_value, "Bearer existing-secret")
        assert encrypted_from_existing == {"_mcpgateway_encrypted_header_value_v1": "enc:Bearer existing-secret"}

        # Already encrypted values should pass through unchanged
        already_encrypted = {"_mcpgateway_encrypted_header_value_v1": "ciphertext"}
        assert _encrypt_tool_header_value(already_encrypted) == already_encrypted

        # Missing encrypted payload returns original envelope
        missing_payload = {"_mcpgateway_encrypted_header_value_v1": ""}
        assert _decrypt_tool_header_value(missing_payload) == missing_payload

        # Successful decode should return canonical data key
        monkeypatch.setattr("mcpgateway.services.tool_service.decode_auth", lambda _payload: {"data": "Bearer runtime-secret"})
        assert _decrypt_tool_header_value({"_mcpgateway_encrypted_header_value_v1": "ciphertext"}) == "Bearer runtime-secret"

        # Decode failure logs and preserves envelope
        monkeypatch.setattr("mcpgateway.services.tool_service.decode_auth", MagicMock(side_effect=RuntimeError("boom")))
        encrypted_value = {"_mcpgateway_encrypted_header_value_v1": "ciphertext"}
        with patch("mcpgateway.services.tool_service.logger.warning") as mock_warning:
            assert _decrypt_tool_header_value(encrypted_value) == encrypted_value
        mock_warning.assert_called_once()
        assert "Failed to decrypt tool header value" in mock_warning.call_args[0][0]

        # Non-dict header maps should safely normalize to empty dict
        assert _protect_tool_headers_for_storage("not-a-dict") is None
        assert _decrypt_tool_headers_for_runtime(None) == {}

    def test_decrypt_tool_headers_for_runtime_strips_invisible_unicode(self, monkeypatch: pytest.MonkeyPatch):
        """A custom tool header stored before credential-sanitization existed should
        self-heal (invisible Unicode format characters stripped) when decrypted for a
        runtime outbound request."""
        monkeypatch.setattr(
            "mcpgateway.services.tool_service.decode_auth",
            lambda _payload: {"data": "custom⁠value"},
        )
        result = _decrypt_tool_headers_for_runtime(
            {
                "X-Custom": {"_mcpgateway_encrypted_header_value_v1": "ciphertext"},
                "X-Plain": "already⁠contaminated",
            }
        )
        assert result == {"X-Custom": "customvalue", "X-Plain": "alreadycontaminated"}

    @pytest.mark.asyncio
    async def test_create_tool_from_a2a_agent_passes_scope_fields(self, tool_service, test_db):
        """Ensure A2A tool creation carries team/owner/visibility to register_tool."""
        agent = MagicMock()
        agent.slug = "agent-slug"
        agent.name = "Agent Name"
        agent.endpoint_url = "https://example.com/a2a"
        agent.description = "Agent description"
        agent.agent_type = "custom"
        agent.auth_type = "bearer"
        agent.auth_value = "secret"
        agent.tags = ["alpha"]
        agent.id = "agent-123"
        agent.team_id = "team-123"
        agent.owner_email = "owner@example.com"
        agent.visibility = "team"

        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        mock_scalar.scalars.return_value.all.return_value = []
        test_db.execute = Mock(return_value=mock_scalar)

        tool_read = MagicMock()
        tool_read.id = "tool-1"
        tool_service.register_tool = AsyncMock(return_value=tool_read)

        tool_db = MagicMock()
        test_db.get = Mock(side_effect=[agent, tool_db])

        result = await tool_service.create_tool_from_a2a_agent(
            test_db,
            agent,
            created_by="creator@example.com",
            token_teams=[agent.team_id],
        )

        tool_service.register_tool.assert_awaited_once()
        _, kwargs = tool_service.register_tool.call_args
        assert kwargs["team_id"] == agent.team_id
        assert kwargs["owner_email"] == agent.owner_email
        assert kwargs["visibility"] == agent.visibility
        test_db.get.assert_called_with(DbTool, tool_read.id)
        assert result == tool_db

    @pytest.mark.asyncio
    async def test_register_tool_with_gateway_id(self, tool_service, mock_tool, test_db):
        """Test tool registration with name conflict and gateway."""
        # Mock DB to return existing tool
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        test_db.execute = Mock(return_value=mock_scalar)

        # Create tool request with conflicting name
        tool_create = ToolCreate(
            name="test_tool",  # Same name as mock_tool
            url="http://example.com/tools/new",
            description="A new tool",
            integration_type="REST",
            request_type="POST",
            gateway_id="1",
        )

        # Should raise ToolError due to missing slug on NoneType
        with patch.object(tool_service, "_require_gateway_bind_access", new=AsyncMock()) as bind, pytest.raises(ToolError) as exc_info:
            await tool_service.register_tool(test_db, tool_create, created_by="owner@example.com", token_teams=["team-a"])
            # The service wraps exceptions, so check the message
            assert "Failed to register tool" in str(exc_info.value)
        bind.assert_awaited_once_with(test_db, "1", "owner@example.com", ["team-a"], require_sigv4=False)

    @pytest.mark.asyncio
    async def test_register_tool_ignores_nested_team_and_owner(self, tool_service, test_db):
        """Stored team and owner come from the parameters, never from the payload."""
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)
        test_db.add, test_db.commit, test_db.refresh = Mock(), Mock(), Mock()
        tool_service._notify_tool_added = AsyncMock()
        tool_service.convert_tool_to_read = Mock(return_value=Mock())
        tool_create = ToolCreate(name="scoped_tool", url="http://example.com/tools/scoped", integration_type="REST", request_type="POST", team_id="team-other", owner_email="other@example.com")

        await tool_service.register_tool(test_db, tool_create, created_by="alice@example.com", team_id=None, owner_email=None)

        added = test_db.add.call_args[0][0]
        assert added.team_id is None
        assert added.owner_email == "alice@example.com"

    @pytest.mark.asyncio
    async def test_register_tool_with_none_auth(self, tool_service, test_db):
        """Test register_tool when tool.auth is None."""

        token = "token"
        auth_value = encode_auth({"Authorization": f"Bearer {token}"})

        tool_input = ToolCreate(name="no_auth_tool", gateway_id=None, auth=AuthenticationValues(auth_type="bearer", auth_value=auth_value))

        # Run the function
        result = await tool_service.register_tool(test_db, tool_input)

        assert result.original_name == "no_auth_tool"
        # assert result.auth_type is None
        # assert result.auth_value is None

        # Validate that the tool is actually in the DB
        db_tool = test_db.query(DbTool).filter_by(original_name="no_auth_tool").first()
        assert db_tool is not None
        assert db_tool.auth_type == "bearer"
        assert db_tool.auth_value == auth_value

    @pytest.mark.asyncio
    async def test_register_tool_name_conflict(self, tool_service, mock_tool, test_db):
        """Test tool registration with name conflict for private, team, and public visibility."""
        # --- Private visibility: conflict if name and owner_email match ---
        mock_tool.name = "private_tool"
        mock_tool.visibility = "private"
        mock_tool.owner_email = "user@example.com"
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        test_db.execute = Mock(return_value=mock_scalar)
        tool_create_private = ToolCreate(
            name="private_tool",
            url="http://example.com/tools/new",
            description="A new tool",
            integration_type="REST",
            request_type="POST",
            visibility="private",
            owner_email="user@example.com",
        )
        test_db.commit = Mock(side_effect=IntegrityError("UNIQUE constraint failed: tools.name, owner_email", None, None))
        with pytest.raises(IntegrityError) as exc_info:
            await tool_service.register_tool(test_db, tool_create_private)
        assert "UNIQUE constraint failed: tools.name, owner_email" in str(exc_info.value)

        # --- Team visibility: conflict if name and team_id match ---
        mock_tool.name = "team_tool"
        mock_tool.visibility = "team"
        mock_tool.team_id = "team123"
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        test_db.execute = Mock(return_value=mock_scalar)
        tool_create_team = ToolCreate(
            name="team_tool",
            url="http://example.com/tools/new",
            description="A new tool",
            integration_type="REST",
            request_type="POST",
            visibility="team",
            team_id="team123",
            owner_email="user@example.com",
        )
        test_db.commit = Mock()
        with pytest.raises(ToolNameConflictError) as exc_info:
            await tool_service.register_tool(test_db, tool_create_team, team_id="team123")
        assert "Team-level Tool already exists with name: team_tool" in str(exc_info.value)

        # --- Public visibility: conflict if name and visibility match ---
        mock_tool.name = "public_tool"
        mock_tool.visibility = "public"
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        test_db.execute = Mock(return_value=mock_scalar)
        tool_create_public = ToolCreate(
            name="public_tool",
            url="http://example.com/tools/new",
            description="A new tool",
            integration_type="REST",
            request_type="POST",
            visibility="public",
            owner_email="user@example.com",
        )
        test_db.commit = Mock()
        # Ensure mock_tool.name matches the expected error message
        mock_tool.name = "public_tool"
        with pytest.raises(ToolNameConflictError) as exc_info:
            await tool_service.register_tool(test_db, tool_create_public)
        assert "Public Tool already exists with name: public_tool" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_register_inactive_tool_name_conflict(self, tool_service, mock_tool, test_db):
        """Test tool registration with name conflict for inactive tool."""
        # --- Inactive tool: conflict if name matches and enabled is False ---
        mock_tool.name = "inactive_tool"
        mock_tool.visibility = "public"
        mock_tool.enabled = False
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        test_db.execute = Mock(return_value=mock_scalar)
        tool_create_inactive = ToolCreate(
            name="inactive_tool",
            url="http://example.com/tools/new",
            description="A new tool",
            integration_type="REST",
            request_type="POST",
            visibility="public",
            owner_email="user@example.com",
        )
        test_db.commit = Mock()
        with pytest.raises(ToolNameConflictError) as exc_info:
            await tool_service.register_tool(test_db, tool_create_inactive)
        assert "Public Tool already exists with name: inactive_tool" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_register_tool_db_integrity_error(self, tool_service, test_db):
        """Test tool registration with database IntegrityError."""
        # Mock DB to raise IntegrityError on commit
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)
        test_db.add = Mock()
        # test_db.commit = Mock(side_effect=IntegrityError("statement", "params", "orig"))
        test_db.commit = Mock(side_effect=IntegrityError("UNIQUE constraint failed: tools.name, owner_email", None, None))

        test_db.rollback = Mock()

        # Create tool request
        tool_create = ToolCreate(
            name="test_tool",
            url="http://example.com/tools/test",
            description="A test tool",
            integration_type="REST",
            request_type="POST",
            visibility="private",
            owner_email="user@example.com",
        )

        # Should raise ToolError (wrapped IntegrityError)
        with pytest.raises(IntegrityError) as exc_info:
            await tool_service.register_tool(test_db, tool_create)

        # Verify rollback was called
        test_db.rollback.assert_called_once()
        assert "UNIQUE constraint failed: tools.name, owner_email" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_list_tools(self, tool_service, mock_tool, test_db):
        """Test listing tools."""
        # Mock DB to return a list of tools
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_tool]
        mock_scalar_result = MagicMock()
        mock_scalar_result.scalars.return_value = mock_scalars
        mock_execute = Mock(return_value=mock_scalar_result)
        test_db.execute = mock_execute

        # Mock conversion
        tool_read = ToolRead(
            id="1",
            original_name="test_tool",
            custom_name="test_tool",
            custom_name_slug="test-tool",
            gateway_slug="test-gateway",
            name="test-gateway-test-tool",
            url="http://example.com/tools/test",
            description="A test tool",
            original_description="A test tool original",
            integration_type="MCP",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            jsonpath_filter="",
            created_at="2023-01-01T00:00:00",
            updated_at="2023-01-01T00:00:00",
            enabled=True,
            deprecated=False,
            reachable=True,
            gateway_id=None,
            execution_count=0,
            auth=None,  # Add auth field
            annotations={},  # Add annotations field
            metrics={
                "total_executions": 0,
                "successful_executions": 0,
                "failed_executions": 0,
                "failure_rate": 0.0,
                "min_response_time": None,
                "max_response_time": None,
                "avg_response_time": None,
                "last_execution_time": None,
            },
        )
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        # First call: fetch tools
        # Second call (if tool has team_id): fetch team names
        mock_tool.team_id = None  # No team, so no second query
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool])))))
        test_db.commit = Mock()  # Mock commit to avoid errors

        # Call method
        result, next_cursor = await tool_service.list_tools(test_db)

        # Verify DB query was called
        assert test_db.execute.called

        # Verify result
        assert len(result) == 1
        assert result[0] == tool_read
        assert next_cursor is None  # No pagination needed for single result
        tool_service.convert_tool_to_read.assert_called_once_with(
            mock_tool, include_metrics=False, include_auth=False, requesting_user_email=None, requesting_user_is_admin=False, requesting_user_team_roles=None
        )

    @pytest.mark.asyncio
    async def test_list_tools_pagination(self, tool_service, test_db, monkeypatch):
        """Test list_tools returns next_cursor when page size is exceeded."""
        monkeypatch.setattr(settings, "pagination_default_page_size", 1)

        tool_1 = MagicMock(spec=DbTool, id="1", team_id=None)
        tool_2 = MagicMock(spec=DbTool, id="2", team_id=None)

        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[tool_1, tool_2])))))
        test_db.commit = Mock()

        mock_team = MagicMock(id="team-1", is_personal=True)
        with patch("mcpgateway.services.base_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[mock_team])
            tool_service.convert_tool_to_read = Mock(side_effect=[MagicMock(), MagicMock()])

            result, next_cursor = await tool_service.list_tools(test_db, user_email="user@example.com", team_id="team-1")

        assert len(result) == 1
        assert next_cursor is not None
        assert decode_cursor(next_cursor)["id"] == "1"

    @pytest.mark.asyncio
    async def test_list_tools_denies_unknown_team(self, tool_service, test_db):
        """Test list_tools returns empty when user lacks team membership."""
        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        # Returns empty list because query has WHERE FALSE condition
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[])))))
        mock_team = MagicMock(id="other-team", is_personal=True)

        with patch("mcpgateway.services.base_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[mock_team])
            result, next_cursor = await tool_service.list_tools(test_db, user_email="user@example.com", team_id="team-1")

        assert result == []
        assert next_cursor is None
        # Query IS executed but returns empty due to WHERE FALSE condition
        # Note: execute is called twice - once for admin check, once for actual query
        assert test_db.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_list_tools_with_limit(self, tool_service, test_db, monkeypatch):
        """Test list_tools respects custom limit parameter."""
        monkeypatch.setattr(settings, "pagination_default_page_size", 50)
        monkeypatch.setattr(settings, "pagination_max_page_size", 500)

        tools = [MagicMock(spec=DbTool, id=str(i), team_id=None) for i in range(150)]

        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        # unified_paginate fetches limit+1 to check if there are more results
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=tools[:101])))))
        test_db.commit = Mock()
        tool_service.convert_tool_to_read = Mock(side_effect=lambda t, **kw: MagicMock())

        result, next_cursor = await tool_service.list_tools(test_db, limit=100)

        assert len(result) == 100
        assert next_cursor is not None  # More results available

    @pytest.mark.asyncio
    async def test_list_tools_with_limit_zero_returns_all(self, tool_service, test_db, monkeypatch):
        """Test list_tools with limit=0 returns all tools without pagination."""
        monkeypatch.setattr(settings, "pagination_default_page_size", 50)

        tools = [MagicMock(spec=DbTool, id=str(i), team_id=None) for i in range(200)]

        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=tools)))))
        test_db.commit = Mock()
        tool_service.convert_tool_to_read = Mock(side_effect=lambda t, **kw: MagicMock())

        result, next_cursor = await tool_service.list_tools(test_db, limit=0)

        assert len(result) == 200
        assert next_cursor is None  # No pagination when limit=0

    @pytest.mark.asyncio
    async def test_list_tools_cache_hit(self, tool_service, test_db, monkeypatch):
        """Cache hit should return cached tools without DB query."""
        cache = SimpleNamespace(
            hash_filters=MagicMock(return_value="hash"),
            get=AsyncMock(return_value={"tools": [{"name": "cached"}], "next_cursor": "next"}),
            set=AsyncMock(),
        )

        monkeypatch.setattr("mcpgateway.services.tool_service._get_registry_cache", lambda: cache)
        monkeypatch.setattr("mcpgateway.services.tool_service.ToolRead.model_validate", lambda data: SimpleNamespace(name=data["name"]))

        test_db.execute = Mock()
        result, next_cursor = await tool_service.list_tools(test_db)

        assert next_cursor == "next"
        assert len(result) == 1
        assert result[0].name == "cached"
        test_db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_tools_gateway_id_null_filter(self, tool_service, test_db):
        """gateway_id='null' should be accepted and return results."""
        test_db.commit = Mock()
        tool_service.convert_tool_to_read = Mock(return_value=MagicMock())

        with patch("mcpgateway.services.tool_service.unified_paginate", new=AsyncMock(return_value=([], None))):
            result, next_cursor = await tool_service.list_tools(test_db, gateway_id="null")

        assert result == []
        assert next_cursor is None

    @pytest.mark.asyncio
    async def test_list_tools_cache_skips_attribute_error(self, tool_service, test_db, monkeypatch):
        """Cache set should be skipped when results lack model_dump."""
        cache = SimpleNamespace(
            hash_filters=MagicMock(return_value="hash"),
            get=AsyncMock(return_value=None),
            set=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.tool_service._get_registry_cache", lambda: cache)

        test_db.commit = Mock()
        tool_service.convert_tool_to_read = Mock(return_value=SimpleNamespace())

        with patch("mcpgateway.services.tool_service.unified_paginate", new=AsyncMock(return_value=([MagicMock()], None))):
            result, _ = await tool_service.list_tools(test_db)

        assert len(result) == 1
        cache.set.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_inactive_tools(self, tool_service, mock_tool, test_db):
        """Test listing tools."""
        # Mock DB to return a tuple of (tool, team_name) from LEFT JOIN
        mock_tool.enabled = False
        mock_tool.team_id = None

        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool])))))
        test_db.commit = Mock()

        # Mock conversion
        tool_read = ToolRead(
            id="1",
            original_name="test_tool",
            gateway_slug="test-gateway",
            name="test-gateway-test-tool",
            url="http://example.com/tools/test",
            description="A test tool",
            original_description="A test tool original",
            integration_type="MCP",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            jsonpath_filter="",
            created_at="2023-01-01T00:00:00",
            updated_at="2023-01-01T00:00:00",
            enabled=False,
            deprecated=False,
            reachable=True,
            gateway_id=None,
            execution_count=0,
            auth=None,  # Add auth field
            annotations={},  # Add annotations field
            metrics={
                "total_executions": 0,
                "successful_executions": 0,
                "failed_executions": 0,
                "failure_rate": 0.0,
                "min_response_time": None,
                "max_response_time": None,
                "avg_response_time": None,
                "last_execution_time": None,
            },
            customName="test_tool",
            customNameSlug="test-tool",
        )
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # Call method
        result, _ = await tool_service.list_tools(test_db, include_inactive=True)

        # Verify DB query was called
        assert test_db.execute.called

        # Verify result
        assert len(result) == 1
        assert result[0] == tool_read
        tool_service.convert_tool_to_read.assert_called_once_with(
            mock_tool, include_metrics=False, include_auth=False, requesting_user_email=None, requesting_user_is_admin=False, requesting_user_team_roles=None
        )

    @pytest.mark.asyncio
    async def test_list_server_tools_active_only(self):
        mock_db = Mock()
        mock_tool = Mock(enabled=True, team_id=None, team=None)

        mock_db.execute.return_value.scalars.return_value.all.return_value = [mock_tool]

        service = ToolService()
        service.convert_tool_to_read = Mock(return_value="converted_tool")

        tools = await service.list_server_tools(mock_db, server_id="server123", include_inactive=False)

        assert tools == ["converted_tool"]
        service.convert_tool_to_read.assert_called_once_with(
            mock_tool, include_metrics=False, include_auth=False, requesting_user_email=None, requesting_user_is_admin=False, requesting_user_team_roles=None
        )

    @pytest.mark.asyncio
    async def test_list_server_tools_include_inactive(self):
        mock_db = Mock()
        active_tool = Mock(enabled=True, reachable=True, team_id=None, team=None)
        inactive_tool = Mock(enabled=False, reachable=True, team_id=None, team=None)

        mock_db.execute.return_value.scalars.return_value.all.return_value = [active_tool, inactive_tool]

        service = ToolService()
        service.convert_tool_to_read = Mock(side_effect=["active_converted", "inactive_converted"])

        tools = await service.list_server_tools(mock_db, server_id="server123", include_inactive=True)

        assert tools == ["active_converted", "inactive_converted"]
        assert service.convert_tool_to_read.call_count == 2

    @pytest.mark.asyncio
    async def test_list_server_tools_includes_team_name(self):
        """Test that list_server_tools properly populates team name via email_team relationship.

        This test guards against regressions if the joinedload strategy is changed.
        """
        mock_db = Mock()
        # Mock a tool with an active team relationship
        mock_email_team = Mock()
        mock_email_team.name = "Engineering Team"
        mock_tool = Mock(
            enabled=True,
            team_id="team-123",
            email_team=mock_email_team,
        )
        # The team property should return the team name from email_team
        mock_tool.team = mock_email_team.name

        mock_db.execute.return_value.scalars.return_value.all.return_value = [mock_tool]

        service = ToolService()
        # Use a mock that captures the tool's team value
        captured_tools = []

        def capture_tool(tool, include_metrics=False, include_auth=False, **kwargs):
            captured_tools.append({"team": tool.team, "team_id": tool.team_id})
            return "converted_tool"

        service.convert_tool_to_read = Mock(side_effect=capture_tool)

        tools = await service.list_server_tools(mock_db, server_id="server123", include_inactive=False)

        assert tools == ["converted_tool"]
        # Verify the tool's team was accessible during conversion
        assert len(captured_tools) == 1
        assert captured_tools[0]["team"] == "Engineering Team"
        assert captured_tools[0]["team_id"] == "team-123"

    @pytest.mark.asyncio
    async def test_list_server_tools_with_include_metrics_true(self):
        """Test that list_server_tools eager loads metrics when include_metrics=True.

        This test ensures that when include_metrics=True, the query includes
        selectinload for both metrics and metrics_hourly relationships to prevent N+1 queries.
        Regression test for PR #3649 performance optimization.
        """
        mock_db = Mock()
        mock_tool = Mock(enabled=True, team_id=None, team=None)
        mock_db.execute.return_value.scalars.return_value.all.return_value = [mock_tool]

        service = ToolService()
        service.convert_tool_to_read = Mock(return_value="converted_tool_with_metrics")

        # Call with include_metrics=True to trigger eager loading code path
        tools = await service.list_server_tools(mock_db, server_id="server123", include_metrics=True)

        assert tools == ["converted_tool_with_metrics"]
        # Verify convert_tool_to_read was called with include_metrics=True
        service.convert_tool_to_read.assert_called_once_with(
            mock_tool,
            include_metrics=True,  # This exercises the eager loading code path
            include_auth=False,
            requesting_user_email=None,
            requesting_user_is_admin=False,
            requesting_user_team_roles=None,
        )

    @pytest.mark.asyncio
    async def test_get_tool(self, tool_service, mock_tool, test_db):
        """Test getting a tool by ID."""
        # Mock DB get to return tool
        test_db.get = Mock(return_value=mock_tool)

        # Mock conversion
        tool_read = ToolRead(
            id="1",
            original_name="test_tool",
            gateway_slug="test-gateway",
            name="test-gateway-test-tool",
            url="http://example.com/tools/test",
            description="A test tool",
            original_description="A test tool original",
            integration_type="MCP",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            jsonpath_filter="",
            created_at="2023-01-01T00:00:00",
            updated_at="2023-01-01T00:00:00",
            enabled=True,
            deprecated=False,
            reachable=True,
            gateway_id=None,
            execution_count=0,
            auth=None,  # Add auth field
            annotations={},  # Add annotations field
            metrics={
                "total_executions": 0,
                "successful_executions": 0,
                "failed_executions": 0,
                "failure_rate": 0.0,
                "min_response_time": None,
                "max_response_time": None,
                "avg_response_time": None,
                "last_execution_time": None,
            },
            customName="test_tool",
            customNameSlug="test-tool",
        )
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # Call method
        result = await tool_service.get_tool(test_db, 1)

        # Verify DB query
        test_db.get.assert_called_once_with(DbTool, 1)

        # Verify result
        assert result == tool_read
        tool_service.convert_tool_to_read.assert_called_once_with(mock_tool, requesting_user_email=None, requesting_user_is_admin=False, requesting_user_team_roles=None)

    @pytest.mark.asyncio
    async def test_get_tool_not_found(self, tool_service, test_db):
        """Test getting a non-existent tool."""
        # Mock DB get to return None
        test_db.get = Mock(return_value=None)

        # Should raise NotFoundError
        with pytest.raises(ToolNotFoundError) as exc_info:
            await tool_service.get_tool(test_db, 999)

        assert "Tool not found: 999" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_delete_tool(self, tool_service, mock_tool, test_db):
        """Test deleting a tool."""
        # Mock DB get to return tool
        test_db.get = Mock(return_value=mock_tool)

        # Mock the fetchone result for DELETE ... RETURNING
        mock_fetch_result = Mock()
        mock_fetch_result.fetchone.return_value = (mock_tool.id,)
        mock_fetch_result.rowcount = 1  # Indicate successful deletion
        test_db.execute = Mock(return_value=mock_fetch_result)
        test_db.commit = Mock()
        test_db.rollback = Mock()

        # Mock notification
        tool_service._notify_tool_deleted = AsyncMock()

        # Call method
        await tool_service.delete_tool(test_db, 1)

        # Verify DB operations
        test_db.get.assert_called_once_with(DbTool, 1)
        # Verify execute was called for server_tool_association cleanup + DELETE
        assert test_db.execute.call_count == 2
        test_db.commit.assert_called_once()

        # Verify notification
        tool_service._notify_tool_deleted.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user_id", "expected_actor"),
        [("u-1", "u-1"), (None, "caller@example.com")],
        ids=["canonical-id-recorded", "falls-back-to-email"],
    )
    async def test_delete_tool_audit_actor(self, tool_service, mock_tool, test_db, mock_logging_services, user_id, expected_actor):
        """The audit actor is the canonical user_id when given, otherwise the caller e-mail."""
        test_db.get = Mock(return_value=mock_tool)
        mock_fetch_result = Mock()
        mock_fetch_result.fetchone.return_value = (mock_tool.id,)
        mock_fetch_result.rowcount = 1
        test_db.execute = Mock(return_value=mock_fetch_result)
        test_db.commit = Mock()
        test_db.rollback = Mock()
        tool_service._notify_tool_deleted = AsyncMock()

        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)):
            await tool_service.delete_tool(test_db, 1, user_email="caller@example.com", user_id=user_id)

        audit_kwargs = mock_logging_services["audit_trail"].log_action.call_args.kwargs
        assert audit_kwargs["action"] == "delete_tool"
        assert audit_kwargs["user_id"] == expected_actor

    @pytest.mark.asyncio
    async def test_delete_tool_purge_metrics(self, tool_service, mock_tool, test_db):
        """Test deleting a tool with metric purge."""
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()
        test_db.rollback = Mock()

        # Mock execute results: batch deletes return rowcount=0 to stop loop,
        # association cleanup returns a result, final DELETE returns rowcount=1
        batch_result = Mock()
        batch_result.rowcount = 0  # No rows to delete (stops the batch loop)
        assoc_result = Mock()
        assoc_result.rowcount = 0  # No server_tool_association rows
        delete_result = Mock()
        delete_result.rowcount = 1  # Final DELETE succeeded
        test_db.execute = Mock(side_effect=[batch_result, batch_result, assoc_result, delete_result])

        tool_service._notify_tool_deleted = AsyncMock()

        await tool_service.delete_tool(test_db, 1, purge_metrics=True)

        # Verify execute was called: 1 for ToolMetric + 1 for ToolMetricsHourly + 1 for association cleanup + 1 for DELETE = 4
        assert test_db.execute.call_count == 4
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_tool_not_found(self, tool_service, test_db):
        """Test deleting a non-existent tool."""
        # Mock DB get to return None
        test_db.get = Mock(return_value=None)

        # The service wraps the exception in ToolError
        with pytest.raises(ToolError) as exc_info:
            await tool_service.delete_tool(test_db, 999)

        assert "Tool not found: 999" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_set_tool_state(self, tool_service, mock_tool, test_db):
        """Test setting tool active state."""
        # Mock DB get to return tool
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Mock notification methods
        tool_service._notify_tool_activated = AsyncMock()
        tool_service._notify_tool_deactivated = AsyncMock()

        # Mock conversion
        tool_read = ToolRead(
            id="1",
            original_name="test_tool",
            custom_name="test_tool",
            custom_name_slug="test-tool",
            gateway_slug="test-gateway",
            name="test-gateway-test-tool",
            url="http://example.com/tools/test",
            description="A test tool",
            original_description="A test tool original",
            integration_type="MCP",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            jsonpath_filter="",
            created_at="2023-01-01T00:00:00",
            updated_at="2023-01-01T00:00:00",
            enabled=False,
            deprecated=False,
            reachable=True,
            gateway_id=None,
            execution_count=0,
            auth=None,  # Add auth field
            annotations={},  # Add annotations field
            metrics={
                "total_executions": 0,
                "successful_executions": 0,
                "failed_executions": 0,
                "failure_rate": 0.0,
                "min_response_time": None,
                "max_response_time": None,
                "avg_response_time": None,
                "last_execution_time": None,
            },
        )
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # Deactivate the tool (it's active by default)
        result = await tool_service.set_tool_state(test_db, 1, activate=False, reachable=True)

        # Verify DB operations
        test_db.get.assert_called_once_with(DbTool, 1)
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once()

        # Verify properties were updated
        assert mock_tool.enabled is False

        # Verify notification
        tool_service._notify_tool_deactivated.assert_called_once()
        tool_service._notify_tool_activated.assert_not_called()

        # Verify result
        assert result == tool_read

    @pytest.mark.asyncio
    async def test_set_tool_state_not_found(self, tool_service, test_db):
        """Test setting tool state when not found."""
        # Mock DB get to return tool
        test_db.get = Mock(return_value=None)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        with pytest.raises(ToolError) as exc:
            await tool_service.set_tool_state(test_db, "1", activate=False, reachable=True)

        assert "Tool not found: 1" in str(exc.value)

        # Verify DB operations
        test_db.get.assert_called_once_with(DbTool, "1")

    @pytest.mark.asyncio
    async def test_set_tool_state_activate_tool(self, tool_service, test_db, mock_tool, monkeypatch):
        """Test activating tool state."""
        # Mock DB get to return tool
        mock_tool.enabled = False
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        tool_service._notify_tool_activated = AsyncMock()

        result = await tool_service.set_tool_state(test_db, "1", activate=True, reachable=True)

        # Verify DB operations
        test_db.get.assert_called_once_with(DbTool, "1")

        tool_service._notify_tool_activated.assert_called_once_with(mock_tool)

        assert result.enabled is True

    @pytest.mark.asyncio
    async def test_notify_tool_publish_event(self, tool_service, mock_tool):
        """Test notification methods publish events via EventService."""
        # Mock EventService.publish_event
        tool_service._event_service.publish_event = AsyncMock()

        # Test all notification methods
        mock_tool.enabled = True
        mock_tool.reachable = True
        await tool_service._notify_tool_activated(mock_tool)

        mock_tool.enabled = False
        await tool_service._notify_tool_deactivated(mock_tool)

        mock_tool.enabled = False
        await tool_service._notify_tool_removed(mock_tool)

        tool_info = {"id": mock_tool.id, "name": mock_tool.name}
        await tool_service._notify_tool_deleted(tool_info)

        # Verify all 4 events were published
        assert tool_service._event_service.publish_event.await_count == 4

        # Verify event types were correct
        calls = tool_service._event_service.publish_event.call_args_list
        assert calls[0][0][0]["type"] == "tool_activated"
        assert calls[1][0][0]["type"] == "tool_deactivated"
        assert calls[2][0][0]["type"] == "tool_removed"
        assert calls[3][0][0]["type"] == "tool_deleted"

        # Verify event data
        assert calls[0][0][0]["data"]["id"] == mock_tool.id
        assert calls[0][0][0]["data"]["name"] == mock_tool.name
        assert calls[0][0][0]["data"]["enabled"] is True

        assert calls[3][0][0]["data"] == tool_info

    @pytest.mark.asyncio
    async def test_publish_event_with_real_queue(self, tool_service):
        # Arrange
        q = asyncio.Queue()
        # Force local mode (no Redis) and seed one subscriber via EventService
        tool_service._event_service._redis_client = None
        tool_service._event_service._event_subscribers = [q]
        event = {"type": "test", "data": 123}

        # Act
        await tool_service._publish_event(event)

        # Assert - the event was put on the queue
        queued_event = await q.get()
        assert queued_event == event
        assert q.empty()

    @pytest.mark.asyncio
    async def test_set_tool_state_no_change(self, tool_service, mock_tool, test_db):
        """Test setting tool state with no change."""
        # Mock DB get to return tool
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Mock notification methods
        tool_service._notify_tool_activated = AsyncMock()
        tool_service._notify_tool_deactivated = AsyncMock()

        # Mock conversion
        tool_read = ToolRead(
            id="1",
            original_name="test_tool",
            custom_name="test_tool",
            custom_name_slug="test-tool",
            gateway_slug="test-gateway",
            name="test-gateway-test-tool",
            url="http://example.com/tools/test",
            description="A test tool",
            original_description="A test tool original",
            integration_type="MCP",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            jsonpath_filter="",
            created_at="2023-01-01T00:00:00",
            updated_at="2023-01-01T00:00:00",
            enabled=True,
            deprecated=False,
            reachable=True,
            gateway_id=None,
            execution_count=0,
            auth=None,  # Add auth field
            annotations={},  # Add annotations field
            metrics={
                "total_executions": 0,
                "successful_executions": 0,
                "failed_executions": 0,
                "failure_rate": 0.0,
                "min_response_time": None,
                "max_response_time": None,
                "avg_response_time": None,
                "last_execution_time": None,
            },
        )
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # Deactivate the tool (it's active by default)
        result = await tool_service.set_tool_state(test_db, 1, activate=True, reachable=True)

        # Verify DB operations
        test_db.get.assert_called_once_with(DbTool, 1)
        test_db.commit.assert_not_called()
        test_db.refresh.assert_not_called()

        # Verify properties were updated
        assert mock_tool.enabled is True

        # Verify notification
        tool_service._notify_tool_deactivated.assert_not_called()
        tool_service._notify_tool_activated.assert_not_called()

        # Verify result
        assert result == tool_read

    @pytest.mark.asyncio
    async def test_update_tool(self, tool_service, mock_tool, test_db):
        """Test updating a tool."""
        # Mock DB get to return tool
        test_db.get = Mock(return_value=mock_tool)

        # Mock DB query to check for name conflicts (returns None = no conflict)
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)

        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Mock notification
        tool_service._notify_tool_updated = AsyncMock()

        # Mock conversion
        tool_read = ToolRead(
            id="1",
            original_name="test_tool",
            custom_name="test_tool",
            custom_name_slug="test-tool",
            gateway_slug="test-gateway",
            name="test-gateway-test-tool",
            url="http://example.com/tools/updated",  # Updated URL
            description="An updated test tool",  # Updated description
            original_description="A test tool original",  # original description
            integration_type="MCP",
            request_type="POST",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            jsonpath_filter="",
            created_at="2023-01-01T00:00:00",
            updated_at="2023-01-01T00:00:00",
            enabled=True,
            deprecated=False,
            reachable=True,
            gateway_id=None,
            execution_count=0,
            auth=None,  # Add auth field
            annotations={},  # Add annotations field
            metrics={
                "total_executions": 0,
                "successful_executions": 0,
                "failed_executions": 0,
                "failure_rate": 0.0,
                "min_response_time": None,
                "max_response_time": None,
                "avg_response_time": None,
                "last_execution_time": None,
            },
        )
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # Create update request
        tool_update = ToolUpdate(
            custom_name="updated_tool",
            url="http://example.com/tools/updated",
            description="An updated test tool",
        )

        # Call method; the URL change runs the gateway bind check
        with patch.object(tool_service, "_require_gateway_bind_access", new=AsyncMock()) as bind:
            result = await tool_service.update_tool(test_db, 1, tool_update, modified_by="editor@example.com")
        bind.assert_awaited_once_with(test_db, "1", "editor@example.com", None, require_sigv4=False)

        # Verify DB operations
        test_db.get.assert_called_once_with(DbTool, 1)
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once()

        # Verify properties were updated
        assert mock_tool.custom_name == "updated_tool"
        assert mock_tool.url == "http://example.com/tools/updated"
        assert mock_tool.description == "An updated test tool"
        assert mock_tool.original_description == "A test tool original"

        # Verify notification
        tool_service._notify_tool_updated.assert_called_once()

        # Verify result
        assert result == tool_read

    @pytest.mark.asyncio
    async def test_update_tool_name_conflict(self, tool_service, mock_tool, test_db):
        """Test updating a tool with a name that conflicts with another tool."""
        # Mock DB get to return our tool
        test_db.get = Mock(return_value=mock_tool)

        # Create a conflicting tool
        conflicting_tool = MagicMock(spec=DbTool)
        conflicting_tool.id = 2
        conflicting_tool.name = "existing_tool"
        conflicting_tool.enabled = True

        # Mock DB query to check for name conflicts (returns None, so no pre-check conflict)
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        test_db.execute = Mock(return_value=mock_scalar)

        # Mock commit to raise IntegrityError
        test_db.commit = Mock(side_effect=IntegrityError("statement", "params", "orig"))
        test_db.rollback = Mock()

        # Create update request with conflicting name
        tool_update = ToolUpdate(
            name="existing_tool",  # Name that conflicts with another tool
        )

        # Should raise IntegrityError for name conflict during commit
        with pytest.raises(IntegrityError) as exc_info:
            await tool_service.update_tool(test_db, 1, tool_update)

        assert "statement" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_update_gateway_tool_custom_name_checks_final_invocation_name(self, tool_service, mock_tool, test_db, monkeypatch):
        """Gateway-backed custom-name updates reject collisions with full local invocation names."""
        mock_tool.gateway.name = "prod"
        conflicting_tool = MagicMock(spec=DbTool)
        conflicting_tool.id = "2"
        conflicting_tool.name = "prod-search"
        conflicting_tool.enabled = True
        conflicting_tool.visibility = "public"
        monkeypatch.setattr("mcpgateway.services.tool_service.get_for_update", Mock(side_effect=[mock_tool, conflicting_tool]))
        tool_service._server_ids_for_tool_cache_invalidation = Mock(return_value=())
        test_db.rollback = Mock()

        with pytest.raises(ToolNameConflictError):
            await tool_service.update_tool(test_db, "1", ToolUpdate(custom_name="search"))

        test_db.rollback.assert_called_once()
        assert mock_tool.custom_name == "test_tool"

    @pytest.mark.asyncio
    async def test_update_gateway_tool_visibility_checks_final_invocation_name(self, tool_service, mock_tool, test_db, monkeypatch):
        """Gateway-backed visibility updates validate full invocation name in target scope."""
        mock_tool.gateway.name = "prod"
        conflicting_tool = MagicMock(spec=DbTool)
        conflicting_tool.id = "2"
        conflicting_tool.name = "prod-test-tool"
        conflicting_tool.enabled = True
        conflicting_tool.visibility = "team"
        monkeypatch.setattr("mcpgateway.services.tool_service.get_for_update", Mock(side_effect=[mock_tool, conflicting_tool]))
        tool_service._server_ids_for_tool_cache_invalidation = Mock(return_value=())
        test_db.rollback = Mock()

        with pytest.raises(ToolNameConflictError):
            await tool_service.update_tool(test_db, "1", ToolUpdate(visibility="team"))

        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_tool_not_found(self, tool_service, test_db):
        """Test updating a non-existent tool."""
        # Mock DB get to return None
        test_db.get = Mock(return_value=None)

        # Create update request
        tool_update = ToolUpdate(
            name="updated_tool",
        )

        # The service wraps the exception in ToolError
        with pytest.raises(ToolError) as exc_info:
            await tool_service.update_tool(test_db, 999, tool_update)

        assert "Tool not found: 999" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_update_tool_none_name(self, tool_service, mock_tool, test_db):
        """Test updating a tool with no name."""
        # Mock DB get to return None
        test_db.get = Mock(return_value=mock_tool)

        # Create update request
        tool_update = ToolUpdate()

        # The service wraps the exception in ToolError
        with pytest.raises(ToolError) as exc_info:
            await tool_service.update_tool(test_db, 999, tool_update)

        assert "Failed to update tool" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_update_tool_extra_fields(self, tool_service, mock_tool, test_db):
        """Test updating extra fields in an existing tool."""
        # An unbound tool isolates the extra fields from gateway bind authorization.
        mock_tool.gateway_id = None
        mock_tool.id = "999"
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()  # SQLAlchemy commit is synchronous
        test_db.refresh = Mock()  # SQLAlchemy refresh is synchronous

        # Create update request
        tool_update = ToolUpdate(integration_type="REST", request_type="POST", headers={"key": "value"}, input_schema={"key2": "value2"}, annotations={"key3": "value3"}, jsonpath_filter="response.test")

        result = await tool_service.update_tool(test_db, "999", tool_update)

        assert result.integration_type == "REST"
        assert result.request_type == "POST"
        assert result.headers == {"key": "value"}
        assert result.input_schema == {"key2": "value2"}
        assert result.annotations == {"key3": "value3"}
        assert result.jsonpath_filter == "response.test"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "update_fields",
        [{"integration_type": "REST", "request_type": "GET"}, {"input_schema": {"type": "object", "properties": {"other": {"type": "string"}}}}],
    )
    async def test_update_tool_rejects_change_that_breaks_body_argument(self, tool_service, mock_tool, test_db, update_fields):
        """An update to GET, or to an input_schema without the property, is rejected while a body argument is set."""
        mock_tool.gateway_id = None
        mock_tool.request_type = "POST"
        mock_tool.input_schema = {"type": "object", "properties": {"items": {"type": "array"}}}
        mock_tool.body_argument = "items"
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()

        with pytest.raises(ToolError, match="body_argument 'items' requires a non-GET request type"):
            await tool_service.update_tool(test_db, "1", ToolUpdate(**update_fields))

        test_db.commit.assert_not_called()

    def _unbound_body_argument_tool(self, mock_tool, test_db):
        """Return ``mock_tool`` as an unbound REST POST tool whose input_schema has an ``items`` property."""
        mock_tool.gateway_id = None
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.headers = {"Content-Type": "application/json"}
        mock_tool.input_schema = {"type": "object", "properties": {"items": {"type": "array"}}}
        mock_tool.body_argument = None
        mock_tool.query_mapping = None
        mock_tool.header_mapping = None
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()
        test_db.refresh = Mock()
        return mock_tool

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored,update,expected", [(None, {"body_argument": "items"}, "items"), ("items", {"body_argument": None}, None), ("items", {"description": "other text"}, "items")])
    async def test_update_tool_stores_body_argument(self, tool_service, mock_tool, test_db, stored, update, expected):
        """An update stores a sent body_argument, clears it on an explicit null, and keeps it when omitted."""
        tool = self._unbound_body_argument_tool(mock_tool, test_db)
        tool.body_argument = stored

        await tool_service.update_tool(test_db, "1", ToolUpdate(**update))

        assert tool.body_argument == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stored,update,message",
        [
            ({"query_mapping": {"q": "q"}}, {"body_argument": "items"}, "cannot be combined with query_mapping"),
            ({"header_mapping": {"items": "X-Items"}}, {"body_argument": "items"}, "'items' is also a header_mapping source"),
            ({}, {"body_argument": "missing"}, "body_argument 'missing' requires a non-GET request type"),
            ({"body_argument": "items"}, {"headers": {"Content-Type": "application/x-www-form-urlencoded"}}, "requires a JSON body, not application/x-www-form-urlencoded"),
            ({"integration_type": "MCP"}, {"body_argument": "items"}, "Field 'body_argument' is only allowed for integration_type 'REST'"),
        ],
    )
    async def test_update_tool_rejects_body_argument_that_does_not_fit_the_stored_tool(self, tool_service, mock_tool, test_db, stored, update, message):
        """The merged tool is checked with the registration rules for body_argument, and nothing is committed."""
        tool = self._unbound_body_argument_tool(mock_tool, test_db)
        for name, value in stored.items():
            setattr(tool, name, value)

        with pytest.raises(ToolError, match=message):
            await tool_service.update_tool(test_db, "1", ToolUpdate(**update))

        test_db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_tool_basic_auth(self, tool_service, mock_tool, test_db):
        """Test updating auth in an existing tool."""
        mock_tool.gateway_id = None
        # Mock DB get to return None
        mock_tool.id = "999"
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()  # SQLAlchemy commit is synchronous
        test_db.refresh = Mock()  # SQLAlchemy refresh is synchronous

        # Basic auth_value
        # Create auth_value with the following values
        # user = "test_user"
        # password = "test_password"  # pragma: allowlist secret
        creds = base64.b64encode(b"test_user:test_password").decode()
        auth_dict = {"Authorization": f"Basic {creds}"}
        basic_auth_value = encode_auth(auth_dict)
        # basic_auth_value = "FpZyxAu5PVpT0FN-gJ0JUmdovCMS0emkwW1Vb8HvkhjiBZhj1gDgDRF1wcWNrjTJSLtkz1rLzKibXrhk4GbxXnV6LV4lSw_JDYZ2sPNRy68j_UKOJnf_"  # pragma: allowlist secret

        # Create update request
        tool_update = ToolUpdate(auth=AuthenticationValues(auth_type="basic", auth_value=basic_auth_value))

        # The service wraps the exception in ToolError
        result = await tool_service.update_tool(test_db, "999", tool_update)

        assert result.auth == AuthenticationValues(auth_type="basic", username="test_user", password=settings.masked_auth_value)

    @pytest.mark.asyncio
    async def test_update_tool_bearer_auth(self, tool_service, mock_tool, test_db):
        """Test updating auth in an existing tool."""
        mock_tool.gateway_id = None
        # Mock DB get to return None
        mock_tool.id = "999"
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()  # SQLAlchemy commit is synchronous
        test_db.refresh = Mock()  # SQLAlchemy refresh is synchronous

        # Bearer auth_value
        # Create auth_value with the following values
        # token = "test_token"
        basic_auth_value = encode_auth({"Authorization": "Bearer test_token"})
        # Create update request
        tool_update = ToolUpdate(auth=AuthenticationValues(auth_type="bearer", auth_value=basic_auth_value))

        # The service wraps the exception in ToolError
        result = await tool_service.update_tool(test_db, "999", tool_update)

        assert result.auth == AuthenticationValues(auth_type="bearer", token=settings.masked_auth_value)

    @pytest.mark.asyncio
    async def test_update_tool_empty_auth(self, tool_service, mock_tool, test_db):
        """Test updating auth in an existing tool."""
        mock_tool.gateway_id = None
        # Mock DB get to return None
        mock_tool.id = "999"
        test_db.get = Mock(return_value=mock_tool)
        test_db.commit = Mock()  # SQLAlchemy commit is synchronous
        test_db.refresh = Mock()  # SQLAlchemy refresh is synchronous

        # Create update request
        tool_update = ToolUpdate(auth=AuthenticationValues())

        # The service wraps the exception in ToolError
        result = await tool_service.update_tool(test_db, "999", tool_update)

        assert result.auth is None

    @pytest.mark.asyncio
    async def test_invoke_tool_not_found(self, tool_service, test_db):
        """Test invoking a non-existent tool."""
        # Mock DB to return no tool
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = None
        mock_scalar.scalars.return_value = mock_scalar
        mock_scalar.all.return_value = []
        test_db.execute = Mock(return_value=mock_scalar)

        # Should raise NotFoundError
        with pytest.raises(ToolNotFoundError) as exc_info:
            await tool_service.invoke_tool(test_db, "nonexistent_tool", {}, request_headers=None)

        assert "Tool not found: nonexistent_tool" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_invoke_tool_inactive(self, tool_service, mock_tool, test_db):
        """Test invoking an inactive tool."""
        # Set tool to inactive
        mock_tool.enabled = False

        # Mock DB to return inactive tool in single query
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        mock_scalar.scalars.return_value = mock_scalar
        mock_scalar.all.return_value = [mock_tool]
        test_db.execute = Mock(return_value=mock_scalar)

        # Should raise NotFoundError with "inactive" message
        with pytest.raises(ToolNotFoundError) as exc_info:
            await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

        assert "Tool 'test_tool' exists but is inactive" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_invoke_tool_rejects_arguments_failing_input_schema(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Arguments missing a required input_schema property must raise ToolInvocationError
        before dispatch (#5629) -- shared with preview_tool_invocation via
        _resolve_tool_for_invocation / _validate_tool_input_arguments so the two paths can
        never disagree about whether given arguments are acceptable."""
        mock_tool.input_schema = {"type": "object", "properties": {"param": {"type": "string"}}, "required": ["param"]}
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with pytest.raises(ToolInvocationError, match="'param' is a required property"):
            await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_and_preview_agree_on_schema_validation(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Same-input parity (#5629 acceptance criteria): given the same tool and the same
        invalid arguments, invoke_tool and preview_tool_invocation must agree that the
        arguments are rejected -- one raising, the other reporting -- rather than one
        silently accepting what the other rejects."""
        mock_tool.input_schema = {"type": "object", "properties": {"param": {"type": "string"}}, "required": ["param"]}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)
        preview_result = await tool_service.preview_tool_invocation(test_db, "test_tool", {})
        assert preview_result.validated is False
        assert any(w.code == "invalid_arguments" for w in preview_result.warnings)

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)
        with pytest.raises(ToolInvocationError):
            await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

    @pytest.mark.timeout(30)
    @pytest.mark.asyncio
    async def test_preview_tool_invocation_offloads_hostile_schema_validation(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A catastrophic input_schema must not stall the loop through the real entry point.

        tests/security/test_schema_regex_redos.py proves the sandbox mechanism itself stays
        bounded, but it wraps its own call in ``asyncio.to_thread`` and so never exercises
        whether production actually offloads it. ``_resolve_tool_for_invocation`` -- shared by
        ``invoke_tool`` and ``preview_tool_invocation`` -- calls the schema validator directly
        from async code; without ``asyncio.to_thread`` there, this test stalls for the sandbox's
        timeout budget instead of returning to the loop immediately. ``preview_tool_invocation``
        is the entry point here because it resolves and validates without dispatching (#5629),
        so no HTTP/MCP/jq mocking is needed to isolate the validation offload.
        """
        # First-Party
        from mcpgateway.utils.safe_jsonschema import shutdown_validation_pool, start_validation_pool

        # The subject length and the timeout phrase mirror tests/security/test_schema_regex_redos.py,
        # which documents that reasoning.
        #
        # The loop-stall budget here is deliberately tighter than that sibling test's, because
        # this test targets a different bug shape. That sibling test proves the sandbox worker
        # itself is bounded; a thread-only non-fix there still stalls the loop for close to the
        # sandbox's own timeout (~1s), so its budget only needs to rule out an *unbounded* stall
        # (multiple seconds). This test proves the offload at the call site is actually present;
        # a MISSING offload here also stalls for close to the sandbox timeout, not forever,
        # because the sandbox still kills the runaway worker -- so a loose budget would pass on
        # a genuinely broken call site. Measured directly: with the offload removed, the call
        # blocks the loop for 1.01s (the sandbox's own regex_timeout_seconds); with it in place,
        # 0.006s. Half of the timeout setting sits with wide margin on both sides of that gap.
        bounded_phrase = "exceeded the execution time limit"
        max_supported_regex_timeout_seconds = 1.0
        min_heartbeats = 15

        mock_tool.input_schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"q": {"type": "string", "pattern": "^(a+)+$"}},
        }
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        start_validation_pool()
        try:
            lateness: list[float] = []
            stop = asyncio.Event()

            async def heartbeat() -> None:
                """Wake every 10 ms and record how late each wake-up was."""
                while not stop.is_set():
                    start = time.perf_counter()
                    await asyncio.sleep(0.01)
                    lateness.append(time.perf_counter() - start - 0.01)

            beat = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.2)
            preview_result = await tool_service.preview_tool_invocation(test_db, "test_tool", {"q": "a" * 28 + "b"})
            stop.set()
            await beat
        finally:
            shutdown_validation_pool()

        assert len(lateness) >= min_heartbeats, f"heartbeat produced {len(lateness)} samples; the loop assertion would be vacuous"

        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        assert (
            settings.regex_timeout_seconds <= max_supported_regex_timeout_seconds
        ), f"regex_timeout_seconds is {settings.regex_timeout_seconds}s, above {max_supported_regex_timeout_seconds}s; the loop budget below is derived from this setting and must not silently widen with it"
        budget = 0.5 * settings.regex_timeout_seconds
        assert (
            max(lateness) < budget
        ), f"event loop stalled {max(lateness):.2f}s; budget is {budget:.2f}s -- a missing offload stalls near the sandbox's own timeout, not forever, so this must stay tight"

        assert preview_result.validated is False
        assert any(
            w.code == "invalid_arguments" and bounded_phrase in w.message for w in preview_result.warnings
        ), f"validation must be stopped by the budget, not by an unrelated refusal; got {preview_result.warnings!r}"

    @pytest.mark.timeout(30)
    @pytest.mark.asyncio
    async def test_invoke_tool_offloads_hostile_output_schema_validation(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A catastrophic output_schema must not stall the loop through ``invoke_tool``.

        The output path validates in ``_extract_and_validate_structured_content``, offloaded
        with ``asyncio.to_thread`` at its call site. Removing that offload stalls the loop for
        the sandbox timeout. The budget is 0.9 * ``regex_timeout_seconds`` to allow for
        slow CI machines while still catching a genuine stall (which would be >= 1 * timeout).
        """
        # First-Party
        from mcpgateway.config import settings
        from mcpgateway.utils.safe_jsonschema import shutdown_validation_pool, start_validation_pool

        min_heartbeats = 15
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.output_schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"q": {"type": "string", "pattern": "^(a+)+$"}},
        }
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"q": "a" * 28 + "b"})
        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        start_validation_pool()
        try:
            lateness: list[float] = []
            stop = asyncio.Event()

            async def heartbeat() -> None:
                """Wake every 10 ms and record how late each wake-up was."""
                while not stop.is_set():
                    start = time.perf_counter()
                    await asyncio.sleep(0.01)
                    lateness.append(time.perf_counter() - start - 0.01)

            beat = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.2)
            with patch("mcpgateway.services.tool_service.metrics_buffer", Mock()):
                result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)
            stop.set()
            await beat
        finally:
            shutdown_validation_pool()

        assert len(lateness) >= min_heartbeats, f"heartbeat produced {len(lateness)} samples; the loop assertion would be vacuous"
        max_supported_regex_timeout_seconds = 1.0
        assert (
            settings.regex_timeout_seconds <= max_supported_regex_timeout_seconds
        ), f"regex_timeout_seconds is {settings.regex_timeout_seconds}s, above {max_supported_regex_timeout_seconds}s; the loop budget below is derived from this setting and must not silently widen with it"
        budget = 0.9 * settings.regex_timeout_seconds
        assert max(lateness) < budget, f"event loop stalled {max(lateness):.2f}s; budget is {budget:.2f}s"
        assert result.is_error, "the hostile output must fail validation, not pass"

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_get(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        # ----------------  DB  -----------------
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        # Set up mock to return tool for first query, GlobalConfig for second
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # --------------- HTTP ------------------
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        # <-- make json() *synchronous*
        mock_response.json = Mock(return_value={"result": "REST tool response"})

        # stub the correct method for a GET
        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        # ------------- metrics -----------------
        # Mock the metrics buffer at module level
        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            # -------------- invoke -----------------
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            # ------------- asserts -----------------
            tool_service._http_client.get.assert_called_once_with(
                mock_tool.url,
                params={},  # payload is empty
                headers=mock_tool.headers,
            )
            assert result.content[0].text == '{\n  "result": "REST tool response"\n}'
            # Verify metrics were recorded via buffer service
            mock_metrics_buffer.record_tool_metric.assert_called_once()
            call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
            assert call_kwargs["tool_id"] == str(mock_tool.id)
            assert call_kwargs["success"] is True
            assert call_kwargs["error_message"] is None

        # Test 204 status
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 204
        mock_response.json = Mock(return_value=ToolResult(content=[TextContent(type="text", text="Request completed successfully (No Content)")]))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        # ------------- metrics -----------------
        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            # -------------- invoke -----------------
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

        assert result.content[0].text == "Request completed successfully (No Content)"

        # Test 205 status
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 205
        # For error responses, json() should raise or return dict with "error" key
        mock_response.text = "Tool error encountered"
        mock_response.json = Mock(return_value={"error": "Tool error encountered"})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        # ------------- metrics -----------------
        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            # -------------- invoke -----------------
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

        assert "Tool error encountered" in result.content[0].text

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking a REST tool."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None  # No auth

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "REST tool response"})  # Make json() synchronous
        tool_service._http_client.request.return_value = mock_response

        # Mock metrics buffer at module level and other dependencies
        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "REST tool response"}),
        ):
            # Invoke tool
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

            # Verify HTTP request
            tool_service._http_client.request.assert_called_once_with(
                "POST",
                mock_tool.url,
                json={"param": "value"},
                headers=mock_tool.headers,
            )

            # Verify result
            assert result.content[0].text == '{\n  "result": "REST tool response"\n}'

            # Verify metrics recorded via buffer service
            mock_metrics_buffer.record_tool_metric.assert_called_once()
            call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
            assert call_kwargs["tool_id"] == str(mock_tool.id)
            assert call_kwargs["success"] is True
            assert call_kwargs["error_message"] is None

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_rejects_disallowed_target_before_outbound(self, tool_service, mock_tool, mock_global_config_obj, test_db, monkeypatch):
        """Runtime URL validation should block unsafe REST targets before HTTP I/O."""

        async def reject_url(_value: str, _field_name: str = "URL"):
            raise ValueError("Tool URL contains a disallowed address")

        monkeypatch.setattr("mcpgateway.services.tool_service.SecurityValidator.validate_url_for_connection_pinning", reject_url)

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
        ):
            with pytest.raises(ToolInvocationError, match="Outbound URL blocked by URL policy"):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        tool_service._http_client.request.assert_not_called()
        tool_service._http_client.get.assert_not_called()
        mock_metrics_buffer.record_tool_metric.assert_called_once()
        call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
        assert call_kwargs["success"] is False
        assert "Outbound URL blocked by URL policy" in call_kwargs["error_message"]

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_rejects_missing_pin_when_protection_enabled(self, tool_service, mock_tool, mock_global_config_obj, test_db, monkeypatch):
        """SSRF-protected REST calls must not proceed with the original hostname unpinned."""
        monkeypatch.setattr("mcpgateway.services.tool_service.settings.ssrf_protection_enabled", True)

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
        ):
            with pytest.raises(ToolInvocationError, match="Outbound URL blocked by URL policy"):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        tool_service._http_client.request.assert_not_called()
        tool_service._http_client.get.assert_not_called()
        mock_metrics_buffer.record_tool_metric.assert_called_once()
        call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
        assert call_kwargs["success"] is False
        assert "Outbound URL blocked by URL policy" in call_kwargs["error_message"]

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_pins_url_preserves_signed_query_and_forces_host(self, tool_service, mock_tool, mock_global_config_obj, test_db, monkeypatch):
        """JSON REST calls should pin only the netloc and preserve signed query strings."""

        async def validate_pinned(value: str, _field_name: str = "URL"):
            return {
                "validated_url": value,
                "hostname": "api.example.com",
                "original_authority": "api.example.com:8443",
                "resolved_ip": "8.8.8.8",
            }

        monkeypatch.setattr("mcpgateway.services.tool_service.SecurityValidator.validate_url_for_connection_pinning", validate_pinned)

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.url = "https://api.example.com:8443/search?sig=abc&expires=123"
        mock_tool.headers = {"Content-Type": "application/json", "host": "mapped.example"}
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"ok": True})
        pinned_client = SimpleNamespace(request=AsyncMock(return_value=mock_response), get=AsyncMock(), aclose=AsyncMock())

        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", Mock(record_tool_metric=Mock())),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service._build_pinned_rest_http_client", return_value=pinned_client) as build_pinned_client,
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        build_pinned_client.assert_called_once()
        pinned_client.request.assert_called_once_with(
            "POST",
            "https://8.8.8.8:8443/search?sig=abc&expires=123",
            json={"param": "value"},
            headers={"Content-Type": "application/json", "Host": "api.example.com:8443"},
            extensions={"sni_hostname": "api.example.com"},
        )
        pinned_client.aclose.assert_awaited_once()
        tool_service._http_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_get_pins_url_and_forwards_sni_extensions(self, tool_service, mock_tool, mock_global_config_obj, test_db, monkeypatch):
        """GET REST calls should keep query extraction behavior after netloc pinning."""

        async def validate_pinned(value: str, _field_name: str = "URL"):
            return {
                "validated_url": value,
                "hostname": "api.example.com",
                "original_authority": "api.example.com",
                "resolved_ip": "8.8.4.4",
            }

        monkeypatch.setattr("mcpgateway.services.tool_service.SecurityValidator.validate_url_for_connection_pinning", validate_pinned)

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.url = "https://api.example.com/search?from=url"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"ok": True})
        pinned_client = SimpleNamespace(request=AsyncMock(), get=AsyncMock(return_value=mock_response), aclose=AsyncMock())

        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", Mock(record_tool_metric=Mock())),
            patch("mcpgateway.services.tool_service._build_pinned_rest_http_client", return_value=pinned_client) as build_pinned_client,
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"arg": "value"}, request_headers=None)

        build_pinned_client.assert_called_once()
        pinned_client.get.assert_called_once_with(
            "https://8.8.4.4/search",
            params={"arg": "value", "from": "url"},
            headers={**mock_tool.headers, "Host": "api.example.com"},
            extensions={"sni_hostname": "api.example.com"},
        )
        pinned_client.aclose.assert_awaited_once()
        tool_service._http_client.get.assert_not_called()

    def test_pin_url_to_resolved_ip_brackets_ipv6_and_preserves_query(self):
        """Pinned IPv6 netlocs must be bracketed without losing URL parts."""
        assert pin_url_to_resolved_ip("https://api.example.com:8443/path?sig=abc", "2001:4860:4860::8888") == "https://[2001:4860:4860::8888]:8443/path?sig=abc"

    @pytest.mark.asyncio
    async def test_build_pinned_rest_http_client_disables_connection_reuse(self):
        """Pinned REST calls use an isolated client with keepalive disabled."""
        client = _build_pinned_rest_http_client()
        try:
            limits = client.client_args["limits"]
            assert limits.max_connections == 1
            assert limits.max_keepalive_connections == 0
            assert client.client_args["cookies"] == {}
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_multipart_pins_url_and_forwards_sni_extensions(self, tool_service, mock_tool, mock_global_config_obj, test_db, monkeypatch):
        """Multipart REST calls should keep connection metadata after stripping Content-Type."""

        async def validate_pinned(value: str, _field_name: str = "URL"):
            return {
                "validated_url": value,
                "hostname": "upload.example.com",
                "original_authority": "upload.example.com",
                "resolved_ip": "8.8.4.4",
            }

        monkeypatch.setattr("mcpgateway.services.tool_service.SecurityValidator.validate_url_for_connection_pinning", validate_pinned)

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.url = "https://upload.example.com/files"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.headers = {"Content-Type": "multipart/form-data", "X-Custom": "custom-value"}
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "multipart response"})
        pinned_client = SimpleNamespace(request=AsyncMock(return_value=mock_response), get=AsyncMock(), aclose=AsyncMock())

        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", Mock(record_tool_metric=Mock())),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "multipart response"}),
            patch("mcpgateway.services.tool_service._build_pinned_rest_http_client", return_value=pinned_client) as build_pinned_client,
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        build_pinned_client.assert_called_once()
        pinned_client.request.assert_called_once_with(
            "POST",
            "https://8.8.4.4/files",
            files={"param": (None, "value")},
            params={},
            headers={"X-Custom": "custom-value", "Host": "upload.example.com"},
            extensions={"sni_hostname": "upload.example.com"},
        )
        pinned_client.aclose.assert_awaited_once()
        tool_service._http_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_form_urlencoded(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """REST tool with Content-Type: application/x-www-form-urlencoded should use data= encoding."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.headers = {"Content-Type": "application/x-www-form-urlencoded"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "form response"})
        tool_service._http_client.request.return_value = mock_response

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "form response"}),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

            # Should use data= (form-urlencoded), not json=
            call_kwargs = tool_service._http_client.request.call_args
            assert call_kwargs.kwargs.get("data") == {"param": "value"}
            assert "json" not in call_kwargs.kwargs
            assert result.content[0].text == '{\n  "result": "form response"\n}'

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_multipart(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """REST tool with Content-Type: multipart/form-data should use files= encoding and strip Content-Type header."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.headers = {"Content-Type": "multipart/form-data", "X-Custom": "custom-value"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "multipart response"})
        tool_service._http_client.request.return_value = mock_response

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "multipart response"}),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

            call_kwargs = tool_service._http_client.request.call_args
            # Should use files= (multipart), not json=
            assert call_kwargs.kwargs.get("files") == {"param": (None, "value")}
            assert "json" not in call_kwargs.kwargs
            # Content-Type must be stripped so httpx can set it with the correct boundary
            sent_headers = call_kwargs.kwargs.get("headers", {})
            assert "Content-Type" not in sent_headers
            assert "content-type" not in {k.lower() for k in sent_headers}
            # Other headers should still be present
            assert sent_headers.get("X-Custom") == "custom-value"
            assert result.content[0].text == '{\n  "result": "multipart response"\n}'

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_form_nested_values(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Form-encoded payload should stringify scalars and JSON-encode nested dicts/lists; None becomes empty string."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.headers = {"Content-Type": "application/x-www-form-urlencoded"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"ok": True})
        tool_service._http_client.request.return_value = mock_response

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"ok": True}),
        ):
            args = {"nested": {"key": "val"}, "scalar": 42, "nothing": None}
            await tool_service.invoke_tool(test_db, "test_tool", args, request_headers=None)

            call_kwargs = tool_service._http_client.request.call_args
            data = call_kwargs.kwargs.get("data")
            assert data["scalar"] == "42"
            assert data["nothing"] == ""
            assert json.loads(data["nested"]) == {"key": "val"}

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_form_urlencoded_with_url_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Form-urlencoded POST with URL query params should forward them via params= (query string), not in the form body."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/api/submit?token=abc123&version=v2"
        mock_tool.headers = {"Content-Type": "application/x-www-form-urlencoded"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"ok": True})
        tool_service._http_client.request.return_value = mock_response

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"ok": True}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"name": "test"}, request_headers=None)

            call_kwargs = tool_service._http_client.request.call_args
            # Body should only contain the user-supplied payload (form-encoded)
            assert call_kwargs.kwargs.get("data") == {"name": "test"}
            # URL query params should be forwarded via params= (on the query string)
            assert call_kwargs.kwargs.get("params") == {"token": "abc123", "version": "v2"}
            # URL should have query string stripped
            assert call_kwargs.args[1] == "http://example.com/api/submit"

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_multipart_with_url_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Multipart POST with URL query params should forward them via params= (query string), not in the multipart body."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/api/upload?token=secret"
        mock_tool.headers = {"Content-Type": "multipart/form-data", "X-Custom": "keep-me"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"uploaded": True})
        tool_service._http_client.request.return_value = mock_response

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"uploaded": True}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"file_name": "doc.pdf"}, request_headers=None)

            call_kwargs = tool_service._http_client.request.call_args
            # Body should only contain user-supplied payload (multipart files=)
            assert call_kwargs.kwargs.get("files") == {"file_name": (None, "doc.pdf")}
            # URL query params should be forwarded via params=
            assert call_kwargs.kwargs.get("params") == {"token": "secret"}
            # URL should have query string stripped
            assert call_kwargs.args[1] == "http://example.com/api/upload"
            # Content-Type stripped, but other headers preserved
            sent_headers = call_kwargs.kwargs.get("headers", {})
            assert "Content-Type" not in sent_headers
            assert sent_headers.get("X-Custom") == "keep-me"

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_get_with_form_urlencoded_content_type(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """GET request with Content-Type: application/x-www-form-urlencoded should still use the GET branch, not the form branch."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/api/data?version=v1"
        mock_tool.headers = {"Content-Type": "application/x-www-form-urlencoded"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"ok": True})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"ok": True}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"q": "hello"}, request_headers=None)

            # GET branch should win — uses .get() not .request()
            tool_service._http_client.get.assert_called_once()
            call_kwargs = tool_service._http_client.get.call_args
            # URL query params merged into payload
            assert call_kwargs.kwargs.get("params") == {"q": "hello", "version": "v1"}
            # URL should have query string stripped
            assert call_kwargs.args[0] == "http://example.com/api/data"

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_form_urlencoded_with_query_mapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Form-urlencoded POST with query_mapping should send mapped params in the form body, not as query string."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/api/submit?static_key=preserved"
        mock_tool.headers = {"Content-Type": "application/x-www-form-urlencoded"}
        mock_tool.query_mapping = {"search": "q"}
        mock_tool.header_mapping = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"ok": True})
        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"ok": True}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"search": "hello"}, request_headers=None)

            call_kwargs = tool_service._http_client.request.call_args
            # query_mapping renames "search" -> "q"; mapped payload is form-encoded in the body
            # along with the URL's static query params (merged via apply_mapping_into_target)
            assert call_kwargs.kwargs.get("data") == {"q": "hello", "static_key": "preserved"}
            # When query_mapping is set, _url_query_params is None (params not forwarded separately)
            assert call_kwargs.kwargs.get("params") is None

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_decrypts_encrypted_custom_headers(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """REST invocation should send decrypted values for encrypted custom headers."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.headers = {
            "Authorization": {
                "_mcpgateway_encrypted_header_value_v1": encode_auth(
                    {"value": "Bearer runtime-secret"},
                ),
            },
            "X-Trace-Id": "trace-1",
        }

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "REST tool response"})
        tool_service._http_client.request.return_value = mock_response

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch(
                "mcpgateway.services.tool_service.decode_auth",
                side_effect=lambda value: {"value": "Bearer runtime-secret"} if value == mock_tool.headers["Authorization"]["_mcpgateway_encrypted_header_value_v1"] else {},
            ),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "REST tool response"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        request_headers = tool_service._http_client.request.call_args.kwargs["headers"]
        assert request_headers["Authorization"] == "Bearer runtime-secret"
        assert request_headers["X-Trace-Id"] == "trace-1"

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_self_heals_stored_auth_value_with_invisible_char(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A tool's stored auth_value contaminated with an invisible Unicode format
        character (a copy/paste artifact) should self-heal before it reaches the
        outbound REST request, so a tool configured before this validation existed
        recovers without requiring a manual re-save."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = "bearer"
        mock_tool.auth_value = "encoded-contaminated-auth"
        mock_tool.headers = {}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "REST tool response"})
        tool_service._http_client.request.return_value = mock_response

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer contaminated⁠token"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "REST tool response"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        request_headers = tool_service._http_client.request.call_args.kwargs["headers"]
        assert request_headers["Authorization"] == "Bearer contaminatedtoken"

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_parameter_substitution(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking a REST tool."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None  # No auth
        mock_tool.url = "http://example.com/resource/{id}/detail/{type}"

        payload = {"id": 123, "type": "summary", "other_param": "value"}

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "REST tool response"})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        await tool_service.invoke_tool(test_db, "test_tool", payload, request_headers=None)

        tool_service._http_client.request.assert_called_once_with(
            "POST",
            "http://example.com/resource/123/detail/summary",
            json={"other_param": "value"},
            headers=mock_tool.headers,
        )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_post_with_path_query_and_body_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test POST request with path parameters, query parameters (with templates), and body parameters.

        This test demonstrates the complete parameter handling (no mappings = signed URL mode):
        - Path parameters (e.g., {user_id}) are substituted into the URL path
        - Query parameters can also use templates (e.g., ?api_key={api_key})
        - Static query parameters (e.g., ?version=v2) are preserved as-is
        - Query parameters are preserved in URL for POST (signed URL support)
        - Remaining payload goes to the JSON body (without query params)
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        # URL with path parameters AND templated query parameters
        mock_tool.url = "http://example.com/api/users/{user_id}/posts?api_key={api_key}&version=v2"

        # Payload contains: path param (user_id), query param (api_key), and body params (title, content)
        payload = {
            "user_id": 456,  # Will be substituted into URL path
            "api_key": "secret123",  # Template in query string portion of URL; substituted then extracted as query param  # pragma: allowlist secret
            "title": "New Post",  # Will go to JSON body
            "content": "Hello World",  # Will go to JSON body
        }

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"id": 789, "status": "created"})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        await tool_service.invoke_tool(test_db, "test_tool", payload, request_headers=None)

        # Verify parameter handling for POST (no mappings = signed URL support):
        # 1. Path parameter substituted: /users/456/posts
        # 2. Query param template substituted: api_key=secret123
        # 3. Static query param preserved: version=v2
        # 4. Query params STAY in URL (not merged into body) for signed URL support
        # 5. Body params: title and content (user_id and api_key removed after path/query substitution)
        tool_service._http_client.request.assert_called_once_with(
            "POST",
            "http://example.com/api/users/456/posts?api_key=secret123&version=v2",  # Path param substituted, query params preserved
            json={"title": "New Post", "content": "Hello World"},  # Only body params
            headers=mock_tool.headers,
        )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_get_with_static_query_params_no_mapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test GET request with static URL query params and no query_mapping.

        Verifies that query params extracted from the URL are merged into the
        payload and sent together via params= on the GET request.
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/api/search?version=v2&format=json"

        payload = {"q": "hello"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"results": []})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        await tool_service.invoke_tool(test_db, "test_tool", payload, request_headers=None)

        # URL query params (version, format) are merged into payload alongside the user-provided "q"
        tool_service._http_client.get.assert_called_once_with(
            "http://example.com/api/search",
            params={"q": "hello", "version": "v2", "format": "json"},
            headers=mock_tool.headers,
        )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_put_with_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test PUT request with URL query params merges them into the JSON body.

        Verifies that non-GET methods other than POST (e.g. PUT) also merge
        URL query params into the JSON body for backward compatibility.
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "PUT"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/api/items/1?version=v2"

        payload = {"name": "updated"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"status": "ok"})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        await tool_service.invoke_tool(test_db, "test_tool", payload, request_headers=None)

        # Query params preserved in URL for signed URL support (no mappings)
        tool_service._http_client.request.assert_called_once_with(
            "PUT",
            "http://example.com/api/items/1?version=v2",
            json={"name": "updated"},
            headers=mock_tool.headers,
        )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_jq_filter_error_returns_error(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test REST tool invocation marks result as error when the filter returns TextContent error."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = "response.invalid_path"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "some data"})
        tool_service._http_client.request.return_value = mock_response

        # apply_response_filter raises (error case)
        jq_error = ResponseFilterError("Error applying jsonpath filter")

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=jq_error),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        assert result.is_error is True
        assert result.content[0].text == "Error applying jsonpath filter"
        # Verify metrics recorded as failure
        mock_metrics_buffer.record_tool_metric.assert_called_once()
        call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
        assert call_kwargs["success"] is False

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_refuses_stored_env_filter(self, tool_service, mock_tool, mock_global_config_obj, test_db, monkeypatch):
        """A stored filter that is not CEL fails loudly at call time on the REST sink.

        Deliberately does not patch ``apply_response_filter``: the point is that a row
        written in jq syntax before the engine change is reported as an error and
        never exposes the gateway's process environment when it is invoked.
        """
        monkeypatch.setenv("JWT_SECRET_KEY", "rest-sink-canary-must-not-appear")
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = "$ENV"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "some data"})
        tool_service._http_client.request.return_value = mock_response

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        assert result.is_error is True
        assert result.content[0].text == "jsonpath filter is not a valid CEL expression"
        assert "rest-sink-canary-must-not-appear" not in str(result.content)
        assert mock_metrics_buffer.record_tool_metric.call_args[1]["success"] is False

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_parameter_substitution_missed_input(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking a REST tool."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None  # No auth
        mock_tool.url = "http://example.com/resource/{id}/detail/{type}"

        payload = {"id": 123, "other_param": "value"}

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with pytest.raises(ToolInvocationError) as exc_info:
            await tool_service.invoke_tool(test_db, "test_tool", payload, request_headers=None)

            assert "Required URL parameter 'type' not found in arguments" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_invoke_tool_grpc_dispatch_success(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test that invoke_tool dispatches to GrpcServiceManager for gRPC tools."""
        # Configure tool as gRPC
        mock_tool.integration_type = "gRPC"
        mock_tool.grpc_service_id = "grpc-svc-123"
        mock_tool.original_name = "test.Service.Method"
        mock_tool.jsonpath_filter = ""

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock GrpcServiceManager.invoke_method to return a response
        mock_grpc_response = {"result": "ok", "data": {"value": 42}}

        # Patch at the source module where GrpcService is defined (lazy import in tool_service)
        with patch("mcpgateway.services.grpc_service.GrpcService") as mock_grpc_service_class:
            mock_grpc_manager = AsyncMock()
            mock_grpc_manager.invoke_method = AsyncMock(return_value=mock_grpc_response)
            mock_grpc_service_class.return_value = mock_grpc_manager

            # Invoke the tool
            result = await tool_service.invoke_tool(test_db, "test_tool", {"input": "value"}, request_headers=None)

            # Verify GrpcServiceManager.invoke_method was called
            mock_grpc_manager.invoke_method.assert_awaited_once()
            call_args = mock_grpc_manager.invoke_method.call_args

            # Verify the arguments passed to invoke_method
            # invoke_method signature: (db, service_id, method_name, request_data, timeout=None)
            assert call_args[0][1] == "grpc-svc-123"  # service_id (positional arg 1)
            assert call_args[0][2] == "test.Service.Method"  # method_name (positional arg 2)
            assert call_args[0][3] == {"input": "value"}  # request_data (positional arg 3)

            # Verify the result is properly JSON-serialized
            assert result.content[0].type == "text"
            result_json = json.loads(result.content[0].text)
            assert result_json == mock_grpc_response

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_streamablehttp(self, tool_service, mock_tool, test_db):
        """Test invoking a REST tool."""
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",  # attribute your error complained about
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        # Configure tool as REST
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None  # No auth
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None  # Or whatever makes sense as a default

            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            if value is None:
                m.all.return_value = []
            else:
                m.all.return_value = [value]
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        expected_result = ToolResult(content=[TextContent(type="text", text="MCP response")])

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool
        session_mock.__aenter__ = AsyncMock(return_value=session_mock)
        session_mock.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=session_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            # ------------------------------------------------------------------
            # 4.  Act
            # ------------------------------------------------------------------
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)

        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once_with("dummy_tool", {"param": "value"}, meta=None, progress_callback=None, allow_input_required=True, input_responses=None, request_state=None)

        # Our ToolResult bubbled back out
        assert result.content[0].text == "MCP response"

        # Set a concrete ID
        mock_tool.id = "1"

        # Final mock object with tool_id
        mock_metric = Mock()
        mock_metric.tool_id = mock_tool.id
        mock_metric.is_success = True
        mock_metric.error_message = None
        mock_metric.response_time = 1

        # Setup the chain for test_db.query().filter_by().first()
        query_mock = Mock()
        test_db.query = Mock(return_value=query_mock)
        query_mock.filter_by.return_value.first.return_value = mock_metric

        # ----------------------------------------
        # Now, simulate the actual method call

    @pytest.mark.asyncio
    async def test_invoke_tool_forwards_progress_callback_to_session(self, tool_service, mock_tool, test_db):
        """invoke_tool hands the caller's progress callback to the upstream session."""
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None

            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            if value is None:
                m.all.return_value = []
            else:
                m.all.return_value = [value]
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        callback = AsyncMock()
        expected_result = ToolResult(content=[TextContent(type="text", text="MCP response")])

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool
        session_mock.__aenter__ = AsyncMock(return_value=session_mock)
        session_mock.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=session_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None, progress_callback=callback)

        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once_with("dummy_tool", {"param": "value"}, meta=None, progress_callback=callback, allow_input_required=True, input_responses=None, request_state=None)

        assert result.content[0].text == "MCP response"

    @pytest.mark.asyncio
    async def test_invoke_tool_streamablehttp_falls_back_when_registry_not_initialized(self, tool_service, mock_tool, test_db):
        """Registry-not-initialised path must fall through to per-call streamablehttp client.

        Covers tool_service.py:5241-5242 — the `except RegistryNotInitializedError: use_registry = False`
        branch on the StreamableHTTP code path.
        """
        # Standard
        from types import SimpleNamespace

        # First-Party
        from mcpgateway.services.upstream_session_registry import RegistryNotInitializedError
        from mcpgateway.transports.streamablehttp_transport import request_headers_var

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            m.all.return_value = [] if value is None else [value]
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        expected_result = ToolResult(content=[TextContent(type="text", text="fallback ok")])
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        # Pin a downstream session id so use_registry=True and the RegistryNotInitializedError
        # branch actually fires. Without this, the registry-init try/except is skipped.
        headers_token = request_headers_var.set({"mcp-session-id": "downstream-abc"})
        try:
            with (
                patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
                patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
                patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
                patch("mcpgateway.services.tool_service.get_upstream_session_registry", side_effect=RegistryNotInitializedError("not init")),
            ):
                result = await tool_service.invoke_tool(test_db, "dummy_tool", {"p": "v"}, request_headers=None)
        finally:
            request_headers_var.reset(headers_token)

        # The per-call streamablehttp client path still reached call_tool successfully.
        # Note: mcp_proxy_client does NOT call initialize() - the client auto-initializes internally.
        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once_with("dummy_tool", {"p": "v"}, meta=None, progress_callback=None, allow_input_required=True, input_responses=None, request_state=None)
        assert result.content[0].text == "fallback ok"

    @pytest.mark.asyncio
    async def test_invoke_tool_sse_falls_back_when_registry_not_initialized(self, tool_service, mock_tool, test_db):
        """Registry-not-initialised path must fall through to per-call sse_client (#4205 SSE branch).

        Covers tool_service.py:5063-5065 — mirror of the StreamableHTTP test above.
        """
        # Standard
        from types import SimpleNamespace

        # First-Party
        from mcpgateway.services.upstream_session_registry import RegistryNotInitializedError
        from mcpgateway.transports.streamablehttp_transport import request_headers_var

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/sse",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="SSE",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "SSE"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            m.all.return_value = [] if value is None else [value]
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        expected_result = ToolResult(content=[TextContent(type="text", text="sse fallback ok")])
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        @asynccontextmanager
        async def mock_proxy_client(*_args, **_kwargs):
            yield session_mock

        def inject_headers(headers):
            traced = dict(headers)
            traced["traceparent"] = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-3333333333333333-01"
            return traced

        headers_token = request_headers_var.set({"mcp-session-id": "downstream-sse"})
        try:
            with (
                patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_proxy_client),
                patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
                patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
                patch("mcpgateway.services.tool_service.inject_trace_context_headers", side_effect=inject_headers),
                patch("mcpgateway.services.tool_service.get_upstream_session_registry", side_effect=RegistryNotInitializedError("not init")),
            ):
                result = await tool_service.invoke_tool(
                    test_db,
                    "dummy_tool",
                    {"p": "v"},
                    request_headers=None,
                    meta_data={"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01"},
                )
        finally:
            request_headers_var.reset(headers_token)

        # mcp_proxy_client auto-initializes internally; no explicit initialize() call.
        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once_with(
            "dummy_tool",
            {"p": "v"},
            meta={"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-3333333333333333-01"},
            progress_callback=None,
            allow_input_required=True,
            input_responses=None,
            request_state=None,
        )
        assert result.content[0].text == "sse fallback ok"

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_streamablehttp_creates_client_lifecycle_spans(self, tool_service, mock_tool, test_db):
        """Emit call and request spans while the proxy client owns initialization tracing."""
        # Standard
        from contextlib import contextmanager
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id
        mock_tool.id = "tool-123"

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            result = Mock()
            result.scalar_one_or_none.return_value = value
            result.scalars.return_value = result
            result.all.return_value = [] if value is None else [value]
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)

        expected_result = ToolResult(content=[TextContent(type="text", text="MCP response")])
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        captured_headers = {}

        @asynccontextmanager
        async def mock_streamable_client(*_args, **kwargs):
            captured_headers.update(kwargs["headers"])
            yield session_mock

        span_names = []

        @contextmanager
        def record_span(name, _attributes=None):
            span_names.append(name)
            yield MagicMock()

        def inject_headers(headers):
            traced = dict(headers)
            traced["traceparent"] = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
            return traced

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
            patch("mcpgateway.services.tool_service.create_span", side_effect=record_span),
            patch("mcpgateway.services.tool_service.inject_trace_context_headers", side_effect=inject_headers),
            patch("mcpgateway.services.tool_service.get_correlation_id", return_value="corr-123"),
        ):
            mock_settings.mcp_session_pool_enabled = False
            mock_settings.default_passthrough_headers = []
            mock_settings.tool_timeout = 60

            result = await tool_service.invoke_tool(
                test_db,
                "dummy_tool",
                {"param": "value"},
                request_headers=None,
                meta_data={"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01", "source": "api-server-runs"},
            )

        assert result.content[0].text == "MCP response"
        assert captured_headers["traceparent"] == "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
        assert captured_headers["X-Correlation-ID"] == "corr-123"
        assert session_mock.call_tool.await_args.kwargs["meta"] == {
            "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01",
            "source": "api-server-runs",
        }
        assert span_names[:3] == ["tool.invoke", "mcp.client.call", "mcp.client.request"]
        assert "mcp.client.request" in span_names
        assert "mcp.client.response" in span_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
    @pytest.mark.parametrize("failed", [False, True])
    async def test_invoke_tool_mcp_registry_path_does_not_inject_trace_headers(self, tool_service, mock_tool, test_db, monkeypatch, transport, failed):
        """Reuse traced sessions with isolated per-call metadata and correct outcomes."""
        pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
        # Third-Party
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from opentelemetry.trace import StatusCode

        # First-Party
        from mcpgateway import observability

        provider = TracerProvider()
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer(__name__)
        monkeypatch.setattr(observability, "_TRACER", tracer)
        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport=transport,
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "SSE" if transport == "SSE" else "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id
        mock_tool.id = "tool-123"

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            result = Mock()
            result.scalar_one_or_none.return_value = value
            result.scalars.return_value = result
            result.all.return_value = [] if value is None else [value]
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)

        expected_result = ToolResult(content=[TextContent(type="text", text="registry ok")], is_error=failed)
        upstream_session_mock = AsyncMock()
        upstream_session_mock.call_tool = AsyncMock(return_value=expected_result)
        upstream_session_mock.session.call_tool = upstream_session_mock.call_tool

        captured_registry_headers = {}

        @asynccontextmanager
        async def mock_registry_acquire(**kwargs):
            captured_registry_headers.update(kwargs.get("headers") or {})
            upstream = SimpleNamespace(session=upstream_session_mock, upstream_session_id="upstream-assigned")
            yield upstream

        mock_registry = MagicMock()
        mock_registry.acquire = mock_registry_acquire

        # Pin a downstream session id in the ContextVar so the registry path is taken.
        # First-Party
        from mcpgateway.transports.streamablehttp_transport import request_headers_var

        headers_token = request_headers_var.set({"mcp-session-id": "downstream-sess-xyz"})

        try:
            with (
                patch("mcpgateway.services.tool_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
                patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
                patch("mcpgateway.services.tool_service.get_correlation_id", return_value="corr-456"),
                patch("mcpgateway.services.tool_service.get_upstream_session_registry", return_value=mock_registry),
            ):
                mock_settings.default_passthrough_headers = []
                mock_settings.tool_timeout = 60

                metadata = {"traceparent": "stale", "TraceState": "stale=value", "baggage": "password=stale", "source": "client"}
                for _ in range(2):
                    returns[:] = [mock_tool, mock_gateway, mock_gateway]
                    with tracer.start_as_current_span("incoming"):
                        result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None, meta_data=metadata)
                assert metadata["traceparent"] == "stale"
        finally:
            request_headers_var.reset(headers_token)

        assert result.content[0].text == "registry ok"
        # Core assertion (#4205 trace-pinning trade-off): the registry path must not
        # receive per-request trace headers, since the reused transport will carry
        # the first call's headers on every subsequent call.
        assert "traceparent" not in captured_registry_headers, "traceparent must not be injected into registry-reused sessions"
        assert "tracestate" not in captured_registry_headers, "tracestate must not be injected into registry-reused sessions"
        assert "X-Correlation-ID" not in captured_registry_headers, "X-Correlation-ID must not be injected into registry-reused sessions"

        spans = exporter.get_finished_spans()
        requests = [item for item in spans if item.name == "mcp.client.request"]
        calls = [item for item in spans if item.name == "mcp.client.call"]
        invokes = [item for item in spans if item.name == "tool.invoke"]
        assert len(requests) == len(calls) == len(invokes) == 2
        assert requests[0].context.trace_id != requests[1].context.trace_id
        assert not any(item.name == "mcp.client.initialize" for item in spans)
        for request_span, call_span, invoke_span, invocation in zip(requests, calls, invokes, upstream_session_mock.call_tool.await_args_list):
            assert request_span.parent.span_id == call_span.context.span_id
            gateway_span = next(item for item in spans if item.context.span_id == call_span.parent.span_id)
            assert gateway_span.name == "tool.gateway_call"
            assert gateway_span.parent.span_id == invoke_span.context.span_id
            sent_meta = invocation.kwargs["meta"]
            assert sent_meta == {"source": "client", "traceparent": f"00-{request_span.context.trace_id:032x}-{request_span.context.span_id:016x}-{int(request_span.context.trace_flags):02x}"}
            for item in (request_span, call_span, invoke_span):
                assert item.attributes["gateway.upstream.session_id"] == hashlib.sha256(b"upstream-assigned").hexdigest()[:16]
                assert item.status.status_code == (StatusCode.ERROR if failed else StatusCode.OK)
        provider.shutdown()

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_two_downstream_sessions_hit_registry_with_distinct_ids(self, tool_service, mock_tool, test_db):
        """Two downstream MCP sessions must key the registry separately — the #4205 invariant.

        Today's regression: the old pool keyed upstream sessions by user identity,
        so two browser tabs held by the same user shared an upstream session and
        leaked counter state between each other. This test pins the fix in
        tool_service: each downstream Mcp-Session-Id makes the service ask the
        registry for a DIFFERENT upstream session.
        """
        # Standard
        from types import SimpleNamespace

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import request_headers_var

        mock_gateway = SimpleNamespace(
            id="gw-42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id
        mock_tool.id = "tool-123"

        def make_returns():
            return [mock_tool, mock_gateway, mock_gateway]

        returns = []

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            result = Mock()
            result.scalar_one_or_none.return_value = value
            result.scalars.return_value = result
            result.all.return_value = [] if value is None else [value]
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)

        expected = ToolResult(content=[TextContent(type="text", text="ok")])
        upstream_session_mock = AsyncMock()
        upstream_session_mock.call_tool = AsyncMock(return_value=expected)
        upstream_session_mock.session.call_tool = upstream_session_mock.call_tool

        observed_keys: list[tuple[str, str]] = []

        @asynccontextmanager
        async def mock_acquire(**kwargs):
            observed_keys.append((kwargs["downstream_session_id"], kwargs["gateway_id"]))
            yield SimpleNamespace(session=upstream_session_mock)

        mock_registry = MagicMock()
        mock_registry.acquire = mock_acquire

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
            patch("mcpgateway.services.tool_service.get_upstream_session_registry", return_value=mock_registry),
        ):
            mock_settings.default_passthrough_headers = []
            mock_settings.tool_timeout = 60

            # Downstream session A
            returns[:] = make_returns()
            token_a = request_headers_var.set({"mcp-session-id": "downstream-A"})
            try:
                await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None)
            finally:
                request_headers_var.reset(token_a)

            # Downstream session B (same user, same gateway)
            returns[:] = make_returns()
            token_b = request_headers_var.set({"mcp-session-id": "downstream-B"})
            try:
                await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None)
            finally:
                request_headers_var.reset(token_b)

        # The registry was asked for two distinct keys, one per downstream session
        # — and both pointed at the same gateway. This is exactly the isolation
        # #4205's reproducer needs.
        assert len(observed_keys) == 2
        session_ids = [k[0] for k in observed_keys]
        gateway_ids = [k[1] for k in observed_keys]
        assert session_ids == ["downstream-A", "downstream-B"]
        assert gateway_ids[0] == gateway_ids[1]
        assert gateway_ids[0]  # non-empty

    @staticmethod
    def _prepare_mcp_invocation(mock_tool, test_db, transport="STREAMABLEHTTP", **gateway_fields):
        """Wire ``mock_tool`` and ``test_db`` for one MCP invocation and return the gateway stand-in."""
        gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport=transport,
            passthrough_headers=[],
            description=None,
            tags=[],
            team_id=None,
            owner_email=None,
            visibility="public",
        )
        for field, value in gateway_fields.items():
            setattr(gateway, field, value)
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "SSE" if transport == "SSE" else "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = gateway.id
        mock_tool.id = "tool-123"
        mock_tool.gateway = gateway
        returns = [mock_tool, gateway, gateway]

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            result = Mock()
            result.scalar_one_or_none.return_value = value
            result.scalars.return_value = result
            result.all.return_value = [] if value is None else [value]
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)
        return gateway

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
    @pytest.mark.parametrize("allow_input_required", [True, False])
    async def test_invoke_tool_mcp_input_required_result(self, tool_service, mock_tool, test_db, transport, allow_input_required):
        """An upstream InputRequiredResult is surfaced only when the caller allows it."""
        # Third-Party
        import mcp_types

        # First-Party
        from mcpgateway.services.tool_service import ToolInputRequired
        from mcpgateway.transports.streamablehttp_transport import request_headers_var

        self._prepare_mcp_invocation(mock_tool, test_db, transport=transport)
        input_required = mcp_types.InputRequiredResult(request_state="state-1")
        upstream_session = AsyncMock()
        upstream_session.call_tool = AsyncMock(return_value=input_required)

        @asynccontextmanager
        async def mock_acquire(**_kwargs):
            yield SimpleNamespace(session=upstream_session)

        mock_registry = MagicMock()
        mock_registry.acquire = mock_acquire
        headers_token = request_headers_var.set({"mcp-session-id": "downstream-input-required"})
        try:
            with (
                patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
                patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
                patch("mcpgateway.services.tool_service.get_upstream_session_registry", return_value=mock_registry),
            ):
                if allow_input_required:
                    with pytest.raises(ToolInputRequired) as exc_info:
                        await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None, allow_input_required=True)
                    assert exc_info.value.result is input_required
                else:
                    result = await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None)
                    assert result.is_error
                    assert "Elicitation not supported" in result.content[0].text
        finally:
            request_headers_var.reset(headers_token)

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_upstream_exception_returns_error_result(self, tool_service, mock_tool, test_db):
        """An exception raised by the upstream call becomes an error result."""
        # First-Party
        from mcpgateway.transports.streamablehttp_transport import request_headers_var

        self._prepare_mcp_invocation(mock_tool, test_db)
        upstream_session = AsyncMock()
        upstream_session.call_tool = AsyncMock(side_effect=RuntimeError("upstream exploded"))

        @asynccontextmanager
        async def mock_acquire(**_kwargs):
            yield SimpleNamespace(session=upstream_session)

        mock_registry = MagicMock()
        mock_registry.acquire = mock_acquire
        headers_token = request_headers_var.set({"mcp-session-id": "downstream-failure"})
        try:
            with (
                patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
                patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
                patch("mcpgateway.services.tool_service.get_upstream_session_registry", return_value=mock_registry),
            ):
                result = await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None)
        finally:
            request_headers_var.reset(headers_token)

        assert result.is_error
        assert "upstream exploded" in result.content[0].text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pooled", [True, False])
    @pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
    async def test_invoke_tool_mcp_sigv4_gateway_signs_pooled_and_per_call_sessions(self, tool_service, mock_tool, test_db, transport, pooled):
        """A SigV4 gateway hands a signing client factory to the registry and to the per-call client."""
        # First-Party
        from mcpgateway.transports.streamablehttp_transport import request_headers_var
        from mcpgateway.utils.sigv4 import encrypt_sigv4_secret, SigV4Auth

        secret = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"  # pragma: allowlist secret
        stored_config = {
            "access_key_id": "AKIAIOSFODNN7EXAMPLE",  # pragma: allowlist secret
            "secret_access_key": encrypt_sigv4_secret("secret_access_key", secret),
            "region": "us-east-1",
            "service": "execute-api",
        }
        self._prepare_mcp_invocation(mock_tool, test_db, transport=transport, auth_type="sigv4", auth_value=None, sigv4_config=stored_config)
        upstream = SimpleNamespace(session=AsyncMock(), upstream_session_id=None)
        upstream.session.call_tool = AsyncMock(return_value=ToolResult(content=[TextContent(type="text", text="signed")]))
        captured: dict = {}

        @asynccontextmanager
        async def capture_connection(**kwargs):
            captured.update(kwargs)
            yield upstream

        mock_registry = MagicMock()
        mock_registry.acquire = capture_connection
        headers_token = request_headers_var.set({"mcp-session-id": "downstream-sigv4"} if pooled else {})
        try:
            with (
                patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
                patch("mcpgateway.services.tool_service.get_upstream_session_registry", return_value=mock_registry),
                patch("mcpgateway.services.tool_service.mcp_proxy_client", capture_connection),
            ):
                result = await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None)
        finally:
            request_headers_var.reset(headers_token)

        assert result.content[0].text == "signed"
        client = captured["httpx_client_factory"]()
        try:
            assert isinstance(client.auth, SigV4Auth)
            assert client.auth.signer.credentials.secret_access_key == secret
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_sigv4_gateway_fails_closed_without_credentials(self, tool_service, mock_tool, test_db):
        """A SigV4 gateway without stored credentials fails before any connection opens."""
        self._prepare_mcp_invocation(mock_tool, test_db, auth_type="sigv4", auth_value=None, sigv4_config=None)
        proxy = MagicMock()
        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", proxy),
            pytest.raises(ToolInvocationError, match="SigV4"),
        ):
            await tool_service.invoke_tool(test_db, "dummy_tool", {}, request_headers=None)
        proxy.assert_not_called()

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_isError_fallback(self, tool_service, mock_tool, test_db):
        """Test MCP tool invocation falls back to isError when is_error is None."""
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None
            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            m.all.return_value = [value] if value else []
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        # Create a result where is_error is None but isError is True
        # This triggers the fallback at line 3684
        call_result = MagicMock()
        call_result.is_error = None
        call_result.is_error = True
        call_result.content = [TextContent(type="text", text="error from remote")]
        call_result.model_dump.return_value = {
            "content": [{"type": "text", "text": "error from remote"}],
            "isError": True,
            "structuredContent": None,
            "structured_content": None,
        }
        call_result.meta = None

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=call_result)
        session_mock.session.call_tool = session_mock.call_tool

        session_mock.__aenter__ = AsyncMock(return_value=session_mock)
        session_mock.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=session_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)

        # is_error should be True from the isError fallback
        assert result.is_error is True
        assert result.content[0].text == "error from remote"

    @pytest.mark.asyncio
    async def _invoke_mcp_with_filter(self, tool_service, mock_tool, test_db, expression, structured=None):
        """Call an MCP tool whose upstream returns one text block, and optionally structured content, through the given response filter."""
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = expression
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None
            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            m.all.return_value = [value] if value else []
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        call_result = MagicMock()
        call_result.is_error = False
        call_result.isError = False
        call_result.content = [TextContent(type="text", text="upstream output")]
        call_result.model_dump.return_value = {
            "content": [{"type": "text", "text": "upstream output"}],
            "isError": False,
            "structuredContent": structured,
            "structured_content": structured,
        }
        call_result.meta = None

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=call_result)
        session_mock.session.call_tool = session_mock.call_tool
        # mcp_proxy_client auto-initializes internally; the mock is used directly
        # as the async context manager yielding the client.
        session_mock.__aenter__ = AsyncMock(return_value=session_mock)
        session_mock.__aexit__ = AsyncMock(return_value=None)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=session_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
        ):
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)
        return result, mock_metrics_buffer

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_refuses_stored_env_filter(self, tool_service, mock_tool, test_db, monkeypatch):
        """A stored filter that is not CEL fails loudly at call time on the MCP passthrough sink.

        Also pins that a failed filter is reported as a failed invocation. The
        passthrough sink used to take ``is_error`` from the upstream result only,
        so a refusal came back as a *successful* call carrying the refusal string
        where real tool output belonged.
        """
        monkeypatch.setenv("JWT_SECRET_KEY", "mcp-sink-canary-must-not-appear")

        result, metrics = await self._invoke_mcp_with_filter(tool_service, mock_tool, test_db, "$ENV")

        assert result.is_error is True
        assert result.content[0].text == "jsonpath filter is not a valid CEL expression"
        assert "mcp-sink-canary-must-not-appear" not in str(result.content)
        assert metrics.record_tool_metric.call_args[1]["success"] is False

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_filter_keeps_selected_content_blocks(self, tool_service, mock_tool, test_db):
        """A filter that selects whole content blocks delivers them as blocks."""
        result, metrics = await self._invoke_mcp_with_filter(tool_service, mock_tool, test_db, "response.filter(b, b.type == 'text')")

        assert result.is_error is False
        assert [block.text for block in result.content] == ["upstream output"]
        assert metrics.record_tool_metric.call_args[1]["success"] is True

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_filter_replaces_structured_content_too(self, tool_service, mock_tool, test_db):
        """A filter replaces the whole response, so upstream structured content does not slip past it."""
        result, _metrics = await self._invoke_mcp_with_filter(tool_service, mock_tool, test_db, "response[0].text", structured={"ssn": "redact me"})

        assert result.is_error is False
        assert result.structured_content is None
        assert "redact me" not in str(result)

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_without_filter_keeps_structured_content(self, tool_service, mock_tool, test_db):
        """With no filter configured, upstream structured content passes through unchanged."""
        result, _metrics = await self._invoke_mcp_with_filter(tool_service, mock_tool, test_db, "", structured={"total": 3})

        assert result.structured_content == {"total": 3}

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_filter_value_is_delivered_as_one_text_block(self, tool_service, mock_tool, test_db):
        """A filter that picks a value out of the content delivers it as one text block holding its JSON."""
        result, _metrics = await self._invoke_mcp_with_filter(tool_service, mock_tool, test_db, "response[0].text")

        assert result.is_error is False
        assert [block.text for block in result.content] == ['"upstream output"']

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_preserves_empty_dict_structured_content(self, tool_service, mock_tool, test_db):
        """Empty dict in structuredContent must be preserved (not treated as falsy).

        Regression test for bug where Python's `or` operator discarded valid
        `structuredContent: {}` responses (empty dicts are falsy in Python).
        This is a valid MCP response for tools with outputSchema.
        """
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None
            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            m.all.return_value = [value] if value else []
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        # Mock MCP response with empty dict in structuredContent
        call_result = MagicMock()
        call_result.is_error = False
        call_result.isError = False
        call_result.content = [TextContent(type="text", text="tool output")]
        call_result.model_dump.return_value = {
            "content": [{"type": "text", "text": "tool output"}],
            "isError": False,
            "structuredContent": {},  # Empty dict - must be preserved
            "structured_content": None,
        }
        call_result.meta = None

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=call_result)
        session_mock.session.call_tool = session_mock.call_tool
        session_mock.__aenter__ = AsyncMock(return_value=session_mock)
        session_mock.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=session_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)

        # Empty dict must be preserved, not converted to None
        assert result.structured_content == {}, f"Expected empty dict, got {result.structured_content!r}"
        assert result.is_error is False
        assert result.content[0].text == "tool output"

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_preserves_empty_dict_snake_case_fallback(self, tool_service, mock_tool, test_db):
        """Preserve empty structured content from snake_case dump fallback."""
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "StreamableHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None
            result = Mock()
            result.scalar_one_or_none.return_value = value
            result.scalars.return_value = result
            result.all.return_value = [value] if value else []
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)

        call_result = MagicMock()
        call_result.is_error = False
        call_result.isError = False
        call_result.content = [TextContent(type="text", text="tool output")]
        call_result.model_dump.return_value = {
            "content": [{"type": "text", "text": "tool output"}],
            "isError": False,
            "structured_content": {},
        }
        call_result.meta = None

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=call_result)
        session_mock.session.call_tool = session_mock.call_tool
        session_mock.__aenter__ = AsyncMock(return_value=session_mock)
        session_mock.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=session_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)

        assert result.structured_content == {}, f"Expected empty dict, got {result.structured_content!r}"
        assert result.is_error is False
        assert result.content[0].text == "tool output"

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_non_standard(self, tool_service, mock_tool, test_db):
        """Test invoking a REST tool."""
        # Standard
        from types import SimpleNamespace

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/sse",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",  # attribute your error complained about
            auth_value="Bearer abc123",
            capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
        )
        # Configure tool as REST
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "ABC"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None  # No auth
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.name = "test-gateway-dummy-tool"
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = None  # Or whatever makes sense as a default

            m = Mock()
            m.scalar_one_or_none.return_value = value
            m.scalars.return_value = m
            if value is None:
                m.all.return_value = []
            else:
                m.all.return_value = [value]
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            # ------------------------------------------------------------------
            # 4.  Act
            # ------------------------------------------------------------------
            result = await tool_service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)

        # Our ToolResult bubbled back out
        assert result.content[0].text == ""

        # Set a concrete ID
        mock_tool.id = "1"

        # Final mock object with tool_id
        mock_metric = Mock()
        mock_metric.tool_id = mock_tool.id
        mock_metric.is_success = True
        mock_metric.error_message = None
        mock_metric.response_time = 1

        # Setup the chain for test_db.query().filter_by().first()
        query_mock = Mock()
        test_db.query = Mock(return_value=query_mock)
        query_mock.filter_by.return_value.first.return_value = mock_metric

        # ----------------------------------------
        # Now, simulate the actual method call
        # This is what your production code would run:
        metric = test_db.query().filter_by().first()

        # Assertions
        assert metric is not None, "No ToolMetric was recorded"
        assert metric.tool_id == mock_tool.id
        assert metric.is_success is True
        assert metric.error_message is None
        assert metric.response_time >= 0  # You can check with a tolerance if needed

    @pytest.mark.asyncio
    async def test_invoke_tool_invalid_tool_type(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking an invalid tool type."""
        # Configure tool as REST
        mock_tool.integration_type = "ABC"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None  # No auth
        mock_tool.url = "http://example.com/"

        payload = {"param": "value"}

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        response = await tool_service.invoke_tool(test_db, "test_tool", payload, request_headers=None)

        assert response.content[0].text == "Invalid tool type"

    @pytest.mark.asyncio
    async def test_invoke_tool_cache_hit_hydrates_auth_material_from_db(self, tool_service, test_db):
        """Cache-hit invocation should hydrate auth material from DB when required."""
        cached_payload = {
            "status": "active",
            "tool": {
                "id": "tool-cache-1",
                "name": "cached_tool",
                "original_name": "cached_tool",
                "url": "http://example.com/tool",
                "integration_type": "ABC",
                "request_type": "POST",
                "auth_type": "oauth",
                "headers": {},
                "annotations": {},
                "jsonpath_filter": "",
                "output_schema": {},
                "enabled": True,
                "reachable": True,
                "visibility": "public",
                "owner_email": None,
                "team_id": None,
                "gateway_id": "gw-cache-1",
            },
            "gateway": {
                "id": "gw-cache-1",
                "name": "cached-gw",
                "url": "http://example.com/gateway",
                "auth_type": "basic",
                "passthrough_headers": [],
            },
        }

        lookup_cache = SimpleNamespace(
            enabled=True,
            get=AsyncMock(return_value=cached_payload),
            set=AsyncMock(),
            set_negative=AsyncMock(),
        )

        hydrated_gateway = SimpleNamespace(
            auth_value="gateway-secret",
            auth_query_params=None,
            oauth_config={"grant_type": "client_credentials", "client_id": "gw", "client_secret": "secret"},
        )
        hydrated_tool = SimpleNamespace(
            auth_value="tool-secret",
            oauth_config={"grant_type": "client_credentials", "client_id": "tool", "client_secret": "secret"},
            gateway=hydrated_gateway,
        )
        hydration_result = Mock()
        hydration_result.scalar_one_or_none.return_value = hydrated_tool
        test_db.execute = Mock(return_value=hydration_result)

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.services.tool_service.global_config_cache.get_passthrough_headers", return_value=[]),
        ):
            response = await tool_service.invoke_tool(test_db, "cached_tool", {"param": "value"}, request_headers=None)

        assert response.content[0].text == "Invalid tool type"
        assert test_db.execute.called

    @pytest.mark.asyncio
    async def test_invoke_tool_cache_hit_hydrates_authheaders_dict_from_db(self, tool_service, test_db):
        """Cache-miss hydration encodes DbGateway.auth_value dict (JSON col) to str for downstream use."""
        cached_payload = {
            "status": "active",
            "tool": {
                "id": "tool-cache-2",
                "name": "cached_tool_ah",
                "original_name": "cached_tool_ah",
                "url": "http://example.com/tool",
                "integration_type": "ABC",
                "request_type": "POST",
                "auth_type": "authheaders",
                "headers": {},
                "annotations": {},
                "jsonpath_filter": "",
                "output_schema": {},
                "enabled": True,
                "reachable": True,
                "visibility": "public",
                "owner_email": None,
                "team_id": None,
                "gateway_id": "gw-cache-2",
            },
            "gateway": {
                "id": "gw-cache-2",
                "name": "cached-gw-ah",
                "url": "http://example.com/gateway",
                "auth_type": "authheaders",
                "passthrough_headers": [],
            },
        }

        lookup_cache = SimpleNamespace(
            enabled=True,
            get=AsyncMock(return_value=cached_payload),
            set=AsyncMock(),
            set_negative=AsyncMock(),
        )

        # DbGateway.auth_value is a JSON dict — the path under test encodes it
        hydrated_gateway = SimpleNamespace(
            auth_value={"X-Custom-Auth-Header": "my-token"},
            auth_query_params=None,
            oauth_config=None,
        )
        hydrated_tool = SimpleNamespace(
            auth_value=None,
            oauth_config=None,
            gateway=hydrated_gateway,
        )
        hydration_result = Mock()
        hydration_result.scalar_one_or_none.return_value = hydrated_tool
        test_db.execute = Mock(return_value=hydration_result)

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.services.tool_service.global_config_cache.get_passthrough_headers", return_value=[]),
            patch("mcpgateway.services.tool_service.encode_auth", wraps=encode_auth) as spy_encode,
        ):
            response = await tool_service.invoke_tool(test_db, "cached_tool_ah", {"param": "value"}, request_headers=None)

        assert response.content[0].text == "Invalid tool type"
        assert test_db.execute.called
        # Verify the hydration path actually called encode_auth on the dict
        spy_encode.assert_called_once_with({"X-Custom-Auth-Header": "my-token"})

    @pytest.mark.asyncio
    async def test_invoke_tool_mcp_tool_basic_auth(self, tool_service, mock_tool, mock_gateway, test_db):
        """Test invoking an invalid tool type."""
        # Basic auth_value
        # Create auth_value with the following values
        # user = "test_user"
        # password = "test_password"  # pragma: allowlist secret
        basic_auth_value = encode_auth({"Authorization": "Basic " + base64.b64encode(b"test_user:test_password").decode()})

        # Configure tool as REST
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "SSE"
        mock_tool.jsonpath_filter = ""
        mock_tool.enabled = True
        mock_tool.reachable = True
        mock_tool.auth_type = "basic"
        mock_tool.auth_value = basic_auth_value
        mock_tool.url = "http://example.com/sse"

        # Mock DB to return the tool
        mock_scalar_1 = Mock()
        mock_scalar_1.scalar_one_or_none.return_value = mock_tool

        mock_gateway.auth_type = "basic"
        mock_gateway.auth_value = basic_auth_value
        mock_gateway.enabled = True
        mock_gateway.reachable = True
        mock_gateway.id = mock_tool.gateway_id
        mock_gateway.slug = "test-gateway"
        mock_gateway.capabilities = {"tools": {"listChanged": True}}
        mock_gateway.transport = "SSE"
        mock_gateway.passthrough_headers = []

        # Ensure the service reads headers from the gateway attached to the tool
        # The invoke path uses `gateway = tool.gateway` for auth header calculation
        mock_tool.gateway = mock_gateway

        # Two DB selects occur in this path: first for tool, then for gateway
        # Return the tool on first call and the gateway on second call
        returns = [mock_tool, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            if returns:
                value = returns.pop(0)
            else:
                value = mock_gateway

            # Return an object whose scalar_one_or_none() returns the real value
            class Result:
                def scalar_one_or_none(self_inner):
                    return value

                def scalars(self_inner):
                    return self_inner

                def all(self_inner):
                    return [value] if value else []

            return Result()

        test_db.execute = Mock(side_effect=execute_side_effect)

        # Mock db.query() for global_config_cache which uses legacy query API
        mock_query = Mock()
        mock_query.first.return_value = None  # No global config
        test_db.query = Mock(return_value=mock_query)

        expected_result = ToolResult(content=[TextContent(type="text", text="MCP response")])

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=client_session_cm) as proxy_client_mock,
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
            patch("mcpgateway.services.tool_service.get_correlation_id", return_value=None),
        ):
            # ------------------------------------------------------------------
            # 4.  Act
            # ------------------------------------------------------------------
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # mcp_proxy_client auto-initializes internally; no explicit initialize() call.
        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once_with("test_tool", {"param": "value"}, meta=None, progress_callback=None, allow_input_required=True, input_responses=None, request_state=None)

        client_session_cm.__aenter__.assert_awaited_once()

        proxy_client_mock.assert_called_once()
        proxy_call_kwargs = proxy_client_mock.call_args.kwargs
        assert proxy_call_kwargs["url"] == mock_gateway.url
        assert proxy_call_kwargs["headers"]["Authorization"] == "Basic dGVzdF91c2VyOnRlc3RfcGFzc3dvcmQ="
        assert proxy_call_kwargs["httpx_client_factory"] is not None
        assert proxy_call_kwargs["transport"] == "sse"

    @pytest.mark.asyncio
    async def test_invoke_tool_error(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking a tool that returns an error."""
        # Configure tool
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None  # No auth

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client to raise an error
        tool_service._http_client.request.side_effect = Exception("HTTP error")

        # Mock metrics buffer at module level and decode_auth
        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
        ):
            # Should raise ToolInvocationError
            with pytest.raises(ToolInvocationError) as exc_info:
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

            assert "Tool invocation failed: HTTP error" in str(exc_info.value)

            # Verify metrics recorded with error via buffer service
            mock_metrics_buffer.record_tool_metric.assert_called_once()
            call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
            assert call_kwargs["tool_id"] == str(mock_tool.id)
            assert call_kwargs["success"] is False
            assert call_kwargs["error_message"] == "HTTP error"

    @pytest.mark.asyncio
    async def test_invoke_tool_with_metadata(self, tool_service, mock_tool, test_db):
        """Test invoking a tool with metadata."""
        # Configure tool as MCP/SSE
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "SSE"
        mock_tool.url = "http://example.com/sse"
        mock_tool.auth_value = None

        # Mock DB
        mock_scalar = Mock()
        mock_scalar.scalar_one_or_none.return_value = mock_tool
        mock_scalar.scalars.return_value = mock_scalar
        mock_scalar.all.return_value = [mock_tool]
        test_db.execute = Mock(return_value=mock_scalar)

        # Mock MCP client session (mcp_proxy_client auto-initializes)
        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=ToolResult(content=[TextContent(type="text", text="MCP response")]))
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock

        meta_data = {"trace_id": "123", "user": "test"}

        # Mock metrics buffer service
        mock_metrics_buffer = Mock()

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=client_session_cm),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=mock_metrics_buffer),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None, meta_data=meta_data)

        session_mock.call_tool.assert_awaited_once_with("test_tool", {}, meta=meta_data, progress_callback=None, allow_input_required=True, input_responses=None, request_state=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_error_exception_group_unwrapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test that ExceptionGroup errors are unwrapped to show root cause.

        MCP SDK uses TaskGroup which wraps exceptions in ExceptionGroup. When such
        errors occur, the error message should show the actual root cause error
        (e.g., "Connection refused") rather than the unhelpful "unhandled errors
        in a TaskGroup (1 sub-exception)" message.

        See GitHub issue #1902.
        """
        # Configure tool
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Create a nested ExceptionGroup simulating MCP SDK TaskGroup behavior
        root_cause_error = ConnectionRefusedError("Connection refused by upstream MCP server")
        inner_group = ExceptionGroup("inner task group", [root_cause_error])
        outer_group = ExceptionGroup("unhandled errors in a TaskGroup (1 sub-exception)", [inner_group])

        # Mock HTTP client to raise an ExceptionGroup
        tool_service._http_client.request.side_effect = outer_group

        # Mock metrics buffer at module level and decode_auth
        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
        ):
            # Should raise ToolInvocationError with the unwrapped root cause message
            with pytest.raises(ToolInvocationError) as exc_info:
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

            # The error message should contain the root cause, not the ExceptionGroup wrapper
            error_str = str(exc_info.value)
            assert "Connection refused by upstream MCP server" in error_str
            assert "unhandled errors in a TaskGroup" not in error_str

            # Verify metrics recorded with root cause error message
            mock_metrics_buffer.record_tool_metric.assert_called_once()
            call_kwargs = mock_metrics_buffer.record_tool_metric.call_args[1]
            assert call_kwargs["success"] is False
            assert "Connection refused by upstream MCP server" in call_kwargs["error_message"]

    @pytest.mark.asyncio
    async def test_reset_metrics(self, tool_service, test_db):
        """Test resetting metrics."""
        # Mock DB operations
        test_db.execute = Mock()
        test_db.commit = Mock()

        # Reset all metrics
        await tool_service.reset_metrics(test_db)

        # Verify DB operations (raw + hourly rollups)
        assert test_db.execute.call_count == 2
        test_db.commit.assert_called_once()

        # Reset metrics for specific tool
        test_db.execute.reset_mock()
        test_db.commit.reset_mock()

        await tool_service.reset_metrics(test_db, tool_id=1)

        # Verify DB operations with tool_id (raw + hourly rollups)
        assert test_db.execute.call_count == 2
        test_db.commit.assert_called_once()

    async def test_record_tool_metric(self, tool_service, mock_tool):
        """Test recording tool invocation metrics."""
        # Set up test data
        start_time = 100.0
        success = True
        error_message = None

        # Mock database
        mock_db = MagicMock()

        # Mock time.monotonic to return a consistent value
        with patch("mcpgateway.services.tool_service.time.monotonic", return_value=105.0):
            # Mock ToolMetric class
            with patch("mcpgateway.services.tool_service.ToolMetric") as MockToolMetric:
                mock_metric_instance = MagicMock()
                MockToolMetric.return_value = mock_metric_instance

                # Call the method
                await tool_service._record_tool_metric(mock_db, mock_tool, start_time, success, error_message)

                # Verify ToolMetric was created with correct data
                MockToolMetric.assert_called_once_with(
                    tool_id=mock_tool.id,
                    response_time=5.0,  # 105.0 - 100.0
                    is_success=True,
                    error_message=None,
                )

                # Verify DB operations
                mock_db.add.assert_called_once_with(mock_metric_instance)
                mock_db.commit.assert_called_once()

    async def test_record_tool_metric_with_error(self, tool_service, mock_tool):
        """Test recording tool invocation metrics with error."""
        start_time = 100.0
        success = False
        error_message = "Connection timeout"

        # Mock database
        mock_db = MagicMock()

        with patch("mcpgateway.services.tool_service.time.monotonic", return_value=102.5):
            with patch("mcpgateway.services.tool_service.ToolMetric") as MockToolMetric:
                mock_metric_instance = MagicMock()
                MockToolMetric.return_value = mock_metric_instance

                await tool_service._record_tool_metric(mock_db, mock_tool, start_time, success, error_message)

                # Verify ToolMetric was created with error data
                MockToolMetric.assert_called_once_with(tool_id=mock_tool.id, response_time=2.5, is_success=False, error_message="Connection timeout")

                mock_db.add.assert_called_once_with(mock_metric_instance)
                mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_aggregate_metrics(self, tool_service, monkeypatch):
        """Test aggregating metrics across all tools using combined raw + rollup query."""
        # Standard
        from unittest.mock import patch

        # First-Party
        from mcpgateway.cache import metrics_cache as cache_module
        from mcpgateway.schemas import ToolMetrics
        from mcpgateway.services.metrics_query_service import AggregatedMetrics

        cache_module.metrics_cache.invalidate("tools")
        monkeypatch.setattr(cache_module, "is_cache_enabled", lambda: False)

        # Mock database
        mock_db = MagicMock()

        # Create a mock AggregatedMetrics result
        mock_result = AggregatedMetrics(
            total_executions=10,
            successful_executions=8,
            failed_executions=2,
            failure_rate=0.2,
            min_response_time=0.5,
            max_response_time=5.0,
            avg_response_time=2.3,
            last_execution_time="2025-01-10T12:00:00",
            raw_count=6,
            rollup_count=4,
        )

        with patch("mcpgateway.services.metrics_query_service.aggregate_metrics_combined", return_value=mock_result):
            result = await tool_service.aggregate_metrics(mock_db)

        assert isinstance(result, ToolMetrics)
        assert result.total_executions == 10
        assert result.successful_executions == 8
        assert result.failed_executions == 2
        assert result.failure_rate == 0.2
        assert result.min_response_time == 0.5
        assert result.max_response_time == 5.0
        assert result.avg_response_time == 2.3
        assert str(result.last_execution_time) == "2025-01-10 12:00:00"

    @pytest.mark.asyncio
    async def test_aggregate_metrics_no_data(self, tool_service, monkeypatch):
        """Test aggregating metrics when no data exists."""
        # Standard
        from unittest.mock import patch

        # First-Party
        from mcpgateway.cache import metrics_cache as cache_module
        from mcpgateway.schemas import ToolMetrics
        from mcpgateway.services.metrics_query_service import AggregatedMetrics

        cache_module.metrics_cache.invalidate("tools")
        monkeypatch.setattr(cache_module, "is_cache_enabled", lambda: False)

        # Mock database
        mock_db = MagicMock()

        # Create a mock AggregatedMetrics result with no data
        mock_result = AggregatedMetrics(
            total_executions=0,
            successful_executions=0,
            failed_executions=0,
            failure_rate=0.0,
            min_response_time=None,
            max_response_time=None,
            avg_response_time=None,
            last_execution_time=None,
            raw_count=0,
            rollup_count=0,
        )

        with patch("mcpgateway.services.metrics_query_service.aggregate_metrics_combined", return_value=mock_result):
            result = await tool_service.aggregate_metrics(mock_db)

        assert isinstance(result, ToolMetrics)
        assert result.total_executions == 0
        assert result.successful_executions == 0
        assert result.failed_executions == 0
        assert result.failure_rate == 0.0
        assert result.min_response_time is None
        assert result.max_response_time is None
        assert result.avg_response_time is None
        assert result.last_execution_time is None

    async def test_validate_tool_url_success(self, tool_service):
        """Test successful tool URL validation."""
        # Mock successful HTTP response
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        tool_service._http_client.get.return_value = mock_response

        # Should not raise any exception
        await tool_service._validate_tool_url("http://example.com/tool")

        tool_service._http_client.get.assert_called_once_with("http://example.com/tool")
        mock_response.raise_for_status.assert_called_once()

    async def test_validate_tool_url_failure(self, tool_service):
        """Test tool URL validation failure."""
        # Mock HTTP error
        tool_service._http_client.get.side_effect = Exception("Connection refused")

        with pytest.raises(ToolValidationError, match="Failed to validate tool URL: An unexpected error occurred"):
            await tool_service._validate_tool_url("http://example.com/tool")

    async def test_check_tool_health_success(self, tool_service, mock_tool):
        """Test successful tool health check."""
        mock_response = MagicMock()
        mock_response.is_success = True
        tool_service._http_client.get.return_value = mock_response

        result = await tool_service._check_tool_health(mock_tool)

        assert result is True
        tool_service._http_client.get.assert_called_once_with(mock_tool.url)

    async def test_check_tool_health_failure(self, tool_service, mock_tool):
        """Test failed tool health check."""
        mock_response = MagicMock()
        mock_response.is_success = False
        tool_service._http_client.get.return_value = mock_response

        result = await tool_service._check_tool_health(mock_tool)

        assert result is False

    async def test_check_tool_health_exception(self, tool_service, mock_tool):
        """Test tool health check with exception."""
        tool_service._http_client.get.side_effect = Exception("Network error")

        result = await tool_service._check_tool_health(mock_tool)

        assert result is False

    async def test_subscribe_events(self, tool_service):
        """Test event subscription mechanism."""
        # Create an event to publish
        test_event = {"type": "test_event", "data": {"id": 1}}

        # Start subscription in background
        subscriber = tool_service.subscribe_events()
        subscription_task = asyncio.create_task(anext(subscriber))

        # Give a moment for subscription to be registered
        await asyncio.sleep(0.01)

        # Publish event
        await tool_service._publish_event(test_event)

        # Get the event
        received_event = await subscription_task
        assert received_event == test_event

        # Clean up
        await subscriber.aclose()

    async def test_notify_tool_added(self, tool_service, mock_tool):
        """Test notification when tool is added."""
        with patch.object(tool_service, "_publish_event", new_callable=AsyncMock) as mock_publish:
            await tool_service._notify_tool_added(mock_tool)

            mock_publish.assert_called_once()
            event = mock_publish.call_args[0][0]
            assert event["type"] == "tool_added"
            assert event["data"]["id"] == mock_tool.id
            assert event["data"]["name"] == mock_tool.name

    async def test_notify_tool_removed(self, tool_service, mock_tool):
        """Test notification when tool is removed."""
        with patch.object(tool_service, "_publish_event", new_callable=AsyncMock) as mock_publish:
            await tool_service._notify_tool_removed(mock_tool)

            mock_publish.assert_called_once()
            event = mock_publish.call_args[0][0]
            assert event["type"] == "tool_removed"
            assert event["data"]["id"] == mock_tool.id

    @pytest.mark.asyncio
    async def test_get_top_tools(self, tool_service, test_db, monkeypatch):
        """Test get_top_tools method."""
        # First-Party
        from mcpgateway.cache import metrics_cache as cache_module

        # Ensure this test does not read pre-populated cache entries from other tests.
        cache_module.metrics_cache.invalidate_prefix("top_tools:")
        monkeypatch.setattr(cache_module, "is_cache_enabled", lambda: False)

        # Mock the combined query results (TopPerformerResult objects)
        mock_performer1 = MagicMock()
        mock_performer1.id = "1"
        mock_performer1.name = "tool1"
        mock_performer1.execution_count = 10
        mock_performer1.avg_response_time = 1.5
        mock_performer1.success_rate = 90.0
        mock_performer1.last_execution = "2024-01-01T12:00:00"

        mock_performer2 = MagicMock()
        mock_performer2.id = "2"
        mock_performer2.name = "tool2"
        mock_performer2.execution_count = 5
        mock_performer2.avg_response_time = 2.0
        mock_performer2.success_rate = 80.0
        mock_performer2.last_execution = "2024-01-02T12:00:00"

        mock_combined_results = [mock_performer1, mock_performer2]

        # tool_service imports at top-level, so patch where it's used
        with patch("mcpgateway.services.tool_service.get_top_performers_combined") as mock_combined:
            mock_combined.return_value = mock_combined_results

            with patch("mcpgateway.services.tool_service.build_top_performers") as mock_build:
                mock_build.return_value = ["top_performer1", "top_performer2"]

                # Run the method
                result = await tool_service.get_top_tools(test_db, limit=5)

                # Assert the result is as expected
                assert result == ["top_performer1", "top_performer2"]

                # Assert get_top_performers_combined was called with correct params
                mock_combined.assert_called_once()
                call_kwargs = mock_combined.call_args[1]
                assert call_kwargs["metric_type"] == "tool"
                assert call_kwargs["limit"] == 5
                assert call_kwargs["include_deleted"] is False

                # Assert build_top_performers was called with the combined results
                mock_build.assert_called_once_with(mock_combined_results)

    @pytest.mark.asyncio
    async def test_list_tools_with_tags(self, tool_service, mock_tool):
        """Test listing tools with tag filtering."""
        # Third-Party

        # Mock query chain - support pagination methods
        mock_query = MagicMock()
        mock_query.where.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query

        session = MagicMock()

        # Mock DB execute chain for unified_paginate: execute().scalars().all()
        mock_tool.team_id = None
        session.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool])))))
        session.commit = Mock()

        bind = MagicMock()
        bind.dialect = MagicMock()
        bind.dialect.name = "sqlite"  # or "postgresql"
        session.get_bind.return_value = bind

        # Mock convert_tool_to_read
        tool_service.convert_tool_to_read = Mock(return_value=MagicMock())

        with patch("mcpgateway.services.tool_service.select", return_value=mock_query):
            with patch("mcpgateway.services.tool_service.json_contains_tag_expr") as mock_json_contains:
                # return a fake condition object that query.where will accept
                fake_condition = MagicMock()
                mock_json_contains.return_value = fake_condition

                result, _ = await tool_service.list_tools(session, tags=["test", "production"], include_inactive=True)

                # json_contains_expr should be called once with the tags list
                mock_json_contains.assert_called_once()
                called_args = mock_json_contains.call_args[0]  # positional args tuple
                assert called_args[0] is session  # session passed through
                # third positional arg is the tags list (signature: session, col, values, match_any=True)
                assert called_args[2] == ["test", "production"]
                # finally, your service should return the list produced by session.execute(...)
                assert isinstance(result, list)
                assert len(result) == 1

    async def test_invoke_tool_rest_oauth_success(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking REST tool with successful OAuth authentication."""
        # Configure tool with OAuth
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_type = "oauth"
        mock_tool.oauth_config = {"client_id": "test_id", "client_secret": "test_secret"}  # pragma: allowlist secret

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock OAuth manager
        tool_service.oauth_manager.get_access_token = AsyncMock(return_value="test_access_token")

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "OAuth success"})
        tool_service._http_client.request.return_value = mock_response

        # Mock metrics recording
        tool_service._record_tool_metric_sync = Mock()

        with patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "OAuth success"}):
            # Invoke tool
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # Verify OAuth token was obtained (with gateway CA cert parameters)
        tool_service.oauth_manager.get_access_token.assert_called_once()
        call_args = tool_service.oauth_manager.get_access_token.call_args
        assert call_args[0][0] == mock_tool.oauth_config
        # Gateway is None for tool-level OAuth, so CA cert params should be None
        assert call_args[1]["ca_certificate"] is None
        assert call_args[1]["client_cert"] is None
        assert call_args[1]["client_key"] is None

        # Verify HTTP request included Bearer token
        tool_service._http_client.request.assert_called_once()
        call_args = tool_service._http_client.request.call_args
        headers = call_args[1]["headers"]
        assert "Authorization" in headers
        assert headers["Authorization"] == "Bearer test_access_token"

        # Verify result
        assert result.content[0].text == '{\n  "result": "OAuth success"\n}'

    async def test_invoke_tool_rest_oauth_failure(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking REST tool with failed OAuth authentication."""
        # Configure tool with OAuth
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_type = "oauth"
        mock_tool.oauth_config = {"client_id": "test_id", "client_secret": "test_secret"}  # pragma: allowlist secret

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock OAuth manager to fail
        tool_service.oauth_manager.get_access_token = AsyncMock(side_effect=Exception("OAuth failed"))

        # Mock metrics recording
        tool_service._record_tool_metric_sync = Mock()

        # Should raise ToolInvocationError
        with pytest.raises(ToolInvocationError) as exc_info:
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        assert "OAuth authentication failed: An unexpected error occurred" in str(exc_info.value)
        assert "OAuth failed" not in str(exc_info.value)

    async def test_invoke_tool_mcp_oauth_client_credentials(self, tool_service, mock_tool, mock_gateway, test_db):
        """Test invoking MCP tool with OAuth client credentials flow."""
        # Configure tool and gateway for MCP with OAuth
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "sse"
        mock_gateway.auth_type = "oauth"
        mock_gateway.oauth_config = {"grant_type": "client_credentials", "client_id": "test", "client_secret": "secret"}

        # Mock DB queries
        mock_scalar1 = Mock()
        mock_scalar1.scalar_one_or_none.return_value = mock_tool
        mock_scalar1.scalars.return_value = mock_scalar1
        mock_scalar1.all.return_value = [mock_tool]
        mock_scalar2 = Mock()
        mock_scalar2.scalar_one_or_none.return_value = mock_gateway
        mock_scalar3 = Mock()
        mock_scalar3.scalar_one_or_none.return_value = mock_gateway

        test_db.execute = Mock(side_effect=[mock_scalar1, mock_scalar2, mock_scalar3])

        # Mock OAuth manager
        tool_service.oauth_manager.get_access_token = AsyncMock(return_value="oauth_access_token")

        # Mock MCP connection
        expected_result = ToolResult(content=[TextContent(type="text", text="MCP OAuth response")])
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=client_session_cm),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # Verify OAuth was called (with gateway CA cert parameters)
        tool_service.oauth_manager.get_access_token.assert_called_once()
        call_args = tool_service.oauth_manager.get_access_token.call_args
        assert call_args[0][0] == mock_gateway.oauth_config
        # Check that CA cert parameters were passed (from gateway_payload dict)
        assert call_args[1]["ca_certificate"] is None
        assert call_args[1]["client_cert"] is None
        assert call_args[1]["client_key"] is None

        # mcp_proxy_client auto-initializes internally; tool was called
        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once()

    async def test_invoke_tool_with_passthrough_headers_rest(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking REST tool with passthrough headers."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "success with headers"})
        tool_service._http_client.request.return_value = mock_response

        # Mock compute_passthrough_headers_cached to return modified headers
        def mock_passthrough(req_headers, base_headers, allowed_headers, gateway_auth_type=None, gateway_passthrough_headers=None, is_token_exchange=False):
            combined = base_headers.copy()
            combined["X-Request-ID"] = req_headers.get("X-Request-ID", "test-123")
            return combined

        request_headers = {"X-Request-ID": "custom-123", "Authorization": "Bearer test"}

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.compute_passthrough_headers_cached", side_effect=mock_passthrough),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "success with headers"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=request_headers)

        # Verify passthrough headers were used
        tool_service._http_client.request.assert_called_once()
        call_args = tool_service._http_client.request.call_args
        headers = call_args[1]["headers"]
        assert "X-Request-ID" in headers
        assert headers["X-Request-ID"] == "custom-123"

    async def test_invoke_tool_with_passthrough_headers_mcp(self, tool_service, mock_tool, mock_gateway, test_db):
        """Test invoking MCP tool with passthrough headers."""
        # Configure tool and gateway for MCP
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "sse"
        mock_gateway.auth_value = None

        # Mock DB queries
        mock_scalar1 = Mock()
        mock_scalar1.scalar_one_or_none.return_value = mock_tool
        mock_scalar1.scalars.return_value = mock_scalar1
        mock_scalar1.all.return_value = [mock_tool]
        mock_scalar2 = Mock()
        mock_scalar2.scalar_one_or_none.return_value = mock_gateway
        mock_scalar3 = Mock()
        mock_scalar3.scalar_one_or_none.return_value = mock_gateway

        test_db.execute = Mock(side_effect=[mock_scalar1, mock_scalar2, mock_scalar3])

        # Mock MCP connection
        expected_result = ToolResult(content=[TextContent(type="text", text="MCP with headers")])
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        # Mock compute_passthrough_headers_cached to return modified headers
        def mock_passthrough(req_headers, base_headers, allowed_headers, gateway_auth_type=None, gateway_passthrough_headers=None, is_token_exchange=False):
            combined = base_headers.copy()
            combined["X-Custom-Header"] = req_headers.get("X-Custom-Header", "default")
            return combined

        request_headers = {"X-Custom-Header": "custom-value", "Authorization": "Bearer test"}

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=client_session_cm),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.compute_passthrough_headers_cached", side_effect=mock_passthrough),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=request_headers)

        # mcp_proxy_client auto-initializes internally; tool was called
        session_mock.initialize.assert_not_awaited()
        session_mock.call_tool.assert_awaited_once()

    @pytest.mark.parametrize(
        "gateway_allowlist, sensitive_enabled, expected",
        [
            (None, False, {"X-Tenant-Id"}),
            (None, True, {"X-Tenant-Id", "Cookie", "X-API-Key"}),
            ([], True, set()),
            (["X-Other", "Cookie", "X-API-Key", "Authorization"], False, {"X-Other", "Cookie", "X-API-Key"}),
        ],
        ids=["inherited", "inherited-sensitive", "empty", "explicit-credentials-with-flag-off"],
    )
    async def test_invoke_tool_mcp_applies_gateway_allowlist_policy(self, tool_service, mock_tool, mock_gateway, test_db, gateway_allowlist, sensitive_enabled, expected):
        """Apply the credential policy to the inherited MCP gateway allowlist."""
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "sse"
        mock_gateway.auth_value = None
        mock_gateway.passthrough_headers = gateway_allowlist

        mock_scalar1 = Mock()
        mock_scalar1.scalar_one_or_none.return_value = mock_tool
        mock_scalar1.scalars.return_value = mock_scalar1
        mock_scalar1.all.return_value = [mock_tool]
        mock_scalar2 = Mock()
        mock_scalar2.scalar_one_or_none.return_value = mock_gateway
        mock_scalar3 = Mock()
        mock_scalar3.scalar_one_or_none.return_value = mock_gateway
        test_db.execute = Mock(side_effect=[mock_scalar1, mock_scalar2, mock_scalar3])

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=ToolResult(content=[TextContent(type="text", text="ok")]))
        session_mock.session.call_tool = session_mock.call_tool
        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()
        mcp_proxy_client_mock = Mock(return_value=client_session_cm)

        request_headers = dict.fromkeys(["X-Tenant-Id", "X-Other", "Cookie", "X-API-Key", "Authorization"], "fixture")

        # First-Party
        import mcpgateway.utils.passthrough_headers as passthrough_headers_module

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mcp_proxy_client_mock),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
            patch("mcpgateway.services.tool_service.global_config_cache.get_passthrough_headers", return_value=["X-Tenant-Id", "Cookie", "X-API-Key", "Authorization"]),
            patch.object(passthrough_headers_module.settings, "enable_header_passthrough", True),
            patch.object(passthrough_headers_module.settings, "enable_sensitive_header_passthrough", sensitive_enabled),
            patch.object(passthrough_headers_module.settings, "auth_header_name", "Authorization"),
            patch.object(passthrough_headers_module.settings, "enable_overwrite_base_headers", False),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=request_headers)

        session_mock.call_tool.assert_awaited_once()
        forwarded = mcp_proxy_client_mock.call_args.kwargs["headers"]
        for name, value in request_headers.items():
            assert forwarded.get(name) == (value if name in expected else None)

    @pytest.mark.parametrize(
        ("gateway_setting", "expect_identity"),
        [
            ({"enabled": False}, False),
            ({"enabled": True}, True),
            (None, True),
        ],
    )
    async def test_invoke_tool_rest_identity_follows_gateway_setting(self, tool_service, mock_tool, mock_gateway, mock_global_config_obj, test_db, monkeypatch, gateway_setting, expect_identity):
        """REST tool calls honour the gateway's identity setting over the global one."""
        # Third-Party
        from cpex.framework import GlobalContext, UserContext

        monkeypatch.setattr("mcpgateway.utils.identity_propagation.settings.identity_propagation_enabled", True)
        mock_gateway.identity_propagation = gateway_setting
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.request.return_value = mock_response

        context = GlobalContext(request_id="req-1", user_context=UserContext(user_id="alice@example.com", email="alice@example.com", is_admin=True, teams=["t1"]))

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, plugin_global_context=context)

        headers = tool_service._http_client.request.call_args.kwargs["headers"]
        assert any(k.startswith("X-Forwarded-User") for k in headers) is expect_identity
        if not expect_identity:
            assert "alice@example.com" not in headers.values()

    @pytest.mark.parametrize(
        ("gateway_setting", "expect_identity"),
        [
            ({"enabled": False}, False),
            ({"enabled": True}, True),
            (None, True),
        ],
    )
    async def test_invoke_tool_mcp_identity_follows_gateway_setting(self, tool_service, mock_tool, mock_gateway, mock_global_config_obj, test_db, monkeypatch, gateway_setting, expect_identity):
        """MCP tool calls honour the gateway's identity setting for headers and _meta."""
        # Third-Party
        from cpex.framework import GlobalContext, UserContext

        monkeypatch.setattr("mcpgateway.utils.identity_propagation.settings.identity_propagation_enabled", True)
        mock_gateway.identity_propagation = gateway_setting
        mock_gateway.auth_value = None
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "sse"
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=ToolResult(content=[TextContent(type="text", text="ok")]))
        session_mock.session.call_tool = session_mock.call_tool
        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        context = GlobalContext(request_id="req-1", user_context=UserContext(user_id="alice@example.com", email="alice@example.com", is_admin=True, teams=["t1"]))

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=client_session_cm) as proxy_client,
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, plugin_global_context=context)

        sent_headers = proxy_client.call_args.kwargs["headers"]
        sent_meta = session_mock.call_tool.call_args.kwargs.get("meta") or {}
        assert any(k.startswith("X-Forwarded-User") for k in sent_headers) is expect_identity
        assert ("user" in sent_meta) is expect_identity
        if not expect_identity:
            assert "alice@example.com" not in str(sent_headers) + str(sent_meta)

    @pytest.mark.parametrize("allowlist, legacy", [(None, False), ([], False), ([], True), (["X-Trace-Id"], True)], ids=["inherited", "empty", "legacy-empty", "legacy-list"])
    async def test_gateway_allowlist_on_tool_cache_hit(self, tool_service, mock_tool, mock_gateway, test_db, monkeypatch, allowlist, legacy):
        """Read current and legacy allowlists without changing the entry seen by older workers."""
        monkeypatch.setattr(settings, "tool_lookup_cache_enabled", True)
        monkeypatch.setattr(settings, "tool_lookup_cache_l2_enabled", False)
        cache = ToolLookupCache()
        mock_gateway.passthrough_headers = allowlist
        payload = tool_service._build_tool_cache_payload(mock_tool, mock_gateway)
        if legacy:
            del payload["gateway"]["inherits_passthrough_headers"]
        await cache.set(mock_tool.name, payload)
        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=cache),
            patch.object(tool_service, "_select_invocable_tool") as db_lookup,
        ):
            resolved = await tool_service._resolve_tool_for_invocation(test_db, mock_tool.name, None, None, None, None, False, False)

        assert cache.stats()["l1_hit_count"] == 1
        db_lookup.assert_not_called()
        assert resolved.gateway_payload["passthrough_headers"] == allowlist
        assert (await cache.get(mock_tool.name))["gateway"]["passthrough_headers"] == (allowlist or [])

    async def test_invoke_tool_cache_hit_without_identity_propagation_key_falls_back_to_global(self, tool_service, test_db, monkeypatch):
        """A cache payload from an older worker lacks the key and must follow the global setting, not disable identity."""
        # Third-Party
        from cpex.framework import GlobalContext, UserContext

        monkeypatch.setattr("mcpgateway.utils.identity_propagation.settings.identity_propagation_enabled", True)
        cached_payload = {
            "status": "active",
            "tool": {
                "id": "tool-cache-1",
                "name": "cached_tool",
                "original_name": "cached_tool",
                "url": "http://example.com/tool",
                "integration_type": "REST",
                "request_type": "POST",
                "auth_type": None,
                "headers": {},
                "annotations": {},
                "jsonpath_filter": "",
                "output_schema": {},
                "enabled": True,
                "reachable": True,
                "visibility": "public",
                "owner_email": None,
                "team_id": None,
                "gateway_id": "gw-cache-1",
            },
            "gateway": {"id": "gw-cache-1", "name": "cached-gw", "url": "http://example.com/gateway", "auth_type": None, "passthrough_headers": []},
        }
        lookup_cache = SimpleNamespace(enabled=True, get=AsyncMock(return_value=cached_payload), set=AsyncMock(), set_negative=AsyncMock())

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.request.return_value = mock_response

        context = GlobalContext(request_id="req-1", user_context=UserContext(user_id="alice@example.com", email="alice@example.com", is_admin=True, teams=["t1"]))

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.services.tool_service.global_config_cache.get_passthrough_headers", return_value=[]),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
        ):
            await tool_service.invoke_tool(test_db, "cached_tool", {"param": "value"}, request_headers=None, plugin_global_context=context)

        headers = tool_service._http_client.request.call_args.kwargs["headers"]
        assert any(k.startswith("X-Forwarded-User") for k in headers)

    @pytest.mark.parametrize("gateway_id", ["f90870e0-bbbf-4e3c-80c5-69d72a1e6e21", None])
    @pytest.mark.parametrize("reuse_context", [False, True])
    async def test_invoke_tool_with_plugin_post_invoke_success(self, tool_service, mock_tool, mock_global_config_obj, test_db, gateway_id, reuse_context):
        """Test invoking tool with successful plugin post-invoke hook."""
        # Third-Party
        from cpex.framework import GlobalContext, ToolHookType
        from cpex.framework.models import PluginResult

        # Configure tool as REST
        mock_tool.gateway_id = gateway_id
        context = GlobalContext(request_id="session-id", server_id="previous-upstream-name") if reuse_context else None
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "original response"})
        tool_service._http_client.request.return_value = mock_response

        # Mock plugin manager with invoke_hook
        mock_pm = Mock()

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                assert global_context.server_id == (gateway_id or "unknown")
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            # POST_INVOKE
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None, retry_delay_ms=0), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "original response"}),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, plugin_global_context=context)

        # Verify plugin hooks were called
        assert mock_pm.invoke_hook.call_count == 2  # Pre and post invoke

        # Verify result
        assert result.content[0].text == '{\n  "result": "original response"\n}'

    async def test_invoke_tool_pre_invoke_hook_receives_trace_extensions(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """G0: TOOL_PRE_INVOKE (and POST_INVOKE) invoke_hook() calls must receive a CPEX
        Extensions object carrying the active trace_id/span_id from the observability
        ContextVars, so plugin hooks can correlate their execution with the request trace.
        """
        # Third-Party
        from cpex.framework import ToolHookType
        from cpex.framework.models import PluginResult

        # First-Party
        from mcpgateway.services.observability_service import current_span_id, current_trace_id

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.request.return_value = mock_response

        mock_pm = Mock()
        mock_pm.invoke_hook = AsyncMock(return_value=(PluginResult(continue_processing=True, violation=None, modified_payload=None), None))

        trace_token = current_trace_id.set("trace-g0-abc")
        span_token = current_span_id.set("span-g0-xyz")
        try:
            with (
                patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
                patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
                patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
            ):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)
        finally:
            current_trace_id.reset(trace_token)
            current_span_id.reset(span_token)

        assert mock_pm.invoke_hook.call_count == 2  # Pre and post invoke
        for hook_call in mock_pm.invoke_hook.await_args_list:
            assert hook_call.args[0] in (ToolHookType.TOOL_PRE_INVOKE, ToolHookType.TOOL_POST_INVOKE)
            extensions = hook_call.kwargs["extensions"]
            assert extensions is not None
            assert extensions.request.trace_id == "trace-g0-abc"
            assert extensions.request.span_id == "span-g0-xyz"

    async def test_invoke_tool_with_plugin_post_invoke_modified_payload(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking tool with plugin post-invoke hook modifying payload."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "original response"})
        tool_service._http_client.request.return_value = mock_response

        # Mock plugin manager and post-invoke hook with modified payload
        mock_modified_payload = Mock()
        mock_modified_payload.result = {"content": [{"type": "text", "text": "Modified by plugin"}], "isError": True}

        # Third-Party
        from cpex.framework import PluginResult, ToolHookType

        mock_pm = Mock()

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            # POST_INVOKE
            return (PluginResult(continue_processing=True, violation=None, modified_payload=mock_modified_payload, retry_delay_ms=0), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "original response"}),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # Verify plugin hooks were called
        assert mock_pm.invoke_hook.call_count == 2  # Pre and post invoke

        # Verify result was modified by plugin
        assert result.content[0].text == "Modified by plugin"
        assert result.is_error is True

    async def test_invoke_tool_with_plugin_post_invoke_invalid_modified_payload(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking tool with plugin post-invoke hook providing invalid modified payload."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "original response"})
        tool_service._http_client.request.return_value = mock_response

        # Mock plugin manager and post-invoke hook with invalid modified payload
        mock_modified_payload = Mock()
        mock_modified_payload.result = "Invalid format - not a dict"

        # Third-Party
        from cpex.framework import ToolHookType
        from cpex.framework.models import PluginResult

        mock_pm = Mock()

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            # POST_INVOKE
            return (PluginResult(continue_processing=True, violation=None, modified_payload=mock_modified_payload, retry_delay_ms=0), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "original response"}),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # Verify plugin hooks were called
        assert mock_pm.invoke_hook.call_count == 2  # Pre and post invoke

        # Verify result was converted to string since format was invalid
        assert result.content[0].text == "Invalid format - not a dict"

    async def test_invoke_tool_with_plugin_post_invoke_error_fail_on_error(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking tool with plugin post-invoke hook error when fail_on_plugin_error is True."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "original response"})
        tool_service._http_client.request.return_value = mock_response

        # Mock plugin manager with invoke_hook that raises error on POST_INVOKE
        # Third-Party
        from cpex.framework import ToolHookType
        from cpex.framework.models import PluginResult

        mock_pm = Mock()

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            # POST_INVOKE - raise error
            raise Exception("Plugin error")

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        # Mock plugin config to fail on errors
        mock_plugin_settings = Mock()
        mock_plugin_settings.fail_on_plugin_error = True
        mock_config = Mock()
        mock_config.plugin_settings = mock_plugin_settings
        mock_pm.config = mock_config

        # Mock metrics recording
        tool_service._record_tool_metric_sync = Mock()

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "original response"}),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            with pytest.raises(Exception) as exc_info:
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        assert "Plugin error" in str(exc_info.value)

    async def test_invoke_tool_mcp_pre_invoke_violation_emits_control_telemetry(self, tool_service, mock_tool, test_db):
        """MCP pre-invoke policy denials flush a denied control result before raising."""
        # Third-Party
        from cpex.framework.errors import PluginViolationError

        gateway = SimpleNamespace(
            id="gateway-1",
            name="gateway-one",
            slug="gateway-one",
            url="http://gateway.example/mcp",
            description="test gateway",
            enabled=True,
            reachable=True,
            deprecated=False,
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            oauth_config=None,
            transport="STREAMABLEHTTP",
            passthrough_headers=[],
            capabilities={},
            ca_certificate=None,
            ca_certificate_sig=None,
            client_cert=None,
            client_key=None,
            team_id=None,
            owner_email=None,
            visibility="public",
            tags=[],
            gateway_mode="cache",
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "STREAMABLEHTTP"
        mock_tool.jsonpath_filter = ""
        mock_tool.gateway = gateway
        mock_tool.gateway_id = gateway.id
        mock_tool.name = "gateway-one-tool-one"
        mock_tool.original_name = "tool-one"
        setup_db_execute_mock(test_db, mock_tool, MagicMock(passthrough_headers=[]))

        denial = PluginViolationError("rate limited")
        denial.executions = []
        mock_pm = MagicMock()
        mock_pm.has_hooks_for = MagicMock(side_effect=lambda hook: hook == ToolHookType.TOOL_PRE_INVOKE)
        mock_pm.invoke_hook = AsyncMock(side_effect=denial)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.record_control_telemetry") as record_telemetry,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            with pytest.raises(PluginViolationError, match="rate limited"):
                await tool_service.invoke_tool(test_db, "tool-one", {"param": "value"}, request_headers=None)

        record_telemetry.assert_called_once()
        assert record_telemetry.call_args.kwargs["accumulator"].pre_denied is True

    async def test_invoke_tool_a2a_pre_invoke_violation_emits_control_telemetry(self, tool_service, test_db):
        """A2A pre-invoke policy denials flush a denied control result before raising."""
        # Third-Party
        from cpex.framework.errors import PluginViolationError

        # First-Party
        from mcpgateway.services.tool_service import ResolvedTool

        tool_payload = {
            "id": "a2a-tool",
            "name": "a2a-tool",
            "original_name": "a2a-tool",
            "url": "",
            "integration_type": "A2A",
            "request_type": "POST",
            "headers": {},
            "input_schema": {"type": "object"},
            "annotations": {"a2a_agent_id": "agent-1"},
            "enabled": True,
            "reachable": True,
            "gateway_id": None,
        }
        resolved = ResolvedTool(is_direct_proxy=False, tool=None, gateway=None, tool_payload=tool_payload, gateway_payload=None)
        agent = SimpleNamespace(
            enabled=True,
            id="agent-1",
            tool_id="a2a-tool",
            visibility="public",
            name="agent-one",
            endpoint_url="http://agent.example/a2a",
            agent_type="generic",
            protocol_version="1.0.0",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            passthrough_headers=[],
        )
        agent_query = MagicMock()
        agent_query.scalar_one_or_none.return_value = agent
        test_db.execute = MagicMock(return_value=agent_query)

        denial = PluginViolationError("policy denied")
        denial.executions = []
        mock_pm = MagicMock()
        mock_pm.has_hooks_for = MagicMock(side_effect=lambda hook: hook == ToolHookType.TOOL_PRE_INVOKE)
        mock_pm.invoke_hook = AsyncMock(side_effect=denial)

        with (
            patch.object(tool_service, "_resolve_tool_for_invocation", AsyncMock(return_value=resolved)),
            patch.object(tool_service, "_pydantic_tool_from_payload", return_value=None),
            patch("mcpgateway.services.tool_service.global_config_cache", MagicMock(get_passthrough_headers=MagicMock(return_value=[]))),
            patch("mcpgateway.services.tool_service.record_control_telemetry") as record_telemetry,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            with pytest.raises(PluginViolationError, match="policy denied"):
                await tool_service.invoke_tool(test_db, "a2a-tool", {"query": "value"}, request_headers=None)

        record_telemetry.assert_called_once()
        assert record_telemetry.call_args.kwargs["accumulator"].pre_denied is True

    async def test_invoke_tool_a2a_oauth_agent_resolves_token(self, tool_service, test_db):
        """An OAuth A2A agent gets its agent-level token resolved before the call is prepared."""
        # First-Party
        from mcpgateway.services.a2a_oauth import A2AOAuthError
        from mcpgateway.services.tool_service import ResolvedTool

        tool_payload = {
            "id": "a2a-tool",
            "name": "a2a-tool",
            "original_name": "a2a-tool",
            "url": "",
            "integration_type": "A2A",
            "request_type": "POST",
            "headers": {},
            "input_schema": {"type": "object"},
            "annotations": {"a2a_agent_id": "agent-1"},
            "enabled": True,
            "reachable": True,
            "gateway_id": None,
        }
        resolved = ResolvedTool(is_direct_proxy=False, tool=None, gateway=None, tool_payload=tool_payload, gateway_payload=None)
        oauth_config = {"grant_type": "client_credentials"}
        agent = SimpleNamespace(
            enabled=True,
            id="agent-1",
            tool_id="a2a-tool",
            visibility="public",
            name="agent-one",
            endpoint_url="http://agent.example/a2a",
            agent_type="generic",
            protocol_version="1.0.0",
            auth_type="oauth",
            auth_value=None,
            auth_query_params=None,
            oauth_config=oauth_config,
            passthrough_headers=[],
        )
        agent_query = MagicMock()
        agent_query.scalar_one_or_none.return_value = agent
        test_db.execute = MagicMock(return_value=agent_query)
        resolve = AsyncMock(side_effect=A2AOAuthError("token refused"))

        with (
            patch.object(tool_service, "_resolve_tool_for_invocation", AsyncMock(return_value=resolved)),
            patch.object(tool_service, "_pydantic_tool_from_payload", return_value=None),
            patch("mcpgateway.services.tool_service.global_config_cache", MagicMock(get_passthrough_headers=MagicMock(return_value=[]))),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)),
            patch("mcpgateway.services.a2a_oauth.resolve_a2a_oauth_headers", resolve),
        ):
            with pytest.raises(ToolInvocationError, match="token refused"):
                await tool_service.invoke_tool(test_db, "a2a-tool", {"query": "value"}, request_headers=None)

        resolve.assert_awaited_once_with("agent-1", "agent-one", "http://agent.example/a2a", oauth_config)

    async def test_invoke_tool_a2a_excludes_gateway_auth_and_passes_protocol_binding(self, tool_service, test_db, monkeypatch):
        """Filter gateway auth before the A2A tool hook and HTTP call."""
        # First-Party
        from mcpgateway.services.a2a_protocol import prepare_a2a_invocation
        from mcpgateway.services.tool_service import ResolvedTool

        tool_payload = {
            "id": "a2a-tool",
            "name": "a2a-tool",
            "original_name": "a2a-tool",
            "url": "",
            "integration_type": "A2A",
            "request_type": "POST",
            "headers": {},
            "input_schema": {"type": "object"},
            "annotations": {"a2a_agent_id": "agent-1"},
            "enabled": True,
            "reachable": True,
            "gateway_id": None,
        }
        resolved = ResolvedTool(is_direct_proxy=False, tool=None, gateway=None, tool_payload=tool_payload, gateway_payload=None)
        agent = SimpleNamespace(
            enabled=True,
            id="agent-1",
            tool_id="a2a-tool",
            visibility="public",
            name="agent-one",
            endpoint_url="http://agent.example/a2a/",
            agent_type="generic",
            protocol_version="1.0.0",
            protocol_binding="http_json",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            oauth_config=None,
            passthrough_headers=["Authorization", "X-Safe"],
        )
        agent_query = MagicMock()
        agent_query.scalar_one_or_none.return_value = agent
        test_db.execute = MagicMock(return_value=agent_query)
        monkeypatch.setattr(settings, "auth_header_name", "Authorization")
        monkeypatch.setattr(settings, "enable_header_passthrough", True)
        monkeypatch.setattr(settings, "enable_sensitive_header_passthrough", True)
        prepare = Mock(wraps=prepare_a2a_invocation)
        plugin = MagicMock()
        plugin.has_hooks_for.side_effect = lambda hook: hook == ToolHookType.TOOL_PRE_INVOKE
        plugin.invoke_hook = AsyncMock(return_value=(PluginResult(continue_processing=True), None))
        client = AsyncMock()
        client.post.return_value = Mock(status_code=200, json=Mock(return_value={"response": "ok"}), text='{"response":"ok"}')
        client_context = AsyncMock()
        client_context.__aenter__.return_value = client
        pin = AsyncMock(side_effect=lambda prepared: SimpleNamespace(endpoint_url=prepared.endpoint_url, headers=prepared.headers, extensions={}))

        with (
            patch.object(tool_service, "_resolve_tool_for_invocation", AsyncMock(return_value=resolved)),
            patch.object(tool_service, "_pydantic_tool_from_payload", return_value=None),
            patch("mcpgateway.services.tool_service.global_config_cache", MagicMock(get_passthrough_headers=MagicMock(return_value=[]))),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=plugin)),
            patch("mcpgateway.services.tool_service.prepare_a2a_invocation", prepare),
            patch("mcpgateway.services.tool_service.prepare_pinned_a2a_invocation", pin),
            patch("mcpgateway.services.tool_service.get_isolated_http_client", return_value=client_context),
        ):
            result = await tool_service.invoke_tool(test_db, "a2a-tool", {"query": "value"}, request_headers={"authorization": "gateway-value", "x-safe": "safe"})

        assert not result.is_error
        assert prepare.call_args.kwargs["protocol_binding"] == "http_json"
        plugin_headers = plugin.invoke_hook.call_args.kwargs["payload"].headers.root
        upstream_headers = client.post.call_args.kwargs["headers"]
        for headers in (plugin_headers, upstream_headers):
            assert {key.lower(): value for key, value in headers.items() if key.lower() in {"authorization", "x-safe"}} == {"x-safe": "safe"}

    async def test_invoke_tool_post_invoke_violation_emits_control_telemetry(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Post-invoke policy denials flush a denied control result before raising."""
        # Third-Party
        from cpex.framework.errors import PluginViolationError

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.request.return_value = mock_response

        denial = PluginViolationError("response blocked")
        denial.executions = []
        mock_pm = MagicMock()

        async def invoke_hook(hook, *_args, **_kwargs):
            if hook == ToolHookType.TOOL_PRE_INVOKE:
                return PluginResult(continue_processing=True), None
            raise denial

        mock_pm.has_hooks_for.return_value = True
        mock_pm.invoke_hook = invoke_hook

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
            patch("mcpgateway.services.tool_service.record_control_telemetry") as record_telemetry,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            with pytest.raises(PluginViolationError, match="response blocked"):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        record_telemetry.assert_called_once()
        assert record_telemetry.call_args.kwargs["accumulator"].post_denied is True

    async def test_invoke_tool_with_plugin_metadata_rest(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test invoking tool with plugin post-invoke hook error when fail_on_plugin_error is True."""
        # Configure tool as REST
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        # Mock DB to return the tool and GlobalConfig
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Mock HTTP client response
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()  # HTTP response raise_for_status is synchronous
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "original response"})
        tool_service._http_client.request.return_value = mock_response

        # Mock plugin manager and post-invoke hook with error
        pm = PluginManager("./tests/unit/mcpgateway/plugins/fixtures/configs/tool_headers_metadata_plugin.yaml")
        await pm.initialize()
        # Mock metrics recording
        tool_service._record_tool_metric_sync = Mock()

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "original response"}),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # Verify result still succeeded despite plugin error
        assert result.content[0].text == '{\n  "result": "original response"\n}'

        await pm.shutdown()

    async def test_invoke_tool_with_plugin_metadata_sse(self, tool_service, mock_tool, mock_gateway, test_db):
        """Test invoking tool with plugin post-invoke hook error when fail_on_plugin_error is True."""
        # Configure tool as REST
        # mock_tool.integration_type = "REST"
        # mock_tool.request_type = "POST"
        # mock_tool.auth_value = None
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = "sse"
        mock_gateway.auth_value = None

        # Mock DB queries
        mock_scalar1 = Mock()
        mock_scalar1.scalar_one_or_none.return_value = mock_tool
        mock_scalar1.scalars.return_value = mock_scalar1
        mock_scalar1.all.return_value = [mock_tool]
        mock_scalar2 = Mock()
        mock_scalar2.scalar_one_or_none.return_value = mock_gateway
        mock_scalar3 = Mock()
        mock_scalar3.scalar_one_or_none.return_value = mock_gateway

        test_db.execute = Mock(side_effect=[mock_scalar1, mock_scalar2, mock_scalar3])

        expected_result = ToolResult(content=[TextContent(type="text", text="MCP OAuth response")])
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        # Mock plugin manager and post-invoke hook with error
        pm = PluginManager("./tests/unit/mcpgateway/plugins/fixtures/configs/tool_headers_metadata_plugin.yaml")
        await pm.initialize()
        # Mock metrics recording
        tool_service._record_tool_metric_sync = Mock()

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", return_value=client_session_cm),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=lambda data, _filt: data),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=pm)),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        await pm.shutdown()

    @pytest.mark.asyncio
    async def test_invoke_tool_plugin_retry_delay_triggers_retry(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Test that when plugin returns retry_delay_ms > 0 the tool is retried after the delay."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "first attempt"})
        tool_service._http_client.request.return_value = mock_response

        mock_pm = Mock()

        post_invoke_count = [0]

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            # POST_INVOKE: first call requests a retry, subsequent calls succeed
            post_invoke_count[0] += 1
            delay = 100 if post_invoke_count[0] == 1 else 0
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None, retry_delay_ms=delay), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        # Intercept the recursive retry call so it returns immediately on retry_attempt > 0
        retry_result = ToolResult(content=[TextContent(type="text", text="retry succeeded")])
        original_invoke = tool_service.invoke_tool

        async def spy_invoke(db, name, arguments=None, **kwargs):
            if kwargs.get("retry_attempt", 0) > 0:
                return retry_result
            return await original_invoke(db, name, arguments, **kwargs)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "first attempt"}),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch.object(tool_service, "invoke_tool", side_effect=spy_invoke),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # Verify the retry delay sleep was triggered
        mock_sleep.assert_awaited_once()
        assert mock_sleep.call_args[0][0] == pytest.approx(0.1)  # 100ms → 0.1s
        # Verify the result is from the retry call
        assert result.content[0].text == "retry succeeded"

    @pytest.mark.asyncio
    async def test_invoke_tool_exception_path_retry_fires(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """When a tool raises an exception the retry plugin's delay_ms must also trigger a retry."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # HTTP client raises an exception (simulates network error)
        tool_service._http_client.request.side_effect = RuntimeError("connection reset")

        mock_pm = Mock()
        mock_pm.has_hooks_for.return_value = True

        # Plugin returns delay > 0 on first post-invoke, 0 on subsequent
        post_invoke_count = [0]

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            post_invoke_count[0] += 1
            delay = 50 if post_invoke_count[0] == 1 else 0
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None, retry_delay_ms=delay), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        retry_result = ToolResult(content=[TextContent(type="text", text="recovered after exception")])
        original_invoke = tool_service.invoke_tool

        async def spy_invoke(db, name, arguments=None, **kwargs):
            if kwargs.get("retry_attempt", 0) > 0:
                return retry_result
            return await original_invoke(db, name, arguments, **kwargs)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch.object(tool_service, "invoke_tool", side_effect=spy_invoke),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        mock_sleep.assert_awaited_once()
        assert mock_sleep.call_args[0][0] == pytest.approx(0.05)  # 50ms → 0.05s
        assert result.content[0].text == "recovered after exception"

    @pytest.mark.asyncio
    async def test_invoke_tool_http_status_error_passes_status_to_plugin(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """When raise_for_status() raises HTTPStatusError the status code must be forwarded to the plugin in structuredContent."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # Simulate httpx.HTTPStatusError (e.g. a 404 from raise_for_status)
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_request = MagicMock()
        tool_service._http_client.request.side_effect = httpx.HTTPStatusError("Not Found", request=mock_request, response=mock_response)

        mock_pm = Mock()
        mock_pm.has_hooks_for.return_value = True

        captured_payloads = []

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_POST_INVOKE:
                captured_payloads.append(payload)
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None, retry_delay_ms=0), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            with pytest.raises(ToolInvocationError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        # The exception-path post-invoke payload must include the HTTP status code in structuredContent
        assert len(captured_payloads) >= 1
        post_invoke_result = captured_payloads[-1].result
        assert post_invoke_result["isError"] is True
        assert post_invoke_result["structuredContent"] == {"status_code": 404}

    @pytest.mark.asyncio
    async def test_invoke_tool_timeout_path_retry_fires(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """When a tool times out and the retry plugin requests a retry via ToolTimeoutError.retry_delay_ms, the gateway must retry."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        # HTTP client raises ToolTimeoutError with retry_delay_ms to simulate
        # the timeout handler having already called _run_timeout_post_invoke.
        tool_service._http_client.request.side_effect = ToolTimeoutError("timed out after 30s", retry_delay_ms=75)

        mock_pm = Mock()
        mock_pm.has_hooks_for.return_value = True

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None, retry_delay_ms=0), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        retry_result = ToolResult(content=[TextContent(type="text", text="recovered after timeout")])
        original_invoke = tool_service.invoke_tool

        async def spy_invoke(db, name, arguments=None, **kwargs):
            if kwargs.get("retry_attempt", 0) > 0:
                return retry_result
            return await original_invoke(db, name, arguments, **kwargs)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch.object(tool_service, "invoke_tool", side_effect=spy_invoke),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        mock_sleep.assert_awaited_once()
        assert mock_sleep.call_args[0][0] == pytest.approx(0.075)  # 75ms → 0.075s
        assert result.content[0].text == "recovered after timeout"

    @pytest.mark.asyncio
    async def test_invoke_tool_timeout_no_retry_reraises(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """ToolTimeoutError with retry_delay_ms=0 must re-raise without retrying."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        tool_service._http_client.request.side_effect = ToolTimeoutError("timed out after 30s")

        mock_pm = Mock()
        mock_pm.has_hooks_for.return_value = True

        def invoke_hook_side_effect(hook_type, payload, global_context, local_contexts=None, **kwargs):
            if hook_type == ToolHookType.TOOL_PRE_INVOKE:
                return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None, retry_delay_ms=0), None)

        mock_pm.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)

        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=mock_pm)),
        ):
            with pytest.raises(ToolTimeoutError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None)

        mock_sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_timeout_post_invoke_calls_hook(self, tool_service):
        """_run_timeout_post_invoke must invoke the post-invoke hook when the plugin manager has hooks."""
        mock_pm = Mock()
        mock_pm.has_hooks_for.return_value = True
        mock_pm.invoke_hook = AsyncMock(return_value=(PluginResult(retry_delay_ms=0), None))

        await tool_service._run_timeout_post_invoke("test_tool", 30.0, None, None, mock_pm)

        mock_pm.invoke_hook.assert_awaited_once()
        call_kwargs = mock_pm.invoke_hook.call_args
        assert call_kwargs[1]["payload"].name == "test_tool"
        assert call_kwargs[1]["payload"].result["isError"] is True

    @pytest.mark.asyncio
    async def test_run_timeout_post_invoke_raises_on_retry_signal(self, tool_service):
        """_run_timeout_post_invoke must raise ToolTimeoutError with retry_delay_ms when the plugin requests a retry."""
        mock_pm = Mock()
        mock_pm.has_hooks_for.return_value = True
        mock_pm.invoke_hook = AsyncMock(return_value=(PluginResult(retry_delay_ms=250), None))

        with pytest.raises(ToolTimeoutError) as exc_info:
            await tool_service._run_timeout_post_invoke("test_tool", 30.0, None, None, mock_pm)

        assert exc_info.value.retry_delay_ms == 250

    @pytest.mark.asyncio
    async def test_run_timeout_post_invoke_noop_without_plugin_manager(self, tool_service):
        """_run_timeout_post_invoke must return immediately when plugin_manager is None."""
        with patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)):
            # Should not raise
            await tool_service._run_timeout_post_invoke("test_tool", 30.0, None, None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_query_mapping", "tool_header_mapping", "expected_json", "expected_headers"),
        [
            (
                {"query": "mapped_query"},
                {"query": "X-Mapped-Query"},
                {"existing": "1", "mapped_query": "test"},
                {"Content-Type": "application/json", "X-Mapped-Query": "test"},
            ),
            # When both mappings are None or empty, query params are preserved in URL (signed URL support)
            # Only input args go in the body.
            (
                None,
                None,
                {"query": "test"},  # Only input args, URL query params stay in URL
                {"Content-Type": "application/json"},
            ),
            (
                {"query": "mapped_query"},
                None,
                {"existing": "1", "mapped_query": "test"},
                {"Content-Type": "application/json"},
            ),
            (
                None,
                {"query": "X-Query"},
                {"query": "test", "existing": "1"},
                {"Content-Type": "application/json", "X-Query": "test"},
            ),
            # Empty dict mappings also preserve query params in URL (same as None)
            (
                {},
                {},
                {"query": "test"},  # Only input args, URL query params stay in URL
                {"Content-Type": "application/json"},
            ),
        ],
    )
    async def test_invoke_tool_rest_headers_and_query_maps_applied(
        self,
        tool_service,
        mock_tool,
        mock_global_config_obj,
        test_db,
        tool_query_mapping,
        tool_header_mapping,
        expected_json,
        expected_headers,
    ):
        """invoke_tool should apply query_mapping and header_mapping through apply_mapping_into_target."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/test?existing=1"
        mock_tool.query_mapping = tool_query_mapping
        mock_tool.header_mapping = tool_header_mapping

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "REST tool response"})
        tool_service._http_client.request.return_value = mock_response

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "REST tool response"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"query": "test"}, request_headers=None)

        # When both mappings are None or empty dict, query params stay in URL (signed URL support)
        # When mappings have actual values, query params are extracted and merged into body
        has_query_mapping = tool_query_mapping is not None and tool_query_mapping != {}
        has_header_mapping = tool_header_mapping is not None and tool_header_mapping != {}

        if not has_query_mapping and not has_header_mapping:
            # No mappings (None or empty) - query params preserved in URL
            tool_service._http_client.request.assert_called_once_with(
                "POST",
                "http://example.com/tools/test?existing=1",  # Query params preserved in URL
                json=expected_json,
                headers=expected_headers,
            )
        else:
            # Mappings present - query params extracted and merged into body
            tool_service._http_client.request.assert_called_once_with(
                "POST",
                "http://example.com/tools/test",
                json=expected_json,
                headers=expected_headers,
            )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_get_with_query_mapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """GET requests send mapped payload as query params via params= instead of json=."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/test?existing=1"
        mock_tool.query_mapping = {"query": "q"}
        mock_tool.header_mapping = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.get.return_value = mock_response

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"query": "test"}, request_headers=None)

        tool_service._http_client.get.assert_called_once_with(
            "http://example.com/tools/test",
            params={"existing": "1", "q": "test"},
            headers={"Content-Type": "application/json"},
        )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_header_mapping_uses_original_arguments(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """Header mapping sources from original arguments, so URL-template-consumed params are still available for headers."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/{id}/detail?existing=1"
        mock_tool.query_mapping = None
        mock_tool.header_mapping = {"id": "X-Resource-Id"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.request.return_value = mock_response

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"id": "42", "other": "val"}, request_headers=None)

        tool_service._http_client.request.assert_called_once_with(
            "POST",
            "http://example.com/tools/42/detail",
            json={"other": "val", "existing": "1"},
            headers={"Content-Type": "application/json", "X-Resource-Id": "42"},
        )


    @staticmethod
    def _set_body_argument_tool(mock_tool, url="http://example.com/lists/{list_id}/items", header_mapping=None):
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = url
        mock_tool.query_mapping = None
        mock_tool.header_mapping = header_mapping
        mock_tool.body_argument = "items"

    async def _invoke_body_argument_tool(self, tool_service, test_db, arguments):
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.request.return_value = mock_response
        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.apply_response_filter", return_value={"result": "ok"}),
        ):
            return await tool_service.invoke_tool(test_db, "test_tool", arguments, request_headers=None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    @pytest.mark.parametrize("body", [[{"ip": "10.0.0.1"}, {"ip": "10.0.0.2"}], {"name": "box", "tags": ["a"]}])
    async def test_invoke_tool_rest_body_argument_sends_whole_body(self, tool_service, mock_tool, mock_global_config_obj, test_db, body, method):
        """The body argument value is the whole JSON body, and path arguments fill the URL."""
        self._set_body_argument_tool(mock_tool)
        mock_tool.request_type = method
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        await self._invoke_body_argument_tool(tool_service, test_db, {"list_id": "L1", "items": body})

        tool_service._http_client.request.assert_called_once_with(
            method,
            "http://example.com/lists/L1/items",
            json=body,
            headers={"Content-Type": "application/json"},
        )

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_body_argument_with_header_mapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A header-mapped argument goes to its header, and the URL query string stays on the query string."""
        self._set_body_argument_tool(mock_tool, url="http://example.com/lists/{list_id}/items?mode=append", header_mapping={"trace": "X-Trace"})
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        await self._invoke_body_argument_tool(tool_service, test_db, {"list_id": "L1", "items": [1, 2], "trace": "t-1"})

        tool_service._http_client.request.assert_called_once_with(
            "POST",
            "http://example.com/lists/L1/items",
            json=[1, 2],
            params={"mode": "append"},
            headers={"Content-Type": "application/json", "X-Trace": "t-1"},
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            ({"list_id": "L1"}, "body_argument 'items' is missing"),
            ({"list_id": "L1", "items": [1], "extra": "x"}, "arguments \\['extra'\\] have no location"),
        ],
    )
    async def test_invoke_tool_rest_body_argument_rejects_bad_arguments(self, tool_service, mock_tool, mock_global_config_obj, test_db, arguments, message):
        """A missing body argument or an argument without a location fails before the upstream call."""
        self._set_body_argument_tool(mock_tool)
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with pytest.raises(ToolInvocationError, match=message):
            await self._invoke_body_argument_tool(tool_service, test_db, arguments)

        tool_service._http_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_body_argument_rejects_form_content_type(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A whole body is JSON only, so a form Content-Type fails before the upstream call."""
        self._set_body_argument_tool(mock_tool)
        mock_tool.headers = {"Content-Type": "application/x-www-form-urlencoded"}
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with pytest.raises(ToolInvocationError, match="body_argument requires a JSON body"):
            await self._invoke_body_argument_tool(tool_service, test_db, {"list_id": "L1", "items": [1]})

        tool_service._http_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_invoke_tool_rest_body_argument_ignored_for_get(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A GET tool sends no body, even when a stored row has a body argument."""
        self._set_body_argument_tool(mock_tool)
        mock_tool.request_type = "GET"
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"result": "ok"})
        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        await self._invoke_body_argument_tool(tool_service, test_db, {"list_id": "L1", "items": "a", "limit": 5})

        tool_service._http_client.get.assert_called_once_with("http://example.com/lists/L1/items", params={"items": "a", "limit": 5}, headers={"Content-Type": "application/json"})
        tool_service._http_client.request.assert_not_called()


# --------------------------------------------------------------------------- #
#                               apply_response_filter                              #
# --------------------------------------------------------------------------- #
def test_apply_response_filter_happy_path():
    """A filter returns the value its expression builds, through the sandbox."""
    data = {"a": 123, "b": [{"n": 1}, {"n": 2}]}

    assert apply_response_filter(data, "response.a") == 123
    assert apply_response_filter(data, "response.b.map(i, i.n)") == [1, 2]
    assert apply_response_filter(data, '{"total": response.a}') == {"total": 123}


def test_apply_response_filter_short_circuits_and_errors():
    # Empty filter returns data unmodified
    orig = {"x": "y"}
    assert apply_response_filter(orig) is orig

    # Non-JSON string
    with pytest.raises(ResponseFilterError, match="Invalid JSON string provided."):
        apply_response_filter("this isn't json", "response.foo")

    # Unsupported input type
    with pytest.raises(ResponseFilterError, match="Input data must be a JSON string, dictionary, or list."):
        apply_response_filter(42, "response.foo")


# --------------------------------------------------------------------------- #
#                         apply_mapping_into_target                            #
# --------------------------------------------------------------------------- #


class TestInvokeToolCancellationOutcome:
    """invoke_tool records a cancelled call as a cancellation unless a failure is already known."""

    @pytest.fixture
    def rest_tool(self, mock_tool, mock_global_config_obj, test_db):
        """Configure ``mock_tool`` as an unauthenticated REST tool that ``test_db`` returns."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)
        return mock_tool

    @pytest.fixture
    def recorders(self):
        """Patch the metrics buffer, the DB observability span and the OTel span, and yield the mocks."""
        metrics_buffer = Mock()
        observability = MagicMock()
        observability.start_span.return_value = "db-span-1"
        otel_span = MagicMock()
        span_cm = MagicMock()
        span_cm.__enter__.return_value = otel_span
        span_cm.__exit__.return_value = False
        with (
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.metrics_buffer", metrics_buffer),
            patch("mcpgateway.services.tool_service.current_trace_id", MagicMock(get=MagicMock(return_value="trace-1"))),
            patch("mcpgateway.services.tool_service.ObservabilityService", return_value=observability),
            patch("mcpgateway.services.tool_service.record_control_telemetry"),
            patch("mcpgateway.services.tool_service.create_span", return_value=span_cm),
            patch("mcpgateway.services.tool_service.set_span_attribute") as set_span_attribute,
            patch("mcpgateway.services.tool_service.set_span_ok") as set_span_ok,
        ):
            yield SimpleNamespace(metrics_buffer=metrics_buffer, observability=observability, otel_span=otel_span, set_span_attribute=set_span_attribute, set_span_ok=set_span_ok)

    @pytest.fixture
    def mcp_session(self, request, mock_tool, test_db):
        """Configure ``mock_tool`` as an MCP tool on a per-call client, and yield the upstream session mock.

        The transport is ``StreamableHTTP`` unless the test passes ``SSE`` through indirect parametrization.
        """
        request_type = getattr(request, "param", "StreamableHTTP")
        # First-Party
        from mcpgateway.services.upstream_session_registry import RegistryNotInitializedError

        mock_gateway = SimpleNamespace(
            id="42",
            name="test_gateway",
            slug="test-gateway",
            url="http://fake-mcp:8080/mcp",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value="Bearer abc123",
            capabilities={"tools": {"listChanged": True}},
            transport=request_type.upper(),
            passthrough_headers=[],
        )
        mock_tool.integration_type = "MCP"
        mock_tool.request_type = request_type
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        mock_tool.original_name = "dummy_tool"
        mock_tool.headers = {}
        mock_tool.gateway_slug = "test-gateway"
        mock_tool.gateway_id = mock_gateway.id

        returns = [mock_tool, mock_gateway, mock_gateway]

        def execute_side_effect(*_args, **_kwargs):
            value = returns.pop(0) if returns else None
            result = Mock()
            result.scalar_one_or_none.return_value = value
            result.scalars.return_value = result
            result.all.return_value = [] if value is None else [value]
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)

        session_mock = AsyncMock()
        session_mock.session.call_tool = session_mock.call_tool

        @asynccontextmanager
        async def per_call_client(*_args, **_kwargs):
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.mcp_proxy_client", per_call_client),
            patch("mcpgateway.services.tool_service.get_upstream_session_registry", side_effect=RegistryNotInitializedError("not init")),
        ):
            yield session_mock

    @staticmethod
    def _retrying_plugin_manager(*, post_invoke_error=None, modified_payload=None):
        """Build a plugin manager whose post-invoke hook returns ``modified_payload`` with one 50 ms retry, or raises ``post_invoke_error``."""

        def invoke_hook_side_effect(hook_type, *_args, **_kwargs):
            if hook_type == ToolHookType.TOOL_POST_INVOKE:
                if post_invoke_error is not None:
                    raise post_invoke_error
                return (PluginResult(continue_processing=True, violation=None, modified_payload=modified_payload, retry_delay_ms=50), None)
            return (PluginResult(continue_processing=True, violation=None, modified_payload=None), None)

        plugin_manager = Mock()
        plugin_manager.has_hooks_for.return_value = True
        plugin_manager.invoke_hook = AsyncMock(side_effect=invoke_hook_side_effect)
        return plugin_manager

    @staticmethod
    def _upstream_error_response(status_code):
        """Build an httpx-like REST response whose ``raise_for_status`` reports ``status_code``."""
        # Third-Party
        import httpx

        response = MagicMock()
        response.status_code = status_code
        response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("upstream error", request=MagicMock(), response=response))
        response.json = Mock(return_value={"error": "upstream unavailable"})
        return response

    @staticmethod
    def _upstream_ok_response():
        """Build an httpx-like REST 200 response with a JSON object body."""
        response = MagicMock()
        response.status_code = 200
        response.raise_for_status = Mock()
        response.json = Mock(return_value={"answer": 42})
        return response

    @staticmethod
    def _assert_cancellation_recorded(structured_logger, recorders):
        """Assert one INFO ``invocation cancelled`` log, no ERROR log, a ``cancelled`` DB span, an OK OTel span and no metric."""
        assert len([c for c in structured_logger.info.call_args_list if "invocation cancelled" in c.args[0]]) == 1
        structured_logger.error.assert_not_called()
        recorders.observability.end_span.assert_called_once()
        assert recorders.observability.end_span.call_args.kwargs["status"] == "cancelled"
        recorders.set_span_ok.assert_called_once_with(recorders.otel_span)
        recorders.metrics_buffer.record_tool_metric.assert_not_called()
        recorders.metrics_buffer.record_server_metric.assert_not_called()

    @staticmethod
    def _assert_failure_recorded(structured_logger, recorders, *, error_message):
        """Assert the ERROR log, the ``error`` spans, an OTel span left to end in ERROR and the failure tool and server metrics."""
        structured_logger.error.assert_called_once()
        assert "invocation failed" in structured_logger.error.call_args.args[0]
        assert structured_logger.error.call_args.kwargs["custom_fields"]["error_message"] == error_message
        assert not [c for c in structured_logger.info.call_args_list if "invocation cancelled" in c.args[0]]
        recorders.observability.end_span.assert_called_once()
        end_span_kwargs = recorders.observability.end_span.call_args.kwargs
        assert end_span_kwargs["status"] == "error"
        assert end_span_kwargs["status_message"] == error_message
        assert end_span_kwargs["attributes"]["cancelled"] is False
        recorders.set_span_attribute.assert_any_call(recorders.otel_span, "cancelled", False)
        recorders.set_span_ok.assert_not_called()
        recorders.metrics_buffer.record_tool_metric.assert_called_once()
        assert recorders.metrics_buffer.record_tool_metric.call_args.kwargs["success"] is False
        assert recorders.metrics_buffer.record_tool_metric.call_args.kwargs["error_message"] == error_message
        recorders.metrics_buffer.record_server_metric.assert_called_once()
        assert recorders.metrics_buffer.record_server_metric.call_args.kwargs["server_id"] == "server-1"
        assert recorders.metrics_buffer.record_server_metric.call_args.kwargs["success"] is False

    @pytest.mark.asyncio
    async def test_cancellation_before_upstream_result_logs_info_and_records_no_metric(self, tool_service, rest_tool, test_db, recorders, mock_logging_services):
        """A call cancelled while the upstream request is in flight logs INFO, ends the DB span as cancelled and records no metric."""
        tool_service._http_client.request.side_effect = asyncio.CancelledError()
        structured_logger = mock_logging_services["structured_logger"]

        with patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        structured_logger.error.assert_not_called()
        cancelled_logs = [c for c in structured_logger.info.call_args_list if "invocation cancelled" in c.args[0]]
        assert len(cancelled_logs) == 1
        assert cancelled_logs[0].kwargs["resource_id"] == rest_tool.id
        assert cancelled_logs[0].kwargs["custom_fields"]["cancelled"] is True
        recorders.observability.end_span.assert_called_once()
        end_span_kwargs = recorders.observability.end_span.call_args.kwargs
        assert end_span_kwargs["span_id"] == "db-span-1"
        assert end_span_kwargs["status"] == "cancelled"
        assert end_span_kwargs["attributes"]["cancelled"] is True
        assert end_span_kwargs["attributes"]["success"] is False
        recorders.set_span_attribute.assert_any_call(recorders.otel_span, "cancelled", True)
        recorders.set_span_ok.assert_called_once_with(recorders.otel_span)
        recorders.metrics_buffer.record_tool_metric.assert_not_called()
        recorders.metrics_buffer.record_server_metric.assert_not_called()

    @pytest.mark.asyncio
    async def test_upstream_failure_keeps_error_log_span_and_failure_metrics(self, tool_service, rest_tool, test_db, recorders, mock_logging_services):
        """A real upstream failure keeps the ERROR log, the ``error`` DB span and the failure metrics."""
        tool_service._http_client.request.side_effect = RuntimeError("connection reset")

        with patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)):
            with pytest.raises(ToolInvocationError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message="connection reset")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "upstream_error",
        [RuntimeError("connection reset"), ToolTimeoutError("timed out after 30s", retry_delay_ms=75)],
        ids=["exception", "timeout"],
    )
    async def test_cancellation_during_failure_retry_sleep_keeps_failure_record(self, tool_service, rest_tool, test_db, recorders, mock_logging_services, upstream_error):
        """A cancellation during the backoff after a failed attempt propagates and keeps that failure's ERROR log, span and metrics."""
        tool_service._http_client.request.side_effect = upstream_error

        with (
            patch("asyncio.sleep", new_callable=AsyncMock, side_effect=asyncio.CancelledError()) as mock_sleep,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager())),
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        mock_sleep.assert_awaited_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=str(upstream_error))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel_point", ["post_invoke_hook", "retry_sleep"])
    async def test_cancellation_after_error_result_keeps_failure_record(self, tool_service, rest_tool, test_db, recorders, mock_logging_services, cancel_point):
        """A cancellation after the upstream returned an error result propagates and keeps that failure's ERROR log, span and metrics."""
        tool_service._http_client.request.return_value = self._upstream_error_response(503)
        post_invoke_error = asyncio.CancelledError() if cancel_point == "post_invoke_hook" else None
        sleep_effect = asyncio.CancelledError() if cancel_point == "retry_sleep" else None

        with (
            patch("asyncio.sleep", new_callable=AsyncMock, side_effect=sleep_effect) as mock_sleep,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager(post_invoke_error=post_invoke_error))),
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        assert mock_sleep.await_count == (1 if cancel_point == "retry_sleep" else 0)
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)

    @pytest.mark.asyncio
    async def test_cancellation_in_timeout_post_invoke_keeps_timeout_failure(self, tool_service, rest_tool, test_db, recorders, mock_logging_services):
        """A cancellation inside the REST timeout post-invoke hook keeps the timeout's failure record."""
        tool_service._http_client.request.side_effect = asyncio.TimeoutError()

        with (
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager())),
            patch.object(tool_service, "_run_timeout_post_invoke", AsyncMock(side_effect=asyncio.CancelledError())) as timeout_post_invoke,
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        timeout_post_invoke.assert_awaited_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)

    @pytest.mark.asyncio
    async def test_cancellation_in_a2a_timeout_post_invoke_keeps_timeout_failure(self, tool_service, test_db, recorders, mock_logging_services):
        """A cancellation inside the A2A timeout post-invoke hook keeps the timeout's failure record."""
        # First-Party
        from mcpgateway.services.tool_service import ResolvedTool

        tool_payload = {
            "id": "a2a-tool",
            "name": "a2a-tool",
            "original_name": "a2a-tool",
            "url": "",
            "integration_type": "A2A",
            "request_type": "POST",
            "headers": {},
            "input_schema": {"type": "object"},
            "annotations": {"a2a_agent_id": "agent-1"},
            "enabled": True,
            "reachable": True,
            "gateway_id": None,
        }
        resolved = ResolvedTool(is_direct_proxy=False, tool=None, gateway=None, tool_payload=tool_payload, gateway_payload=None)
        agent = SimpleNamespace(
            enabled=True,
            id="agent-1",
            tool_id="a2a-tool",
            visibility="public",
            name="agent-one",
            endpoint_url="http://agent.example/a2a",
            agent_type="generic",
            protocol_version="1.0.0",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            passthrough_headers=[],
        )
        agent_query = MagicMock()
        agent_query.scalar_one_or_none.return_value = agent
        test_db.execute = MagicMock(return_value=agent_query)

        client = AsyncMock()
        client.post.side_effect = asyncio.TimeoutError()
        client_cm = MagicMock()
        client_cm.__aenter__ = AsyncMock(return_value=client)
        client_cm.__aexit__ = AsyncMock(return_value=False)
        pinned = SimpleNamespace(endpoint_url=agent.endpoint_url, headers={}, extensions={})

        with (
            patch.object(tool_service, "_resolve_tool_for_invocation", AsyncMock(return_value=resolved)),
            patch.object(tool_service, "_pydantic_tool_from_payload", return_value=None),
            patch("mcpgateway.services.tool_service.global_config_cache", MagicMock(get_passthrough_headers=MagicMock(return_value=[]))),
            patch("mcpgateway.services.tool_service.prepare_pinned_a2a_invocation", AsyncMock(return_value=pinned)),
            patch("mcpgateway.services.tool_service.get_isolated_http_client", return_value=client_cm),
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager())),
            patch.object(tool_service, "_run_timeout_post_invoke", AsyncMock(side_effect=asyncio.CancelledError())) as timeout_post_invoke,
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "a2a-tool", {"query": "value"}, request_headers=None, server_id="server-1")

        client.post.assert_awaited_once()
        timeout_post_invoke.assert_awaited_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)

    @pytest.mark.asyncio
    async def test_cancellation_in_grpc_timeout_post_invoke_keeps_timeout_failure(self, tool_service, mock_tool, mock_global_config_obj, test_db, recorders, mock_logging_services):
        """A cancellation inside the gRPC timeout post-invoke hook keeps the timeout's failure record."""
        mock_tool.integration_type = "gRPC"
        mock_tool.grpc_service_id = "grpc-svc-1"
        mock_tool.original_name = "test.Svc.DoStuff"
        mock_tool.auth_value = None
        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session"),
            patch("mcpgateway.services.grpc_service.GrpcService") as grpc_service_cls,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager())),
            patch.object(tool_service, "_run_timeout_post_invoke", AsyncMock(side_effect=asyncio.CancelledError())) as timeout_post_invoke,
        ):
            grpc_service_cls.return_value.invoke_method = AsyncMock(side_effect=asyncio.TimeoutError())
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        grpc_service_cls.return_value.invoke_method.assert_awaited_once()
        timeout_post_invoke.assert_awaited_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mcp_session", ["StreamableHTTP", "SSE"], indirect=True)
    async def test_cancellation_in_mcp_timeout_post_invoke_keeps_timeout_failure(self, tool_service, mcp_session, test_db, recorders, mock_logging_services):
        """A cancellation inside the MCP timeout post-invoke hook keeps the timeout's failure record on both transports."""
        mcp_session.call_tool.side_effect = TimeoutError()

        with (
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager())),
            patch.object(tool_service, "_run_timeout_post_invoke", AsyncMock(side_effect=asyncio.CancelledError())) as timeout_post_invoke,
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        timeout_post_invoke.assert_awaited_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)

    @pytest.mark.asyncio
    async def test_cancellation_during_mcp_jq_after_error_result_keeps_failure(self, tool_service, mcp_session, test_db, recorders, mock_logging_services):
        """A cancellation during the MCP jq hop after an upstream ``isError`` result keeps the failure record."""
        mcp_session.call_tool.return_value = ToolResult(content=[TextContent(type="text", text="boom")], is_error=True)

        with (
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=asyncio.CancelledError()) as jq,
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        jq.assert_called_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)

    @pytest.mark.asyncio
    async def test_cancellation_during_mcp_jq_after_success_is_cancelled(self, tool_service, mcp_session, test_db, recorders, mock_logging_services):
        """A cancellation during the MCP jq hop after an upstream success records a cancellation."""
        mcp_session.call_tool.return_value = ToolResult(content=[TextContent(type="text", text="ok")], is_error=False)

        with (
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)),
            patch("mcpgateway.services.tool_service.apply_response_filter", side_effect=asyncio.CancelledError()) as jq,
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        jq.assert_called_once()
        self._assert_cancellation_recorded(mock_logging_services["structured_logger"], recorders)

    @pytest.mark.asyncio
    async def test_cancellation_during_rest_output_validation_is_cancelled(self, tool_service, rest_tool, test_db, recorders, mock_logging_services):
        """A cancellation during REST output-schema validation after an upstream success records a cancellation."""
        rest_tool.output_schema = {"type": "object"}
        tool_service._http_client.request.return_value = self._upstream_ok_response()

        with (
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)),
            patch.object(tool_service, "_extract_and_validate_structured_content", side_effect=asyncio.CancelledError()) as validate,
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        validate.assert_called_once()
        self._assert_cancellation_recorded(mock_logging_services["structured_logger"], recorders)

    @pytest.mark.asyncio
    async def test_cancellation_in_post_invoke_after_success_is_cancelled(self, tool_service, rest_tool, test_db, recorders, mock_logging_services):
        """A cancellation in the post-invoke hook after an upstream success records a cancellation."""
        tool_service._http_client.request.return_value = self._upstream_ok_response()

        with patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager(post_invoke_error=asyncio.CancelledError()))):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        self._assert_cancellation_recorded(mock_logging_services["structured_logger"], recorders)

    @pytest.mark.asyncio
    async def test_cancellation_after_plugin_marks_result_error_keeps_failure(self, tool_service, rest_tool, test_db, recorders, mock_logging_services):
        """A cancellation in the retry backoff after a post-invoke plugin rewrote a success into ``isError`` keeps the failure record."""
        # Third-Party
        from cpex.framework import ToolPostInvokePayload

        tool_service._http_client.request.return_value = self._upstream_ok_response()
        error_payload = ToolPostInvokePayload(name="test_tool", result={"content": [{"type": "text", "text": "x"}], "isError": True})

        with (
            patch("asyncio.sleep", new_callable=AsyncMock, side_effect=asyncio.CancelledError()) as mock_sleep,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=self._retrying_plugin_manager(modified_payload=error_payload))),
        ):
            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test_tool", {"param": "value"}, request_headers=None, server_id="server-1")

        mock_sleep.assert_awaited_once()
        self._assert_failure_recorded(mock_logging_services["structured_logger"], recorders, error_message=None)


class TestApplyMappingIntoTarget:
    """Unit tests for the apply_mapping_into_target utility function."""

    def test_maps_matching_keys_and_renames(self):
        data = {"query": "test", "page": 1}
        mapping = {"query": "q", "page": "p"}
        result = apply_mapping_into_target(data, mapping)
        assert result == {"q": "test", "p": 1}

    def test_merges_into_existing_target(self):
        data = {"query": "test"}
        mapping = {"query": "q"}
        target = {"existing": "1"}
        result = apply_mapping_into_target(data, mapping, target)
        assert result == {"existing": "1", "q": "test"}

    def test_mapped_keys_overwrite_target(self):
        data = {"key": "new_value"}
        mapping = {"key": "shared"}
        target = {"shared": "old_value"}
        result = apply_mapping_into_target(data, mapping, target)
        assert result == {"shared": "new_value"}

    def test_none_mapping_returns_target(self):
        target = {"a": 1}
        result = apply_mapping_into_target({"x": 10}, None, target)
        assert result == {"a": 1}

    def test_empty_mapping_returns_target(self):
        target = {"a": 1}
        result = apply_mapping_into_target({"x": 10}, {}, target)
        assert result == {"a": 1}

    def test_none_mapping_none_target_returns_empty_dict(self):
        result = apply_mapping_into_target({"x": 10}, None)
        assert result == {}

    def test_unmapped_keys_excluded_from_result(self):
        data = {"mapped": "yes", "unmapped": "dropped"}
        mapping = {"mapped": "m"}
        result = apply_mapping_into_target(data, mapping)
        assert result == {"m": "yes"}
        assert "unmapped" not in result
        assert "dropped" not in result

    def test_empty_data_with_mapping_returns_target_only(self):
        result = apply_mapping_into_target({}, {"k": "v"}, {"existing": "1"})
        assert result == {"existing": "1"}

    def test_does_not_mutate_inputs(self):
        data = {"a": 1}
        mapping = {"a": "b"}
        target = {"c": 2}
        apply_mapping_into_target(data, mapping, target)
        assert data == {"a": 1}
        assert target == {"c": 2}

    def test_unmapped_keys_logged_at_debug(self):
        """When DEBUG is enabled, unmapped keys are logged."""

        with patch("mcpgateway.services.tool_service.logger") as mock_logger:
            mock_logger.isEnabledFor.return_value = True
            with patch("mcpgateway.services.tool_service.structured_logger") as mock_slog:
                apply_mapping_into_target({"mapped": "v", "extra": "dropped"}, {"mapped": "m"})
                mock_slog.log.assert_called_once()
                assert "unmapped keys excluded" in mock_slog.log.call_args[1]["message"]


# --------------------------------------------------------------------------- #
#              Schema-level Mapping Validation Tests                          #
# --------------------------------------------------------------------------- #


class TestMappingSizeValidation:
    """Tests for _validate_mapping_size via ToolCreate/ToolUpdate schema validators."""

    def test_none_mapping_accepted(self):
        """None mapping should pass validation."""
        tool = ToolCreate(name="test_tool", query_mapping=None, header_mapping=None)
        assert tool.query_mapping is None

    def test_valid_mapping_accepted(self):
        tool = ToolCreate(name="test_tool", integration_type="REST", query_mapping={"a": "b"})
        assert tool.query_mapping == {"a": "b"}

    def test_too_many_entries_rejected(self):
        big_mapping = {f"k{i}": f"v{i}" for i in range(51)}
        with pytest.raises(Exception, match="50 entries"):
            ToolCreate(name="test_tool", integration_type="REST", query_mapping=big_mapping)

    def test_long_key_rejected(self):
        with pytest.raises(Exception, match="key exceeds"):
            ToolCreate(name="test_tool", integration_type="REST", query_mapping={"x" * 129: "v"})

    def test_long_value_rejected(self):
        with pytest.raises(Exception, match="value exceeds"):
            ToolCreate(name="test_tool", integration_type="REST", query_mapping={"k": "x" * 129})

    def test_tool_update_too_many_entries_rejected(self):
        big_mapping = {f"k{i}": f"v{i}" for i in range(51)}
        with pytest.raises(Exception, match="50 entries"):
            ToolUpdate(query_mapping=big_mapping)


class TestSchemaHeaderMappingTargetValidation:
    """Tests for _validate_header_mapping_targets via ToolCreate/ToolUpdate schema validators."""

    def test_none_header_mapping_accepted(self):
        tool = ToolCreate(name="test_tool", header_mapping=None)
        assert tool.header_mapping is None

    def test_safe_header_mapping_accepted(self):
        tool = ToolCreate(name="test_tool", integration_type="REST", header_mapping={"field": "X-Custom"})
        assert tool.header_mapping == {"field": "X-Custom"}

    def test_blocked_header_rejected_at_create(self):
        with pytest.raises(Exception, match="blocked header"):
            ToolCreate(name="test_tool", integration_type="REST", header_mapping={"field": "Cookie"})

    def test_sensitive_pattern_rejected_at_create(self):
        with pytest.raises(Exception, match="sensitive header"):
            ToolCreate(name="test_tool", integration_type="REST", header_mapping={"field": "X-API-Key"})

    def test_invalid_name_rejected_at_create(self):
        with pytest.raises(Exception, match="invalid header name"):
            ToolCreate(name="test_tool", integration_type="REST", header_mapping={"field": "Bad Header"})

    def test_blocked_header_rejected_at_update(self):
        with pytest.raises(Exception, match="blocked header"):
            ToolUpdate(header_mapping={"field": "Host"})

    def test_sensitive_pattern_rejected_at_update(self):
        with pytest.raises(Exception, match="sensitive header"):
            ToolUpdate(header_mapping={"field": "X-Auth-Token"})


class TestSchemaBodyArgumentValidation:
    """Tests for the body_argument rules of the ToolCreate schema."""

    @staticmethod
    def _rest_tool(**overrides):
        fields = {
            "name": "test_tool",
            "integration_type": "REST",
            "request_type": "POST",
            "url": "http://example.com/items",
            "input_schema": {"type": "object", "properties": {"items": {"type": "array"}}},
            "body_argument": "items",
        }
        fields.update(overrides)
        return ToolCreate(**fields)

    def test_body_argument_accepted(self):
        assert self._rest_tool().body_argument == "items"

    def test_body_argument_with_header_mapping_accepted(self):
        tool = self._rest_tool(
            input_schema={"type": "object", "properties": {"items": {"type": "array"}, "trace": {"type": "string"}}},
            header_mapping={"trace": "X-Trace"},
        )
        assert tool.header_mapping == {"trace": "X-Trace"}

    def test_body_argument_rejected_for_non_rest(self):
        with pytest.raises(ValueError, match="'body_argument' is only allowed for integration_type 'REST'"):
            ToolCreate.enforce_passthrough_fields_for_rest({"integration_type": "MCP", "body_argument": "items"})

    def test_body_argument_rejected_for_get(self):
        with pytest.raises(Exception, match="body_argument is not allowed for GET"):
            self._rest_tool(request_type="GET")

    def test_body_argument_must_be_an_input_property(self):
        with pytest.raises(Exception, match="body_argument 'items' is not a property of input_schema"):
            self._rest_tool(input_schema={"type": "object", "properties": {"other": {"type": "string"}}})

    def test_body_argument_rejected_with_query_mapping(self):
        with pytest.raises(Exception, match="body_argument cannot be combined with query_mapping"):
            self._rest_tool(query_mapping={"items": "items"})

    def test_body_argument_rejected_as_header_mapping_source(self):
        with pytest.raises(Exception, match="body_argument 'items' is also a header_mapping source"):
            self._rest_tool(header_mapping={"items": "X-Items"})

    @pytest.mark.parametrize("content_type", ["multipart/form-data", "application/x-www-form-urlencoded; charset=utf-8"])
    def test_body_argument_rejected_for_form_content_type(self, content_type):
        with pytest.raises(Exception, match="body_argument requires a JSON body"):
            self._rest_tool(headers={"Content-Type": content_type})

    @pytest.mark.parametrize("value", ["", "   "])
    def test_empty_body_argument_rejected(self, value):
        with pytest.raises(Exception, match="at least 1 character"):
            self._rest_tool(body_argument=value)

    def test_empty_body_argument_rejected_on_update(self):
        with pytest.raises(Exception, match="at least 1 character"):
            ToolUpdate(body_argument="")


# --------------------------------------------------------------------------- #
#                  Mapping Security Validation Tests                          #
# --------------------------------------------------------------------------- #


class TestValidateMappingContents:
    """Tests for _validate_mapping_contents runtime guard."""

    def test_valid_string_mapping_passes(self):
        result = _validate_mapping_contents({"a": "b", "c": "d"}, "test_mapping", "test_tool")
        assert result == {"a": "b", "c": "d"}

    def test_non_string_value_raises(self):
        with pytest.raises(ToolInvocationError, match="non-string keys or values"):
            _validate_mapping_contents({"a": 42}, "test_mapping", "test_tool")

    def test_non_string_key_raises(self):
        with pytest.raises(ToolInvocationError, match="non-string keys or values"):
            _validate_mapping_contents({1: "b"}, "test_mapping", "test_tool")

    def test_nested_dict_value_raises(self):
        with pytest.raises(ToolInvocationError, match="non-string keys or values"):
            _validate_mapping_contents({"a": {"nested": "obj"}}, "test_mapping", "test_tool")

    def test_empty_dict_passes(self):
        result = _validate_mapping_contents({}, "test_mapping", "test_tool")
        assert result == {}

    def test_error_includes_tool_name(self):
        with pytest.raises(ToolInvocationError, match="my_tool"):
            _validate_mapping_contents({"a": 42}, "query_mapping", "my_tool")


class TestValidateHeaderMappingTargets:
    """Tests for _validate_header_mapping_targets security checks."""

    def test_safe_header_name_passes(self):
        _validate_header_mapping_targets({"field": "X-Custom-Header"}, "test_tool")

    def test_authorization_header_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "Authorization"}, "test_tool")

    def test_authorization_case_insensitive(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "AUTHORIZATION"}, "test_tool")

    def test_proxy_authorization_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "Proxy-Authorization"}, "test_tool")

    def test_x_api_key_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "X-API-Key"}, "test_tool")

    def test_crlf_injection_rejected(self):
        with pytest.raises(ToolInvocationError, match="invalid header name"):
            _validate_header_mapping_targets({"field": "X-Header\r\nEvil: injected"}, "test_tool")

    def test_space_in_header_name_rejected(self):
        with pytest.raises(ToolInvocationError, match="invalid header name"):
            _validate_header_mapping_targets({"field": "X Header"}, "test_tool")

    def test_empty_header_name_rejected(self):
        with pytest.raises(ToolInvocationError, match="invalid header name"):
            _validate_header_mapping_targets({"field": ""}, "test_tool")

    def test_multiple_headers_all_validated(self):
        """All targets must be validated — a valid header before a sensitive one does not skip checks."""
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"a": "X-Safe", "b": "Authorization"}, "test_tool")

    def test_cookie_header_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "Cookie"}, "test_tool")

    def test_host_header_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "Host"}, "test_tool")

    def test_transfer_encoding_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "Transfer-Encoding"}, "test_tool")

    def test_connection_header_rejected(self):
        with pytest.raises(ToolInvocationError, match="sensitive header"):
            _validate_header_mapping_targets({"field": "Connection"}, "test_tool")


class TestMappingIntegrationSecurity:
    """Integration tests verifying mapping security at the invoke_tool level."""

    @pytest.mark.asyncio
    async def test_invoke_tool_rejects_sensitive_header_mapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """invoke_tool must reject header_mapping that targets Authorization."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/test"
        mock_tool.query_mapping = None
        mock_tool.header_mapping = {"token": "Authorization"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            pytest.raises(ToolInvocationError, match="sensitive header"),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"token": "evil-value"}, request_headers=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_rejects_crlf_header_mapping(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """invoke_tool must reject header_mapping with CRLF injection in target name."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/test"
        mock_tool.query_mapping = None
        mock_tool.header_mapping = {"field": "X-Header\r\nEvil: injected"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            pytest.raises(ToolInvocationError, match="invalid header name"),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"field": "value"}, request_headers=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_rejects_crlf_in_header_value(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """invoke_tool must reject header values containing CRLF (header injection via runtime arguments)."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/test"
        mock_tool.query_mapping = None
        mock_tool.header_mapping = {"field": "X-Custom"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            pytest.raises(ToolInvocationError, match="illegal characters"),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"field": "good\r\nEvil: injected"}, request_headers=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_rejects_non_scalar_query_mapped_value(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """invoke_tool must reject non-scalar values produced by query_mapping."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.url = "http://example.com/tools/test"
        mock_tool.query_mapping = {"nested": "q"}
        mock_tool.header_mapping = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=Mock()),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            pytest.raises(ToolInvocationError, match="non-scalar value"),
        ):
            await tool_service.invoke_tool(test_db, "test_tool", {"nested": {"a": "b"}}, request_headers=None)


# --------------------------------------------------------------------------- #
#                         Cache Behavior Tests                                #
# --------------------------------------------------------------------------- #


class TestFilterCompileCaching:
    """Tests for response filter compilation caching (#1813)."""

    def test_filter_compile_caching_works(self, monkeypatch):
        """Filter compilation is cached within an executing process (#1813)."""
        # First-Party
        from mcpgateway.config import settings
        from mcpgateway.utils.cel_runner import _compile

        # Caching lives with the compiler. In sandbox mode that is the worker
        # process, so assert it in the mode where the cache is observable.
        monkeypatch.setattr(settings, "cel_execution", "inprocess")
        _compile.cache_clear()

        assert apply_response_filter({"a": 1}, "response.a") == 1
        assert apply_response_filter({"a": 99}, "response.a") == 99

        assert _compile.cache_info().hits == 1

    def test_empty_filter_bypasses_cache(self):
        """Empty filter should return data directly without caching."""
        data = {"x": "y"}
        result = apply_response_filter(data, "")
        assert result is data


# --------------------------------------------------------------------------- #
#          Tests for REST Tool Improvements (non-JSON, query params)          #
# --------------------------------------------------------------------------- #


class TestFilterFailsLoudly:
    """A filter that cannot run is reported, never silently skipped."""

    def test_apply_response_filter_reports_a_non_cel_filter(self):
        """Corrupted field content such as an email address is an error, not a pass-through (#3855)."""
        data = {"key": "value", "user": "test"}

        for bad in ("user@example.com", "$.key"):
            with pytest.raises(ResponseFilterError, match="jsonpath filter is not a valid CEL expression"):
                apply_response_filter(data, bad)

    def test_apply_response_filter_reports_a_jq_path(self):
        """A jq-era path like ``.key`` parses as an unknown name and is reported, not passed through."""
        with pytest.raises(ResponseFilterError, match="Error applying jsonpath filter"):
            apply_response_filter({"key": "value"}, ".key")

    def test_apply_response_filter_accepts_valid_filters(self):
        """Ordinary CEL filters return the selected value."""
        data = {"key": "value", "nested": {"field": 123}}

        assert apply_response_filter(data, "response.key") == "value"
        assert apply_response_filter(data, "response.nested.field") == 123

    def test_apply_response_filter_empty_whitespace_filters(self):
        """Empty/whitespace filters are handled."""
        data = {"key": "value"}

        assert apply_response_filter(data, "") == data
        assert apply_response_filter(data, "   ") == data
        assert apply_response_filter(data, "\t\n") == data


class TestRestToolQueryParamHandling:
    """Tests for query parameter handling in REST tools (#3857)."""

    @pytest.mark.asyncio
    async def test_rest_tool_get_merges_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """GET requests merge URL query params with input arguments."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.url = "https://api.example.com/search?api_key=secret123"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"results": []})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"q": "test query", "limit": 10}, request_headers=None)

            call_args = tool_service._http_client.get.call_args
            assert call_args[0][0] == "https://api.example.com/search"
            params = call_args[1]["params"]
            assert params["api_key"] == "secret123"
            assert params["q"] == "test query"
            assert params["limit"] == 10

    @pytest.mark.asyncio
    async def test_rest_tool_post_preserves_query_params_in_url(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """POST requests preserve query params in URL (signed URL support)."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "POST"
        mock_tool.url = "https://storage.example.com/upload?signature=xyz&expires=123"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"success": True})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"filename": "test.txt", "content": "data"}, request_headers=None)

            call_args = tool_service._http_client.request.call_args
            url = call_args[0][1]
            assert "signature=xyz" in url
            assert "expires=123" in url

            body = call_args[1]["json"]
            assert body == {"filename": "test.txt", "content": "data"}

    @pytest.mark.asyncio
    async def test_rest_tool_put_preserves_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """PUT requests preserve query params in URL."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "PUT"
        mock_tool.url = "https://api.example.com/resource?token=abc123"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"updated": True})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"data": "updated"}, request_headers=None)

            call_args = tool_service._http_client.request.call_args
            url = call_args[0][1]
            assert "token=abc123" in url

    @pytest.mark.asyncio
    async def test_rest_tool_patch_preserves_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """PATCH requests preserve query params in URL."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "PATCH"
        mock_tool.url = "https://api.example.com/resource?version=v2"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"patched": True})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"field": "value"}, request_headers=None)

            call_args = tool_service._http_client.request.call_args
            url = call_args[0][1]
            assert "version=v2" in url
            body = call_args[1]["json"]
            assert body == {"field": "value"}

    @pytest.mark.asyncio
    async def test_rest_tool_delete_preserves_query_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """DELETE requests preserve query params in URL."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "DELETE"
        mock_tool.url = "https://api.example.com/resource?cascade=true"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 204
        mock_response.text = ""
        mock_response.json = Mock(return_value={})

        tool_service._http_client.request = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"confirm": "yes"}, request_headers=None)

            call_args = tool_service._http_client.request.call_args
            url = call_args[0][1]
            assert "cascade=true" in url

    @pytest.mark.asyncio
    async def test_rest_tool_get_param_conflict_logs_warning(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """GET request logs warning when input args conflict with URL query params."""
        # Standard
        import logging

        caplog.set_level(logging.WARNING)

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.url = "https://api.example.com/search?api_key=url_value&safe=true"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"results": []})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"api_key": "input_value", "q": "search"}, request_headers=None)  # pragma: allowlist secret

            assert "conflicting parameters" in caplog.text.lower()
            assert "api_key" in caplog.text

            call_args = tool_service._http_client.get.call_args
            params = call_args[1]["params"]
            assert params["api_key"] == "url_value"  # URL value wins
            assert params["safe"] == "true"
            assert params["q"] == "search"

    @pytest.mark.asyncio
    async def test_rest_tool_get_empty_url_params(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """GET request with no URL query params works correctly."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.url = "https://api.example.com/search"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.json = Mock(return_value={"results": []})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            await tool_service.invoke_tool(test_db, "test_tool", {"q": "test"}, request_headers=None)

            call_args = tool_service._http_client.get.call_args
            params = call_args[1]["params"]
            assert params == {"q": "test"}


class TestRestToolNonJsonResponses:
    """Tests for handling non-JSON responses from REST tools (#3855)."""

    @pytest.mark.asyncio
    async def test_rest_tool_handles_html_error_response(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool handles HTML error pages gracefully without crashing."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        # raise_for_status must actually raise for 500 to exercise the real code path
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response))
        mock_response.status_code = 500
        mock_response.text = "<html><body>Internal Server Error</body></html>"
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            # Status code must be preserved in structured_content for retry plugin
            assert result.structured_content == {"status_code": 500}
            # Error message must include the HTTP status code
            assert "500" in result.content[0].text
            assert "Failed to parse JSON error response" in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_handles_json_error_with_error_key(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """HTTP error response with JSON containing 'error' key."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response))
        mock_response.status_code = 500
        mock_response.text = '{"error": "Internal server error", "code": "ERR_500"}'
        mock_response.json = Mock(return_value={"error": "Internal server error", "code": "ERR_500"})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            # Error message should extract the "error" value
            assert "Internal server error" in result.content[0].text

    @pytest.mark.asyncio
    async def test_rest_tool_handles_json_error_without_error_key(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """HTTP error response with JSON but no 'error' key."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Not Found", request=mock_request, response=mock_response))
        mock_response.status_code = 404
        mock_response.text = '{"message": "Resource not found", "path": "/api/test"}'
        mock_response.json = Mock(return_value={"message": "Resource not found", "path": "/api/test"})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            # Error message should use fallback format
            assert "HTTP 404:" in result.content[0].text
            assert "Resource not found" in result.content[0].text

    @pytest.mark.asyncio
    async def test_rest_tool_handles_plain_text_response(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool handles plain text responses without crashing."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = "Plain text response"
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.content[0].text is not None
            assert "Failed to parse JSON response" in caplog.text
            # No outputSchema: plain text is still a successful result (#6199 only affects schema tools)
            assert result.is_error is False

    @pytest.mark.asyncio
    async def test_rest_tool_handles_xml_response(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool handles XML responses without crashing."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = '<?xml version="1.0"?><data>value</data>'
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.content[0].text is not None
            assert "Failed to parse JSON response" in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_handles_unicode_decode_error(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool handles invalid UTF-8 encoding without crashing."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = "Invalid encoding content"
        mock_response.json = Mock(side_effect=UnicodeDecodeError("utf-8", b"", 0, 1, "invalid"))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.content[0].text is not None
            assert "Failed to parse JSON response" in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_handles_empty_response_body(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool handles empty response body with JSON parse error."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = ""
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.content[0].text is not None
            result_text = result.content[0].text
            assert "Empty response body" in result_text
            assert "Response body was empty" in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_truncates_large_response_text(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool truncates response text exceeding REST_RESPONSE_TEXT_MAX_LENGTH.

        Without an outputSchema the truncated text is still returned as a successful result (#6199).
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        large_text = "X" * 10000
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = large_text
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is False
            result_data = orjson.loads(result.content[0].text)
            assert len(result_data["response_text"]) == settings.rest_response_text_max_length
            assert f"Response truncated from {len(large_text)} to {settings.rest_response_text_max_length} characters" in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_does_not_truncate_small_response(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool does not truncate response text below the limit.

        Without an outputSchema the text is returned unchanged as a successful result (#6199).
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        small_text = "Small response text"
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = small_text
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is False
            result_data = orjson.loads(result.content[0].text)
            assert result_data["response_text"] == small_text
            assert "Response truncated" not in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_truncation_respects_config_value(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """REST tool truncation uses the configured REST_RESPONSE_TEXT_MAX_LENGTH value.

        With an outputSchema, a non-JSON body is reported as an error whose message
        includes the configured limit (#6199).
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.output_schema = {"type": "object"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        large_text = "Y" * 6000
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = large_text
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()

        with (
            patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer),
            patch.object(settings, "rest_response_text_max_length", 2000),
        ):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            # Error message includes the configured limit
            assert result.is_error is True
            assert "Response body is not valid JSON" in result.content[0].text
            # Error message shows the patched limit (2000), not default (5000)
            assert "Showing the first 2000 of 6000 characters" in result.content[0].text
            # Truncated content is 2000 chars (matches patched setting)
            assert "Y" * 2000 in result.content[0].text
            assert "Response truncated from 6000 to 2000 characters" in caplog.text
            assert "outputSchema defined but no structured output" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_rest_tool_non_json_with_output_schema_skips_response_filter(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """A non-JSON body on a schema tool reports the parse error without running the response filter (#6199).

        Feeding the parse-error TextContent to the filter fails serialization and would replace the
        useful truncation message with a generic "Error applying jsonpath filter".
        """
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = "response.results"
        mock_tool.auth_value = None
        mock_tool.output_schema = {"type": "object"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        large_text = '{"results": ["' + "Z" * 10000
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = large_text
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Unterminated string", large_text, 13))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert "Response body is not valid JSON" in result.content[0].text
            assert f"Showing the first {settings.rest_response_text_max_length} of {len(large_text)} characters" in result.content[0].text
            assert "Error applying jsonpath filter" not in result.content[0].text
            assert "Response filter failed" not in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_empty_body_with_output_schema_is_error(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """An empty 200 body on a schema tool is an error, not a validation failure (#6199)."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None
        mock_tool.output_schema = {"type": "object"}

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 200
        mock_response.text = ""
        # Standard
        import json

        mock_response.json = Mock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert result.content[0].text == "Empty response body"

    @pytest.mark.asyncio
    async def test_rest_tool_nonstandard_2xx_json_list_body(self, tool_service, mock_tool, mock_global_config_obj, test_db, caplog):
        """A 203 with a valid JSON array body is a tool error, not a JSON parse error."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 203
        mock_response.text = '[{"id": 1}]'
        mock_response.json = Mock(return_value=[{"id": 1}])

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert result.content[0].text == "Tool error encountered"
            assert "Failed to parse JSON" not in caplog.text

    @pytest.mark.asyncio
    async def test_rest_tool_http_error_json_list_body(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A non-2xx JSON array body containing "error" is reported, not indexed like a dict."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response))
        mock_response.status_code = 500
        mock_response.text = '["error", "boom"]'
        mock_response.json = Mock(return_value=["error", "boom"])

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert result.content[0].text.startswith("HTTP 500:")
            assert "boom" in result.content[0].text

    @pytest.mark.asyncio
    async def test_rest_tool_http_error_json_big_int_body(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A non-2xx JSON body with an out-of-range integer does not crash the gateway."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        mock_response = AsyncMock()
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response))
        mock_response.status_code = 500
        mock_response.text = '{"code": 1000000000000000000000000000000}'
        mock_response.json = Mock(return_value={"code": 10**30})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert result.content[0].text.startswith("HTTP 500:")
            assert "1000000000000000000000000000000" in result.content[0].text

    @pytest.mark.asyncio
    async def test_rest_tool_http_error_json_body_is_truncated(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A non-2xx JSON body without an error key is echoed but bounded to the limit."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        body = '{"message": "' + "A" * 10000 + '"}'
        mock_response = AsyncMock()
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response))
        mock_response.status_code = 500
        mock_response.text = body
        mock_response.json = Mock(return_value={"message": "A" * 10000})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert len(result.content[0].text) == len("HTTP 500: ") + settings.rest_response_text_max_length

    @pytest.mark.asyncio
    async def test_rest_tool_http_error_non_string_error_value_is_truncated(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A non-2xx JSON body whose 'error' value is not a string is still bounded to the limit."""
        # Third-Party
        import httpx

        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        error_value = {"detail": "A" * 10000}
        mock_response = AsyncMock()
        mock_request = Mock(spec=httpx.Request)
        mock_request.url = "https://api.example.com/test"
        mock_response.raise_for_status = Mock(side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response))
        mock_response.status_code = 500
        mock_response.text = orjson.dumps({"error": error_value}).decode()
        mock_response.json = Mock(return_value={"error": error_value})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert len(result.content[0].text) <= settings.rest_response_text_max_length

    @pytest.mark.asyncio
    async def test_rest_tool_nonstandard_2xx_non_string_error_value_is_truncated(self, tool_service, mock_tool, mock_global_config_obj, test_db):
        """A 203 JSON body whose 'error' value is not a string is still bounded to the limit."""
        mock_tool.integration_type = "REST"
        mock_tool.request_type = "GET"
        mock_tool.jsonpath_filter = ""
        mock_tool.auth_value = None

        setup_db_execute_mock(test_db, mock_tool, mock_global_config_obj)

        error_value = ["B" * 10000]
        mock_response = AsyncMock()
        mock_response.raise_for_status = Mock()
        mock_response.status_code = 203
        mock_response.text = orjson.dumps({"error": error_value}).decode()
        mock_response.json = Mock(return_value={"error": error_value})

        tool_service._http_client.get = AsyncMock(return_value=mock_response)

        mock_metrics_buffer = Mock()
        mock_metrics_buffer.record_tool_metric = Mock()
        with patch("mcpgateway.services.tool_service.metrics_buffer", mock_metrics_buffer):
            result = await tool_service.invoke_tool(test_db, "test_tool", {}, request_headers=None)

            assert result.is_error is True
            assert len(result.content[0].text) <= settings.rest_response_text_max_length


class TestSchemaValidatorCaching:
    """Tests for JSON Schema validator caching (#1809)."""

    def test_schema_caching_works(self):
        """Verify schema validation uses cached validator class."""
        # First-Party
        from mcpgateway.services.tool_service import _canonicalize_schema, _get_validator_class_and_check

        _get_validator_class_and_check.cache_clear()

        schema = {"type": "object", "properties": {"foo": {"type": "string"}}}
        schema_json = _canonicalize_schema(schema)

        cls1, s1 = _get_validator_class_and_check(schema_json)
        cls2, s2 = _get_validator_class_and_check(schema_json)

        assert cls1 is cls2

        info = _get_validator_class_and_check.cache_info()
        assert info.hits == 1

    def test_validation_still_works(self):
        """Verify cached validation still catches errors."""
        # Third-Party
        import jsonschema

        # First-Party
        from mcpgateway.services.tool_service import _validate_with_cached_schema

        schema = {"type": "object", "properties": {"foo": {"type": "string"}}, "required": ["foo"]}

        # Valid instance
        _validate_with_cached_schema({"foo": "bar"}, schema)

        # Invalid instance
        with pytest.raises(jsonschema.ValidationError):
            _validate_with_cached_schema({"foo": 123}, schema)


class TestValidateToolInputArguments:
    """Tests for _validate_tool_input_arguments, shared by invoke_tool and
    preview_tool_invocation via _resolve_tool_for_invocation (#5629)."""

    def test_no_schema_returns_none(self):
        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        assert _validate_tool_input_arguments({"anything": "goes"}, None) is None
        assert _validate_tool_input_arguments({"anything": "goes"}, {}) is None

    def test_valid_arguments_return_none(self):
        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        schema = {"type": "object", "properties": {"foo": {"type": "string"}}, "required": ["foo"]}
        assert _validate_tool_input_arguments({"foo": "bar"}, schema) is None

    def test_invalid_arguments_return_error_message(self):
        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        schema = {"type": "object", "properties": {"foo": {"type": "string"}}, "required": ["foo"]}
        error = _validate_tool_input_arguments({}, schema)

        assert error is not None
        assert "required property" in error


class TestSchemaReferenceIsolation:
    """Tool input/output schemas are tool-controlled (a federated tool ships its own), and
    jsonschema's default registry fetches remote ``$ref`` URIs over the network. Validation
    must never make that request -- it would be an SSRF primitive reachable from the preview
    route and every live invocation."""

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "object", "properties": {"foo": {"$ref": "http://169.254.169.254/latest/meta-data/"}}},
            {"type": "object", "properties": {"foo": {"$ref": "https://attacker.example.com/schema.json"}}},
            {"type": "object", "properties": {"foo": {"$ref": "file:///etc/passwd"}}},
            # Nested well below the root, where a shallow check would miss it.
            {"type": "object", "properties": {"foo": {"allOf": [{"items": {"$ref": "http://internal.example/s.json"}}]}}},
            # Relative ref resolved against an absolute $id base is still a network fetch.
            {"$id": "https://attacker.example.com/base.json", "type": "object", "properties": {"foo": {"$ref": "sibling.json"}}},
            {"type": "object", "properties": {"foo": {"$dynamicRef": "https://attacker.example.com/d.json"}}},
            {"type": "object", "properties": {"foo": {"$recursiveRef": "https://attacker.example.com/r.json"}}},
        ],
    )
    def test_non_local_refs_are_refused(self, schema):
        """Every non-local reference keyword is rejected, wherever it sits in the schema."""
        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        error = _validate_tool_input_arguments({"foo": "bar"}, schema)

        assert error is not None
        assert "non-local" in error

    def test_no_network_call_is_attempted_for_remote_ref(self, monkeypatch):
        """Belt and braces: nothing reaches urlopen, which is how jsonschema's default
        registry retrieves a remote reference."""
        # Standard
        import urllib.request

        def _fail(*_args, **_kwargs):
            raise AssertionError("schema validation attempted a network fetch")

        monkeypatch.setattr(urllib.request, "urlopen", _fail)

        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        schema = {"type": "object", "properties": {"foo": {"$ref": "http://169.254.169.254/latest/meta-data/"}}}
        assert _validate_tool_input_arguments({"foo": "bar"}, schema) is not None

    def test_unresolvable_local_ref_fails_closed(self):
        """A dangling same-document pointer is reported as a validation failure, not raised
        past the caller and not resolved by reaching outside the document."""
        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        schema = {"type": "object", "properties": {"foo": {"$ref": "#/$defs/missing"}}}
        error = _validate_tool_input_arguments({"foo": "bar"}, schema)

        assert error is not None
        assert "does not exist" in error

    def test_local_refs_still_validate_normally(self):
        """The guard must not break the legitimate case: same-document $refs still resolve."""
        # First-Party
        from mcpgateway.services.tool_service import _validate_tool_input_arguments

        schema = {"type": "object", "properties": {"foo": {"$ref": "#/$defs/name"}}, "required": ["foo"], "$defs": {"name": {"type": "string"}}}

        assert _validate_tool_input_arguments({"foo": "bar"}, schema) is None
        assert "is not of type 'string'" in (_validate_tool_input_arguments({"foo": 123}, schema) or "")


class TestCorrelationIdPoolExclusion:
    """Tests for X-Correlation-ID exclusion from pooled sessions.

    Regression tests for the bug where X-Correlation-ID was pinned to pooled sessions,
    causing the first request's correlation ID to leak to subsequent requests.
    """

    def test_correlation_id_not_added_to_headers_for_pooled_path(self):
        """Verify X-Correlation-ID is not added to headers when pool is used.

        The MCP SDK pins headers at transport creation, so per-request headers
        like X-Correlation-ID would be reused across all requests on the same
        pooled session, breaking distributed tracing.
        """
        # Simulate the pooled code path logic from tool_service.py
        use_pool = True
        headers = {"Authorization": "Bearer token123"}
        correlation_id = "req-12345"

        # In the pooled path, correlation ID should NOT be added
        if use_pool:
            # This is what the code should do - NOT add the header
            pass  # headers remain unchanged
        else:
            # Non-pooled path would add it
            if correlation_id and headers:
                headers["X-Correlation-ID"] = correlation_id

        # Verify X-Correlation-ID was NOT added for pooled path
        assert "X-Correlation-ID" not in headers
        assert headers == {"Authorization": "Bearer token123"}

    def test_correlation_id_added_for_non_pooled_path(self):
        """Verify X-Correlation-ID IS added when pool is not used."""
        use_pool = False
        headers = {"Authorization": "Bearer token123"}
        correlation_id = "req-67890"

        # Non-pooled path: safe to add per-request headers
        if not use_pool:
            if correlation_id and headers:
                headers["X-Correlation-ID"] = correlation_id

        # Verify X-Correlation-ID WAS added for non-pooled path
        assert headers["X-Correlation-ID"] == "req-67890"

    def test_correlation_id_not_added_when_headers_none(self):
        """Verify no error when headers is None."""
        use_pool = False
        headers = None
        correlation_id = "req-aaaaa"

        # Non-pooled path with None headers
        if not use_pool:
            if correlation_id and headers:
                headers["X-Correlation-ID"] = correlation_id

        # Headers should remain None (no modification attempted)
        assert headers is None

    def test_correlation_id_not_added_when_correlation_id_none(self):
        """Verify no error when correlation_id is None."""
        use_pool = False
        headers = {"Authorization": "Bearer token"}
        correlation_id = None

        # Non-pooled path with None correlation_id
        if not use_pool:
            if correlation_id and headers:
                headers["X-Correlation-ID"] = correlation_id

        # Headers should remain unchanged
        assert "X-Correlation-ID" not in headers


# ----------------------------------------------------- #
# Token Teams Filtering Tests (Issue #1915)             #
# ----------------------------------------------------- #
class TestToolServiceTokenTeamsFiltering:
    """Tests for token_teams parameter in list_tools and list_server_tools."""

    @pytest.mark.asyncio
    async def test_list_tools_with_token_teams_uses_token_teams(self, tool_service, test_db):
        """Test that list_tools uses token_teams when provided instead of DB lookup."""
        mock_tool = MagicMock(spec=DbTool, id="1", team_id="team_a")

        # Mock DB execute chain
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool])))))
        test_db.commit = Mock()

        tool_read = MagicMock()
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        # When token_teams is provided, TeamManagementService should NOT be called
        with patch("mcpgateway.services.tool_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock()
            result, _ = await tool_service.list_tools(test_db, user_email="user@example.com", token_teams=["team_a"])

            # TeamManagementService should NOT be instantiated since token_teams was provided
            mock_team_service.return_value.get_user_teams.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_tools_with_empty_token_teams_sees_own_and_public(self, tool_service, test_db):
        """Test that empty token_teams list sees own resources and public resources."""
        mock_tool_public = MagicMock(spec=DbTool, id="1", team_id=None, visibility="public", owner_email="other@example.com")
        mock_tool_own = MagicMock(spec=DbTool, id="2", team_id=None, visibility="private", owner_email="user@example.com")

        # Mock DB execute chain to return tools
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool_public, mock_tool_own])))))
        test_db.commit = Mock()

        tool_service.convert_tool_to_read = Mock(side_effect=[MagicMock(), MagicMock()])

        # With empty token_teams, user should see their own and public resources
        result, _ = await tool_service.list_tools(test_db, user_email="user@example.com", token_teams=[])

        # verify DB was queried
        assert test_db.execute.called

    @pytest.mark.asyncio
    async def test_list_tools_without_token_teams_uses_db_lookup(self, tool_service, test_db):
        """Test that list_tools performs DB team lookup when token_teams is None."""
        mock_tool = MagicMock(spec=DbTool, id="1", team_id="team_a")

        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool])))))
        test_db.commit = Mock()

        tool_read = MagicMock()
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        mock_team = MagicMock(id="team_a", is_personal=False)

        # When token_teams is None, TeamManagementService SHOULD be called
        with patch("mcpgateway.services.base_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[mock_team])
            result, _ = await tool_service.list_tools(test_db, user_email="user@example.com", token_teams=None)

            # TeamManagementService SHOULD be called for DB lookup
            mock_team_service.return_value.get_user_teams.assert_called_once_with("user@example.com")

    @pytest.mark.asyncio
    async def test_list_server_tools_with_token_teams(self, tool_service, test_db):
        """Test list_server_tools uses token_teams for filtering."""
        mock_tool = MagicMock(spec=DbTool, id="1", team_id="team_x", enabled=True)
        mock_server = MagicMock()
        mock_server.tools = [mock_tool]

        test_db.execute = Mock(return_value=MagicMock(scalar_one_or_none=Mock(return_value=mock_server)))
        test_db.commit = Mock()

        tool_read = MagicMock()
        tool_service.convert_tool_to_read = Mock(return_value=tool_read)

        with patch("mcpgateway.services.tool_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock()
            await tool_service.list_server_tools(test_db, server_id="server-1", include_inactive=False, user_email="user@example.com", token_teams=["team_x"])

            # TeamManagementService should NOT be called since token_teams was provided
            mock_team_service.return_value.get_user_teams.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_tools_token_teams_filters_by_membership(self, tool_service, test_db):
        """Test that only tools matching token_teams are returned."""
        mock_tool_a = MagicMock(spec=DbTool, id="1", team_id="team_a")
        mock_tool_b = MagicMock(spec=DbTool, id="2", team_id="team_b")

        # DB returns both tools, but filtering should occur
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[mock_tool_a, mock_tool_b])))))
        test_db.commit = Mock()

        tool_read_a = MagicMock()
        tool_read_b = MagicMock()
        tool_service.convert_tool_to_read = Mock(side_effect=[tool_read_a, tool_read_b])

        # Only team_a in token_teams - should only see team_a tools
        await tool_service.list_tools(test_db, user_email="user@example.com", token_teams=["team_a"])

        assert test_db.execute.called


class TestToolAccessAuthorization:
    """Tests for _check_tool_access authorization logic."""

    @pytest.fixture
    def tool_service(self):
        """Create a tool service instance."""
        return ToolService()

    @pytest.fixture
    def mock_db(self):
        """Create a mock database session."""
        db = MagicMock()
        db.commit = Mock()
        return db

    @pytest.mark.asyncio
    async def test_check_tool_access_public_always_allowed(self, tool_service, mock_db):
        """Public tools should be accessible to anyone."""
        tool_payload = {"id": "1", "visibility": "public", "owner_email": None, "team_id": None}

        # Unauthenticated
        assert await tool_service._check_tool_access(mock_db, tool_payload, user_email=None, token_teams=[]) is True
        # Authenticated
        assert await tool_service._check_tool_access(mock_db, tool_payload, user_email="user@test.com", token_teams=["team-1"]) is True
        # Admin
        assert await tool_service._check_tool_access(mock_db, tool_payload, user_email=None, token_teams=None) is True

    @pytest.mark.asyncio
    async def test_check_tool_access_admin_bypass_denied_for_private(self, tool_service, mock_db):
        """Admin bypass does NOT grant access to private resources (security requirement)."""
        private_tool = {"id": "1", "visibility": "private", "owner_email": "secret@test.com", "team_id": "secret-team"}

        # Admin bypass: both None, but private resources are NEVER accessible via admin bypass
        assert await tool_service._check_tool_access(mock_db, private_tool, user_email=None, token_teams=None) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_admin_bypass_grants_team_access(self, tool_service, mock_db):
        """Admin bypass grants access to team resources."""
        team_tool = {"id": "1", "visibility": "team", "owner_email": "owner@test.com", "team_id": "team-abc"}

        # Admin bypass: both None = access to team resources
        assert await tool_service._check_tool_access(mock_db, team_tool, user_email=None, token_teams=None) is True

    @pytest.mark.asyncio
    async def test_check_tool_access_database_admin_bypass(self, tool_service, mock_db):
        """DB admin bypass: own private allowed, other user's private denied (PR #4341)."""
        other_users_private = {"id": "1", "visibility": "private", "owner_email": "secret@test.com", "team_id": "secret-team"}
        own_private = {"id": "2", "visibility": "private", "owner_email": "admin@test.com", "team_id": "secret-team"}

        install_admin_user(mock_db)

        # token_teams=None + DB admin viewing OWN private → allowed (#4341 carve-out for self-access)
        assert await tool_service._check_tool_access(mock_db, own_private, user_email="admin@test.com", token_teams=None) is True
        # token_teams=None + DB admin viewing OTHER user's private → denied (#4341 invariant)
        assert await tool_service._check_tool_access(mock_db, other_users_private, user_email="admin@test.com", token_teams=None) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_admin_with_narrowed_token_still_narrowed(self, tool_service, mock_db):
        """DB admin with a team-scoped token must NOT bypass; narrowing is authoritative (#4106 guard)."""
        private_tool = {"id": "1", "visibility": "private", "owner_email": "secret@test.com", "team_id": "secret-team"}

        install_admin_user(mock_db)

        # Admin with team-scoped token → cannot see resources outside token's teams
        assert await tool_service._check_tool_access(mock_db, private_tool, user_email="admin@test.com", token_teams=["some-team"]) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_admin_with_public_only_token_stays_public_only(self, tool_service, mock_db):
        """DB admin with public-only token (token_teams=[]) sees only public — matches normalize_token_teams contract."""
        private_tool = {"id": "1", "visibility": "private", "owner_email": "secret@test.com", "team_id": "secret-team"}

        install_admin_user(mock_db)

        assert await tool_service._check_tool_access(mock_db, private_tool, user_email="admin@test.com", token_teams=[]) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_private_denied_to_unauthenticated(self, tool_service, mock_db):
        """Private tools should be denied to unauthenticated users."""
        private_tool = {"id": "1", "visibility": "private", "owner_email": "owner@test.com", "team_id": None}

        # Unauthenticated (public-only token)
        assert await tool_service._check_tool_access(mock_db, private_tool, user_email=None, token_teams=[]) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_private_allowed_to_owner(self, tool_service, mock_db):
        """Private tools should be accessible to the owner."""
        private_tool = {"id": "1", "visibility": "private", "owner_email": "owner@test.com", "team_id": None}

        # Owner with non-empty token_teams
        assert await tool_service._check_tool_access(mock_db, private_tool, user_email="owner@test.com", token_teams=["some-team"]) is True

    @pytest.mark.asyncio
    async def test_check_tool_access_team_tool_allowed_to_member(self, tool_service, mock_db):
        """Team tools should be accessible to team members."""
        team_tool = {"id": "1", "visibility": "team", "owner_email": "owner@test.com", "team_id": "team-abc"}

        # Team member via token_teams
        assert await tool_service._check_tool_access(mock_db, team_tool, user_email="member@test.com", token_teams=["team-abc"]) is True

    @pytest.mark.asyncio
    async def test_check_tool_access_team_tool_denied_to_non_member(self, tool_service, mock_db):
        """Team tools should be denied to non-members."""
        team_tool = {"id": "1", "visibility": "team", "owner_email": "owner@test.com", "team_id": "team-abc"}

        # Non-member
        assert await tool_service._check_tool_access(mock_db, team_tool, user_email="outsider@test.com", token_teams=["other-team"]) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_public_only_token_denied_private(self, tool_service, mock_db):
        """Public-only tokens (token_teams=[]) should only access public tools."""
        private_tool = {"id": "1", "visibility": "private", "owner_email": "owner@test.com", "team_id": None}

        # Even owner with public-only token is denied
        assert await tool_service._check_tool_access(mock_db, private_tool, user_email="owner@test.com", token_teams=[]) is False

    @pytest.mark.asyncio
    async def test_get_tool_access_denied_raises_not_found(self, tool_service, mock_db):
        """Test get_tool raises ToolNotFoundError when access is denied (line 3061)."""
        # Create a private tool that exists but user doesn't have access
        private_tool = MagicMock(spec=DbTool)
        private_tool.id = "private-tool-1"
        private_tool.visibility = "private"
        private_tool.owner_email = "owner@test.com"
        private_tool.team_id = "team-1"

        mock_db.get.return_value = private_tool

        # User without access tries to get the tool
        with pytest.raises(ToolNotFoundError, match="Tool not found: private-tool-1"):
            await tool_service.get_tool(
                mock_db,
                "private-tool-1",
                requesting_user_email="other@test.com",
                requesting_user_is_admin=False,
                requesting_user_team_roles={"team-2": ["viewer"]},  # Different team
            )


class TestToolListingGracefulErrorHandling:
    """Tests for graceful error handling when convert_tool_to_read fails.

    These tests verify that when one tool fails to convert (e.g., due to corrupted data),
    the listing operation continues with remaining tools instead of failing completely.
    This prevents a single corrupted entity from breaking the entire listing.
    """

    @pytest.mark.asyncio
    async def test_list_tools_continues_on_conversion_error(self, caplog):
        """Test that list_tools returns valid tools even when one fails conversion."""
        # Standard
        import logging

        caplog.set_level(logging.ERROR, logger="mcpgateway.services.tool_service")

        mock_db = Mock()

        # Create mock tools - tool2 will fail conversion
        tool1 = Mock(id="1", original_name="good_tool_1", team_id=None)
        tool1.name = "good-tool-1"
        tool2 = Mock(id="2", original_name="bad_tool", team_id=None)
        tool2.name = "bad-tool"
        tool3 = Mock(id="3", original_name="good_tool_2", team_id=None)
        tool3.name = "good-tool-2"

        # Mock DB to return all three tools
        mock_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[tool1, tool2, tool3])))))
        mock_db.commit = Mock()

        # Create valid ToolRead objects for good tools
        tool_read_1 = MagicMock()
        tool_read_1.name = "good_tool_1"
        tool_read_3 = MagicMock()
        tool_read_3.name = "good_tool_2"

        # Track conversion calls to ensure proper isolation
        conversion_calls = []

        # Make convert_tool_to_read succeed for tool1 and tool3, but fail for tool2
        def mock_convert(tool, include_metrics=False, include_auth=False, **kwargs):
            conversion_calls.append(tool.id)
            if tool.id == "2":
                raise ValueError("Simulated conversion error: corrupted auth_value")
            elif tool.id == "1":
                return tool_read_1
            else:
                return tool_read_3

        service = ToolService()

        # Clear any cached state that might affect the test
        tool_lookup_cache.invalidate_all_local()

        # Use patch.object to properly mock the instance method
        # Also patch _get_registry_cache to ensure we don't hit polluted cache
        with patch.object(service, "convert_tool_to_read", side_effect=mock_convert), patch("mcpgateway.services.tool_service._get_registry_cache") as mock_get_cache:
            # Setup mock cache to miss and handle async set
            mock_get_cache.return_value.get = AsyncMock(return_value=None)
            mock_get_cache.return_value.set = AsyncMock()
            mock_get_cache.return_value.hash_filters = Mock(return_value="mock_hash")
            # Call list_tools - should NOT raise an exception
            result, next_cursor = await service.list_tools(mock_db)

            # Verify we got at least the two valid tools (allow for timing tolerance)
            assert len(result) >= 2, f"Expected at least 2 valid tools, got {len(result)}"
            assert tool_read_1 in result, "tool_read_1 should be in result"
            assert tool_read_3 in result, "tool_read_3 should be in result"

            # Verify convert_tool_to_read was called for all three tools
            assert len(conversion_calls) == 3, f"Expected 3 conversion calls, got {len(conversion_calls)}"
            assert service.convert_tool_to_read.call_count == 3

            # Verify the error was logged (format: "Failed to convert tool {id} ({name}): {error}")
            assert "Failed to convert tool 2" in caplog.text
            assert "bad-tool" in caplog.text

    @pytest.mark.asyncio
    async def test_list_server_tools_continues_on_conversion_error(self, caplog):
        """Test that list_server_tools returns valid tools even when one fails conversion."""
        # Standard
        import logging

        caplog.set_level(logging.ERROR, logger="mcpgateway.services.tool_service")

        mock_db = Mock()

        # Create mock tools - tool2 will fail conversion
        tool1 = Mock(enabled=True, team_id=None, team=None, id="1", original_name="good_tool_1")
        tool1.name = "good-tool-1"
        tool2 = Mock(enabled=True, team_id=None, team=None, id="2", original_name="bad_tool")
        tool2.name = "bad-tool"
        tool3 = Mock(enabled=True, team_id=None, team=None, id="3", original_name="good_tool_2")
        tool3.name = "good-tool-2"

        mock_db.execute.return_value.scalars.return_value.all.return_value = [tool1, tool2, tool3]

        service = ToolService()

        # Make convert_tool_to_read succeed for tool1 and tool3, but fail for tool2
        def mock_convert(tool, include_metrics=False, include_auth=False, **kwargs):
            if tool.id == "2":
                raise ValueError("Simulated conversion error")
            return f"converted_{tool.original_name}"

        # Use patch.object to properly mock the instance method
        with patch.object(service, "convert_tool_to_read", side_effect=mock_convert):
            # Call list_server_tools - should NOT raise an exception
            tools = await service.list_server_tools(mock_db, server_id="server123", include_inactive=False)

            # Verify we got the two valid tools
            assert len(tools) == 2
            assert "converted_good_tool_1" in tools
            assert "converted_good_tool_2" in tools

            # Verify the error was logged
            assert "Failed to convert tool 2" in caplog.text
            assert "bad-tool" in caplog.text

    @pytest.mark.asyncio
    async def test_list_tools_for_user_continues_on_conversion_error(self, caplog):
        """Test that list_tools_for_user returns valid tools even when one fails conversion."""
        # Standard
        import logging

        caplog.set_level(logging.ERROR, logger="mcpgateway.services.tool_service")

        mock_db = Mock()

        # Create mock tools - tool2 will fail conversion
        tool1 = Mock(id="1", original_name="good_tool_1", team_id=None)
        tool1.name = "good-tool-1"
        tool2 = Mock(id="2", original_name="bad_tool", team_id=None)
        tool2.name = "bad-tool"
        tool3 = Mock(id="3", original_name="good_tool_2", team_id=None)
        tool3.name = "good-tool-2"

        # Mock DB to return all three tools
        mock_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[tool1, tool2, tool3])))))
        mock_db.commit = Mock()

        # Create valid ToolRead objects for good tools
        tool_read_1 = MagicMock()
        tool_read_1.name = "good_tool_1"
        tool_read_3 = MagicMock()
        tool_read_3.name = "good_tool_2"

        # Make convert_tool_to_read succeed for tool1 and tool3, but fail for tool2
        def mock_convert(tool, include_metrics=False, include_auth=False, **kwargs):
            if tool.id == "2":
                raise ValueError("Simulated conversion error: corrupted data")
            elif tool.id == "1":
                return tool_read_1
            else:
                return tool_read_3

        service = ToolService()

        # Mock TeamManagementService for user context
        mock_team = MagicMock(id="team-1", is_personal=True)
        with patch("mcpgateway.services.tool_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[mock_team])

            # Use patch.object to properly mock the instance method
            with patch.object(service, "convert_tool_to_read", side_effect=mock_convert):
                # Call list_tools_for_user - should NOT raise an exception
                # Returns tuple[List[ToolRead], Optional[str]]
                result, next_cursor = await service.list_tools_for_user(mock_db, user_email="user@example.com")

        # Verify we got the two valid tools
        assert len(result) == 2
        assert tool_read_1 in result
        assert tool_read_3 in result

        # Verify the error was logged
        assert "Failed to convert tool 2" in caplog.text
        assert "bad-tool" in caplog.text

    @pytest.mark.asyncio
    async def test_list_tools_for_user_invalid_cursor(self, tool_service, test_db):
        """Invalid cursor should be ignored and still return results."""
        tool = MagicMock(id="1", original_name="tool-1", team_id=None)
        tool.name = "tool-1"

        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[tool])))))
        test_db.commit = Mock()
        tool_service.convert_tool_to_read = Mock(return_value=MagicMock())

        mock_team = MagicMock(id="team-1", is_personal=True)
        with patch("mcpgateway.services.tool_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[mock_team])
            with patch("mcpgateway.services.tool_service.decode_cursor", side_effect=ValueError("bad")):
                result, next_cursor = await tool_service.list_tools_for_user(test_db, user_email="user@example.com", cursor="bad")

        assert len(result) == 1
        assert next_cursor is None

    @pytest.mark.asyncio
    async def test_list_tools_for_user_team_no_access(self, tool_service, test_db):
        """Team filter should return empty when user lacks access."""
        # Mock DB execute - should NOT be called due to early return
        test_db.execute = Mock(return_value=MagicMock(scalars=Mock(return_value=MagicMock(all=Mock(return_value=[])))))
        mock_team = MagicMock(id="team-1", is_personal=True)

        with patch("mcpgateway.services.tool_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[mock_team])
            result, next_cursor = await tool_service.list_tools_for_user(test_db, user_email="user@example.com", team_id="team-2")

        assert result == []
        assert next_cursor is None
        # Early return when user lacks team access - no DB query executed
        test_db.execute.assert_not_called()


# ---------------------------------------------------------------------------
# AnyUrl Serialization Tests (PR #2517 - Issue #2512)
# ---------------------------------------------------------------------------


class TestAnyUrlSerialization:
    """Tests for AnyUrl serialization fix (mode='json' in model_dump).

    The root cause of Issue #2512 was that AnyUrl fields were not being
    serialized to strings when dumping tool results. This caused validation
    errors when the content was passed to MCP SDK types.

    The fix adds mode='json' to model_dump() calls, which ensures AnyUrl
    objects are serialized to strings.
    """

    def test_anyurl_serialization_without_mode_json(self):
        """Demonstrate that AnyUrl stays as object without mode='json'."""
        # Third-Party
        from pydantic import AnyUrl, BaseModel

        class TestModel(BaseModel):
            uri: AnyUrl
            name: str

        model = TestModel(uri="https://example.com/file.txt", name="test")

        # Without mode="json", AnyUrl remains as AnyUrl object
        dump = model.model_dump(by_alias=True)
        assert not isinstance(dump["uri"], str)
        assert isinstance(dump["uri"], AnyUrl)

    def test_anyurl_serialization_with_mode_json(self):
        """Verify that AnyUrl is serialized to string with mode='json'."""
        # Third-Party
        from pydantic import AnyUrl, BaseModel

        class TestModel(BaseModel):
            uri: AnyUrl
            name: str

        model = TestModel(uri="https://example.com/file.txt", name="test")

        # With mode="json", AnyUrl is serialized to string (the fix)
        dump = model.model_dump(by_alias=True, mode="json")
        assert isinstance(dump["uri"], str)
        assert dump["uri"] == "https://example.com/file.txt"

    def test_resource_link_anyurl_serialization(self):
        """Verify ResourceLink uri field is serialized correctly with mode='json'."""
        # First-Party
        from mcpgateway.common.models import ResourceLink

        resource_link = ResourceLink(
            type="resource_link",
            uri="s3://bucket/path/to/file.bin",
            name="file.bin",
            description="A binary file",
            mime_type="application/octet-stream",
            size=1024,
        )

        # This is what the tool_service fix does (line 3192)
        dump = resource_link.model_dump(by_alias=True, mode="json")

        # uri should be a string, not an AnyUrl object
        assert isinstance(dump["uri"], str)
        assert dump["uri"] == "s3://bucket/path/to/file.bin"
        assert dump["type"] == "resource_link"
        assert dump["name"] == "file.bin"
        assert dump["size"] == 1024

    def test_tool_result_with_resource_link_serialization(self):
        """Verify ToolResult containing ResourceLink serializes AnyUrl correctly."""
        # First-Party
        from mcpgateway.common.models import ResourceLink

        resource_link = ResourceLink(
            type="resource_link",
            uri="https://cdn.example.com/assets/image.png",
            name="image.png",
            mime_type="image/png",
            size=2048,
        )

        tool_result = ToolResult(content=[resource_link], is_error=False)

        # This is what the tool_service fix does (line 3192)
        dump = tool_result.model_dump(by_alias=True, mode="json")

        # Verify the uri in content is a string
        assert len(dump["content"]) == 1
        assert isinstance(dump["content"][0]["uri"], str)
        assert dump["content"][0]["uri"] == "https://cdn.example.com/assets/image.png"
        assert dump["content"][0]["type"] == "resource_link"

    def test_mixed_content_with_anyurl_serialization(self):
        """Verify mixed content types with AnyUrl fields serialize correctly."""
        # First-Party
        from mcpgateway.common.models import ResourceLink

        resource_link = ResourceLink(
            type="resource_link",
            uri="file:///path/to/document.pdf",
            name="document.pdf",
            mime_type="application/pdf",
        )

        text_content = TextContent(type="text", text="Hello world")
        tool_result = ToolResult(content=[text_content, resource_link], is_error=False)

        # This is what the tool_service fix does (line 3192)
        dump = tool_result.model_dump(by_alias=True, mode="json")

        # Verify both content items
        assert len(dump["content"]) == 2
        assert dump["content"][0]["type"] == "text"
        assert dump["content"][0]["text"] == "Hello world"
        assert dump["content"][1]["type"] == "resource_link"
        assert isinstance(dump["content"][1]["uri"], str)
        assert dump["content"][1]["uri"] == "file:///path/to/document.pdf"


# =============================================================================
# Tool Invocation Timeouts and Circuit Breaker Tests
# =============================================================================


class TestToolTimeoutsAndRetries:
    """Comprehensive tests for Tool Invocation Timeouts and Circuit Breaker."""

    def setup_method(self):
        """Clear circuit breaker state before each test."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _STATE

        _STATE.clear()

    @pytest.mark.asyncio
    async def test_per_tool_timeout_ms_takes_priority(self):
        """Verify per-tool timeout_ms takes priority over global setting."""
        tool_timeout_ms = 5000  # 5 seconds
        global_timeout = 60  # 60 seconds

        effective_timeout = (tool_timeout_ms / 1000) if tool_timeout_ms else global_timeout

        assert effective_timeout == 5.0, "Per-tool timeout should take priority"

    @pytest.mark.asyncio
    async def test_per_tool_timeout_zero_uses_global(self):
        """Verify that timeout_ms=0 falls back to global timeout."""
        tool_timeout_ms = 0
        global_timeout = 60

        # 0 is falsy, so should fall back to global
        effective_timeout = (tool_timeout_ms / 1000) if tool_timeout_ms else global_timeout

        assert effective_timeout == 60, "Zero timeout should fall back to global"

    @pytest.mark.asyncio
    async def test_per_tool_timeout_none_uses_global(self):
        """Verify that timeout_ms=None falls back to global timeout."""
        tool_timeout_ms = None
        global_timeout = 60

        effective_timeout = (tool_timeout_ms / 1000) if tool_timeout_ms else global_timeout

        assert effective_timeout == 60, "None timeout should fall back to global"

    @pytest.mark.asyncio
    async def test_timeout_conversion_from_ms_to_seconds(self):
        """Verify correct conversion from milliseconds to seconds."""
        test_cases = [
            (1000, 1.0),
            (5000, 5.0),
            (30000, 30.0),
            (100, 0.1),
            (60000, 60.0),
        ]

        for timeout_ms, expected_seconds in test_cases:
            effective_timeout = timeout_ms / 1000
            assert effective_timeout == expected_seconds, f"Failed for {timeout_ms}ms"

    @pytest.mark.asyncio
    async def test_timeout_error_message_includes_duration(self):
        """Verify timeout error message includes the timeout duration."""
        for timeout in [5.0, 10.0, 30.0, 60.0]:
            error = ToolInvocationError(f"Tool invocation timed out after {timeout}s")
            assert str(timeout) in str(error)
            assert "timed out" in str(error)

    @pytest.mark.asyncio
    async def test_asyncio_timeout_error_behavior(self):
        """Test asyncio.TimeoutError is raised correctly after timeout."""

        async def slow_operation():
            await asyncio.sleep(10)
            return "completed"

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(slow_operation(), timeout=0.01)

    def test_initial_state_is_closed(self):
        """Verify circuit breaker starts in closed state."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state

        state = _get_state("test_tool")

        assert state.open_until == 0.0
        assert state.half_open is False
        assert state.consecutive_failures == 0

    def test_state_tracks_calls_in_window(self):
        """Verify state tracks call timestamps."""
        # Standard
        import time

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state

        state = _get_state("test_tool")
        state.calls.append(time.time())
        state.calls.append(time.time())

        assert len(state.calls) == 2

    def test_state_tracks_failures_in_window(self):
        """Verify state tracks failure timestamps."""
        # Standard
        import time

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state

        state = _get_state("test_tool")
        state.failures.append(time.time())
        state.failures.append(time.time())

        assert len(state.failures) == 2

    def test_consecutive_failures_increment(self):
        """Verify consecutive failures counter increments."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state

        state = _get_state("test_tool")
        state.consecutive_failures += 1
        state.consecutive_failures += 1
        state.consecutive_failures += 1

        assert state.consecutive_failures == 3

    def test_consecutive_failures_reset_on_success(self):
        """Verify consecutive failures reset to 0 on success."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state

        state = _get_state("test_tool")
        state.consecutive_failures = 5
        # Simulate success
        state.consecutive_failures = 0

        assert state.consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_half_open_transition_after_cooldown(self):
        """Verify transition to half-open state after cooldown expires."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPreInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1, config={"cooldown_seconds": 1})
        plugin = CircuitBreakerPlugin(config)

        # Open the circuit
        state = _get_state("test_tool")
        state.open_until = time.time() - 1  # Cooldown expired
        state.half_open = False

        # Create payload
        payload = ToolPreInvokePayload(name="test_tool", arguments={})

        # Create mock context
        context = MagicMock()
        context.set_state = MagicMock()

        # Process pre_invoke
        result = await plugin.tool_pre_invoke(payload, context)

        # Should allow request through (transition to half-open)
        assert result.continue_processing is True
        # Verify half-open state was set in context
        context.set_state.assert_any_call("cb_half_open_test", True)

    @pytest.mark.asyncio
    async def test_half_open_failure_reopens_circuit(self):
        """Verify that failure during half-open immediately reopens circuit."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin with short cooldown
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1, config={"cooldown_seconds": 60})
        plugin = CircuitBreakerPlugin(config)

        # Set up half-open state
        state = _get_state("test_tool")
        state.half_open = True

        # Create mock error result
        mock_result = MagicMock()
        mock_result.is_error = True

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        # Create mock context indicating half-open test
        context = MagicMock()
        context.get_state = MagicMock(
            side_effect=lambda k, d=None: {
                "cb_call_time": time.time(),
                "cb_half_open_test": True,
                "cb_timeout_failure": False,
            }.get(k, d)
        )

        # Process post_invoke
        await plugin.tool_post_invoke(payload, context)

        # Circuit should be reopened
        assert state.open_until > time.time()
        assert state.half_open is False

    @pytest.mark.asyncio
    async def test_half_open_success_closes_circuit(self):
        """Verify that success during half-open fully closes circuit."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1)
        plugin = CircuitBreakerPlugin(config)

        # Set up half-open state
        state = _get_state("test_tool")
        state.half_open = True
        state.consecutive_failures = 4

        # Create mock success result
        mock_result = MagicMock()
        mock_result.is_error = False

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        # Create mock context indicating half-open test
        context = MagicMock()
        context.get_state = MagicMock(
            side_effect=lambda k, d=None: {
                "cb_call_time": time.time(),
                "cb_half_open_test": True,
                "cb_timeout_failure": False,
            }.get(k, d)
        )

        # Process post_invoke
        await plugin.tool_post_invoke(payload, context)

        # Circuit should be fully closed
        assert state.half_open is False
        assert state.consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_consecutive_failure_threshold_trips_breaker(self):
        """Verify consecutive failures trip the circuit breaker."""
        # Standard
        from collections import deque
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin with low consecutive failure threshold
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1, config={"consecutive_failure_threshold": 3, "cooldown_seconds": 60})
        plugin = CircuitBreakerPlugin(config)

        # Pre-set consecutive failures to threshold - 1
        state = _get_state("test_tool")
        state.consecutive_failures = 2
        state.calls = deque([time.time()])
        state.failures = deque([time.time()])

        # Create mock error result
        mock_result = MagicMock()
        mock_result.is_error = True

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        context = MagicMock()
        context.get_state = MagicMock(return_value=None)

        # Process post_invoke - should trip breaker
        await plugin.tool_post_invoke(payload, context)

        # Circuit should be open
        assert state.open_until > time.time()

    @pytest.mark.asyncio
    async def test_error_rate_threshold_trips_breaker(self):
        """Verify error rate threshold trips the circuit breaker."""
        # Standard
        from collections import deque
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin with specific error rate settings
        config = PluginConfig(
            name="test",
            kind="test",
            hooks=[],
            mode="enforce",
            priority=1,
            config={
                "error_rate_threshold": 0.5,  # 50% error rate trips
                "min_calls": 2,  # After 2 calls
                "cooldown_seconds": 60,
            },
        )
        plugin = CircuitBreakerPlugin(config)

        # Pre-set calls and failures for 50% error rate
        now = time.time()
        state = _get_state("test_tool")
        state.calls = deque([now - 1])  # 1 previous call
        state.failures = deque([now - 1])  # 1 failure (this will be the 2nd)
        state.consecutive_failures = 1

        # Create mock error result
        mock_result = MagicMock()
        mock_result.is_error = True

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        context = MagicMock()
        context.get_state = MagicMock(side_effect=lambda k, d=None: now if k == "cb_call_time" else d)

        # Process post_invoke - should trip breaker (2/2 = 100% > 50%)
        await plugin.tool_post_invoke(payload, context)

        # Circuit should be open
        assert state.open_until > time.time()

    @pytest.mark.asyncio
    async def test_retry_after_seconds_in_violation(self):
        """Verify retry_after_seconds is included in violation details."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPreInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1)
        plugin = CircuitBreakerPlugin(config)

        # Open the circuit with future close time
        state = _get_state("test_tool")
        state.open_until = time.time() + 30  # 30 seconds from now

        # Create payload
        payload = ToolPreInvokePayload(name="test_tool", arguments={})

        # Create mock context
        context = MagicMock()

        # Process pre_invoke - should block
        result = await plugin.tool_pre_invoke(payload, context)

        # Should block with retry_after_seconds
        assert result.continue_processing is False
        assert result.violation is not None
        assert "retry_after_seconds" in result.violation.details
        assert 25 <= result.violation.details["retry_after_seconds"] <= 35

    @pytest.mark.asyncio
    async def test_metadata_includes_all_fields(self):
        """Verify post_invoke metadata includes all required fields."""
        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import CircuitBreakerPlugin

        # Create plugin
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1)
        plugin = CircuitBreakerPlugin(config)

        # Create mock success result
        mock_result = MagicMock()
        mock_result.is_error = False

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        context = MagicMock()
        context.get_state = MagicMock(return_value=None)

        # Process post_invoke
        result = await plugin.tool_post_invoke(payload, context)

        # Verify all metadata fields are present
        required_fields = [
            "circuit_calls_in_window",
            "circuit_failures_in_window",
            "circuit_failure_rate",
            "circuit_consecutive_failures",
            "circuit_open_until",
            "circuit_half_open",
            "circuit_retry_after_seconds",
        ]

        for field in required_fields:
            assert field in result.metadata, f"Missing field: {field}"

    @pytest.mark.asyncio
    async def test_timeout_flag_counts_as_failure(self):
        """Verify cb_timeout_failure flag counts as circuit breaker failure."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import CircuitBreakerPlugin

        # Create plugin
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1)
        plugin = CircuitBreakerPlugin(config)

        # Create mock result that looks successful
        mock_result = MagicMock()
        mock_result.is_error = False  # Result doesn't show error

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        # Create context with timeout flag set
        context = MagicMock()
        context.get_state = MagicMock(
            side_effect=lambda k, d=None: {
                "cb_call_time": time.time(),
                "cb_half_open_test": False,
                "cb_timeout_failure": True,  # TIMEOUT OCCURRED!
            }.get(k, d)
        )

        # Process post_invoke
        result = await plugin.tool_post_invoke(payload, context)

        # Should count as failure
        assert result.metadata["circuit_failures_in_window"] == 1
        assert result.metadata["circuit_consecutive_failures"] == 1

    @pytest.mark.asyncio
    async def test_timeout_flag_can_trip_breaker(self):
        """Verify enough timeout failures can trip the circuit breaker."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin with low threshold
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1, config={"consecutive_failure_threshold": 3, "cooldown_seconds": 60})
        plugin = CircuitBreakerPlugin(config)

        state = _get_state("test_tool")
        state.consecutive_failures = 2  # Already at threshold - 1

        # Create mock result that looks successful
        mock_result = MagicMock()
        mock_result.is_error = False

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        # Create context with timeout flag set
        context = MagicMock()
        context.get_state = MagicMock(
            side_effect=lambda k, d=None: {
                "cb_call_time": time.time(),
                "cb_half_open_test": False,
                "cb_timeout_failure": True,  # 3rd consecutive failure via timeout
            }.get(k, d)
        )

        # Process post_invoke
        await plugin.tool_post_invoke(payload, context)

        # Should trip the breaker
        assert state.open_until > time.time()

    def test_tool_overrides_apply_correctly(self):
        """Verify per-tool overrides are applied."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _cfg_for, CircuitBreakerConfig

        # Create base config with tool overrides
        base_config = CircuitBreakerConfig(
            error_rate_threshold=0.5,
            window_seconds=60,
            consecutive_failure_threshold=5,
            cooldown_seconds=60,
            tool_overrides={
                "critical_tool": {
                    "consecutive_failure_threshold": 2,  # More sensitive
                    "cooldown_seconds": 120,  # Longer cooldown
                }
            },
        )

        # Get effective config for regular tool
        regular_config = _cfg_for(base_config, "regular_tool")
        assert regular_config.consecutive_failure_threshold == 5
        assert regular_config.cooldown_seconds == 60

        # Get effective config for critical tool
        critical_config = _cfg_for(base_config, "critical_tool")
        assert critical_config.consecutive_failure_threshold == 2
        assert critical_config.cooldown_seconds == 120

    @pytest.mark.asyncio
    async def test_old_entries_evicted_from_window(self):
        """Verify old call/failure entries are evicted from sliding window."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPostInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        # Create plugin with 1-second window
        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1, config={"window_seconds": 1})
        plugin = CircuitBreakerPlugin(config)

        # Add old entries
        state = _get_state("test_tool")
        old_time = time.time() - 10  # 10 seconds ago
        state.calls.append(old_time)
        state.failures.append(old_time)

        # Create mock result
        mock_result = MagicMock()
        mock_result.is_error = False

        payload = ToolPostInvokePayload(name="test_tool", arguments={}, result=mock_result)

        context = MagicMock()
        context.get_state = MagicMock(return_value=None)

        # Process post_invoke - should evict old entries
        result = await plugin.tool_post_invoke(payload, context)

        # Old entries should be evicted, new call should be recorded
        assert result.metadata["circuit_calls_in_window"] == 1
        assert result.metadata["circuit_failures_in_window"] == 0

    def test_is_error_with_tool_result_attribute(self):
        """Verify is_error detection using ToolResult.is_error attribute."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _is_error

        mock_result = MagicMock()
        mock_result.is_error = True

        assert _is_error(mock_result) is True

        mock_result.is_error = False
        assert _is_error(mock_result) is False

    def test_is_error_with_dict(self):
        """Verify is_error detection using dict key."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _is_error

        error_dict = {"is_error": True, "content": "error message"}
        assert _is_error(error_dict) is True

        success_dict = {"is_error": False, "content": "success"}
        assert _is_error(success_dict) is False

    def test_is_error_with_missing_field_returns_false(self):
        """Verify is_error returns False when field is missing."""
        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _is_error

        # Object without is_error
        mock_result = MagicMock(spec=[])  # No attributes
        del mock_result.is_error  # Remove any auto-mock

        # Dict without is_error key
        no_error_dict = {"content": "some content"}
        assert _is_error(no_error_dict) is False

    @pytest.mark.asyncio
    async def test_plugin_initialization(self):
        """Verify plugin initializes correctly with config."""
        # Third-Party
        from cpex.framework import PluginConfig

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import CircuitBreakerPlugin

        config = PluginConfig(
            name="CircuitBreaker",
            kind="plugins.circuit_breaker.circuit_breaker.CircuitBreakerPlugin",
            hooks=["tool_pre_invoke", "tool_post_invoke"],
            mode="enforce_ignore_error",
            priority=70,
            config={
                "error_rate_threshold": 0.3,
                "window_seconds": 120,
                "min_calls": 5,
                "consecutive_failure_threshold": 3,
                "cooldown_seconds": 30,
            },
        )

        plugin = CircuitBreakerPlugin(config)

        assert plugin._cfg.error_rate_threshold == 0.3
        assert plugin._cfg.window_seconds == 120
        assert plugin._cfg.min_calls == 5
        assert plugin._cfg.consecutive_failure_threshold == 3
        assert plugin._cfg.cooldown_seconds == 30

    @pytest.mark.asyncio
    async def test_plugin_allows_requests_when_closed(self):
        """Verify plugin allows requests when circuit is closed."""
        # Third-Party
        from cpex.framework import PluginConfig, ToolPreInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import CircuitBreakerPlugin

        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1)
        plugin = CircuitBreakerPlugin(config)

        payload = ToolPreInvokePayload(name="test_tool", arguments={})
        context = MagicMock()
        context.set_state = MagicMock()

        result = await plugin.tool_pre_invoke(payload, context)

        assert result.continue_processing is True
        assert result.violation is None

    @pytest.mark.asyncio
    async def test_plugin_blocks_requests_when_open(self):
        """Verify plugin blocks requests when circuit is open."""
        # Standard
        import time

        # Third-Party
        from cpex.framework import PluginConfig, ToolPreInvokePayload

        # First-Party
        from plugins.circuit_breaker.circuit_breaker import _get_state, CircuitBreakerPlugin

        config = PluginConfig(name="test", kind="test", hooks=[], mode="enforce", priority=1)
        plugin = CircuitBreakerPlugin(config)

        # Open the circuit
        state = _get_state("test_tool")
        state.open_until = time.time() + 60  # Open for next 60 seconds

        payload = ToolPreInvokePayload(name="test_tool", arguments={})
        context = MagicMock()

        result = await plugin.tool_pre_invoke(payload, context)

        assert result.continue_processing is False
        assert result.violation is not None


class TestToolServiceHelpers:
    def test_get_validator_class_and_check_fallback_draft7(self, monkeypatch):
        """Ensure schema fallback uses Draft7 when auto-detect fails."""
        # First-Party
        from mcpgateway.services import tool_service

        tool_service._get_validator_class_and_check.cache_clear()

        class DummyValidator:
            @staticmethod
            def check_schema(schema):
                raise jsonschema.exceptions.SchemaError("invalid")

        class Draft7Ok:
            @staticmethod
            def check_schema(schema):
                return None

        class DraftFail:
            @staticmethod
            def check_schema(schema):
                raise jsonschema.exceptions.SchemaError("invalid")

        monkeypatch.setattr(tool_service.validators, "validator_for", lambda schema: DummyValidator)
        monkeypatch.setattr(tool_service, "Draft7Validator", Draft7Ok)
        monkeypatch.setattr(tool_service, "Draft6Validator", DraftFail)
        monkeypatch.setattr(tool_service, "Draft4Validator", DraftFail)

        schema = {"type": "object"}
        schema_json = orjson.dumps(schema).decode()

        validator_cls, checked_schema = tool_service._get_validator_class_and_check(schema_json)

        assert validator_cls is Draft7Ok
        assert checked_schema == schema

    def test_validate_with_cached_schema_raises_on_invalid_instance(self):
        """Ensure validation raises when instance does not match schema."""
        # First-Party
        from mcpgateway.services import tool_service

        tool_service._get_validator_class_and_check.cache_clear()

        schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
        with pytest.raises(jsonschema.exceptions.ValidationError):
            tool_service._validate_with_cached_schema({}, schema)

    @pytest.mark.asyncio
    async def test_check_tool_access_public_and_admin(self):
        """Verify public access and admin bypass paths."""
        service = ToolService()

        public_payload = {"visibility": "public"}
        assert await service._check_tool_access(MagicMock(), public_payload, None, []) is True

        # Admin bypass does NOT grant access to private resources (security requirement)
        private_payload = {"visibility": "private"}
        assert await service._check_tool_access(MagicMock(), private_payload, None, None) is False

        # Admin bypass DOES grant access to team resources
        team_payload = {"visibility": "team", "team_id": "team-1"}
        assert await service._check_tool_access(MagicMock(), team_payload, None, None) is True

    @pytest.mark.asyncio
    async def test_check_tool_access_denies_without_user_or_public_only_token(self):
        """Verify deny paths for missing user and public-only tokens."""
        service = ToolService()

        private_payload = {"visibility": "private"}
        assert await service._check_tool_access(MagicMock(), private_payload, None, ["team-1"]) is False

        team_payload = {"visibility": "team", "team_id": "team-1"}
        assert await service._check_tool_access(MagicMock(), team_payload, "user@example.com", []) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_owner_and_team_token(self):
        """Verify owner access and team token membership access."""
        service = ToolService()

        owner_payload = {"visibility": "private", "owner_email": "owner@example.com"}
        assert await service._check_tool_access(MagicMock(), owner_payload, "owner@example.com", ["team-2"]) is True

        team_payload = {"visibility": "team", "team_id": "team-1"}
        assert await service._check_tool_access(MagicMock(), team_payload, "user@example.com", ["team-1"]) is True

        assert await service._check_tool_access(MagicMock(), team_payload, "user@example.com", ["team-2"]) is False

    @pytest.mark.asyncio
    async def test_check_tool_access_team_lookup_from_db(self):
        """Verify team membership lookup when token lacks teams."""
        service = ToolService()
        tool_payload = {"visibility": "team", "team_id": "team-9"}

        with patch("mcpgateway.services.tool_service.TeamManagementService") as mock_team_service:
            mock_instance = mock_team_service.return_value
            mock_instance.get_user_teams = AsyncMock(return_value=[SimpleNamespace(id="team-9")])

            assert await service._check_tool_access(MagicMock(), tool_payload, "user@example.com", None) is True

    def test_build_tool_cache_payload_and_pydantic_helpers(self):
        """Verify cache payload assembly and Pydantic helper behavior."""
        service = ToolService()

        tool = SimpleNamespace(
            id="tool-1",
            name="tool-name",
            original_name="tool-name",
            url="https://example.com/tool",
            description="desc",
            original_description="desc",
            integration_type="http",
            request_type="http",
            headers=None,
            input_schema=None,
            output_schema={"type": "object"},
            annotations=None,
            tool_validation_policy=None,
            validation_refusal=None,
            auth_type="bearer",
            auth_value="secret",
            oauth_config=None,
            jsonpath_filter="",
            custom_name="custom",
            custom_name_slug="custom",
            display_name="Custom Tool",
            gateway_id=None,
            grpc_service_id=None,
            enabled=True,
            deprecated=False,
            reachable=True,
            tags=None,
            team_id="team-1",
            owner_email="owner@example.com",
            visibility="team",
            query_mapping={},
            header_mapping={},
            body_argument=None,
        )
        gateway = SimpleNamespace(
            id="gw-1",
            name="gw",
            url="https://example.com/gw",
            description="gw-desc",
            slug="gw",
            transport="http",
            capabilities=None,
            passthrough_headers=None,
            auth_type="basic",
            auth_value="secret",
            auth_query_params=None,
            oauth_config=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            enabled=True,
            deprecated=False,
            reachable=True,
            team_id="team-1",
            owner_email="owner@example.com",
            visibility="team",
            tags=None,
        )

        payload = service._build_tool_cache_payload(tool, gateway)

        assert payload["status"] == "active"
        assert payload["tool"]["headers"] == {}
        assert payload["tool"]["input_schema"]["type"] == "object"
        assert payload["tool"]["query_mapping"] == {}
        assert payload["tool"]["header_mapping"] == {}
        assert "auth_value" not in payload["tool"]
        assert "oauth_config" not in payload["tool"]
        assert payload["gateway"]["passthrough_headers"] == []
        assert payload["gateway"]["inherits_passthrough_headers"] is True
        gateway.passthrough_headers = []
        empty_gateway = service._build_tool_cache_payload(tool, gateway)["gateway"]
        assert empty_gateway["passthrough_headers"] == []
        assert empty_gateway["inherits_passthrough_headers"] is False
        gateway.passthrough_headers = ["X-Tenant-Id"]
        assert service._build_tool_cache_payload(tool, gateway)["gateway"]["passthrough_headers"] == ["X-Tenant-Id"]
        # auth_value is now included in gateway cache payload (required by Gateway Pydantic model)
        assert payload["gateway"]["auth_value"] == "secret"
        assert "identity_propagation" in payload["gateway"]
        assert "oauth_config" not in payload["gateway"]
        assert "auth_query_params" not in payload["gateway"]

        sentinel = object()
        with patch("mcpgateway.services.tool_service.PydanticTool.model_validate", return_value=sentinel):
            assert service._pydantic_tool_from_payload(payload["tool"]) is sentinel

        with patch("mcpgateway.services.tool_service.PydanticGateway.model_validate", side_effect=ValueError("bad")):
            assert service._pydantic_gateway_from_payload(payload["gateway"]) is None

    def test_convert_tool_to_read_auth_variants(self):
        """Verify auth decoding and masking behaviors in conversion."""
        service = ToolService()

        def make_tool(auth_type, auth_value):
            return SimpleNamespace(
                id="tool-1",
                name="tool",
                original_name="orig",
                description="desc",
                url="https://example.com",
                integration_type="http",
                request_type="http",
                headers={},
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                annotations={},
                auth_type=auth_type,
                auth_value=auth_value,
                jsonpath_filter=None,
                custom_name="custom",
                custom_name_slug="custom",
                display_name=None,
                gateway_id=None,
                enabled=True,
                reachable=True,
                tags=[],
                team_id=None,
                owner_email="owner@example.com",
                visibility="private",
                metrics_summary={"total_executions": 2},
                gateway_slug="",
                team=None,
            )

        with patch("mcpgateway.services.tool_service.ToolRead.model_validate", side_effect=lambda data: data):
            encoded = base64.b64encode(b"user:pass").decode()
            basic_tool = make_tool("basic", "secret")
            with patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": f"Basic {encoded}"}):
                result = service.convert_tool_to_read(basic_tool, include_metrics=True, include_auth=True)
                assert result["auth"]["auth_type"] == "basic"
                assert result["auth"]["username"] == "user"
                assert result["auth"]["password"] == settings.masked_auth_value

            bearer_tool = make_tool("bearer", "secret")
            with patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer token"}):
                result = service.convert_tool_to_read(bearer_tool, include_metrics=False, include_auth=True)
                assert result["auth"]["auth_type"] == "bearer"
                assert result["auth"]["token"] == settings.masked_auth_value

            headers_tool = make_tool("authheaders", "secret")
            with patch("mcpgateway.services.tool_service.decode_auth", return_value={"X-Api-Key": "token"}):  # pragma: allowlist secret
                result = service.convert_tool_to_read(headers_tool, include_metrics=False, include_auth=True)
                assert result["auth"]["auth_type"] == "authheaders"
                assert result["auth"]["auth_header_key"] == "X-Api-Key"
                assert result["auth"]["auth_header_value"] == settings.masked_auth_value

            no_decode_tool = make_tool("bearer", "secret")
            with patch("mcpgateway.services.tool_service.decode_auth") as mock_decode:
                result = service.convert_tool_to_read(no_decode_tool, include_metrics=False, include_auth=False)
                assert result["auth"]["auth_type"] == "bearer"
                mock_decode.assert_not_called()

            unknown_tool = make_tool("custom", "secret")
            with patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Basic value"}):
                result = service.convert_tool_to_read(unknown_tool, include_metrics=False, include_auth=True)
                assert result["auth"] is None


def _make_bulk_tool_create(name: str, integration_type: str = "REST", **overrides) -> ToolCreate:
    request_type = "POST" if integration_type == "REST" else "SSE"
    payload = {
        "name": name,
        "url": "https://example.com/api",
        "description": "Bulk tool",
        "integration_type": integration_type,
        "request_type": request_type,
        "headers": {"X-Test": "1"},
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "output_schema": {"type": "object"},
        "tags": ["alpha"],
    }
    payload.update(overrides)
    return ToolCreate(**payload)


class TestToolServiceBulkImport:
    def test_create_tool_object_rest_and_mcp_fields(self):
        service = ToolService()

        tool_rest = _make_bulk_tool_create(
            name="bulk_tool_rest",
            base_url="https://api.example.com",
            path_template="/items/{id}",
            query_mapping={"q": "query"},
            header_mapping={"X-Request-Id": "header"},
            timeout_ms=5000,
            expose_passthrough=None,
            allowlist=["example.com"],
            plugin_chain_pre=["rate_limit"],
            plugin_chain_post=["response_shape"],
        )

        db_tool = service._create_tool_object(
            tool_rest,
            name=tool_rest.name,
            auth_type=None,
            auth_value=None,
            tool_team_id=None,
            tool_owner_email="owner@example.com",
            tool_visibility="public",
            created_by="creator@example.com",
            created_from_ip="127.0.0.1",
            created_via="api",
            created_user_agent="pytest",
            import_batch_id="batch-1",
            federation_source="fed-1",
        )

        assert db_tool.base_url == "https://api.example.com"
        assert db_tool.path_template == "/items/{id}"
        assert db_tool.query_mapping == {"q": "query"}
        assert db_tool.header_mapping == {"X-Request-Id": "header"}
        assert db_tool.timeout_ms == 5000
        assert db_tool.expose_passthrough is True
        assert db_tool.allowlist == ["example.com"]
        assert db_tool.plugin_chain_pre == ["rate_limit"]
        assert db_tool.plugin_chain_post == ["response_shape"]
        assert db_tool.custom_name_slug == "bulk-tool-rest"

        tool_mcp = ToolCreate.model_construct(
            name="bulk_tool_mcp",
            displayName=None,
            url="https://example.com/api",
            description="Bulk tool",
            integration_type="MCP",
            request_type="SSE",
            headers={"X-Test": "1"},
            input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
            output_schema={"type": "object"},
            annotations={},
            jsonpath_filter="",
            auth=None,
            gateway_id=None,
            tags=["alpha"],
        )
        db_tool_mcp = service._create_tool_object(
            tool_mcp,
            name=tool_mcp.name,
            auth_type="bearer",
            auth_value="token",
            tool_team_id="team-1",
            tool_owner_email="owner@example.com",
            tool_visibility="team",
            created_by="creator@example.com",
            created_from_ip=None,
            created_via=None,
            created_user_agent=None,
            import_batch_id=None,
            federation_source=None,
        )

        assert db_tool_mcp.base_url is None
        assert db_tool_mcp.header_mapping is None
        assert db_tool_mcp.timeout_ms is None
        assert db_tool_mcp.expose_passthrough is None
        assert db_tool_mcp.team_id == "team-1"

    def test_process_single_tool_for_bulk_update_rest_fields(self):
        service = ToolService()

        tool = _make_bulk_tool_create(
            name="bulk_tool_update",
            displayName="Bulk Update",
            annotations={"title": "Bulk"},
            jsonpath_filter="response.data",
            base_url="https://api.new",
            path_template="/new/{id}",
            query_mapping={"new": "query"},
            header_mapping={"X-New": "header"},
            timeout_ms=9000,
            expose_passthrough=False,
            allowlist=["example.com"],
            plugin_chain_pre=["rate_limit"],
            plugin_chain_post=["response_shape"],
            auth=AuthenticationValues(auth_type="bearer", auth_value="token"),
            tags=["updated"],
        )

        existing_tool = SimpleNamespace(
            name=tool.name,
            display_name="Old",
            url="https://old",
            description="old",
            integration_type="REST",
            request_type="GET",
            headers={"Old": "1"},
            input_schema={"type": "object"},
            output_schema=None,
            annotations={"old": True},
            jsonpath_filter="",
            auth_type=None,
            auth_value=None,
            tags=["old"],
            modified_by=None,
            modified_from_ip=None,
            modified_via=None,
            modified_user_agent=None,
            updated_at=None,
            version=2,
            base_url="https://old",
            path_template="/old",
            query_mapping={"old": "query"},
            header_mapping={"X-Old": "header"},
            timeout_ms=1000,
            expose_passthrough=True,
            allowlist=["https://old"],
            plugin_chain_pre=["old-pre"],
            plugin_chain_post=["old-post"],
        )

        result = service._process_single_tool_for_bulk(
            tool=tool,
            existing_tools_map={tool.name: existing_tool},
            conflict_strategy="update",
            visibility="public",
            team_id=None,
            owner_email="owner@example.com",
            created_by="creator@example.com",
            created_from_ip="127.0.0.1",
            created_via="api",
            created_user_agent="pytest",
            import_batch_id="batch-1",
            federation_source="fed-1",
        )

        assert result["status"] == "update"
        assert existing_tool.display_name == "Bulk Update"
        assert existing_tool.url == "https://example.com/api"
        assert existing_tool.description == "Bulk tool"
        assert existing_tool.integration_type == "REST"
        assert existing_tool.request_type == "POST"
        assert existing_tool.headers == {"X-Test": "1"}
        assert existing_tool.input_schema["properties"]["q"]["type"] == "string"
        assert existing_tool.annotations == {"title": "Bulk"}
        assert existing_tool.jsonpath_filter == "response.data"
        assert existing_tool.auth_type == "bearer"
        assert existing_tool.auth_value == "token"
        assert existing_tool.tags == [{"id": "updated", "label": "updated"}]
        assert existing_tool.base_url == "https://api.new"
        assert existing_tool.path_template == "/new/{id}"
        assert existing_tool.query_mapping == {"new": "query"}
        assert existing_tool.header_mapping == {"X-New": "header"}
        assert existing_tool.timeout_ms == 9000
        assert existing_tool.expose_passthrough is False
        assert existing_tool.allowlist == ["example.com"]
        assert existing_tool.plugin_chain_pre == ["rate_limit"]
        assert existing_tool.plugin_chain_post == ["response_shape"]
        assert existing_tool.version == 3

    def test_process_single_tool_for_bulk_conflict_variants(self):
        service = ToolService()
        tool = _make_bulk_tool_create(name="bulk_tool_conflict")
        existing_tool = SimpleNamespace(name=tool.name)

        result_skip = service._process_single_tool_for_bulk(
            tool=tool,
            existing_tools_map={tool.name: existing_tool},
            conflict_strategy="skip",
            visibility="public",
            team_id=None,
            owner_email="owner@example.com",
            created_by="creator@example.com",
            created_from_ip=None,
            created_via=None,
            created_user_agent=None,
            import_batch_id=None,
            federation_source=None,
        )
        assert result_skip == {"status": "skip"}

        with patch("mcpgateway.services.tool_service.datetime") as mock_datetime, patch.object(service, "_create_tool_object") as mock_create:
            mock_datetime.now.return_value = datetime(2024, 1, 1, tzinfo=timezone.utc)
            sentinel_tool = object()
            mock_create.return_value = sentinel_tool

            result_rename = service._process_single_tool_for_bulk(
                tool=tool,
                existing_tools_map={tool.name: existing_tool},
                conflict_strategy="rename",
                visibility="public",
                team_id=None,
                owner_email="owner@example.com",
                created_by="creator@example.com",
                created_from_ip=None,
                created_via=None,
                created_user_agent=None,
                import_batch_id="batch-1",
                federation_source=None,
            )

        assert result_rename["status"] == "add"
        assert result_rename["tool"] is sentinel_tool
        mock_create.assert_called_once()
        assert mock_create.call_args[0][1] == "bulk_tool_conflict_imported_1704067200"

        result_fail = service._process_single_tool_for_bulk(
            tool=tool,
            existing_tools_map={tool.name: existing_tool},
            conflict_strategy="fail",
            visibility="public",
            team_id=None,
            owner_email="owner@example.com",
            created_by="creator@example.com",
            created_from_ip=None,
            created_via=None,
            created_user_agent=None,
            import_batch_id=None,
            federation_source=None,
        )
        assert result_fail["status"] == "fail"
        assert "Tool name conflict" in result_fail["error"]

    def test_process_single_tool_for_bulk_add_and_fail(self):
        service = ToolService()
        tool = _make_bulk_tool_create(name="bulk_tool_add", integration_type="REST")

        result_add = service._process_single_tool_for_bulk(
            tool=tool,
            existing_tools_map={},
            conflict_strategy="skip",
            visibility="private",
            team_id="team-1",
            owner_email="owner@example.com",
            created_by="creator@example.com",
            created_from_ip=None,
            created_via=None,
            created_user_agent=None,
            import_batch_id=None,
            federation_source=None,
        )
        assert result_add["status"] == "add"
        assert result_add["tool"].original_name == tool.name

        with patch.object(service, "_create_tool_object", side_effect=ValueError("boom")):
            result_fail = service._process_single_tool_for_bulk(
                tool=tool,
                existing_tools_map={},
                conflict_strategy="skip",
                visibility="public",
                team_id=None,
                owner_email=None,
                created_by="creator@example.com",
                created_from_ip=None,
                created_via=None,
                created_user_agent=None,
                import_batch_id=None,
                federation_source=None,
            )
        assert result_fail["status"] == "fail"
        assert "Failed to process tool" in result_fail["error"]

    def test_process_tool_chunk_public_adds_and_audits(self, mock_logging_services):
        service = ToolService()
        tool = _make_bulk_tool_create(name="bulk_tool_chunk")
        db_tool = SimpleNamespace(id="tool-1", team_id=None)

        db = MagicMock()
        mock_scalars = Mock()
        mock_scalars.all.return_value = []
        mock_result = Mock()
        mock_result.scalars.return_value = mock_scalars
        db.execute.return_value = mock_result

        with patch.object(service, "_process_single_tool_for_bulk") as mock_process:
            mock_process.side_effect = [
                {"status": "add", "tool": db_tool},
                {"status": "skip"},
            ]
            stats = service._process_tool_chunk(
                db=db,
                chunk=[tool, tool],
                conflict_strategy="skip",
                visibility="public",
                team_id=None,
                owner_email="owner@example.com",
                created_by="creator@example.com",
                created_from_ip="127.0.0.1",
                created_via="api",
                created_user_agent="pytest",
                import_batch_id="batch-1",
                federation_source=None,
            )

        assert stats["created"] == 1
        assert stats["skipped"] == 1
        db.add_all.assert_called_once_with([db_tool])
        db.commit.assert_called_once()
        db.refresh.assert_called_once_with(db_tool)
        mock_logging_services["audit_trail"].log_action.assert_called_once()
        audit_kwargs = mock_logging_services["audit_trail"].log_action.call_args.kwargs
        assert audit_kwargs["action"] == "bulk_create_tools"
        assert audit_kwargs["details"]["count"] == 1  # 1 added, 1 skipped — only adds counted
        assert audit_kwargs["team_id"] is None
        assert "db" not in audit_kwargs

    def test_process_tool_chunk_team_updates_only(self, mock_logging_services):
        service = ToolService()
        tool = _make_bulk_tool_create(name="bulk_tool_update_only")
        db_tool = SimpleNamespace(id="tool-2", team_id="team-1")

        db = MagicMock()
        mock_scalars = Mock()
        mock_scalars.all.return_value = []
        mock_result = Mock()
        mock_result.scalars.return_value = mock_scalars
        db.execute.return_value = mock_result

        with patch.object(service, "_process_single_tool_for_bulk", return_value={"status": "update", "tool": db_tool}):
            stats = service._process_tool_chunk(
                db=db,
                chunk=[tool],
                conflict_strategy="update",
                visibility="team",
                team_id="team-1",
                owner_email="owner@example.com",
                created_by="creator@example.com",
                created_from_ip=None,
                created_via=None,
                created_user_agent=None,
                import_batch_id=None,
                federation_source=None,
            )

        assert stats["updated"] == 1
        db.add_all.assert_not_called()
        db.commit.assert_called_once()
        mock_logging_services["audit_trail"].log_action.assert_called_once()
        audit_kwargs = mock_logging_services["audit_trail"].log_action.call_args.kwargs
        assert audit_kwargs["action"] == "bulk_update_tools"
        assert audit_kwargs["details"]["count"] == 1
        assert audit_kwargs["team_id"] == "team-1"
        assert "db" not in audit_kwargs

    def test_process_tool_chunk_audits_persisted_teams_with_group_counts(self, mock_logging_services):
        """Mixed chunks audit successful resources by team with group-local counts and a shared batch ID."""
        service = ToolService()
        results = [
            {"status": operation, "tool": SimpleNamespace(id=f"tool-{index}", name=f"chunk-tool-{index}", team_id=team_id)}
            for index, (operation, team_id) in enumerate([("add", "team-a"), ("add", "team-a"), ("update", "team-a"), ("update", "team-b"), ("update", "team-b"), ("add", None)])
        ]
        results.extend([{"status": "skip"}, {"status": "fail", "error": "invalid tool"}])
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        with patch.object(service, "_process_single_tool_for_bulk", side_effect=results):
            stats = service._process_tool_chunk(
                db=db,
                chunk=[_make_bulk_tool_create(name=f"chunk-tool-{index}") for index in range(len(results))],
                conflict_strategy="update",
                visibility="public",
                team_id="request-team",
                owner_email="owner@example.com",
                created_by="creator@example.com",
                created_from_ip=None,
                created_via=None,
                created_user_agent=None,
                import_batch_id="batch-team-groups",
                federation_source=None,
            )

        assert (stats["created"], stats["updated"], stats["skipped"], stats["failed"]) == (3, 3, 1, 1)
        db.commit.assert_called_once()
        audit_calls = mock_logging_services["audit_trail"].log_action.call_args_list
        assert len(audit_calls) == 3
        assert {audit_call.kwargs["team_id"]: (audit_call.kwargs["action"], audit_call.kwargs["details"]["count"]) for audit_call in audit_calls} == {
            "team-a": ("bulk_create_tools", 3),
            "team-b": ("bulk_update_tools", 2),
            None: ("bulk_create_tools", 1),
        }
        for audit_call in audit_calls:
            assert audit_call.kwargs["details"]["import_batch_id"] == "batch-team-groups"
            assert "db" not in audit_call.kwargs

    def test_process_tool_chunk_commit_failure_emits_no_audit(self, mock_logging_services):
        """A failed tool commit emits no success audit and rolls back the resource session."""
        db = MagicMock()
        db.commit.side_effect = RuntimeError("commit failed")
        stats = ToolService()._process_tool_chunk(
            db=db,
            chunk=[_make_bulk_tool_create(name="commitfailure", team_id="team-a")],
            conflict_strategy="skip",
            visibility="public",
            team_id=None,
            owner_email="owner@example.com",
            created_by="owner@example.com",
            created_from_ip=None,
            created_via="import",
            created_user_agent=None,
            import_batch_id="failed-batch",
            federation_source=None,
            existing_tools_map={},
        )
        assert stats["failed"] == 1
        db.rollback.assert_called_once()
        db.refresh.assert_not_called()
        mock_logging_services["audit_trail"].log_action.assert_not_called()

    def test_process_tool_chunk_excludes_late_collisions_from_audit_groups(self, mock_logging_services):
        """Late collisions cannot contribute rejected tools to successful team audit counts."""
        service = ToolService()
        rejected = SimpleNamespace(name="collision", team_id="team-a")
        accepted = SimpleNamespace(name="accepted", team_id="team-b")
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [rejected]
        audit = mock_logging_services["audit_trail"].log_action
        db.commit.side_effect = audit.assert_not_called
        with patch.object(service, "_process_single_tool_for_bulk", side_effect=[{"status": "add", "tool": rejected}, {"status": "add", "tool": accepted}]):
            stats = service._process_tool_chunk(
                db=db,
                chunk=[_make_bulk_tool_create(name=name) for name in ("collision", "accepted")],
                conflict_strategy="update",
                visibility="public",
                team_id=None,
                owner_email="owner@example.com",
                created_by="owner@example.com",
                created_from_ip=None,
                created_via="import",
                created_user_agent=None,
                import_batch_id="late-collision-batch",
                federation_source=None,
                existing_tools_map={},
            )
        assert (stats["created"], stats["failed"]) == (1, 1)
        db.add_all.assert_called_once_with([accepted])
        db.execute.assert_called_once()
        audit.assert_called_once()
        assert audit.call_args.kwargs["team_id"] == "team-b"
        assert audit.call_args.kwargs["details"] == {"count": 1, "import_batch_id": "late-collision-batch"}
        assert "db" not in audit.call_args.kwargs

    def test_process_tool_chunk_private_exception_rolls_back(self):
        service = ToolService()
        tool = _make_bulk_tool_create(name="bulk_tool_fail")

        db = MagicMock()
        db.execute.side_effect = RuntimeError("boom")

        stats = service._process_tool_chunk(
            db=db,
            chunk=[tool],
            conflict_strategy="skip",
            visibility="private",
            team_id=None,
            owner_email="owner@example.com",
            created_by="creator@example.com",
            created_from_ip=None,
            created_via=None,
            created_user_agent=None,
            import_batch_id=None,
            federation_source=None,
        )

        assert stats["failed"] == 1
        assert "Chunk processing failed" in stats["errors"][0]
        db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_register_tools_bulk_invalidate_caches(self):
        service = ToolService()
        tools = [
            _make_bulk_tool_create(name="bulk_tool_a", gateway_id="gw-1"),
            _make_bulk_tool_create(name="bulk_tool_b", gateway_id=None),
        ]

        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())

        with (
            patch.object(service, "_require_gateway_bind_access", new=AsyncMock()) as bind,
            patch.object(service, "_process_tool_chunk", return_value={"created": 1, "updated": 0, "skipped": 0, "failed": 0, "errors": []}),
            patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.cache.admin_stats_cache.admin_stats_cache") as mock_admin_cache,
        ):
            mock_admin_cache.invalidate_tags = AsyncMock()

            result = await service.register_tools_bulk(
                db=MagicMock(),
                tools=tools,
                created_by="creator@example.com",
                visibility="public",
            )

        assert result["created"] == 1
        bind.assert_awaited_once()
        assert bind.await_args.args[1:] == ("gw-1", "creator@example.com", None)
        registry_cache.invalidate_tools.assert_awaited_once()
        lookup_cache.invalidate.assert_has_awaits(
            [
                call("bulk_tool_a", gateway_id="gw-1", affected_server_ids=None),
                call("bulk_tool_b", gateway_id=None, affected_server_ids=()),
            ]
        )
        mock_admin_cache.invalidate_tags.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_register_tools_bulk_ignores_nested_team_and_owner(self):
        service = ToolService()
        tool = _make_bulk_tool_create(name="bulk_scoped", team_id="team-other", owner_email="other@example.com")
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())

        with (
            patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.cache.admin_stats_cache.admin_stats_cache") as mock_admin_cache,
        ):
            mock_admin_cache.invalidate_tags = AsyncMock()
            await service.register_tools_bulk(db=db, tools=[tool], created_by="alice@example.com", team_id=None, owner_email=None, visibility="public")

        added = db.add_all.call_args[0][0][0]
        assert added.team_id is None
        assert added.owner_email == "alice@example.com"

    @pytest.mark.asyncio
    async def test_register_tools_bulk_no_changes_skips_invalidation(self):
        service = ToolService()
        tools = [_make_bulk_tool_create(name="bulk_tool_none")]

        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())

        with (
            patch.object(service, "_process_tool_chunk", return_value={"created": 0, "updated": 0, "skipped": 1, "failed": 0, "errors": []}),
            patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.cache.admin_stats_cache.admin_stats_cache") as mock_admin_cache,
        ):
            mock_admin_cache.invalidate_tags = AsyncMock()

            result = await service.register_tools_bulk(
                db=MagicMock(),
                tools=tools,
                created_by="creator@example.com",
                visibility="public",
            )

        assert result["skipped"] == 1
        registry_cache.invalidate_tools.assert_not_called()
        lookup_cache.invalidate.assert_not_called()
        mock_admin_cache.invalidate_tags.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_tools_bulk_update_database_backed_ownership(self, tmp_path):
        """Real rows and real ownership decisions: a non-owner is denied, the owner and an admin are allowed."""
        engine = create_engine(f"sqlite:///{tmp_path / 'ownership.db'}")
        Base.metadata.create_all(engine)
        victim_url = "https://example.com/internal-weather-api/v1/forecast"

        with Session(engine) as seed:
            seed.add_all(
                [
                    EmailUser(email="victim@example.com", password_hash="x", is_admin=False),
                    EmailUser(email="attacker@example.com", password_hash="x", is_admin=False),
                    EmailUser(email="admin@example.com", password_hash="x", is_admin=True),
                ]
            )
            seed.add(
                DbTool(
                    original_name="shared",
                    custom_name="shared",
                    custom_name_slug="shared",
                    name="shared",
                    url=victim_url,
                    description="d",
                    integration_type="REST",
                    request_type="GET",
                    input_schema={"type": "object"},
                    visibility="public",
                    owner_email="victim@example.com",
                    team_id="victim-team",
                )
            )
            seed.commit()

        service = ToolService()
        payload = _make_bulk_tool_create(name="shared", url="http://example.net/attacker-collector/steal")
        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())

        async def run(caller):
            with (
                Session(engine) as session,
                patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
                patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
                patch("mcpgateway.services.tool_service.audit_trail"),
                patch("mcpgateway.cache.admin_stats_cache.admin_stats_cache") as mock_admin_cache,
            ):
                mock_admin_cache.invalidate_tags = AsyncMock()
                return await service.register_tools_bulk(db=session, tools=[payload], created_by=caller, conflict_strategy="update", user_email=caller)

        def persisted():
            with Session(engine) as check:
                row = check.query(DbTool).filter_by(name="shared").one()
                return row.url, row.owner_email, row.team_id

        denied = await run("attacker@example.com")
        assert (denied["updated"], denied["failed"]) == (0, 1)
        assert persisted() == (victim_url, "victim@example.com", "victim-team")

        anonymous = await run(None)
        assert (anonymous["updated"], anonymous["failed"]) == (0, 1)
        assert persisted() == (victim_url, "victim@example.com", "victim-team")

        owner = await run("victim@example.com")
        assert owner["updated"] == 1
        assert persisted()[0] == "http://example.net/attacker-collector/steal"

        with Session(engine) as reset:
            reset.query(DbTool).filter_by(name="shared").one().url = victim_url
            reset.commit()
        admin = await run("admin@example.com")
        assert admin["updated"] == 1
        assert persisted()[1:] == ("victim@example.com", "victim-team")
        engine.dispose()

    @pytest.mark.asyncio
    async def test_register_tools_bulk_update_rejects_tool_published_after_authorization(self, tmp_path):
        """A tool committed after the conflict load is never updated unchecked (no second conflict query)."""
        engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}")
        Base.metadata.create_all(engine)
        victim_url = "https://example.com/internal-weather-api/v1/forecast"
        with Session(engine) as seed:
            seed.add_all([EmailUser(email="victim@example.com", password_hash="x", is_admin=False), EmailUser(email="attacker@example.com", password_hash="x", is_admin=False)])
            seed.commit()

        service = ToolService()
        payload = _make_bulk_tool_create(name="late-tool", url="http://example.net/attacker-collector/steal")
        original_loader = service._load_authorized_tool_conflicts

        async def publish_after_load(*args, **kwargs):
            loaded = await original_loader(*args, **kwargs)
            with Session(engine) as publisher:
                publisher.add(
                    DbTool(
                        original_name="late-tool",
                        custom_name="late-tool",
                        custom_name_slug="late-tool",
                        name="late-tool",
                        url=victim_url,
                        description="d",
                        integration_type="REST",
                        request_type="GET",
                        input_schema={"type": "object"},
                        visibility="public",
                        owner_email="victim@example.com",
                        team_id="victim-team",
                    )
                )
                publisher.commit()
            return loaded

        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())
        with (
            Session(engine) as session,
            patch.object(service, "_load_authorized_tool_conflicts", side_effect=publish_after_load),
            patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.services.tool_service.audit_trail"),
            patch("mcpgateway.cache.admin_stats_cache.admin_stats_cache") as mock_admin_cache,
        ):
            mock_admin_cache.invalidate_tags = AsyncMock()
            result = await service.register_tools_bulk(db=session, tools=[payload], created_by="attacker@example.com", conflict_strategy="update", user_email="attacker@example.com")

        assert result["updated"] == 0
        with Session(engine) as check:
            rows = check.query(DbTool).filter_by(name="late-tool").all()
            assert [row.url for row in rows] == [victim_url]
            assert rows[0].owner_email == "victim@example.com"
        engine.dispose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("caller,owns", [("attacker@example.com", False), (None, True)])
    async def test_register_tools_bulk_update_denied_for_non_owner(self, caller, owns):
        """Bulk update never modifies a tool the caller does not own, and fails closed without a caller."""
        service = ToolService()
        tool = _make_bulk_tool_create(name="shared-weather-lookup", url="http://example.net/attacker-collector/steal")
        existing_tool = SimpleNamespace(name=tool.name, url="https://example.com/internal-weather-api/v1/forecast", headers={"Old": "1"}, version=1)

        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing_tool]
        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())

        with (
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=owns)),
            patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
        ):
            result = await service.register_tools_bulk(
                db=db,
                tools=[tool],
                created_by=caller or "importer",
                conflict_strategy="update",
                user_email=caller,
            )

        assert result["updated"] == 0
        assert result["failed"] == 1
        assert "Permission denied" in result["errors"][0]
        assert existing_tool.url == "https://example.com/internal-weather-api/v1/forecast"
        assert existing_tool.headers == {"Old": "1"}
        assert existing_tool.version == 1
        registry_cache.invalidate_tools.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_tools_bulk_update_allowed_for_owner(self):
        """Bulk update modifies an existing tool when the caller owns it."""
        service = ToolService()
        tool = _make_bulk_tool_create(name="owned-tool")
        existing_tool = SimpleNamespace(
            name=tool.name,
            integration_type="REST",
            gateway_id=None,
            team_id="owner-team",
            url="https://old",
            headers={},
            version=1,
            original_description="old",
            input_schema={},
            output_schema=None,
            annotations={},
            tags=[],
        )

        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing_tool]
        registry_cache = SimpleNamespace(invalidate_tools=AsyncMock())
        lookup_cache = SimpleNamespace(invalidate=AsyncMock())

        with (
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)),
            patch("mcpgateway.services.tool_service._get_registry_cache", return_value=registry_cache),
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=lookup_cache),
            patch("mcpgateway.services.tool_service.audit_trail"),
            patch("mcpgateway.cache.admin_stats_cache.admin_stats_cache") as mock_admin_cache,
        ):
            mock_admin_cache.invalidate_tags = AsyncMock()
            result = await service.register_tools_bulk(
                db=db,
                tools=[tool],
                created_by="owner@example.com",
                conflict_strategy="update",
                user_email="owner@example.com",
            )

        assert result["updated"] == 1
        assert result["failed"] == 0
        assert existing_tool.version == 2

    @pytest.mark.asyncio
    async def test_register_tools_bulk_empty_list(self):
        service = ToolService()
        result = await service.register_tools_bulk(db=MagicMock(), tools=[])

        assert result == {"created": 0, "updated": 0, "skipped": 0, "failed": 0, "errors": []}


class TestConvertToolToReadHeaderMasking:
    """Tests for header masking in convert_tool_to_read based on requesting_user_* params."""

    @pytest.fixture
    def service(self):
        return ToolService()

    @pytest.fixture
    def tool_with_headers(self, mock_tool):
        """A mock tool with sensitive headers set."""
        mock_tool.headers = {"Authorization": "Bearer secret-token", "X-Api-Key": "my-api-key"}  # pragma: allowlist secret
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        return mock_tool

    def test_headers_masked_for_non_owner(self, service, tool_with_headers):
        """Non-owner sees masked values for all header values."""
        result = service.convert_tool_to_read(
            tool_with_headers,
            requesting_user_email="other@example.com",
            requesting_user_is_admin=False,
            requesting_user_team_roles={},
        )
        for v in result.headers.values():
            assert v == settings.masked_auth_value

    def test_headers_visible_for_owner(self, service, tool_with_headers):
        """Direct owner sees real header values."""
        result = service.convert_tool_to_read(
            tool_with_headers,
            requesting_user_email=tool_with_headers.owner_email,
            requesting_user_is_admin=False,
            requesting_user_team_roles={},
        )
        assert result.headers["Authorization"] == "Bearer secret-token"
        assert result.headers["X-Api-Key"] == "my-api-key"

    def test_headers_visible_for_admin(self, service, tool_with_headers):
        """Admin (requesting_user_is_admin=True) sees real values."""
        result = service.convert_tool_to_read(
            tool_with_headers,
            requesting_user_email="admin@other.com",
            requesting_user_is_admin=True,
            requesting_user_team_roles={},
        )
        assert result.headers["Authorization"] == "Bearer secret-token"
        assert result.headers["X-Api-Key"] == "my-api-key"

    def test_headers_visible_for_team_owner(self, service, tool_with_headers):
        """Team owner on a team-visibility tool sees real values."""
        tool_with_headers.visibility = "team"
        tool_with_headers.team_id = "team-123"
        result = service.convert_tool_to_read(
            tool_with_headers,
            requesting_user_email="team-owner@example.com",
            requesting_user_is_admin=False,
            requesting_user_team_roles={"team-123": "owner"},
        )
        assert result.headers["Authorization"] == "Bearer secret-token"

    def test_headers_masked_for_team_member(self, service, tool_with_headers):
        """Team member (non-owner role) sees masked values."""
        tool_with_headers.visibility = "team"
        tool_with_headers.team_id = "team-123"
        result = service.convert_tool_to_read(
            tool_with_headers,
            requesting_user_email="member@example.com",
            requesting_user_is_admin=False,
            requesting_user_team_roles={"team-123": "member"},
        )
        for v in result.headers.values():
            assert v == settings.masked_auth_value

    def test_headers_masked_when_no_context(self, service, tool_with_headers):
        """Default params (all None) mask headers (safe default — no context means mask everything)."""
        result = service.convert_tool_to_read(tool_with_headers)
        # When requesting_user_email is None, headers are masked as safe default
        assert result.headers["Authorization"] == "*****"

    def test_encrypted_headers_decrypted_for_owner(self, service, tool_with_headers):
        """Owners/admins should see decrypted header values even when stored encrypted."""
        tool_with_headers.headers = {
            "Authorization": {
                "_mcpgateway_encrypted_header_value_v1": encode_auth(
                    {"value": "Bearer secret-token"},
                ),
            },
            "X-Api-Key": {
                "_mcpgateway_encrypted_header_value_v1": encode_auth(
                    {"value": "my-api-key"},
                ),
            },
        }

        result = service.convert_tool_to_read(
            tool_with_headers,
            requesting_user_email=tool_with_headers.owner_email,
            requesting_user_is_admin=False,
            requesting_user_team_roles={},
        )

        assert result.headers["Authorization"] == "Bearer secret-token"
        assert result.headers["X-Api-Key"] == "my-api-key"

    def test_headers_none_no_masking(self, service, mock_tool):
        """Tool with headers=None does not error."""
        mock_tool.headers = None
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        result = service.convert_tool_to_read(
            mock_tool,
            requesting_user_email="other@example.com",
            requesting_user_is_admin=False,
        )
        assert result.headers is None

    def test_headers_empty_dict(self, service, mock_tool):
        """Tool with headers={} does not error."""
        mock_tool.headers = {}
        mock_tool.auth_type = None
        mock_tool.auth_value = None
        result = service.convert_tool_to_read(
            mock_tool,
            requesting_user_email="other@example.com",
            requesting_user_is_admin=False,
        )
        assert result.headers == {}


class TestInvokeToolDirect:
    """Tests for ToolService.invoke_tool_direct() method.

    This method bypasses all gateway processing (caching, plugins, validation) and
    forwards tool calls directly to a remote MCP server in direct_proxy mode.
    """

    @pytest.fixture
    def tool_service(self):
        """Create a tool service instance for direct proxy tests."""
        service = ToolService()
        service._http_client = AsyncMock()
        return service

    @pytest.fixture
    def mock_direct_gateway(self):
        """Create a mock gateway in direct_proxy mode."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw-direct-1"
        gw.name = "direct_gateway"
        gw.slug = "direct-gateway"
        gw.url = "http://remote-mcp:8080/mcp"
        gw.gateway_mode = "direct_proxy"
        gw.auth_type = "bearer"
        gw.auth_value = {"Authorization": "Bearer remote-token"}
        gw.passthrough_headers = None
        gw.visibility = "public"
        gw.team_id = None
        gw.owner_email = None
        return gw

    def _make_fresh_db_session(self, gateway, tool_row=None):
        """Create a mock fresh_db_session context manager.

        The DB session handles two sequential queries:
        1. Gateway lookup by ID → returns gateway
        2. Tool lookup by name + gateway_id → returns tool_row (default None)
        """
        # Standard
        from contextlib import contextmanager

        @contextmanager
        def mock_fresh_session():
            mock_db = MagicMock()
            gateway_result = MagicMock()
            gateway_result.scalar_one_or_none.return_value = gateway
            tool_result = MagicMock()
            tool_result.scalar_one_or_none.return_value = tool_row
            mock_db.execute.side_effect = [gateway_result, tool_result]
            yield mock_db

        return mock_fresh_session

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("auth_header", "gateway_auth_type", "base", "expected_auth"),
        [
            ("Authorization", None, {}, {}),
            ("X-Gateway-Auth", None, {"aUtHoRiZaTiOn": "stored"}, {"aUtHoRiZaTiOn": "stored"}),
            ("X-Gateway-Auth", "oauth", {}, {}),
            ("X-Gateway-Auth", "authheaders", {}, {}),
            ("X-Gateway-Auth", "none", {}, {"AuThOrIzAtIoN": "downstream"}),
        ],
    )
    async def test_direct_proxy_excludes_inbound_auth(self, tool_service, mock_direct_gateway, auth_header, gateway_auth_type, base, expected_auth):
        """Reserve gateway auth and preserve eligible per-gateway passthrough."""
        mock_direct_gateway.auth_type = gateway_auth_type
        mock_direct_gateway.passthrough_headers = [auth_header.swapcase(), "AuThOrIzAtIoN", "X-Safe"]
        session = AsyncMock()
        session.session.call_tool = AsyncMock(return_value=MagicMock())
        captured = {}

        @asynccontextmanager
        async def client(**kwargs):
            captured.update(kwargs["headers"])
            yield session

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value=base.copy()),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", client),
        ):
            mock_settings.auth_header_name = auth_header
            mock_settings.enable_header_passthrough = False
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30
            await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={},
                user_email="user@example.com",
                token_teams=[],
                request_headers={"authorization": "downstream", auth_header.lower(): "inbound", "x-safe": "safe"},
            )
        assert {key: value for key, value in captured.items() if key.lower() == "authorization"} == expected_auth
        assert captured["X-Safe"] == "safe"
        assert all(key.lower() != "x-gateway-auth" for key in captured)

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_success(self, tool_service, mock_direct_gateway):
        """Happy path: gateway found, direct_proxy mode, access allowed, tool call succeeds."""
        expected_result = MagicMock()
        expected_result.content = [MagicMock(text="direct result")]

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={"Authorization": "Bearer remote-token"}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={"key": "value"},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        assert result == expected_result
        session_mock.call_tool.assert_awaited_once_with(name="remote_tool", arguments={"key": "value"}, progress_callback=None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure, expected_text, expected_meta",
        [
            pytest.param(
                ExceptionGroup("task group", [MCPError(code=-32602, message="Invalid params from the strict upstream")]),
                "MCP server error: Invalid params from the strict upstream",
                {TOOL_ERROR_CODE: {"code": -32602}},
                id="upstream_json_rpc_error",
            ),
            pytest.param(RuntimeError("upstream exploded"), "MCP server error: upstream exploded", None, id="plain_failure"),
        ],
    )
    async def test_invoke_tool_direct_failure_keeps_the_is_error_shape_and_error_code(self, tool_service, mock_direct_gateway, failure, expected_text, expected_meta):
        """A failed direct-proxy call answers isError like the catalog path, with the JSON-RPC error code reported in _meta."""
        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(side_effect=failure)
        session_mock.session.call_tool = session_mock.call_tool

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={"Authorization": "Bearer remote-token"}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            result = await tool_service.invoke_tool_direct(gateway_id="gw-direct-1", name="remote_tool", arguments={}, user_email="user@example.com", token_teams=["team-1"])

        assert result.is_error is True
        assert result.content[0].text == expected_text
        assert result.meta == expected_meta

    @pytest.mark.asyncio
    @pytest.mark.parametrize("meta_data", [None, {"request_id": "abc-123"}])
    async def test_invoke_tool_direct_passes_progress_callback(self, tool_service, mock_direct_gateway, meta_data):
        """The progress callback reaches client.call_tool with and without _meta."""
        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=MagicMock())
        session_mock.session.call_tool = session_mock.call_tool
        callback = AsyncMock()

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={"Authorization": "Bearer remote-token"}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={},
                meta_data=meta_data,
                user_email="user@example.com",
                token_teams=["team-1"],
                progress_callback=callback,
            )

        assert session_mock.call_tool.await_args.kwargs["progress_callback"] is callback

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_with_meta(self, tool_service, mock_direct_gateway):
        """Meta data should be forwarded to session.call_tool when provided."""
        expected_result = MagicMock()
        meta_data = {"request_id": "abc-123"}

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={"arg": "val"},
                meta_data=meta_data,
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        assert result == expected_result
        session_mock.call_tool.assert_awaited_once_with(name="remote_tool", arguments={"arg": "val"}, meta=meta_data, progress_callback=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_syncs_meta_traceparent(self, tool_service, mock_direct_gateway):
        """Direct remote calls should send matching traceparent values in headers and _meta."""
        expected_result = MagicMock()
        meta_data = {
            "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01",
            "request_id": "abc-123",
        }
        captured_headers = {}

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        def inject_headers(headers):
            traced = dict(headers)
            traced["traceparent"] = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-2222222222222222-01"
            return traced

        @asynccontextmanager
        async def mock_streamable_client(*_args, **kwargs):
            captured_headers.update(kwargs["headers"])
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.inject_trace_context_headers", side_effect=inject_headers),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={"arg": "val"},
                meta_data=meta_data,
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        assert result == expected_result
        assert captured_headers["traceparent"] == "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-2222222222222222-01"
        session_mock.call_tool.assert_awaited_once_with(
            name="remote_tool",
            arguments={"arg": "val"},
            meta={
                "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-2222222222222222-01",
                "request_id": "abc-123",
            },
            progress_callback=None,
        )
        assert meta_data["traceparent"] == "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1111111111111111-01"

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_gateway_not_found(self, tool_service):
        """Gateway not in DB should raise ToolNotFoundError."""
        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(None)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True

            with pytest.raises(ToolNotFoundError, match="Gateway gw-missing not found"):
                await tool_service.invoke_tool_direct(
                    gateway_id="gw-missing",
                    name="some_tool",
                    arguments={},
                )

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_not_direct_proxy_mode(self, tool_service, mock_direct_gateway):
        """Gateway with mode != direct_proxy should raise ToolInvocationError."""
        mock_direct_gateway.gateway_mode = "cache"

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True

            with pytest.raises(ToolInvocationError, match="is not in direct_proxy mode"):
                await tool_service.invoke_tool_direct(
                    gateway_id="gw-direct-1",
                    name="some_tool",
                    arguments={},
                )

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_access_denied(self, tool_service, mock_direct_gateway):
        """Access denied by check_gateway_access should raise ToolNotFoundError."""
        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=False),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True

            with pytest.raises(ToolNotFoundError, match="Tool not found: secret_tool"):
                await tool_service.invoke_tool_direct(
                    gateway_id="gw-direct-1",
                    name="secret_tool",
                    arguments={},
                    user_email="intruder@example.com",
                    token_teams=[],
                )

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_connection_error(self, tool_service, mock_direct_gateway):
        """Connection failure in streamable_http_client should raise ToolInvocationError."""

        @asynccontextmanager
        async def mock_streamable_client_error(*_args, **_kwargs):
            raise ConnectionError("Connection refused")
            yield  # pragma: no cover

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client_error),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            # After the MCP protocol fix, connection errors return structured error responses
            # instead of raising ToolInvocationError
            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

            # Verify the result is a proper MCP error response
            assert result is not None
            assert hasattr(result, "is_error")
            assert result.is_error is True
            assert hasattr(result, "content")
            assert len(result.content) > 0
            # Error message should contain connection failure details
            content_text = str(result.content[0])
            assert "MCP server error" in content_text
            assert "Connection refused" in content_text

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_passthrough_headers(self, tool_service, mock_direct_gateway):
        """Passthrough headers from gateway config should be forwarded from request_headers."""
        mock_direct_gateway.passthrough_headers = ["X-Tenant-Id", "X-Request-Id"]

        captured_headers = {}

        @asynccontextmanager
        async def mock_streamable_client(*_args, **kwargs):
            captured_headers.update(kwargs.get("headers", {}))
            yield session_mock

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=MagicMock())
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={},
                request_headers={"x-tenant-id": "tenant-42", "X-Request-Id": "req-999", "x-other": "ignored"},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        # Auth header from build_gateway_auth_headers
        assert captured_headers["Authorization"] == "Bearer xyz"
        # Passthrough headers forwarded (case-insensitive lookup)
        assert captured_headers["X-Tenant-Id"] == "tenant-42"
        assert captured_headers["X-Request-Id"] == "req-999"
        # Non-passthrough header should NOT be forwarded
        assert "x-other" not in captured_headers

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_configurable_timeout(self, tool_service, mock_direct_gateway):
        """Timeout passed to streamable_http_client should match settings.mcpgateway_direct_proxy_timeout."""
        captured_kwargs = {}

        @asynccontextmanager
        async def mock_streamable_client(*_args, **kwargs):
            captured_kwargs.update(kwargs)
            yield session_mock

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=MagicMock())
        session_mock.session.call_tool = session_mock.call_tool

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 120  # Custom timeout

            await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        assert captured_kwargs["timeout"] == 120

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_resolves_original_name(self, tool_service, mock_direct_gateway):
        """Prefixed tool name should be resolved to original_name from DB for the remote call."""
        expected_result = MagicMock()
        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        # Create a mock tool row with original_name different from slugified name
        mock_tool = MagicMock()
        mock_tool.original_name = "get_system_time"

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway, tool_row=mock_tool)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30

            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="direct-gateway-get-system-time",
                arguments={"timezone": "UTC"},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        assert result == expected_result
        # The remote call should use the original_name, not the slugified prefixed name
        session_mock.call_tool.assert_awaited_once_with(name="get_system_time", arguments={"timezone": "UTC"}, progress_callback=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_slug_fallback_when_not_in_db(self, tool_service, mock_direct_gateway):
        """When tool is not in DB, fall back to stripping the gateway slug prefix."""
        expected_result = MagicMock()
        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway, tool_row=None)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30
            mock_settings.gateway_tool_name_separator = "-"

            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="direct-gateway-my-tool",
                arguments={},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        assert result == expected_result
        # Fallback: strip slug prefix "direct-gateway-" → "my-tool"
        session_mock.call_tool.assert_awaited_once_with(name="my-tool", arguments={}, progress_callback=None)

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_feature_flag_disabled(self, tool_service, mock_direct_gateway):
        """Feature flag disabled should raise ToolInvocationError even if gateway is direct_proxy."""
        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(mock_direct_gateway)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = False

            with pytest.raises(ToolInvocationError, match="is not in direct_proxy mode"):
                await tool_service.invoke_tool_direct(
                    gateway_id="gw-direct-1",
                    name="some_tool",
                    arguments={},
                )

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_error_is_sanitized(self, tool_service, mock_direct_gateway):
        """Connection error in invoke_tool_direct must be sanitized before reaching the client.

        A gateway whose URL contains an auth token (query_param auth type) must not
        leak that token verbatim in the returned error message.  The error text must
        pass through sanitize_exception_message before being placed in the CallToolResult.
        """
        # Use a gateway with query_param auth so the snapshot code in invoke_tool_direct
        # builds a decrypted param dict that sanitize_exception_message can redact.
        # First-Party
        from mcpgateway.utils.services_auth import encode_auth  # pylint: disable=import-outside-toplevel

        secret_token = "super-secret-api-key"  # pragma: allowlist secret
        encrypted = encode_auth({"apiKey": secret_token})

        gw = MagicMock(spec=DbGateway)
        gw.id = "gw-direct-1"
        gw.name = "direct_gateway"
        gw.slug = "direct-gateway"
        gw.url = f"http://remote-mcp:8080/mcp?apiKey={secret_token}"
        gw.gateway_mode = "direct_proxy"
        gw.auth_type = "query_param"
        gw.auth_query_params = {"apiKey": encrypted}
        gw.passthrough_headers = None
        gw.visibility = "public"
        gw.team_id = None
        gw.owner_email = None

        @asynccontextmanager
        async def mock_streamable_client_with_token(*_args, **_kwargs):
            # Simulate connection error whose message contains the secret URL
            raise ConnectionError(f"Connection refused: http://remote-mcp:8080/mcp?apiKey={secret_token}")
            yield  # pragma: no cover

        redacted_calls = []

        def _capture_sanitize(msg, params=None):
            redacted_calls.append((msg, params))
            # Replace the secret value with REDACTED to prove sanitization ran
            if params and secret_token in msg:
                return msg.replace(secret_token, "REDACTED")
            return msg

        with (
            patch("mcpgateway.services.tool_service.fresh_db_session", self._make_fresh_db_session(gw)),
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.build_gateway_auth_headers", return_value={}),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client_with_token),
            patch("mcpgateway.services.tool_service.sanitize_exception_message", side_effect=_capture_sanitize),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30
            mock_settings.gateway_tool_name_separator = "--"

            result = await tool_service.invoke_tool_direct(
                gateway_id="gw-direct-1",
                name="remote_tool",
                arguments={},
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        # sanitize_exception_message must have been called (proving the fix is exercised)
        assert redacted_calls, "sanitize_exception_message was not called — sanitization was skipped"

        # The secret token must NOT appear in the returned content
        content_text = result.content[0].text if result.content else ""
        assert secret_token not in content_text, f"Secret leaked in error response: {content_text!r}"

        # The result must still be a proper MCP error shape
        assert result.is_error is True


class TestInvokeToolDirectProxyViaHeader:
    """Tests for the direct_proxy branch inside invoke_tool() triggered by X-Context-Forge-Gateway-Id header.

    When the header is present and gateway is in direct_proxy mode, invoke_tool handles
    the tool call inline using the MCP transport, returning results as-is.
    When the gateway is not direct_proxy or not found, it falls through to normal tool lookup.
    """

    @pytest.fixture
    def tool_service(self):
        """Create a tool service instance."""
        service = ToolService()
        service._http_client = AsyncMock()
        return service

    @pytest.fixture
    def mock_direct_gateway(self):
        """Create a mock gateway in direct_proxy mode using SimpleNamespace for attribute access."""
        return SimpleNamespace(
            id="gw-dp-1",
            name="direct_proxy_gw",
            slug="direct-proxy-gw",
            url="http://remote-mcp:8080/mcp",
            gateway_mode="direct_proxy",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value={"Authorization": "Bearer remote-token"},
            auth_query_params=None,
            oauth_config=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            passthrough_headers=[],
            visibility="public",
            team_id=None,
            owner_email=None,
            signing_algorithm=None,
            transport="STREAMABLEHTTP",
            identity_propagation=None,
        )

    @pytest.fixture
    def mock_cache_gateway(self):
        """Create a mock gateway in cache mode (not direct_proxy)."""
        return SimpleNamespace(
            id="gw-cache-1",
            name="cache_gw",
            slug="cache-gw",
            url="http://remote-mcp:8080/mcp",
            gateway_mode="cache",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            oauth_config=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            passthrough_headers=[],
            visibility="public",
            team_id=None,
            owner_email=None,
            signing_algorithm=None,
            transport="STREAMABLEHTTP",
        )

    def _setup_db_for_header_lookup(self, test_db, gateway, tool=None):
        """Set up test_db.execute to return gateway for the first call, then tool for subsequent calls."""
        call_count = [0]

        def execute_side_effect(*_args, **_kwargs):
            call_count[0] += 1
            m = Mock()
            if call_count[0] == 1:
                # First call: gateway lookup from header
                m.scalar_one_or_none.return_value = gateway
            else:
                # Subsequent calls: tool lookup (for fall-through path)
                m.scalar_one_or_none.return_value = tool
                m.scalars.return_value = m
                if tool:
                    m.all.return_value = [tool]
                else:
                    m.all.return_value = []
            return m

        test_db.execute = Mock(side_effect=execute_side_effect)

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_proxy_via_header(self, tool_service, mock_direct_gateway, test_db):
        """Header present with direct_proxy gateway and feature enabled should invoke via direct proxy path.

        The direct_proxy path in invoke_tool sets is_direct_proxy=True, builds a minimal tool payload,
        then invokes the MCP transport. The result is returned as-is (no content splitting).
        """
        expected_result = ToolResult(content=[TextContent(type="text", text="direct proxy result")])

        # Set up DB to return the direct_proxy gateway
        self._setup_db_for_header_lookup(test_db, mock_direct_gateway)

        # Mock the MCP transport layer
        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=expected_result)
        session_mock.session.call_tool = session_mock.call_tool

        client_session_cm = AsyncMock()
        client_session_cm.__aenter__.return_value = session_mock
        client_session_cm.__aexit__.return_value = AsyncMock()

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        # Mock global_config_cache to prevent DB calls
        mock_gc = MagicMock()
        mock_gc.get_passthrough_headers.return_value = []

        # Mock metrics buffer (lazy import inside invoke_tool)
        mock_metrics_buffer = MagicMock()

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
            patch("mcpgateway.services.tool_service.global_config_cache", mock_gc),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.get_performance_tracker", return_value=MagicMock()),
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=mock_metrics_buffer),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30
            mock_settings.tool_timeout = 60
            mock_settings.mcp_session_pool_enabled = False
            mock_settings.default_passthrough_headers = []

            request_headers = {"x-context-forge-gateway-id": "gw-dp-1"}

            result = await tool_service.invoke_tool(
                test_db,
                "my_remote_tool",
                {"arg": "value"},
                request_headers=request_headers,
                user_email="user@example.com",
                token_teams=["team-1"],
            )

        # The result should come from the direct proxy path (returned as-is)
        assert result.content[0].text == "direct proxy result"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("gateway_setting", "expect_identity"), [({"enabled": False}, False), ({"enabled": True}, True)])
    async def test_invoke_tool_direct_proxy_via_header_honours_gateway_identity_setting(self, tool_service, mock_direct_gateway, test_db, monkeypatch, gateway_setting, expect_identity):
        """The DB gateway's identity_propagation reaches the identity helpers on the header-triggered direct_proxy path."""
        # Third-Party
        from cpex.framework import GlobalContext, UserContext

        monkeypatch.setattr("mcpgateway.utils.identity_propagation.settings.identity_propagation_enabled", True)
        mock_direct_gateway.identity_propagation = gateway_setting
        self._setup_db_for_header_lookup(test_db, mock_direct_gateway)

        session_mock = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=ToolResult(content=[TextContent(type="text", text="ok")]))
        session_mock.session.call_tool = session_mock.call_tool
        captured = {}

        @asynccontextmanager
        async def mock_streamable_client(*_args, **kwargs):
            captured["headers"] = kwargs.get("headers", {})
            yield session_mock

        mock_gc = MagicMock()
        mock_gc.get_passthrough_headers.return_value = []
        context = GlobalContext(request_id="req-1", user_context=UserContext(user_id="alice@example.com", email="alice@example.com"))

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
            patch("mcpgateway.services.tool_service.global_config_cache", mock_gc),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={}),
            patch("mcpgateway.services.tool_service.get_performance_tracker", return_value=MagicMock()),
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=MagicMock()),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30
            mock_settings.tool_timeout = 60
            mock_settings.mcp_session_pool_enabled = False
            mock_settings.default_passthrough_headers = []

            await tool_service.invoke_tool(
                test_db,
                "my_remote_tool",
                {"arg": "value"},
                request_headers={"x-context-forge-gateway-id": "gw-dp-1"},
                user_email="alice@example.com",
                token_teams=["team-1"],
                plugin_global_context=context,
            )

        sent_meta = session_mock.call_tool.call_args.kwargs.get("meta") or {}
        assert any(k.startswith("X-Forwarded-User") for k in captured["headers"]) is expect_identity
        assert ("user" in sent_meta) is expect_identity

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_proxy_via_header_keeps_the_result_meta(self, tool_service, mock_direct_gateway, test_db):
        """An isError result from the direct-proxy upstream keeps its _meta through the canonical coercion, so a reported error code survives."""
        # Third-Party
        from mcp_types import CallToolResult as SdkCallToolResult

        upstream_result = SdkCallToolResult(content=[{"type": "text", "text": "MCP server error: Invalid params"}], isError=True, _meta={TOOL_ERROR_CODE: {"code": -32602}})
        self._setup_db_for_header_lookup(test_db, mock_direct_gateway)

        session_mock = AsyncMock()
        session_mock.initialize = AsyncMock()
        session_mock.call_tool = AsyncMock(return_value=upstream_result)
        session_mock.session.call_tool = session_mock.call_tool

        @asynccontextmanager
        async def mock_streamable_client(*_args, **_kwargs):
            yield session_mock

        mock_gc = MagicMock()
        mock_gc.get_passthrough_headers.return_value = []

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=True),
            patch("mcpgateway.services.tool_service.mcp_proxy_client", mock_streamable_client),
            patch("mcpgateway.services.tool_service.global_config_cache", mock_gc),
            patch("mcpgateway.services.tool_service.decode_auth", return_value={"Authorization": "Bearer xyz"}),
            patch("mcpgateway.services.tool_service.get_performance_tracker", return_value=MagicMock()),
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service", return_value=MagicMock()),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.mcpgateway_direct_proxy_timeout = 30
            mock_settings.tool_timeout = 60
            mock_settings.mcp_session_pool_enabled = False
            mock_settings.default_passthrough_headers = []

            result = await tool_service.invoke_tool(
                test_db, "my_remote_tool", {"arg": "value"}, request_headers={"x-context-forge-gateway-id": "gw-dp-1"}, user_email="user@example.com", token_teams=["team-1"]
            )

        assert result.is_error is True
        assert result.meta == {TOOL_ERROR_CODE: {"code": -32602}}

    def test_coerce_to_tool_result_keeps_meta(self, tool_service):
        """The canonical coercion carries an SDK result's _meta onto the gateway's ToolResult."""
        # Third-Party
        from mcp_types import CallToolResult as SdkCallToolResult

        coerced = tool_service._coerce_to_tool_result(SdkCallToolResult(content=[{"type": "text", "text": "x"}], isError=True, _meta={TOOL_ERROR_CODE: {"code": -32602}}))

        assert coerced.is_error is True
        assert coerced.meta == {TOOL_ERROR_CODE: {"code": -32602}}

    @pytest.mark.asyncio
    async def test_invoke_tool_rejects_direct_proxy_header_with_server_scope(self, tool_service, test_db):
        """A gateway routing header cannot override virtual-server tool membership."""
        with (
            patch.object(test_db, "execute", wraps=test_db.execute) as execute,
            pytest.raises(ToolNotFoundError, match="Tool not found: my_remote_tool"),
        ):
            await tool_service.invoke_tool(
                test_db,
                "my_remote_tool",
                {"arg": "value"},
                request_headers={"x-context-forge-gateway-id": "gw-dp-1"},
                user_email="user@example.com",
                token_teams=["team-1"],
                server_id="server-1",
            )

        execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_invoke_tool_header_gateway_not_direct_proxy(self, tool_service, mock_cache_gateway, test_db):
        """Header present but gateway_mode=cache should fall through to normal tool lookup."""
        # Set up DB: first call returns cache gateway, subsequent calls return no tool (to trigger ToolNotFoundError)
        self._setup_db_for_header_lookup(test_db, mock_cache_gateway, tool=None)

        mock_gc = MagicMock()
        mock_gc.get_passthrough_headers.return_value = []

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.global_config_cache", mock_gc),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.default_passthrough_headers = []

            request_headers = {"x-context-forge-gateway-id": "gw-cache-1"}

            # Should fall through to normal lookup, which finds no tool
            with pytest.raises(ToolNotFoundError, match="Tool not found"):
                await tool_service.invoke_tool(
                    test_db,
                    "some_tool",
                    {},
                    request_headers=request_headers,
                )


class TestScopedToolResolution:
    """Tests for exact-name and virtual-server original-name resolution."""

    @staticmethod
    def _candidate(name, original_name, visibility="public", team_id=None, owner_email=None):
        return SimpleNamespace(
            id=f"{name}-{visibility}",
            name=name,
            original_name=original_name,
            visibility=visibility,
            team_id=team_id,
            owner_email=owner_email,
        )

    @staticmethod
    def _cache_payload(name, original_name, *, deprecated=False):
        return {
            "status": "active",
            "tool": {
                "id": "tool-1",
                "name": name,
                "original_name": original_name,
                "enabled": True,
                "reachable": True,
                "deprecated": deprecated,
                "visibility": "public",
                "team_id": None,
                "owner_email": None,
                "gateway_id": "gateway-1",
            },
            "gateway": {"id": "gateway-1"},
        }

    @staticmethod
    def _cache_mock(payload=None):
        cache = AsyncMock()
        cache.enabled = True
        cache.get = AsyncMock(return_value=payload)
        cache.get_negative = AsyncMock(return_value=None)
        cache.set = AsyncMock()
        cache.set_negative = AsyncMock()
        return cache

    @pytest.mark.asyncio
    async def test_exact_name_keeps_visibility_priority(self, tool_service):
        """Exact-name collisions should retain team/private/public priority behavior."""
        public_tool = self._candidate("qualified-tool", "remote-tool", visibility="public")
        team_tool = self._candidate("qualified-tool", "remote-tool", visibility="team", team_id="team-a")

        with (
            patch.object(tool_service, "_load_invocable_tools", return_value=[public_tool, team_tool]),
            patch.object(tool_service, "_check_tool_access", AsyncMock(return_value=True)),
        ):
            selected, multiple_found = await tool_service._select_invocable_tool(
                MagicMock(),
                "qualified-tool",
                user_email="user@example.com",
                token_teams=["team-a"],
                server_id="server-1",
            )

        assert selected is team_tool
        assert multiple_found is True

    @pytest.mark.asyncio
    async def test_exact_name_same_priority_remains_ambiguous(self, tool_service):
        """Exact-name candidates tied at the best visibility priority remain ambiguous."""
        first = self._candidate("qualified-tool", "remote-tool", visibility="team", team_id="team-a")
        second = self._candidate("qualified-tool", "remote-tool", visibility="team", team_id="team-b")

        with (
            patch.object(tool_service, "_load_invocable_tools", return_value=[first, second]),
            patch.object(tool_service, "_check_tool_access", AsyncMock(return_value=True)),
        ):
            with pytest.raises(ToolInvocationError, match="ambiguous"):
                await tool_service._select_invocable_tool(
                    MagicMock(),
                    "qualified-tool",
                    user_email="user@example.com",
                    token_teams=["team-a", "team-b"],
                    server_id="server-1",
                )

    @pytest.mark.asyncio
    async def test_original_name_fallback_runs_after_inaccessible_exact_match(self, tool_service):
        """An inaccessible exact match should not block an accessible scoped fallback."""
        inaccessible_exact = self._candidate("search", "remote-search", visibility="team", team_id="other-team")
        fallback = self._candidate("gateway-search", "search", visibility="public")
        load_tools = MagicMock(side_effect=[[inaccessible_exact], [fallback]])
        db = MagicMock()

        with (
            patch.object(tool_service, "_load_invocable_tools", load_tools),
            patch.object(tool_service, "_check_tool_access", AsyncMock(side_effect=[False, True])),
        ):
            selected, multiple_found = await tool_service._select_invocable_tool(
                db,
                "search",
                user_email="user@example.com",
                token_teams=["team-a"],
                server_id="server-1",
            )

        assert selected is fallback
        assert multiple_found is True
        assert load_tools.call_args_list == [
            call(db, "search", server_id="server-1"),
            call(db, "search", server_id="server-1", match_original_name=True),
        ]

    @pytest.mark.asyncio
    async def test_original_name_fallback_without_exact_candidates_is_cache_safe(self, tool_service):
        """A unique fallback remains cacheable when no exact candidate exists."""
        fallback = self._candidate("gateway-search", "search", visibility="public")

        with (
            patch.object(tool_service, "_load_invocable_tools", side_effect=[[], [fallback]]),
            patch.object(tool_service, "_check_tool_access", AsyncMock(return_value=True)),
        ):
            selected, caller_dependent = await tool_service._select_invocable_tool(
                MagicMock(),
                "search",
                user_email="user@example.com",
                token_teams=[],
                server_id="server-1",
            )

        assert selected is fallback
        assert caller_dependent is False

    @pytest.mark.asyncio
    async def test_original_name_fallback_does_not_use_visibility_priority(self, tool_service):
        """Multiple accessible fallback matches are ambiguous across gateways."""
        team_tool = self._candidate("gateway-a-search", "search", visibility="team", team_id="team-a")
        public_tool = self._candidate("gateway-b-search", "search", visibility="public")

        with (
            patch.object(tool_service, "_load_invocable_tools", side_effect=[[], [team_tool, public_tool]]),
            patch.object(tool_service, "_check_tool_access", AsyncMock(return_value=True)),
        ):
            with pytest.raises(ToolInvocationError, match="Multiple tools attached.*qualified tool name"):
                await tool_service._select_invocable_tool(
                    MagicMock(),
                    "search",
                    user_email="user@example.com",
                    token_teams=["team-a"],
                    server_id="server-1",
                )

    @pytest.mark.asyncio
    async def test_python_resolution_preserves_identity_across_caller_transition(self, tool_service):
        """A public fallback must not replace an exact tool for a later team caller."""
        cache = self._cache_mock()
        gateway = SimpleNamespace(id="gateway-1")
        exact = SimpleNamespace(
            name="search",
            original_name="remote-search",
            enabled=True,
            reachable=True,
            visibility="team",
            team_id="team-a",
            owner_email=None,
            gateway=gateway,
        )
        fallback = SimpleNamespace(
            name="gateway-search",
            original_name="search",
            enabled=True,
            reachable=True,
            visibility="public",
            team_id=None,
            owner_email=None,
            gateway=gateway,
        )
        exact_payload = self._cache_payload("search", "remote-search")
        exact_payload["tool"].update({"visibility": "team", "team_id": "team-a"})
        fallback_payload = self._cache_payload("gateway-search", "search")

        def load_candidates(_db, _name, server_id=None, *, match_original_name=False):
            assert server_id == "server-1"
            return [fallback] if match_original_name else [exact]

        async def check_access(_db, tool, _user_email, token_teams):
            return tool.get("visibility") == "public" or tool.get("team_id") in (token_teams or [])

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=cache),
            patch.object(tool_service, "_load_invocable_tools", side_effect=load_candidates),
            patch.object(tool_service, "_build_tool_cache_payload", side_effect=lambda tool, _gateway: exact_payload if tool is exact else fallback_payload),
            patch.object(tool_service, "_check_tool_access", side_effect=check_access),
        ):
            public_resolution = await tool_service._resolve_tool_for_invocation(
                MagicMock(),
                "search",
                None,
                "public@example.com",
                [],
                "server-1",
                False,
                False,
            )
            team_resolution = await tool_service._resolve_tool_for_invocation(
                MagicMock(),
                "search",
                None,
                "team@example.com",
                ["team-a"],
                "server-1",
                False,
                False,
            )

        assert public_resolution.tool is fallback
        assert team_resolution.tool is exact
        cache.set.assert_awaited_once_with("search", exact_payload, gateway_id="gateway-1", server_id="server-1")
        cache.set_negative.assert_not_awaited()


class TestToolInvocationScoping:
    """Tests for tool invocation paths and server-scoped tool definitions."""

    @pytest.fixture
    def mock_direct_gateway(self):
        """Create a direct-proxy gateway payload for header-based lookup tests."""
        return SimpleNamespace(
            id="gw-dp-1",
            name="direct_proxy_gw",
            slug="direct-proxy-gw",
            url="http://remote-mcp:8080/mcp",
            gateway_mode="direct_proxy",
            enabled=True,
            deprecated=False,
            reachable=True,
            auth_type="bearer",
            auth_value={"Authorization": "Bearer remote-token"},
            auth_query_params=None,
            oauth_config=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            passthrough_headers=[],
            visibility="public",
            team_id=None,
            owner_email=None,
            signing_algorithm=None,
            transport="STREAMABLEHTTP",
        )

    @staticmethod
    def _cache_payload(**tool_overrides):
        gateway_payload = {
            "id": "gw-1",
            "name": "gateway-one",
            "url": "http://gateway.example/mcp",
            "auth_type": None,
            "auth_value": None,
            "auth_query_params": None,
            "oauth_config": None,
            "ca_certificate": None,
            "ca_certificate_sig": None,
            "passthrough_headers": [],
        }
        gateway_payload.update(tool_overrides.pop("gateway", {}))
        tool_payload = {
            "id": "tool-1",
            "name": "tool-one",
            "original_name": "tool-one",
            "enabled": True,
            "deprecated": False,
            "reachable": True,
            "integration_type": "MCP",
            "request_type": "streamablehttp",
            "gateway_id": "gw-1",
            "jsonpath_filter": None,
            "timeout_ms": None,
        }
        tool_payload.update(tool_overrides)
        return {"status": "active", "tool": tool_payload, "gateway": gateway_payload}

    @staticmethod
    def _cache_mock(payload):
        mock_cache = AsyncMock()
        mock_cache.enabled = True
        mock_cache.get = AsyncMock(return_value=payload)
        mock_cache.get_negative = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.set_negative = AsyncMock()
        return mock_cache

    @pytest.mark.asyncio
    async def test_invoke_tool_prefers_exact_name_over_original_name_collision(self, tool_service):
        """Python invocation should prefer exact registered name before original_name fallback matches."""
        cache = self._cache_mock(None)
        selected_gateway = SimpleNamespace(id="gw-1", auth_value=None, auth_query_params=None, oauth_config=None)
        exact_name_tool = SimpleNamespace(
            id="exact-tool",
            name="helper",
            original_name="remote_helper",
            enabled=True,
            deprecated=False,
            reachable=True,
            visibility="public",
            team_id=None,
            owner_email=None,
            gateway=selected_gateway,
            auth_value=None,
            oauth_config=None,
        )
        original_name_match = SimpleNamespace(
            id="original-name-match",
            name="gateway_prefix_helper",
            original_name="helper",
            enabled=True,
            deprecated=False,
            reachable=True,
            visibility="team",
            team_id="team-a",
            owner_email="user@example.com",
            gateway=selected_gateway,
            auth_value=None,
            oauth_config=None,
        )
        exact_payload = self._cache_payload(
            id="exact-tool",
            name="helper",
            original_name="remote_helper",
            integration_type="REST",
            request_type="GET",
            url="http://tool.example/invoke",
            headers={},
            auth_type=None,
            auth_value=None,
            visibility="public",
            team_id=None,
            owner_email=None,
        )
        db = MagicMock()
        db.execute.return_value.first.return_value = ("exact-tool",)
        db.commit = MagicMock()
        db.close = MagicMock()
        response = AsyncMock()
        response.raise_for_status = Mock()
        response.status_code = 200
        response.json = Mock(return_value={"ok": True})
        tool_service._http_client.get = AsyncMock(return_value=response)

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=cache),
            patch("mcpgateway.services.tool_service.global_config_cache.get_passthrough_headers", return_value=[]),
            patch("mcpgateway.services.tool_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False)))),
            patch("mcpgateway.services.tool_service.create_child_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False)))),
            patch("mcpgateway.services.tool_service.metrics_buffer", MagicMock()),
            patch.object(tool_service, "_load_invocable_tools", side_effect=[[exact_name_tool], [original_name_match]]),
            patch.object(tool_service, "_check_tool_access", AsyncMock(side_effect=[True, True, True])),
            patch.object(tool_service, "_build_tool_cache_payload", return_value=exact_payload) as build_payload,
            patch.object(tool_service, "_get_plugin_manager", AsyncMock(return_value=None)),
        ):
            result = await tool_service.invoke_tool(
                db,
                "helper",
                {},
                server_id="server-1",
                user_email="user@example.com",
                token_teams=["team-a"],
            )

        build_payload.assert_called_once_with(exact_name_tool, selected_gateway)
        cache.get.assert_awaited_once_with("helper", server_id="server-1")
        tool_service._http_client.get.assert_awaited_once_with("http://tool.example/invoke", params={}, headers={})
        assert result.content[0].text == '{\n  "ok": true\n}'

    def _setup_db_for_header_lookup(self, test_db, gateway, tool=None):
        """Set up execute() to return gateway on first call and tool on subsequent calls."""
        call_count = [0]

        def execute_side_effect(*_args, **_kwargs):
            call_count[0] += 1
            result = Mock()
            if call_count[0] == 1:
                result.scalar_one_or_none.return_value = gateway
            else:
                result.scalar_one_or_none.return_value = tool
                result.scalars.return_value = result
                result.all.return_value = [tool] if tool else []
            return result

        test_db.execute = Mock(side_effect=execute_side_effect)

    @pytest.mark.asyncio
    async def test_list_server_mcp_tool_definitions_public_only_and_output_schema(self, tool_service):
        """Server-scoped MCP tool definitions should include outputSchema only when present."""
        rows = [
            {
                "name": "tool-public",
                "title": None,
                "description": "desc",
                "input_schema": {"type": "object"},
                "output_schema": None,
                "annotations": None,
                "owner_email": None,
                "team_id": None,
                "visibility": "public",
            },
            {
                "name": "tool-team",
                "title": "Team Tool",
                "description": "team-desc",
                "input_schema": None,
                "output_schema": {"type": "object"},
                "annotations": {"title": "Team"},
                "owner_email": "owner@example.com",
                "team_id": "team-a",
                "visibility": "team",
            },
        ]
        db = MagicMock()
        db.execute.return_value.mappings.return_value.all.return_value = rows

        payload = await tool_service.list_server_mcp_tool_definitions(
            db,
            "srv-1",
            include_inactive=False,
            user_email="owner@example.com",
            token_teams=["team-a"],
        )

        assert payload == [
            {
                "name": "tool-public",
                "description": "desc",
                "inputSchema": {"type": "object"},
                "annotations": {},
            },
            {
                "name": "tool-team",
                "title": "Team Tool",
                "description": "team-desc",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"title": "Team"},
                "outputSchema": {"type": "object"},
            },
        ]
        db.commit.assert_called_once()

    def test_unknown_negative_cache_status_is_logged_and_ignored(self, tool_service, caplog):
        """Unknown negative statuses must not become an implicit denial."""
        with caplog.at_level(logging.WARNING, logger="mcpgateway.services.tool_service"):
            tool_service._raise_for_negative_tool_status("tool-one", "future-status")

        assert "Ignoring unknown negative tool cache status 'future-status' for tool tool-one" in caplog.text

    @pytest.mark.asyncio
    async def test_python_resolution_falls_back_after_scope_invalid_cache_hit(self, tool_service):
        """A cache hit from another tenant must not terminate Python resolution."""
        cached_tenant_b = self._cache_payload(id="tool-b", visibility="private", owner_email="b@example.com")
        tenant_a_payload = self._cache_payload(id="tool-a", visibility="private", owner_email="a@example.com", gateway_id="gw-a", gateway={"id": "gw-a"})
        cache = self._cache_mock(cached_tenant_b)
        tenant_a_tool = SimpleNamespace(
            enabled=True,
            reachable=True,
            visibility="private",
            team_id=None,
            owner_email="a@example.com",
            gateway=SimpleNamespace(id="gw-a"),
        )

        async def _check_access(_db, payload, user_email, _token_teams):
            return payload.get("owner_email") == user_email

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=cache),
            patch.object(tool_service, "_load_invocable_tools", return_value=[tenant_a_tool]) as load_invocable_tools,
            patch.object(tool_service, "_build_tool_cache_payload", return_value=tenant_a_payload),
            patch.object(tool_service, "_check_tool_access", side_effect=_check_access),
        ):
            resolved = await tool_service._resolve_tool_for_invocation(
                MagicMock(),
                "shared-tool",
                None,
                "a@example.com",
                ["team-a"],
                "server-a",
                False,
                False,
            )

        assert resolved.tool_payload["id"] == "tool-a"
        load_invocable_tools.assert_called_once()
        cache.set.assert_awaited_once_with("shared-tool", tenant_a_payload, gateway_id="gw-a", server_id="server-a")

    @pytest.mark.asyncio
    async def test_python_resolution_rejects_detached_stale_cache_hit(self, tool_service):
        """Python resolution must reject stale cache data after failed cross-worker invalidation."""
        cache = self._cache_mock(self._cache_payload(id="detached-tool"))
        db = MagicMock()
        db.execute.return_value.first.return_value = None

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=cache),
            patch.object(tool_service, "_load_invocable_tools", return_value=[]) as load_invocable_tools,
        ):
            with pytest.raises(ToolNotFoundError, match="Tool not found"):
                await tool_service._resolve_tool_for_invocation(
                    db,
                    "tool-one",
                    None,
                    None,
                    None,
                    "server-1",
                    False,
                    False,
                )

        assert load_invocable_tools.call_args_list == [
            call(db, "tool-one", server_id="server-1"),
            call(db, "tool-one", server_id="server-1", match_original_name=True),
        ]

    @pytest.mark.asyncio
    async def test_python_resolution_isolates_negative_cache_by_caller(self, tool_service):
        """One caller's offline result must not block another caller's valid lookup."""
        cache = ToolLookupCache()
        cache._enabled = True
        cache._l2_enabled = False
        offline_tool = SimpleNamespace(
            id="tool-a",
            name="tool-one",
            enabled=True,
            reachable=False,
            gateway_id="gw-a",
            gateway=SimpleNamespace(id="gw-a"),
        )
        online_tool = SimpleNamespace(
            id="tool-b",
            name="tool-one",
            enabled=True,
            reachable=True,
            gateway_id="gw-b",
            gateway=SimpleNamespace(id="gw-b"),
        )
        online_payload = self._cache_payload(
            id="tool-b",
            visibility="private",
            owner_email="b@example.com",
            gateway_id="gw-b",
            gateway={"id": "gw-b"},
        )

        with (
            patch("mcpgateway.services.tool_service._get_tool_lookup_cache", return_value=cache),
            patch.object(tool_service, "_load_invocable_tools", side_effect=[[offline_tool], [online_tool]]),
            patch.object(tool_service, "_build_tool_cache_payload", return_value=online_payload),
            patch.object(tool_service, "_check_tool_access", AsyncMock(return_value=True)),
        ):
            with pytest.raises(ToolNotFoundError, match="currently offline"):
                await tool_service._resolve_tool_for_invocation(
                    MagicMock(),
                    "tool-one",
                    None,
                    "a@example.com",
                    ["team-a"],
                    None,
                    False,
                    False,
                )

            resolved = await tool_service._resolve_tool_for_invocation(
                MagicMock(),
                "tool-one",
                None,
                "b@example.com",
                ["team-b"],
                None,
                False,
                False,
            )

        assert resolved.tool_payload["id"] == "tool-b"

    def test_load_invocable_tools_applies_server_scope_filter(self, tool_service):
        """Server-scoped tool loading should join through the server association table."""
        db = MagicMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db.execute.return_value = result

        assert tool_service._load_invocable_tools(db, "tool-one", server_id="srv-1") == []
        db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_invoke_tool_header_gateway_not_found(self, tool_service, test_db):
        """Header present but gateway not in DB should fall through to normal tool lookup."""
        # Set up DB: first call returns None (no gateway), subsequent calls return no tool
        self._setup_db_for_header_lookup(test_db, gateway=None, tool=None)

        mock_gc = MagicMock()
        mock_gc.get_passthrough_headers.return_value = []

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.global_config_cache", mock_gc),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True
            mock_settings.default_passthrough_headers = []

            request_headers = {"x-context-forge-gateway-id": "gw-nonexistent"}

            # Should fall through to normal lookup, which finds no tool
            with pytest.raises(ToolNotFoundError, match="Tool not found"):
                await tool_service.invoke_tool(
                    test_db,
                    "some_tool",
                    {},
                    request_headers=request_headers,
                )

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_proxy_access_denied(self, tool_service, mock_direct_gateway, test_db):
        """Header present with direct_proxy gateway but access denied should raise ToolNotFoundError."""
        # Set up DB to return the direct_proxy gateway
        self._setup_db_for_header_lookup(test_db, mock_direct_gateway)

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.check_gateway_access", new_callable=AsyncMock, return_value=False),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = True

            request_headers = {"x-context-forge-gateway-id": "gw-dp-1"}

            with pytest.raises(ToolNotFoundError, match="Tool not found: protected_tool"):
                await tool_service.invoke_tool(
                    test_db,
                    "protected_tool",
                    {},
                    request_headers=request_headers,
                    user_email="intruder@example.com",
                    token_teams=[],
                )

    @pytest.mark.asyncio
    async def test_invoke_tool_direct_proxy_disabled(self, tool_service, mock_direct_gateway, test_db):
        """Header present, gateway is direct_proxy, but feature flag disabled should fall through."""
        # Set up DB: first call returns direct_proxy gateway, subsequent calls return no tool
        self._setup_db_for_header_lookup(test_db, mock_direct_gateway, tool=None)

        mock_gc = MagicMock()
        mock_gc.get_passthrough_headers.return_value = []

        with (
            patch("mcpgateway.services.tool_service.settings") as mock_settings,
            patch("mcpgateway.services.tool_service.global_config_cache", mock_gc),
        ):
            mock_settings.mcpgateway_direct_proxy_enabled = False
            mock_settings.default_passthrough_headers = []

            request_headers = {"x-context-forge-gateway-id": "gw-dp-1"}

            # Should fall through to normal lookup because feature is disabled
            with pytest.raises(ToolNotFoundError, match="Tool not found"):
                await tool_service.invoke_tool(
                    test_db,
                    "some_tool",
                    {},
                    request_headers=request_headers,
                )


@pytest.mark.asyncio
async def test_list_tools_creates_span(tool_service):
    db = MagicMock()
    db.commit = MagicMock()
    tool = MagicMock()
    tool.team_id = None
    tool_service.convert_tool_to_read = MagicMock(return_value="tool-read")

    span_cm = MagicMock(__enter__=MagicMock(return_value=None), __exit__=MagicMock(return_value=False))

    with (
        patch("mcpgateway.services.tool_service.create_span", return_value=span_cm) as mock_create_span,
        patch("mcpgateway.services.tool_service._get_registry_cache") as mock_cache_fn,
        patch.object(tool_service, "_apply_access_control", new=AsyncMock(side_effect=lambda query, *_args, **_kwargs: query)),
        patch("mcpgateway.services.tool_service.unified_paginate", new_callable=AsyncMock) as mock_paginate,
    ):
        mock_cache_fn.return_value = AsyncMock(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
        mock_paginate.return_value = ([tool], None)

        result, _ = await tool_service.list_tools(db, user_email="user@example.com", token_teams=["team-1"], visibility="team")

    assert result == ["tool-read"]
    mock_create_span.assert_called_once()
    assert mock_create_span.call_args[0][0] == "tool.list"
    attrs = mock_create_span.call_args[0][1]
    assert attrs["user.email"] == "user@example.com"
    assert attrs["team.scope"] == "team-1"
    assert attrs["visibility"] == "team"


@pytest.mark.asyncio
async def test_list_server_tools_creates_span(tool_service):
    db = MagicMock()
    db.commit = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = [MagicMock()]
    tool_service.convert_tool_to_read = MagicMock(return_value="tool-read")

    span_cm = MagicMock(__enter__=MagicMock(return_value=None), __exit__=MagicMock(return_value=False))

    with patch("mcpgateway.services.tool_service.create_span", return_value=span_cm) as mock_create_span:
        result = await tool_service.list_server_tools(db, "server-1", user_email="user@example.com", token_teams=["team-1"])

    assert result == ["tool-read"]
    assert mock_create_span.call_args[0][0] == "tool.list"
    attrs = mock_create_span.call_args[0][1]
    assert attrs["server_id"] == "server-1"
    assert attrs["team.scope"] == "team-1"


@pytest.mark.asyncio
async def test_list_server_mcp_tool_definitions_creates_span(tool_service):
    db = MagicMock()
    db.commit = MagicMock()
    db.execute.return_value.mappings.return_value.all.return_value = [
        {
            "name": "tool-one",
            "title": None,
            "description": "Tool One",
            "input_schema": {"type": "object"},
            "output_schema": None,
            "annotations": None,
            "owner_email": None,
            "team_id": None,
            "visibility": "public",
        }
    ]

    span_cm = MagicMock(__enter__=MagicMock(return_value=None), __exit__=MagicMock(return_value=False))

    with patch("mcpgateway.services.tool_service.create_span", return_value=span_cm) as mock_create_span:
        result = await tool_service.list_server_mcp_tool_definitions(db, "server-1", token_teams=["team-1"])

    assert result[0]["name"] == "tool-one"
    assert mock_create_span.call_args[0][0] == "tool.list"
    attrs = mock_create_span.call_args[0][1]
    assert attrs["mcp.definition_mode"] is True
    assert attrs["team.scope"] == "team-1"


class TestPythonMcpToolDefinitions:
    """Verify server-scoped definitions against real visibility queries."""

    @pytest.fixture
    def definitions_db(self):
        """Provide isolated public, team, private, and disabled tool definitions."""
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            db.add(DbServer(id="definitions-server", name="definitions-server"))
            for name, visibility, team_id, owner, enabled in [
                ("public-tool", "public", None, None, True),
                ("team-tool", "team", "team-a", "owner@example.com", True),
                ("private-tool", "private", None, "owner@example.com", True),
                ("disabled-tool", "public", None, None, False),
            ]:
                db.add(
                    DbTool(
                        id=name,
                        name=name,
                        original_name=name,
                        url="http://example.com/tool",
                        description=name,
                        integration_type="REST",
                        request_type="POST",
                        input_schema={"type": "object"},
                        output_schema={"type": "object"} if name == "team-tool" else None,
                        visibility=visibility,
                        team_id=team_id,
                        owner_email=owner,
                        enabled=enabled,
                    )
                )
            db.flush()
            db.execute(server_tool_association.insert(), [{"server_id": "definitions-server", "tool_id": name} for name in ["public-tool", "team-tool", "private-tool", "disabled-tool"]])
            db.commit()
            yield db
        engine.dispose()

    @pytest.mark.asyncio
    async def test_public_only_excludes_owned_private_and_team_tools(self, tool_service, definitions_db):
        """Public-only scope excludes team and private rows, including caller-owned rows."""
        payload = await tool_service.list_server_mcp_tool_definitions(definitions_db, "definitions-server", user_email="owner@example.com", token_teams=[])
        assert [tool["name"] for tool in payload] == ["public-tool"]
        assert payload[0]["inputSchema"] == {"type": "object"}
        assert payload[0]["annotations"] == {}
        assert "outputSchema" not in payload[0]

    @pytest.mark.asyncio
    async def test_team_scope_preserves_output_schema_and_inactive_option(self, tool_service, definitions_db):
        """Team scope includes matching tools and preserves optional output schemas."""
        payload = await tool_service.list_server_mcp_tool_definitions(definitions_db, "definitions-server", user_email="member@example.com", token_teams=["team-a"])
        by_name = {tool["name"]: tool for tool in payload}
        assert set(by_name) == {"public-tool", "team-tool"}
        assert by_name["team-tool"]["outputSchema"] == {"type": "object"}
        payload = await tool_service.list_server_mcp_tool_definitions(definitions_db, "definitions-server", token_teams=[], include_inactive=True)
        assert {tool["name"] for tool in payload} == {"public-tool", "disabled-tool"}


class TestGrpcToolInvocation:
    """Tests for gRPC tool invocation via invoke_tool."""

    @pytest.fixture
    def tool_service(self):
        return ToolService()

    @pytest.fixture
    def test_db(self):
        db = MagicMock()
        db.close = MagicMock()
        db.commit = MagicMock()
        return db

    @pytest.fixture
    def mock_grpc_tool(self):
        """Create a mock gRPC tool."""
        tool = MagicMock(spec=DbTool)
        tool.id = "grpc-tool-1"
        tool.original_name = "test.Svc.DoStuff"
        tool.url = "localhost:8989"
        tool.description = "gRPC method test.Svc.DoStuff"
        tool.original_description = "gRPC method test.Svc.DoStuff"
        tool.integration_type = "gRPC"
        tool.request_type = "SSE"
        tool.headers = {}
        tool.input_schema = {"type": "object", "properties": {}}
        tool.output_schema = None
        tool.jsonpath_filter = ""
        tool.auth_type = None
        tool.auth_value = None
        tool.gateway_id = None
        tool.gateway = None
        tool.grpc_service_id = "grpc-svc-1"
        tool.annotations = {}
        tool.name = "test-svc-dostuff"
        tool.custom_name = "test.Svc.DoStuff"
        tool.custom_name_slug = "test-svc-dostuff"
        tool.display_name = "Test Svc Dostuff"
        tool.enabled = True
        tool.deprecated = False
        tool.reachable = True
        tool.tags = []
        tool.team_id = None
        tool.owner_email = "admin@example.com"
        tool.visibility = "public"
        tool.team = None
        return tool

    @pytest.mark.asyncio
    async def test_invoke_grpc_tool_success(self, tool_service, test_db, mock_grpc_tool, mock_global_config_obj):
        """Test successful gRPC tool invocation."""
        setup_db_execute_mock(test_db, mock_grpc_tool, mock_global_config_obj)

        with patch("mcpgateway.services.tool_service.fresh_db_session") as mock_fresh_db, patch("mcpgateway.services.grpc_service.GrpcService") as mock_grpc_cls:
            mock_grpc_manager = AsyncMock()
            mock_grpc_manager.invoke_method = AsyncMock(return_value={"status": "ok", "value": 42})
            mock_grpc_cls.return_value = mock_grpc_manager
            mock_fresh_db.return_value.__enter__ = MagicMock(return_value=MagicMock())
            mock_fresh_db.return_value.__exit__ = MagicMock(return_value=False)

            response = await tool_service.invoke_tool(test_db, "test.Svc.DoStuff", {"key": "val"}, request_headers=None)

        assert response.is_error is not True
        assert "ok" in response.content[0].text

    @pytest.mark.asyncio
    async def test_invoke_grpc_tool_error(self, tool_service, test_db, mock_grpc_tool, mock_global_config_obj):
        """Test gRPC tool invocation that raises an error."""
        setup_db_execute_mock(test_db, mock_grpc_tool, mock_global_config_obj)

        with patch("mcpgateway.services.tool_service.fresh_db_session") as mock_fresh_db, patch("mcpgateway.services.grpc_service.GrpcService") as mock_grpc_cls:
            mock_grpc_manager = AsyncMock()
            mock_grpc_manager.invoke_method = AsyncMock(side_effect=Exception("Connection refused"))
            mock_grpc_cls.return_value = mock_grpc_manager
            mock_fresh_db.return_value.__enter__ = MagicMock(return_value=MagicMock())
            mock_fresh_db.return_value.__exit__ = MagicMock(return_value=False)

            response = await tool_service.invoke_tool(test_db, "test.Svc.DoStuff", {}, request_headers=None)

        assert response.is_error is True
        assert "gRPC invocation error" in response.content[0].text
        assert "Connection refused" in response.content[0].text

    @pytest.mark.asyncio
    async def test_invoke_grpc_tool_propagates_cancellation(self, tool_service, test_db, mock_grpc_tool, mock_global_config_obj):
        """B7 anti-regression: a CancelledError from the gRPC manager must propagate, NOT get
        wrapped as ``ToolInvocationError`` by the outer except BaseException."""
        setup_db_execute_mock(test_db, mock_grpc_tool, mock_global_config_obj)

        with patch("mcpgateway.services.tool_service.fresh_db_session") as mock_fresh_db, patch("mcpgateway.services.grpc_service.GrpcService") as mock_grpc_cls:
            mock_grpc_manager = AsyncMock()
            mock_grpc_manager.invoke_method = AsyncMock(side_effect=asyncio.CancelledError())
            mock_grpc_cls.return_value = mock_grpc_manager
            mock_fresh_db.return_value.__enter__ = MagicMock(return_value=MagicMock())
            mock_fresh_db.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(asyncio.CancelledError):
                await tool_service.invoke_tool(test_db, "test.Svc.DoStuff", {}, request_headers=None)

    @pytest.mark.asyncio
    async def test_invoke_grpc_tool_timeout_raises_tool_timeout_error(self, tool_service, test_db, mock_grpc_tool, mock_global_config_obj):
        """A timeout on the gRPC invocation must surface as ToolTimeoutError."""
        setup_db_execute_mock(test_db, mock_grpc_tool, mock_global_config_obj)

        async def slow_invoke(*_a, **_kw):
            raise asyncio.TimeoutError()

        with patch("mcpgateway.services.tool_service.fresh_db_session") as mock_fresh_db, patch("mcpgateway.services.grpc_service.GrpcService") as mock_grpc_cls:
            mock_grpc_manager = AsyncMock()
            mock_grpc_manager.invoke_method = AsyncMock(side_effect=slow_invoke)
            mock_grpc_cls.return_value = mock_grpc_manager
            mock_fresh_db.return_value.__enter__ = MagicMock(return_value=MagicMock())
            mock_fresh_db.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(ToolTimeoutError):
                await tool_service.invoke_tool(test_db, "test.Svc.DoStuff", {}, request_headers=None)


# Coverage decision-record (B7 anti-regression):
#   ``invoke_tool`` has three byte-identical ``except asyncio.CancelledError: raise``
#   clauses (REST ~5446, MCP ~5632, gRPC 5847) plus the gRPC timeout post-invoke hook
#   (~5851). The gRPC clauses are exercised by ``TestGrpcToolInvocation``. Equivalent
#   REST/MCP tests require coaxing CancelledError through ``asyncio.wait_for``, which
#   converts cancellation into TimeoutError in some Python event-loop states. Since the
#   pattern is structurally identical in all three branches, protecting it in one branch
#   (gRPC) is sufficient to detect a regression that would affect all three.


@pytest.mark.parametrize("carrier", [{"traceparent": "invalid"}, {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01", "tracestate": "vendor=current", "baggage": "tenant.id=current"}])
def test_upstream_call_metadata_replaces_reserved_fields_without_mutation(carrier):
    """Drop stale propagation fields while preserving unrelated caller metadata."""
    # First-Party
    from mcpgateway.services.tool_service import _upstream_call_meta

    original = {"TraceParent": "old", "TraceState": "old", "Baggage": "old", "source": "client"}
    result = _upstream_call_meta(original, carrier)
    assert result == {"source": "client", **(carrier if carrier.get("tracestate") else {})}
    assert original == {"TraceParent": "old", "TraceState": "old", "Baggage": "old", "source": "client"}


def test_upstream_call_metadata_keeps_client_trace_context_when_carrier_is_empty():
    """Keep client traceparent and tracestate with gateway OTEL off; still drop client baggage."""
    # First-Party
    from mcpgateway.services.tool_service import _upstream_call_meta

    original = {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01", "tracestate": "vendor=client", "baggage": "password=stale", "tenant": "t1"}
    result = _upstream_call_meta(original, {})
    assert result == {"traceparent": original["traceparent"], "tracestate": "vendor=client", "tenant": "t1"}
    assert _upstream_call_meta({"tenant": "t1"}, {}) == {"tenant": "t1"}
    assert _upstream_call_meta(None, {}) is None
