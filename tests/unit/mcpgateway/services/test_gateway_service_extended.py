# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_gateway_service_extended.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Extended unit tests for GatewayService to improve coverage.
These tests focus on uncovered areas of the GatewayService implementation,
including error handling, edge cases, and specific transport scenarios.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
from datetime import datetime, timezone
import os
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway.schemas import ToolCreate
from mcpgateway.services.gateway_service import (
    GatewayConnectionError,
    GatewayService,
)


def _make_execute_result(*, scalar=None, scalars_list=None):
    """Helper to create mock SQLAlchemy Result object."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    scalars_proxy = MagicMock()
    scalars_proxy.all.return_value = scalars_list or []
    result.scalars.return_value = scalars_proxy
    return result


@pytest.fixture(autouse=True)
def _bypass_validation(monkeypatch):
    """Bypass Pydantic validation for mock objects."""
    # First-Party
    from mcpgateway.schemas import GatewayRead

    monkeypatch.setattr(GatewayRead, "model_validate", staticmethod(lambda x: x))


class TestGatewayServiceExtended:
    """Extended unit tests for GatewayService to improve coverage.

    These tests focus on uncovered areas of the GatewayService implementation,
    including error handling, edge cases, and specific transport scenarios.
    Also includes comprehensive tests for helper methods.
    """

    @pytest.mark.asyncio
    async def test_initialize_gateway_sse_transport(self):
        """Test _initialize_gateway with SSE transport."""
        service = GatewayService()

        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.server_capabilities.model_dump = MagicMock(return_value={"protocolVersion": "0.1.0"})

            mock_tools_response = MagicMock(next_cursor=None)
            mock_tool = MagicMock()
            mock_tool.model_dump.return_value = {"name": "test_tool", "description": "Test tool", "inputSchema": {}}
            mock_tools_response.tools = [mock_tool]
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)
            mock_proxy.return_value = mock_client

            # Execute
            capabilities, tools, resources, prompts, _, _instructions = await service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "SSE")

            # Verify
            assert capabilities == {"protocolVersion": "0.1.0"}
            assert len(tools) == 1
            assert isinstance(tools[0], ToolCreate)
            assert resources == []
            assert prompts == []

    @pytest.mark.asyncio
    async def test_initialize_gateway_streamablehttp_transport(self):
        """Test _initialize_gateway with StreamableHTTP transport."""
        service = GatewayService()

        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            # server_capabilities.model_dump(by_alias=True, exclude_none=True) called in v2
            mock_client.server_capabilities = MagicMock()
            mock_client.server_capabilities.model_dump = MagicMock(return_value={"protocolVersion": "0.1.0"})
            # list_tools/list_resources return result objects with .tools/.resources attributes
            mock_tools_response = MagicMock(next_cursor=None)
            mock_tool = MagicMock()
            mock_tool.model_dump.return_value = {"name": "test_tool", "description": "Test tool", "inputSchema": {}}
            mock_tools_response.tools = [mock_tool]
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)
            mock_resources_response = MagicMock()
            mock_resources_response.resources = []
            mock_client.list_resources = AsyncMock(return_value=mock_resources_response)
            mock_proxy.return_value = mock_client

            # Execute
            capabilities, tools, resources, prompts, _, _instructions = await service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "streamablehttp")

            # Verify
            assert capabilities == {"protocolVersion": "0.1.0"}
            assert len(tools) == 1
            assert tools[0].request_type == "STREAMABLEHTTP"
            assert resources == []
            assert prompts == []

    @pytest.mark.asyncio
    async def test_initialize_gateway_connection_error(self):
        """Test _initialize_gateway with connection error."""
        service = GatewayService()

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client:
            # Make the MCP proxy client raise an exception
            mock_proxy_client.side_effect = Exception("Connection failed")

            # Execute and expect error
            with pytest.raises(GatewayConnectionError) as exc_info:
                await service._initialize_gateway("http://test.example.com", None, "SSE")

            assert "Failed to initialize gateway" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_initialize_gateway_decodes_authheaders_string(self):
        """Test _initialize_gateway decodes encoded auth string for authheaders type.

        Regression test for PR #3246: the decode guard must match 'authheaders'
        so that activation and tool-refresh paths (which pass the raw DB value)
        correctly decode the encrypted auth string before connecting.
        """
        service = GatewayService()

        # Create an encoded auth string (simulates what the DB stores after gateway create)
        # First-Party
        from mcpgateway.utils.services_auth import encode_auth

        original_headers = {"X-Api-Key": "secret123", "Authorization": "Bearer tok"}  # pragma: allowlist secret
        encoded = encode_auth(original_headers)
        assert isinstance(encoded, str), "encode_auth must return a string"

        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client,
        ):
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.server_capabilities.model_dump = MagicMock(return_value={})

            mock_tools_response = MagicMock(next_cursor=None)
            mock_tools_response.tools = []
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)
            mock_proxy_client.return_value = mock_client

            await service._initialize_gateway(
                "http://test.example.com",
                encoded,
                "SSE",
                auth_type="authheaders",
            )

            # Verify mcp_proxy_client received a decoded dict (not the raw string)
            call_kwargs = mock_proxy_client.call_args
            headers_passed = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers")
            assert isinstance(headers_passed, dict), f"Expected dict headers, got {type(headers_passed).__name__}: {headers_passed!r}"
            assert headers_passed == original_headers

    @pytest.mark.asyncio
    async def test_publish_event(self):
        """Test _publish_event method via EventService."""
        service = GatewayService()

        # Mock EventService.publish_event
        service._event_service.publish_event = AsyncMock()

        event = {"type": "gateway_added", "data": {"id": "123"}}
        await service._publish_event(event)

        # Verify EventService.publish_event was called with the event
        service._event_service.publish_event.assert_called_once_with(event)

    @pytest.mark.asyncio
    async def test_notify_gateway_added(self):
        """Test _notify_gateway_added method."""
        service = GatewayService()
        service._publish_event = AsyncMock()

        mock_gateway = MagicMock()
        mock_gateway.id = "gateway123"
        mock_gateway.name = "Test Gateway"
        mock_gateway.url = "http://test.example.com"

        await service._notify_gateway_added(mock_gateway)

        # Verify event was published
        service._publish_event.assert_called_once()
        event = service._publish_event.call_args[0][0]
        assert event["type"] == "gateway_added"
        assert event["data"]["id"] == "gateway123"

    @pytest.mark.asyncio
    async def test_notify_gateway_activated(self):
        """Test _notify_gateway_activated method."""
        service = GatewayService()
        service._publish_event = AsyncMock()

        mock_gateway = MagicMock()
        mock_gateway.id = "gateway123"
        mock_gateway.name = "Test Gateway"

        await service._notify_gateway_activated(mock_gateway)

        # Verify event was published
        service._publish_event.assert_called_once()
        event = service._publish_event.call_args[0][0]
        assert event["type"] == "gateway_activated"
        assert event["data"]["id"] == "gateway123"

    @pytest.mark.asyncio
    async def test_notify_gateway_deactivated(self):
        """Test _notify_gateway_deactivated method."""
        service = GatewayService()
        service._publish_event = AsyncMock()

        mock_gateway = MagicMock()
        mock_gateway.id = "gateway123"
        mock_gateway.name = "Test Gateway"

        await service._notify_gateway_deactivated(mock_gateway)

        # Verify event was published
        service._publish_event.assert_called_once()
        event = service._publish_event.call_args[0][0]
        assert event["type"] == "gateway_deactivated"
        assert event["data"]["id"] == "gateway123"

    @pytest.mark.asyncio
    async def test_notify_gateway_deleted(self):
        """Test _notify_gateway_deleted method."""
        service = GatewayService()
        service._publish_event = AsyncMock()

        gateway_info = {"id": "gateway123", "name": "Test Gateway"}

        await service._notify_gateway_deleted(gateway_info)

        # Verify event was published
        service._publish_event.assert_called_once()
        event = service._publish_event.call_args[0][0]
        assert event["type"] == "gateway_deleted"
        assert event["data"] == gateway_info

    @pytest.mark.asyncio
    async def test_notify_gateway_removed(self):
        """Test _notify_gateway_removed method."""
        service = GatewayService()
        service._publish_event = AsyncMock()

        mock_gateway = MagicMock()
        mock_gateway.id = "gateway123"
        mock_gateway.name = "Test Gateway"

        await service._notify_gateway_removed(mock_gateway)

        # Verify event was published
        service._publish_event.assert_called_once()
        event = service._publish_event.call_args[0][0]
        assert event["type"] == "gateway_removed"
        assert event["data"]["id"] == "gateway123"

    @pytest.mark.asyncio
    async def test_notify_gateway_updated(self):
        """Test _notify_gateway_updated method."""
        service = GatewayService()
        service._publish_event = AsyncMock()

        mock_gateway = MagicMock()
        mock_gateway.id = "gateway123"
        mock_gateway.name = "Test Gateway"
        mock_gateway.url = "http://test.example.com"
        mock_gateway.is_active = True
        mock_gateway.last_seen = datetime.now(timezone.utc)

        await service._notify_gateway_updated(mock_gateway)

        # Verify event was published
        service._publish_event.assert_called_once()
        event = service._publish_event.call_args[0][0]
        assert event["type"] == "gateway_updated"
        assert event["data"]["id"] == "gateway123"

    @pytest.mark.asyncio
    async def test_get_auth_headers(self):
        """Test _get_auth_headers method exists."""
        service = GatewayService()

        # Just test that the method exists and is callable
        assert hasattr(service, "_get_auth_headers")
        assert callable(getattr(service, "_get_auth_headers"))

    @pytest.mark.asyncio
    async def test_run_health_checks(self):
        """Test _run_health_checks method."""
        service = GatewayService()
        service._health_check_interval = 0.1  # Short interval for testing

        # Mock gateways
        mock_gateway1 = MagicMock()
        mock_gateway1.id = "gateway1"
        mock_gateway1.is_active = True
        mock_gateway1.reachable = True

        mock_gateway2 = MagicMock()
        mock_gateway2.id = "gateway2"
        mock_gateway2.is_active = True
        mock_gateway2.reachable = False

        service._get_gateways = MagicMock(return_value=[mock_gateway1, mock_gateway2])
        service.check_health_of_gateways = AsyncMock(return_value=True)

        # Mock file lock to always succeed for testing
        mock_file_lock = MagicMock()
        mock_file_lock.acquire = MagicMock()  # Always succeeds
        mock_file_lock.is_locked = True
        mock_file_lock.release = MagicMock()
        service._file_lock = mock_file_lock

        # Use cache_type="none" to avoid file lock complexity
        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.cache_type = "none"

            # Run health checks for a short time (no db parameter - uses fresh_db_session internally)
            health_check_task = asyncio.create_task(service._run_health_checks("user@example.com"))
            await asyncio.sleep(0.2)
            health_check_task.cancel()

            try:
                await asyncio.wait_for(health_check_task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass  # Expected when we cancel

        # Verify health checks were called
        assert service.check_health_of_gateways.called

    @pytest.mark.asyncio
    async def test_run_health_checks_rebuilds_filelock_after_fork(self):
        """A FileLock built pre-fork (e.g. under gunicorn --preload) is bound to the
        parent PID; newer filelock releases raise on acquire() if reused from a
        forked child instead of silently working. The loop must detect the PID
        change and rebuild the lock for the current process rather than reusing
        the stale, parent-owned instance.
        """
        service = GatewayService()
        service._health_check_interval = 0.05
        service._get_gateways = MagicMock(return_value=[])
        service.check_health_of_gateways = AsyncMock(return_value=True)

        stale_lock = MagicMock()
        stale_lock.is_locked = False
        service._file_lock = stale_lock
        service._file_lock_pid = os.getpid() - 1  # simulate a lock built by the parent process
        service._lock_path = "/tmp/does-not-matter.lock"

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings, patch("mcpgateway.services.gateway_service.FileLock") as mock_filelock_cls:
            mock_settings.cache_type = "memory"  # anything other than "redis"/"none" hits the filelock branch
            new_lock = MagicMock()
            new_lock.is_locked = True
            mock_filelock_cls.return_value = new_lock

            task = asyncio.create_task(service._run_health_checks("user@example.com"))
            await asyncio.sleep(0.15)
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

        # The stale, parent-owned lock must never be acquired directly...
        stale_lock.acquire.assert_not_called()
        # ...a fresh lock for this PID must have been constructed and used instead.
        mock_filelock_cls.assert_called_with(service._lock_path)
        assert service._file_lock_pid == os.getpid()
        assert new_lock.acquire.called

    @pytest.mark.asyncio
    async def test_run_health_checks_backs_off_on_filelock_error(self):
        """Regression test: an unexpected error from file_lock.acquire() must not
        spin the loop with no delay. A prior version of this handler logged the
        error and immediately re-entered the loop, which - combined with a
        fork-poisoned FileLock raising on every call - produced an unbounded
        busy loop (millions of log lines, CPU starvation, server never able to
        serve the health endpoint) in CI.
        """
        service = GatewayService()
        service._health_check_interval = 0.05
        service._get_gateways = MagicMock(return_value=[])
        service.check_health_of_gateways = AsyncMock(return_value=True)

        broken_lock = MagicMock()
        broken_lock.acquire = MagicMock(side_effect=RuntimeError("lock was inherited across fork; construct a new instance"))
        broken_lock.is_locked = False
        service._file_lock = broken_lock
        service._file_lock_pid = os.getpid()  # same PID, so acquire() runs directly and raises
        service._lock_path = "/tmp/does-not-matter.lock"

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.cache_type = "memory"

            task = asyncio.create_task(service._run_health_checks("user@example.com"))
            await asyncio.sleep(0.25)
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

        # With a 0.05s backoff, a ~0.25s window should yield a handful of attempts,
        # not thousands - this bounds the busy-loop regression.
        assert broken_lock.acquire.call_count < 20

    @pytest.mark.asyncio
    async def test_run_health_checks_backs_off_on_cycle_error_without_cache(self):
        """Regression test: with ``cache_type=none``, a failed maintenance cycle waits one interval before the next attempt."""
        service = GatewayService()
        service._redis_client = None
        service._health_check_interval = 7
        service._run_gateway_maintenance_cycle = AsyncMock(side_effect=[RuntimeError("database unavailable"), asyncio.CancelledError()])

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings, patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_settings.cache_type = "none"
            with pytest.raises(asyncio.CancelledError):
                await service._run_health_checks("user@example.com")

        mock_sleep.assert_awaited_once_with(7)
        assert service._run_gateway_maintenance_cycle.await_count == 2

    @pytest.mark.asyncio
    async def test_handle_gateway_failure(self):
        """Test _handle_gateway_failure method exists."""
        service = GatewayService()

        # Just test that the method exists and is callable
        assert hasattr(service, "_handle_gateway_failure")
        assert callable(getattr(service, "_handle_gateway_failure"))

    @pytest.mark.asyncio
    async def test_subscribe_events(self):
        """Test subscribe_events method."""
        service = GatewayService()

        # Prepare events to publish
        event1 = {"type": "gateway_added", "data": {"id": "1"}}
        event2 = {"type": "gateway_updated", "data": {"id": "2"}}

        # Start subscription in a task
        events = []

        async def collect_events():
            async for event in service.subscribe_events():
                events.append(event)
                if len(events) >= 2:
                    break

        # Start the subscription task
        subscription_task = asyncio.create_task(collect_events())

        # Give a moment for subscription to be set up
        await asyncio.sleep(0.01)

        # Publish events
        await service._publish_event(event1)
        await service._publish_event(event2)

        # Wait for events to be collected with timeout
        try:
            await asyncio.wait_for(subscription_task, timeout=1.0)
        except asyncio.TimeoutError:
            subscription_task.cancel()
            pytest.fail("Test timed out waiting for events")

        assert len(events) == 2
        assert events[0] == event1
        assert events[1] == event2

    @pytest.mark.asyncio
    async def test_aggregate_capabilities(self):
        """Test aggregate_capabilities method exists."""
        service = GatewayService()

        # Just test that the method exists and is callable
        assert hasattr(service, "aggregate_capabilities")
        assert callable(getattr(service, "aggregate_capabilities"))

    def test_get_gateways(self):
        """Test _get_gateways method exists."""
        service = GatewayService()

        # Just test that the method exists and is callable
        assert hasattr(service, "_get_gateways")
        assert callable(getattr(service, "_get_gateways"))

    @pytest.mark.asyncio
    async def test_redis_import_error_handling(self):
        """Test Redis import error handling path (lines 64-66)."""
        # This test verifies the REDIS_AVAILABLE flag functionality
        # First-Party
        from mcpgateway.services.gateway_service import REDIS_AVAILABLE

        # Just verify the flag exists and is boolean
        assert isinstance(REDIS_AVAILABLE, bool)

    @pytest.mark.asyncio
    async def test_init_with_redis_enabled(self):
        """Test initialization with Redis enabled (lines 233-236)."""
        mock_redis_client = AsyncMock()
        mock_redis_client.ping = AsyncMock()
        mock_redis_client.set = AsyncMock(return_value=True)

        async def mock_get_redis_client():
            return mock_redis_client

        with patch("mcpgateway.services.gateway_service.REDIS_AVAILABLE", True):
            with patch("mcpgateway.services.gateway_service.get_redis_client", mock_get_redis_client):
                with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
                    mock_settings.cache_type = "redis"
                    mock_settings.redis_url = "redis://localhost:6379"
                    mock_settings.redis_leader_key = "gateway_service_leader"
                    mock_settings.redis_leader_ttl = 15
                    mock_settings.redis_leader_heartbeat_interval = 5

                    service = GatewayService()
                    await service.initialize()

                    assert service._redis_client is mock_redis_client
                    assert isinstance(service._instance_id, str)
                    assert service._leader_key == "gateway_service_leader"
                    assert service._leader_ttl == 15

    @pytest.mark.asyncio
    async def test_init_with_file_cache_path_adjustment(self):
        """Test initialization with file cache and path adjustment (line 244)."""
        with patch("mcpgateway.services.gateway_service.REDIS_AVAILABLE", False):
            with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
                mock_settings.cache_type = "file"

                service = GatewayService()

                # Verify Redis client is None when REDIS not available
                assert service._redis_client is None

    @pytest.mark.asyncio
    async def test_init_with_no_cache(self):
        """Test initialization with cache disabled (lines 248-249)."""
        with patch("mcpgateway.services.gateway_service.REDIS_AVAILABLE", False):
            with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
                mock_settings.cache_type = "none"

                service = GatewayService()

                assert service._redis_client is None

    @pytest.mark.asyncio
    async def test_initialize_with_redis_logging(self):
        """Test initialize method exists and is callable."""
        service = GatewayService()

        # Just test that method exists and is callable
        assert hasattr(service, "initialize")
        assert callable(getattr(service, "initialize"))

        # Test it's an async method
        # Standard
        import asyncio

        assert asyncio.iscoroutinefunction(service.initialize)

    @pytest.mark.asyncio
    async def test_event_notification_methods(self):
        """Test all event notification methods (lines 1489-1537)."""
        service = GatewayService()

        # Mock _publish_event to track calls
        service._publish_event = AsyncMock()

        # Create mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://test.com"
        mock_gateway.enabled = True

        # Test _notify_gateway_activated
        await service._notify_gateway_activated(mock_gateway)
        call_args = service._publish_event.call_args[0][0]
        assert call_args["type"] == "gateway_activated"
        assert call_args["data"]["id"] == "test-id"

        # Reset mock
        service._publish_event.reset_mock()

        # Test _notify_gateway_deactivated
        await service._notify_gateway_deactivated(mock_gateway)
        call_args = service._publish_event.call_args[0][0]
        assert call_args["type"] == "gateway_deactivated"

        # Reset mock
        service._publish_event.reset_mock()

        # Test _notify_gateway_deleted
        gateway_info = {"id": "test-id", "name": "test-gateway"}
        await service._notify_gateway_deleted(gateway_info)
        call_args = service._publish_event.call_args[0][0]
        assert call_args["type"] == "gateway_deleted"

        # Reset mock
        service._publish_event.reset_mock()

        # Test _notify_gateway_removed
        await service._notify_gateway_removed(mock_gateway)
        call_args = service._publish_event.call_args[0][0]
        assert call_args["type"] == "gateway_removed"

    @pytest.mark.asyncio
    async def test_publish_event_multiple_subscribers(self):
        """Test publishing events via EventService (which handles multiple subscribers)."""
        service = GatewayService()

        # Mock EventService.publish_event
        service._event_service.publish_event = AsyncMock()

        event = {"type": "test"}
        await service._publish_event(event)

        # Verify EventService.publish_event was called
        # EventService internally handles multiple subscribers
        service._event_service.publish_event.assert_called_once_with(event)

    @pytest.mark.asyncio
    async def test_update_or_create_tools_new_tools(self):
        """Test _update_or_create_tools creates new tools."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock database execute to return empty list (no existing tools)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://localhost:8080"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "test-token"
        mock_gateway.team_id = "test-team"
        mock_gateway.owner_email = "test@example.com"
        mock_gateway.visibility = "public"
        mock_gateway.tools = []  # Empty tools list

        # Mock tools from MCP server
        mock_tool = MagicMock()
        mock_tool.name = "test_tool"
        mock_tool.description = "A test tool"
        mock_tool.request_type = "POST"
        mock_tool.headers = {}
        mock_tool.input_schema = {"type": "object"}
        mock_tool.annotations = {}
        mock_tool.jsonpath_filter = None

        tools = [mock_tool]
        context = "test"

        # Call the helper method
        result = service._update_or_create_tools(mock_db, tools, mock_gateway, context)

        # Should return one new tool
        assert len(result) == 1
        new_tool = result[0]
        assert new_tool.original_name == "test_tool"
        assert new_tool.custom_name == "test_tool"
        assert new_tool.description == "A test tool"
        assert new_tool.auth_type == "bearer"
        assert new_tool.auth_value == "test-token"
        assert new_tool.team_id == "test-team"
        assert new_tool.owner_email == "test@example.com"

    @pytest.mark.asyncio
    async def test_update_or_create_tools_existing_tools(self):
        """Test _update_or_create_tools updates existing tools."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing tool in database
        existing_tool = MagicMock()
        existing_tool.original_name = "test_tool"
        existing_tool.description = "Old description"
        existing_tool.original_description = "Old description"
        existing_tool.request_type = "GET"
        existing_tool.input_schema = {"type": "string"}
        existing_tool.url = "http://old-url.com"
        existing_tool.headers = {}
        existing_tool.auth_type = "none"
        existing_tool.auth_value = ""
        existing_tool.visibility = "private"

        # Mock database execute to return existing tool (Batch fetch simulation)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_tool]
        mock_db.execute.return_value = mock_result

        # Mock gateway with new values
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://new-url.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "new-token"
        mock_gateway.visibility = "public"
        mock_gateway.tools = [existing_tool]

        # Mock updated tool from MCP server (no per-tool visibility override)
        mock_tool = MagicMock()
        mock_tool.name = "test_tool"  # Same name as existing
        mock_tool.description = "Updated description"
        mock_tool.request_type = "POST"
        mock_tool.headers = {"Content-Type": "application/json"}
        mock_tool.input_schema = {"type": "object"}
        mock_tool.annotations = {"updated": True}
        mock_tool.jsonpath_filter = "response.result"
        mock_tool.visibility = None  # no override; pre-propagation handles inherited changes

        tools = [mock_tool]
        context = "update"

        # Call the helper method (with explicit visibility change)
        result = service._update_or_create_tools(mock_db, tools, mock_gateway, context, update_visibility=True)

        # Should return empty list (no new tools, existing one updated)
        assert len(result) == 0

        # Existing tool should be updated; visibility preserved (upstream has no override)
        assert existing_tool.description == "Updated description"
        assert existing_tool.original_description == "Updated description"
        assert existing_tool.request_type == "POST"
        assert existing_tool.headers == {"Content-Type": "application/json"}
        assert existing_tool.input_schema == {"type": "object"}
        assert existing_tool.jsonpath_filter == "response.result"
        assert existing_tool.url == "http://new-url.com"
        assert existing_tool.auth_type == "bearer"
        assert existing_tool.auth_value == "new-token"
        assert existing_tool.visibility == "private"

    @pytest.mark.asyncio
    async def test_update_or_create_tools_preserves_custom_description(self):
        """Test _update_or_create_tools preserves user-customized descriptions."""
        service = GatewayService()

        mock_db = MagicMock()

        # Existing tool with a customized description (differs from original)
        existing_tool = MagicMock()
        existing_tool.original_name = "test_tool"
        existing_tool.description = "My custom description"
        existing_tool.original_description = "Old upstream description"
        existing_tool.request_type = "GET"
        existing_tool.input_schema = {"type": "string"}
        existing_tool.url = "http://old-url.com"
        existing_tool.headers = {}
        existing_tool.auth_type = "none"
        existing_tool.auth_value = ""
        existing_tool.visibility = "private"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_tool]
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.url = "http://new-url.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "new-token"
        mock_gateway.visibility = "public"

        # Upstream tool with new description from MCP server
        mock_tool = MagicMock()
        mock_tool.name = "test_tool"
        mock_tool.description = "New upstream description"
        mock_tool.request_type = "POST"
        mock_tool.headers = {}
        mock_tool.input_schema = {"type": "object"}
        mock_tool.annotations = {}
        mock_tool.jsonpath_filter = None

        result = service._update_or_create_tools(mock_db, [mock_tool], mock_gateway, "update")

        assert len(result) == 0
        # Custom description should be preserved
        assert existing_tool.description == "My custom description"
        # original_description should track the latest upstream value
        assert existing_tool.original_description == "New upstream description"

    @pytest.mark.asyncio
    async def test_update_or_create_resources_new_resources(self):
        """Test _update_or_create_resources creates new resources."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock database execute to return empty list (no existing resources)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.team_id = "test-team"
        mock_gateway.owner_email = "test@example.com"
        mock_gateway.visibility = "team"
        mock_gateway.resources = []  # Empty resources list

        # Mock resource from MCP server (no per-resource visibility override)
        mock_resource = MagicMock()
        mock_resource.uri = "file:///test.txt"
        mock_resource.name = "test.txt"
        mock_resource.description = "A test resource"
        mock_resource.mime_type = "text/plain"
        mock_resource.uri_template = None
        mock_resource.visibility = None  # no override; gateway visibility ("team") should win

        resources = [mock_resource]
        context = "test"

        # Call the helper method
        result = service._update_or_create_resources(mock_db, resources, mock_gateway, context)

        # Should return one new resource
        assert len(result) == 1
        new_resource = result[0]
        assert new_resource.uri == "file:///test.txt"
        assert new_resource.name == "test.txt"
        assert new_resource.description == "A test resource"
        assert new_resource.mime_type == "text/plain"
        assert new_resource.created_via == "test"
        assert new_resource.visibility == "team"
        assert new_resource.team_id == "test-team"
        assert new_resource.owner_email == "test@example.com"

    @pytest.mark.asyncio
    async def test_update_or_create_prompts_new_prompts_inherit_gateway_owner(self):
        """Discovered prompts take the gateway team and owner instead of NULL."""
        service = GatewayService()
        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.team_id = "test-team"
        mock_gateway.owner_email = "test@example.com"
        mock_gateway.visibility = "team"

        mock_prompt = MagicMock()
        mock_prompt.name = "p1"
        mock_prompt.description = "d"
        mock_prompt.template = "hi"
        mock_prompt.arguments = []
        mock_prompt.visibility = None

        result = service._update_or_create_prompts(mock_db, [mock_prompt], mock_gateway, "test")

        assert len(result) == 1
        assert result[0].team_id == "test-team"
        assert result[0].owner_email == "test@example.com"

    @pytest.mark.asyncio
    async def test_update_or_create_resources_existing_resources(self):
        """Test _update_or_create_resources updates existing resources."""
        service = GatewayService()

        mock_db = MagicMock()

        # Mock existing resource in database
        existing_resource = MagicMock()
        existing_resource.uri = "file:///test.txt"
        existing_resource.name = "test.txt"
        existing_resource.original_name = "test.txt"
        existing_resource.custom_name_slug = "test-txt"
        existing_resource.description = "Old description"
        existing_resource.mime_type = "text/plain"
        existing_resource.uri_template = None
        existing_resource.visibility = "private"

        # Mock database execute to return existing resource (Batch fetch simulation)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_resource]
        mock_db.execute.return_value = mock_result

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.visibility = "public"
        mock_gateway.resources = [existing_resource]

        # Mock updated resource from MCP server (no per-resource visibility override)
        mock_resource = MagicMock()
        mock_resource.uri = "file:///test.txt"
        mock_resource.name = "test.txt"
        mock_resource.description = "Updated description"
        mock_resource.mime_type = "application/json"
        mock_resource.uri_template = "template_content"
        mock_resource.visibility = None  # no override — gateway visibility should win

        resources = [mock_resource]
        context = "update"

        # Call method (with explicit visibility change)
        result = service._update_or_create_resources(mock_db, resources, mock_gateway, context, update_visibility=True)

        # Should return empty list (no new resources)
        assert len(result) == 0

        # Existing resource fields should be updated, but visibility preserved
        # (upstream has no explicit visibility; pre-propagation handles inherited changes)
        assert existing_resource.description == "Updated description"
        assert existing_resource.mime_type == "application/json"
        assert existing_resource.uri_template == "template_content"
        assert existing_resource.visibility == "private"

    @pytest.mark.asyncio
    async def test_update_or_create_resources_preserves_resource_visibility_on_update(self):
        """Resource-specific visibility must not be overwritten by gateway visibility on refresh."""
        service = GatewayService()

        mock_db = MagicMock()

        existing_resource = MagicMock()
        existing_resource.uri = "file:///test.txt"
        existing_resource.name = "test.txt"
        existing_resource.description = "Old description"
        existing_resource.mime_type = "text/plain"
        existing_resource.uri_template = None
        existing_resource.visibility = "team"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_resource]
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.visibility = "public"
        mock_gateway.resources = [existing_resource]

        # Resource advertises its own visibility override
        mock_resource = MagicMock()
        mock_resource.uri = "file:///test.txt"
        mock_resource.name = "test.txt"
        mock_resource.description = "Updated description"
        mock_resource.mime_type = "text/plain"
        mock_resource.uri_template = None
        mock_resource.visibility = "team"

        result = service._update_or_create_resources(mock_db, [mock_resource], mock_gateway, "update", update_visibility=True)

        assert len(result) == 0
        # Resource-specific visibility must be preserved, not overwritten by gateway visibility
        assert existing_resource.visibility == "team"

    @pytest.mark.asyncio
    async def test_update_or_create_resources_preserves_resource_visibility_on_create(self):
        """New resources created via _update_or_create_resources must use per-resource visibility when set."""
        service = GatewayService()

        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []  # no existing resources
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.visibility = "public"
        mock_gateway.resources = []

        mock_resource = MagicMock()
        mock_resource.uri = "file:///private.txt"
        mock_resource.name = "private.txt"
        mock_resource.description = "A team-scoped resource"
        mock_resource.mime_type = "text/plain"
        mock_resource.uri_template = None
        mock_resource.visibility = "team"

        result = service._update_or_create_resources(mock_db, [mock_resource], mock_gateway, "update")

        assert len(result) == 1
        assert result[0].visibility == "team"

    def test_update_or_create_resources_mcp_discovered_inherits_gateway_visibility(self):
        """Resources from MCP server discovery (ResourceCreate with no explicit visibility) must inherit gateway visibility."""
        from mcpgateway.schemas import ResourceCreate

        service = GatewayService()

        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.visibility = "team"
        mock_gateway.resources = []

        # Simulate MCP server discovery: ResourceCreate without explicit visibility
        resource = ResourceCreate(
            uri="file:///discovered.txt",
            name="discovered.txt",
            description="Discovered from MCP server",
            mime_type="text/plain",
            content="",
        )

        result = service._update_or_create_resources(mock_db, [resource], mock_gateway, "update")

        assert len(result) == 1
        assert result[0].visibility == "team", "MCP-discovered resource must inherit gateway visibility, not default to public"

    def test_build_prompt_argument_schema_empty(self):
        """Test _build_prompt_argument_schema returns base schema when no arguments."""
        from types import SimpleNamespace

        prompt = SimpleNamespace(arguments=[])
        schema = GatewayService._build_prompt_argument_schema(prompt)
        assert schema == {"type": "object", "properties": {}, "required": []}

    def test_build_prompt_argument_schema_with_arguments(self):
        """Test _build_prompt_argument_schema correctly maps MCP argument metadata."""
        from types import SimpleNamespace

        arg1 = SimpleNamespace(name="name", description="User name", required=True)
        arg2 = SimpleNamespace(name="style", description="Greeting style", required=False)
        arg3 = SimpleNamespace(name="lang", description=None, required=False)
        prompt = SimpleNamespace(arguments=[arg1, arg2, arg3])

        schema = GatewayService._build_prompt_argument_schema(prompt)

        assert schema["type"] == "object"
        assert schema["required"] == ["name"]
        assert schema["properties"]["name"] == {"type": "string", "description": "User name"}
        assert schema["properties"]["style"] == {"type": "string", "description": "Greeting style"}
        # None description should be omitted
        assert schema["properties"]["lang"] == {"type": "string"}
        assert "lang" not in schema["required"]

    def test_build_prompt_argument_schema_no_arguments_attr(self):
        """Test _build_prompt_argument_schema handles missing arguments attribute gracefully."""
        from types import SimpleNamespace

        prompt = SimpleNamespace()  # no 'arguments' attribute
        schema = GatewayService._build_prompt_argument_schema(prompt)
        assert schema == {"type": "object", "properties": {}, "required": []}

    def test_build_prompt_argument_schema_arguments_none(self):
        """Test _build_prompt_argument_schema handles arguments=None gracefully."""
        from types import SimpleNamespace

        prompt = SimpleNamespace(arguments=None)
        schema = GatewayService._build_prompt_argument_schema(prompt)
        assert schema == {"type": "object", "properties": {}, "required": []}

    @pytest.mark.asyncio
    async def test_update_or_create_prompts_new_prompt_with_arguments(self):
        """Test _update_or_create_prompts populates argument_schema from real arguments."""
        from types import SimpleNamespace

        service = GatewayService()
        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-1"
        mock_gateway.name = "test-gw"
        mock_gateway.visibility = "public"
        mock_gateway.prompts = []

        prompt = SimpleNamespace(
            name="greet_user",
            description="Greet a user",
            template="Hello {name}!",
            arguments=[
                SimpleNamespace(name="name", description="User name", required=True),
                SimpleNamespace(name="style", description="Greeting style", required=False),
            ],
        )

        result = service._update_or_create_prompts(mock_db, [prompt], mock_gateway, "test")

        assert len(result) == 1
        schema = result[0].argument_schema
        assert schema["type"] == "object"
        assert schema["required"] == ["name"]
        assert schema["properties"]["name"] == {"type": "string", "description": "User name"}
        assert schema["properties"]["style"] == {"type": "string", "description": "Greeting style"}

    @pytest.mark.asyncio
    async def test_update_or_create_prompts_argument_schema_change_triggers_update(self):
        """Test that a change in argument_schema alone triggers a prompt update."""
        from types import SimpleNamespace

        service = GatewayService()
        mock_db = MagicMock()

        existing_prompt = MagicMock()
        existing_prompt.original_name = "greet_user"
        existing_prompt.description = "Greet a user"
        existing_prompt.template = "Hello {name}!"
        existing_prompt.visibility = "public"
        existing_prompt.argument_schema = {"type": "object", "properties": {}, "required": []}

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_prompt]
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-1"
        mock_gateway.visibility = "public"
        mock_gateway.prompts = [existing_prompt]

        # Same description and template, but different arguments
        updated_prompt = SimpleNamespace(
            name="greet_user",
            description="Greet a user",
            template="Hello {name}!",
            arguments=[
                SimpleNamespace(name="name", description="User name", required=True),
            ],
        )

        result = service._update_or_create_prompts(mock_db, [updated_prompt], mock_gateway, "update")

        assert len(result) == 0  # No new prompts
        expected_schema = {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "User name"}},
            "required": ["name"],
        }
        assert existing_prompt.argument_schema == expected_schema

    @pytest.mark.asyncio
    async def test_update_or_create_prompts_no_update_when_schema_unchanged(self):
        """Test that no update is triggered when argument_schema hasn't changed."""
        from types import SimpleNamespace

        service = GatewayService()
        mock_db = MagicMock()

        existing_schema = {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "User name"}},
            "required": ["name"],
        }
        existing_prompt = MagicMock()
        existing_prompt.original_name = "greet_user"
        existing_prompt.description = "Greet a user"
        existing_prompt.template = "Hello {name}!"
        existing_prompt.visibility = "public"
        existing_prompt.title = None
        existing_prompt.argument_schema = existing_schema

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_prompt]
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-1"
        mock_gateway.visibility = "public"
        mock_gateway.prompts = [existing_prompt]

        # Identical description, template, and arguments
        same_prompt = SimpleNamespace(
            name="greet_user",
            description="Greet a user",
            template="Hello {name}!",
            arguments=[
                SimpleNamespace(name="name", description="User name", required=True),
            ],
        )

        result = service._update_or_create_prompts(mock_db, [same_prompt], mock_gateway, "update")

        assert len(result) == 0
        # argument_schema should remain the original object (no assignment happened)
        assert existing_prompt.argument_schema is existing_schema

    @pytest.mark.asyncio
    async def test_update_or_create_prompts_new_prompts(self):
        """Test _update_or_create_prompts creates new prompts."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock database execute to return empty list (no existing prompts)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.team_id = None
        mock_gateway.owner_email = "admin@example.com"
        mock_gateway.visibility = "private"
        mock_gateway.prompts = []  # Empty prompts list

        # Mock prompt from MCP server (no per-prompt visibility override)
        mock_prompt = MagicMock()
        mock_prompt.name = "test_prompt"
        mock_prompt.description = "A test prompt"
        mock_prompt.template = "Hello {name}!"
        mock_prompt.visibility = None  # no override; gateway visibility should win

        prompts = [mock_prompt]
        context = "test"

        # Call the helper method
        result = service._update_or_create_prompts(mock_db, prompts, mock_gateway, context)

        # Should return one new prompt
        assert len(result) == 1
        new_prompt = result[0]
        assert new_prompt.name == "test_prompt"
        assert new_prompt.description == "A test prompt"
        assert new_prompt.template == "Hello {name}!"
        assert new_prompt.created_via == "test"
        assert new_prompt.visibility == "private"
        assert new_prompt.argument_schema == {"type": "object", "properties": {}, "required": []}

    @pytest.mark.asyncio
    async def test_update_or_create_prompts_existing_prompts(self):
        """Test _update_or_create_prompts updates existing prompts."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing prompt in database
        existing_prompt = MagicMock()
        existing_prompt.name = "test_prompt"
        existing_prompt.original_name = "test_prompt"
        existing_prompt.description = "Old description"
        existing_prompt.template = "Old template"
        existing_prompt.visibility = "private"

        # Mock database execute to return existing prompt (Batch fetch simulation)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_prompt]
        mock_db.execute.return_value = mock_result

        # Mock gateway with new values
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.visibility = "public"
        mock_gateway.prompts = [existing_prompt]

        # Mock updated prompt from MCP server (no per-prompt visibility override)
        mock_prompt = MagicMock()
        mock_prompt.name = "test_prompt"  # Same name as existing
        mock_prompt.description = "Updated description"
        mock_prompt.template = "Updated template {var}"
        mock_prompt.visibility = None  # no override; pre-propagation handles inherited changes

        prompts = [mock_prompt]
        context = "update"

        # Call the helper method (with explicit visibility change)
        result = service._update_or_create_prompts(mock_db, prompts, mock_gateway, context, update_visibility=True)

        # Should return empty list (no new prompts, existing one updated)
        assert len(result) == 0

        # Existing prompt should be updated; visibility preserved (upstream has no override)
        assert existing_prompt.description == "Updated description"
        assert existing_prompt.template == "Updated template {var}"
        assert existing_prompt.visibility == "private"
        assert existing_prompt.argument_schema == {"type": "object", "properties": {}, "required": []}

    @pytest.mark.asyncio
    async def test_helper_methods_mixed_operations(self):
        """Test helper methods with mixed new and existing items."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing tools in database
        existing_tool1 = MagicMock()
        existing_tool1.original_name = "existing_tool"
        existing_tool1.description = "Original description"
        existing_tool1.original_description = "Original description"
        existing_tool1.url = "http://old.com"
        existing_tool1.auth_type = "none"
        existing_tool1.visibility = "private"
        existing_tool1.integration_type = "MCP"
        existing_tool1.request_type = "GET"
        existing_tool1.headers = {}
        existing_tool1.input_schema = {}
        existing_tool1.jsonpath_filter = None

        existing_tool2 = MagicMock()
        existing_tool2.original_name = "update_tool"
        existing_tool2.description = "Old description"
        existing_tool2.original_description = "Old description"
        existing_tool2.url = "http://old.com"
        existing_tool2.auth_type = "none"
        existing_tool2.visibility = "private"
        existing_tool2.integration_type = "MCP"
        existing_tool2.request_type = "GET"
        existing_tool2.headers = {}
        existing_tool2.input_schema = {}
        existing_tool2.jsonpath_filter = None

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://new.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "token"
        mock_gateway.team_id = "test-team"
        mock_gateway.owner_email = "test@example.com"
        mock_gateway.visibility = "public"

        # Mock database execute to return both existing tools in a single batch query
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_tool1, existing_tool2]
        mock_db.execute.return_value = mock_result

        # Mock tools from MCP server: one new, one update, one existing unchanged
        new_tool = MagicMock()
        new_tool.name = "new_tool"
        new_tool.description = "Brand new tool"
        new_tool.request_type = "POST"
        new_tool.headers = {}
        new_tool.input_schema = {}
        new_tool.annotations = {}
        new_tool.jsonpath_filter = None

        update_tool = MagicMock()
        update_tool.name = "update_tool"  # Matches existing_tool2
        update_tool.description = "Updated description"
        update_tool.request_type = "PUT"
        update_tool.headers = {}
        update_tool.input_schema = {}
        update_tool.annotations = {}
        update_tool.jsonpath_filter = None

        existing_unchanged = MagicMock()
        existing_unchanged.name = "existing_tool"  # Matches existing_tool1
        existing_unchanged.description = "Original description"  # Same as existing
        existing_unchanged.request_type = "GET"
        existing_unchanged.headers = {}
        existing_unchanged.input_schema = {}
        existing_unchanged.annotations = {}
        existing_unchanged.jsonpath_filter = None

        tools = [new_tool, update_tool, existing_unchanged]
        context = "mixed_test"

        # Call the helper method
        result = service._update_or_create_tools(mock_db, tools, mock_gateway, context)

        # Should return one new tool (new_tool)
        assert len(result) == 1
        assert result[0].original_name == "new_tool"

        # existing_tool2 should be updated (description not customized, so upstream value applies)
        assert existing_tool2.description == "Updated description"
        assert existing_tool2.original_description == "Updated description"
        assert existing_tool2.url == "http://new.com"  # Updated from gateway
        assert existing_tool2.auth_type == "bearer"  # Updated from gateway
        assert existing_tool2.visibility == "private"  # Visibility NOT updated from gateway because context is NOT update

    @pytest.mark.asyncio
    async def test_helper_methods_empty_input_lists(self):
        """Test helper methods with empty input lists."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock database batch query return empty
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"

        # Test with empty lists
        tools_result = service._update_or_create_tools(mock_db, [], mock_gateway, "empty_test")
        resources_result = service._update_or_create_resources(mock_db, [], mock_gateway, "empty_test")
        prompts_result = service._update_or_create_prompts(mock_db, [], mock_gateway, "empty_test")

        # All should return empty lists
        assert tools_result == []
        assert resources_result == []
        assert prompts_result == []

    @pytest.mark.asyncio
    async def test_helper_methods_with_metadata_inheritance(self):
        """Test that helper methods properly inherit metadata from gateway."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock database execute to return empty list (no existing items)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock gateway with specific metadata
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "Metadata Gateway"
        mock_gateway.url = "https://api.example.com"
        mock_gateway.auth_type = "api_key"
        mock_gateway.auth_value = "secret-key-123"
        mock_gateway.team_id = "engineering-team"
        mock_gateway.owner_email = "engineering@company.com"
        mock_gateway.visibility = "team"

        # Mock items from MCP server
        mock_tool = MagicMock()
        mock_tool.name = "metadata_tool"
        mock_tool.description = "Tool for testing metadata"
        mock_tool.request_type = "POST"
        mock_tool.headers = {}
        mock_tool.input_schema = {}
        mock_tool.annotations = {}
        mock_tool.jsonpath_filter = None
        mock_tool.visibility = None  # no override; gateway visibility ("team") should win

        mock_resource = MagicMock()
        mock_resource.uri = "file:///metadata_test.json"
        mock_resource.name = "metadata_test.json"
        mock_resource.description = "Resource for testing metadata"
        mock_resource.mime_type = "application/json"
        mock_resource.uri_template = None
        mock_resource.visibility = None  # no override; gateway visibility ("team") should win

        mock_prompt = MagicMock()
        mock_prompt.name = "metadata_prompt"
        mock_prompt.description = "Prompt for testing metadata"
        mock_prompt.template = "Test prompt template"
        mock_prompt.visibility = None  # no override; gateway visibility ("team") should win

        # Call helper methods
        tools_result = service._update_or_create_tools(mock_db, [mock_tool], mock_gateway, "metadata_test")
        resources_result = service._update_or_create_resources(mock_db, [mock_resource], mock_gateway, "metadata_test")
        prompts_result = service._update_or_create_prompts(mock_db, [mock_prompt], mock_gateway, "metadata_test")

        # Verify metadata inheritance for tools
        assert len(tools_result) == 1
        tool = tools_result[0]
        assert tool.url == "https://api.example.com"
        assert tool.auth_type == "api_key"
        assert tool.auth_value == "secret-key-123"
        assert tool.federation_source == "Metadata Gateway"
        assert tool.created_via == "metadata_test"
        assert tool.integration_type == "MCP"

        # Verify metadata inheritance for resources
        assert len(resources_result) == 1
        resource = resources_result[0]
        assert resource.created_via == "metadata_test"
        assert resource.visibility == "team"

        # Verify metadata inheritance for prompts
        assert len(prompts_result) == 1
        prompt = prompts_result[0]
        assert prompt.created_via == "metadata_test"
        assert prompt.visibility == "team"
        assert prompt.argument_schema == {"type": "object", "properties": {}, "required": []}

    @pytest.mark.asyncio
    async def test_helper_methods_context_propagation(self):
        """Test that helper methods properly use the context parameter."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock database execute to return empty list
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "context-gateway-id"
        mock_gateway.name = "Context Gateway"
        mock_gateway.url = "http://context.com"
        mock_gateway.auth_type = "none"
        mock_gateway.auth_value = ""
        mock_gateway.visibility = "public"

        # Mock items from MCP server
        mock_tool = MagicMock()
        mock_tool.name = "context_tool"
        mock_tool.description = "Tool for context testing"
        mock_tool.request_type = "GET"
        mock_tool.headers = {}
        mock_tool.input_schema = {}
        mock_tool.annotations = {}
        mock_tool.jsonpath_filter = None

        # Test different contexts
        contexts = ["oauth", "update", "rediscovery", "test"]

        for context in contexts:
            tools_result = service._update_or_create_tools(mock_db, [mock_tool], mock_gateway, context)

            # Verify the context is used in created_via field
            assert len(tools_result) == 1
            assert tools_result[0].original_name == "context_tool"
            assert tools_result[0].created_via == context

    @pytest.mark.asyncio
    async def test_helper_methods_tool_removal_scenario(self):
        """Test helper methods when some tools are removed from MCP server."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing tools in database
        existing_tool1 = MagicMock()
        existing_tool1.original_name = "tool_to_keep"
        existing_tool1.description = "Keep this tool"
        existing_tool1.original_description = "Keep this tool"
        existing_tool1.url = "http://old.com"
        existing_tool1.auth_type = "none"
        existing_tool1.visibility = "private"
        existing_tool1.integration_type = "MCP"
        existing_tool1.request_type = "GET"
        existing_tool1.headers = {}
        existing_tool1.input_schema = {}
        existing_tool1.jsonpath_filter = None

        existing_tool3 = MagicMock()
        existing_tool3.original_name = "tool_to_update"
        existing_tool3.description = "Old description"
        existing_tool3.original_description = "Old description"
        existing_tool3.url = "http://old.com"
        existing_tool3.auth_type = "none"
        existing_tool3.visibility = "private"
        existing_tool3.integration_type = "MCP"
        existing_tool3.request_type = "GET"
        existing_tool3.headers = {}
        existing_tool3.input_schema = {}
        existing_tool3.jsonpath_filter = None

        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://new.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "token"
        mock_gateway.team_id = "test-team"
        mock_gateway.owner_email = "test@example.com"
        mock_gateway.visibility = "public"

        # Mock batch fetch to return existing tools
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_tool1, existing_tool3]
        mock_db.execute.return_value = mock_result

        # Mock tools from MCP server (only 2 tools - one removed, one updated, one unchanged)
        keep_tool = MagicMock()
        keep_tool.name = "tool_to_keep"
        keep_tool.description = "Keep this tool"  # Same description
        keep_tool.request_type = "GET"
        keep_tool.headers = {}
        keep_tool.input_schema = {}
        keep_tool.annotations = {}
        keep_tool.jsonpath_filter = None

        update_tool = MagicMock()
        update_tool.name = "tool_to_update"
        update_tool.description = "Updated description"
        update_tool.request_type = "POST"
        update_tool.headers = {}
        update_tool.input_schema = {}
        update_tool.annotations = {}
        update_tool.jsonpath_filter = None

        # Note: tool_to_remove is NOT in the MCP server response
        tools = [keep_tool, update_tool]
        context = "removal_test"

        # Call the helper method
        result = service._update_or_create_tools(mock_db, tools, mock_gateway, context)

        # Should return empty list (no new tools)
        assert len(result) == 0

        # existing_tool1 should be updated with gateway values (even if description stays the same)
        assert existing_tool1.url == "http://new.com"  # Updated from gateway
        assert existing_tool1.auth_type == "bearer"  # Updated from gateway
        assert existing_tool1.visibility == "private"  # Visibility NOT updated from gateway because context is NOT update

        # existing_tool3 should be updated (description not customized, so upstream value applies)
        assert existing_tool3.description == "Updated description"
        assert existing_tool3.original_description == "Updated description"
        assert existing_tool3.url == "http://new.com"  # Updated from gateway

        # Note: The actual removal of missing tools happens in the calling methods
        # This test verifies that helper methods correctly handle existing tools

    @pytest.mark.asyncio
    async def test_helper_methods_resource_removal_scenario(self):
        """Test helper methods when some resources are removed from MCP server."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing resources in database
        existing_resource1 = MagicMock()
        existing_resource1.uri = "file:///keep.txt"
        existing_resource1.name = "keep.txt"
        existing_resource1.original_name = "keep.txt"
        existing_resource1.custom_name_slug = "keep-txt"
        existing_resource1.description = "Keep this resource"
        existing_resource1.mime_type = "text/plain"
        existing_resource1.template = None
        existing_resource1.visibility = "private"

        existing_resource3 = MagicMock()
        existing_resource3.uri = "file:///update.txt"
        existing_resource3.name = "update.txt"
        existing_resource3.original_name = "update.txt"
        existing_resource3.custom_name_slug = "update-txt"
        existing_resource3.description = "Old description"
        existing_resource3.mime_type = "text/plain"
        existing_resource3.template = None
        existing_resource3.visibility = "private"

        # Mock gateway with new values
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.visibility = "public"

        # Mock batch fetch to return existing resources
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_resource1, existing_resource3]
        mock_db.execute.return_value = mock_result

        # Mock resources from MCP server (only 2 resources - one removed)
        keep_resource = MagicMock()
        keep_resource.uri = "file:///keep.txt"
        keep_resource.name = "keep.txt"
        keep_resource.description = "Keep this resource"
        keep_resource.mime_type = "text/plain"
        keep_resource.uri_template = None

        update_resource = MagicMock()
        update_resource.uri = "file:///update.txt"
        update_resource.name = "update.txt"
        update_resource.description = "Updated description"
        update_resource.mime_type = "application/json"
        update_resource.uri_template = "new template"

        # Note: file:///remove.txt is NOT in the MCP server response
        resources = [keep_resource, update_resource]
        context = "removal_test"

        # Call the helper method
        result = service._update_or_create_resources(mock_db, resources, mock_gateway, context)

        # Should return empty list (no new resources)
        assert len(result) == 0

        # existing_resource1 should be updated with gateway values
        assert existing_resource1.description == "Keep this resource"
        assert existing_resource1.visibility == "private"  # Visibility NOT updated from gateway because context is NOT update

        # existing_resource3 should be updated
        assert existing_resource3.description == "Updated description"
        assert existing_resource3.mime_type == "application/json"
        assert existing_resource3.uri_template == "new template"
        assert existing_resource3.visibility == "private"  # Visibility NOT updated from gateway because context is NOT update

    @pytest.mark.asyncio
    async def test_helper_methods_prompt_removal_scenario(self):
        """Test helper methods when some prompts are removed from MCP server."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing prompts in database
        existing_prompt1 = MagicMock()
        existing_prompt1.name = "keep_prompt"
        existing_prompt1.original_name = "keep_prompt"
        existing_prompt1.description = "Keep this prompt"
        existing_prompt1.template = "Keep template"
        existing_prompt1.visibility = "private"

        existing_prompt3 = MagicMock()
        existing_prompt3.name = "update_prompt"
        existing_prompt3.original_name = "update_prompt"
        existing_prompt3.description = "Old description"
        existing_prompt3.template = "Old template"
        existing_prompt3.visibility = "private"

        # Mock gateway with new values
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.name = "test-gateway"
        mock_gateway.visibility = "public"

        # Mock batch fetch to return existing prompts
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_prompt1, existing_prompt3]
        mock_db.execute.return_value = mock_result

        # Mock prompts from MCP server (only 2 prompts - one removed)
        keep_prompt = MagicMock()
        keep_prompt.name = "keep_prompt"
        keep_prompt.description = "Keep this prompt"
        keep_prompt.template = "Keep template"

        update_prompt = MagicMock()
        update_prompt.name = "update_prompt"
        update_prompt.description = "Updated description"
        update_prompt.template = "Updated template"

        # Note: remove_prompt is NOT in the MCP server response
        prompts = [keep_prompt, update_prompt]
        context = "removal_test"

        # Call the helper method
        result = service._update_or_create_prompts(mock_db, prompts, mock_gateway, context)

        # Should return empty list (no new prompts)
        assert len(result) == 0

        # existing_prompt1 should be updated with gateway values
        assert existing_prompt1.description == "Keep this prompt"
        assert existing_prompt1.template == "Keep template"
        assert existing_prompt1.visibility == "private"  # Visibility NOT updated from gateway because context is NOT update

        # existing_prompt3 should be updated
        assert existing_prompt3.description == "Updated description"
        assert existing_prompt3.template == "Updated template"
        assert existing_prompt3.visibility == "private"  # Visibility NOT updated from gateway because context is NOT update

    @pytest.mark.asyncio
    async def test_fetch_tools_after_oauth_prompt_stale_removal_uses_original_name(self):
        """Ensure stale cleanup matches prompts by original_name, not prefixed name."""
        service = GatewayService()
        mock_db = MagicMock()

        existing_prompt = MagicMock()
        existing_prompt.id = "prompt-1"
        existing_prompt.name = "gateway-a__greeting"
        existing_prompt.original_name = "greeting"
        existing_prompt.description = "Old"
        existing_prompt.template = "Old"
        existing_prompt.visibility = "public"

        gateway = MagicMock()
        gateway.id = "gw-1"
        gateway.name = "Gateway A"
        gateway.url = "http://example.com"
        gateway.transport = "SSE"
        gateway.oauth_config = {"grant_type": "authorization_code"}
        gateway.tools = []
        gateway.resources = []
        gateway.prompts = [existing_prompt]
        gateway.visibility = "public"
        gateway.capabilities = {}
        gateway.last_seen = None

        mock_db.execute.return_value = _make_execute_result(scalar=gateway)
        mock_db.expire = MagicMock()
        mock_db.add_all = MagicMock()
        mock_db.flush = MagicMock()
        mock_db.commit = MagicMock()

        prompt_from_server = MagicMock()
        prompt_from_server.name = "greeting"
        prompt_from_server.description = "Greeting"
        prompt_from_server.template = "Hello {{name}}"

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_token_storage:
            mock_token_storage.return_value.get_user_token = AsyncMock(return_value="token")
            mock_token_storage.return_value.get_user_learned_audience = AsyncMock(return_value=(None, None))
            with (
                patch.object(
                    service,
                    "_connect_to_sse_server_without_validation",
                    new=AsyncMock(return_value=({}, [], [], [prompt_from_server], [], None)),
                ),
                patch.object(service, "_update_or_create_tools", return_value=[]),
                patch.object(service, "_update_or_create_resources", return_value=[]),
                patch.object(service, "_update_or_create_prompts", return_value=[]),
            ):
                await service.fetch_tools_after_oauth(mock_db, gateway.id, "user@example.com")

        assert existing_prompt in gateway.prompts
        assert len(gateway.prompts) == 1

    @pytest.mark.asyncio
    async def test_helper_methods_complete_removal_scenario(self):
        """Test helper methods when ALL items are removed from MCP server."""
        service = GatewayService()

        # Mock database
        mock_db = MagicMock()

        # Mock existing items in gateway
        existing_tool = MagicMock()
        existing_tool.original_name = "old_tool"

        existing_resource = MagicMock()
        existing_resource.uri = "file:///old.txt"

        existing_prompt = MagicMock()
        existing_prompt.name = "old_prompt"

        # Mock gateway with existing items
        mock_gateway = MagicMock()
        mock_gateway.id = "test-gateway-id"
        mock_gateway.tools = [existing_tool]
        mock_gateway.resources = [existing_resource]
        mock_gateway.prompts = [existing_prompt]

        # Mock batch fetch results (empty list is fine for input since we pass empty list to helper)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        # Mock empty responses from MCP server
        empty_tools = []
        empty_resources = []
        empty_prompts = []

        context = "complete_removal_test"

        # Call helper methods with empty lists
        tools_result = service._update_or_create_tools(mock_db, empty_tools, mock_gateway, context)
        resources_result = service._update_or_create_resources(mock_db, empty_resources, mock_gateway, context)
        prompts_result = service._update_or_create_prompts(mock_db, empty_prompts, mock_gateway, context)

        # All should return empty lists (no new items)
        assert tools_result == []
        assert resources_result == []
        assert prompts_result == []

        # Verify that all existing items would be identified for removal
        tools_to_remove = [tool for tool in mock_gateway.tools if tool.original_name not in []]
        resources_to_remove = [resource for resource in mock_gateway.resources if resource.uri not in []]
        prompts_to_remove = [prompt for prompt in mock_gateway.prompts if prompt.name not in []]

        assert len(tools_to_remove) == 1
        assert len(resources_to_remove) == 1
        assert len(prompts_to_remove) == 1
        assert tools_to_remove[0].original_name == "old_tool"
        assert resources_to_remove[0].uri == "file:///old.txt"
        assert prompts_to_remove[0].name == "old_prompt"

    @pytest.mark.asyncio
    async def test_update_visibility_logic(self):
        """Test that existing items retain visibility on auto-refresh, but inherit on manual update."""
        service = GatewayService()
        mock_db = MagicMock()
        mock_gateway = MagicMock()
        mock_gateway.id = "gw"
        mock_gateway.url = "http://gw.com"
        mock_gateway.auth_type = "none"
        mock_gateway.visibility = "public"

        # Mock tools
        existing_tool = MagicMock()
        existing_tool.original_name = "test_tool"
        existing_tool.description = "Test Tool"
        existing_tool.original_description = "Test Tool"
        existing_tool.visibility = "private"

        tool_from_server = MagicMock()
        tool_from_server.name = "test_tool"
        tool_from_server.description = "Test Tool"
        tool_from_server.visibility = None  # no per-tool override; pre-propagation handles inherited changes

        # Mock resources
        existing_res = MagicMock()
        existing_res.uri = "file:///test"
        existing_res.name = "test"
        existing_res.description = "Test Res"
        existing_res.visibility = "team"

        res_from_server = MagicMock()
        res_from_server.uri = "file:///test"
        res_from_server.name = "test"
        res_from_server.description = "Test Res"
        res_from_server.visibility = None  # no per-resource override; pre-propagation handles inherited changes

        # Mock prompts
        existing_prompt = MagicMock()
        existing_prompt.original_name = "test_prompt"
        existing_prompt.name = "test_prompt"
        existing_prompt.description = "Test Prompt"
        existing_prompt.visibility = "private"

        prompt_from_server = MagicMock()
        prompt_from_server.name = "test_prompt"
        prompt_from_server.description = "Test Prompt"
        prompt_from_server.visibility = None  # no per-prompt override; pre-propagation handles inherited changes

        # --- Test 1: AUTO REFRESH Context ---
        def create_mock_result(item):
            mock_result = MagicMock()
            mock_result.scalars.return_value.all.return_value = [item]
            return mock_result

        # Reset visibilities
        existing_tool.visibility = "private"
        existing_res.visibility = "team"
        existing_prompt.visibility = "private"

        mock_db.execute.side_effect = [
            create_mock_result(existing_tool),
        ]
        service._update_or_create_tools(mock_db, [tool_from_server], mock_gateway, "auto_refresh")
        assert existing_tool.visibility == "private"

        mock_db.execute.side_effect = [
            create_mock_result(existing_res),
        ]
        service._update_or_create_resources(mock_db, [res_from_server], mock_gateway, "health_check")
        assert existing_res.visibility == "team"

        mock_db.execute.side_effect = [
            create_mock_result(existing_prompt),
        ]
        service._update_or_create_prompts(mock_db, [prompt_from_server], mock_gateway, "rediscovery")
        assert existing_prompt.visibility == "private"

        # --- Test 2: MANUAL UPDATE with explicit visibility change ---
        # All helpers: upstream has no explicit visibility (None for MCP-discovered
        # items), so the helpers preserve existing visibility. Pre-propagation
        # (in update_gateway) handles updating inherited items before helpers run.
        mock_db.execute.side_effect = [
            create_mock_result(existing_tool),
        ]
        service._update_or_create_tools(mock_db, [tool_from_server], mock_gateway, "update", update_visibility=True)
        assert existing_tool.visibility == "private"

        mock_db.execute.side_effect = [
            create_mock_result(existing_res),
        ]
        service._update_or_create_resources(mock_db, [res_from_server], mock_gateway, "update", update_visibility=True)
        assert existing_res.visibility == "team"

        mock_db.execute.side_effect = [
            create_mock_result(existing_prompt),
        ]
        service._update_or_create_prompts(mock_db, [prompt_from_server], mock_gateway, "update", update_visibility=True)
        assert existing_prompt.visibility == "private"

        # --- Test 3: UPDATE without visibility change (e.g. description-only edit) ---
        # Visibility must NOT be overwritten even though created_via is "update"
        existing_tool.visibility = "private"
        existing_res.visibility = "team"
        existing_prompt.visibility = "private"

        mock_db.execute.side_effect = [create_mock_result(existing_tool)]
        service._update_or_create_tools(mock_db, [tool_from_server], mock_gateway, "update", update_visibility=False)
        assert existing_tool.visibility == "private"

        mock_db.execute.side_effect = [create_mock_result(existing_res)]
        service._update_or_create_resources(mock_db, [res_from_server], mock_gateway, "update", update_visibility=False)
        assert existing_res.visibility == "team"

        mock_db.execute.side_effect = [create_mock_result(existing_prompt)]
        service._update_or_create_prompts(mock_db, [prompt_from_server], mock_gateway, "update", update_visibility=False)
        assert existing_prompt.visibility == "private"

    def test_create_db_tool_inherits_gateway_visibility(self):
        """New tools without explicit visibility inherit from the gateway."""
        service = GatewayService()
        tool = MagicMock()
        tool.name = "new_tool"
        tool.description = "A tool"
        tool.request_type = "POST"
        tool.headers = {}
        tool.input_schema = {}
        tool.annotations = {}
        tool.jsonpath_filter = None
        tool.visibility = None  # MCP-discovered tool has no visibility

        for vis in ("private", "team", "public"):
            gateway = MagicMock()
            gateway.url = "http://gw.com"
            gateway.name = "gw"
            gateway.auth_type = "none"
            gateway.auth_value = None
            gateway.team_id = "t1"
            gateway.owner_email = "owner@example.com"
            gateway.visibility = vis

            db_tool = service._create_db_tool(tool=tool, gateway=gateway)
            assert db_tool.visibility == vis, f"Expected {vis}, got {db_tool.visibility}"

    def test_create_db_tool_respects_explicit_tool_visibility(self):
        """New tools with explicit visibility use that instead of gateway visibility."""
        service = GatewayService()
        tool = MagicMock()
        tool.name = "restricted_tool"
        tool.description = "A restricted tool"
        tool.request_type = "POST"
        tool.headers = {}
        tool.input_schema = {}
        tool.annotations = {}
        tool.jsonpath_filter = None
        tool.visibility = "private"

        gateway = MagicMock()
        gateway.url = "http://gw.com"
        gateway.name = "gw"
        gateway.auth_type = "none"
        gateway.auth_value = None
        gateway.team_id = "t1"
        gateway.owner_email = "owner@example.com"
        gateway.visibility = "public"

        db_tool = service._create_db_tool(tool=tool, gateway=gateway)
        assert db_tool.visibility == "private", "Explicit tool visibility must override gateway visibility"

    def test_update_or_create_tools_applies_explicit_upstream_visibility_on_update(self):
        """Explicit upstream tool visibility must be written to existing tools when update_visibility=True."""
        service = GatewayService()
        mock_db = MagicMock()

        existing_tool = MagicMock()
        existing_tool.original_name = "vis_tool"
        existing_tool.description = "Same"
        existing_tool.original_description = "Same"
        existing_tool.request_type = "GET"
        existing_tool.input_schema = {}
        existing_tool.url = "http://gw.com"
        existing_tool.headers = {}
        existing_tool.auth_type = "none"
        existing_tool.auth_value = ""
        existing_tool.visibility = "public"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_tool]
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "gw"
        mock_gateway.url = "http://gw.com"
        mock_gateway.auth_type = "none"
        mock_gateway.auth_value = ""
        mock_gateway.visibility = "public"
        mock_gateway.tools = [existing_tool]

        tool_from_server = MagicMock()
        tool_from_server.name = "vis_tool"
        tool_from_server.description = "Same"
        tool_from_server.request_type = "GET"
        tool_from_server.headers = {}
        tool_from_server.input_schema = {}
        tool_from_server.annotations = {}
        tool_from_server.jsonpath_filter = None
        tool_from_server.visibility = "team"  # explicit upstream override

        result = service._update_or_create_tools(mock_db, [tool_from_server], mock_gateway, "update", update_visibility=True)
        assert len(result) == 0
        assert existing_tool.visibility == "team", "Explicit upstream tool visibility must be applied"

    def test_update_or_create_prompts_applies_explicit_upstream_visibility_on_update(self):
        """Explicit upstream prompt visibility must be written to existing prompts when update_visibility=True."""
        service = GatewayService()
        mock_db = MagicMock()

        existing_prompt = MagicMock()
        existing_prompt.original_name = "vis_prompt"
        existing_prompt.name = "vis_prompt"
        existing_prompt.description = "Same"
        existing_prompt.template = "Same"
        existing_prompt.visibility = "public"
        existing_prompt.argument_schema = {"type": "object", "properties": {}, "required": []}

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [existing_prompt]
        mock_db.execute.return_value = mock_result

        mock_gateway = MagicMock()
        mock_gateway.id = "gw"
        mock_gateway.visibility = "public"
        mock_gateway.prompts = [existing_prompt]

        prompt_from_server = MagicMock()
        prompt_from_server.name = "vis_prompt"
        prompt_from_server.description = "Same"
        prompt_from_server.template = "Same"
        prompt_from_server.visibility = "private"  # explicit upstream override

        result = service._update_or_create_prompts(mock_db, [prompt_from_server], mock_gateway, "update", update_visibility=True)
        assert len(result) == 0
        assert existing_prompt.visibility == "private", "Explicit upstream prompt visibility must be applied"
