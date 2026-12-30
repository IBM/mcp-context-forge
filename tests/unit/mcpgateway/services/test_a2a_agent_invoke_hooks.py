# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_agent_invoke_hooks.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for A2A agent invoke plugin hook integration.

Tests that the plugin hooks fired inside `invoke_agent()` receive the correct
payloads and that hook results are applied correctly.

Uses the same mocking pattern as `test_a2a_service.py` for DB and HTTP, with
additional mocking of `_get_plugin_manager` to control plugin hook behaviour.

Tests cover:
    - PRE_INVOKE fires with correct AgentPreInvokePayload (headers=request_headers)
    - PRE_INVOKE applies modified headers to prepared request
    - PRE_INVOKE applies modified parameters
    - PRE_INVOKE PluginViolationError is raised as A2AAgentError
    - POST_INVOKE fires (non-blocking)
    - POST_INVOKE errors are swallowed (logged)
    - No hooks when plugin_manager is None
    - GlobalContext has correct server_id and A2A_AGENT_METADATA
    - content_type is set in agent metadata when provided
"""

# Standard
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway.services.a2a_service import A2AAgentError, A2AAgentService


@pytest.fixture
def service():
    return A2AAgentService()


@pytest.fixture(autouse=True)
def route_isolated_clients_to_patched_shared_client(monkeypatch):
    """Route isolated A2A HTTP clients through tests' patched shared client."""

    class IsolatedClientCtx:
        async def __aenter__(self):
            # First-Party
            from mcpgateway.services.http_client_service import get_http_client

            return await get_http_client()

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr("mcpgateway.services.a2a_service.get_isolated_http_client", lambda **_kwargs: IsolatedClientCtx())


@pytest.fixture
def mock_db():
    return MagicMock()


@pytest.fixture
def sample_agent_id():
    return "agent-123"


@pytest.fixture
def sample_agent_name():
    return "test-agent"


@pytest.fixture
def mock_agent(sample_agent_id, sample_agent_name):
    agent = MagicMock()
    agent.id = sample_agent_id
    agent.name = sample_agent_name
    agent.enabled = True
    agent.endpoint_url = "http://localhost:9999/agent"
    agent.agent_type = "custom"
    agent.protocol_version = "1.0"
    agent.auth_type = None
    agent.auth_value = None
    agent.auth_query_params = None
    agent.team_id = "team-a"
    agent.owner_email = None
    agent.visibility = "public"
    agent.passthrough_headers = ["x-forwarded-for", "x-request-id", "x-forwarded-proto", "accept-language", "x-custom-header"]
    agent.oauth_config = None
    agent.tags = []
    agent.uaid = None
    agent.uaid_native_id = None
    return agent


def _make_plugin_manager(has_pre=True, has_post=True):
    pm = MagicMock()

    def _has_hooks(hook_type):
        # Third-Party
        from cpex.framework import AgentHookType

        if hook_type == AgentHookType.AGENT_PRE_INVOKE:
            return has_pre
        if hook_type == AgentHookType.AGENT_POST_INVOKE:
            return has_post
        return False

    pm.has_hooks_for = MagicMock(side_effect=_has_hooks)
    pm.invoke_hook = AsyncMock(return_value=(SimpleNamespace(modified_payload=None, retry_delay_ms=0, metadata=None), {}))
    return pm


class TestA2AInvokePreHook:
    """Tests for the AGENT_PRE_INVOKE hook in invoke_agent."""

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_request_headers_filtered_by_passthrough_whitelist(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """Only headers in agent.passthrough_headers reach plugins."""
        # Narrow whitelist to a subset of headers
        mock_agent.passthrough_headers = ["x-request-id", "x-tenant-id"]

        inbound_headers = {
            "x-tenant-id": "tenant-123",
            "x-request-id": "req-456",
            "user-agent": "Mozilla/5.0",
            "referer": "https://example.com",
            "authorization": "Bearer secret",
        }
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers=inbound_headers,
            )

        payload = pm.invoke_hook.await_args_list[0].kwargs["payload"]
        filtered = payload.headers.root
        assert "x-tenant-id" in filtered
        assert "x-request-id" in filtered
        assert "user-agent" not in filtered
        assert "referer" not in filtered
        assert "authorization" not in filtered

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_no_passthrough_headers_strips_all(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When agent.passthrough_headers is None, no headers reach plugins."""
        mock_agent.passthrough_headers = None

        inbound_headers = {"x-tenant-id": "tenant-123", "x-request-id": "req-456"}
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers=inbound_headers,
            )

        payload = pm.invoke_hook.await_args_list[0].kwargs["payload"]
        assert payload.headers.root == {}

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_hook_receives_request_headers(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """PRE_INVOKE receives the inbound request_headers as AgentPreInvokePayload.headers."""
        # Third-Party
        from cpex.framework import AgentHookType, AgentPreInvokePayload

        inbound_headers = {"x-forwarded-for": "10.0.0.1", "x-request-id": "req-001"}
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers=inbound_headers,
            )

        first_call = pm.invoke_hook.await_args_list[0]
        assert first_call.args[0] == AgentHookType.AGENT_PRE_INVOKE
        payload = first_call.kwargs["payload"]
        assert isinstance(payload, AgentPreInvokePayload)
        assert payload.agent_id == mock_agent.id
        assert payload.headers is not None
        assert payload.headers.root == inbound_headers

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_default_headers_when_no_request_headers(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When request_headers is None, PRE_INVOKE receives an empty dict."""
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers=None,
            )

        payload = pm.invoke_hook.await_args_list[0].kwargs["payload"]
        assert payload.headers.root == {}

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_modified_headers_applied_to_prepared(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """Headers modified by the plugin are applied to the outbound prepared request headers."""
        # Third-Party
        from cpex.framework import HttpHeaderPayload

        # Add headers to passthrough whitelist so they pass Layer 1 filtering
        mock_agent.passthrough_headers = ["x-custom", "x-request-id"]
        mock_agent.auth_type = "authheaders"
        mock_agent.auth_value = {"Authorization": "Bearer configured"}

        pm = _make_plugin_manager()
        modified = SimpleNamespace(
            modified_payload=SimpleNamespace(
                parameters=None,
                headers=HttpHeaderPayload(root={"X-Custom": "value", "X-Request-ID": "plugin-req-123", "authorization": "Bearer plugin", "x-contextforge-uaid-hop": "99"}),
            ),
            retry_delay_ms=0,
            metadata=None,
        )
        pm.invoke_hook = AsyncMock(return_value=(modified, {}))

        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers={"x-inbound": "original"},
            )

        call_args = mock_client.post.call_args
        headers = call_args.kwargs.get("headers", {})
        assert headers.get("X-Custom") == "value"
        assert headers.get("X-Request-ID") == "plugin-req-123"
        assert {name.lower(): value for name, value in headers.items()}["authorization"] == "Bearer plugin"
        assert sum(1 for name in headers if name.lower() == "authorization") == 1
        assert [(name, value) for name, value in headers.items() if name.lower() == "x-contextforge-uaid-hop"] == [("X-Contextforge-UAID-Hop", "1")]

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_plugin_removed_headers_dropped_from_outbound(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When plugin removes a header, it must be dropped from the outbound request (lines 2331-2335)."""
        # Third-Party
        from cpex.framework import HttpHeaderPayload

        # Agent has three headers in passthrough whitelist
        mock_agent.passthrough_headers = ["x-custom", "x-request-id", "x-trace-id"]

        pm = _make_plugin_manager()
        # Plugin returns only two headers (x-trace-id is REMOVED, e.g., Vault plugin stripping X-Vault-Tokens)
        modified = SimpleNamespace(
            modified_payload=SimpleNamespace(
                parameters=None,
                headers=HttpHeaderPayload(root={"x-custom": "value1", "x-request-id": "req-123"}),
            ),
            retry_delay_ms=0,
            metadata={},
        )
        pm.invoke_hook = AsyncMock(return_value=(modified, {}))

        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers={"x-custom": "value1", "x-request-id": "req-123", "x-trace-id": "trace-456"},
            )

        # Verify: The outbound HTTP request must NOT include x-trace-id (plugin removed it)
        call_args = mock_client.post.call_args
        headers = call_args.kwargs.get("headers", {})
        assert headers.get("x-custom") == "value1"
        assert headers.get("x-request-id") == "req-123"
        # SECURITY: Plugin-removed header must be dropped from outbound request (lines 2331-2335)
        assert "x-trace-id" not in headers
        assert "X-Trace-Id" not in headers

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_plugin_authorization_mismatch_sentinel_strips_stale_credential(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """A plugin's empty-string Authorization sentinel strips the real, stale credential (lines 2368-2369).

        Mirrors the direct-A2A-tool-wrapped-as-MCP-tool coverage in
        test_tool_service_coverage.py::test_a2a_plugin_authorization_mismatch_sentinel_strips_stale_credential,
        but exercises invoke_agent()'s own (agent_pre_invoke / direct A2A) merge point.

        The plugin (e.g. Vault, on a vault-token mismatch) never receives the real
        Authorization value on this path -- _prepare_header_flows() filters it out of what
        plugins see -- so it can only signal "strip this" via the empty-string sentinel in
        its returned headers. Reproduces the scenario under which the sentinel matters most:
        "authorization" is in the agent's passthrough_headers allowlist and
        ENABLE_SENSITIVE_HEADER_PASSTHROUGH is on, so the client's own stale Authorization
        would otherwise reach the outbound request unmodified.
        """
        # Standard
        from unittest.mock import patch as _patch

        # Third-Party
        from cpex.framework import HttpHeaderPayload

        # First-Party
        from mcpgateway.config import settings

        mock_agent.passthrough_headers = ["authorization", "x-tenant-id"]

        pm = _make_plugin_manager()
        # Plugin signals a vault-token mismatch: it never saw the real Authorization value,
        # so it returns the empty-string sentinel instead of a real header.
        modified = SimpleNamespace(
            modified_payload=SimpleNamespace(
                parameters=None,
                headers=HttpHeaderPayload(root={"authorization": "", "x-tenant-id": "tenant-123"}),
            ),
            retry_delay_ms=0,
            metadata={},
        )
        pm.invoke_hook = AsyncMock(return_value=(modified, {}))

        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with (
            patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)),
            patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"),
            _patch.object(settings, "enable_sensitive_header_passthrough", True),
        ):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                request_headers={"authorization": "Bearer stale-client-cred", "x-tenant-id": "tenant-123"},
            )

        # SECURITY: the real, stale client Authorization must never reach the outbound call,
        # regardless of the allowlist/passthrough settings that would otherwise let it through.
        call_args = mock_client.post.call_args
        headers = call_args.kwargs.get("headers", {})
        assert "authorization" not in {k.lower() for k in headers}
        assert headers.get("x-tenant-id") == "tenant-123"

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_plugin_violation_error_propagated(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """PluginViolationError from PRE_INVOKE is raised as A2AAgentError."""
        # Third-Party
        from cpex.framework.errors import PluginViolationError

        pm = _make_plugin_manager()
        pm.invoke_hook = AsyncMock(side_effect=PluginViolationError(message="Access denied"))

        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            with pytest.raises(A2AAgentError, match="Plugin RBAC violation"):
                await service.invoke_agent(
                    mock_db,
                    mock_agent.name,
                    {"query": "hello"},
                )

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_pre_invoke_generic_error_propagated(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """Generic exception from PRE_INVOKE (not PluginViolationError) is raised as A2AAgentError."""
        pm = _make_plugin_manager()
        pm.invoke_hook = AsyncMock(side_effect=RuntimeError("plugin crashed"))

        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            with pytest.raises(A2AAgentError, match="Pre-invoke plugin error"):
                await service.invoke_agent(
                    mock_db,
                    mock_agent.name,
                    {"query": "hello"},
                )


class TestA2AInvokePluginContext:
    """The invoke path resolves plugins through the agent context, never the tool context."""

    @pytest.mark.parametrize("team_id", ["team-a", None])
    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_uses_agent_context_id(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        team_id,
        service,
        mock_db,
        mock_agent,
    ):
        """A team agent uses the agent-prefixed ID; a teamless agent uses its bare ID. server_id keeps its shape."""
        mock_agent.team_id = team_id
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_fresh_db.return_value.__enter__.return_value = MagicMock()
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer_fn.return_value = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id
        get_pm = AsyncMock(return_value=pm)

        with patch.object(service, "_get_plugin_manager", get_pm), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(mock_db, mock_agent.name, {"query": "hello"})

        expected = f"a2a-agent::{team_id}::{mock_agent.name}" if team_id else mock_agent.id
        get_pm.assert_awaited_once_with(expected)
        global_context = pm.invoke_hook.await_args_list[0].kwargs["global_context"]
        assert global_context.server_id == (f"{team_id}::{mock_agent.name}" if team_id else mock_agent.id)


class TestA2AInvokePostHook:
    """Tests for the AGENT_POST_INVOKE hook in invoke_agent."""

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_post_invoke_fires_after_successful_invocation(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """POST_INVOKE is called after a successful invocation."""
        # Third-Party
        from cpex.framework import AgentHookType

        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        assert pm.invoke_hook.await_count == 2
        post_call = pm.invoke_hook.await_args_list[1]
        assert post_call.args[0] == AgentHookType.AGENT_POST_INVOKE

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_post_invoke_receives_jsonrpc_error_envelope(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """A JSON-RPC error body is still visible to post-invoke plugins."""
        # Third-Party
        from cpex.framework import AgentHookType

        pm = _make_plugin_manager()
        envelope = {"jsonrpc": "2.0", "id": "req-1", "error": {"code": -32000, "message": "rejected"}}
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = envelope
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with (
            patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)),
            patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"),
            patch("mcpgateway.services.a2a_service.structured_logger.log") as mock_log,
        ):
            result = await service.invoke_agent(mock_db, mock_agent.name, {"query": "hello"})

        assert result == envelope
        post_call = pm.invoke_hook.await_args_list[1]
        assert post_call.args[0] == AgentHookType.AGENT_POST_INVOKE
        messages = post_call.kwargs["payload"].messages
        assert len(messages) == 1
        assert messages[0].role == "assistant"
        assert messages[0].content.model_dump() == envelope
        completed = [call for call in mock_log.call_args_list if call.kwargs.get("metadata", {}).get("event") == "a2a_call_completed"]
        assert completed and completed[-1].kwargs["metadata"]["success"] is False
        metric_kwargs = mock_metrics_buffer.record_a2a_agent_metric_with_duration.call_args.kwargs
        assert metric_kwargs["success"] is False

    @pytest.mark.parametrize(
        "response_body,expected_messages_len",
        [
            ({}, 0),
            (["not", "a", "dict"], 0),
            ("string response", 0),
        ],
    )
    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_post_invoke_empty_or_non_dict_body_yields_empty_messages(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
        response_body,
        expected_messages_len,
    ):
        """Empty or non-dict 200 responses do not set assistant content in post-invoke payload."""
        # Third-Party
        from cpex.framework import AgentHookType

        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = response_body
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with (
            patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)),
            patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"),
        ):
            await service.invoke_agent(mock_db, mock_agent.name, {"query": "hello"})

        post_call = pm.invoke_hook.await_args_list[1]
        assert post_call.args[0] == AgentHookType.AGENT_POST_INVOKE
        messages = post_call.kwargs["payload"].messages
        assert len(messages) == expected_messages_len

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_post_invoke_successful_200_reaches_hook_unchanged(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """A successful 200 JSON-RPC body reaches the post-invoke hook unchanged."""
        # Third-Party
        from cpex.framework import AgentHookType

        pm = _make_plugin_manager()
        envelope = {"jsonrpc": "2.0", "id": "req-1", "result": {"output": "ok"}}
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = envelope
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with (
            patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)),
            patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"),
        ):
            result = await service.invoke_agent(mock_db, mock_agent.name, {"query": "hello"})

        assert result == envelope
        post_call = pm.invoke_hook.await_args_list[1]
        assert post_call.args[0] == AgentHookType.AGENT_POST_INVOKE
        messages = post_call.kwargs["payload"].messages
        assert len(messages) == 1
        assert messages[0].role == "assistant"
        assert messages[0].content.model_dump() == envelope

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_post_invoke_error_does_not_fail_request(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """POST_INVOKE exceptions are swallowed — the request continues."""
        pm = _make_plugin_manager()
        call_count = 0

        async def _invoke_hook_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return (SimpleNamespace(modified_payload=None, metadata=None), {})
            raise RuntimeError("post crash")

        pm.invoke_hook = AsyncMock(side_effect=_invoke_hook_side_effect)

        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            result = await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        assert result["result"] == "ok"


class TestA2AInvokeNoPluginManager:
    """Tests when plugin_manager is None or has no hooks."""

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_no_plugin_manager_skips_hooks(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When _get_plugin_manager returns None, no hooks fire but invocation succeeds."""
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=None)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            result = await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        assert result["result"] == "ok"

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_no_pre_hook_registered_skips_pre_only(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When no PRE_INVOKE hooks are registered, only POST_INVOKE is fired."""
        # Third-Party
        from cpex.framework import AgentHookType

        pm = _make_plugin_manager(has_pre=False, has_post=True)
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        assert pm.invoke_hook.await_count == 1
        assert pm.invoke_hook.await_args.args[0] == AgentHookType.AGENT_POST_INVOKE

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_no_post_hook_registered_skips_post_only(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When no POST_INVOKE hooks are registered, only PRE_INVOKE is fired."""
        # Third-Party
        from cpex.framework import AgentHookType

        pm = _make_plugin_manager(has_pre=True, has_post=False)
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        assert pm.invoke_hook.await_count == 1
        assert pm.invoke_hook.await_args.args[0] == AgentHookType.AGENT_PRE_INVOKE


class TestA2AInvokeGlobalContext:
    """Tests for GlobalContext construction in invoke_agent."""

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_global_context_server_id(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """GlobalContext.server_id is set to the context_id when team_id is present."""
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        captured_context = {}

        async def _capture_plugin_manager(agent_context_id):
            pm.last_context_id = agent_context_id

            async def _invoke_hook(hook_type, payload, global_context=None, local_contexts=None, violations_as_exceptions=True, extensions=None):
                captured_context["global"] = global_context
                return (SimpleNamespace(modified_payload=None, retry_delay_ms=0, metadata=None), {})

            pm.invoke_hook = _invoke_hook
            return pm

        with patch.object(service, "_get_plugin_manager", _capture_plugin_manager), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        gc = captured_context["global"]
        assert gc is not None
        assert gc.server_id is not None
        assert "team-a" in gc.server_id
        assert mock_agent.name in gc.server_id

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_global_context_metadata_contains_agent(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """GlobalContext.metadata contains the A2A_AGENT_METADATA key."""
        # Third-Party
        # First-Party
        from mcpgateway.schemas import A2A_AGENT_METADATA

        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        captured_context = {}

        async def _invoke_hook(hook_type, payload, global_context=None, local_contexts=None, violations_as_exceptions=True, extensions=None):
            captured_context["global"] = global_context
            return (SimpleNamespace(modified_payload=None, retry_delay_ms=0, metadata=None), {})

        pm.invoke_hook = _invoke_hook

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        gc = captured_context["global"]
        assert gc is not None
        assert A2A_AGENT_METADATA in gc.metadata
        agent_meta = gc.metadata[A2A_AGENT_METADATA]
        assert agent_meta.id == mock_agent.id
        assert agent_meta.name == mock_agent.name

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_content_type_in_agent_metadata(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When content_type is provided, it is set in the agent metadata."""
        # First-Party
        from mcpgateway.schemas import A2A_AGENT_METADATA

        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        captured_context = {}

        async def _invoke_hook(hook_type, payload, global_context=None, local_contexts=None, violations_as_exceptions=True, extensions=None):
            captured_context["global"] = global_context
            return (SimpleNamespace(modified_payload=None, retry_delay_ms=0, metadata=None), {})

        pm.invoke_hook = _invoke_hook

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)), patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"):
            await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
                content_type="application/json",
            )

        gc = captured_context["global"]
        agent_meta = gc.metadata[A2A_AGENT_METADATA]
        assert agent_meta.content_type == "application/json"

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_metadata_build_error_swallowed(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        mock_agent,
    ):
        """When PydanticA2AAgent construction fails, the error is logged but invocation continues."""
        pm = _make_plugin_manager()
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with (
            patch.object(service, "_get_plugin_manager", AsyncMock(return_value=pm)),
            patch("mcpgateway.services.a2a_service.get_correlation_id", return_value="test-req-id"),
            patch("mcpgateway.schemas.PydanticA2AAgent", side_effect=ValueError("bad field")),
        ):
            result = await service.invoke_agent(
                mock_db,
                mock_agent.name,
                {"query": "hello"},
            )

        assert result["result"] == "ok"


class TestA2AInvokeOAuth:
    """OAuth agents get an agent-level token before the outbound call."""

    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_oauth_failure_raises_agent_error(self, mock_get_for_update, service, mock_db, mock_agent):
        # First-Party
        from mcpgateway.services.a2a_oauth import A2AOAuthError

        mock_agent.auth_type = "oauth"
        mock_agent.oauth_config = {"grant_type": "client_credentials"}
        mock_get_for_update.return_value = mock_agent
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id

        with (
            patch.object(service, "_get_plugin_manager", AsyncMock(return_value=None)),
            patch("mcpgateway.services.a2a_oauth.resolve_a2a_oauth_headers", AsyncMock(side_effect=A2AOAuthError("token refused"))),
        ):
            with pytest.raises(A2AAgentError, match="token refused"):
                await service.invoke_agent(mock_db, mock_agent.name, {"query": "hello"})

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_oauth_token_is_sent_as_authorization_header(self, mock_get_for_update, mock_get_client, mock_fresh_db, _mock_metrics, service, mock_db, mock_agent):
        mock_agent.auth_type = "oauth"
        mock_agent.oauth_config = {"grant_type": "client_credentials"}
        mock_get_for_update.return_value = mock_agent
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"result": "ok"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client
        mock_fresh_db.return_value.__enter__.return_value = MagicMock()
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_agent.id
        resolve = AsyncMock(return_value={"Authorization": "Bearer agent-token"})

        with patch.object(service, "_get_plugin_manager", AsyncMock(return_value=None)), patch("mcpgateway.services.a2a_oauth.resolve_a2a_oauth_headers", resolve):
            result = await service.invoke_agent(mock_db, mock_agent.name, {"query": "hello"})

        assert result["result"] == "ok"
        resolve.assert_awaited_once_with(mock_agent.id, mock_agent.name, mock_agent.endpoint_url, mock_agent.oauth_config)
        sent_headers = {key.lower(): value for key, value in mock_client.post.call_args.kwargs["headers"].items()}
        assert sent_headers["authorization"] == "Bearer agent-token"
